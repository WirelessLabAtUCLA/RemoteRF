"""Short-lived, resource-limited subprocess compiler for untrusted Wasm modules.

Invoked via ``python -s -m remoterf_device_core.adapters.pluto_fastslot.wasm_compile``
with raw Wasm bytes on stdin; applies OS resource limits before importing ``wasmtime``,
compiles with the shared hardened engine configuration, and writes
``wasmtime.Module.serialize()`` bytes to stdout.
"""
from __future__ import annotations

import resource
import signal
import sys

from remoterf_device_core.integrations._process_worker import _set_pdeathsig

from .validator import (
    MAX_WASM_RAW_BYTES,
    WASM_COMPILE_CPU_LIMIT_S,
    WASM_COMPILE_DATA_LIMIT_BYTES,
    WASM_COMPILE_MAX_OUTPUT_BYTES,
)
from .wasm_runtime import _configure_engine


def _apply_rlimit(res_id: int, limit: int) -> None:
    soft, hard = resource.getrlimit(res_id)
    new_hard = limit if hard == resource.RLIM_INFINITY else min(hard, limit)
    new_soft = min(limit, new_hard)
    resource.setrlimit(res_id, (new_soft, new_hard))


def _set_compile_rlimits() -> None:
    if hasattr(signal, "SIGXCPU"):
        signal.signal(signal.SIGXCPU, signal.SIG_DFL)
    if hasattr(resource, "RLIMIT_CORE"):
        _apply_rlimit(resource.RLIMIT_CORE, 0)
    if hasattr(resource, "RLIMIT_CPU"):
        _apply_rlimit(resource.RLIMIT_CPU, int(WASM_COMPILE_CPU_LIMIT_S))
    if sys.platform == "linux" and hasattr(resource, "RLIMIT_DATA"):
        _apply_rlimit(resource.RLIMIT_DATA, int(WASM_COMPILE_DATA_LIMIT_BYTES))


def _write_err(message: str) -> None:
    cleaned = " ".join(str(message or "compile error").split())[:240]
    try:
        sys.stderr.write(cleaned + "\n")
        sys.stderr.flush()
    except OSError:
        pass


def main() -> int:
    try:
        _set_pdeathsig(signal.SIGKILL)
    except OSError:
        pass

    try:
        raw = sys.stdin.buffer.read(MAX_WASM_RAW_BYTES + 1)
    except OSError as exc:
        _write_err(f"failed to read wasm input: {exc}")
        return 2
    if not raw or len(raw) > MAX_WASM_RAW_BYTES:
        _write_err(f"wasm input size {len(raw)} outside 1..{MAX_WASM_RAW_BYTES} bytes")
        return 2

    try:
        _set_compile_rlimits()
    except (OSError, ValueError) as exc:
        _write_err(f"failed to set compile resource limits: {exc}")
        return 2

    try:
        import wasmtime as wt
    except ImportError as exc:
        _write_err(f"wasmtime unavailable: {exc}")
        return 3

    engine = None
    module = None
    try:
        cfg = _configure_engine(wt)
        engine = wt.Engine(cfg)
        module = wt.Module(engine, raw)
        compiled = bytes(module.serialize())
    except Exception as exc:
        _write_err(f"compile failed: {exc}")
        return 1
    finally:
        for obj in (module, engine):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass

    if not compiled or len(compiled) > WASM_COMPILE_MAX_OUTPUT_BYTES:
        _write_err(
            f"compiled output size {len(compiled)} outside 1..{WASM_COMPILE_MAX_OUTPUT_BYTES} bytes"
        )
        return 1

    try:
        sys.stdout.buffer.write(compiled)
        sys.stdout.buffer.flush()
    except OSError as exc:
        _write_err(f"failed to write compiled output: {exc}")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
