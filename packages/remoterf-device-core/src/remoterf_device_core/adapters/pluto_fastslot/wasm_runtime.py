"""Pure-compute WebAssembly (Wasm) sandbox for pluto_fastslot closed_loop controllers.

Implements the RRFS-WASM v1 binary ABI over a hardened wasmtime instance:
- Zero imports allowed (no WASI, no filesystem, no network, no clock, no host calls)
- Structural pre-check before compilation (max functions, locals, body bytes, type params/results)
- Isolated, resource-limited child-process compilation with pure-compute proposal subset only
- Per-call deterministic fuel budgets (init fuel + per-slot fuel)
- Per-call wall-clock epoch interruption (init budget + per-slot budget)
- Hard linear-memory cap via Store.set_limits (1..16 MiB)
- Shared binary wire layouts with control.py (Hello, Obs, Decision minus UDP counter)

wasmtime is imported lazily so remoterf-device-core works without wasmtime installed
for slotted and UDP closed_loop runs.
"""
from __future__ import annotations

import ctypes
import math
import os
from pathlib import Path
import signal
import struct
import subprocess
import sys
import threading
import time

from remoterf_device_core.integrations.payload import IntegrationError

from . import control
from .validator import (
    DEFAULT_WASM_FUEL_PER_SLOT,
    DEFAULT_WASM_INIT_FUEL,
    DEFAULT_WASM_MEMORY_MIB,
    MAX_WASM_FUEL_PER_SLOT,
    MAX_WASM_FUNC_BODY_BYTES,
    MAX_WASM_FUNCTIONS,
    MAX_WASM_INIT_FUEL,
    MAX_WASM_LOCALS_PER_FUNC,
    MAX_WASM_MEMORY_MIB,
    MAX_WASM_PARAMS_PER_TYPE,
    MAX_WASM_RAW_BYTES,
    MAX_WASM_RESULTS_PER_TYPE,
    MIN_WASM_FUEL_PER_SLOT,
    MIN_WASM_INIT_FUEL,
    MIN_WASM_MEMORY_MIB,
    WASM_COMPILE_MAX_OUTPUT_BYTES,
    WASM_COMPILE_WALL_TIMEOUT_S,
    WASM_MAGIC_HEADER,
)


RRFS_WASM_BUF_MIN_BYTES = 512

WASM_EPOCH_TICK_S = 0.001
WASM_INIT_WALL_S = 1.0
MIN_WASM_SLOT_WALL_S = 0.005
MAX_WASM_SLOT_WALL_S = 0.100
DEFAULT_WASM_SLOT_WALL_S = 0.050

_COMPILE_MODULE = "remoterf_device_core.adapters.pluto_fastslot.wasm_compile"

_HELLO_STRUCT = control._HELLO_STRUCT  # <IBBBQ (15 bytes)
_OBS_BASE_STRUCT = control._OBS_BASE_STRUCT  # <IQBBBffB (24 bytes)
_OBS_RX_STRUCT = control._OBS_RX_STRUCT  # <BBHBB (6 bytes)
# Same fields as control.Decision minus the UDP replay counter (13 bytes + payload[plen]).
_WASM_DECISION_STRUCT = struct.Struct("<IBBBBBBHB")

# Canonical WebAssembly core binary section ordering (bulk-memory datacount 12 precedes code 10).
_SECTION_ORDER = {
    1: 1,   # type
    2: 2,   # import
    3: 3,   # function
    4: 4,   # table
    5: 5,   # memory
    6: 6,   # global
    7: 7,   # export
    8: 8,   # start
    9: 9,   # element
    12: 10, # data count
    10: 11, # code
    11: 12, # data
}

# Allowed single-byte valtypes for MVP + SIMD + reference types (no GC/typed-funcref).
_VALID_VALTYPES = frozenset({
    0x7F,  # i32
    0x7E,  # i64
    0x7D,  # f32
    0x7C,  # f64
    0x7B,  # v128
    0x70,  # funcref
    0x6F,  # externref
})

_REQUIRED_CONFIG_FLAGS: tuple[tuple[str, bool], ...] = (
    ("consume_fuel", True),
    ("epoch_interruption", True),
    ("parallel_compilation", False),
    ("wasm_simd", True),
    ("wasm_bulk_memory", True),
    ("wasm_multi_value", False),
    ("wasm_reference_types", True),
    ("wasm_threads", False),
    ("wasm_multi_memory", False),
    ("wasm_memory64", False),
    ("wasm_component_model", False),
)

_DISABLE_PROPOSAL_FLAGS: tuple[str, ...] = (
    "wasm_gc",
    "gc_support",
    "wasm_function_references",
    "wasm_exceptions",
    "wasm_stack_switching",
    "wasm_tail_call",
    "wasm_relaxed_simd",
    "wasm_custom_page_sizes",
    "wasm_wide_arithmetic",
)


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


class WasmTimeoutError(WasmExecutionError):
    """Raised when a Wasm callback exceeds its wall-clock epoch deadline."""

    end_reason = "wasm_timeout"


class WasmTrapError(WasmExecutionError):
    """Raised when a Wasm callback traps or violates the RRFS-WASM v1 ABI."""

    end_reason = "wasm_trap"


def slot_wall_budget_s(slot_period_us: int | float) -> float:
    """Derive a per-slot Wasm wall-clock budget from slot_period_us (clamped to 5..100 ms)."""
    period_s = float(slot_period_us) / 1_000_000.0
    return min(MAX_WASM_SLOT_WALL_S, max(MIN_WASM_SLOT_WALL_S, period_s))


def _import_wasmtime():
    try:
        import wasmtime
    except ImportError:
        raise IntegrationError(
            "wasm_unavailable",
            "wasmtime is not installed in the worker environment",
        ) from None
    return wasmtime


def _set_config_flag(cfg, name: str, value) -> None:
    """Set a writable property on wasmtime.Config; raise if unknown or non-property."""
    attr = getattr(type(cfg), name, None)
    if not isinstance(attr, property) or attr.fset is None:
        raise AttributeError(f"wasmtime.Config has no writable property {name!r}")
    setattr(cfg, name, value)


def _configure_engine(wt):
    """Build a hardened wasmtime.Config for pure-compute single-threaded compilation."""
    cfg = wt.Config()
    for name, value in _REQUIRED_CONFIG_FLAGS:
        _set_config_flag(cfg, name, value)
    for name in _DISABLE_PROPOSAL_FLAGS:
        if hasattr(type(cfg), name):
            _set_config_flag(cfg, name, False)
    return cfg


def _child_compile_env() -> dict[str, str]:
    """Build a minimal environment for the compile child, passing the parent's sys.path explicitly."""
    seen: set[str] = set()
    entries: list[str] = []
    for entry in sys.path:
        if not isinstance(entry, str):
            continue
        if entry:
            resolved = os.path.abspath(entry)
        else:
            try:
                resolved = os.getcwd()
            except OSError:
                continue
        if resolved and resolved not in seen:
            seen.add(resolved)
            entries.append(resolved)
    env = {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONSAFEPATH": "1",
    }
    if entries:
        env["PYTHONPATH"] = os.pathsep.join(entries)
    return env


def _format_compile_stderr(stderr_bytes: bytes | None) -> str:
    if not stderr_bytes:
        return ""
    text = stderr_bytes[:2048].decode("utf-8", errors="replace")
    return " ".join(text.split())[:200]


def _compile_wasm_in_child(
    raw: bytes,
    *,
    timeout_s: float = WASM_COMPILE_WALL_TIMEOUT_S,
    max_output_bytes: int = WASM_COMPILE_MAX_OUTPUT_BYTES,
) -> bytes:
    """Compile raw Wasm bytes in a short-lived, resource-limited child process."""
    argv = [
        str(Path(sys.executable).absolute()),
        "-s",
        "-m",
        _COMPILE_MODULE,
    ]
    try:
        proc = subprocess.run(
            argv,
            input=raw,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout_s,
            env=_child_compile_env(),
            cwd="/",
            close_fds=True,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise ValueError(
            f"Wasm module exceeds compile limits: timed out after {timeout_s:g} s"
        ) from None
    except OSError as exc:
        raise ValueError(
            f"Wasm module exceeds compile limits: compiler process failed to start ({exc})"
        ) from None

    if proc.returncode != 0:
        detail = _format_compile_stderr(proc.stderr)
        if proc.returncode < 0:
            signum = -proc.returncode
            try:
                sig_name = signal.Signals(signum).name
            except ValueError:
                sig_name = f"SIG{signum}"
            msg = f"compiler terminated by {sig_name}"
            if detail:
                msg = f"{msg}: {detail}"
            raise ValueError(f"Wasm module exceeds compile limits: {msg}")
        msg = detail or f"compiler exited with status {proc.returncode}"
        raise ValueError(f"Wasm module exceeds compile limits: {msg}")

    compiled = proc.stdout
    if not compiled:
        raise ValueError("Wasm module exceeds compile limits: compiler produced empty output")
    if len(compiled) > max_output_bytes:
        raise ValueError(
            f"Wasm module exceeds compile limits: compiled output {len(compiled)} bytes exceeds cap {max_output_bytes}"
        )
    return compiled


def _read_u32(buf: bytes, pos: int, end: int) -> tuple[int, int]:
    """Decode an unsigned 32-bit LEB128 integer within buf[pos:end]."""
    result = 0
    shift = 0
    for idx in range(5):
        if pos >= end:
            raise ValueError("truncated Wasm LEB128 integer")
        byte = buf[pos]
        pos += 1
        if idx == 4 and byte >= 0x10:
            raise ValueError("malformed Wasm u32 LEB128 integer")
        result |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return result, pos
        shift += 7
    raise ValueError("malformed Wasm u32 LEB128 integer")


def validate_wasm_structure(raw: bytes) -> None:
    """Pre-check Wasm binary structure and compile-cost caps before calling wasmtime.Module.

    Enforces MAX_WASM_FUNCTIONS, MAX_WASM_LOCALS_PER_FUNC (params + declared locals),
    MAX_WASM_FUNC_BODY_BYTES, MAX_WASM_PARAMS_PER_TYPE, and MAX_WASM_RESULTS_PER_TYPE,
    and rejects malformed sections or declared imports with ValueError.
    """
    n = len(raw)
    if n < len(WASM_MAGIC_HEADER) or raw[: len(WASM_MAGIC_HEADER)] != WASM_MAGIC_HEADER:
        raise ValueError("wasm module must begin with WebAssembly v1 magic header")

    pos = len(WASM_MAGIC_HEADER)
    last_order = 0
    type_param_counts: list[int] = []
    func_type_indices: list[int] = []
    has_code_section = False

    while pos < n:
        sid = raw[pos]
        pos += 1
        if sid != 0:
            order = _SECTION_ORDER.get(sid)
            if order is None:
                raise ValueError(f"unsupported or unknown Wasm section id {sid}")
            if order <= last_order:
                raise ValueError(f"out-of-order or duplicate Wasm section id {sid}")
            last_order = order

        sec_len, pos = _read_u32(raw, pos, n)
        sec_end = pos + sec_len
        if sec_end > n:
            raise ValueError(f"truncated Wasm section id {sid}")

        if sid == 1:  # Type section
            type_count, p = _read_u32(raw, pos, sec_end)
            if type_count > (sec_end - p) // 3:
                raise ValueError("malformed Wasm type section count")
            for _ in range(type_count):
                if p >= sec_end:
                    raise ValueError("truncated Wasm type section")
                form = raw[p]
                p += 1
                if form != 0x60:
                    raise ValueError(f"unsupported Wasm type form 0x{form:02x}")
                n_params, p = _read_u32(raw, p, sec_end)
                if n_params > MAX_WASM_PARAMS_PER_TYPE:
                    raise ValueError(
                        f"Wasm function type has {n_params} params (cap {MAX_WASM_PARAMS_PER_TYPE})"
                    )
                if p + n_params > sec_end:
                    raise ValueError("truncated Wasm type parameter list")
                for vt in raw[p : p + n_params]:
                    if vt not in _VALID_VALTYPES:
                        raise ValueError(f"unsupported Wasm parameter valtype 0x{vt:02x}")
                p += n_params
                n_results, p = _read_u32(raw, p, sec_end)
                if n_results > MAX_WASM_RESULTS_PER_TYPE:
                    raise ValueError(
                        f"Wasm function type has {n_results} results (cap {MAX_WASM_RESULTS_PER_TYPE})"
                    )
                if p + n_results > sec_end:
                    raise ValueError("truncated Wasm type result list")
                for vt in raw[p : p + n_results]:
                    if vt not in _VALID_VALTYPES:
                        raise ValueError(f"unsupported Wasm result valtype 0x{vt:02x}")
                p += n_results
                type_param_counts.append(n_params)
            if p != sec_end:
                raise ValueError("trailing bytes in Wasm type section")

        elif sid == 2:  # Import section
            import_count, p = _read_u32(raw, pos, sec_end)
            if import_count > 0:
                raise ValueError(
                    "Wasm controller module must not declare any imports (pure compute only)"
                )
            if p != sec_end:
                raise ValueError("trailing bytes in Wasm import section")

        elif sid == 3:  # Function section
            func_count, p = _read_u32(raw, pos, sec_end)
            if func_count > MAX_WASM_FUNCTIONS:
                raise ValueError(
                    f"Wasm module declares {func_count} functions (cap {MAX_WASM_FUNCTIONS})"
                )
            if func_count > sec_end - p:
                raise ValueError("truncated Wasm function section")
            for _ in range(func_count):
                type_idx, p = _read_u32(raw, p, sec_end)
                if type_idx >= len(type_param_counts):
                    raise ValueError(f"Wasm function references invalid type index {type_idx}")
                func_type_indices.append(type_idx)
            if p != sec_end:
                raise ValueError("trailing bytes in Wasm function section")

        elif sid == 10:  # Code section
            has_code_section = True
            code_count, p = _read_u32(raw, pos, sec_end)
            if code_count > MAX_WASM_FUNCTIONS:
                raise ValueError(
                    f"Wasm code section has {code_count} functions (cap {MAX_WASM_FUNCTIONS})"
                )
            if code_count != len(func_type_indices):
                raise ValueError("Wasm code section entry count does not match function section")
            if code_count > sec_end - p:
                raise ValueError("truncated Wasm code section")
            for func_idx in range(code_count):
                body_size, p = _read_u32(raw, p, sec_end)
                if body_size > MAX_WASM_FUNC_BODY_BYTES:
                    raise ValueError(
                        f"Wasm function {func_idx} body size {body_size} exceeds cap {MAX_WASM_FUNC_BODY_BYTES}"
                    )
                body_end = p + body_size
                if body_end > sec_end:
                    raise ValueError(f"truncated Wasm function {func_idx} body")
                local_groups, bp = _read_u32(raw, p, body_end)
                if local_groups > (body_end - bp) // 2:
                    raise ValueError(f"malformed Wasm function {func_idx} local declarations")
                total_locals = type_param_counts[func_type_indices[func_idx]]
                for _ in range(local_groups):
                    decl_count, bp = _read_u32(raw, bp, body_end)
                    if bp >= body_end:
                        raise ValueError(f"truncated Wasm function {func_idx} local declaration")
                    vt = raw[bp]
                    bp += 1
                    if vt not in _VALID_VALTYPES:
                        raise ValueError(f"unsupported Wasm local valtype 0x{vt:02x}")
                    total_locals += decl_count
                    if total_locals > MAX_WASM_LOCALS_PER_FUNC:
                        raise ValueError(
                            f"Wasm function {func_idx} has {total_locals} locals (cap {MAX_WASM_LOCALS_PER_FUNC})"
                        )
                if total_locals > MAX_WASM_LOCALS_PER_FUNC:
                    raise ValueError(
                        f"Wasm function {func_idx} has {total_locals} locals (cap {MAX_WASM_LOCALS_PER_FUNC})"
                    )
                if bp >= body_end:
                    raise ValueError(f"empty Wasm function {func_idx} body")
                p = body_end
            if p != sec_end:
                raise ValueError("trailing bytes in Wasm code section")

        pos = sec_end

    if func_type_indices and not has_code_section:
        raise ValueError("Wasm function section present without code section")


def _is_out_of_fuel(wt, exc: BaseException) -> bool:
    trap_code = getattr(exc, "trap_code", None)
    if trap_code is not None:
        oof_code = getattr(getattr(wt, "TrapCode", None), "OUT_OF_FUEL", None)
        return oof_code is not None and trap_code == oof_code
    msg = str(getattr(exc, "message", "") or exc).lower()
    return "out of fuel" in msg or "all fuel consumed" in msg


def _is_interrupted(wt, exc: BaseException) -> bool:
    trap_code = getattr(exc, "trap_code", None)
    if trap_code is not None:
        int_code = getattr(getattr(wt, "TrapCode", None), "INTERRUPT", None)
        return int_code is not None and trap_code == int_code
    msg = str(getattr(exc, "message", "") or exc).lower()
    return "epoch deadline" in msg or "wasm trap: interrupt" in msg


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
        max_slot_wall_s: float = DEFAULT_WASM_SLOT_WALL_S,
        max_init_wall_s: float = WASM_INIT_WALL_S,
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
        if type(max_slot_wall_s) not in (int, float) or not math.isfinite(max_slot_wall_s) or max_slot_wall_s <= 0:
            raise ValueError("max_slot_wall_s must be a positive finite number")
        if type(max_init_wall_s) not in (int, float) or not math.isfinite(max_init_wall_s) or max_init_wall_s <= 0:
            raise ValueError("max_init_wall_s must be a positive finite number")

        wt = _import_wasmtime()
        validate_wasm_structure(raw)

        self._wt = wt
        self._clock = clock
        self._max_memory_mib = max_memory_mib
        self._max_fuel_per_slot = max_fuel_per_slot
        self._max_init_fuel = max_init_fuel
        self._max_slot_wall_s = float(max_slot_wall_s)
        self._max_init_wall_s = float(max_init_wall_s)
        self._epoch_tick_s = WASM_EPOCH_TICK_S
        self._ticker_active = threading.Event()
        self._ticker_stop = threading.Event()
        self._ticker_thread: threading.Thread | None = None
        self._engine = None
        self._module = None
        self._store = None
        self._closed = False

        try:
            compiled = _compile_wasm_in_child(raw)
            cfg = _configure_engine(wt)
            self._engine = wt.Engine(cfg)
            try:
                self._module = wt.Module.deserialize(self._engine, compiled)
            except (wt.WasmtimeError, ValueError) as exc:
                raise ValueError(
                    f"Wasm module exceeds compile limits: invalid compiled output ({exc})"
                ) from None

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

            self._ticker_thread = threading.Thread(
                target=self._epoch_ticker_loop,
                name="rrfs-wasm-epoch",
                daemon=True,
            )
            self._ticker_thread.start()

            # Supply init fuel and wall deadline before instantiation so any Wasm `start` section is bounded.
            self._store.set_fuel(max_init_fuel)
            try:
                instance = self._run_with_deadline(
                    self._max_init_wall_s, wt.Instance, self._store, self._module, []
                )
            except (wt.Trap, wt.WasmtimeError) as exc:
                if _is_out_of_fuel(wt, exc):
                    raise ValueError("Wasm module start function exhausted init fuel") from None
                if _is_interrupted(wt, exc):
                    raise ValueError("Wasm module start function exceeded init wall budget") from None
                raise ValueError(f"failed to instantiate Wasm module: {exc}") from None

            exports = instance.exports(self._store)
            memory = exports.get("memory")
            if not isinstance(memory, wt.Memory):
                raise ValueError("Wasm controller must export linear memory 'memory'")

            fn_buf_ptr = _check_export_func(wt, self._store, exports, "rrfs_buf_ptr", n_params=0, n_results=1)
            fn_init = _check_export_func(wt, self._store, exports, "rrfs_init", n_params=1, n_results=1)
            fn_on_obs = _check_export_func(wt, self._store, exports, "rrfs_on_obs", n_params=1, n_results=1)

            try:
                buf_ptr = self._run_with_deadline(self._max_init_wall_s, fn_buf_ptr, self._store)
            except (wt.Trap, wt.WasmtimeError) as exc:
                if _is_out_of_fuel(wt, exc):
                    raise ValueError("Wasm rrfs_buf_ptr exhausted init fuel") from None
                if _is_interrupted(wt, exc):
                    raise ValueError("Wasm rrfs_buf_ptr exceeded init wall budget") from None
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

    def _epoch_ticker_loop(self) -> None:
        tick_s = self._epoch_tick_s
        active = self._ticker_active
        stop = self._ticker_stop
        engine = self._engine
        while not stop.is_set():
            active.wait()
            if stop.is_set():
                break
            while active.is_set() and not stop.is_set():
                if stop.wait(tick_s):
                    return
                if active.is_set() and not stop.is_set():
                    engine.increment_epoch()

    def _deadline_ticks(self, budget_s: float) -> int:
        # +1 ensures a full budget_s elapses even if a ticker wakeup lands right after call entry.
        return max(2, math.ceil(budget_s / self._epoch_tick_s) + 1)

    def _run_with_deadline(self, budget_s: float, fn, *args):
        self._store.set_epoch_deadline(self._deadline_ticks(budget_s))
        self._ticker_active.set()
        try:
            return fn(*args)
        finally:
            self._ticker_active.clear()

    @property
    def buf_ptr(self) -> int:
        return self._buf_ptr

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._ticker_stop.set()
        self._ticker_active.set()
        ticker = self._ticker_thread
        self._ticker_thread = None
        if ticker is not None and ticker.is_alive():
            ticker.join(timeout=2.0)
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
        """Write Hello into the Wasm scratch buffer and invoke rrfs_init with init fuel and wall budget.

        Returns an optional initial Decision (ret > 0) or None (ret == 0).
        Raises WasmStoppedError when ret < 0, WasmFuelExhaustedError on fuel exhaustion,
        WasmTimeoutError on epoch deadline, or WasmTrapError on runtime trap / ABI violation.
        """
        if self._closed:
            raise WasmTrapError("Wasm controller runner is closed")
        body = pack_hello(hello)
        self._write_buf(body)
        self._store.set_fuel(self._max_init_fuel)
        wt = self._wt
        t0 = self._clock()
        try:
            ret = self._run_with_deadline(self._max_init_wall_s, self._fn_init, self._store, len(body))
        except (wt.Trap, wt.WasmtimeError) as exc:
            elapsed_us = max(0.0, (self._clock() - t0) * 1_000_000.0)
            if _is_out_of_fuel(wt, exc):
                raise WasmFuelExhaustedError("Wasm rrfs_init exhausted fuel", elapsed_us=elapsed_us) from None
            if _is_interrupted(wt, exc):
                raise WasmTimeoutError("Wasm rrfs_init exceeded wall-clock budget", elapsed_us=elapsed_us) from None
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
        """Write Obs into the Wasm scratch buffer and invoke rrfs_on_obs with per-slot fuel and wall budget.

        Returns (decision_or_none, stop_requested, elapsed_us).
        Raises WasmFuelExhaustedError on fuel exhaustion, WasmTimeoutError on epoch deadline,
        or WasmTrapError on runtime trap / ABI error.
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
            ret = self._run_with_deadline(self._max_slot_wall_s, self._fn_on_obs, self._store, len(body))
        except (wt.Trap, wt.WasmtimeError) as exc:
            elapsed_us = max(0.0, (self._clock() - t0) * 1_000_000.0)
            if _is_out_of_fuel(wt, exc):
                raise WasmFuelExhaustedError("Wasm rrfs_on_obs exhausted fuel", elapsed_us=elapsed_us) from None
            if _is_interrupted(wt, exc):
                raise WasmTimeoutError("Wasm rrfs_on_obs exceeded wall-clock budget", elapsed_us=elapsed_us) from None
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
    "DEFAULT_WASM_SLOT_WALL_S",
    "MAX_WASM_SLOT_WALL_S",
    "MIN_WASM_SLOT_WALL_S",
    "RRFS_WASM_BUF_MIN_BYTES",
    "WASM_EPOCH_TICK_S",
    "WASM_INIT_WALL_S",
    "WasmControllerRunner",
    "WasmExecutionError",
    "WasmFuelExhaustedError",
    "WasmStoppedError",
    "WasmTimeoutError",
    "WasmTrapError",
    "pack_hello",
    "pack_obs",
    "slot_wall_budget_s",
    "unpack_decision",
    "validate_wasm_structure",
]
