"""Validator and lockout-enforcement tests for pluto_fastslot (no hardware)."""
from __future__ import annotations

import ast
import base64
from pathlib import Path
from types import MappingProxyType

import numpy as np
import pytest

from remoterf_device_core.adapters import pluto_fastslot
from remoterf_device_core.adapters.pluto_fastslot.validator import (
    CLOSED_LOOP_PROFILE,
    HW_MAX_LO_HZ,
    HW_MIN_LO_HZ,
    MAX_IQ_AMPLITUDE,
    MAX_WAVEFORMS_B64_BYTES,
    parse_adapter_options,
    parse_device_limits,
    quantize_tx_gain_db,
    serialize_adapter_options,
    serialize_device_limits,
    snap_tx_gain_cap_db,
    validate_configuration,
    validate_selector,
)
from remoterf_device_core.freq_ranges import DirectionFreqLimits, FreqLimits
from remoterf_device_core.integrations.payload import IntegrationError, MAX_REQUEST_BYTES, object_data


def _encode_iq(samples: np.ndarray) -> str:
    arr = np.asarray(samples, dtype=np.complex128)
    interleaved = np.empty(arr.size * 2, dtype="<i2")
    interleaved[0::2] = np.round(arr.real).astype("<i2")
    interleaved[1::2] = np.round(arr.imag).astype("<i2")
    return base64.b64encode(interleaved.tobytes()).decode("ascii")


def _limits(**overrides) -> dict:
    base = {
        "tx_min_freq": 902e6,
        "tx_max_freq": 928e6,
        "tx_max_gain_db": -10.0,
        "tx_enabled": True,
        "allow_rf_loopback": False,
        "admin_group_override": False,
        "allow_dds": True,
        "allow_cyclic_tx": True,
        "lockout_allow_methods": [],
        "park_tx_lo": 915e6,
        "_freq_limits": FreqLimits(
            tx=DirectionFreqLimits(allow=((902e6, 928e6),)),
            rx=DirectionFreqLimits(),
        ),
    }
    if "tx_allow" in overrides:
        base.pop("tx_min_freq", None)
        base.pop("tx_max_freq", None)
    base.update(overrides)
    if any(k in overrides for k in ("tx_min_freq", "tx_max_freq", "tx_allow", "tx_deny",
                                    "rx_min_freq", "rx_max_freq", "rx_allow", "rx_deny")):
        base.pop("_freq_limits", None)
    if any(k in overrides for k in ("tx_min_freq", "tx_max_freq", "tx_allow", "tx_deny")) and "park_tx_lo" not in overrides:
        base.pop("park_tx_lo", None)
    return base


def _config(**overrides) -> dict:
    wf = _encode_iq(np.full(64, 1000 + 500j))
    base = {
        "sample_rate": 2_000_000,
        "slot_samples": 4096,
        "channels": [915_000_000],
        "tx_gain_db": -20.0,
        "rx_gain_db": 30.0,
        "waveforms": {"p0": wf},
        "schedule": "t0:p0 r0 i",
        "repeat": 1,
    }
    base.update(overrides)
    return base


def test_adapter_package_has_no_server_or_host_imports():
    pkg_dir = Path(pluto_fastslot.__file__).parent
    for py_file in sorted(pkg_dir.glob("*.py")):
        tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith(("remoteRF_server", "remoteRF_host"))
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith(("remoteRF_server", "remoteRF_host"))


def test_valid_configuration_normalizes_to_plain_json():
    limits = MappingProxyType(_limits())
    norm = validate_configuration("slotted", _config(), device_limits=limits)
    assert norm["sample_rate"] == 2_000_000
    assert norm["slot_samples"] == 4096
    assert norm["slot_period_us"] == 2048
    assert norm["channels"] == [915_000_000]
    assert norm["tx_gain_db"] == -20.0
    assert norm["rx_gain_db"] == 30.0
    assert norm["schedule"] == "t0:p0 r0 i"
    assert norm["repeat"] == 1
    assert norm["lbt_threshold_db"] == -60.0
    assert norm["detect"] is False
    assert object_data(norm, max_bytes=MAX_REQUEST_BYTES) == norm


def test_default_slot_period_rounds_up():
    norm = validate_configuration(
        "slotted",
        _config(sample_rate=3_000_000, slot_samples=4096),
        device_limits=_limits(),
    )
    # 4096 / 3e6 = 1365.333... us -> rounds up to 1366
    assert norm["slot_period_us"] == 1366
    with pytest.raises(ValueError, match="slot_period_us"):
        validate_configuration(
            "slotted",
            _config(sample_rate=3_000_000, slot_samples=4096, slot_period_us=1365),
            device_limits=_limits(),
        )


def test_serialize_limits_roundtrip_matches():
    raw = _limits(
        rx_min_freq=904e6,
        rx_max_freq=926e6,
        tx_deny=((910e6, 911e6),),
        tx_allowed_channels=[0],
        max_sample_rate=10e6,
        tx_max_buffer_samples=8192,
        admin_group_override=True,
    )
    serialized = serialize_device_limits(raw)
    assert "admin_group_override" not in serialized
    assert "_freq_limits" not in serialized
    norm = validate_configuration("slotted", _config(), device_limits=serialized)
    assert norm["channels"] == [915_000_000]

    # Hardware-bounds roundtrip matches None exactly.
    hw_serialized = serialize_device_limits(None)
    assert parse_device_limits(hw_serialized) == parse_device_limits(None)
    assert parse_device_limits(serialize_device_limits({})) == parse_device_limits(None)


@pytest.mark.parametrize("limits", [
    "bad",
    123,
    [],
    {1: 2},
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6},  # TX range without tx_max_gain_db
    {"tx_allow": [[902e6, 928e6]]},  # tx_allow without tx_max_gain_db
    {"tx_deny": [[910e6, 912e6]]},  # tx_deny without tx_max_gain_db
    {"tx_max_gain_db": -10.0},  # tx_max_gain_db without TX freq range
    {"tx_max_gain_db": None},  # invalid tx_max_gain_db without TX freq range
    {"_freq_limits": FreqLimits(tx=DirectionFreqLimits(allow=((902e6, 928e6),)))},  # TX range without gain cap
    {"_freq_limits": "bad"},
    {"tx_deny": [[910e6, 912e6]], "tx_max_gain_db": -10.0},  # deny only, no allow range
    {"tx_allow": [], "tx_max_gain_db": -10.0},  # empty allow range
    {"tx_min_freq": 902e6, "tx_max_gain_db": -10.0},  # missing max
    {"tx_min_freq": 928e6, "tx_max_freq": 902e6, "tx_max_gain_db": -10.0},  # inverted
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": True},
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": 1.0},
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": -90.0},
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": float("nan")},
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": -10.0, "tx_enabled": "yes"},
    {"tx_enabled": "yes"},
    {"max_sample_rate": 100e6},
    {"tx_max_buffer_samples": 0},
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": -10.0, "admin_group_override": True, "tx_max_buffer_samples": 0},
])
def test_fail_closed_on_malformed_or_partial_limits(limits):
    with pytest.raises(ValueError):
        validate_configuration("slotted", _config(), device_limits=limits)


@pytest.mark.parametrize("no_lockouts", [
    None,
    {},
    MappingProxyType({}),
    {"admin_group_override": True},
])
def test_hardware_bounds_when_no_tx_lockouts_configured(no_lockouts):
    # Exact AD9363 edges with 2 MS/s: 326 MHz (325..327) and 3799 MHz (3798..3800) allowed.
    norm = validate_configuration(
        "slotted",
        _config(
            sample_rate=2_000_000,
            channels=[int(HW_MIN_LO_HZ) + 1_000_000, int(HW_MAX_LO_HZ) - 1_000_000],
            tx_gain_db=0.0,
        ),
        device_limits=no_lockouts,
    )
    assert norm["channels"] == [326_000_000, 3_799_000_000]
    assert norm["tx_gain_db"] == 0.0

    # 1 Hz outside lower/upper hardware band edges refused for BOTH TX and RX-only schedules.
    for sched in ("t0:p0", "r0"):
        for bad_lo in (325_999_999, 3_799_000_001):
            with pytest.raises(ValueError, match="refused"):
                validate_configuration(
                    "slotted",
                    _config(sample_rate=2_000_000, channels=[bad_lo], schedule=sched),
                    device_limits=no_lockouts,
                )

    # TX gain hardware bounds: -89.75..0 dB allowed; outside refused.
    validate_configuration("slotted", _config(tx_gain_db=-89.75), device_limits=no_lockouts)
    validate_configuration("slotted", _config(tx_gain_db=0.0), device_limits=no_lockouts)
    for bad_gain in (-89.76, 0.01, 0.25):
        with pytest.raises(ValueError, match="TX gain"):
            validate_configuration("slotted", _config(tx_gain_db=bad_gain), device_limits=no_lockouts)

    # Sample rate hardware bounds: 521e3..20e6 allowed; outside refused.
    validate_configuration(
        "slotted",
        _config(sample_rate=521_000, slot_period_us=10_000, channels=[2_450_000_000]),
        device_limits=no_lockouts,
    )
    validate_configuration(
        "slotted",
        _config(sample_rate=20_000_000, channels=[2_450_000_000]),
        device_limits=no_lockouts,
    )
    for bad_sr in (520_999, 20_000_001):
        with pytest.raises(ValueError, match="sample_rate"):
            validate_configuration(
                "slotted",
                _config(sample_rate=bad_sr, slot_period_us=10_000, channels=[2_450_000_000]),
                device_limits=no_lockouts,
            )


def test_hardware_bounds_still_enforce_rx_lockouts_tx_disabled_and_rate_cap():
    # RX-only lockout with no TX range / gain cap still restricts RX band inside hardware bounds.
    rx_only_lockout = {"rx_min_freq": 905e6, "rx_max_freq": 925e6}
    validate_configuration(
        "slotted",
        _config(sample_rate=2_000_000, channels=[915_000_000], tx_gain_db=0.0),
        device_limits=rx_only_lockout,
    )
    with pytest.raises(ValueError, match="RX refused"):
        validate_configuration(
            "slotted",
            _config(sample_rate=2_000_000, channels=[905_999_999]),
            device_limits=rx_only_lockout,
        )

    # tx_enabled=False without TX range / gain cap still blocks TX and allows RX within HW bounds.
    rx_dev = {"tx_enabled": False}
    with pytest.raises(ValueError, match="TX is disabled"):
        validate_configuration("slotted", _config(schedule="t0:p0"), device_limits=rx_dev)
    validate_configuration(
        "slotted", _config(schedule="r0 i", channels=[2_450_000_000]), device_limits=rx_dev
    )
    with pytest.raises(ValueError, match="refused"):
        validate_configuration(
            "slotted", _config(schedule="r0", channels=[325_999_999]), device_limits=rx_dev
        )

    # Without TX lockouts, sample rate stays capped at 20 MS/s even if max_sample_rate=40 MS/s,
    # and respects tighter max_sample_rate values.
    with pytest.raises(ValueError, match="sample_rate"):
        validate_configuration(
            "slotted",
            _config(sample_rate=20_000_001, channels=[2_450_000_000]),
            device_limits={"max_sample_rate": 40_000_000},
        )
    with pytest.raises(ValueError, match="sample_rate"):
        validate_configuration(
            "slotted",
            _config(sample_rate=5_000_001, channels=[2_450_000_000]),
            device_limits={"max_sample_rate": 5_000_000},
        )


def test_admin_group_override_never_bypasses():
    limits = _limits(admin_group_override=True, tx_max_gain_db=-10.0)
    with pytest.raises(ValueError, match="TX gain"):
        validate_configuration("slotted", _config(tx_gain_db=-5.0), device_limits=limits)
    with pytest.raises(ValueError, match="TX refused"):
        validate_configuration("slotted", _config(channels=[902_999_999]), device_limits=limits)
    limits_rx_only = _limits(admin_group_override=True, tx_enabled=False)
    with pytest.raises(ValueError, match="disabled"):
        validate_configuration("slotted", _config(schedule="t0:p0"), device_limits=limits_rx_only)


def test_band_edges_exact_and_1hz_over_both_sides():
    # TX range [902, 928] MHz, sample_rate 2 MHz -> half-band 1 MHz.
    # Valid LO edges: 903_000_000 and 927_000_000.
    limits = _limits(tx_min_freq=902_000_000, tx_max_freq=928_000_000)
    norm = validate_configuration(
        "slotted",
        _config(sample_rate=2_000_000, channels=[903_000_000, 927_000_000]),
        device_limits=limits,
    )
    assert norm["channels"] == [903_000_000, 927_000_000]

    # 1 Hz over lower TX edge
    with pytest.raises(ValueError, match="TX refused"):
        validate_configuration(
            "slotted",
            _config(sample_rate=2_000_000, channels=[902_999_999]),
            device_limits=limits,
        )
    # 1 Hz over upper TX edge
    with pytest.raises(ValueError, match="TX refused"):
        validate_configuration(
            "slotted",
            _config(sample_rate=2_000_000, channels=[927_000_001]),
            device_limits=limits,
        )


def test_rx_band_edges_and_deny_ranges():
    limits = _limits(
        tx_min_freq=902_000_000,
        tx_max_freq=928_000_000,
        rx_min_freq=905_000_000,
        rx_max_freq=925_000_000,
    )
    # Exact RX edges with 2 MHz sample_rate -> 906 MHz and 924 MHz OK.
    norm = validate_configuration(
        "slotted",
        _config(sample_rate=2_000_000, channels=[906_000_000, 924_000_000]),
        device_limits=limits,
    )
    assert norm["channels"] == [906_000_000, 924_000_000]

    # Inside TX range, 1 Hz over lower/upper RX edges -> refused.
    for bad_lo in (905_999_999, 924_000_001):
        with pytest.raises(ValueError, match="RX refused"):
            validate_configuration(
                "slotted",
                _config(sample_rate=2_000_000, channels=[bad_lo]),
                device_limits=limits,
            )

    # Touching tx_deny edge -> refused (mirrors DirectionFreqLimits.allows_band)
    deny_limits = _limits(
        tx_allow=((902_000_000, 928_000_000),),
        tx_deny=((914_000_000, 916_000_000),),
    )
    with pytest.raises(ValueError, match="TX refused"):
        validate_configuration(
            "slotted",
            _config(sample_rate=2_000_000, channels=[913_000_000]),
            device_limits=deny_limits,
        )
    # 1 Hz clear of deny edge -> OK
    validate_configuration(
        "slotted",
        _config(sample_rate=2_000_000, channels=[912_999_999]),
        device_limits=deny_limits,
    )


def test_tx_gain_cap_snapping_and_quantization():
    assert snap_tx_gain_cap_db(-10.1) == -10.25
    assert quantize_tx_gain_db(-10.2) == -10.0

    # Cap -10.1 snaps down to -10.25 dB.
    limits = _limits(tx_max_gain_db=-10.1)
    # -10.25 OK; -10.2 quantizes up to -10.0 > -10.25 -> refused!
    validate_configuration("slotted", _config(tx_gain_db=-10.25), device_limits=limits)
    with pytest.raises(ValueError, match="TX gain"):
        validate_configuration("slotted", _config(tx_gain_db=-10.2), device_limits=limits)
    with pytest.raises(ValueError, match="TX gain"):
        validate_configuration("slotted", _config(tx_gain_db=-9.75), device_limits=limits)
    # Minimum TX gain -89.75 OK; below refused.
    validate_configuration("slotted", _config(tx_gain_db=-89.75), device_limits=limits)
    with pytest.raises(ValueError, match="TX gain"):
        validate_configuration("slotted", _config(tx_gain_db=-89.76), device_limits=limits)


@pytest.mark.parametrize("bad_rx", [-0.1, 73.1, True, float("nan")])
def test_rx_gain_bounds(bad_rx):
    with pytest.raises(ValueError, match="rx_gain_db"):
        validate_configuration("slotted", _config(rx_gain_db=bad_rx), device_limits=_limits())


def test_tx_enabled_false_refuses_tx_and_lbt_but_allows_rx_only():
    limits = _limits(tx_enabled=False)
    for sched in ("t0:p0", "r0 t0:p0", "l0:p0"):
        with pytest.raises(ValueError, match="TX is disabled"):
            validate_configuration("slotted", _config(schedule=sched), device_limits=limits)

    # RX-only schedule (even with reference waveforms for detect) is allowed.
    norm = validate_configuration(
        "slotted",
        _config(schedule="r0 i", detect=True),
        device_limits=limits,
    )
    assert norm["schedule"] == "r0 i"
    assert norm["detect"] is True


def test_tx_allowed_channels():
    # Channel 0 disallowed -> TX and LBT refused; channel 0 allowed -> OK.
    limits_no_0 = _limits(tx_allowed_channels=[1])
    for sched in ("t0:p0", "l0:p0"):
        with pytest.raises(ValueError, match="TX channel 0"):
            validate_configuration("slotted", _config(schedule=sched), device_limits=limits_no_0)
    validate_configuration("slotted", _config(schedule="r0 i"), device_limits=limits_no_0)

    limits_ok = _limits(tx_allowed_channels=[0])
    validate_configuration("slotted", _config(schedule="t0:p0"), device_limits=limits_ok)


def test_sample_rate_caps_and_default_20m_cap():
    wide = _limits(tx_min_freq=2_400_000_000, tx_max_freq=2_500_000_000)
    # Default cap is 20 MHz when max_sample_rate is absent.
    validate_configuration(
        "slotted", _config(sample_rate=20_000_000, channels=[2_450_000_000]), device_limits=wide
    )
    with pytest.raises(ValueError, match="sample_rate"):
        validate_configuration(
            "slotted", _config(sample_rate=20_000_001, channels=[2_450_000_000]), device_limits=wide
        )
    # Below Pluto's 521 kS/s minimum refused.
    with pytest.raises(ValueError, match="sample_rate"):
        validate_configuration(
            "slotted", _config(sample_rate=520_999, channels=[2_450_000_000]), device_limits=wide
        )
    # Explicit max_sample_rate above 20 MHz up to 61.44 MHz honored; above limit refused.
    wide_40 = _limits(
        tx_min_freq=2_400_000_000, tx_max_freq=2_500_000_000, max_sample_rate=40_000_000
    )
    validate_configuration(
        "slotted", _config(sample_rate=40_000_000, channels=[2_450_000_000]), device_limits=wide_40
    )
    with pytest.raises(ValueError, match="sample_rate"):
        validate_configuration(
            "slotted", _config(sample_rate=40_000_001, channels=[2_450_000_000]), device_limits=wide_40
        )
    # Explicit max_sample_rate below 20 MHz honored.
    tight = _limits(max_sample_rate=1_000_000)
    with pytest.raises(ValueError, match="sample_rate"):
        validate_configuration("slotted", _config(sample_rate=1_000_001), device_limits=tight)


def test_buffer_cap_vs_slot_samples():
    limits = _limits(tx_max_buffer_samples=2048)
    validate_configuration("slotted", _config(slot_samples=2048), device_limits=limits)
    with pytest.raises(ValueError, match="tx_max_buffer_samples"):
        validate_configuration("slotted", _config(slot_samples=2049), device_limits=limits)

    with pytest.raises(ValueError, match="slot_samples"):
        validate_configuration("slotted", _config(slot_samples=511), device_limits=_limits())
    with pytest.raises(ValueError, match="slot_samples"):
        validate_configuration("slotted", _config(slot_samples=65537), device_limits=_limits())


def test_channels_count_limits():
    eight = [905_000_000 + i * 2_000_000 for i in range(8)]
    norm = validate_configuration("slotted", _config(channels=eight), device_limits=_limits())
    assert len(norm["channels"]) == 8

    nine = [905_000_000 + i * 2_000_000 for i in range(9)]
    with pytest.raises(ValueError, match="channels"):
        validate_configuration("slotted", _config(channels=nine), device_limits=_limits())
    with pytest.raises(ValueError, match="channels"):
        validate_configuration("slotted", _config(channels=[]), device_limits=_limits())


@pytest.mark.parametrize("bad_sched", [
    "",
    "   ",
    "x0",
    "r",
    "r8",
    "r1",  # only 1 channel configured
    "r00",
    "r0:p0",
    "t0",
    "t0:",
    "t0:missing",
    "t1:p0",  # channel 1 out of range
    "t8:p0",
    "t0:p0:extra",
    "T0:p0",
    "l0",
    "l0:",
    "l0:missing",
    "l1:p0",
    "i0",
    "idle",
    "r0\nt0:p0",
    "r0\tt0:p0",
    " ".join(["i"] * 4097),
])
def test_schedule_token_grammar_errors(bad_sched):
    with pytest.raises(ValueError):
        validate_configuration("slotted", _config(schedule=bad_sched), device_limits=_limits())


def test_waveform_size_name_base64_and_amplitude_errors():
    wf = _encode_iq(np.full(8, 100 + 100j))
    for bad_name in ("", "UPPER", "bad-name", "a" * 17, "bad space"):
        with pytest.raises(ValueError, match="waveform name"):
            validate_configuration(
                "slotted",
                _config(waveforms={bad_name: wf}, schedule="i"),
                device_limits=_limits(),
            )

    five = {f"w{i}": wf for i in range(5)}
    with pytest.raises(ValueError, match="at most 4"):
        validate_configuration("slotted", _config(waveforms=five, schedule="i"), device_limits=_limits())

    for bad_b64 in ("!!!notbase64!!!", "", base64.b64encode(b"\x01\x02").decode("ascii")):
        with pytest.raises(ValueError):
            validate_configuration(
                "slotted",
                _config(waveforms={"p0": bad_b64}, schedule="i"),
                device_limits=_limits(),
            )

    too_long = _encode_iq(np.zeros(513))
    with pytest.raises(ValueError, match="waveform length"):
        validate_configuration(
            "slotted",
            _config(slot_samples=512, waveforms={"p0": too_long}, schedule="i"),
            device_limits=_limits(),
        )

    big_wf = _encode_iq(np.zeros(20_000))
    assert len(big_wf) > MAX_WAVEFORMS_B64_BYTES
    with pytest.raises(ValueError, match="base64"):
        validate_configuration(
            "slotted",
            _config(slot_samples=32768, waveforms={"p0": big_wf}, schedule="i"),
            device_limits=_limits(),
        )

    edge_ok = _encode_iq(np.array([MAX_IQ_AMPLITUDE - 1j * MAX_IQ_AMPLITUDE, -MAX_IQ_AMPLITUDE + 1j * MAX_IQ_AMPLITUDE]))
    validate_configuration(
        "slotted", _config(waveforms={"p0": edge_ok}, schedule="t0:p0"), device_limits=_limits()
    )
    for bad_pair in ((16385, 0), (0, -16385), (-32768, 0), (0, 32767)):
        raw = np.array(bad_pair, dtype="<i2").tobytes()
        bad_b64 = base64.b64encode(raw).decode("ascii")
        with pytest.raises(ValueError, match="16384"):
            validate_configuration(
                "slotted", _config(waveforms={"p0": bad_b64}, schedule="t0:p0"), device_limits=_limits()
            )


def test_slot_count_and_duration_caps():
    lbt_100 = " ".join(["l0:p0"] * 100)
    validate_configuration(
        "slotted",
        _config(
            sample_rate=20_000_000,
            slot_samples=512,
            slot_period_us=100,
            channels=[2_450_000_000],
            schedule=lbt_100,
            repeat=1000,
        ),
        device_limits=_limits(tx_min_freq=2_400_000_000, tx_max_freq=2_500_000_000),
        action_timeout_s=30.0,
    )
    with pytest.raises(ValueError, match="200000"):
        validate_configuration(
            "slotted",
            _config(
                sample_rate=20_000_000,
                slot_samples=512,
                slot_period_us=100,
                channels=[2_450_000_000],
                schedule=lbt_100,
                repeat=1001,
            ),
            device_limits=_limits(tx_min_freq=2_400_000_000, tx_max_freq=2_500_000_000),
            action_timeout_s=60.0,
        )

    validate_configuration(
        "slotted",
        _config(slot_period_us=5000, schedule="i", repeat=1000),
        device_limits=_limits(),
        action_timeout_s=10.0,
    )
    with pytest.raises(ValueError, match="duration"):
        validate_configuration(
            "slotted",
            _config(slot_period_us=5001, schedule="i", repeat=1000),
            device_limits=_limits(),
            action_timeout_s=10.0,
        )
    with pytest.raises(ValueError, match="margin"):
        validate_configuration("slotted", _config(), device_limits=_limits(), action_timeout_s=5.0)


@pytest.mark.parametrize("extra_key", ["uri", "path", "executable", "env", "serial"])
def test_remote_request_cannot_name_uri_path_executable_or_env(extra_key):
    with pytest.raises(ValueError, match="unknown configuration"):
        validate_configuration(
            "slotted", _config(**{extra_key: "injected"}), device_limits=_limits()
        )


@pytest.mark.parametrize("bad_selector", [
    None,
    {},
    {"serial": "104473f6"},
    {"uri": "ip:192.168.4.101"},
    {"serial": "104473f6", "uri": "ip:192.168.4.101", "extra": "1"},
    {"serial": "104473f6", "uri": "usb:1.2.3"},
    {"serial": "104473f6", "uri": "ip:pluto.local"},
    {"serial": "104473f6", "uri": "ip:192.168.4.101:30431"},
    {"serial": "104473f6", "uri": "ip:999.168.4.101"},
    {"serial": "104473f6", "uri": "ip:192.168.4.101\n"},
    {"serial": "bad,serial", "uri": "ip:192.168.4.101"},
    {"serial": "", "uri": "ip:192.168.4.101"},
])
def test_selector_validation(bad_selector):
    with pytest.raises(ValueError):
        validate_selector(bad_selector)


def test_selector_valid():
    assert validate_selector({"serial": "10447392da110010f9ff", "uri": "ip:192.168.4.101"}) == {
        "serial": "10447392da110010f9ff",
        "uri": "ip:192.168.4.101",
    }


@pytest.mark.parametrize("bad_limits", [
    {"tx_enable": False},  # typo for tx_enabled must fail closed, never hardware defaults
    {"TX_MIN_FREQ": 902e6, "TX_MAX_FREQ": 928e6, "TX_MAX_GAIN_DB": -30.0},  # uppercase keys
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": -10.0, "unknown_key": 1},
    {"_freq_limits": None},
    {"max_sample_rate": None},
    {"tx_max_buffer_samples": None},
    {"tx_allowed_channels": None},
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": -10.0, "max_sample_rate": None},
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": -10.0, "tx_max_buffer_samples": None},
    {"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": -10.0, "tx_allowed_channels": None},
])
def test_parse_device_limits_rejects_unknown_keys_and_explicit_none(bad_limits):
    with pytest.raises(ValueError):
        parse_device_limits(bad_limits)
    with pytest.raises(ValueError):
        validate_configuration("slotted", _config(), device_limits=bad_limits)


def _closed_loop_config(**overrides) -> dict:
    key_b64 = base64.b64encode(bytes(range(32))).decode("ascii")
    base = {
        "sample_rate": 2_000_000,
        "slot_samples": 4096,
        "slot_period_us": 10_000,
        "channels": [915_000_000, 920_000_000],
        "tx_gain_db": -20.0,
        "rx_gain_db": 30.0,
        "max_slots": 100,
        "controller": {"host": "127.0.0.1", "port": 9999, "key_b64": key_b64},
    }
    base.update(overrides)
    return base


def test_pluto_fastslot_adapter_options_validation_and_roundtrip():
    defaults = parse_adapter_options(None)
    assert defaults.tx_duty_max_per_100 == 50
    assert defaults.closed_loop_peers == ()
    assert defaults.closed_loop_heartbeat_max_ms == 1000
    assert parse_adapter_options({}) == defaults

    # Accepts frozen MappingProxyType + tuple peers, IPv4 & IPv6 CIDRs (strict=False).
    opts_raw = MappingProxyType({
        "tx_duty_max_per_100": 35,
        "closed_loop_peers": ("127.0.0.1/8", "::1/128", "10.20.30.40/24"),
        "closed_loop_heartbeat_max_ms": 2500,
    })
    parsed = parse_adapter_options(opts_raw)
    assert parsed.tx_duty_max_per_100 == 35
    assert len(parsed.closed_loop_peers) == 3
    assert parsed.closed_loop_heartbeat_max_ms == 2500
    assert parse_adapter_options(serialize_adapter_options(opts_raw)) == parsed

    # Exactly 16 peers allowed; 17 refused.
    parse_adapter_options({"closed_loop_peers": [f"10.0.{i}.0/24" for i in range(16)]})
    with pytest.raises(IntegrationError) as exc17:
        parse_adapter_options({"closed_loop_peers": [f"10.0.{i}.0/24" for i in range(17)]})
    assert exc17.value.code == "invalid_configuration"


@pytest.mark.parametrize("bad_opts", [
    "not-a-mapping",
    [],
    {1: 2},
    {"unknown_key": 1},
    {"tx_duty_max_per_100": 0},
    {"tx_duty_max_per_100": 101},
    {"tx_duty_max_per_100": True},
    {"tx_duty_max_per_100": 50.0},
    {"tx_duty_max_per_100": "50"},
    {"closed_loop_peers": "127.0.0.0/8"},
    {"closed_loop_peers": [123]},
    {"closed_loop_peers": ["not-a-cidr"]},
    {"closed_loop_peers": [" 127.0.0.0/8"]},
    {"closed_loop_peers": ["fe80::1%eth0/64"]},
    {"closed_loop_heartbeat_max_ms": 49},
    {"closed_loop_heartbeat_max_ms": 5001},
    {"closed_loop_heartbeat_max_ms": False},
    {"closed_loop_heartbeat_max_ms": 1000.0},
])
def test_pluto_fastslot_bad_adapter_options_refuse_invalid_configuration(bad_opts):
    with pytest.raises(IntegrationError) as exc:
        parse_adapter_options(bad_opts)
    assert exc.value.code == "invalid_configuration"
    with pytest.raises(IntegrationError) as exc2:
        validate_configuration("slotted", _config(), device_limits=_limits(), adapter_options=bad_opts)
    assert exc2.value.code == "invalid_configuration"


def test_static_duty_validation_window_edges_wrap_and_lbt():
    # Default 50% keeps t0:p0 r0 t1:p0 r1 valid across repeats.
    validate_configuration(
        "slotted",
        _config(channels=[915_000_000, 920_000_000], schedule="t0:p0 r0 t1:p0 r1", repeat=50),
        device_limits=_limits(),
    )

    # Exact 50 TX in 100 slots valid; 50 TX + 49 idle repeated hits 51/100 across boundary -> refused.
    ok_50_50 = " ".join(["t0:p0"] * 50 + ["i"] * 50)
    validate_configuration("slotted", _config(schedule=ok_50_50, repeat=3), device_limits=_limits())
    bad_50_49 = " ".join(["t0:p0"] * 50 + ["i"] * 49)
    with pytest.raises(ValueError, match="tx_duty"):
        validate_configuration("slotted", _config(schedule=bad_50_49, repeat=2), device_limits=_limits())

    # Wrap across repeat boundary: 30 TX + 50 idle + 30 TX is valid for repeat=1 (max 50/100),
    # but repeat=2 puts 60 consecutive TX slots across the boundary -> refused!
    wrap_sched = " ".join(["t0:p0"] * 30 + ["i"] * 50 + ["t0:p0"] * 30)
    validate_configuration("slotted", _config(schedule=wrap_sched, repeat=1), device_limits=_limits())
    with pytest.raises(ValueError, match="tx_duty"):
        validate_configuration("slotted", _config(schedule=wrap_sched, repeat=2), device_limits=_limits())

    # Short schedules (<100 slots): 50 TX allowed, 51 TX refused.
    validate_configuration("slotted", _config(schedule=" ".join(["t0:p0"] * 50), repeat=1), device_limits=_limits())
    with pytest.raises(ValueError, match="tx_duty"):
        validate_configuration("slotted", _config(schedule=" ".join(["t0:p0"] * 51), repeat=1), device_limits=_limits())

    # LBT tokens count as potential TX ([0, 1] per token): 50/100 passes cap 50, fails cap 49.
    validate_configuration(
        "slotted",
        _config(schedule="l0:p0", repeat=100),
        device_limits=_limits(),
        adapter_options={"tx_duty_max_per_100": 50},
    )
    with pytest.raises(ValueError, match="tx_duty"):
        validate_configuration(
            "slotted",
            _config(schedule="l0:p0", repeat=100),
            device_limits=_limits(),
            adapter_options={"tx_duty_max_per_100": 49},
        )

    # Effective cap = min(operator, run config): config can tighten, NEVER loosen operator cap.
    with pytest.raises(ValueError, match="tx_duty"):
        validate_configuration(
            "slotted",
            _config(schedule=" ".join(["t0:p0"] * 21), tx_duty_max_per_100=20),
            device_limits=_limits(),
            adapter_options={"tx_duty_max_per_100": 50},
        )
    with pytest.raises(ValueError, match="tx_duty"):
        validate_configuration(
            "slotted",
            _config(schedule=" ".join(["t0:p0"] * 21), tx_duty_max_per_100=80),
            device_limits=_limits(),
            adapter_options={"tx_duty_max_per_100": 20},
        )
    for bad_duty in (0, 101, True, 25.0, "25"):
        with pytest.raises(ValueError, match="tx_duty_max_per_100"):
            validate_configuration("slotted", _config(tx_duty_max_per_100=bad_duty), device_limits=_limits())


def test_start_at_unix_ms_validation_both_profiles():
    fixed_now = 1_750_000_000.0
    now_ms = int(fixed_now * 1000)
    cl_opts = {"closed_loop_peers": ["127.0.0.0/8"]}

    # Valid future within 60 s and action budget accepted in both profiles.
    n_slot = validate_configuration(
        "slotted",
        _config(start_at_unix_ms=now_ms + 5_000),
        device_limits=_limits(),
        wall_clock=lambda: fixed_now,
    )
    assert n_slot["start_at_unix_ms"] == now_ms + 5_000

    # Exact +60 s cap succeeds when action_timeout_s leaves enough budget.
    n_cl = validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(start_at_unix_ms=now_ms + 60_000),
        device_limits=_limits(),
        action_timeout_s=90.0,
        adapter_options=cl_opts,
        wall_clock=lambda: fixed_now,
    )
    assert n_cl["start_at_unix_ms"] == now_ms + 60_000

    # Explicit None clears/omits start_at_unix_ms in both profiles.
    n_slot_none = validate_configuration(
        "slotted",
        _config(start_at_unix_ms=None),
        device_limits=_limits(),
        wall_clock=lambda: fixed_now,
    )
    assert "start_at_unix_ms" not in n_slot_none
    n_cl_none = validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(start_at_unix_ms=None),
        device_limits=_limits(),
        adapter_options=cl_opts,
        wall_clock=lambda: fixed_now,
    )
    assert "start_at_unix_ms" not in n_cl_none

    # check_start_at_clock=False skips wall-clock expiry/lead checks but still validates type & positivity.
    n_startup = validate_configuration(
        "slotted",
        _config(start_at_unix_ms=now_ms - 5_000),
        device_limits=_limits(),
        wall_clock=lambda: fixed_now,
        check_start_at_clock=False,
    )
    assert n_startup["start_at_unix_ms"] == now_ms - 5_000
    for bad_static in (0, -1, True, 123.5, "12345"):
        with pytest.raises(ValueError, match="start_at_unix_ms"):
            validate_configuration(
                "slotted",
                _config(start_at_unix_ms=bad_static),
                device_limits=_limits(),
                check_start_at_clock=False,
            )

    # Past (<= now) and >60 s future and non-int rejected in both profiles.
    for bad_ts in (now_ms, now_ms - 1, now_ms + 60_001, float(now_ms + 1000), True, "12345"):
        with pytest.raises(ValueError, match="start_at_unix_ms"):
            validate_configuration(
                "slotted",
                _config(start_at_unix_ms=bad_ts),
                device_limits=_limits(),
                action_timeout_s=90.0,
                wall_clock=lambda: fixed_now,
            )
        with pytest.raises(ValueError, match="start_at_unix_ms"):
            validate_configuration(
                CLOSED_LOOP_PROFILE,
                _closed_loop_config(start_at_unix_ms=bad_ts),
                device_limits=_limits(),
                action_timeout_s=90.0,
                adapter_options=cl_opts,
                wall_clock=lambda: fixed_now,
            )


def test_action_budget_includes_start_at_wait_and_closed_loop_handshake():
    fixed_now = 1_750_000_000.0
    now_ms = int(fixed_now * 1000)
    cl_opts = {"closed_loop_peers": ["127.0.0.0/8"]}

    # Slotted with default 30 s timeout -> 25 s budget:
    # 20 s start_at wait + 5 s slots = 25 s passes; 20 s wait + 10 s slots = 30 s refused;
    # 26 s wait alone refused even for a single slot.
    validate_configuration(
        "slotted",
        _config(schedule="i", slot_period_us=1_000_000, repeat=5, start_at_unix_ms=now_ms + 20_000),
        device_limits=_limits(),
        action_timeout_s=30.0,
        wall_clock=lambda: fixed_now,
    )
    with pytest.raises(ValueError, match="action budget"):
        validate_configuration(
            "slotted",
            _config(schedule="t0:p0 i", slot_period_us=1_000_000, repeat=5, start_at_unix_ms=now_ms + 20_000),
            device_limits=_limits(),
            action_timeout_s=30.0,
            wall_clock=lambda: fixed_now,
        )
    with pytest.raises(ValueError, match="action budget"):
        validate_configuration(
            "slotted",
            _config(schedule="i", slot_period_us=5000, repeat=1, start_at_unix_ms=now_ms + 26_000),
            device_limits=_limits(),
            action_timeout_s=30.0,
            wall_clock=lambda: fixed_now,
        )

    # closed_loop with default 30 s timeout -> 25 s budget, HELLO handshake bound = 5 s:
    # No start_at: 20 s slots fits (5 + 20 = 25 s); 20.01 s / 24 s refused.
    validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(max_slots=2000, slot_period_us=10_000),
        device_limits=_limits(),
        action_timeout_s=30.0,
        adapter_options=cl_opts,
        wall_clock=lambda: fixed_now,
    )
    with pytest.raises(ValueError, match="action budget"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(max_slots=2001, slot_period_us=10_000),
            device_limits=_limits(),
            action_timeout_s=30.0,
            adapter_options=cl_opts,
            wall_clock=lambda: fixed_now,
        )
    with pytest.raises(ValueError, match="action budget"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(max_slots=2400, slot_period_us=10_000),
            device_limits=_limits(),
            action_timeout_s=30.0,
            adapter_options=cl_opts,
            wall_clock=lambda: fixed_now,
        )

    # closed_loop with start_at_unix_ms: pre-slot overhead is max(HELLO_TIMEOUT_S=5 s, wait_s).
    # 20 s wait + 5 s slots = 25 s fits; 20 s wait + 6 s slots = 26 s refused.
    validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(max_slots=500, slot_period_us=10_000, start_at_unix_ms=now_ms + 20_000),
        device_limits=_limits(),
        action_timeout_s=30.0,
        adapter_options=cl_opts,
        wall_clock=lambda: fixed_now,
    )
    with pytest.raises(ValueError, match="action budget"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(max_slots=600, slot_period_us=10_000, start_at_unix_ms=now_ms + 20_000),
            device_limits=_limits(),
            action_timeout_s=30.0,
            adapter_options=cl_opts,
            wall_clock=lambda: fixed_now,
        )
    # 2 s wait + 20.01 s slots exceeds 25 s because handshake alone can take up to 5 s.
    with pytest.raises(ValueError, match="action budget"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(max_slots=2001, slot_period_us=10_000, start_at_unix_ms=now_ms + 2_000),
            device_limits=_limits(),
            action_timeout_s=30.0,
            adapter_options=cl_opts,
            wall_clock=lambda: fixed_now,
        )


def test_closed_loop_validation_peers_and_fields():
    # Without operator peers -> closed_loop_disabled.
    with pytest.raises(IntegrationError) as exc_disabled:
        validate_configuration(
            CLOSED_LOOP_PROFILE, _closed_loop_config(), device_limits=_limits(), adapter_options={}
        )
    assert exc_disabled.value.code == "closed_loop_disabled"

    # Peer outside allowlist -> closed_loop_peer_denied.
    with pytest.raises(IntegrationError) as exc_denied:
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(controller={
                "host": "10.0.0.5",
                "port": 9999,
                "key_b64": base64.b64encode(bytes(32)).decode("ascii"),
            }),
            device_limits=_limits(),
            adapter_options={"closed_loop_peers": ["127.0.0.0/8"]},
        )
    assert exc_denied.value.code == "closed_loop_peer_denied"

    # Valid closed_loop normalizes defaults cleanly.
    opts = {"closed_loop_peers": ["127.0.0.0/8", "::1/128"], "closed_loop_heartbeat_max_ms": 500}
    norm = validate_configuration(
        CLOSED_LOOP_PROFILE, _closed_loop_config(), device_limits=_limits(), adapter_options=opts
    )
    assert norm["sps"] == 4
    assert norm["rx_samples"] == 4096
    assert norm["tx_offset_us"] == 0
    assert norm["power_levels_db"] == [0.0]
    assert norm["heartbeat_ms"] == 250
    assert norm["default_action"] == "listen"
    assert object_data(norm, max_bytes=MAX_REQUEST_BYTES) == norm

    # IPv6 peer allowed when inside IPv6 CIDR.
    norm_v6 = validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(controller={
            "host": "0:0:0:0:0:0:0:1",
            "port": 9999,
            "key_b64": base64.b64encode(bytes(32)).decode("ascii"),
        }),
        device_limits=_limits(),
        adapter_options=opts,
    )
    assert norm_v6["controller"]["host"] == "::1"

    # Rejects DNS names, IPv4-mapped IPv6, bad port, wrong key length, bad sps/power/max_slots/heartbeat/default_action.
    good_key = base64.b64encode(bytes(32)).decode("ascii")
    bad_configs = [
        _closed_loop_config(controller={"host": "localhost", "port": 9999, "key_b64": good_key}),
        _closed_loop_config(controller={"host": "::ffff:127.0.0.1", "port": 9999, "key_b64": good_key}),
        _closed_loop_config(controller={"host": "127.0.0.1", "port": 1023, "key_b64": good_key}),
        _closed_loop_config(controller={"host": "127.0.0.1", "port": 65536, "key_b64": good_key}),
        _closed_loop_config(controller={"host": "127.0.0.1", "port": 9999, "key_b64": base64.b64encode(bytes(16)).decode("ascii")}),
        _closed_loop_config(controller={"host": "127.0.0.1", "port": 9999, "key_b64": "not-base64!!!"}),
        _closed_loop_config(sps=1),
        _closed_loop_config(sps=17),
        _closed_loop_config(sps=True),
        _closed_loop_config(power_levels_db=[]),
        _closed_loop_config(power_levels_db=[0.0, -5.0, -10.0, -15.0, -20.0]),
        _closed_loop_config(power_levels_db=[-30.1]),
        _closed_loop_config(power_levels_db=[0.1]),
        _closed_loop_config(max_slots=0),
        _closed_loop_config(max_slots=200_001),
        _closed_loop_config(max_slots=3000, slot_period_us=10_000),  # 30 s > 25 s budget
        _closed_loop_config(heartbeat_ms=49),
        _closed_loop_config(heartbeat_ms=501),  # exceeds operator max 500
        _closed_loop_config(default_action="tx"),
        _closed_loop_config(schedule="t0:p0"),  # unknown field in closed_loop
    ]
    for bad in bad_configs:
        with pytest.raises(ValueError):
            validate_configuration(CLOSED_LOOP_PROFILE, bad, device_limits=_limits(), adapter_options=opts)


def test_closed_loop_rx_samples_and_tx_offset_us_validation():
    opts = {"closed_loop_peers": ["127.0.0.0/8"]}

    # Short TX burst inside wider RX window:
    # rx_samples / sr <= 50% of slot_period_us AND tx_offset_us + slot_samples / sr <= 70% of slot_period_us.
    norm = validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(
            sample_rate=2_000_000,
            slot_samples=2048,   # 1024 us TX burst
            rx_samples=4096,     # 2048 us RX window (exact 50% of 4096 us)
            tx_offset_us=1000,   # 1000 + 1024 = 2024 us (49.4% <= 70% of 4096 us)
            slot_period_us=4096,
        ),
        device_limits=_limits(),
        adapter_options=opts,
    )
    assert norm["slot_samples"] == 2048
    assert norm["rx_samples"] == 4096
    assert norm["tx_offset_us"] == 1000
    assert norm["slot_period_us"] == 4096
    # Re-validating normalized output is idempotent.
    assert validate_configuration(
        CLOSED_LOOP_PROFILE, norm, device_limits=_limits(), adapter_options=opts
    ) == norm

    # Exact range edges for rx_samples: 256 (at sps=2 where min frame=244) and 65536 allowed
    # (independent of tx_max_buffer_samples).
    n_min = validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(sps=2, slot_samples=1024, rx_samples=256, slot_period_us=2000),
        device_limits=_limits(tx_max_buffer_samples=1024),
        adapter_options=opts,
    )
    assert n_min["rx_samples"] == 256
    n_max = validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(
            sample_rate=2_000_000,
            slot_samples=1024,
            rx_samples=65536,     # 32768 us -> exact 50% of 65536 us
            slot_period_us=65536,
            max_slots=10,
        ),
        device_limits=_limits(tx_max_buffer_samples=1024),
        adapter_options=opts,
    )
    assert n_max["rx_samples"] == 65536

    # HW-2 exact 50% RX window boundary (incl. C2b: 12000 samples @ 2 MS/s = 6 ms = 60% in 10 ms slot -> refused).
    validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(sample_rate=2_000_000, slot_samples=4096, rx_samples=10_000, slot_period_us=10_000),
        device_limits=_limits(),
        adapter_options=opts,
    )
    for bad_rx in (10_001, 12_000):
        with pytest.raises(ValueError, match="50%"):
            validate_configuration(
                CLOSED_LOOP_PROFILE,
                _closed_loop_config(sample_rate=2_000_000, slot_samples=4096, rx_samples=bad_rx, slot_period_us=10_000),
                device_limits=_limits(),
                adapter_options=opts,
            )

    # Fractional us RX window: 4096 / 3e6 = 1365.333... us -> 50% cap requires slot_period_us >= 2731.
    validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(sample_rate=3_000_000, slot_samples=1024, rx_samples=4096, slot_period_us=2731),
        device_limits=_limits(),
        adapter_options=opts,
    )
    with pytest.raises(ValueError, match="50%"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(sample_rate=3_000_000, slot_samples=1024, rx_samples=4096, slot_period_us=2730),
            device_limits=_limits(),
            adapter_options=opts,
        )

    # HW-2 exact 70% TX (tx_offset_us + burst duration) boundary:
    # 4096 / 2e6 = 2048 us burst; 70% of 10_000 us = 7000 us -> max tx_offset_us = 4952.
    validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(sample_rate=2_000_000, slot_samples=4096, tx_offset_us=4952, slot_period_us=10_000),
        device_limits=_limits(),
        adapter_options=opts,
    )
    with pytest.raises(ValueError, match="70%"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(sample_rate=2_000_000, slot_samples=4096, tx_offset_us=4953, slot_period_us=10_000),
            device_limits=_limits(),
            adapter_options=opts,
        )

    # Zero tx_offset_us with burst > 70% (small rx_samples so RX passes 50% cap):
    # 7000 / 2e6 = 3500 us = 70.0% of 5000 us -> passes; 7001 / 2e6 = 3500.5 us > 70% -> refused.
    validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(
            sample_rate=2_000_000, slot_samples=7000, rx_samples=1024, tx_offset_us=0, slot_period_us=5000
        ),
        device_limits=_limits(),
        adapter_options=opts,
    )
    with pytest.raises(ValueError, match="70%"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(
                sample_rate=2_000_000, slot_samples=7001, rx_samples=1024, tx_offset_us=0, slot_period_us=5000
            ),
            device_limits=_limits(),
            adapter_options=opts,
        )

    # Fractional us burst duration: 4096 / 3e6 = 1365.333... us; 70% of 3000 us = 2100 us -> max int offset 734.
    validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(
            sample_rate=3_000_000, slot_samples=4096, rx_samples=4096, tx_offset_us=734, slot_period_us=3000
        ),
        device_limits=_limits(),
        adapter_options=opts,
    )
    with pytest.raises(ValueError, match="70%"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(
                sample_rate=3_000_000, slot_samples=4096, rx_samples=4096, tx_offset_us=735, slot_period_us=3000
            ),
            device_limits=_limits(),
            adapter_options=opts,
        )

    # Float tx_offset_us normalized cleanly; exact boundary enforced with float sample_rate too.
    norm_flt = validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(sample_rate=2_000_000, slot_samples=4096, tx_offset_us=4951.5, slot_period_us=10_000),
        device_limits=_limits(),
        adapter_options=opts,
    )
    assert norm_flt["tx_offset_us"] == 4951.5
    with pytest.raises(ValueError, match="70%"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(sample_rate=2_000_000, slot_samples=4096, tx_offset_us=4952.5, slot_period_us=10_000),
            device_limits=_limits(),
            adapter_options=opts,
        )
    with pytest.raises(ValueError, match="50%"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(sample_rate=1_999_999.6, slot_samples=1024, rx_samples=4096, slot_period_us=4096),
            device_limits=_limits(),
            adapter_options=opts,
        )

    # Omitting slot_period_us auto-sizes to satisfy both 50% RX and 70% TX caps and stays idempotent.
    cfg_no_period = _closed_loop_config(sample_rate=2_000_000, slot_samples=1024, rx_samples=4096, tx_offset_us=1000)
    del cfg_no_period["slot_period_us"]
    auto_rx = validate_configuration(CLOSED_LOOP_PROFILE, cfg_no_period, device_limits=_limits(), adapter_options=opts)
    assert auto_rx["slot_period_us"] == 4096  # 2 * 2048 us
    assert validate_configuration(CLOSED_LOOP_PROFILE, auto_rx, device_limits=_limits(), adapter_options=opts) == auto_rx

    cfg_no_period_tx = _closed_loop_config(sample_rate=2_000_000, slot_samples=1024, rx_samples=2048, tx_offset_us=1500)
    del cfg_no_period_tx["slot_period_us"]
    auto_tx = validate_configuration(CLOSED_LOOP_PROFILE, cfg_no_period_tx, device_limits=_limits(), adapter_options=opts)
    assert auto_tx["slot_period_us"] == 2875  # ceil((1500 + 512) * 10 / 7)
    assert validate_configuration(CLOSED_LOOP_PROFILE, auto_tx, device_limits=_limits(), adapter_options=opts) == auto_tx

    # Invalid rx_samples and tx_offset_us values rejected.
    bad_r37 = [
        _closed_loop_config(rx_samples=255),
        _closed_loop_config(rx_samples=65537),
        _closed_loop_config(rx_samples=0),
        _closed_loop_config(rx_samples=-1),
        _closed_loop_config(rx_samples=True),
        _closed_loop_config(rx_samples=4096.0),
        _closed_loop_config(rx_samples="4096"),
        _closed_loop_config(tx_offset_us=-1),
        _closed_loop_config(tx_offset_us=-0.01),
        _closed_loop_config(tx_offset_us=True),
        _closed_loop_config(tx_offset_us="0"),
        _closed_loop_config(tx_offset_us=float("nan")),
        _closed_loop_config(tx_offset_us=float("inf")),
        _closed_loop_config(tx_offset_us=1 << 32),
        _closed_loop_config(rx_samples=6001, slot_period_us=6000),  # > 50% of 6000 us
        _closed_loop_config(tx_offset_us=10_000, slot_period_us=10_000),  # leaves 0 for burst
    ]
    for bad in bad_r37:
        with pytest.raises(ValueError):
            validate_configuration(CLOSED_LOOP_PROFILE, bad, device_limits=_limits(), adapter_options=opts)

    # Slotted profile rejects closed_loop-only R3-7 keys as unknown fields.
    for key_val in ({"rx_samples": 4096}, {"tx_offset_us": 0}):
        with pytest.raises(ValueError, match="unknown configuration field"):
            validate_configuration("slotted", _config(**key_val), device_limits=_limits())


def test_closed_loop_rejects_slot_and_rx_samples_smaller_than_shortest_phy_frame(monkeypatch):
    import sys
    from remoterf_device_core.adapters.pluto_fastslot import phy

    opts = {"closed_loop_peers": ["127.0.0.0/8"]}

    for sps in (5, 8, 16):
        min_n = phy.frame_samples(0, phy.MCS_16QAM, sps)
        assert min_n > 512
        # slot_samples = min_n - 1 refused; min_n accepted.
        with pytest.raises(ValueError, match="slot_samples"):
            validate_configuration(
                CLOSED_LOOP_PROFILE,
                _closed_loop_config(sps=sps, slot_samples=min_n - 1, rx_samples=min_n, slot_period_us=10_000),
                device_limits=_limits(),
                adapter_options=opts,
            )
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(sps=sps, slot_samples=min_n, rx_samples=min_n, slot_period_us=10_000),
            device_limits=_limits(),
            adapter_options=opts,
        )

    for sps in (4, 8, 16):
        min_n = phy.frame_samples(0, phy.MCS_16QAM, sps)
        # rx_samples = min_n - 1 refused; min_n accepted.
        with pytest.raises(ValueError, match="rx_samples"):
            validate_configuration(
                CLOSED_LOOP_PROFILE,
                _closed_loop_config(sps=sps, slot_samples=4096, rx_samples=min_n - 1, slot_period_us=10_000),
                device_limits=_limits(),
                adapter_options=opts,
            )
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(sps=sps, slot_samples=4096, rx_samples=min_n, slot_period_us=10_000),
            device_limits=_limits(),
            adapter_options=opts,
        )

    # Slotted validation still never imports phy.
    monkeypatch.delitem(sys.modules, "remoterf_device_core.adapters.pluto_fastslot.phy", raising=False)
    validate_configuration("slotted", _config(), device_limits=_limits())
    assert "remoterf_device_core.adapters.pluto_fastslot.phy" not in sys.modules


def test_closed_loop_controller_host_usable_unicast_and_peer_cidrs():
    good_key = base64.b64encode(bytes(32)).decode("ascii")
    broad_opts = {
        "closed_loop_peers": [
            "127.0.0.0/8",
            "10.0.0.0/8",
            "100.64.0.0/10",
            "192.168.0.0/16",
            "::1/128",
            "fd7a:115c::/32",
            "2001:db8::/32",
        ]
    }

    # Non-unicast / unusable addresses are refused EVEN WHEN matched by a broad operator CIDR.
    for bad_host in (
        "0.0.0.0",
        "0.1.2.3",
        "224.0.0.1",
        "224.0.0.251",
        "240.0.0.1",
        "255.255.255.255",
        "::",
        "ff02::1",
        "fe80::1",
        "100::1",
        "::ffff:127.0.0.1",
    ):
        with pytest.raises(ValueError, match="controller\\.host"):
            validate_configuration(
                CLOSED_LOOP_PROFILE,
                _closed_loop_config(controller={"host": bad_host, "port": 9999, "key_b64": good_key}),
                device_limits=_limits(),
                adapter_options=broad_opts,
            )

    # Usable unicast IPv4 & IPv6 addresses succeed under broad CIDRs.
    for good_host in ("127.0.0.1", "10.1.2.3", "100.64.0.1", "192.168.4.1", "::1", "fd7a:115c:a1e0::1", "2001:db8::1"):
        norm = validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(controller={"host": good_host, "port": 9999, "key_b64": good_key}),
            device_limits=_limits(),
            adapter_options=broad_opts,
        )
        assert norm["controller"]["host"] == good_host

    # Subnet network & broadcast addresses are refused for matching IPv4 CIDRs with prefixlen < 31.
    subnet_opts = {"closed_loop_peers": ["192.168.4.0/24", "127.0.0.0/8"]}
    for net_or_bcast in ("192.168.4.0", "192.168.4.255", "127.0.0.0", "127.255.255.255"):
        with pytest.raises(ValueError, match="network or broadcast"):
            validate_configuration(
                CLOSED_LOOP_PROFILE,
                _closed_loop_config(controller={"host": net_or_bcast, "port": 9999, "key_b64": good_key}),
                device_limits=_limits(),
                adapter_options=subnet_opts,
            )
    for host_ip in ("192.168.4.1", "192.168.4.254", "127.0.0.1"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(controller={"host": host_ip, "port": 9999, "key_b64": good_key}),
            device_limits=_limits(),
            adapter_options=subnet_opts,
        )

    # /31 (RFC 3021) and /32 allow both/single host addresses.
    p2p_opts = {"closed_loop_peers": ["192.168.4.10/31", "10.0.0.5/32"]}
    for host_ip in ("192.168.4.10", "192.168.4.11", "10.0.0.5"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(controller={"host": host_ip, "port": 9999, "key_b64": good_key}),
            device_limits=_limits(),
            adapter_options=p2p_opts,
        )

    # parse_adapter_options rejects non-unicast / dead peer CIDRs with invalid_configuration.
    for bad_cidr in (
        "224.0.0.0/4",
        "224.0.0.251/32",
        "ff00::/8",
        "0.0.0.0/32",
        "::/128",
        "0.0.0.0/8",
        "240.0.0.0/4",
        "255.255.255.255/32",
        "fe80::/10",
        "::ffff:10.0.0.0/104",
    ):
        with pytest.raises(IntegrationError) as exc:
            parse_adapter_options({"closed_loop_peers": [bad_cidr]})
        assert exc.value.code == "invalid_configuration"


def test_closed_loop_requires_integer_slot_period_us():
    opts = {"closed_loop_peers": ["127.0.0.0/8"]}
    for bad_period in (2048.5, 10_000.0, True, "10000", 0, -5, 1 << 32):
        with pytest.raises(ValueError, match="slot_period_us"):
            validate_configuration(
                CLOSED_LOOP_PROFILE,
                _closed_loop_config(slot_period_us=bad_period),
                device_limits=_limits(),
                adapter_options=opts,
            )
    norm = validate_configuration(
        CLOSED_LOOP_PROFILE,
        _closed_loop_config(slot_period_us=10_000),
        device_limits=_limits(),
        adapter_options=opts,
    )
    assert type(norm["slot_period_us"]) is int and norm["slot_period_us"] == 10_000

    # Slotted profile retains fractional slot_period_us support.
    norm_slot = validate_configuration(
        "slotted",
        _config(slot_period_us=2048.5),
        device_limits=_limits(),
    )
    assert norm_slot["slot_period_us"] == 2048.5


def test_h3_4_closed_loop_peers_prefix_length_floor_and_loopback():
    good_key = base64.b64encode(bytes(32)).decode("ascii")

    # H3-4: /0, IPv4 prefixes shorter than /8, and IPv6 prefixes shorter than /16 are refused.
    for too_broad in (
        "0.0.0.0/0",
        "::/0",
        "0.0.0.0/1",
        "10.0.0.0/4",
        "128.0.0.0/7",
        "::/1",
        "::/4",
        "2000::/3",
        "fc00::/7",
        "fd00::/8",
        "2001::/15",
    ):
        with pytest.raises(IntegrationError) as exc_parse:
            parse_adapter_options({"closed_loop_peers": [too_broad]})
        assert exc_parse.value.code == "invalid_configuration"
        with pytest.raises(IntegrationError) as exc_val:
            validate_configuration(
                CLOSED_LOOP_PROFILE,
                _closed_loop_config(),
                device_limits=_limits(),
                adapter_options={"closed_loop_peers": [too_broad]},
            )
        assert exc_val.value.code == "invalid_configuration"

    # Exact prefix floors (/8 for IPv4, /16 for IPv6) and loopback CIDRs stay allowed.
    parsed = parse_adapter_options({
        "closed_loop_peers": [
            "10.0.0.0/8",
            "127.0.0.0/8",
            "127.0.0.1/32",
            "100.64.0.0/10",
            "::1/128",
            "2001::/16",
            "fd00::/16",
        ]
    })
    assert len(parsed.closed_loop_peers) == 7

    for host, peer in (
        ("127.0.0.1", "127.0.0.0/8"),
        ("127.0.0.1", "127.0.0.1/32"),
        ("::1", "::1/128"),
        ("10.1.2.3", "10.0.0.0/8"),
        ("2001:db8::1", "2001::/16"),
    ):
        norm = validate_configuration(
            CLOSED_LOOP_PROFILE,
            _closed_loop_config(controller={"host": host, "port": 9999, "key_b64": good_key}),
            device_limits=_limits(),
            adapter_options={"closed_loop_peers": [peer]},
        )
        assert norm["controller"]["host"] == host


def test_c2_park_tx_lo_parsing_defaults_and_serialization():
    from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts

    # Default park_tx_lo when no lockouts are configured is 915 MHz and roundtrips.
    hw_lim = parse_device_limits(None)
    assert hw_lim.park_tx_lo == 915e6
    hw_ser = serialize_device_limits(None)
    assert hw_ser["park_tx_lo"] == 915e6
    assert parse_device_limits(hw_ser) == hw_lim

    # Receive-only lockouts from parse_lockouts preserve tx_enabled=False and park_tx_lo.
    rx_only_lockouts = parse_lockouts({"tx_enabled": False, "rx_allow": [[1_089_000_000, 1_091_000_000]]})
    assert rx_only_lockouts is not None
    parsed_rx = parse_device_limits(rx_only_lockouts)
    assert parsed_rx.tx_enabled is False
    assert parsed_rx.park_tx_lo == 915e6
    ser_rx = serialize_device_limits(rx_only_lockouts)
    assert ser_rx["tx_enabled"] is False
    assert ser_rx["park_tx_lo"] == 915e6
    assert parse_device_limits(ser_rx) == parsed_rx

    # Explicit park_tx_lo on a TX-disabled device is carried through serialization.
    ser_custom = serialize_device_limits({
        "tx_enabled": False,
        "rx_allow": [[1_089_000_000, 1_091_000_000]],
        "park_tx_lo": 2_440_000_000,
    })
    assert ser_custom["park_tx_lo"] == 2_440_000_000
    assert parse_device_limits(ser_custom).park_tx_lo == 2_440_000_000

    # Explicit TX range without park_tx_lo computes lockout default midpoint and roundtrips.
    ism24 = {"tx_min_freq": 2_400_000_000, "tx_max_freq": 2_483_500_000, "tx_max_gain_db": -10.0}
    parsed_24 = parse_device_limits(ism24)
    assert parsed_24.park_tx_lo == 2_441_750_000.0
    ser_24 = serialize_device_limits(ism24)
    assert ser_24["park_tx_lo"] == 2_441_750_000.0
    assert parse_device_limits(ser_24) == parsed_24

    # Fully denied TX range on a receive-only device falls back to 915 MHz and roundtrips.
    denied_rx = {
        "tx_allow": [[902e6, 928e6]],
        "tx_deny": [[900e6, 930e6]],
        "tx_max_gain_db": -10.0,
        "tx_enabled": False,
    }
    parsed_denied = parse_device_limits(denied_rx)
    assert parsed_denied.park_tx_lo == 915e6
    assert parse_device_limits(serialize_device_limits(denied_rx)) == parsed_denied

    # Malformed or out-of-range park_tx_lo fails closed.
    for bad_limits in (
        {"park_tx_lo": True},
        {"park_tx_lo": "915e6"},
        {"park_tx_lo": float("nan")},
        {"park_tx_lo": 50e6},
        {"park_tx_lo": 6.1e9},
        {"tx_min_freq": 2_400_000_000, "tx_max_freq": 2_483_500_000, "tx_max_gain_db": -10.0, "park_tx_lo": 915e6},
    ):
        with pytest.raises(ValueError, match="park_tx_lo"):
            parse_device_limits(bad_limits)


def test_n4_park_tx_lo_hardware_default_matches_70m_6g_lo_range():
    """N4: without TX freq/gain limits, park_tx_lo validates against 70 MHz..6 GHz
    (matching parse_lockouts) and roundtrips cleanly; explicit TX ranges still bound park_tx_lo."""
    from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts

    for park_hz in (70e6, 150e6, 324_999_999.0, 3_800_000_001.0, 5.5e9, 6e9):
        for raw_init in (
            {"tx_enabled": False, "park_tx_lo": park_hz},
            {"park_tx_lo": park_hz},
            {"tx_enabled": False, "rx_allow": [[1_089_000_000, 1_091_000_000]], "park_tx_lo": park_hz},
        ):
            lockout_cfg = parse_lockouts(raw_init)
            assert lockout_cfg is not None
            assert lockout_cfg["park_tx_lo"] == park_hz

            parsed_direct = parse_device_limits(raw_init)
            parsed_lockout = parse_device_limits(lockout_cfg)
            assert parsed_direct.park_tx_lo == park_hz
            assert parsed_lockout == parsed_direct

            ser = serialize_device_limits(lockout_cfg)
            assert ser["park_tx_lo"] == park_hz
            assert parse_device_limits(ser) == parsed_lockout

    # Values just outside 70 MHz..6 GHz still fail closed in the hardware-default branch.
    for bad_hz in (69_999_999.0, 6_000_000_001.0):
        for raw_limits in ({"tx_enabled": False, "park_tx_lo": bad_hz}, {"park_tx_lo": bad_hz}):
            with pytest.raises(ValueError, match="park_tx_lo"):
                parse_device_limits(raw_limits)

    # When explicit TX frequency limits ARE configured, park_tx_lo must remain inside them.
    for bad_with_tx_range in (
        {"tx_min_freq": 325e6, "tx_max_freq": 3.8e9, "tx_max_gain_db": 0.0, "park_tx_lo": 150e6},
        {"tx_min_freq": 325e6, "tx_max_freq": 3.8e9, "tx_max_gain_db": 0.0, "tx_enabled": False, "park_tx_lo": 5.5e9},
        {"tx_min_freq": 2.4e9, "tx_max_freq": 2.4835e9, "tx_max_gain_db": -10.0, "tx_enabled": False, "park_tx_lo": 915e6},
    ):
        with pytest.raises(ValueError, match="outside the configured TX range"):
            parse_device_limits(bad_with_tx_range)
