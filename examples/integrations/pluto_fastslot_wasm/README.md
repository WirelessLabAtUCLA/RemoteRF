# Sandboxed WebAssembly Closed-Loop Controller (`org.remoterf.pluto_fastslot`)

This example shows how to compile a zero-import C99 closed-loop MAC controller to
WebAssembly (`RRFS-WASM v1` ABI) and run it directly inside the supervised Pluto
sidecar worker with sub-millisecond per-slot reaction time and no lab SSH access.

## Build (`clang --target=wasm32`)

Requires LLVM/Clang with `wasm-ld` (for example `brew install llvm lld` on macOS
or `apt install clang lld` on Debian/Ubuntu):

```bash
clang --target=wasm32 -O3 -nostdlib -Wl,--no-entry \
  -Wl,--export=rrfs_buf_ptr \
  -Wl,--export=rrfs_init \
  -Wl,--export=rrfs_on_obs \
  -o controller.wasm example_controller.c
```

`wasm-ld` exports linear memory as `"memory"` by default (do not pass
`-Wl,--export=memory`).

## Operator opt-in and sandbox limits

`wasm_enabled` is a separate, reduced-trust operator opt-in under
`adapter_options["org.remoterf.pluto_fastslot"]` that is independent of
`integrations.json` `user_code`. Keep the sidecar admin-only (`+SIDECAR`,
default-deny) on student-facing labs.

Every uploaded module is bounded by:

- **Payload size:** `<= 112 KiB` ASCII base64 (`<= 256 KiB` raw/decompressed).
- **Structural pre-check (before compilation):** `<= 256` functions, `<= 128`
  locals per function (params + declared locals), `<= 24 KiB` body bytes per
  function, `<= 32` params per function type, and `<= 1` result per function
  type.
- **Compile child process & settings:** compilation runs in a short-lived,
  resource-limited Python child process (`remoterf_device_core.adapters.pluto_fastslot.wasm_compile`)
  with closed fds, piped stdio only, minimal environment (preserving
  `OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS`, `MKL_NUM_THREADS=1`),
  `RLIMIT_CORE=0`, `RLIMIT_CPU=3 s`, Linux `RLIMIT_DATA=256 MiB`, a `5 s` wall
  timeout, and a `16 MiB` cap on serialized output; the worker loads the
  compiled artifact with `wasmtime.Module.deserialize` on an identically
  configured `Engine`. Compilation is single-threaded
  (`parallel_compilation=False`) with the pure-compute proposal subset only
  (MVP, SIMD, bulk memory, reference types; multi-value, GC, exceptions,
  threads, tail calls, stack switching, relaxed SIMD, custom page sizes, wide
  arithmetic, multi-memory, memory64, and component model disabled) and zero
  host imports.
- **Runtime caps:** linear memory capped at `wasm_max_memory_mib` (`1..16 MiB`,
  default `4 MiB`), deterministic fuel (`wasm_max_init_fuel` and
  `wasm_max_fuel_per_slot`), and epoch-interruption per-call wall-clock budgets
  (`1 s` for instantiation/`rrfs_buf_ptr`/`rrfs_init`; per-slot budget for
  `rrfs_on_obs` derived from `slot_period_us`, clamped to `5..100 ms`).

Failures before `rrfs_init` — compile limits, module instantiation (`start`
section), or `rrfs_buf_ptr` (including fuel or wall-budget exhaustion and traps
there) — reject the run with an error before any RF access (`PlutoFastslot.run()`
raises `IntegrationError("run_failed")`) and produce no `end_reason` or CSV.
The Wasm run end reasons (`completed`, `wasm_stopped`, `wasm_trap`,
`wasm_fuel_exhausted`, and `wasm_timeout`) apply once `rrfs_init` starts
(`rrfs_init` and `rrfs_on_obs` only): any trap, fuel exhaustion, or wall-budget
timeout there immediately mutes TX (`-89.75 dB`) and runs `quiet_radio`.

## Late-slot and late-TX skipping (`late_skip`)

CSV rows with `action="idle"` and `reason="late_skip"` (summed in
`late_skipped`) occur in two cases:

1. **Skip-ahead:** the slot started more than one full `slot_period_us` late.
   The worker skips ahead to the current slot index (`overrun=1`, no `OBS` sent,
   `obs_sent_us` and `wasm_us` empty) and drops queued decisions for skipped
   slots.
2. **Late-TX guard:** a scheduled TX burst would end past `85%` of
   `slot_period_us` (the validator budgets `70%` for
   `tx_offset_us + slot_samples / sample_rate`; the runtime guard adds `15%`
   scheduling slack). The slot executes as `idle` / `late_skip` without calling
   `radio.tx()`, delivers `OBS` with reason `late_skip` (`obs_sent_us` and
   `wasm_us` populated, `call_us` empty), and usually has `overrun=0`. Check
   `tx_offset_us`, `slot_samples`, and retune/frame-build time if this triggers.

## Run from Python

```python
import os
from remoterf.drivers.adalm_pluto import adi
from remoterf.integrations import PlutoFastslot, load_wasm_controller

sdr = adi.Pluto(token=os.environ.get("REMOTERF_TOKEN", "Pluto_00@ucla"))
wasm = load_wasm_controller("controller.wasm")

with PlutoFastslot(
    sdr,
    "closed_loop",
    channels=[915_000_000, 916_000_000],
    sample_rate=2_000_000,
    slot_samples=4096,
    rx_samples=4096,
    slot_period_us=10_000,
    tx_gain_db=-20.0,
    rx_gain_db=30.0,
    sps=4,
    max_slots=100,
    wasm=wasm,
) as app:
    summary = app.run()
    csv_text = app.fetch_csv(summary)
    print(summary["end_reason"], summary["slots"], summary["wasm_us_p50"], summary["wasm_us_p99"])
```
