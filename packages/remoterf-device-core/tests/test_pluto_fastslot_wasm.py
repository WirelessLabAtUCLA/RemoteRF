"""Sandboxed WebAssembly (RRFS-WASM v1) closed-loop controller tests for pluto_fastslot."""
from __future__ import annotations

import base64
import csv
import gzip
from pathlib import Path
import struct
import sys
import time
from types import MappingProxyType, SimpleNamespace
from threading import Event

import numpy as np
import pytest
import wasmtime

from remoterf_device_core.adapters import pluto_fastslot
from remoterf_device_core.adapters.pluto_fastslot import (
    PlutoFastslot,
    control,
    phy,
    wasm_runtime,
    worker,
)
from remoterf_device_core.adapters.pluto_fastslot.validator import (
    CLOSED_LOOP_PROFILE,
    MAX_IQ_AMPLITUDE,
    MAX_WASM_B64_BYTES,
    MAX_WASM_RAW_BYTES,
    MIN_TX_GAIN_DB,
    WASM_MAGIC_HEADER,
    decode_wasm_module,
    parse_adapter_options,
    serialize_adapter_options,
    serialize_device_limits,
    validate_configuration,
)
from remoterf_device_core.integrations.payload import IntegrationError, MAX_REQUEST_BYTES, object_data
from test_pluto_fastslot_adapter import ThreadedWorkerProcesses
from test_pluto_fastslot_worker import FakeClock, FakePluto


# --- WAT helpers compiled via built-in wasmtime.wat2wasm (no external compiler) ---

def _wat(source: str) -> bytes:
    return bytes(wasmtime.wat2wasm(source))


def _wasm_cfg(wasm_bytes: bytes, *, compress: bool = False) -> dict:
    if compress:
        return {
            "module_b64": base64.b64encode(gzip.compress(wasm_bytes, compresslevel=9, mtime=0)).decode("ascii"),
            "encoding": "gzip",
        }
    return {
        "module_b64": base64.b64encode(wasm_bytes).decode("ascii"),
        "encoding": "raw",
    }


def _limits(**overrides) -> dict:
    base = {
        "tx_min_freq": 902_000_000,
        "tx_max_freq": 928_000_000,
        "tx_max_gain_db": -10.0,
        "tx_enabled": True,
    }
    base.update(overrides)
    return serialize_device_limits(base)


def _wasm_opts(**overrides) -> dict:
    base = {"wasm_enabled": True}
    base.update(overrides)
    return serialize_adapter_options(base)


def _wasm_job(
    wasm_bytes: bytes,
    *,
    compress: bool = False,
    max_slots: int = 12,
    slot_period_us: int = 10_000,
    slot_samples: int = 4096,
    rx_samples: int | None = None,
    tx_offset_us: int | float = 0,
    sps: int = 4,
    channels: list[int] | None = None,
    power_levels_db: list[float] | None = None,
    default_action: str = "listen",
    tx_duty_max_per_100: int | None = None,
    start_at_unix_ms: int | None = None,
    opts_override: dict | None = None,
    limits_override: dict | None = None,
    action_timeout_s: float = 30.0,
    wall_clock=time.time,
) -> dict:
    limits = _limits(**(limits_override or {}))
    opts = _wasm_opts(**(opts_override or {}))
    raw_cfg: dict = {
        "sample_rate": 2_000_000,
        "slot_samples": slot_samples,
        "slot_period_us": slot_period_us,
        "channels": [915_000_000, 920_000_000] if channels is None else channels,
        "tx_gain_db": -15.0,
        "rx_gain_db": 25.0,
        "sps": sps,
        "power_levels_db": [0.0, -6.0] if power_levels_db is None else power_levels_db,
        "max_slots": max_slots,
        "wasm": _wasm_cfg(wasm_bytes, compress=compress),
        "default_action": default_action,
    }
    if rx_samples is not None:
        raw_cfg["rx_samples"] = rx_samples
    if tx_offset_us:
        raw_cfg["tx_offset_us"] = tx_offset_us
    if tx_duty_max_per_100 is not None:
        raw_cfg["tx_duty_max_per_100"] = tx_duty_max_per_100
    if start_at_unix_ms is not None:
        raw_cfg["start_at_unix_ms"] = start_at_unix_ms
    cfg = validate_configuration(
        CLOSED_LOOP_PROFILE,
        raw_cfg,
        device_limits=limits,
        action_timeout_s=action_timeout_s,
        adapter_options=opts,
        wall_clock=wall_clock,
    )
    return {
        "mode": "run",
        "job_id": "run-0001",
        "selector": {"serial": "10447392da11", "uri": "ip:192.168.4.101"},
        "device_limits": limits,
        "adapter_options": opts,
        "profile": CLOSED_LOOP_PROFILE,
        "configuration": cfg,
        "action_timeout_s": action_timeout_s,
        "artifact_name": "run-0001.csv",
    }


# Reactive echo controller in WAT:
#   - Buffer at linear memory offset 1024 (512 bytes)
#   - Globals: g_channels (from Hello.channels)
#   - rrfs_init: stores channels, schedules slot 0 as ACT_LISTEN on ch 0
#   - rrfs_on_obs:
#       if rx_ok == 1: copies rx link_id/seq/payload (up to 16 B) into ACT_TX decision
#                      for slot + 1 on ch = (obs.ch + 1) % g_channels, mcs = QPSK (1), pwr_idx = 0
#       else:          schedules ACT_LISTEN for slot + 1 on ch = (obs.ch + 1) % g_channels
WAT_REACTIVE_ECHO = """
(module
  (memory (export "memory") 1)
  (global $g_channels (mut i32) (i32.const 1))

  (func (export "rrfs_buf_ptr") (result i32)
    (i32.const 1024))

  (func (export "rrfs_init") (param $hello_len i32) (result i32)
    (local $ch i32)
    ;; Hello.channels at buf + 4
    (local.set $ch (i32.load8_u (i32.const 1028)))
    (if (i32.gt_u (local.get $ch) (i32.const 0))
      (then (global.set $g_channels (local.get $ch))))
    ;; Decision for slot 0: ACT_LISTEN(1) on ch 0
    (i32.store   (i32.const 1024) (i32.const 0)) ;; for_slot = 0
    (i32.store8  (i32.const 1028) (i32.const 1)) ;; act = ACT_LISTEN
    (i32.store8  (i32.const 1029) (i32.const 0)) ;; ch = 0
    (i32.store8  (i32.const 1030) (i32.const 0)) ;; mcs = 0
    (i32.store8  (i32.const 1031) (i32.const 0)) ;; pwr_idx = 0
    (i32.store8  (i32.const 1032) (i32.const 0)) ;; link_id = 0
    (i32.store8  (i32.const 1033) (i32.const 0)) ;; kind = 0
    (i32.store16 (i32.const 1034) (i32.const 0)) ;; seq = 0
    (i32.store8  (i32.const 1036) (i32.const 0)) ;; plen = 0
    (i32.const 13))

  (func (export "rrfs_on_obs") (param $obs_len i32) (result i32)
    (local $slot i32)
    (local $ch i32)
    (local $rx_ok i32)
    (local $next_ch i32)
    (local $link_id i32)
    (local $seq i32)
    (local $plen i32)
    (local $i i32)

    (local.set $slot  (i32.load    (i32.const 1024))) ;; Obs.slot
    (local.set $ch    (i32.load8_u (i32.const 1038))) ;; Obs.ch (offset 14)
    (local.set $rx_ok (i32.load8_u (i32.const 1047))) ;; Obs.rx_ok (offset 23)
    (local.set $next_ch
      (i32.rem_u (i32.add (local.get $ch) (i32.const 1)) (global.get $g_channels)))

    (if (i32.eq (local.get $rx_ok) (i32.const 1))
      (then
        ;; Read RX header at buf + 24: link_id(0), kind(1), seq(2..3), mcs(4), plen(5)
        (local.set $link_id (i32.load8_u  (i32.const 1048)))
        (local.set $seq     (i32.load16_u (i32.const 1050)))
        (local.set $plen    (i32.load8_u  (i32.const 1053)))
        (if (i32.gt_u (local.get $plen) (i32.const 16))
          (then (local.set $plen (i32.const 16))))
        ;; Copy RX payload (buf + 30) to temp area (offset 2048) before overwriting buf
        (local.set $i (i32.const 0))
        (block $copy_done
          (loop $copy_loop
            (br_if $copy_done (i32.ge_u (local.get $i) (local.get $plen)))
            (i32.store8
              (i32.add (i32.const 2048) (local.get $i))
              (i32.load8_u (i32.add (i32.const 1054) (local.get $i))))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br $copy_loop)))
        ;; Write TX decision for slot + 1
        (i32.store   (i32.const 1024) (i32.add (local.get $slot) (i32.const 1)))
        (i32.store8  (i32.const 1028) (i32.const 2)) ;; ACT_TX
        (i32.store8  (i32.const 1029) (local.get $next_ch))
        (i32.store8  (i32.const 1030) (i32.const 1)) ;; MCS_QPSK
        (i32.store8  (i32.const 1031) (i32.const 0)) ;; pwr_idx = 0
        (i32.store8  (i32.const 1032) (local.get $link_id))
        (i32.store8  (i32.const 1033) (i32.const 2)) ;; kind = ACK(2)
        (i32.store16 (i32.const 1034) (local.get $seq))
        (i32.store8  (i32.const 1036) (local.get $plen))
        (local.set $i (i32.const 0))
        (block $out_done
          (loop $out_loop
            (br_if $out_done (i32.ge_u (local.get $i) (local.get $plen)))
            (i32.store8
              (i32.add (i32.const 1037) (local.get $i))
              (i32.load8_u (i32.add (i32.const 2048) (local.get $i))))
            (local.set $i (i32.add (local.get $i) (i32.const 1)))
            (br $out_loop)))
        (return (i32.add (i32.const 13) (local.get $plen)))))

    ;; Otherwise LISTEN on next_ch for slot + 1
    (i32.store   (i32.const 1024) (i32.add (local.get $slot) (i32.const 1)))
    (i32.store8  (i32.const 1028) (i32.const 1)) ;; ACT_LISTEN
    (i32.store8  (i32.const 1029) (local.get $next_ch))
    (i32.store8  (i32.const 1030) (i32.const 0))
    (i32.store8  (i32.const 1031) (i32.const 0))
    (i32.store8  (i32.const 1032) (i32.const 0))
    (i32.store8  (i32.const 1033) (i32.const 0))
    (i32.store16 (i32.const 1034) (i32.const 0))
    (i32.store8  (i32.const 1036) (i32.const 0))
    (i32.const 13))
)
"""

WAT_MINIMAL_NOOP = """
(module
  (memory (export "memory") 1)
  (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
  (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
  (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0))
)
"""


# =============================================================================
# 1. Operator adapter_options & Validator Tests
# =============================================================================

def test_wasm_adapter_options_defaults_roundtrip_and_bounds():
    defaults = parse_adapter_options(None)
    assert defaults.wasm_enabled is False
    assert defaults.wasm_max_memory_mib == 4
    assert defaults.wasm_max_fuel_per_slot == 2_000_000
    assert defaults.wasm_max_init_fuel == 10_000_000

    custom = {
        "wasm_enabled": True,
        "wasm_max_memory_mib": 8,
        "wasm_max_fuel_per_slot": 500_000,
        "wasm_max_init_fuel": 25_000_000,
    }
    parsed = parse_adapter_options(custom)
    assert parsed.wasm_enabled is True
    assert parsed.wasm_max_memory_mib == 8
    assert parsed.wasm_max_fuel_per_slot == 500_000
    assert parsed.wasm_max_init_fuel == 25_000_000

    serialized = serialize_adapter_options(custom)
    assert serialized["wasm_enabled"] is True
    assert serialized["wasm_max_memory_mib"] == 8
    assert serialized["wasm_max_fuel_per_slot"] == 500_000
    assert serialized["wasm_max_init_fuel"] == 25_000_000
    assert parse_adapter_options(serialized) == parsed

    bad_opts_list = [
        {"wasm_enabled": 1},
        {"wasm_enabled": "true"},
        {"wasm_max_memory_mib": 0},
        {"wasm_max_memory_mib": 17},
        {"wasm_max_memory_mib": True},
        {"wasm_max_memory_mib": 4.0},
        {"wasm_max_fuel_per_slot": 9_999},
        {"wasm_max_fuel_per_slot": 50_000_001},
        {"wasm_max_fuel_per_slot": False},
        {"wasm_max_init_fuel": 9_999},
        {"wasm_max_init_fuel": 100_000_001},
        {"wasm_max_init_fuel": True},
    ]
    for bad in bad_opts_list:
        with pytest.raises(IntegrationError) as exc:
            parse_adapter_options(bad)
        assert exc.value.code == "invalid_configuration", f"expected invalid_configuration for {bad}"


def test_validator_wasm_gating_exclusivity_heartbeat_and_payload_checks():
    wasm_bytes = _wat(WAT_MINIMAL_NOOP)
    base_cfg = {
        "sample_rate": 2_000_000,
        "slot_samples": 4096,
        "slot_period_us": 10_000,
        "channels": [915_000_000],
        "tx_gain_db": -20.0,
        "rx_gain_db": 20.0,
        "max_slots": 10,
        "wasm": _wasm_cfg(wasm_bytes),
    }

    # 1. Fail-closed when wasm_enabled is False (even when closed_loop_peers is set).
    for opts in ({}, {"closed_loop_peers": ["127.0.0.0/8"]}, {"wasm_enabled": False}):
        with pytest.raises(IntegrationError) as exc:
            validate_configuration(CLOSED_LOOP_PROFILE, base_cfg, device_limits=_limits(), adapter_options=opts)
        assert exc.value.code == "wasm_disabled"

    # 2. Allowed when wasm_enabled=True with NO closed_loop_peers configured!
    norm = validate_configuration(
        CLOSED_LOOP_PROFILE,
        base_cfg,
        device_limits=_limits(),
        adapter_options={"wasm_enabled": True},
    )
    assert "wasm" in norm and "controller" not in norm and "heartbeat_ms" not in norm
    assert norm["wasm"]["encoding"] == "raw"
    # Idempotent re-validation
    assert validate_configuration(
        CLOSED_LOOP_PROFILE, norm, device_limits=_limits(), adapter_options={"wasm_enabled": True}
    ) == norm

    # 3. UDP controller still fails with closed_loop_disabled if closed_loop_peers is empty even when wasm_enabled=True.
    udp_cfg = dict(base_cfg)
    del udp_cfg["wasm"]
    udp_cfg["controller"] = {
        "host": "127.0.0.1",
        "port": 9999,
        "key_b64": base64.b64encode(bytes(32)).decode("ascii"),
    }
    with pytest.raises(IntegrationError) as exc_udp:
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            udp_cfg,
            device_limits=_limits(),
            adapter_options={"wasm_enabled": True},
        )
    assert exc_udp.value.code == "closed_loop_disabled"

    # 4. Mutually exclusive: both controller and wasm rejected.
    both_cfg = dict(base_cfg, controller=udp_cfg["controller"])
    with pytest.raises(ValueError, match="not both"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            both_cfg,
            device_limits=_limits(),
            adapter_options={"wasm_enabled": True, "closed_loop_peers": ["127.0.0.0/8"]},
        )

    # 5. Neither controller nor wasm rejected.
    neither_cfg = dict(base_cfg)
    del neither_cfg["wasm"]
    with pytest.raises(ValueError, match="controller or wasm"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            neither_cfg,
            device_limits=_limits(),
            adapter_options={"wasm_enabled": True},
        )

    # 6. heartbeat_ms rejected with wasm.
    with pytest.raises(ValueError, match="heartbeat_ms"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            dict(base_cfg, heartbeat_ms=250),
            device_limits=_limits(),
            adapter_options={"wasm_enabled": True},
        )

    # 7. Pre-slot budget: Wasm does NOT reserve 5 s HELLO timeout!
    # action_timeout_s=30 -> budget=25 s -> 2500 slots * 10 ms = 25.0 s fits for Wasm, 2501 fails.
    ok_25s = validate_configuration(
        CLOSED_LOOP_PROFILE,
        dict(base_cfg, max_slots=2500),
        device_limits=_limits(),
        action_timeout_s=30.0,
        adapter_options={"wasm_enabled": True},
    )
    assert ok_25s["max_slots"] == 2500
    with pytest.raises(ValueError, match="action budget"):
        validate_configuration(
            CLOSED_LOOP_PROFILE,
            dict(base_cfg, max_slots=2501),
            device_limits=_limits(),
            action_timeout_s=30.0,
            adapter_options={"wasm_enabled": True},
        )


def test_validator_wasm_magic_gzip_bomb_and_size_caps():
    good_wasm = _wat(WAT_MINIMAL_NOOP)

    # Valid gzip encoding decodes to exact wasm bytes.
    decoded, _b64, enc = decode_wasm_module(_wasm_cfg(good_wasm, compress=True))
    assert enc == "gzip" and decoded == good_wasm

    # Default encoding is "raw".
    decoded2, _b642, enc2 = decode_wasm_module({"module_b64": base64.b64encode(good_wasm).decode("ascii")})
    assert enc2 == "raw" and decoded2 == good_wasm

    # Gzip bomb: 2 MiB of zeros compresses to ~2 KiB (< 112 KiB b64), must be rejected cleanly by streaming cap!
    bomb_raw = WASM_MAGIC_HEADER + b"\x00" * (2 * 1024 * 1024)
    bomb_gz = gzip.compress(bomb_raw, compresslevel=9)
    assert len(bomb_gz) < 8192
    with pytest.raises(ValueError, match="exceeds maximum"):
        decode_wasm_module({"module_b64": base64.b64encode(bomb_gz).decode("ascii"), "encoding": "gzip"})

    # Exact boundary: 256 KiB decompressed via gzip succeeds (with valid magic header); 256 KiB + 1 fails.
    exact_256k = WASM_MAGIC_HEADER + b"\x00" * (MAX_WASM_RAW_BYTES - len(WASM_MAGIC_HEADER))
    exact_256k_gz = gzip.compress(exact_256k, compresslevel=9)
    dec_exact, _, _ = decode_wasm_module({"module_b64": base64.b64encode(exact_256k_gz).decode("ascii"), "encoding": "gzip"})
    assert len(dec_exact) == MAX_WASM_RAW_BYTES

    over_256k = exact_256k + b"\x00"
    over_256k_gz = gzip.compress(over_256k, compresslevel=9)
    with pytest.raises(ValueError, match="exceeds maximum"):
        decode_wasm_module({"module_b64": base64.b64encode(over_256k_gz).decode("ascii"), "encoding": "gzip"})

    # Oversized module_b64 (> 112 KiB = 114_688 chars) rejected.
    raw_max_b64_ok = WASM_MAGIC_HEADER + b"\x00" * ((MAX_WASM_B64_BYTES // 4) * 3 - len(WASM_MAGIC_HEADER))
    b64_ok = base64.b64encode(raw_max_b64_ok).decode("ascii")
    assert len(b64_ok) == MAX_WASM_B64_BYTES
    norm_max = validate_configuration(
        CLOSED_LOOP_PROFILE,
        {
            "sample_rate": 2_000_000,
            "slot_samples": 4096,
            "slot_period_us": 10_000,
            "channels": [915_000_000],
            "max_slots": 4,
            "wasm": {"module_b64": b64_ok, "encoding": "raw"},
        },
        device_limits=_limits(),
        adapter_options={"wasm_enabled": True},
    )
    assert object_data(norm_max, max_bytes=MAX_REQUEST_BYTES) == norm_max

    raw_over_b64 = raw_max_b64_ok + b"\x00\x00\x00"
    b64_over = base64.b64encode(raw_over_b64).decode("ascii")
    assert len(b64_over) > MAX_WASM_B64_BYTES
    with pytest.raises(ValueError, match="module_b64 exceeds maximum"):
        decode_wasm_module({"module_b64": b64_over, "encoding": "raw"})

    # Various malformed wasm dicts
    bad_payloads = [
        "not-a-dict",
        {},
        {"module_b64": ""},
        {"module_b64": "not!base64!"},
        {"module_b64": "é" * 8},
        {"module_b64": base64.b64encode(good_wasm).decode("ascii"), "encoding": "zstd"},
        {"module_b64": base64.b64encode(good_wasm).decode("ascii"), "extra": 1},
        {"module_b64": base64.b64encode(b"not-wasm-at-all").decode("ascii"), "encoding": "raw"},
        {"module_b64": base64.b64encode(b"\x00asm\x02\x00\x00\x00").decode("ascii"), "encoding": "raw"},
        {"module_b64": base64.b64encode(b"not-gzip").decode("ascii"), "encoding": "gzip"},
        {"module_b64": base64.b64encode(gzip.compress(b"not-wasm")).decode("ascii"), "encoding": "gzip"},
    ]
    for bad in bad_payloads:
        with pytest.raises(ValueError):
            decode_wasm_module(bad)


# =============================================================================
# 2. Pure-Compute Sandbox & Security Tests
# =============================================================================

@pytest.mark.parametrize(
    "wat_src",
    [
        # WASI fd_write import
        """
        (module
          (import "wasi_snapshot_preview1" "fd_write" (func $fd_write (param i32 i32 i32 i32) (result i32)))
          (memory (export "memory") 1)
          (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
          (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
          (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
        """,
        # Custom env import
        """
        (module
          (import "env" "syscall" (func $sc (param i32) (result i32)))
          (memory (export "memory") 1)
          (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
          (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
          (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
        """,
    ],
)
def test_wasm_rejects_any_imports_before_touching_radio(tmp_path, wat_src):
    radio = FakePluto(fastlock=True)
    job = _wasm_job(_wat(wat_src), max_slots=4)
    with pytest.raises(ValueError, match="must not declare any imports"):
        worker.run_closed_loop(job, radio=radio, artifacts_dir=tmp_path / "artifacts")
    assert radio.tx_calls == []
    assert radio.rx_calls == []
    assert radio.events == []


@pytest.mark.parametrize(
    "wat_src,match",
    [
        # Missing memory
        (
            """
            (module
              (func (export "rrfs_buf_ptr") (result i32) (i32.const 0))
              (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
              (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
            """,
            "memory",
        ),
        (
            """
            (module
              (memory (export "memory") 1)
              (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
              (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
            """,
            "rrfs_buf_ptr",
        ),
        (
            """
            (module
              (memory (export "memory") 1)
              (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
              (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
            """,
            "rrfs_init",
        ),
        (
            """
            (module
              (memory (export "memory") 1)
              (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
              (func (export "rrfs_init") (param i32) (result i32) (i32.const 0)))
            """,
            "rrfs_on_obs",
        ),
        # Wrong signature on rrfs_on_obs
        (
            """
            (module
              (memory (export "memory") 1)
              (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
              (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
              (func (export "rrfs_on_obs") (result i32) (i32.const 0)))
            """,
            "invalid parameter signature",
        ),
        # Negative buf_ptr
        (
            """
            (module
              (memory (export "memory") 1)
              (func (export "rrfs_buf_ptr") (result i32) (i32.const -1))
              (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
              (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
            """,
            "rrfs_buf_ptr",
        ),
        # buf_ptr + 512 > 65536 (1 page)
        (
            """
            (module
              (memory (export "memory") 1)
              (func (export "rrfs_buf_ptr") (result i32) (i32.const 65025))
              (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
              (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
            """,
            "rrfs_buf_ptr",
        ),
    ],
)
def test_wasm_rejects_missing_exports_and_oob_buf_ptr(tmp_path, wat_src, match):
    radio = FakePluto(fastlock=True)
    job = _wasm_job(_wat(wat_src), max_slots=4)
    with pytest.raises(ValueError, match=match):
        worker.run_closed_loop(job, radio=radio, artifacts_dir=tmp_path / "artifacts")
    assert radio.tx_calls == []
    assert radio.rx_calls == []


def test_wasm_infinite_loop_hits_fuel_cap_and_mutes_tx(tmp_path):
    # Infinite loop inside rrfs_on_obs; init schedules slot 0 as TX so TX gain is raised before loop runs!
    wat_inf_slot = """
    (module
      (memory (export "memory") 1)
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32)
        (i32.store   (i32.const 1024) (i32.const 0)) ;; for_slot = 0
        (i32.store8  (i32.const 1028) (i32.const 2)) ;; ACT_TX
        (i32.store8  (i32.const 1029) (i32.const 0)) ;; ch = 0
        (i32.store8  (i32.const 1030) (i32.const 0)) ;; BPSK
        (i32.store8  (i32.const 1031) (i32.const 0)) ;; pwr_idx = 0
        (i32.store8  (i32.const 1032) (i32.const 1))
        (i32.store8  (i32.const 1033) (i32.const 0))
        (i32.store16 (i32.const 1034) (i32.const 0))
        (i32.store8  (i32.const 1036) (i32.const 0))
        (i32.const 13))
      (func (export "rrfs_on_obs") (param i32) (result i32)
        (loop $forever (br $forever))
        (i32.const 0)))
    """
    radio = FakePluto(fastlock=True)
    clk = FakeClock()
    job = _wasm_job(
        _wat(wat_inf_slot),
        max_slots=10,
        opts_override={"wasm_max_fuel_per_slot": 10_000},
        wall_clock=clk,
    )
    t0 = time.monotonic()
    summary = worker.run_closed_loop(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "artifacts",
        clock=clk,
        wall_clock=clk,
        sleep=clk.sleep,
    )
    elapsed_wall = time.monotonic() - t0
    assert elapsed_wall < 2.0  # Zero runaway CPU!
    assert summary["end_reason"] == "wasm_fuel_exhausted"
    assert summary["slots"] == 1
    assert summary["tx"] == 1
    # TX gain was immediately muted on fuel exhaustion and radio quieted on exit.
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    tx_gain_events = [v for k, v in radio.events if k == "tx_gain"]
    assert tx_gain_events[-1] == MIN_TX_GAIN_DB

    # Infinite loop inside rrfs_init -> wasm_fuel_exhausted with zero RF touched!
    wat_inf_init = """
    (module
      (memory (export "memory") 1)
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32)
        (loop $forever (br $forever))
        (i32.const 0))
      (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
    """
    radio2 = FakePluto(fastlock=True)
    job2 = _wasm_job(_wat(wat_inf_init), max_slots=5, opts_override={"wasm_max_init_fuel": 10_000})
    summary2 = worker.run_closed_loop(job2, radio=radio2, artifacts_dir=tmp_path / "artifacts2")
    assert summary2["end_reason"] == "wasm_fuel_exhausted"
    assert summary2["slots"] == 0
    assert radio2.tx_calls == [] and radio2.rx_calls == []

    # Infinite loop inside Wasm `start` section -> bounded by init fuel and rejected cleanly!
    wat_inf_start = """
    (module
      (memory (export "memory") 1)
      (func $start (loop $l (br $l)))
      (start $start)
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
      (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
    """
    radio3 = FakePluto(fastlock=True)
    job3 = _wasm_job(_wat(wat_inf_start), max_slots=5, opts_override={"wasm_max_init_fuel": 10_000})
    with pytest.raises(ValueError, match="init fuel"):
        worker.run_closed_loop(job3, radio=radio3, artifacts_dir=tmp_path / "artifacts3")
    assert radio3.tx_calls == []


@pytest.mark.parametrize(
    "trap_body",
    [
        "unreachable",
        "(drop (i32.div_s (i32.const 1) (i32.const 0))) (i32.const 0)",
        "(i32.const 513)",  # Out-of-bounds returned length (> 512)
        "(i32.const 5)",    # Truncated Decision header (< 13)
    ],
)
def test_wasm_traps_and_oob_return_length_mute_tx(tmp_path, trap_body):
    wat_src = f"""
    (module
      (memory (export "memory") 1)
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
      (func (export "rrfs_on_obs") (param i32) (result i32)
        {trap_body}))
    """
    radio = FakePluto(fastlock=True)
    clk = FakeClock()
    job = _wasm_job(_wat(wat_src), max_slots=8, wall_clock=clk)
    summary = worker.run_closed_loop(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "artifacts",
        clock=clk,
        wall_clock=clk,
        sleep=clk.sleep,
    )
    assert summary["end_reason"] == "wasm_trap"
    assert summary["slots"] == 1
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB


def test_wasm_memory_limit_enforced_at_init_and_grow(tmp_path):
    # 1. Initial memory 32 pages (2 MiB) exceeds wasm_max_memory_mib=1 -> rejected cleanly!
    wat_big_init = """
    (module
      (memory (export "memory") 32)
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
      (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
    """
    radio1 = FakePluto(fastlock=True)
    job1 = _wasm_job(_wat(wat_big_init), max_slots=4, opts_override={"wasm_max_memory_mib": 1})
    with pytest.raises(ValueError, match="instantiate"):
        worker.run_closed_loop(job1, radio=radio1, artifacts_dir=tmp_path / "a1")
    assert radio1.tx_calls == []

    # 2. Attempting memory.grow(64) (4 MiB) under wasm_max_memory_mib=1 returns -1 without OOM!
    # Module stops early with -1 if grow unexpectedly succeeded, or returns 0 (ok) if grow returned -1.
    wat_grow_hog = """
    (module
      (memory (export "memory") 1)
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
      (func (export "rrfs_on_obs") (param i32) (result i32)
        (if (i32.ne (memory.grow (i32.const 64)) (i32.const -1))
          (then (return (i32.const -1))))
        (i32.const 0)))
    """
    radio2 = FakePluto(fastlock=True)
    clk = FakeClock()
    job2 = _wasm_job(
        _wat(wat_grow_hog),
        max_slots=3,
        opts_override={"wasm_max_memory_mib": 1},
        wall_clock=clk,
    )
    summary2 = worker.run_closed_loop(
        job2,
        radio=radio2,
        artifacts_dir=tmp_path / "a2",
        clock=clk,
        wall_clock=clk,
        sleep=clk.sleep,
    )
    assert summary2["end_reason"] == "completed"
    assert summary2["slots"] == 3


def test_wasm_invalid_tx_and_duty_cap_and_rx_only_lockout(tmp_path):
    # Module emits bad channel (ch=9), bad MCS (mcs=7), oversized payload (plen=255 for slot_samples=1024),
    # and then valid TX bursts every slot!
    wat_bad_and_tx = """
    (module
      (memory (export "memory") 1)
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func $emit (param $slot i32) (param $ch i32) (param $mcs i32) (param $plen i32) (result i32)
        (i32.store   (i32.const 1024) (local.get $slot))
        (i32.store8  (i32.const 1028) (i32.const 2)) ;; ACT_TX
        (i32.store8  (i32.const 1029) (local.get $ch))
        (i32.store8  (i32.const 1030) (local.get $mcs))
        (i32.store8  (i32.const 1031) (i32.const 0)) ;; pwr_idx = 0
        (i32.store8  (i32.const 1032) (i32.const 1))
        (i32.store8  (i32.const 1033) (i32.const 0))
        (i32.store16 (i32.const 1034) (i32.const 0))
        (i32.store8  (i32.const 1036) (local.get $plen))
        (i32.add (i32.const 13) (local.get $plen)))
      (func (export "rrfs_init") (param i32) (result i32)
        ;; Slot 0: invalid channel 9
        (call $emit (i32.const 0) (i32.const 9) (i32.const 0) (i32.const 0)))
      (func (export "rrfs_on_obs") (param i32) (result i32)
        (local $s i32)
        (local.set $s (i32.load (i32.const 1024)))
        ;; Slot 1: invalid MCS 7
        (if (i32.eq (local.get $s) (i32.const 0))
          (then (return (call $emit (i32.const 1) (i32.const 0) (i32.const 7) (i32.const 0)))))
        ;; Slot 2: oversized payload (255 bytes won't fit in 1024 samples at sps=4)
        (if (i32.eq (local.get $s) (i32.const 1))
          (then (return (call $emit (i32.const 2) (i32.const 0) (i32.const 0) (i32.const 255)))))
        ;; Slots 3..7: valid TX on ch 0, BPSK, 4-byte payload
        (call $emit (i32.add (local.get $s) (i32.const 1)) (i32.const 0) (i32.const 0) (i32.const 4))))
    """
    wasm_bin = _wat(wat_bad_and_tx)

    # 1. With tx_duty_max_per_100=2, slots 0..2 are invalid_decision, slots 3..4 TX, slots 5..7 duty_blocked!
    radio = FakePluto(fastlock=True)
    clk = FakeClock()
    job = _wasm_job(
        wasm_bin,
        max_slots=8,
        slot_samples=1024,
        rx_samples=1024,
        slot_period_us=10_000,
        opts_override={"tx_duty_max_per_100": 2},
        wall_clock=clk,
    )
    summary = worker.run_closed_loop(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "duty",
        clock=clk,
        wall_clock=clk,
        sleep=clk.sleep,
    )
    assert summary["end_reason"] == "completed"
    assert summary["slots"] == 8
    assert summary["invalid_decisions"] == 3
    assert summary["tx"] == 2
    assert summary["duty_blocked"] == 3
    # Only the prime zero buffer + 2 real TX bursts hit the radio.
    assert len(radio.tx_calls) == 1 + 2

    # 2. On a receive-only device (tx_enabled=False), EVERY TX decision is blocked as invalid_decision!
    radio_ro = FakePluto(fastlock=True)
    clk_ro = FakeClock()
    job_ro = _wasm_job(
        wasm_bin,
        max_slots=6,
        slot_samples=1024,
        rx_samples=1024,
        slot_period_us=10_000,
        limits_override={"tx_enabled": False},
        wall_clock=clk_ro,
    )
    summary_ro = worker.run_closed_loop(
        job_ro,
        radio=radio_ro,
        artifacts_dir=tmp_path / "ro",
        clock=clk_ro,
        wall_clock=clk_ro,
        sleep=clk_ro.sleep,
    )
    assert summary_ro["end_reason"] == "completed"
    assert summary_ro["tx"] == 0
    assert summary_ro["invalid_decisions"] == 6
    assert radio_ro.tx_calls == []


def test_wasm_unavailable_when_wasmtime_missing(monkeypatch):
    monkeypatch.setitem(sys.modules, "wasmtime", None)
    with pytest.raises(IntegrationError) as exc:
        wasm_runtime.WasmControllerRunner(_wat(WAT_MINIMAL_NOOP))
    assert exc.value.code == "wasm_unavailable"


# =============================================================================
# 3. End-to-End Closed-Loop with Real phy.py + Real wasmtime + FakePluto
# =============================================================================

@pytest.mark.parametrize("compress", [False, True])
def test_wasm_e2e_real_phy_reactive_controller_and_benchmark(tmp_path, compress):
    wasm_bin = _wat(WAT_REACTIVE_ECHO)

    # Modulate a real PHY frame (QPSK, link_id=7, seq=42, payload=b"ping!") for FakePluto RX.
    tx_frame = phy.Frame(link_id=7, kind=1, seq=42, mcs=phy.MCS_QPSK, payload=b"ping!")
    rx_sig = phy.modulate(tx_frame, sps=4)
    rx_buf = np.zeros(4096, dtype=np.complex128)
    rx_buf[128 : 128 + rx_sig.size] = rx_sig * 900.0  # ~-7 dBFS inside 12-bit ADC range

    # Queue RX buffers: index 0 is buffer priming (zeros), then alternate real PHY frame and noise!
    zeros = np.zeros(4096, dtype=np.complex128)
    rx_queue = [zeros]
    for i in range(25):
        rx_queue.append(rx_buf.copy() if i % 2 == 0 else zeros.copy())

    radio = FakePluto(fastlock=True, rx_queue=rx_queue)

    # Run with real monotonic clock (20 slots * 10 ms = ~200 ms) so wasm_us timing is genuine!
    job = _wasm_job(
        wasm_bin,
        compress=compress,
        max_slots=20,
        slot_samples=2048,
        rx_samples=4096,
        slot_period_us=10_000,
        channels=[915_000_000, 920_000_000],
    )
    summary = worker.run_closed_loop(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "artifacts",
    )

    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    assert summary["slots"] == 20
    assert summary["overruns"] == 0
    assert summary["decision_missed"] == 0
    assert summary["invalid_decisions"] == 0
    assert summary["rx_ok"] > 0
    assert summary["tx"] == summary["rx_ok"]
    assert summary["listen"] > 0
    assert summary["wasm_us_p50"] >= 0.0
    assert summary["wasm_us_p50"] < 500.0
    assert summary["wasm_us_p99"] < 5000.0

    # Verify the actual TX IQ waveforms emitted by the Wasm controller demodulate cleanly with real phy.py!
    # Skip index 0 which is the muted zero prime buffer.
    real_tx_calls = radio.tx_calls[1:]
    assert len(real_tx_calls) == summary["tx"]
    decoded_frames = []
    for entry in real_tx_calls:
        frame, _info = phy.demodulate(
            np.asarray(entry["samples"], dtype=np.complex128), sps=4, sample_rate=2_000_000.0
        )
        assert frame is not None
        decoded_frames.append(frame)
    assert all(
        f.link_id == 7 and f.kind == 2 and f.seq == 42 and f.mcs == phy.MCS_QPSK and f.payload == b"ping!"
        for f in decoded_frames
    )

    # Verify CSV has exact 22 columns (appending wasm_us) and populated wasm_us values.
    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == [
            "slot", "start_us", "action", "reason", "ch", "mcs", "pwr_idx",
            "payload_len", "energy_dbfs", "rx_ok", "snr_db", "decision_lead_us",
            "duty_in_window", "retune_us", "overrun",
            "rx_us", "demod_us", "obs_sent_us", "call_us", "frame_at_us", "cfo_hz",
            "wasm_us",
        ]
        rows = list(reader)
    assert len(rows) == 20
    assert all(float(r["wasm_us"]) >= 0.0 for r in rows)


def test_wasm_early_stop_from_on_obs_and_init(tmp_path):
    # Stop after slot 3 (return -1 when Obs.slot >= 3) -> 4 executed slots, end_reason="wasm_stopped".
    wat_stop_at_3 = """
    (module
      (memory (export "memory") 1)
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
      (func (export "rrfs_on_obs") (param i32) (result i32)
        (if (i32.ge_u (i32.load (i32.const 1024)) (i32.const 3))
          (then (return (i32.const -1))))
        (i32.const 0)))
    """
    radio = FakePluto(fastlock=True)
    clk = FakeClock()
    job = _wasm_job(_wat(wat_stop_at_3), max_slots=20, wall_clock=clk)
    summary = worker.run_closed_loop(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "stop3",
        clock=clk,
        wall_clock=clk,
        sleep=clk.sleep,
    )
    assert summary["end_reason"] == "wasm_stopped"
    assert summary["slots"] == 4
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB

    # Abort cleanly inside rrfs_init (return -1) -> 0 slots, zero RF touched!
    wat_abort_init = """
    (module
      (memory (export "memory") 1)
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32) (i32.const -1))
      (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
    """
    radio2 = FakePluto(fastlock=True)
    job2 = _wasm_job(_wat(wat_abort_init), max_slots=10)
    summary2 = worker.run_closed_loop(job2, radio=radio2, artifacts_dir=tmp_path / "abort_init")
    assert summary2["end_reason"] == "wasm_stopped"
    assert summary2["slots"] == 0
    assert radio2.tx_calls == [] and radio2.rx_calls == []


def test_wasm_adapter_lifecycle_and_start_at_alignment(tmp_path):
    wasm_bin = _wat(WAT_REACTIVE_ECHO)
    procs = ThreadedWorkerProcesses(radio=FakePluto(fastlock=True))
    ctx = SimpleNamespace(
        device_id="101",
        device_type="adalm_pluto",
        generation=1,
        work_dir=tmp_path,
        cancelled=Event(),
        selector=MappingProxyType({"serial": "10447392da11", "uri": "ip:192.168.4.101"}),
        device_limits=MappingProxyType({
            "tx_min_freq": 902_000_000,
            "tx_max_freq": 928_000_000,
            "tx_max_gain_db": -10.0,
            "tx_enabled": True,
        }),
        adapter_options=MappingProxyType({"wasm_enabled": True}),
        processes=procs,
        start_timeout_s=15.0,
        action_timeout_s=30.0,
        stop_timeout_s=10.0,
    )
    adapter = PlutoFastslot(ctx)
    cfg = {
        "sample_rate": 2_000_000,
        "slot_samples": 2048,
        "rx_samples": 2048,
        "slot_period_us": 6_000,
        "channels": [915_000_000, 920_000_000],
        "tx_gain_db": -15.0,
        "rx_gain_db": 25.0,
        "sps": 4,
        "max_slots": 6,
        "wasm": _wasm_cfg(wasm_bin, compress=True),
    }

    adapter.start(CLOSED_LOOP_PROFILE, cfg)
    try:
        health = adapter.call("health", {})
        assert health["ready"] is True
        assert health["profile"] == CLOSED_LOOP_PROFILE

        target_ms = int((time.time() + 0.06) * 1000)
        res = adapter.call("run", {"max_slots": 8, "start_at_unix_ms": target_ms})
        assert res["ok"] is True
        assert res["end_reason"] == "completed"
        assert res["slots"] == 8
        assert res["decision_missed"] == 0
        assert res["wasm_us_p50"] >= 0.0
        assert res["wasm_us_p50"] < 500.0
        assert res["wasm_us_p99"] < 5000.0
        assert res["start_error_us"] is not None
        assert res["artifacts"] == ["run-0001.csv"]
        assert (tmp_path / "artifacts" / "run-0001.csv").is_file()

        # Episodic hot-swap: run a different Wasm policy without restarting the worker.
        stop_wasm = _wat("""
        (module
          (memory (export "memory") 1)
          (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
          (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
          (func (export "rrfs_on_obs") (param i32) (result i32)
            (if (i32.ge_u (i32.load (i32.const 1024)) (i32.const 3))
              (then (return (i32.const -1))))
            (i32.const 0)))
        """)
        res2 = adapter.call("run", {"max_slots": 10, "wasm": _wasm_cfg(stop_wasm, compress=True)})
        assert res2["ok"] is True
        assert res2["end_reason"] == "wasm_stopped"
        assert res2["slots"] == 4
        assert res2["artifacts"] == ["run-0002.csv"]
        assert (tmp_path / "artifacts" / "run-0002.csv").is_file()
        assert len(procs.launches) == 1
    finally:
        adapter.stop()

    # UDP closed_loop sessions must reject per-run wasm parameter.
    procs_udp = ThreadedWorkerProcesses(radio=FakePluto(fastlock=True))
    ctx_udp = SimpleNamespace(
        **{
            **ctx.__dict__,
            "work_dir": str(tmp_path / "udp_work"),
            "adapter_options": MappingProxyType({"closed_loop_peers": ["127.0.0.1/32"], "wasm_enabled": True}),
            "processes": procs_udp,
        }
    )
    (tmp_path / "udp_work").mkdir()
    udp_adapter = PlutoFastslot(ctx_udp)
    udp_cfg = {
        "sample_rate": 2_000_000,
        "slot_samples": 2048,
        "rx_samples": 2048,
        "slot_period_us": 6_000,
        "channels": [915_000_000],
        "tx_gain_db": -15.0,
        "rx_gain_db": 25.0,
        "sps": 4,
        "max_slots": 4,
        "controller": {
            "host": "127.0.0.1",
            "port": 41234,
            "key_b64": base64.b64encode(b"\x11" * 32).decode("ascii"),
        },
    }
    udp_adapter.start(CLOSED_LOOP_PROFILE, udp_cfg)
    try:
        bad = udp_adapter.call("run", {"wasm": _wasm_cfg(wasm_bin)})
        assert bad["ok"] is False
        assert "max_slots" in bad["error"]
    finally:
        udp_adapter.stop()

    # Adapter with wasm_enabled=False refuses before launching any worker process!
    procs_disabled = ThreadedWorkerProcesses(radio=FakePluto(fastlock=True))
    ctx_disabled = SimpleNamespace(**{**ctx.__dict__, "adapter_options": MappingProxyType({}), "processes": procs_disabled})
    with pytest.raises(IntegrationError) as exc:
        PlutoFastslot(ctx_disabled).start(CLOSED_LOOP_PROFILE, cfg)
    assert exc.value.code == "wasm_disabled"
    assert procs_disabled.launches == []


def test_extract_run_summary_accepts_wasm_end_reasons_and_percentiles():
    base = {
        "ok": True,
        "end_reason": "wasm_stopped",
        "slots": 5,
        "tx": 1,
        "listen": 4,
        "idle": 0,
        "decision_missed": 0,
        "late_decisions": 0,
        "duty_blocked": 0,
        "invalid_decisions": 0,
        "rx_ok": 1,
        "bad_datagrams": 0,
        "overruns": 0,
        "late_skipped": 0,
        "duration_s": 0.05,
        "slot_period_us_p50": 10_000.0,
        "slot_period_us_p99": 10_050.0,
        "slot_period_us_max": 10_100.0,
        "retune_us_p50": 20.0,
        "retune_us_p99": 30.0,
        "wasm_us_p50": 12.5,
        "wasm_us_p99": 28.0,
        "fastlock": True,
        "start_error_us": None,
    }
    for reason in ("wasm_stopped", "wasm_trap", "wasm_fuel_exhausted"):
        out = pluto_fastslot._extract_run_summary(
            dict(base, end_reason=reason), "run-0001.csv", profile=CLOSED_LOOP_PROFILE
        )
        assert out["end_reason"] == reason
        assert out["wasm_us_p50"] == 12.5
        assert out["wasm_us_p99"] == 28.0

    with pytest.raises(ValueError, match="wasm_us_p99"):
        pluto_fastslot._extract_run_summary(
            dict(base, wasm_us_p99=-1.0), "run-0001.csv", profile=CLOSED_LOOP_PROFILE
        )
