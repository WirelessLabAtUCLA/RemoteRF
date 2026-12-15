"""Validation and lockout enforcement for the bundled pluto_fastslot adapter.

No libiio or pyadi-iio imports live here so validation works in environments
without native libiio and before any radio connection is attempted.
"""
from __future__ import annotations

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass
from fractions import Fraction
import gzip
import io
import ipaddress
import math
import re
import time
import zlib

import numpy as np

from remoterf_device_core.drivers.adalm_pluto.lockout_keys import (
    ALL_LOCKOUT_KEYS,
    _pluto_default_park_freq,
)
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
CLOSED_LOOP_PROFILE = "closed_loop"
VALID_PROFILES = frozenset({PROFILE, CLOSED_LOOP_PROFILE})

AD9361_TX_GAIN_STEP_DB = 0.25
MIN_TX_GAIN_DB = -89.75
MAX_TX_GAIN_DB = 0.0
MIN_RX_GAIN_DB = 0.0
MAX_RX_GAIN_DB = 73.0

MIN_LO_HZ = 70e6
MAX_LO_HZ = 6e9
HW_MIN_LO_HZ = 325e6
HW_MAX_LO_HZ = 3.8e9
DEFAULT_PARK_TX_LO_HZ = 915e6

MIN_SAMPLE_RATE_HZ = 521e3
MAX_SAMPLE_RATE_HZ = 61.44e6
DEFAULT_MAX_SAMPLE_RATE_HZ = 20e6
DEFAULT_SAMPLE_RATE_HZ = 2_000_000

MIN_SLOT_SAMPLES = 512
MAX_SLOT_SAMPLES = 65536
DEFAULT_SLOT_SAMPLES = 4096
MIN_RX_SAMPLES = 256
MAX_RX_SAMPLES = 65536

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

DUTY_WINDOW_SLOTS = 100
DEFAULT_TX_DUTY_MAX_PER_100 = 50
MIN_TX_DUTY_MAX_PER_100 = 1
MAX_TX_DUTY_MAX_PER_100 = 100

MAX_START_AT_LEAD_MS = 60_000
HELLO_TIMEOUT_S = 5.0
CLOSED_LOOP_MAX_RX_FRACTION = 0.50
CLOSED_LOOP_MAX_TX_FRACTION = 0.70

_IPV4_THIS_NETWORK = ipaddress.IPv4Network("0.0.0.0/8")
_IPV4_LIMITED_BROADCAST = ipaddress.IPv4Address("255.255.255.255")

MAX_CLOSED_LOOP_PEERS = 16
MIN_CLOSED_LOOP_IPV4_PREFIXLEN = 8
MIN_CLOSED_LOOP_IPV6_PREFIXLEN = 16
DEFAULT_CLOSED_LOOP_HEARTBEAT_MAX_MS = 1000
MIN_HEARTBEAT_MS = 50
MAX_HEARTBEAT_MS = 5000
DEFAULT_HEARTBEAT_MS = 250

MIN_SPS = 2
MAX_SPS = 16
DEFAULT_SPS = 4
MAX_POWER_LEVELS = 4
MIN_POWER_LEVEL_DB = -30.0
MAX_POWER_LEVEL_DB = 0.0
MIN_CONTROLLER_PORT = 1024
MAX_CONTROLLER_PORT = 65535
CONTROLLER_KEY_BYTES = 32
DEFAULT_ACTIONS = frozenset({"listen", "idle"})

MIN_WASM_MEMORY_MIB = 1
MAX_WASM_MEMORY_MIB = 16
DEFAULT_WASM_MEMORY_MIB = 4
MIN_WASM_FUEL_PER_SLOT = 10_000
MAX_WASM_FUEL_PER_SLOT = 50_000_000
DEFAULT_WASM_FUEL_PER_SLOT = 2_000_000
MIN_WASM_INIT_FUEL = 10_000
MAX_WASM_INIT_FUEL = 100_000_000
DEFAULT_WASM_INIT_FUEL = 10_000_000
MAX_WASM_B64_BYTES = 112 * 1024  # 114_688 B (leaves >= 16 KiB headroom under 128 KiB request envelope)
MAX_WASM_RAW_BYTES = 256 * 1024
MAX_WASM_FUNCTIONS = 256
MAX_WASM_LOCALS_PER_FUNC = 128
MAX_WASM_FUNC_BODY_BYTES = 24 * 1024
MAX_WASM_PARAMS_PER_TYPE = 32
MAX_WASM_RESULTS_PER_TYPE = 1
WASM_COMPILE_CPU_LIMIT_S = 3
WASM_COMPILE_WALL_TIMEOUT_S = 5.0
WASM_COMPILE_DATA_LIMIT_BYTES = 256 * 1024 * 1024
WASM_COMPILE_MAX_OUTPUT_BYTES = 16 * 1024 * 1024
WASM_MAGIC_HEADER = b"\x00asm\x01\x00\x00\x00"
WASM_ENCODINGS = frozenset({"raw", "gzip"})

_TX_FREQ_KEYS = frozenset({"tx_min_freq", "tx_max_freq", "tx_allow", "tx_deny"})
_ALLOWED_DEVICE_LIMIT_KEYS = ALL_LOCKOUT_KEYS | {"_freq_limits"}
_ALLOWED_ADAPTER_OPTION_KEYS = frozenset({
    "tx_duty_max_per_100",
    "closed_loop_peers",
    "closed_loop_heartbeat_max_ms",
    "wasm_enabled",
    "wasm_max_memory_mib",
    "wasm_max_fuel_per_slot",
    "wasm_max_init_fuel",
})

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
    "tx_duty_max_per_100",
    "start_at_unix_ms",
})

ALLOWED_CLOSED_LOOP_KEYS = frozenset({
    "sample_rate",
    "slot_samples",
    "rx_samples",
    "tx_offset_us",
    "slot_period_us",
    "channels",
    "tx_gain_db",
    "rx_gain_db",
    "sps",
    "power_levels_db",
    "max_slots",
    "controller",
    "wasm",
    "heartbeat_ms",
    "default_action",
    "tx_duty_max_per_100",
    "start_at_unix_ms",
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
    park_tx_lo: float = DEFAULT_PARK_TX_LO_HZ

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
        park_tx_lo=DEFAULT_PARK_TX_LO_HZ,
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

    raw_park_tx_lo: float | None = None
    if "park_tx_lo" in device_limits:
        park_val = _finite_number(device_limits["park_tx_lo"], "park_tx_lo")
        if not MIN_LO_HZ <= park_val <= MAX_LO_HZ:
            raise ValueError(
                f"park_tx_lo must be between {MIN_LO_HZ:g} and {MAX_LO_HZ:g}"
            )
        raw_park_tx_lo = park_val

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
        if raw_park_tx_lo is not None:
            if not tx_limits.allows_freq(raw_park_tx_lo) and (
                tx_enabled or _pluto_default_park_freq(tx_limits) is not None
            ):
                raise ValueError("park_tx_lo is outside the configured TX range")
            park_tx_lo = raw_park_tx_lo
        else:
            default_park = _pluto_default_park_freq(tx_limits)
            if default_park is None:
                if tx_enabled:
                    raise ValueError("no allowed TX range remains outside tx_deny for park_tx_lo")
                default_park = DEFAULT_PARK_TX_LO_HZ
            park_tx_lo = default_park
    else:
        tx_limits = DirectionFreqLimits(allow=((HW_MIN_LO_HZ, HW_MAX_LO_HZ),))
        rx_limits = _intersect_direction_limits(freq_limits.rx, HW_MIN_LO_HZ, HW_MAX_LO_HZ)
        tx_max_gain_db = MAX_TX_GAIN_DB
        max_sample_rate = (
            min(DEFAULT_MAX_SAMPLE_RATE_HZ, max_sample_rate)
            if max_sample_rate is not None
            else DEFAULT_MAX_SAMPLE_RATE_HZ
        )
        if raw_park_tx_lo is not None:
            # Match parse_lockouts (lockout_keys.py): without explicit TX frequency limits,
            # allow park_tx_lo across the full 70 MHz..6 GHz LO range.
            if not MIN_LO_HZ <= raw_park_tx_lo <= MAX_LO_HZ:
                raise ValueError(
                    f"park_tx_lo must be between {MIN_LO_HZ:g} and {MAX_LO_HZ:g}"
                )
            park_tx_lo = raw_park_tx_lo
        else:
            park_tx_lo = DEFAULT_PARK_TX_LO_HZ

    return NormalizedLimits(
        tx_limits=tx_limits,
        rx_limits=rx_limits,
        tx_max_gain_db=tx_max_gain_db,
        tx_enabled=tx_enabled,
        tx_allowed_channels=tx_allowed_channels,
        max_sample_rate=max_sample_rate,
        tx_max_buffer_samples=tx_max_buffer_samples,
        park_tx_lo=park_tx_lo,
    )


def serialize_device_limits(device_limits) -> dict:
    """Convert validated device_limits into a plain JSON-serializable dict for the worker."""
    parsed = parse_device_limits(device_limits)
    has_explicit_tx = isinstance(device_limits, Mapping) and "tx_max_gain_db" in device_limits
    out: dict = {
        "tx_enabled": parsed.tx_enabled,
        "park_tx_lo": parsed.park_tx_lo,
    }
    if has_explicit_tx:
        out["tx_allow"] = [[lo, hi] for lo, hi in parsed.tx_limits.allow]
        out["tx_max_gain_db"] = parsed.tx_max_gain_db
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


@dataclass(frozen=True)
class AdapterOptions:
    tx_duty_max_per_100: int = DEFAULT_TX_DUTY_MAX_PER_100
    closed_loop_peers: tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...] = ()
    closed_loop_heartbeat_max_ms: int = DEFAULT_CLOSED_LOOP_HEARTBEAT_MAX_MS
    wasm_enabled: bool = False
    wasm_max_memory_mib: int = DEFAULT_WASM_MEMORY_MIB
    wasm_max_fuel_per_slot: int = DEFAULT_WASM_FUEL_PER_SLOT
    wasm_max_init_fuel: int = DEFAULT_WASM_INIT_FUEL


def parse_adapter_options(adapter_options) -> AdapterOptions:
    """Parse and validate operator adapter_options for pluto_fastslot.

    Unknown keys or bad types/ranges fail closed with IntegrationError('invalid_configuration').
    """
    if adapter_options is None:
        return AdapterOptions()
    if not isinstance(adapter_options, Mapping):
        raise IntegrationError("invalid_configuration", "adapter_options must be a mapping")
    if any(type(k) is not str for k in adapter_options):
        raise IntegrationError("invalid_configuration", "adapter_options keys must be strings")
    unknown = set(adapter_options) - _ALLOWED_ADAPTER_OPTION_KEYS
    if unknown:
        raise IntegrationError(
            "invalid_configuration",
            f"unknown adapter_options key(s): {', '.join(sorted(unknown))}",
        )

    tx_duty = adapter_options.get("tx_duty_max_per_100", DEFAULT_TX_DUTY_MAX_PER_100)
    if type(tx_duty) is not int or not MIN_TX_DUTY_MAX_PER_100 <= tx_duty <= MAX_TX_DUTY_MAX_PER_100:
        raise IntegrationError(
            "invalid_configuration",
            f"tx_duty_max_per_100 must be an integer between {MIN_TX_DUTY_MAX_PER_100} and {MAX_TX_DUTY_MAX_PER_100}",
        )

    raw_peers = adapter_options.get("closed_loop_peers", ())
    if not isinstance(raw_peers, (list, tuple)) or len(raw_peers) > MAX_CLOSED_LOOP_PEERS:
        raise IntegrationError(
            "invalid_configuration",
            f"closed_loop_peers must be a list of at most {MAX_CLOSED_LOOP_PEERS} CIDR strings",
        )
    peers: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for item in raw_peers:
        if type(item) is not str or not item or item.strip() != item or "%" in item:
            raise IntegrationError("invalid_configuration", "closed_loop_peers entries must be CIDR strings")
        try:
            net = ipaddress.ip_network(item, strict=False)
        except ValueError:
            raise IntegrationError("invalid_configuration", "invalid CIDR in closed_loop_peers") from None
        if net.prefixlen == 0:
            raise IntegrationError("invalid_configuration", "closed_loop_peers CIDR prefix length must not be /0")
        if net.is_multicast or net.is_unspecified:
            raise IntegrationError("invalid_configuration", "closed_loop_peers CIDR must be usable unicast")
        if isinstance(net, ipaddress.IPv4Network):
            if net.prefixlen < MIN_CLOSED_LOOP_IPV4_PREFIXLEN:
                raise IntegrationError(
                    "invalid_configuration",
                    f"closed_loop_peers IPv4 CIDR prefix length must be >= /{MIN_CLOSED_LOOP_IPV4_PREFIXLEN}",
                )
            if net.is_reserved or net.subnet_of(_IPV4_THIS_NETWORK):
                raise IntegrationError("invalid_configuration", "closed_loop_peers CIDR must be usable unicast")
        elif isinstance(net, ipaddress.IPv6Network):
            if net.prefixlen < MIN_CLOSED_LOOP_IPV6_PREFIXLEN:
                raise IntegrationError(
                    "invalid_configuration",
                    f"closed_loop_peers IPv6 CIDR prefix length must be >= /{MIN_CLOSED_LOOP_IPV6_PREFIXLEN}",
                )
            if net.is_link_local or net.network_address.ipv4_mapped is not None:
                raise IntegrationError("invalid_configuration", "closed_loop_peers CIDR must be usable unicast")
        peers.append(net)

    hb_max = adapter_options.get("closed_loop_heartbeat_max_ms", DEFAULT_CLOSED_LOOP_HEARTBEAT_MAX_MS)
    if type(hb_max) is not int or not MIN_HEARTBEAT_MS <= hb_max <= MAX_HEARTBEAT_MS:
        raise IntegrationError(
            "invalid_configuration",
            f"closed_loop_heartbeat_max_ms must be an integer between {MIN_HEARTBEAT_MS} and {MAX_HEARTBEAT_MS}",
        )

    wasm_enabled = adapter_options.get("wasm_enabled", False)
    if type(wasm_enabled) is not bool:
        raise IntegrationError("invalid_configuration", "wasm_enabled must be a bool")

    wasm_max_memory_mib = adapter_options.get("wasm_max_memory_mib", DEFAULT_WASM_MEMORY_MIB)
    if type(wasm_max_memory_mib) is not int or not MIN_WASM_MEMORY_MIB <= wasm_max_memory_mib <= MAX_WASM_MEMORY_MIB:
        raise IntegrationError(
            "invalid_configuration",
            f"wasm_max_memory_mib must be an integer between {MIN_WASM_MEMORY_MIB} and {MAX_WASM_MEMORY_MIB}",
        )

    wasm_max_fuel_per_slot = adapter_options.get("wasm_max_fuel_per_slot", DEFAULT_WASM_FUEL_PER_SLOT)
    if (
        type(wasm_max_fuel_per_slot) is not int
        or not MIN_WASM_FUEL_PER_SLOT <= wasm_max_fuel_per_slot <= MAX_WASM_FUEL_PER_SLOT
    ):
        raise IntegrationError(
            "invalid_configuration",
            f"wasm_max_fuel_per_slot must be an integer between {MIN_WASM_FUEL_PER_SLOT} and {MAX_WASM_FUEL_PER_SLOT}",
        )

    wasm_max_init_fuel = adapter_options.get("wasm_max_init_fuel", DEFAULT_WASM_INIT_FUEL)
    if (
        type(wasm_max_init_fuel) is not int
        or not MIN_WASM_INIT_FUEL <= wasm_max_init_fuel <= MAX_WASM_INIT_FUEL
    ):
        raise IntegrationError(
            "invalid_configuration",
            f"wasm_max_init_fuel must be an integer between {MIN_WASM_INIT_FUEL} and {MAX_WASM_INIT_FUEL}",
        )

    return AdapterOptions(
        tx_duty_max_per_100=tx_duty,
        closed_loop_peers=tuple(peers),
        closed_loop_heartbeat_max_ms=hb_max,
        wasm_enabled=wasm_enabled,
        wasm_max_memory_mib=wasm_max_memory_mib,
        wasm_max_fuel_per_slot=wasm_max_fuel_per_slot,
        wasm_max_init_fuel=wasm_max_init_fuel,
    )


def serialize_adapter_options(adapter_options) -> dict:
    """Convert validated adapter_options into a plain JSON-serializable dict for the worker."""
    parsed = parse_adapter_options(adapter_options)
    return {
        "tx_duty_max_per_100": parsed.tx_duty_max_per_100,
        "closed_loop_peers": [str(net) for net in parsed.closed_loop_peers],
        "closed_loop_heartbeat_max_ms": parsed.closed_loop_heartbeat_max_ms,
        "wasm_enabled": parsed.wasm_enabled,
        "wasm_max_memory_mib": parsed.wasm_max_memory_mib,
        "wasm_max_fuel_per_slot": parsed.wasm_max_fuel_per_slot,
        "wasm_max_init_fuel": parsed.wasm_max_init_fuel,
    }


def check_static_tx_duty(
    parsed_tokens: list[tuple[str, int | None, str | None]],
    repeat: int,
    cap: int,
) -> None:
    """Verify no 100-slot window across schedule x repeat exceeds cap potential TX slots.

    LBT tokens expand to [rx(0), potential_tx(1)]. Runs in O(min(total, rep_len + 99)).
    """
    per_rep: list[int] = []
    for kind, _, _ in parsed_tokens:
        if kind == "t":
            per_rep.append(1)
        elif kind == "l":
            per_rep.append(0)
            per_rep.append(1)
        else:
            per_rep.append(0)
    rep_len = len(per_rep)
    if rep_len == 0:
        return
    total = rep_len * repeat
    # For a periodic sequence of period rep_len, every length-100 window starts at
    # an offset congruent mod rep_len to 0..rep_len-1, so scanning min(total, rep_len + 99)
    # slots visits every distinct 100-slot window including wrap across repeats.
    scan_len = min(total, rep_len + DUTY_WINDOW_SLOTS - 1)
    ring = [0] * DUTY_WINDOW_SLOTS
    tx_in_win = 0
    for idx in range(scan_len):
        flag = per_rep[idx % rep_len]
        pos = idx % DUTY_WINDOW_SLOTS
        tx_in_win += flag - ring[pos]
        ring[pos] = flag
        if tx_in_win > cap:
            raise ValueError(
                f"schedule exceeds tx_duty limit: {tx_in_win} TX slots in {DUTY_WINDOW_SLOTS}-slot window (cap {cap})"
            )


def _decode_controller_key(key_b64) -> bytes:
    if type(key_b64) is not str:
        raise ValueError("controller.key_b64 must be a base64 string")
    try:
        raw_ascii = key_b64.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("controller.key_b64 must be ASCII base64") from None
    try:
        raw = base64.b64decode(raw_ascii, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("controller.key_b64 is not valid base64") from None
    if len(raw) != CONTROLLER_KEY_BYTES:
        raise ValueError(f"controller.key_b64 must decode to exactly {CONTROLLER_KEY_BYTES} bytes")
    return raw


def _gunzip_bounded(data: bytes, max_bytes: int) -> bytes:
    """Decompress gzip data with a strict streaming byte cap to prevent gzip bombs."""
    if not data:
        raise ValueError("wasm.module_b64 is not valid gzip data")
    buf = io.BytesIO(data)
    chunks: list[bytes] = []
    total = 0
    try:
        with gzip.GzipFile(fileobj=buf, mode="rb") as gz:
            while True:
                chunk = gz.read(min(16384, max_bytes - total + 1))
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError(
                        f"decompressed wasm module exceeds maximum of {max_bytes} bytes"
                    )
                chunks.append(chunk)
    except ValueError:
        raise
    except (OSError, EOFError, zlib.error):
        raise ValueError("wasm.module_b64 is not valid gzip data") from None
    return b"".join(chunks)


def decode_wasm_module(wasm_cfg) -> tuple[bytes, str, str]:
    """Validate and decode a closed_loop wasm dict, returning (wasm_bytes, module_b64, encoding)."""
    if type(wasm_cfg) is not dict:
        raise ValueError("wasm must be an object")
    unknown = set(wasm_cfg) - {"module_b64", "encoding"}
    if unknown:
        raise ValueError(f"unknown wasm field(s): {', '.join(sorted(unknown))}")
    if "module_b64" not in wasm_cfg:
        raise ValueError("wasm.module_b64 is required")
    module_b64 = wasm_cfg["module_b64"]
    if type(module_b64) is not str or not module_b64:
        raise ValueError("wasm.module_b64 must be a nonempty base64 string")
    if len(module_b64) > MAX_WASM_B64_BYTES:
        raise ValueError(f"wasm.module_b64 exceeds maximum of {MAX_WASM_B64_BYTES} bytes")
    try:
        raw_ascii = module_b64.encode("ascii")
    except UnicodeEncodeError:
        raise ValueError("wasm.module_b64 must be ASCII base64") from None
    try:
        decoded = base64.b64decode(raw_ascii, validate=True)
    except (binascii.Error, ValueError):
        raise ValueError("wasm.module_b64 is not valid base64") from None

    encoding = wasm_cfg.get("encoding", "raw")
    if type(encoding) is not str or encoding not in WASM_ENCODINGS:
        raise ValueError("wasm.encoding must be 'raw' or 'gzip'")

    if encoding == "gzip":
        wasm_bytes = _gunzip_bounded(decoded, MAX_WASM_RAW_BYTES)
    else:
        wasm_bytes = decoded

    if len(wasm_bytes) == 0 or len(wasm_bytes) > MAX_WASM_RAW_BYTES:
        raise ValueError(
            f"wasm module size {len(wasm_bytes)} must be between 1 and {MAX_WASM_RAW_BYTES} bytes"
        )
    if len(wasm_bytes) < len(WASM_MAGIC_HEADER) or wasm_bytes[: len(WASM_MAGIC_HEADER)] != WASM_MAGIC_HEADER:
        raise ValueError("wasm module must begin with WebAssembly v1 magic header")
    return wasm_bytes, module_b64, encoding


def validate_configuration(
    profile: str,
    configuration: dict,
    *,
    device_limits,
    action_timeout_s: float = 30.0,
    adapter_options=None,
    wall_clock=time.time,
    check_start_at_clock: bool = True,
) -> dict:
    """Validate and normalize a slotted or closed_loop configuration against limits and options."""
    if profile not in VALID_PROFILES:
        raise ValueError(f"unsupported profile: {profile!r}")
    opts = parse_adapter_options(adapter_options)
    if type(configuration) is not dict:
        raise ValueError("configuration must be an object")
    has_controller = profile == CLOSED_LOOP_PROFILE and "controller" in configuration
    has_wasm = profile == CLOSED_LOOP_PROFILE and "wasm" in configuration
    if profile == CLOSED_LOOP_PROFILE:
        if has_controller and has_wasm:
            raise ValueError("closed_loop accepts either 'controller' or 'wasm', not both")
        if has_wasm:
            if not opts.wasm_enabled:
                raise IntegrationError(
                    "wasm_disabled",
                    "Wasm closed_loop controller is disabled (wasm_enabled is false)",
                )
        elif not opts.closed_loop_peers:
            if has_controller or not opts.wasm_enabled:
                raise IntegrationError(
                    "closed_loop_disabled",
                    "closed_loop profile is disabled (no closed_loop_peers configured)",
                )
    allowed_keys = ALLOWED_CONFIG_KEYS if profile == PROFILE else ALLOWED_CLOSED_LOOP_KEYS
    unknown = set(configuration) - allowed_keys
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
    has_slot_period = "slot_period_us" in configuration
    raw_period = configuration.get("slot_period_us")
    if not has_slot_period:
        slot_period_us: int | float = min_period_int_us
        period = float(min_period_int_us)
    else:
        if profile == CLOSED_LOOP_PROFILE:
            slot_period_us = _exact_int(raw_period, "slot_period_us")
            if slot_period_us <= 0:
                raise ValueError("slot_period_us must be positive")
            if slot_period_us > 0xFFFFFFFF:
                raise ValueError("slot_period_us exceeds protocol u32 limit")
            period = float(slot_period_us)
        else:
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
        if profile != CLOSED_LOOP_PROFILE:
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

    cfg_duty: int | None = None
    if "tx_duty_max_per_100" in configuration:
        cfg_duty = _exact_int(configuration["tx_duty_max_per_100"], "tx_duty_max_per_100")
        if not MIN_TX_DUTY_MAX_PER_100 <= cfg_duty <= MAX_TX_DUTY_MAX_PER_100:
            raise ValueError(
                f"tx_duty_max_per_100 must be between {MIN_TX_DUTY_MAX_PER_100} and {MAX_TX_DUTY_MAX_PER_100}"
            )
    effective_duty_cap = min(opts.tx_duty_max_per_100, cfg_duty) if cfg_duty is not None else opts.tx_duty_max_per_100

    start_at_unix_ms: int | None = None
    start_wait_s = 0.0
    if "start_at_unix_ms" in configuration and configuration["start_at_unix_ms"] is not None:
        start_at_unix_ms = _exact_int(configuration["start_at_unix_ms"], "start_at_unix_ms")
        if start_at_unix_ms <= 0:
            raise ValueError("start_at_unix_ms must be a positive integer")
        if check_start_at_clock:
            now_ms = float(wall_clock()) * 1000.0
            delta_ms = float(start_at_unix_ms) - now_ms
            if delta_ms <= 0.0:
                raise ValueError("start_at_unix_ms has already passed")
            if delta_ms > MAX_START_AT_LEAD_MS:
                raise ValueError("start_at_unix_ms must be at most 60 s in the future")
            start_wait_s = delta_ms / 1000.0

    if profile == PROFILE:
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
        planned_us = start_wait_s * 1_000_000.0 + total_slots * slot_period_us
        if planned_us > budget_s * 1_000_000.0:
            raise ValueError(
                f"planned duration {planned_us / 1e6:.3f} s exceeds "
                f"action budget of {budget_s:.3f} s"
            )

        check_static_tx_duty(parsed_tokens, repeat, effective_duty_cap)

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
    else:
        sps = _exact_int(configuration.get("sps", DEFAULT_SPS), "sps")
        if not MIN_SPS <= sps <= MAX_SPS:
            raise ValueError(f"sps must be between {MIN_SPS} and {MAX_SPS}")

        rx_samples = _exact_int(configuration.get("rx_samples", slot_samples), "rx_samples")
        if not MIN_RX_SAMPLES <= rx_samples <= MAX_RX_SAMPLES:
            raise ValueError(f"rx_samples must be between {MIN_RX_SAMPLES} and {MAX_RX_SAMPLES}")

        from . import phy as _phy

        min_frame_samples = _phy.frame_samples(0, _phy.MCS_16QAM, sps)
        if slot_samples < min_frame_samples:
            raise ValueError(
                f"slot_samples {slot_samples} is too small for sps={sps} "
                f"(shortest PHY frame requires {min_frame_samples} samples)"
            )
        if rx_samples < min_frame_samples:
            raise ValueError(
                f"rx_samples {rx_samples} is too small for sps={sps} "
                f"(shortest PHY frame requires {min_frame_samples} samples)"
            )

        raw_tx_offset = configuration.get("tx_offset_us", 0)
        tx_off = _finite_number(raw_tx_offset, "tx_offset_us")
        if tx_off < 0.0:
            raise ValueError("tx_offset_us must be non-negative")
        if tx_off > 0xFFFFFFFF:
            raise ValueError("tx_offset_us exceeds protocol u32 limit")
        tx_offset_us: int | float = int(tx_off) if tx_off.is_integer() else tx_off

        if not has_slot_period:
            min_rx_us = (2 * rx_samples * 1_000_000 + sr_hz - 1) // sr_hz
            while (
                min_rx_us * sr < 2 * rx_samples * 1_000_000
                or min_rx_us * sr_hz < 2 * rx_samples * 1_000_000
            ):
                min_rx_us += 1
            if type(tx_offset_us) is int and type(raw_sr) is int:
                tx_num = 10 * (tx_offset_us * raw_sr + slot_samples * 1_000_000)
                tx_den = 7 * raw_sr
                min_tx_us = (tx_num + tx_den - 1) // tx_den
            else:
                tx_off_f = Fraction(tx_off)
                sr_f = Fraction(sr)
                sr_hz_f = Fraction(sr_hz)
                need_f = max(
                    (tx_off_f + Fraction(slot_samples * 1_000_000, sr_f)) * Fraction(10, 7),
                    (tx_off_f + Fraction(slot_samples * 1_000_000, sr_hz_f)) * Fraction(10, 7),
                )
                min_tx_us = math.ceil(need_f)
            slot_period_us = max(int(slot_period_us), min_rx_us, min_tx_us)
            if slot_period_us > 0xFFFFFFFF:
                raise ValueError("slot_period_us exceeds protocol u32 limit")
        else:
            assert type(slot_period_us) is int
            if type(raw_sr) is int:
                rx_too_long = 2 * rx_samples * 1_000_000 > slot_period_us * raw_sr
            else:
                rx_too_long = (
                    2 * rx_samples * 1_000_000 > slot_period_us * sr
                    or 2 * rx_samples * 1_000_000 > slot_period_us * sr_hz
                )
            if rx_too_long:
                raise ValueError(
                    "rx_samples / sample_rate must be <= 50% of slot_period_us in closed_loop"
                )

            if type(raw_sr) is int and type(raw_tx_offset) is int:
                tx_too_long = (
                    10 * (raw_tx_offset * raw_sr + slot_samples * 1_000_000)
                    > 7 * slot_period_us * raw_sr
                )
            else:
                tx_off_f = Fraction(tx_off)
                sr_f = Fraction(sr)
                sr_hz_f = Fraction(sr_hz)
                limit_f = Fraction(7 * slot_period_us, 10)
                tx_too_long = (
                    tx_off_f + Fraction(slot_samples * 1_000_000, sr_f) > limit_f
                    or tx_off_f + Fraction(slot_samples * 1_000_000, sr_hz_f) > limit_f
                )
            if tx_too_long:
                raise ValueError(
                    "tx_offset_us + slot_samples / sample_rate must be <= 70% of slot_period_us in closed_loop"
                )

        raw_power_levels = configuration.get("power_levels_db", [0.0])
        if type(raw_power_levels) is not list or not 1 <= len(raw_power_levels) <= MAX_POWER_LEVELS:
            raise ValueError(
                f"power_levels_db must be a list of 1..{MAX_POWER_LEVELS} values in [{MIN_POWER_LEVEL_DB:g}, {MAX_POWER_LEVEL_DB:g}] dB"
            )
        norm_power_levels: list[float] = []
        for idx, raw_pwr in enumerate(raw_power_levels):
            pwr = _finite_number(raw_pwr, f"power_levels_db[{idx}]")
            if not MIN_POWER_LEVEL_DB <= pwr <= MAX_POWER_LEVEL_DB:
                raise ValueError(
                    f"power_levels_db[{idx}] must be between {MIN_POWER_LEVEL_DB:g} and {MAX_POWER_LEVEL_DB:g} dB"
                )
            norm_power_levels.append(pwr)

        if "max_slots" not in configuration:
            raise ValueError("max_slots is required")
        max_slots = _exact_int(configuration["max_slots"], "max_slots")
        if not 1 <= max_slots <= MAX_TOTAL_SLOTS:
            raise ValueError(f"max_slots must be between 1 and {MAX_TOTAL_SLOTS}")
        pre_slot_s = start_wait_s if has_wasm else max(HELLO_TIMEOUT_S, start_wait_s)
        planned_us = pre_slot_s * 1_000_000.0 + max_slots * slot_period_us
        if planned_us > budget_s * 1_000_000.0:
            raise ValueError(
                f"planned duration {planned_us / 1e6:.3f} s exceeds "
                f"action budget of {budget_s:.3f} s"
            )
        if slot_period_us > 0xFFFFFFFF:
            raise ValueError("slot_period_us exceeds protocol u32 limit")

        default_action = configuration.get("default_action", "listen")
        if type(default_action) is not str or default_action not in DEFAULT_ACTIONS:
            raise ValueError("default_action must be 'listen' or 'idle'")

        if has_wasm:
            if "heartbeat_ms" in configuration:
                raise ValueError("heartbeat_ms is not allowed when using wasm controller")
            _wasm_bytes, module_b64, wasm_encoding = decode_wasm_module(configuration["wasm"])
            normalized = {
                "sample_rate": sr_hz,
                "slot_samples": slot_samples,
                "rx_samples": rx_samples,
                "tx_offset_us": tx_offset_us,
                "slot_period_us": slot_period_us,
                "channels": norm_channels,
                "tx_gain_db": tx_gain_db,
                "rx_gain_db": rx_gain_db,
                "sps": sps,
                "power_levels_db": norm_power_levels,
                "max_slots": max_slots,
                "wasm": {
                    "module_b64": module_b64,
                    "encoding": wasm_encoding,
                },
                "default_action": default_action,
            }
        else:
            if "controller" not in configuration:
                raise ValueError("either controller or wasm is required")
            raw_ctrl = configuration["controller"]
            if type(raw_ctrl) is not dict or set(raw_ctrl) != {"host", "port", "key_b64"}:
                raise ValueError("controller must be an object with exact host, port, and key_b64 fields")
            raw_host = raw_ctrl["host"]
            if type(raw_host) is not str or not raw_host or raw_host.strip() != raw_host or "%" in raw_host:
                raise ValueError("controller.host must be an IPv4 or IPv6 address literal")
            try:
                ctrl_addr = ipaddress.ip_address(raw_host)
            except ValueError:
                raise ValueError("controller.host must be an IPv4 or IPv6 address literal (DNS names not allowed)") from None
            if isinstance(ctrl_addr, ipaddress.IPv6Address) and ctrl_addr.ipv4_mapped is not None:
                raise ValueError("controller.host must not be an IPv4-mapped IPv6 address")
            if ctrl_addr.is_unspecified or ctrl_addr.is_multicast:
                raise ValueError("controller.host must be a usable unicast IP address")
            if isinstance(ctrl_addr, ipaddress.IPv4Address):
                if (
                    ctrl_addr.is_reserved
                    or ctrl_addr == _IPV4_LIMITED_BROADCAST
                    or ctrl_addr in _IPV4_THIS_NETWORK
                ):
                    raise ValueError("controller.host must be a usable unicast IP address")
            elif isinstance(ctrl_addr, ipaddress.IPv6Address):
                if ctrl_addr.is_link_local or (ctrl_addr.is_reserved and not ctrl_addr.is_loopback):
                    raise ValueError("controller.host must be a usable unicast IP address")
            matching_peers = [
                net
                for net in opts.closed_loop_peers
                if ctrl_addr.version == net.version and ctrl_addr in net
            ]
            if not matching_peers:
                raise IntegrationError(
                    "closed_loop_peer_denied",
                    "controller host is outside configured closed_loop_peers",
                )
            if isinstance(ctrl_addr, ipaddress.IPv4Address) and any(
                net.prefixlen < 31 and ctrl_addr in (net.network_address, net.broadcast_address)
                for net in matching_peers
            ):
                raise ValueError(
                    "controller.host must not be the network or broadcast address of a matching IPv4 peer CIDR"
                )
            ctrl_port = _exact_int(raw_ctrl["port"], "controller.port")
            if not MIN_CONTROLLER_PORT <= ctrl_port <= MAX_CONTROLLER_PORT:
                raise ValueError(f"controller.port must be between {MIN_CONTROLLER_PORT} and {MAX_CONTROLLER_PORT}")
            raw_key = raw_ctrl["key_b64"]
            _decode_controller_key(raw_key)

            if "heartbeat_ms" in configuration:
                heartbeat_ms = _exact_int(configuration["heartbeat_ms"], "heartbeat_ms")
                if not MIN_HEARTBEAT_MS <= heartbeat_ms <= opts.closed_loop_heartbeat_max_ms:
                    raise ValueError(
                        f"heartbeat_ms must be between {MIN_HEARTBEAT_MS} and {opts.closed_loop_heartbeat_max_ms}"
                    )
            else:
                heartbeat_ms = min(DEFAULT_HEARTBEAT_MS, opts.closed_loop_heartbeat_max_ms)

            normalized = {
                "sample_rate": sr_hz,
                "slot_samples": slot_samples,
                "rx_samples": rx_samples,
                "tx_offset_us": tx_offset_us,
                "slot_period_us": slot_period_us,
                "channels": norm_channels,
                "tx_gain_db": tx_gain_db,
                "rx_gain_db": rx_gain_db,
                "sps": sps,
                "power_levels_db": norm_power_levels,
                "max_slots": max_slots,
                "controller": {
                    "host": str(ctrl_addr),
                    "port": ctrl_port,
                    "key_b64": raw_key,
                },
                "heartbeat_ms": heartbeat_ms,
                "default_action": default_action,
            }

    if cfg_duty is not None:
        normalized["tx_duty_max_per_100"] = cfg_duty
    if start_at_unix_ms is not None:
        normalized["start_at_unix_ms"] = start_at_unix_ms

    try:
        return object_data(normalized, max_bytes=MAX_REQUEST_BYTES)
    except IntegrationError as exc:
        raise ValueError(str(exc)) from None
