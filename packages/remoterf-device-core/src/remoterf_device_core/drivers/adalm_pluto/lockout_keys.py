# Copyright (C) 2026 RemoteRF
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

"""Pluto lockout init keys and parser. No libiio/numpy/IDL import, so load and
deployment checks work without native or driver modules."""
from __future__ import annotations

from collections.abc import Mapping
import math
import re

from remoterf_device_core.freq_ranges import FREQ_RANGE_KEYS, parse_freq_limits

LOCKOUT_KEYS: frozenset[str] = frozenset({
    "tx_min_freq", "tx_max_freq", "admin_group_override", "tx_max_gain_db",
    "tx_enabled", "park_tx_lo", "allow_rf_loopback", "allow_dds",
    "tx_max_dds_scale", "allow_cyclic_tx", "tx_max_buffer_samples",
    "max_sample_rate", "tx_allowed_channels", "rx_min_freq", "rx_max_freq",
    "lockout_allow_methods",
})
ALL_LOCKOUT_KEYS: frozenset[str] = LOCKOUT_KEYS | FREQ_RANGE_KEYS
_BOOL_KEYS = {"admin_group_override", "tx_enabled", "allow_rf_loopback", "allow_dds", "allow_cyclic_tx"}
_FREQ_KEYS = {"tx_min_freq", "tx_max_freq", "rx_min_freq", "rx_max_freq", "park_tx_lo"}
_AD9363_BOUNDS = (325e6, 3.8e9)
_AD9364_BOUNDS = (70e6, 6e9)
_AD9361_TX_GAIN_STEP_DB = 0.25


def _snap_tx_gain_cap_db(cap: float) -> float:
    """Snap a TX gain cap down onto the AD9361 0.25 dB attenuation grid."""
    return math.floor(cap / _AD9361_TX_GAIN_STEP_DB) * _AD9361_TX_GAIN_STEP_DB


def _quantize_tx_gain_db(gain: float) -> float:
    """Worst-case AD9361 TX hardware gain after 0.25 dB attenuation truncation."""
    return math.ceil(gain / _AD9361_TX_GAIN_STEP_DB) * _AD9361_TX_GAIN_STEP_DB


def _pluto_default_park_freq(side_limits) -> float | None:
    if side_limits.allow is not None:
        ad9363_lo, ad9363_hi = _AD9363_BOUNDS
        for lo, hi in side_limits.effective_allow():
            clipped_lo = max(lo, ad9363_lo)
            clipped_hi = min(hi, ad9363_hi)
            if clipped_lo <= clipped_hi:
                mid = (clipped_lo + clipped_hi) / 2.0
                if side_limits.allows_freq(mid):
                    return mid
    park = side_limits.default_park_freq(fallback=915e6, bounds=_AD9363_BOUNDS)
    if park is not None:
        return park
    return side_limits.default_park_freq(fallback=915e6, bounds=_AD9364_BOUNDS)


def _config_number(key, value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError(f"{key} must be a finite number")
    try:
        value = float(value)
    except (ValueError, OverflowError):
        raise ValueError(f"{key} must be a finite number") from None
    if not math.isfinite(value) or not low <= value <= high:
        raise ValueError(f"{key} must be between {low:g} and {high:g}")
    return value


def parse_lockouts(init) -> dict | None:
    if init is None:
        return None
    if not isinstance(init, Mapping):
        raise ValueError("init must be a mapping")
    known = {
        "tx_lo", "rx_lo", "sample_rate", "tx_rf_bandwidth", "rx_rf_bandwidth",
        "rx_buffer_size", "tx_enabled_channels", "rx_enabled_channels", "serial", "ip",
        "usb", "usb_port", "ykush", "ykush_cmd", "multi_tap",
        "poe", "POE", "poe_port", "poe_switch", "poe_user",
    }
    for key in init:
        if not isinstance(key, str):
            raise ValueError("init keys must be strings")
        lower = key.lower()
        if lower in ALL_LOCKOUT_KEYS and key != lower:
            raise ValueError(f"lockout key {key!r} must be lowercase ({lower})")
        if (key not in ALL_LOCKOUT_KEYS and key not in known
                and (lower.startswith(("tx_", "rx_")) or any(word in lower for word in (
                    "freq", "gain", "lockout", "admin", "allow", "deny", "override", "enable", "disable",
                    "only", "rate", "sample", "max", "min", "nabled", "scale", "dds", "cyclic",
                    "buffer", "park", "tx_lo", "loopback", "channel")))):
            raise ValueError(f"unknown lockout-like init key: {key!r}")
    cfg = {key: init[key] for key in ALL_LOCKOUT_KEYS if key in init}
    if not cfg:
        return None
    limits = parse_freq_limits(
        init,
        min_hz=70e6,
        max_hz=6e9,
        strict_min_max=True,
        reject_unknown=False,
    )
    for key, value in list(cfg.items()):
        if key in _BOOL_KEYS:
            if type(value) is not bool:
                raise ValueError(f"{key} must be a bool")
        elif key == "park_tx_lo":
            cfg[key] = _config_number(key, value, 70e6, 6e9)
        elif key in _FREQ_KEYS or key in FREQ_RANGE_KEYS:
            continue
        elif key == "max_sample_rate":
            cfg[key] = _config_number(key, value, 521e3, 61.44e6)
        elif key == "tx_max_gain_db":
            cfg[key] = _snap_tx_gain_cap_db(_config_number(key, value, -89.75, 0))
        elif key == "tx_max_dds_scale":
            cfg[key] = _config_number(key, value, 0, 1)
        elif key == "tx_max_buffer_samples":
            if type(value) is not int or value <= 0:
                raise ValueError(f"{key} must be a positive integer")
        elif key == "tx_allowed_channels":
            if (not isinstance(value, list) or not value
                    or any(type(c) is not int or c not in (0, 1) for c in value)
                    or len(set(value)) != len(value)):
                raise ValueError(f"{key} must be a nonempty list of distinct channels (0 or 1)")
            cfg[key] = list(value)
        elif key == "lockout_allow_methods":
            if (not isinstance(value, list) or any(
                    not isinstance(name, str) or not re.fullmatch(r"(?:set|call)_[A-Za-z0-9_]+", name)
                    for name in value)):
                raise ValueError(f"{key} must be a list of set_ or call_ method names")
            cfg[key] = list(value)
    if limits is not None:
        for side in ("tx", "rx"):
            side_limits = getattr(limits, side)
            lo, hi = f"{side}_min_freq", f"{side}_max_freq"
            allow_key, deny_key = f"{side}_allow", f"{side}_deny"
            if lo in cfg and side_limits.allow is not None:
                cfg[lo], cfg[hi] = side_limits.allow[0]
            if allow_key in cfg:
                cfg[allow_key] = side_limits.allow
            if deny_key in cfg:
                cfg[deny_key] = side_limits.deny
            if side_limits.is_active:
                initial = f"{side}_lo"
                if initial in init:
                    value = _config_number(initial, init[initial], 70e6, 6e9)
                    if not side_limits.allows_freq(value):
                        raise ValueError(f"init {initial} is outside the configured {side.upper()} range")
        cfg["_freq_limits"] = limits
    tx_keys = ALL_LOCKOUT_KEYS - {
        "rx_min_freq", "rx_max_freq", "rx_allow", "rx_deny",
        "admin_group_override", "lockout_allow_methods",
    }
    cfg.setdefault("allow_rf_loopback", not bool(tx_keys.intersection(init)))
    cfg.setdefault("admin_group_override", False)
    cfg.setdefault("tx_enabled", True)
    cfg.setdefault("allow_dds", True)
    cfg.setdefault("allow_cyclic_tx", True)
    cfg.setdefault("lockout_allow_methods", [])
    tx_limits = limits.tx if limits is not None else None
    if "park_tx_lo" not in cfg:
        if tx_limits is not None and tx_limits.is_active:
            park = _pluto_default_park_freq(tx_limits)
            if park is None:
                if cfg["tx_enabled"]:
                    raise ValueError("no allowed TX range remains outside tx_deny for park_tx_lo")
                park = 915e6
            cfg["park_tx_lo"] = park
        else:
            cfg["park_tx_lo"] = 915e6
    elif tx_limits is not None and tx_limits.is_active and not tx_limits.allows_freq(cfg["park_tx_lo"]):
        raise ValueError("park_tx_lo is outside the configured TX range")
    return cfg
