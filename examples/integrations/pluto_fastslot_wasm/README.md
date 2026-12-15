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
  -Wl,--export=memory \
  -o controller.wasm example_controller.c
```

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
