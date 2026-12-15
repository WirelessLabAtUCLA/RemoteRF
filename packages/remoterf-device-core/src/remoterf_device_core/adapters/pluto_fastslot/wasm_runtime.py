"""Pure-compute WebAssembly (Wasm) sandbox for pluto_fastslot closed_loop controllers.

Implements the RRFS-WASM v1 binary ABI over a hardened wasmtime instance:
- Zero imports allowed (no WASI, no filesystem, no network, no clock, no host calls)
- Per-call deterministic fuel budgets (init fuel + per-slot fuel)
- Hard linear-memory cap via Store.set_limits (1..16 MiB)
- Disabled threads, multi-memory, memory64, and component model
- Shared binary wire layouts with control.py (Hello, Obs, Decision minus UDP counter)

wasmtime is imported lazily so remoterf-device-core works without wasmtime installed
for slotted and UDP closed_loop runs.
"""
from __future__ import annotations

import ctypes
import math
import struct
import time

from remoterf_device_core.integrations.payload import IntegrationError

from . import control
from .validator import (
    DEFAULT_WASM_FUEL_PER_SLOT,
    DEFAULT_WASM_INIT_FUEL,
    DEFAULT_WASM_MEMORY_MIB,
    MAX_WASM_FUEL_PER_SLOT,
    MAX_WASM_INIT_FUEL,
    MAX_WASM_MEMORY_MIB,
    MAX_WASM_RAW_BYTES,
    MIN_WASM_FUEL_PER_SLOT,
    MIN_WASM_INIT_FUEL,
    MIN_WASM_MEMORY_MIB,
    WASM_MAGIC_HEADER,
)


RRFS_WASM_BUF_MIN_BYTES = 512

_HELLO_STRUCT = control._HELLO_STRUCT  # <IBBBQ (15 bytes)
_OBS_BASE_STRUCT = control._OBS_BASE_STRUCT  # <IQBBBffB (24 bytes)
_OBS_RX_STRUCT = control._OBS_RX_STRUCT  # <BBHBB (6 bytes)
# Same fields as control.Decision minus the UDP replay counter (13 bytes + payload[plen]).
_WASM_DECISION_STRUCT = struct.Struct("<IBBBBBBHB")


class WasmExecutionError(RuntimeError):
    """Base exception for sandboxed Wasm execution termination."""

    end_reason: str = "wasm_trap"

    def __init__(self, message: str, *, elapsed_us: float = 0.0) -> None:
        super().__init__(message)
        self.elapsed_us = float(elapsed_us)


class WasmStoppedError(WasmExecutionError):
    """Raised when rrfs_init returns a negative status requesting a clean abort."""

    end_reason = "wasm_stopped"


class WasmFuelExhaustedError(WasmExecutionError):
    """Raised when a Wasm callback exhausts its fuel budget."""

    end_reason = "wasm_fuel_exhausted"


class WasmTrapError(WasmExecutionError):
    """Raised when a Wasm callback traps or violates the RRFS-WASM v1 ABI."""

    end_reason = "wasm_trap"


def _import_wasmtime():
    try:
        import wasmtime
    except ImportError:
        raise IntegrationError(
            "wasm_unavailable",
            "wasmtime is not installed in the worker environment",
        ) from None
    return wasmtime


def _is_out_of_fuel(wt, exc: BaseException) -> bool:
    trap_code = getattr(exc, "trap_code", None)
    oof_code = getattr(getattr(wt, "TrapCode", None), "OUT_OF_FUEL", None)
    if trap_code is not None and oof_code is not None and trap_code == oof_code:
        return True
    msg = str(getattr(exc, "message", "") or exc).lower()
    return "out of fuel" in msg or "all fuel consumed" in msg


def pack_hello(msg: control.Hello) -> bytes:
    """Pack a Hello message into the 15-byte RRFS-WASM v1 binary layout (<IBBBQ)."""
    return _HELLO_STRUCT.pack(
        control._check_uint(msg.slot_period_us, 32, "slot_period_us"),
        control._check_uint(msg.channels, 8, "channels"),
        control._check_uint(msg.power_levels, 8, "power_levels"),
        control._check_uint(msg.max_payload, 8, "max_payload"),
        control._check_uint(msg.first_slot_unix_us, 64, "first_slot_unix_us"),
    )


def pack_obs(msg: control.Obs) -> bytes:
    """Pack an Obs message into the RRFS-WASM v1 binary layout (<IQBBBffB [+ <BBHBB + payload])."""
    rx_ok_int = 1 if msg.rx_ok else 0
    if type(msg.rx_ok) is not bool and msg.rx_ok not in (0, 1):
        raise ValueError("rx_ok must be a bool or 0/1")
    energy = control._check_float32(msg.energy_dbfs, "energy_dbfs")
    snr = control._check_float32(msg.snr_db, "snr_db")
    if math.isinf(energy) or math.isinf(snr):
        raise ValueError("energy_dbfs and snr_db cannot be infinite")
    try:
        base = _OBS_BASE_STRUCT.pack(
            control._check_uint(msg.slot, 32, "slot"),
            control._check_uint(msg.slot_start_unix_us, 64, "slot_start_unix_us"),
            control._check_uint(msg.action, 8, "action"),
            control._check_uint(msg.reason, 8, "reason"),
            control._check_uint(msg.ch, 8, "ch"),
            energy,
            snr,
            rx_ok_int,
        )
    except (struct.error, OverflowError) as exc:
        raise ValueError(f"Obs field overflows wire format: {exc}") from None
    if rx_ok_int:
        payload = control._check_payload(msg.payload)
        rx_hdr = _OBS_RX_STRUCT.pack(
            control._check_uint(msg.link_id, 8, "link_id"),
            control._check_uint(msg.kind, 8, "kind"),
            control._check_uint(msg.seq, 16, "seq"),
            control._check_uint(msg.mcs, 8, "mcs"),
            len(payload),
        )
        return base + rx_hdr + payload
    return base


def unpack_decision(body: bytes | bytearray | memoryview) -> control.Decision:
    """Decode a Decision body (<IBBBBBBHB + payload[plen]) returned by Wasm."""
    raw = bytes(body)
    if len(raw) < _WASM_DECISION_STRUCT.size:
        raise WasmTrapError(
            f"Wasm decision length {len(raw)} is shorter than {_WASM_DECISION_STRUCT.size}-byte header"
        )
    for_slot, act, ch, mcs, pwr_idx, link_id, kind, seq, plen = _WASM_DECISION_STRUCT.unpack_from(raw, 0)
    expected_len = _WASM_DECISION_STRUCT.size + plen
    if len(raw) != expected_len:
        raise WasmTrapError(
            f"Wasm decision length {len(raw)} does not match header + plen ({expected_len})"
        )
    return control.Decision(
        for_slot=for_slot,
        act=act,
        ch=ch,
        mcs=mcs,
        pwr_idx=pwr_idx,
        link_id=link_id,
        kind=kind,
        seq=seq,
        payload=raw[_WASM_DECISION_STRUCT.size :],
        counter=0,
    )


def _check_export_func(wt, store, exports, name: str, *, n_params: int, n_results: int):
    fn = exports.get(name)
    if not isinstance(fn, wt.Func):
        raise ValueError(f"Wasm controller must export function '{name}'")
    ft = fn.type(store)
    i32 = wt.ValType.i32()
    if len(ft.params) != n_params or any(p != i32 for p in ft.params):
        raise ValueError(f"Wasm export '{name}' has invalid parameter signature (expected {n_params} i32)")
    if len(ft.results) != n_results or any(r != i32 for r in ft.results):
        raise ValueError(f"Wasm export '{name}' has invalid result signature (expected {n_results} i32)")
    return fn


class WasmControllerRunner:
    """Sandboxed pure-compute Wasm closed-loop controller instance."""

    def __init__(
        self,
        wasm_bytes: bytes,
        *,
        max_memory_mib: int = DEFAULT_WASM_MEMORY_MIB,
        max_fuel_per_slot: int = DEFAULT_WASM_FUEL_PER_SLOT,
        max_init_fuel: int = DEFAULT_WASM_INIT_FUEL,
        clock=time.monotonic,
    ) -> None:
        if not isinstance(wasm_bytes, (bytes, bytearray)):
            raise ValueError("wasm_bytes must be bytes")
        raw = bytes(wasm_bytes)
        if not raw or len(raw) > MAX_WASM_RAW_BYTES:
            raise ValueError(f"wasm module size must be between 1 and {MAX_WASM_RAW_BYTES} bytes")
        if len(raw) < len(WASM_MAGIC_HEADER) or raw[: len(WASM_MAGIC_HEADER)] != WASM_MAGIC_HEADER:
            raise ValueError("wasm module must begin with WebAssembly v1 magic header")
        if type(max_memory_mib) is not int or not MIN_WASM_MEMORY_MIB <= max_memory_mib <= MAX_WASM_MEMORY_MIB:
            raise ValueError(
                f"max_memory_mib must be an integer between {MIN_WASM_MEMORY_MIB} and {MAX_WASM_MEMORY_MIB}"
            )
        if (
            type(max_fuel_per_slot) is not int
            or not MIN_WASM_FUEL_PER_SLOT <= max_fuel_per_slot <= MAX_WASM_FUEL_PER_SLOT
        ):
            raise ValueError(
                f"max_fuel_per_slot must be an integer between {MIN_WASM_FUEL_PER_SLOT} and {MAX_WASM_FUEL_PER_SLOT}"
            )
        if type(max_init_fuel) is not int or not MIN_WASM_INIT_FUEL <= max_init_fuel <= MAX_WASM_INIT_FUEL:
            raise ValueError(
                f"max_init_fuel must be an integer between {MIN_WASM_INIT_FUEL} and {MAX_WASM_INIT_FUEL}"
            )

        wt = _import_wasmtime()
        self._wt = wt
        self._clock = clock
        self._max_memory_mib = max_memory_mib
        self._max_fuel_per_slot = max_fuel_per_slot
        self._max_init_fuel = max_init_fuel
        self._engine = None
        self._module = None
        self._store = None
        self._closed = False

        try:
            cfg = wt.Config()
            cfg.consume_fuel = True
            cfg.wasm_threads = False
            cfg.wasm_multi_memory = False
            cfg.wasm_memory64 = False
            cfg.wasm_component_model = False

            self._engine = wt.Engine(cfg)
            try:
                self._module = wt.Module(self._engine, raw)
            except wt.WasmtimeError as exc:
                raise ValueError(f"failed to compile Wasm module: {exc}") from None

            if list(self._module.imports):
                raise ValueError(
                    "Wasm controller module must not declare any imports (pure compute only)"
                )

            self._store = wt.Store(self._engine)
            self._store.set_limits(
                memory_size=max_memory_mib * 1024 * 1024,
                table_elements=1024,
                instances=1,
                tables=1,
                memories=1,
            )
            # Supply init fuel before instantiation so any Wasm `start` section is bounded.
            self._store.set_fuel(max_init_fuel)
            try:
                instance = wt.Instance(self._store, self._module, [])
            except (wt.Trap, wt.WasmtimeError) as exc:
                if _is_out_of_fuel(wt, exc):
                    raise ValueError("Wasm module start function exhausted init fuel") from None
                raise ValueError(f"failed to instantiate Wasm module: {exc}") from None

            exports = instance.exports(self._store)
            memory = exports.get("memory")
            if not isinstance(memory, wt.Memory):
                raise ValueError("Wasm controller must export linear memory 'memory'")

            fn_buf_ptr = _check_export_func(wt, self._store, exports, "rrfs_buf_ptr", n_params=0, n_results=1)
            fn_init = _check_export_func(wt, self._store, exports, "rrfs_init", n_params=1, n_results=1)
            fn_on_obs = _check_export_func(wt, self._store, exports, "rrfs_on_obs", n_params=1, n_results=1)

            try:
                buf_ptr = fn_buf_ptr(self._store)
            except (wt.Trap, wt.WasmtimeError) as exc:
                if _is_out_of_fuel(wt, exc):
                    raise ValueError("Wasm rrfs_buf_ptr exhausted init fuel") from None
                raise ValueError(f"Wasm rrfs_buf_ptr trapped: {exc}") from None

            mem_len = memory.data_len(self._store)
            if type(buf_ptr) is not int or buf_ptr < 0 or buf_ptr + RRFS_WASM_BUF_MIN_BYTES > mem_len:
                raise ValueError(
                    f"Wasm rrfs_buf_ptr ({buf_ptr}) must provide at least {RRFS_WASM_BUF_MIN_BYTES} bytes "
                    f"within linear memory ({mem_len} bytes)"
                )

            self._memory = memory
            self._buf_ptr = buf_ptr
            self._fn_init = fn_init
            self._fn_on_obs = fn_on_obs
        except BaseException:
            self.close()
            raise

    @property
    def buf_ptr(self) -> int:
        return self._buf_ptr

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        for attr in ("_store", "_module", "_engine"):
            obj = getattr(self, attr, None)
            setattr(self, attr, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass

    def _write_buf(self, data: bytes) -> None:
        n = len(data)
        mem_len = self._memory.data_len(self._store)
        if self._buf_ptr + n > mem_len:
            raise WasmTrapError("Wasm scratch buffer out of linear memory bounds")
        if n > 0:
            base = ctypes.addressof(self._memory.data_ptr(self._store).contents)
            ctypes.memmove(base + self._buf_ptr, data, n)

    def _read_decision(self, ret_len: int, *, elapsed_us: float) -> control.Decision:
        if type(ret_len) is not int or ret_len > RRFS_WASM_BUF_MIN_BYTES:
            raise WasmTrapError(
                f"Wasm returned decision length {ret_len} exceeding {RRFS_WASM_BUF_MIN_BYTES}-byte buffer",
                elapsed_us=elapsed_us,
            )
        mem_len = self._memory.data_len(self._store)
        end = self._buf_ptr + ret_len
        if end > mem_len:
            raise WasmTrapError(
                f"Wasm decision range [{self._buf_ptr}, {end}) exceeds linear memory ({mem_len} bytes)",
                elapsed_us=elapsed_us,
            )
        base = ctypes.addressof(self._memory.data_ptr(self._store).contents)
        raw = ctypes.string_at(base + self._buf_ptr, ret_len)
        try:
            return unpack_decision(raw)
        except WasmTrapError as exc:
            raise WasmTrapError(str(exc), elapsed_us=elapsed_us) from None

    def call_init(self, hello: control.Hello) -> control.Decision | None:
        """Write Hello into the Wasm scratch buffer and invoke rrfs_init with init fuel.

        Returns an optional initial Decision (ret > 0) or None (ret == 0).
        Raises WasmStoppedError when ret < 0, WasmFuelExhaustedError on fuel exhaustion,
        or WasmTrapError on runtime trap / ABI violation.
        """
        if self._closed:
            raise WasmTrapError("Wasm controller runner is closed")
        body = pack_hello(hello)
        self._write_buf(body)
        self._store.set_fuel(self._max_init_fuel)
        wt = self._wt
        t0 = self._clock()
        try:
            ret = self._fn_init(self._store, len(body))
        except (wt.Trap, wt.WasmtimeError) as exc:
            elapsed_us = max(0.0, (self._clock() - t0) * 1_000_000.0)
            if _is_out_of_fuel(wt, exc):
                raise WasmFuelExhaustedError("Wasm rrfs_init exhausted fuel", elapsed_us=elapsed_us) from None
            raise WasmTrapError(f"Wasm rrfs_init trapped: {exc}", elapsed_us=elapsed_us) from None
        elapsed_us = max(0.0, (self._clock() - t0) * 1_000_000.0)
        if type(ret) is not int:
            raise WasmTrapError("Wasm rrfs_init returned non-integer", elapsed_us=elapsed_us)
        if ret < 0:
            raise WasmStoppedError("Wasm rrfs_init requested abort", elapsed_us=elapsed_us)
        if ret == 0:
            return None
        return self._read_decision(ret, elapsed_us=elapsed_us)

    def call_on_obs(self, obs: control.Obs) -> tuple[control.Decision | None, bool, float]:
        """Write Obs into the Wasm scratch buffer and invoke rrfs_on_obs with per-slot fuel.

        Returns (decision_or_none, stop_requested, elapsed_us).
        Raises WasmFuelExhaustedError on fuel exhaustion or WasmTrapError on runtime trap / ABI error.
        """
        if self._closed:
            raise WasmTrapError("Wasm controller runner is closed")
        t0 = self._clock()
        body = pack_obs(obs)
        if len(body) > RRFS_WASM_BUF_MIN_BYTES:
            raise WasmTrapError(
                "encoded Obs exceeds Wasm scratch buffer",
                elapsed_us=max(0.0, (self._clock() - t0) * 1_000_000.0),
            )
        try:
            self._write_buf(body)
        except WasmTrapError as exc:
            raise WasmTrapError(str(exc), elapsed_us=max(0.0, (self._clock() - t0) * 1_000_000.0)) from None
        self._store.set_fuel(self._max_fuel_per_slot)
        wt = self._wt
        try:
            ret = self._fn_on_obs(self._store, len(body))
        except (wt.Trap, wt.WasmtimeError) as exc:
            elapsed_us = max(0.0, (self._clock() - t0) * 1_000_000.0)
            if _is_out_of_fuel(wt, exc):
                raise WasmFuelExhaustedError("Wasm rrfs_on_obs exhausted fuel", elapsed_us=elapsed_us) from None
            raise WasmTrapError(f"Wasm rrfs_on_obs trapped: {exc}", elapsed_us=elapsed_us) from None
        if type(ret) is not int:
            elapsed_us = max(0.0, (self._clock() - t0) * 1_000_000.0)
            raise WasmTrapError("Wasm rrfs_on_obs returned non-integer", elapsed_us=elapsed_us)
        if ret < 0:
            elapsed_us = max(0.0, (self._clock() - t0) * 1_000_000.0)
            return None, True, elapsed_us
        if ret == 0:
            elapsed_us = max(0.0, (self._clock() - t0) * 1_000_000.0)
            return None, False, elapsed_us
        decision = self._read_decision(ret, elapsed_us=max(0.0, (self._clock() - t0) * 1_000_000.0))
        elapsed_us = max(0.0, (self._clock() - t0) * 1_000_000.0)
        return decision, False, elapsed_us


__all__ = [
    "RRFS_WASM_BUF_MIN_BYTES",
    "WasmControllerRunner",
    "WasmExecutionError",
    "WasmFuelExhaustedError",
    "WasmStoppedError",
    "WasmTrapError",
    "pack_hello",
    "pack_obs",
    "unpack_decision",
]
