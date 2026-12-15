"""Sandboxed WebAssembly (RRFS-WASM v1) closed-loop controller tests for pluto_fastslot."""
from __future__ import annotations

import base64
import csv
import gzip
import os
from pathlib import Path
import resource
import signal
import struct
import subprocess
import sys
import time
from types import MappingProxyType, SimpleNamespace
from threading import Event

import numpy as np
import pytest

wasmtime = pytest.importorskip("wasmtime")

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
    MAX_WASM_FUNC_BODY_BYTES,
    MAX_WASM_FUNCTIONS,
    MAX_WASM_LOCALS_PER_FUNC,
    MAX_WASM_PARAMS_PER_TYPE,
    MAX_WASM_RAW_BYTES,
    MAX_WASM_RESULTS_PER_TYPE,
    MIN_TX_GAIN_DB,
    WASM_COMPILE_MAX_OUTPUT_BYTES,
    WASM_MAGIC_HEADER,
    decode_wasm_module,
    parse_adapter_options,
    serialize_adapter_options,
    serialize_device_limits,
    validate_configuration,
)
from remoterf_device_core.integrations.payload import IntegrationError, MAX_REQUEST_BYTES, object_data
from test_pluto_fastslot_adapter import ThreadedWorkerProcesses
from test_pluto_fastslot_closed_loop import _InMemoryUdpSocket, _cl_job, _key_pair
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
def test_wasm_e2e_real_phy_reactive_controller_deterministic(tmp_path, compress):
    """Deterministic FakeClock E2E check for exact TX/RX counts, zero overruns, and CSV schema."""
    wasm_bin = _wat(WAT_REACTIVE_ECHO)

    tx_frame = phy.Frame(link_id=7, kind=1, seq=42, mcs=phy.MCS_QPSK, payload=b"ping!")
    rx_sig = phy.modulate(tx_frame, sps=4)
    rx_buf = np.zeros(4096, dtype=np.complex128)
    rx_buf[128 : 128 + rx_sig.size] = rx_sig * 900.0

    zeros = np.zeros(4096, dtype=np.complex128)
    rx_queue = [zeros]
    for i in range(25):
        rx_queue.append(rx_buf.copy() if i % 2 == 0 else zeros.copy())

    clk = FakeClock(step_s=1e-5)
    radio = FakePluto(fastlock=True, rx_queue=rx_queue)
    job = _wasm_job(
        wasm_bin,
        compress=compress,
        max_slots=20,
        slot_samples=2048,
        rx_samples=4096,
        slot_period_us=10_000,
        channels=[915_000_000, 920_000_000],
        wall_clock=clk,
    )
    summary = worker.run_closed_loop(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "artifacts",
        clock=clk,
        wall_clock=clk,
        sleep=clk.sleep,
    )

    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    assert summary["slots"] == 20
    assert summary["overruns"] == 0
    assert summary["late_skipped"] == 0
    assert summary["decision_missed"] == 0
    assert summary["invalid_decisions"] == 0
    assert summary["rx_ok"] > 0
    assert summary["tx"] == summary["rx_ok"]
    assert summary["listen"] > 0
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB

    real_tx_calls = radio.tx_calls[1:]
    assert len(real_tx_calls) == summary["tx"]
    for entry in real_tx_calls:
        frame, _info = phy.demodulate(
            np.asarray(entry["samples"], dtype=np.complex128), sps=4, sample_rate=2_000_000.0
        )
        assert frame is not None
        assert (
            frame.link_id == 7
            and frame.kind == 2
            and frame.seq == 42
            and frame.mcs == phy.MCS_QPSK
            and frame.payload == b"ping!"
        )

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
    assert summary["invalid_decisions"] == 0
    assert summary["rx_ok"] > 0
    assert summary["listen"] > 0
    assert summary["decision_missed"] <= summary["late_skipped"]
    assert summary["wasm_us_p50"] >= 0.0
    assert summary["wasm_us_p50"] < 1000.0
    assert summary["wasm_us_p99"] < 50000.0
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB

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
    assert summary["tx"] >= 1
    assert decoded_frames
    assert all(
        f.link_id == 7 and f.kind == 2 and f.seq == 42 and f.mcs == phy.MCS_QPSK and f.payload == b"ping!"
        for f in decoded_frames
    )

    # Verify CSV has exact 22 columns (appending wasm_us) and preemption-safe TX/RX accounting:
    # every RX_OK on slot s schedules a TX for slot s+1, which either transmits or is late-skipped.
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
    expected_tx_slots = [s + 1 for s in range(len(rows) - 1) if rows[s]["rx_ok"] == "1"]
    actual_tx_slots = [s for s in range(len(rows)) if rows[s]["action"] == "tx"]
    late_skipped_tx = sum(
        1
        for s in expected_tx_slots
        if rows[s]["action"] == "idle" and rows[s]["reason"] == "late_skip"
    )
    assert set(actual_tx_slots) <= set(expected_tx_slots)
    assert summary["tx"] + late_skipped_tx == len(expected_tx_slots)
    for r in rows:
        if r["obs_sent_us"] != "":
            assert float(r["wasm_us"]) >= 0.0
        else:
            assert r["reason"] == "late_skip"
            assert r["overrun"] == "1"
            assert r["wasm_us"] == ""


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


def test_wasm_adapter_lifecycle_and_start_at_alignment(tmp_path, monkeypatch):
    wasm_bin = _wat(WAT_REACTIVE_ECHO)
    compile_calls: list[bytes] = []
    orig_compile = wasm_runtime._compile_wasm_in_child

    def spy_compile(raw: bytes, **kw) -> bytes:
        compile_calls.append(raw)
        return orig_compile(raw, **kw)

    monkeypatch.setattr(wasm_runtime, "_compile_wasm_in_child", spy_compile)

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
        "slot_period_us": 10_000,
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

        target_ms = int((time.time() + 0.40) * 1000)
        res = adapter.call("run", {"max_slots": 8, "start_at_unix_ms": target_ms})
        assert res["ok"] is True
        assert res["end_reason"] == "completed"
        assert res["slots"] == 8
        assert res["decision_missed"] <= res["late_skipped"]
        assert res["wasm_us_p50"] >= 0.0
        assert res["wasm_us_p50"] < 1000.0
        assert res["wasm_us_p99"] < 50000.0
        assert res["start_error_us"] is not None
        assert res["artifacts"] == ["run-0001.csv"]
        assert (tmp_path / "artifacts" / "run-0001.csv").is_file()
        assert len(compile_calls) == 1
        assert compile_calls[0] == wasm_bin

        # Episodic hot-swap: run a different Wasm policy without restarting the worker;
        # must also go through the child compiler path.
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
        assert res2["slots"] == 4 if res2["late_skipped"] == 0 else res2["slots"] >= 4
        assert res2["artifacts"] == ["run-0002.csv"]
        assert (tmp_path / "artifacts" / "run-0002.csv").is_file()
        assert len(compile_calls) == 2
        assert compile_calls[1] == stop_wasm
        assert len(procs.launches) == 1

        # Hot-swapping a module that fails child compilation returns ok=False without killing the worker.
        # Build a syntactically framed module with an invalid opcode inside its function body so it
        # passes validate_wasm_structure and fails inside the child compiler.
        bad_opcode_wasm = _build_raw_wasm(
            types=[b"\x60\x00\x01\x7f", b"\x60\x01\x7f\x01\x7f"],
            func_type_idxs=[0, 1, 1],
            bodies=[b"\x00\x41\x80\x08\x0b", b"\x00\x41\x00\x0b", b"\x00\xff\x0b"],
        )
        res3 = adapter.call("run", {"max_slots": 4, "wasm": _wasm_cfg(bad_opcode_wasm, compress=True)})
        assert res3["ok"] is False
        assert "compile limits" in res3["error"]
        assert len(compile_calls) == 3
        assert adapter.call("health", {})["ready"] is True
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
    for reason in ("wasm_stopped", "wasm_trap", "wasm_fuel_exhausted", "wasm_timeout"):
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


# =============================================================================
# 4. Compilation Bounds, Epoch Timeouts, Trap Classification, and Late-TX Guard
# =============================================================================

def _leb(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _sec(sid: int, payload: bytes) -> bytes:
    return bytes([sid]) + _leb(len(payload)) + payload


def _vec(items: list[bytes]) -> bytes:
    return _leb(len(items)) + b"".join(items)


def _build_raw_wasm(
    *,
    types: list[bytes],
    func_type_idxs: list[int],
    bodies: list[bytes],
    exports: list[bytes] | None = None,
) -> bytes:
    if exports is None:
        exports = [
            b"\x06memory\x02\x00",
            b"\x0crrfs_buf_ptr\x00\x00",
            b"\x09rrfs_init\x00\x01",
            b"\x0brrfs_on_obs\x00\x02",
        ]
    return (
        WASM_MAGIC_HEADER
        + _sec(1, _vec(types))
        + _sec(3, _vec([_leb(idx) for idx in func_type_idxs]))
        + _sec(5, _vec([b"\x00\x01"]))
        + _sec(7, _vec(exports))
        + _sec(10, _vec([_leb(len(b)) + b for b in bodies]))
    )


def test_wasm_structural_caps_reject_over_limit_and_malformed_before_radio(tmp_path):
    base_types = [b"\x60\x00\x01\x7f", b"\x60\x01\x7f\x01\x7f"]
    buf_body = b"\x00\x41\x80\x08\x0b"  # i32.const 1024; end
    zero_body = b"\x00\x41\x00\x0b"     # i32.const 0; end

    # 1. Too many functions (> MAX_WASM_FUNCTIONS)
    over_funcs = _build_raw_wasm(
        types=base_types,
        func_type_idxs=[0, 1, 1] + [1] * (MAX_WASM_FUNCTIONS - 2),
        bodies=[buf_body, zero_body, zero_body] + [zero_body] * (MAX_WASM_FUNCTIONS - 2),
    )

    # 2. Too many locals (declared + params > MAX_WASM_LOCALS_PER_FUNC)
    # 1 param + MAX_WASM_LOCALS_PER_FUNC declared = MAX_WASM_LOCALS_PER_FUNC + 1
    over_locals_body = _vec([_leb(MAX_WASM_LOCALS_PER_FUNC) + b"\x7f"]) + b"\x41\x00\x0b"
    over_locals = _build_raw_wasm(
        types=base_types,
        func_type_idxs=[0, 1, 1],
        bodies=[buf_body, zero_body, over_locals_body],
    )

    # 3. Params + declared locals exceeding cap (e.g. 20 params + 109 declared = 129 > 128)
    n_p = min(20, MAX_WASM_PARAMS_PER_TYPE)
    many_param_type = b"\x60" + _leb(n_p) + (b"\x7f" * n_p) + b"\x01\x7f"
    decl_over = MAX_WASM_LOCALS_PER_FUNC - n_p + 1
    over_param_plus_locals = _build_raw_wasm(
        types=base_types + [many_param_type],
        func_type_idxs=[0, 1, 1, 2],
        bodies=[buf_body, zero_body, zero_body, _vec([_leb(decl_over) + b"\x7f"]) + b"\x41\x00\x0b"],
    )

    # 4. Function body bytes > MAX_WASM_FUNC_BODY_BYTES
    nops_needed = MAX_WASM_FUNC_BODY_BYTES - 3
    over_body = b"\x00" + (b"\x01" * nops_needed) + b"\x41\x00\x0b"
    assert len(over_body) == MAX_WASM_FUNC_BODY_BYTES + 1
    over_body_wasm = _build_raw_wasm(
        types=base_types,
        func_type_idxs=[0, 1, 1],
        bodies=[buf_body, zero_body, over_body],
    )

    # 5. Function type params > MAX_WASM_PARAMS_PER_TYPE and results > MAX_WASM_RESULTS_PER_TYPE
    too_many_params_type = b"\x60" + _leb(MAX_WASM_PARAMS_PER_TYPE + 1) + (b"\x7f" * (MAX_WASM_PARAMS_PER_TYPE + 1)) + b"\x00"
    over_params = _build_raw_wasm(
        types=base_types + [too_many_params_type],
        func_type_idxs=[0, 1, 1],
        bodies=[buf_body, zero_body, zero_body],
    )
    too_many_results_type = b"\x60\x00" + _leb(MAX_WASM_RESULTS_PER_TYPE + 1) + (b"\x7f" * (MAX_WASM_RESULTS_PER_TYPE + 1))
    over_results = _build_raw_wasm(
        types=base_types + [too_many_results_type],
        func_type_idxs=[0, 1, 1],
        bodies=[buf_body, zero_body, zero_body],
    )

    # 6. Malformed type/code/section binaries (must raise ValueError, never IndexError)
    malformed_cases = [
        # Truncated section size LEB128
        WASM_MAGIC_HEADER + b"\x01\x80",
        # Overlong 5-byte u32 LEB128 (> 32-bit)
        WASM_MAGIC_HEADER + b"\x01\xff\xff\xff\xff\x10",
        # Truncated section payload
        WASM_MAGIC_HEADER + b"\x01\x10\x01\x60",
        # Unsupported type form (e.g. GC struct 0x5f)
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x5f\x01\x7f\x00"),
        # Bogus huge type count in tiny type section
        WASM_MAGIC_HEADER + _sec(1, _leb(1000) + b"\x60\x00\x00"),
        # Truncated type params
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x60\x05\x7f"),
        # Trailing garbage in type section
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x60\x00\x00\x99"),
        # Function references invalid type index
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x60\x00\x00") + _sec(3, b"\x01\x05"),
        # Code section count mismatches function section
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x60\x00\x00") + _sec(3, b"\x01\x00") + _sec(10, b"\x00"),
        # Truncated code body
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x60\x00\x00") + _sec(3, b"\x01\x00") + _sec(10, b"\x01\x10\x00\x0b"),
        # Bogus huge local group count in code body
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x60\x00\x00") + _sec(3, b"\x01\x00") + _sec(10, b"\x01\x04\x7f\x01\x7f\x0b"),
        # Truncated local declaration in code body
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x60\x00\x00") + _sec(3, b"\x01\x00") + _sec(10, b"\x01\x02\x01\x01"),
        # Empty function body (only 0 local groups, no end opcode)
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x60\x00\x00") + _sec(3, b"\x01\x00") + _sec(10, b"\x01\x01\x00"),
        # Trailing garbage in code section
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x60\x00\x00") + _sec(3, b"\x01\x00") + _sec(10, b"\x01\x02\x00\x0b\xaa"),
        # Duplicate code section
        WASM_MAGIC_HEADER + _sec(1, b"\x01\x60\x00\x00") + _sec(3, b"\x01\x00") + _sec(10, b"\x01\x02\x00\x0b") + _sec(10, b"\x00"),
        # Unknown/unsupported section id (13 = tag/exceptions)
        WASM_MAGIC_HEADER + _sec(13, b"\x00"),
    ]

    for idx, bad_wasm in enumerate(
        [over_funcs, over_locals, over_param_plus_locals, over_body_wasm, over_params, over_results] + malformed_cases
    ):
        radio = FakePluto(fastlock=True)
        job = _wasm_job(bad_wasm, compress=True, max_slots=4)
        with pytest.raises(ValueError):
            worker.run_closed_loop(job, radio=radio, artifacts_dir=tmp_path / f"bad_{idx}")
        assert radio.tx_calls == []
        assert radio.rx_calls == []
        assert radio.events == []

    # 7. Modules AT the exact caps still compile and run cleanly!
    # 7a. Function at MAX_WASM_PARAMS_PER_TYPE params + declared locals = MAX_WASM_LOCALS_PER_FUNC
    #     and body size == MAX_WASM_FUNC_BODY_BYTES.
    max_param_type = b"\x60" + _leb(MAX_WASM_PARAMS_PER_TYPE) + (b"\x7f" * MAX_WASM_PARAMS_PER_TYPE) + b"\x01\x7f"
    decl_at_cap = MAX_WASM_LOCALS_PER_FUNC - MAX_WASM_PARAMS_PER_TYPE
    loc_prefix = _vec([_leb(decl_at_cap) + b"\x7f"])
    tail = b"\x20\x00\x0b"
    exact_cap_body = loc_prefix + (b"\x01" * (MAX_WASM_FUNC_BODY_BYTES - len(loc_prefix) - len(tail))) + tail
    assert len(exact_cap_body) == MAX_WASM_FUNC_BODY_BYTES
    at_cap_single = _build_raw_wasm(
        types=base_types + [max_param_type],
        func_type_idxs=[0, 1, 1, 2],
        bodies=[buf_body, zero_body, zero_body, exact_cap_body],
    )
    runner_single = wasm_runtime.WasmControllerRunner(at_cap_single)
    try:
        assert runner_single.buf_ptr == 1024
    finally:
        runner_single.close()

    # 7b. Exactly MAX_WASM_FUNCTIONS functions still compiles!
    at_cap_funcs = _build_raw_wasm(
        types=base_types,
        func_type_idxs=[0, 1, 1] + [1] * (MAX_WASM_FUNCTIONS - 3),
        bodies=[buf_body, zero_body, zero_body] + [zero_body] * (MAX_WASM_FUNCTIONS - 3),
    )
    runner_funcs = wasm_runtime.WasmControllerRunner(at_cap_funcs)
    try:
        assert runner_funcs.buf_ptr == 1024
    finally:
        runner_funcs.close()


def test_wasm_config_flag_helper_rejects_unknown_and_non_property():
    cfg = wasmtime.Config()
    assert ("wasm_multi_value", False) in wasm_runtime._REQUIRED_CONFIG_FLAGS
    for name, _val in wasm_runtime._REQUIRED_CONFIG_FLAGS:
        attr = getattr(type(cfg), name, None)
        assert isinstance(attr, property) and attr.fset is not None, name
    for name in wasm_runtime._DISABLE_PROPOSAL_FLAGS:
        attr = getattr(type(cfg), name, None)
        assert isinstance(attr, property) and attr.fset is not None, name
    wasm_runtime._set_config_flag(cfg, "parallel_compilation", False)
    with pytest.raises(AttributeError, match="no writable property"):
        wasm_runtime._set_config_flag(cfg, "wasm_nonexistent_typo_flag", False)
    with pytest.raises(AttributeError, match="no writable property"):
        wasm_runtime._set_config_flag(cfg, "close", False)


def test_wasm_slow_within_fuel_hits_wasm_timeout_and_mutes_tx(tmp_path):
    # GC-free tight loop calling memory.grow(1000) (returns -1 under 4 MiB cap):
    # 50M fuel takes ~250 ms+, well over the 5 ms slot wall budget for slot_period_us=5000.
    # rrfs_init schedules slot 0 as ACT_TX so TX gain is raised before rrfs_on_obs times out.
    wat_slow_slot = """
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
        (loop $spin
          (drop (memory.grow (i32.const 1000)))
          (br $spin))
        (i32.const 0)))
    """
    radio = FakePluto(fastlock=True)
    clk = FakeClock()
    job = _wasm_job(
        _wat(wat_slow_slot),
        max_slots=10,
        slot_samples=1024,
        rx_samples=1024,
        slot_period_us=5_000,
        opts_override={"wasm_max_fuel_per_slot": 50_000_000},
        wall_clock=clk,
    )
    t0 = time.monotonic()
    summary = worker.run_closed_loop(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "timeout",
        clock=clk,
        wall_clock=clk,
        sleep=clk.sleep,
    )
    elapsed_wall = time.monotonic() - t0
    assert elapsed_wall < 1.0
    assert summary["end_reason"] == "wasm_timeout"
    assert summary["slots"] == 1
    assert summary["tx"] == 1
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    tx_gain_events = [v for k, v in radio.events if k == "tx_gain"]
    assert tx_gain_events[-1] == MIN_TX_GAIN_DB
    # quiet_radio ran on exit (initial quiet + final quiet_radio >= 2).
    assert radio.disable_dds_calls >= 2
    assert radio.tx_buffer_destroyed >= 2

    # Instantiation (`start` section) and `rrfs_buf_ptr` also get epoch deadlines.
    wat_slow_start = """
    (module
      (memory (export "memory") 1)
      (func $start
        (loop $spin (drop (memory.grow (i32.const 1000))) (br $spin)))
      (start $start)
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
      (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
    """
    with pytest.raises(ValueError, match="init wall budget"):
        wasm_runtime.WasmControllerRunner(
            _wat(wat_slow_start),
            max_init_fuel=100_000_000,
            max_init_wall_s=0.005,
        )

    wat_slow_buf_ptr = """
    (module
      (memory (export "memory") 1)
      (func (export "rrfs_buf_ptr") (result i32)
        (loop $spin (drop (memory.grow (i32.const 1000))) (br $spin))
        (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
      (func (export "rrfs_on_obs") (param i32) (result i32) (i32.const 0)))
    """
    with pytest.raises(ValueError, match="init wall budget"):
        wasm_runtime.WasmControllerRunner(
            _wat(wat_slow_buf_ptr),
            max_init_fuel=100_000_000,
            max_init_wall_s=0.005,
        )


def test_wasm_div_by_zero_in_out_of_fuel_named_func_is_wasm_trap(tmp_path):
    for spoof_name in ("out of fuel", "all fuel consumed", "epoch deadline"):
        wat_spoof = f'''
        (module
          (memory (export "memory") 1)
          (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
          (func (export "rrfs_init") (param i32) (result i32) (i32.const 0))
          (func $"{spoof_name}" (export "rrfs_on_obs") (param i32) (result i32)
            (i32.div_u (i32.const 1) (i32.const 0))))
        '''
        radio = FakePluto(fastlock=True)
        clk = FakeClock()
        job = _wasm_job(_wat(wat_spoof), max_slots=4, wall_clock=clk)
        summary = worker.run_closed_loop(
            job,
            radio=radio,
            artifacts_dir=tmp_path / f"spoof_{spoof_name.replace(' ', '_')}",
            clock=clk,
            wall_clock=clk,
            sleep=clk.sleep,
        )
        assert summary["end_reason"] == "wasm_trap"
        assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB

    # Fallback message matching still works when an exception has no trap_code.
    assert wasm_runtime._is_out_of_fuel(wasmtime, RuntimeError("all fuel consumed")) is True
    assert wasm_runtime._is_interrupted(wasmtime, RuntimeError("epoch deadline exceeded")) is True


def test_wasm_ticker_thread_stopped_after_close():
    runner = wasm_runtime.WasmControllerRunner(_wat(WAT_MINIMAL_NOOP))
    ticker = runner._ticker_thread
    assert ticker is not None
    assert ticker.daemon is True
    assert ticker.is_alive()

    hello = control.Hello(slot_period_us=10_000, channels=1, power_levels=1, max_payload=32)
    assert runner.call_init(hello) is None
    obs = control.Obs(
        slot=0, slot_start_unix_us=0, action=control.ACT_IDLE, reason=control.REASON_OK,
        ch=0, energy_dbfs=-60.0, snr_db=0.0, rx_ok=False,
    )
    assert runner.call_on_obs(obs)[:2] == (None, False)
    assert ticker.is_alive()

    runner.close()
    assert runner._ticker_thread is None
    assert not ticker.is_alive()

    # Closing again is idempotent.
    runner.close()


def test_closed_loop_late_tx_skipped_and_counted_wasm_and_udp(tmp_path, monkeypatch):
    # 4096 samples @ 2 MS/s = 2048 us burst; 85% runtime TX guard of 10_000 us period = 8500 us.
    # A 7000 us delay before TX makes tx_now + burst = 9048 us > 8500 us (still < 10_000 us slot period),
    # so the slot-start > period_s skip does not fire, and the pre-TX late guard must skip it.
    period_us = 10_000
    burst_us = 4096 / 2_000_000 * 1_000_000.0

    # --- 1. Wasm closed_loop mode ---
    # Schedule ACT_TX every slot, alternating ch 0 (on-time) and ch 1 (slow retune +7 ms -> late TX).
    wat_alt_tx = """
    (module
      (memory (export "memory") 1)
      (func $tx (param $slot i32) (result i32)
        (i32.store   (i32.const 1024) (local.get $slot))
        (i32.store8  (i32.const 1028) (i32.const 2)) ;; ACT_TX
        (i32.store8  (i32.const 1029) (i32.and (local.get $slot) (i32.const 1))) ;; ch = slot & 1
        (i32.store8  (i32.const 1030) (i32.const 0)) ;; BPSK
        (i32.store8  (i32.const 1031) (i32.const 0)) ;; pwr_idx = 0
        (i32.store8  (i32.const 1032) (i32.const 1))
        (i32.store8  (i32.const 1033) (i32.const 0))
        (i32.store16 (i32.const 1034) (i32.const 0))
        (i32.store8  (i32.const 1036) (i32.const 0))
        (i32.const 13))
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32) (call $tx (i32.const 0)))
      (func (export "rrfs_on_obs") (param i32) (result i32)
        (call $tx (i32.add (i32.load (i32.const 1024)) (i32.const 1)))))
    """

    class SlowCh1TunePluto(FakePluto):
        def __init__(self, clk: FakeClock, slow_lo_hz: int):
            super().__init__(fastlock=False)
            self._clk = clk
            self._slow_lo_hz = slow_lo_hz
            self._running = False

        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                self._running = True

        @FakePluto.tx_lo.setter
        def tx_lo(self, value):
            FakePluto.tx_lo.fset(self, value)
            if self._running and int(value) == self._slow_lo_hz:
                self._clk.now += 0.007  # 7 ms delay -> 7000 + 2048 = 9048 us > 8500 us

    clk_w = FakeClock()
    radio_w = SlowCh1TunePluto(clk_w, slow_lo_hz=920_000_000)
    job_w = _wasm_job(
        _wat(wat_alt_tx),
        max_slots=6,
        slot_period_us=period_us,
        slot_samples=4096,
        channels=[915_000_000, 920_000_000],
        tx_duty_max_per_100=100,
        opts_override={"tx_duty_max_per_100": 100},
        wall_clock=clk_w,
    )
    summary_w = worker.run_closed_loop(
        job_w,
        radio=radio_w,
        artifacts_dir=tmp_path / "late_wasm",
        clock=clk_w,
        wall_clock=clk_w,
        sleep=clk_w.sleep,
    )
    assert summary_w["end_reason"] == "completed"
    assert summary_w["slots"] == 6
    assert summary_w["tx"] == 3
    assert summary_w["late_skipped"] == 3
    assert summary_w["idle"] == 3
    assert summary_w["overruns"] == 0
    assert len(radio_w.tx_calls) == 1 + 3  # prime zero buffer + 3 on-time bursts only
    assert radio_w.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    with (tmp_path / "late_wasm" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows_w = list(csv.DictReader(fh))
    assert len(rows_w) == 6
    for r in rows_w:
        s = int(r["slot"])
        if s % 2 == 0:
            assert r["action"] == "tx" and r["reason"] == "ok"
            assert float(r["call_us"]) + burst_us <= worker.CLOSED_LOOP_TX_GUARD_FRACTION * period_us
        else:
            assert r["action"] == "idle" and r["reason"] == "late_skip"
            assert r["call_us"] == ""
            assert r["overrun"] == "0"
            assert float(r["obs_sent_us"]) >= 0.0
            assert float(r["wasm_us"]) >= 0.0

    # --- 2. UDP closed_loop mode ---
    key, key_b64 = _key_pair()
    clk_u = FakeClock()
    radio_u = SlowCh1TunePluto(clk_u, slow_lo_hz=920_000_000)

    sent_udp = [False]

    def on_hello_udp(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if sent_udp[0]:
            return
        sent_udp[0] = True
        for s in range(6):
            sock.inject(
                control.encode_decision(
                    key,
                    nonce,
                    control.Decision(
                        for_slot=s,
                        act=control.ACT_TX,
                        ch=s & 1,
                        mcs=phy.MCS_BPSK,
                        pwr_idx=0,
                        counter=sock.next_ctr(),
                    ),
                )
            )

    sock_u = _InMemoryUdpSocket(key, ("127.0.0.1", 43210), on_hello=on_hello_udp)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock_u)
    job_u = _cl_job(
        port=43210,
        key_b64=key_b64,
        max_slots=6,
        slot_period_us=period_us,
        slot_samples=4096,
        channels=[915_000_000, 920_000_000],
        operator_duty=100,
        tx_duty_max_per_100=100,
        wall_clock=clk_u,
    )
    summary_u = worker.run_closed_loop(
        job_u,
        radio=radio_u,
        artifacts_dir=tmp_path / "late_udp",
        clock=clk_u,
        wall_clock=clk_u,
        sleep=clk_u.sleep,
    )
    assert summary_u["end_reason"] == "completed"
    assert summary_u["slots"] == 6
    assert summary_u["tx"] == 3
    assert summary_u["late_skipped"] == 3
    assert summary_u["idle"] == 3
    assert summary_u["overruns"] == 0
    assert len(radio_u.tx_calls) == 1 + 3
    assert radio_u.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    with (tmp_path / "late_udp" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows_u = list(csv.DictReader(fh))
    assert len(rows_u) == 6
    for r in rows_u:
        s = int(r["slot"])
        if s % 2 == 0:
            assert r["action"] == "tx" and r["reason"] == "ok"
            assert float(r["call_us"]) + burst_us <= worker.CLOSED_LOOP_TX_GUARD_FRACTION * period_us
        else:
            assert r["action"] == "idle" and r["reason"] == "late_skip"
            assert r["call_us"] == ""
            assert r["overrun"] == "0"
            assert float(r["obs_sent_us"]) >= 0.0
    assert [o.reason for o in sock_u.obs] == [
        control.REASON_OK,
        control.REASON_LATE_SKIP,
        control.REASON_OK,
        control.REASON_LATE_SKIP,
        control.REASON_OK,
        control.REASON_LATE_SKIP,
    ]


def test_closed_loop_tx_guard_allows_autosized_and_70pct_edge_skips_past_85pct(tmp_path, monkeypatch):
    """With FakeClock(step_s>0), auto-sized and exact-70%-edge configs TX every slot; >85% is skipped."""
    wat_all_tx = _wat("""
    (module
      (memory (export "memory") 1)
      (func $tx (param $slot i32) (result i32)
        (i32.store   (i32.const 1024) (local.get $slot))
        (i32.store8  (i32.const 1028) (i32.const 2)) ;; ACT_TX
        (i32.store8  (i32.const 1029) (i32.const 0)) ;; ch = 0
        (i32.store8  (i32.const 1030) (i32.const 0)) ;; BPSK
        (i32.store8  (i32.const 1031) (i32.const 0)) ;; pwr_idx = 0
        (i32.store8  (i32.const 1032) (i32.const 1))
        (i32.store8  (i32.const 1033) (i32.const 0))
        (i32.store16 (i32.const 1034) (i32.const 0))
        (i32.store8  (i32.const 1036) (i32.const 0))
        (i32.const 13))
      (func (export "rrfs_buf_ptr") (result i32) (i32.const 1024))
      (func (export "rrfs_init") (param i32) (result i32) (call $tx (i32.const 0)))
      (func (export "rrfs_on_obs") (param i32) (result i32)
        (call $tx (i32.add (i32.load (i32.const 1024)) (i32.const 1)))))
    """)

    # 1. Auto-sized period (slot_period_us omitted) with FakeClock(step_s=10 us) for both Wasm and UDP.
    for tx_offset_us in (1000, 2000, 3000):
        clk = FakeClock(step_s=1e-5)
        limits = _limits()
        opts = _wasm_opts(tx_duty_max_per_100=100)
        raw_cfg = {
            "sample_rate": 2_000_000,
            "slot_samples": 4096,
            "tx_offset_us": tx_offset_us,
            "channels": [915_000_000],
            "tx_gain_db": -15.0,
            "rx_gain_db": 25.0,
            "sps": 4,
            "power_levels_db": [0.0],
            "max_slots": 8,
            "wasm": _wasm_cfg(wat_all_tx),
            "default_action": "listen",
        }
        cfg = validate_configuration(
            CLOSED_LOOP_PROFILE, raw_cfg, device_limits=limits, adapter_options=opts, wall_clock=clk
        )
        job_w = {
            "mode": "run",
            "job_id": "run-0001",
            "selector": {"serial": "10447392da11", "uri": "ip:192.168.4.101"},
            "device_limits": limits,
            "adapter_options": opts,
            "profile": CLOSED_LOOP_PROFILE,
            "configuration": cfg,
            "action_timeout_s": 30.0,
            "artifact_name": "run-0001.csv",
        }
        radio_w = FakePluto(fastlock=True)
        res_w = worker.run_closed_loop(
            job_w, radio=radio_w, artifacts_dir=tmp_path / f"auto_w_{tx_offset_us}",
            clock=clk, wall_clock=clk, sleep=clk.sleep,
        )
        assert res_w["end_reason"] == "completed"
        assert res_w["tx"] == 8 and res_w["late_skipped"] == 0 and res_w["overruns"] == 0
        assert len(radio_w.tx_calls) == 1 + 8

        # Same auto-sized period in UDP mode.
        key, key_b64 = _key_pair()
        clk_u = FakeClock(step_s=1e-5)
        udp_opts = serialize_adapter_options({
            "tx_duty_max_per_100": 100,
            "closed_loop_peers": ["127.0.0.0/8"],
        })
        raw_udp = {
            "sample_rate": 2_000_000,
            "slot_samples": 4096,
            "tx_offset_us": tx_offset_us,
            "channels": [915_000_000],
            "tx_gain_db": -15.0,
            "rx_gain_db": 25.0,
            "sps": 4,
            "power_levels_db": [0.0],
            "max_slots": 8,
            "controller": {"host": "127.0.0.1", "port": 43211, "key_b64": key_b64},
            "heartbeat_ms": 500,
            "default_action": "listen",
        }
        cfg_u = validate_configuration(
            CLOSED_LOOP_PROFILE, raw_udp, device_limits=limits, adapter_options=udp_opts, wall_clock=clk_u
        )
        sent = [False]

        def on_hello(sock: _InMemoryUdpSocket, nonce: bytes, _h):
            if not sent[0]:
                sent[0] = True
                for s in range(8):
                    sock.inject(
                        control.encode_decision(
                            key, nonce,
                            control.Decision(
                                for_slot=s, act=control.ACT_TX, ch=0, mcs=phy.MCS_BPSK,
                                pwr_idx=0, counter=sock.next_ctr(),
                            ),
                        )
                    )

        sock_u = _InMemoryUdpSocket(key, ("127.0.0.1", 43211), on_hello=on_hello)
        monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock_u)
        job_u = {
            "mode": "run",
            "job_id": "run-0001",
            "selector": {"serial": "10447392da11", "uri": "ip:192.168.4.101"},
            "device_limits": limits,
            "adapter_options": udp_opts,
            "profile": CLOSED_LOOP_PROFILE,
            "configuration": cfg_u,
            "action_timeout_s": 30.0,
            "artifact_name": "run-0001.csv",
        }
        radio_u = FakePluto(fastlock=True)
        res_u = worker.run_closed_loop(
            job_u, radio=radio_u, artifacts_dir=tmp_path / f"auto_u_{tx_offset_us}",
            clock=clk_u, wall_clock=clk_u, sleep=clk_u.sleep,
        )
        assert res_u["end_reason"] == "completed"
        assert res_u["tx"] == 8 and res_u["late_skipped"] == 0 and res_u["overruns"] == 0
        assert len(radio_u.tx_calls) == 1 + 8

    # 2. Exact 70% edge explicit config: slot_period_us=10_000, slot_samples=4096 (2048 us),
    #    tx_offset_us=4952 -> 4952 + 2048 == 7000 us == 70%. Still transmits every TX with step_s=10 us!
    clk_edge = FakeClock(step_s=1e-5)
    job_edge = _wasm_job(
        wat_all_tx,
        max_slots=8,
        slot_period_us=10_000,
        slot_samples=4096,
        tx_offset_us=4952,
        channels=[915_000_000],
        tx_duty_max_per_100=100,
        opts_override={"tx_duty_max_per_100": 100},
        wall_clock=clk_edge,
    )
    radio_edge = FakePluto(fastlock=True)
    res_edge = worker.run_closed_loop(
        job_edge, radio=radio_edge, artifacts_dir=tmp_path / "edge_70",
        clock=clk_edge, wall_clock=clk_edge, sleep=clk_edge.sleep,
    )
    assert res_edge["end_reason"] == "completed"
    assert res_edge["tx"] == 8 and res_edge["late_skipped"] == 0
    assert len(radio_edge.tx_calls) == 1 + 8

    # 3. Same exact-70% config with a 1.6 ms stall on slot 1 (4952 + 1600 + 2048 = 8600 > 8500 us = 85%):
    #    slot 1 is skipped as late_skip while remaining slots transmit.
    clk_late = FakeClock(step_s=1e-5)

    class StallOnceClock(FakeClock):
        def __init__(self, step_s: float):
            super().__init__(step_s=step_s)
            self._stalled = False
            self._base_slot1_target: float | None = None

        def sleep(self, dt: float) -> None:
            super().sleep(dt)
            if not self._stalled and self._base_slot1_target is not None and self.now >= self._base_slot1_target:
                self._stalled = True
                self.now += 0.0016  # push burst end from 7000 us to ~8600 us (> 8500 us)

    clk_late = StallOnceClock(step_s=1e-5)

    def mark_after_slot0(idx: int) -> None:
        if idx == 1:  # first real TX (slot 0)
            clk_late._base_slot1_target = clk_late.now + 0.007  # triggers during slot 1 tx_offset_us wait

    radio_late = FakePluto(fastlock=True, on_tx=mark_after_slot0)
    job_late = _wasm_job(
        wat_all_tx,
        max_slots=4,
        slot_period_us=10_000,
        slot_samples=4096,
        tx_offset_us=4952,
        channels=[915_000_000],
        tx_duty_max_per_100=100,
        opts_override={"tx_duty_max_per_100": 100},
        wall_clock=clk_late,
    )
    res_late = worker.run_closed_loop(
        job_late, radio=radio_late, artifacts_dir=tmp_path / "past_85",
        clock=clk_late, wall_clock=clk_late, sleep=clk_late.sleep,
    )
    assert res_late["end_reason"] == "completed"
    assert res_late["tx"] == 3 and res_late["late_skipped"] == 1 and res_late["overruns"] == 0
    assert len(radio_late.tx_calls) == 1 + 3
    with (tmp_path / "past_85" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows_late = list(csv.DictReader(fh))
    assert [r["reason"] for r in rows_late] == ["ok", "late_skip", "ok", "ok"]
    assert rows_late[1]["action"] == "idle"
    assert rows_late[1]["overrun"] == "0"
    assert rows_late[1]["call_us"] == ""
    assert float(rows_late[1]["obs_sent_us"]) >= 0.0


def _build_mv_brtable_bomb(*, k: int = 1000, depth: int = 150) -> bytes:
    """Multi-value br_table bomb: type () -> [k x i32] with depth nested blocks + triangular br_table."""
    res = " ".join(["i32"] * k)
    parts = [
        "(module",
        f"(type $t (func (result {res})))",
        '(memory (export "memory") 1)',
        '(func (export "rrfs_buf_ptr") (result i32) i32.const 1024)',
        '(func (export "rrfs_init") (param i32) (result i32) i32.const 0)',
        '(func (export "rrfs_on_obs") (param i32) (result i32) i32.const 0)',
        "(func $g (type $t) call $g)",
        "(func $f (type $t)",
        "block (type $t)\n" * depth,
        "call $g",
    ]
    for lvl in range(depth, 0, -1):
        parts.append("i32.const 0\nbr_table " + " ".join(str(d) for d in range(lvl)) + " 0\nend")
    parts.append("))")
    return bytes(wasmtime.wat2wasm("\n".join(parts)))


def _build_deeploop_bomb(*, nfuncs: int, depth: int) -> bytes:
    """Single-result, within-caps Cranelift bomb: nested loops + br_if updating 127 locals."""
    base_types = [b"\x60\x00\x01\x7f", b"\x60\x01\x7f\x01\x7f"]
    buf_body = b"\x00\x41\x80\x08\x0b"
    zero_body = b"\x00\x41\x00\x0b"
    nl = MAX_WASM_LOCALS_PER_FUNC - 1  # 1 param + 127 i32 locals == 128
    ld = _vec([_leb(nl) + b"\x7f"])
    head = b"\x03\x40" * depth
    tail = b"\x0b" * depth + b"\x20\x01\x0b"
    budget = MAX_WASM_FUNC_BODY_BYTES - len(ld) - len(head) - len(tail) - 4
    inner = bytearray()
    i = 0
    while True:
        loc = 1 + (i % nl)
        chunk = b"\x20" + _leb(loc) + b"\x41\x01\x6a\x21" + _leb(loc) + b"\x20\x00\x0d" + _leb(i % depth)
        if len(inner) + len(chunk) > budget:
            break
        inner += chunk
        i += 1
    bomb_body = ld + head + bytes(inner) + tail
    assert len(bomb_body) <= MAX_WASM_FUNC_BODY_BYTES
    return _build_raw_wasm(
        types=base_types,
        func_type_idxs=[0, 1, 1] + [1] * nfuncs,
        bodies=[buf_body, zero_body, zero_body] + [bomb_body] * nfuncs,
    )


def _self_maxrss_mib() -> float:
    raw = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return raw / (1024.0 * 1024.0) if sys.platform == "darwin" else raw / 1024.0


def test_wasm_child_compile_path_env_isolation_and_error_mapping(tmp_path, monkeypatch):
    """Verify child compiler env/fd isolation, isolated -I parent support, and failure mapping."""
    wasm_bin = _wat(WAT_REACTIVE_ECHO)

    # 1. Spy on subprocess.run to confirm child invocation, minimal env, close_fds, and piped stdio.
    seen_calls: list[tuple[list[str], dict]] = []
    real_run = subprocess.run
    monkeypatch.setenv("RRF_PARENT_SECRET_SENTINEL", "do-not-leak")

    def spy_run(argv, **kwargs):
        seen_calls.append((list(argv), dict(kwargs)))
        return real_run(argv, **kwargs)

    monkeypatch.setattr(wasm_runtime.subprocess, "run", spy_run)
    runner = wasm_runtime.WasmControllerRunner(wasm_bin)
    try:
        assert runner.buf_ptr == 1024
        hello = control.Hello(slot_period_us=10_000, channels=2, power_levels=1, max_payload=32)
        dec0 = runner.call_init(hello)
        assert dec0 is not None and dec0.for_slot == 0 and dec0.act == control.ACT_LISTEN
    finally:
        runner.close()

    assert len(seen_calls) == 1
    argv, kw = seen_calls[0]
    assert "-m" in argv and wasm_runtime._COMPILE_MODULE in argv
    assert kw["close_fds"] is True
    assert kw["stdout"] is subprocess.PIPE
    assert kw["stderr"] is subprocess.PIPE
    assert kw["input"] == wasm_bin
    assert kw["timeout"] > 0
    child_env = kw["env"]
    assert "RRF_PARENT_SECRET_SENTINEL" not in child_env
    assert child_env["OPENBLAS_NUM_THREADS"] == "1"
    assert child_env["OMP_NUM_THREADS"] == "1"
    assert child_env["MKL_NUM_THREADS"] == "1"
    assert "PYTHONPATH" in child_env

    # 2. Works even when parent itself was launched with -I and no PYTHONPATH in os.environ.
    probe_code = (
        "import os, wasmtime; assert 'PYTHONPATH' not in os.environ; "
        "from remoterf_device_core.adapters.pluto_fastslot import wasm_runtime; "
        "raw = wasmtime.wat2wasm('(module (memory (export \"memory\") 1) "
        "(func (export \"rrfs_buf_ptr\") (result i32) i32.const 1024) "
        "(func (export \"rrfs_init\") (param i32) (result i32) i32.const 0) "
        "(func (export \"rrfs_on_obs\") (param i32) (result i32) i32.const 0))'); "
        "r = wasm_runtime.WasmControllerRunner(raw); print(r.buf_ptr); r.close()"
    )
    iso_proc = real_run(
        [str(Path(sys.executable).absolute()), "-I", "-c", probe_code],
        env={"LANG": "C.UTF-8"},
        capture_output=True,
        text=True,
        timeout=15.0,
    )
    assert iso_proc.returncode == 0, iso_proc.stderr
    assert iso_proc.stdout.strip() == "1024"

    # 3. Timeout, non-zero exit, signal death, empty/oversized/garbage output all map to ValueError
    #    before touching the radio.
    def _fail_timeout(*a, **kw):
        raise subprocess.TimeoutExpired(cmd=a[0], timeout=kw.get("timeout", 5.0))

    def _make_completed(rc: int, out: bytes, err: bytes = b""):
        return lambda *a, **kw: subprocess.CompletedProcess(args=a[0], returncode=rc, stdout=out, stderr=err)

    failure_handlers = [
        ("timeout", _fail_timeout),
        ("nonzero", _make_completed(1, b"", b"boom in compiler")),
        ("sigkill", _make_completed(-signal.SIGKILL, b"", b"")),
        ("sigxcpu", _make_completed(-signal.SIGXCPU, b"", b"")),
        ("empty", _make_completed(0, b"", b"")),
        ("oversized", _make_completed(0, b"x" * (WASM_COMPILE_MAX_OUTPUT_BYTES + 1), b"")),
        ("garbage", _make_completed(0, b"not-a-valid-serialized-elf", b"")),
    ]
    for label, handler in failure_handlers:
        monkeypatch.setattr(wasm_runtime.subprocess, "run", handler)
        radio = FakePluto(fastlock=True)
        job = _wasm_job(wasm_bin, max_slots=4)
        with pytest.raises(ValueError, match="Wasm module exceeds compile limits"):
            worker.run_closed_loop(job, radio=radio, artifacts_dir=tmp_path / f"err_{label}")
        assert radio.tx_calls == []
        assert radio.rx_calls == []
        assert radio.events == []


def test_wasm_compile_bombs_rejected_before_radio(tmp_path):
    """Multi-value br_table bomb (K=1000) and deeploop bomb are rejected before any radio access."""
    # 1. Multi-value br_table bomb (K=1000, D=150):
    #    - Rejected at structural pre-check (MAX_WASM_RESULTS_PER_TYPE=1)
    #    - Also rejected directly by the child compiler (wasm_multi_value=False) if pre-check is bypassed
    mv_bomb = _build_mv_brtable_bomb(k=1000, depth=150)
    assert len(mv_bomb) <= MAX_WASM_RAW_BYTES
    radio_mv = FakePluto(fastlock=True)
    job_mv = _wasm_job(mv_bomb, compress=True, max_slots=4)
    with pytest.raises(ValueError, match="results"):
        worker.run_closed_loop(job_mv, radio=radio_mv, artifacts_dir=tmp_path / "mv_bomb")
    assert radio_mv.tx_calls == [] and radio_mv.events == []

    with pytest.raises(ValueError, match="Wasm module exceeds compile limits"):
        wasm_runtime._compile_wasm_in_child(mv_bomb)

    # 2. Deep-loop bomb (10 funcs, depth 1024, 128 locals): passes every structural cap,
    #    stopped by child RLIMIT_DATA (Linux) or RLIMIT_CPU / wall timeout (macOS).
    dl_bomb = _build_deeploop_bomb(nfuncs=10, depth=1024)
    assert len(dl_bomb) <= MAX_WASM_RAW_BYTES
    wasm_runtime.validate_wasm_structure(dl_bomb)

    rss_before_mib = _self_maxrss_mib()
    radio_dl = FakePluto(fastlock=True)
    job_dl = _wasm_job(dl_bomb, compress=True, max_slots=4)
    with pytest.raises(ValueError, match="Wasm module exceeds compile limits"):
        worker.run_closed_loop(job_dl, radio=radio_dl, artifacts_dir=tmp_path / "dl_bomb")
    assert radio_dl.tx_calls == [] and radio_dl.events == []
    if sys.platform == "linux":
        assert _self_maxrss_mib() - rss_before_mib < 64.0


@pytest.mark.skipif(sys.platform != "linux", reason="RLIMIT_DATA is not enforced on macOS")
def test_wasm_compile_rlimit_data_rejects_memory_bomb_on_linux(tmp_path):
    """On Linux, a 1-function deeploop bomb (~505 MiB, ~1.2 s CPU) hits child RLIMIT_DATA without growing parent RSS."""
    dl_mem_bomb = _build_deeploop_bomb(nfuncs=1, depth=2048)
    wasm_runtime.validate_wasm_structure(dl_mem_bomb)
    rss_before_mib = _self_maxrss_mib()
    radio = FakePluto(fastlock=True)
    job = _wasm_job(dl_mem_bomb, compress=True, max_slots=4)
    with pytest.raises(ValueError, match="Wasm module exceeds compile limits"):
        worker.run_closed_loop(job, radio=radio, artifacts_dir=tmp_path / "dl_mem_bomb")
    assert radio.tx_calls == [] and radio.events == []
    assert _self_maxrss_mib() - rss_before_mib < 64.0
