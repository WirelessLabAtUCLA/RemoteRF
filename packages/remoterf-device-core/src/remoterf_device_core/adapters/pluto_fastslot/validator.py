"""Validation and lockout enforcement for the bundled pluto_fastslot adapter.

No libiio or pyadi-iio imports live here so validation works in environments
without native libiio and before any radio connection is attempted.
"""
from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass
import ipaddress
import math
import re

import numpy as np

from remoterf_device_core.drivers.adalm_pluto.lockout_keys import ALL_LOCKOUT_KEYS
from remoterf_device_core.freq_ranges import (
    DirectionFreqLimits,
    FREQ_LIMIT_KEYS,
    FreqLimits,
    parse_freq_limits,
)
from remoterf_device_core.integrations.payload import (
    IntegrationError,
    MAX_REQUEST_BYTES,
    object_data,
)


PROFILE = "slotted"

AD9361_TX_GAIN_STEP_DB = 0.25
MIN_TX_GAIN_DB = -89.75
MAX_TX_GAIN_DB = 0.0
MIN_RX_GAIN_DB = 0.0
MAX_RX_GAIN_DB = 73.0

MIN_LO_HZ = 70e6
MAX_LO_HZ = 6e9
HW_MIN_LO_HZ = 325e6
HW_MAX_LO_HZ = 3.8e9

MIN_SAMPLE_RATE_HZ = 521e3
MAX_SAMPLE_RATE_HZ = 61.44e6
DEFAULT_MAX_SAMPLE_RATE_HZ = 20e6
DEFAULT_SAMPLE_RATE_HZ = 2_000_000

MIN_SLOT_SAMPLES = 512
MAX_SLOT_SAMPLES = 65536
DEFAULT_SLOT_SAMPLES = 4096

MAX_CHANNELS = 8
MAX_WAVEFORMS = 4
MAX_WAVEFORMS_B64_BYTES = 96 * 1024
MAX_IQ_AMPLITUDE = 1 << 14  # 16384 (pyadi scale)

MAX_SCHEDULE_TOKENS = 4096
MIN_REPEAT = 1
MAX_REPEAT = 10_000
MAX_TOTAL_SLOTS = 200_000
ACTION_MARGIN_S = 5.0

DEFAULT_LBT_THRESHOLD_DB = -60.0
MIN_LBT_THRESHOLD_DB = -200.0
MAX_LBT_THRESHOLD_DB = 100.0

_TX_FREQ_KEYS = frozenset({"tx_min_freq", "tx_max_freq", "tx_allow", "tx_deny"})
_ALLOWED_DEVICE_LIMIT_KEYS = ALL_LOCKOUT_KEYS | {"_freq_limits"}

ALLOWED_CONFIG_KEYS = frozenset({
    "sample_rate",
    "slot_samples",
    "slot_period_us",
    "channels",
    "tx_gain_db",
    "rx_gain_db",
    "waveforms",
    "schedule",
    "repeat",
    "lbt_threshold_db",
    "detect",
})

SERIAL_RE = re.compile(r"[A-Za-z0-9]{1,64}")
URI_RE = re.compile(r"ip:\d{1,3}(?:\.\d{1,3}){3}")
WAVEFORM_NAME_RE = re.compile(r"[a-z0-9_]{1,16}")
RX_TOKEN_RE = re.compile(r"r([0-7])")
TX_TOKEN_RE = re.compile(r"t([0-7]):([a-z0-9_]{1,16})")
LBT_TOKEN_RE = re.compile(r"l([0-7]):([a-z0-9_]{1,16})")


def snap_tx_gain_cap_db(cap: float) -> float:
    """Snap a TX gain cap down onto the AD9361 0.25 dB attenuation grid."""
    return math.floor(cap / AD9361_TX_GAIN_STEP_DB) * AD9361_TX_GAIN_STEP_DB


def quantize_tx_gain_db(gain: float) -> float:
    """Worst-case AD9361 TX hardware gain after 0.25 dB attenuation truncation."""
    return math.ceil(gain / AD9361_TX_GAIN_STEP_DB) * AD9361_TX_GAIN_STEP_DB


def _finite_number(value, label: str) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"{label} must be a finite number")
    return float(value)


def _exact_int(value, label: str) -> int:
    if type(value) is not int:
        raise ValueError(f"{label} must be an integer")
    return value


def validate_selector(selector) -> dict[str, str]:
    """Validate a trusted Pluto selector mapping: exact serial and ip:<ipv4> URI."""
    if not isinstance(selector, Mapping) or set(selector.keys()) != {"serial", "uri"}:
        raise ValueError("selector must contain exact serial and uri fields")
    serial = selector["serial"]
    uri = selector["uri"]
    if type(serial) is not str or not SERIAL_RE.fullmatch(serial):
        raise ValueError("invalid Pluto serial in selector")
    if type(uri) is not str or not URI_RE.fullmatch(uri):
        raise ValueError("selector uri must match ip:<a.b.c.d>")
    try:
        ipaddress.IPv4Address(uri[3:])
    except ValueError:
        raise ValueError("selector uri must contain a valid IPv4 address") from None
    return {"serial": serial, "uri": uri}


@dataclass(frozen=True)
class NormalizedLimits:
    tx_limits: DirectionFreqLimits
    rx_limits: DirectionFreqLimits
    tx_max_gain_db: float
    tx_enabled: bool
    tx_allowed_channels: tuple[int, ...] | None
    max_sample_rate: float | None
    tx_max_buffer_samples: int | None

    @property
    def effective_max_sample_rate(self) -> float:
        if self.max_sample_rate is not None:
            return min(MAX_SAMPLE_RATE_HZ, self.max_sample_rate)
        return DEFAULT_MAX_SAMPLE_RATE_HZ


def _intersect_direction_limits(
    limits: DirectionFreqLimits,
    lo_bound: float,
    hi_bound: float,
) -> DirectionFreqLimits:
    """Intersect optional direction frequency limits with hardware [lo_bound, hi_bound]."""
    if limits.allow is None:
        return DirectionFreqLimits(allow=((lo_bound, hi_bound),), deny=limits.deny)
    clipped = tuple(
        (max(lo, lo_bound), min(hi, hi_bound))
        for lo, hi in limits.allow
        if min(hi, hi_bound) > max(lo, lo_bound)
    )
    return DirectionFreqLimits(allow=clipped, deny=limits.deny)


def _hardware_default_limits() -> NormalizedLimits:
    hw_band = DirectionFreqLimits(allow=((HW_MIN_LO_HZ, HW_MAX_LO_HZ),))
    return NormalizedLimits(
        tx_limits=hw_band,
        rx_limits=hw_band,
        tx_max_gain_db=MAX_TX_GAIN_DB,
        tx_enabled=True,
        tx_allowed_channels=None,
        max_sample_rate=DEFAULT_MAX_SAMPLE_RATE_HZ,
        tx_max_buffer_samples=None,
    )


def parse_device_limits(device_limits) -> NormalizedLimits:
    """Parse and validate device_limits from parse_lockouts or JSON.

    If TX lockouts are configured, enforces both a bounded TX frequency range
    and an explicit TX gain cap (admin_group_override is ignored). A device
    with a TX range but no gain cap (or a gain cap without a TX range) fails
    closed. If device_limits is None or has neither a TX range nor a gain cap,
    enforces ADALM-Pluto hardware bounds (325 MHz..3.8 GHz, TX gain -89.75..0 dB,
    sample rate 521 kS/s..20 MS/s) alongside any remaining device restrictions.
    """
    if device_limits is None:
        return _hardware_default_limits()
    if not isinstance(device_limits, Mapping):
        raise ValueError("device_limits must be a mapping or None")
    if any(not isinstance(k, str) for k in device_limits):
        raise ValueError("device_limits keys must be strings")
    if not device_limits:
        return _hardware_default_limits()
    unknown_limit_keys = set(device_limits) - _ALLOWED_DEVICE_LIMIT_KEYS
    if unknown_limit_keys:
        raise ValueError(
            f"unknown device_limits key(s): {', '.join(sorted(unknown_limit_keys))}"
        )

    freq_subset = {k: device_limits[k] for k in FREQ_LIMIT_KEYS if k in device_limits}
    parsed_fl = None
    if freq_subset:
        parsed_fl = parse_freq_limits(
            freq_subset,
            min_hz=MIN_LO_HZ,
            max_hz=MAX_LO_HZ,
            strict_min_max=True,
            reject_unknown=True,
        )
    if "_freq_limits" in device_limits:
        raw_fl = device_limits["_freq_limits"]
        if not isinstance(raw_fl, FreqLimits):
            raise ValueError("device_limits _freq_limits is invalid")
        if parsed_fl is not None and (parsed_fl.tx != raw_fl.tx or parsed_fl.rx != raw_fl.rx):
            raise ValueError("device_limits frequency fields are inconsistent")
        freq_limits = raw_fl
    elif parsed_fl is not None:
        freq_limits = parsed_fl
    else:
        freq_limits = FreqLimits()

    if freq_limits.rx.allow is not None:
        for lo, hi in freq_limits.rx.allow:
            if not (MIN_LO_HZ <= lo <= hi <= MAX_LO_HZ):
                raise ValueError("device_limits RX frequency range is invalid")

    has_tx_freq = any(k in device_limits for k in _TX_FREQ_KEYS) or freq_limits.tx.is_active
    has_tx_gain = "tx_max_gain_db" in device_limits
    if has_tx_freq != has_tx_gain:
        if has_tx_freq:
            raise ValueError("device_limits must provide tx_max_gain_db")
        raise ValueError("device_limits must provide a TX frequency range")

    tx_enabled = device_limits.get("tx_enabled", True)
    if type(tx_enabled) is not bool:
        raise ValueError("tx_enabled must be a bool")

    tx_allowed_channels = None
    if "tx_allowed_channels" in device_limits:
        raw_ch = device_limits["tx_allowed_channels"]
        if (
            not isinstance(raw_ch, (list, tuple))
            or not raw_ch
            or any(type(c) is not int or c not in (0, 1) for c in raw_ch)
            or len(set(raw_ch)) != len(raw_ch)
        ):
            raise ValueError("tx_allowed_channels must be a nonempty list of distinct channels (0 or 1)")
        tx_allowed_channels = tuple(raw_ch)

    max_sample_rate = None
    if "max_sample_rate" in device_limits:
        sr_cap = _finite_number(device_limits["max_sample_rate"], "max_sample_rate")
        if not MIN_SAMPLE_RATE_HZ <= sr_cap <= MAX_SAMPLE_RATE_HZ:
            raise ValueError(
                f"max_sample_rate must be between {MIN_SAMPLE_RATE_HZ:g} and {MAX_SAMPLE_RATE_HZ:g}"
            )
        max_sample_rate = sr_cap

    tx_max_buffer_samples = None
    if "tx_max_buffer_samples" in device_limits:
        buf_cap = _exact_int(device_limits["tx_max_buffer_samples"], "tx_max_buffer_samples")
        if buf_cap <= 0:
            raise ValueError("tx_max_buffer_samples must be a positive integer")
        tx_max_buffer_samples = buf_cap

    if has_tx_freq and has_tx_gain:
        tx_limits = freq_limits.tx
        rx_limits = freq_limits.rx
        if tx_limits.allow is None or not tx_limits.allow:
            raise ValueError("device_limits must provide a TX frequency range")
        for lo, hi in tx_limits.allow:
            if not (MIN_LO_HZ <= lo < hi <= MAX_LO_HZ):
                raise ValueError("device_limits TX frequency range is invalid")

        raw_cap = _finite_number(device_limits["tx_max_gain_db"], "tx_max_gain_db")
        if not MIN_TX_GAIN_DB <= raw_cap <= MAX_TX_GAIN_DB:
            raise ValueError(
                f"tx_max_gain_db must be between {MIN_TX_GAIN_DB:g} and {MAX_TX_GAIN_DB:g}"
            )
        tx_max_gain_db = snap_tx_gain_cap_db(raw_cap)
    else:
        tx_limits = DirectionFreqLimits(allow=((HW_MIN_LO_HZ, HW_MAX_LO_HZ),))
        rx_limits = _intersect_direction_limits(freq_limits.rx, HW_MIN_LO_HZ, HW_MAX_LO_HZ)
        tx_max_gain_db = MAX_TX_GAIN_DB
        max_sample_rate = (
            min(DEFAULT_MAX_SAMPLE_RATE_HZ, max_sample_rate)
            if max_sample_rate is not None
            else DEFAULT_MAX_SAMPLE_RATE_HZ
        )

    return NormalizedLimits(
        tx_limits=tx_limits,
        rx_limits=rx_limits,
        tx_max_gain_db=tx_max_gain_db,
        tx_enabled=tx_enabled,
        tx_allowed_channels=tx_allowed_channels,
        max_sample_rate=max_sample_rate,
        tx_max_buffer_samples=tx_max_buffer_samples,
    )


def serialize_device_limits(device_limits) -> dict:
    """Convert validated device_limits into a plain JSON-serializable dict for the worker."""
    parsed = parse_device_limits(device_limits)
    out: dict = {
        "tx_allow": [[lo, hi] for lo, hi in parsed.tx_limits.allow],
        "tx_max_gain_db": parsed.tx_max_gain_db,
        "tx_enabled": parsed.tx_enabled,
    }
    if parsed.tx_limits.deny:
        out["tx_deny"] = [[lo, hi] for lo, hi in parsed.tx_limits.deny]
    if parsed.rx_limits.allow is not None:
        out["rx_allow"] = [[lo, hi] for lo, hi in parsed.rx_limits.allow]
    if parsed.rx_limits.deny:
        out["rx_deny"] = [[lo, hi] for lo, hi in parsed.rx_limits.deny]
    if parsed.tx_allowed_channels is not None:
        out["tx_allowed_channels"] = list(parsed.tx_allowed_channels)
    if parsed.max_sample_rate is not None:
        out["max_sample_rate"] = parsed.max_sample_rate
    if parsed.tx_max_buffer_samples is not None:
        out["tx_max_buffer_samples"] = parsed.tx_max_buffer_samples
    return out


def decode_waveform(b64_str: str, *, max_samples: int) -> np.ndarray:
    """Decode and validate a base64 little-endian int16 interleaved I/Q waveform."""
    if type(b64_str) is not str:
        raise ValueError("waveform value must be a base64 string")
    try:
        raw_ascii = b64_str.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("waveform base64 must be ASCII") from None
    try:
        raw = base64.b64decode(raw_ascii, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("waveform is not valid base64") from None
    if len(raw) == 0 or len(raw) % 4 != 0:
        raise ValueError("waveform bytes must be a nonempty multiple of 4 (int16 I/Q pairs)")
    n_samples = len(raw) // 4
    if not 1 <= n_samples <= max_samples:
        raise ValueError(f"waveform length {n_samples} must be between 1 and {max_samples} complex samples")
    iq = np.frombuffer(raw, dtype="<i2")
    # Avoid int16 overflow on abs(-32768) by comparing min/max directly.
    if int(iq.min()) < -MAX_IQ_AMPLITUDE or int(iq.max()) > MAX_IQ_AMPLITUDE:
        raise ValueError(f"waveform I/Q samples must satisfy |I|, |Q| <= {MAX_IQ_AMPLITUDE}")
    i_vals = iq[0::2].astype(np.float32)
    q_vals = iq[1::2].astype(np.float32)
    return (i_vals + 1j * q_vals).astype(np.complex64)


def parse_schedule(
    schedule: str,
    *,
    num_channels: int,
    waveforms: Mapping[str, object],
) -> list[tuple[str, int | None, str | None]]:
    """Parse and validate a space-separated schedule token string."""
    if type(schedule) is not str:
        raise ValueError("schedule must be a string")
    if any(ord(ch) < 32 or ord(ch) > 126 for ch in schedule):
        raise ValueError("schedule must contain printable ASCII space-separated tokens")
    tokens = [tok for tok in schedule.split(" ") if tok]
    if not tokens:
        raise ValueError("schedule must contain at least one token")
    if len(tokens) > MAX_SCHEDULE_TOKENS:
        raise ValueError(f"schedule exceeds maximum of {MAX_SCHEDULE_TOKENS} tokens")

    parsed: list[tuple[str, int | None, str | None]] = []
    for tok in tokens:
        if tok == "i":
            parsed.append(("i", None, None))
            continue
        match = RX_TOKEN_RE.fullmatch(tok)
        if match is not None:
            chan = int(match.group(1))
            if chan >= num_channels:
                raise ValueError(f"schedule token {tok!r} references channel {chan} out of range")
            parsed.append(("r", chan, None))
            continue
        match = TX_TOKEN_RE.fullmatch(tok)
        if match is not None:
            chan = int(match.group(1))
            wf = match.group(2)
            if chan >= num_channels:
                raise ValueError(f"schedule token {tok!r} references channel {chan} out of range")
            if wf not in waveforms:
                raise ValueError(f"schedule token {tok!r} references unknown waveform {wf!r}")
            parsed.append(("t", chan, wf))
            continue
        match = LBT_TOKEN_RE.fullmatch(tok)
        if match is not None:
            chan = int(match.group(1))
            wf = match.group(2)
            if chan >= num_channels:
                raise ValueError(f"schedule token {tok!r} references channel {chan} out of range")
            if wf not in waveforms:
                raise ValueError(f"schedule token {tok!r} references unknown waveform {wf!r}")
            parsed.append(("l", chan, wf))
            continue
        raise ValueError(f"invalid schedule token: {tok!r}")
    return parsed


def _check_channel_band(
    lo: float,
    rate: float,
    tx_limits: DirectionFreqLimits,
    rx_limits: DirectionFreqLimits,
) -> None:
    a, b = lo - rate / 2.0, lo + rate / 2.0
    if not tx_limits.allows_band(a, b):
        raise ValueError(tx_limits.format_band_error("tx", a, b, detail="tx_lo ± sample_rate/2"))
    if rx_limits.is_active and not rx_limits.allows_band(a, b):
        raise ValueError(rx_limits.format_band_error("rx", a, b, detail="rx_lo ± sample_rate/2"))


def validate_configuration(
    profile: str,
    configuration: dict,
    *,
    device_limits,
    action_timeout_s: float = 30.0,
) -> dict:
    """Validate and normalize a slotted configuration against device_limits."""
    if profile != PROFILE:
        raise ValueError(f"unsupported profile: {profile!r}")
    if type(configuration) is not dict:
        raise ValueError("configuration must be an object")
    unknown = set(configuration) - ALLOWED_CONFIG_KEYS
    if unknown:
        raise ValueError(f"unknown configuration field(s): {', '.join(sorted(unknown))}")

    limits = parse_device_limits(device_limits)

    timeout_s = _finite_number(action_timeout_s, "action_timeout_s")
    budget_s = timeout_s - ACTION_MARGIN_S
    if budget_s <= 0:
        raise ValueError("action_timeout_s leaves no budget after 5 s margin")

    raw_sr = configuration.get("sample_rate", DEFAULT_SAMPLE_RATE_HZ)
    sr = _finite_number(raw_sr, "sample_rate")
    sr_cap = limits.effective_max_sample_rate
    if sr < MIN_SAMPLE_RATE_HZ or sr > sr_cap:
        raise ValueError(
            f"sample_rate {sr:g} Hz is outside allowed range [{MIN_SAMPLE_RATE_HZ:g}, {sr_cap:g}] Hz"
        )
    sr_hz = int(round(sr))
    if sr_hz < int(MIN_SAMPLE_RATE_HZ) or sr_hz > sr_cap:
        raise ValueError(
            f"sample_rate {sr_hz} Hz is outside allowed range [{int(MIN_SAMPLE_RATE_HZ)}, {sr_cap:g}] Hz"
        )

    slot_samples = _exact_int(
        configuration.get("slot_samples", DEFAULT_SLOT_SAMPLES), "slot_samples"
    )
    if not MIN_SLOT_SAMPLES <= slot_samples <= MAX_SLOT_SAMPLES:
        raise ValueError(f"slot_samples must be between {MIN_SLOT_SAMPLES} and {MAX_SLOT_SAMPLES}")
    if limits.tx_max_buffer_samples is not None and slot_samples > limits.tx_max_buffer_samples:
        raise ValueError(
            f"slot_samples {slot_samples} exceeds device tx_max_buffer_samples limit of {limits.tx_max_buffer_samples}"
        )

    min_period_int_us = (slot_samples * 1_000_000 + sr_hz - 1) // sr_hz
    if "slot_period_us" not in configuration:
        slot_period_us: int | float = min_period_int_us
    else:
        raw_period = configuration["slot_period_us"]
        period = _finite_number(raw_period, "slot_period_us")
        if period <= 0:
            raise ValueError("slot_period_us must be positive")
        if type(raw_period) is int and type(raw_sr) is int:
            too_short = raw_period * raw_sr < slot_samples * 1_000_000
        else:
            too_short = (
                period * sr < slot_samples * 1_000_000
                or period * sr_hz < slot_samples * 1_000_000
            )
        if too_short:
            raise ValueError("slot_period_us must be >= slot_samples / sample_rate in microseconds")
        slot_period_us = int(period) if period.is_integer() else period

    if "channels" not in configuration:
        raise ValueError("channels is required")
    raw_channels = configuration["channels"]
    if type(raw_channels) is not list or not 1 <= len(raw_channels) <= MAX_CHANNELS:
        raise ValueError(f"channels must be a list of 1..{MAX_CHANNELS} LO frequencies in Hz")
    norm_channels: list[int] = []
    for idx, raw_lo in enumerate(raw_channels):
        lo = _finite_number(raw_lo, f"channels[{idx}]")
        if not MIN_LO_HZ <= lo <= MAX_LO_HZ:
            raise ValueError(f"channels[{idx}] must be between {MIN_LO_HZ:g} and {MAX_LO_HZ:g} Hz")
        lo_hz = int(round(lo))
        if not MIN_LO_HZ <= lo_hz <= MAX_LO_HZ:
            raise ValueError(f"channels[{idx}] must be between {MIN_LO_HZ:g} and {MAX_LO_HZ:g} Hz")
        # Check both raw and integer-Hz rounded values against TX and (if configured) RX bands.
        _check_channel_band(lo, sr, limits.tx_limits, limits.rx_limits)
        _check_channel_band(float(lo_hz), float(sr_hz), limits.tx_limits, limits.rx_limits)
        norm_channels.append(lo_hz)

    tx_gain_db = _finite_number(
        configuration.get("tx_gain_db", MIN_TX_GAIN_DB), "tx_gain_db"
    )
    if tx_gain_db < MIN_TX_GAIN_DB or quantize_tx_gain_db(tx_gain_db) > limits.tx_max_gain_db:
        raise ValueError(
            f"TX gain {tx_gain_db:g} dB is outside allowed range [{MIN_TX_GAIN_DB:g}, {limits.tx_max_gain_db:g}] dB"
        )

    rx_gain_db = _finite_number(configuration.get("rx_gain_db", 0.0), "rx_gain_db")
    if not MIN_RX_GAIN_DB <= rx_gain_db <= MAX_RX_GAIN_DB:
        raise ValueError(f"rx_gain_db must be between {MIN_RX_GAIN_DB:g} and {MAX_RX_GAIN_DB:g} dB")

    raw_waveforms = configuration.get("waveforms", {})
    if type(raw_waveforms) is not dict:
        raise ValueError("waveforms must be an object")
    if len(raw_waveforms) > MAX_WAVEFORMS:
        raise ValueError(f"at most {MAX_WAVEFORMS} waveforms are allowed")
    total_b64 = 0
    for name, b64_str in raw_waveforms.items():
        if type(name) is not str or not WAVEFORM_NAME_RE.fullmatch(name):
            raise ValueError(f"invalid waveform name: {name!r}")
        if type(b64_str) is not str:
            raise ValueError(f"waveform {name!r} must be a base64 string")
        total_b64 += len(b64_str)
        if total_b64 > MAX_WAVEFORMS_B64_BYTES:
            raise ValueError(f"total waveform base64 exceeds {MAX_WAVEFORMS_B64_BYTES} bytes")
    norm_waveforms: dict[str, str] = {}
    for name, b64_str in raw_waveforms.items():
        decode_waveform(b64_str, max_samples=slot_samples)
        norm_waveforms[name] = b64_str

    if "schedule" not in configuration:
        raise ValueError("schedule is required")
    parsed_tokens = parse_schedule(
        configuration["schedule"],
        num_channels=len(norm_channels),
        waveforms=norm_waveforms,
    )

    has_tx = any(kind in ("t", "l") for kind, _, _ in parsed_tokens)
    if has_tx and not limits.tx_enabled:
        raise ValueError("TX is disabled on this device (receive-only)")
    if has_tx and limits.tx_allowed_channels is not None and 0 not in limits.tx_allowed_channels:
        raise ValueError("TX channel 0 is not allowed on this device")

    repeat = _exact_int(configuration.get("repeat", 1), "repeat")
    if not MIN_REPEAT <= repeat <= MAX_REPEAT:
        raise ValueError(f"repeat must be between {MIN_REPEAT} and {MAX_REPEAT}")

    lbt_threshold_db = _finite_number(
        configuration.get("lbt_threshold_db", DEFAULT_LBT_THRESHOLD_DB),
        "lbt_threshold_db",
    )
    if not MIN_LBT_THRESHOLD_DB <= lbt_threshold_db <= MAX_LBT_THRESHOLD_DB:
        raise ValueError(
            f"lbt_threshold_db must be between {MIN_LBT_THRESHOLD_DB:g} and {MAX_LBT_THRESHOLD_DB:g}"
        )

    detect = configuration.get("detect", False)
    if type(detect) is not bool:
        raise ValueError("detect must be a bool")

    slots_per_repeat = sum(2 if kind == "l" else 1 for kind, _, _ in parsed_tokens)
    total_slots = slots_per_repeat * repeat
    if total_slots > MAX_TOTAL_SLOTS:
        raise ValueError(f"total slots {total_slots} exceeds maximum of {MAX_TOTAL_SLOTS}")
    if total_slots * slot_period_us > budget_s * 1_000_000.0:
        raise ValueError(
            f"planned duration {(total_slots * slot_period_us) / 1e6:.3f} s exceeds "
            f"action budget of {budget_s:.3f} s"
        )

    norm_schedule = " ".join(
        "i" if kind == "i" else (f"r{ch}" if kind == "r" else f"{kind}{ch}:{wf}")
        for kind, ch, wf in parsed_tokens
    )
    normalized = {
        "sample_rate": sr_hz,
        "slot_samples": slot_samples,
        "slot_period_us": slot_period_us,
        "channels": norm_channels,
        "tx_gain_db": tx_gain_db,
        "rx_gain_db": rx_gain_db,
        "waveforms": norm_waveforms,
        "schedule": norm_schedule,
        "repeat": repeat,
        "lbt_threshold_db": lbt_threshold_db,
        "detect": detect,
    }
    try:
        return object_data(normalized, max_bytes=MAX_REQUEST_BYTES)
    except IntegrationError as exc:
        raise ValueError(str(exc)) from None
