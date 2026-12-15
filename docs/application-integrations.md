# Application integrations: experimental contract 0.1

Phase 1c adds a generic remote API, operator configuration and Linux process
supervision to the Phase 1a/1b contract and ownership runtime.
It is a real shared-runtime and schema change that requires UHD regression and
schema-migration review. It adds no OAI dependency or application-specific RPC.
Third parties implement the same public adapter contract in separate packages.

**Existing deployments remain disabled by default.** A fresh deployment with no configuration or retained ownership state loads no
adapters and opens no process supervisor or application ownership journal.
Installing an adapter does not enable it. The server retains eager native UHD
opening. Starts require explicit operator enablement in `integrations.json`; a
caller cannot supply it through RPC. Implementation and deterministic tests are
not deployment approval or hardware qualification.

The current activation scope covers serial-addressed, lab-local plain `usrp`,
lab-local PoE `adalm_pluto`, and configured host-attached PoE `adalm_pluto`
radios. Unconfigured host devices and host-attached USRPs return
`unsupported_host`; USB (non-PoE) Plutos, `adalm_pluto_mimo`, `pluto_phaser`,
`usrp_phaser`, and ambiguous or composite selectors cannot activate
applications. Their existing native routes remain supported. Host-attached
USRP execution remains deferred. The bundled OAI gNB/UE adapter and opt-in user
code (below) are for internal testing only.

## Public API on the existing radio root

All seven methods accept one required `request: dict` and return a plain dictionary.
They use existing Dynamic v2 Invoke transport on the owning `MultiUSRP` or
`adi.Pluto` session; there is no second token-taking root or independent
application reservation. `remoterf.integrations.App` wraps either root directly
(opening a Dynamic v2 session over the owning reservation token for v1 `Pluto`
client objects).

| Method | Request fields | Result |
|---|---|---|
| `integration_list` | Optional `cursor`, `limit` (1–8; default 8) | Contract version, current native `generation`, availability, metadata rows and `next_cursor`. |
| `integration_describe` | `integration_id` | Manifest metadata and coarse availability; no factory path. |
| `integration_start` | `integration_id`, `profile`, `configuration`, `request_key`, `generation` | Asynchronous operation snapshot with `operation_id`. |
| `integration_status` | `operation_id`; optional `action_id` | Cached operation or action snapshot. |
| `integration_stop` | `operation_id` | Cancellation/cleanup snapshot; acknowledgement is not release proof. |
| `integration_call` | `operation_id`, `action`, `parameters`, `request_key` | Asynchronous action snapshot with `action_id`. |
| `integration_fetch` | `operation_id`, `artifact`, `offset`; optional `limit` (1–393216; default 393216) | `operation_id`, `artifact`, `offset`, `size`, `eof` and base64 `data` of at most `limit` raw bytes. |

Unknown fields are rejected. Configuration and parameters are objects. IDs,
profiles, actions and request keys are nonempty strings of at most 128 characters;
generation is a positive integer, not a boolean. Discovery distinguishes
`configured`, `compatible` and `enabled`. A row is enabled only with operator
enablement for this radio, a compatible manifest, supervision and a non-draining
controller; `integration_describe` availability reports the same deployment state. The coarse `application_integrations` session capability
is deliberately conservative; query `integration_list` for current availability.

For an enabled radio, using an existing owning root:

```python
page = radio.integration_list({})
request = {
    "integration_id": "org.remoterf.usrp_probe",
    "profile": "receive",
    "configuration": {"rate": 1_000_000, "frequency": 100_000_000, "gain": 0},
    "request_key": "receive-attempt-1",
    "generation": page["generation"],
}
operation = radio.integration_start(request)
status = radio.integration_status({"operation_id": operation["operation_id"]})
# Poll with a bounded delay/deadline. Call declared actions only after RUNNING.
# Keep the original request for a lost-reply retry; do not mint a second key.

# Fetch an artifact the adapter named in an action result, before stopping.
data, offset = bytearray(), 0
while True:
    chunk = radio.integration_fetch({"operation_id": operation["operation_id"],
                                     "artifact": "grid-0001.bin", "offset": offset})
    raw = base64.b64decode(chunk["data"])
    data += raw
    offset += len(raw)
    if chunk["eof"]:
        break
radio.integration_stop({"operation_id": operation["operation_id"]})
```

The client helper `remoterf.integrations` wraps the same calls:

```python
from remoterf.integrations import App, OaiGnb

app = App(radio, "org.remoterf.usrp_probe", "receive", rate=1_000_000)
app.frequency = 100_000_000          # configuration, settable until start
with app:                            # start(), waits for RUNNING; stop() on exit
    print(app.health())              # declared actions are methods
    raw = app.fetch("grid-0001.bin")  # 384 KiB chunks until eof
```

`call(action, **params)` (or `app.<action>(...)`) waits for the action and
returns its result. A result `"artifact": {"name", "dtype", "shape"}` is fetched
and returned as a NumPy array; `{"name", "format": "bytes"|"pcap"|"json"}` as bytes
or parsed JSON (returned directly when it is the only key, otherwise in place).
Failures raise `IntegrationError` with `.code`. Request keys are generated once
and reused when an RPC is retried. `OaiGnb(radio)` (`start_cell`/`stop_cell`) and
`OaiUe(radio)` (`attach`/`detach`) use `org.remoterf.oai` (profiles `gnb` and
`ue`); pass `timeout_s` when the attach can exceed the 120 s default.

Start and action retries with identical inputs attach to their recorded outcome;
changed inputs under the same key fail with `request_conflict`. Operations are
bound to the exact session/generation/physical radio. Knowing an operation ID
never grants authority. Every remote call checks the current reservation/root.
A completed handoff reports `native_generation`; released status also includes
bounded refreshed `native_capabilities`, or `native_capabilities_truncated`.
Refresh discovery before a new start after native reacquisition. Retry outcomes
are retained until their owning session ends, so capacity exhaustion is explicit.

Integration refusals use the existing protocol-error envelope with a safe
`details.integration_code`, such as `integration_disabled`,
`unsupported_device`, `unsupported_host`, `device_busy`, `stale_owner`,
`request_conflict`, `overloaded` or `recovery_required`. Existing native errors
keep their established behavior. Status never invokes adapter hooks or reads
process logs; action execution and status refresh run on bounded workers.
`RUNNING` and cached `ready` describe the last completed lifecycle/status check,
not a continuous heartbeat. An adapter can mark a long-lived process
`required_while_running=True`; its exit, including exit zero, independently
reports `process_exited` and starts serialized cleanup without a follow-up RPC.
Status remains cached: the supervisor records exits asynchronously and the
runtime watcher reads only a nonblocking failure signal. The receive-only probe
opts in. Finite jobs default to `False`; their exit alone does not stop the
application or release its hardware lease. The declared `health` action remains
available for adapter-specific checks beyond process liveness.

## Third-party adapter package

The public interface lives in `remoterf_device_core.integrations`. Importing the
contract does not import UHD, NumPy or the device-schema registry. The operator
supplies an explicit manifest path; there is no automatic package scan/import or
client-controlled factory. A manifest example is:

```json
{
  "id": "org.acme.receiver",
  "version": "1.0.0",
  "contract_version": "0.1",
  "factory": "acme_receiver:create_adapter",
  "device_types": ["usrp"],
  "profiles": ["receive"],
  "actions": ["health"]
}
```

Ship this metadata as package data in an independently installed distribution.
Discovery reads it without executing the adapter. Contract `0.1` matches exactly.
IDs must be namespaced; profile/action/device-type names follow the manifest's
identifier rules. Duplicate IDs, unsupported contracts/profiles/actions and
malformed metadata fail with typed errors. Adding or upgrading an adapter alone
does not modify stock USRP manifests, transport dispatch or client generation.

`create_adapter(context)` returns an object implementing these synchronous hooks:

| Hook | Responsibility |
|---|---|
| `validate(profile, configuration)` | Return normalized plain data without acquiring resources. |
| `start(profile, configuration)` | Return only after useful readiness, or raise. Observe cancellation. |
| `status()` | Return a bounded, sanitized plain-data status object. |
| `call(action, parameters)` | Perform a declared action and return bounded plain data. |
| `stop()` | Release resources idempotently, including after partial startup. |

Construction must be side-effect free. Frozen `Context` supplies `device_id`,
`device_type`, `generation`, an owned `work_dir`, cancellation event, trusted
`selector` (`{"serial": "..."}` for USRP, `{"serial": "<hex>", "uri": "ip:<ip>"}`
for PoE Pluto), optional read-only `device_limits` (frozen parsed Pluto lockouts
from `devices.yml`, or `None` for USRPs and devices with no lockouts; never
settable from remote requests), read-only `adapter_options` (frozen per-adapter
mapping from operator `integrations.json`, `{}` when absent), and owner-bound `processes`. It contains no
reservation token or native radio object. Never take another device selector,
executable, arbitrary environment or file path from an unvalidated remote input.

Use `context.processes.launch(argv, env=..., cwd=context.work_dir)` with an
absolute executable and explicit environment. Use its `snapshot`, `log_tail`
and `stop` services for owned children. Raw logs are local trusted data; redact
secrets and expose only bounded summaries through the adapter. The runtime also
attempts supervised cleanup if adapter stop raises. Only the runtime verifies
release and returns the hardware lease; an adapter's success flag is not proof.

### Artifacts

Adapters and their processes write flat regular files into
`context.work_dir / "artifacts"`, which exists before `start`. Pass that
directory explicitly as the process `cwd` or output path; `launch` does not
default to it. Publish each file by writing a temporary name and then
`os.replace` to its final name, and never change a published file. Names match
`[A-Za-z0-9][A-Za-z0-9._-]{0,127}`; subdirectories, links, hard links and other
non-regular entries are not fetchable. The framework does not list artifacts:
announce names in an action result, for example `{"artifacts": ["grid-0001.bin"]}`.

`integration_fetch` reads only while the operation is `RUNNING`, with the same
session, generation and authority checks as other calls; it never calls adapter
code. At every stop, expiry, failure or session end the runtime deletes the
artifacts directory **before** the hardware lease is released, so offer a
flush/finalize action and fetch before stopping. After start readiness and after
each action, more than 256 entries, any non-regular entry or more than 256 MiB
fails the operation with `artifact_limit` and cleans it up. This is detection,
not enforcement: a continuously writing process can overshoot until the next
check, so keep the integration state directory on its own filesystem.
Pass `required_while_running=True` only for a worker that must remain alive while
the application runs. Detection does not wait for stdout/stderr EOF, so inherited
pipes held by descendants cannot conceal the worker's exit. Cleanup still proves
the entire owned cgroup empty; the exit signal itself never releases ownership.
A failed process monitor also sets a cached failure and refuses further launches.
It never substitutes for independently verified process/native release.

Adapters are trusted operator-installed Python code. Threads do not contain a
native crash, GIL stall or hung import/hook. Put incompatible native dependencies
and crash-prone application work in supervised processes and keep callbacks
bounded. Do not replace the server's working UHD/native libraries to install an
adapter. External executables/images are outside the adapter package; the
operator installs and reviews them.

The independent [counter sample](../examples/integrations/counter) proves the
package/contract path with `sim_sdr` and no radio. The independently packaged
[receive-only USRP probe](../examples/integrations/usrp_probe/README.md) uses the
same interface, supervised RX, and a `health` action; it never transmits. Neither
package is installed or enabled automatically by the runtime.

## OAI scaffold and user code

`remoteRF_server.adapters.oai` (`org.remoterf.oai`, profiles `gnb` and `ue`);
both **transmit**. Configuration must be `{}`: band, frequency and gains live
only in operator files and environment, read from the server process:

| Profile | Binary | Conf (a `_<SERIAL>` variant overrides per radio) | Arguments |
|---|---|---|---|
| `gnb` | `REMOTERF_OAI_SOFTMODEM` | `REMOTERF_OAI_GNB_CONF` | `REMOTERF_OAI_GNB_ARGS` (default `--continuous-tx`), then `--RUs.[0].sdr_addrs serial=<radio>` |
| `ue` | `REMOTERF_OAI_UESOFTMODEM` | `REMOTERF_OAI_UE_CONF` | `REMOTERF_OAI_UE_ARGS` (required), then `--usrp-args serial=<radio>` |

`REMOTERF_OAI_SHLIBPATH` adds `--loader.shlibpath`. A `gnb` start is ready when
OAI logs `Signaling main thread that RU` (or the `TYPE <CTRL-C>` banner); a
`ue` start returns only once `REMOTERF_OAI_UE_IFNAME` (default `oaitun_ue1`)
has an IPv4 address, and is refused if that interface already exists. Set
`start_timeout_s` and the client's `timeout_s` above the attach time. The
softmodem environment adds `OAI_SHM_DIR=<work_dir>/shm` and
`OAI_PLUGIN_CTRL=<work_dir>/plugin_ctrl.json`. Actions:

| Action | Parameters | Result |
|---|---|---|
| `health` | none | Readiness, profile and (UE) interface address. |
| `link_status` | none | `gnb`: `{"state": "running"}`; `ue`: `{"state": "ip_up"\|"syncing", "ifname", "ip"}`. |
| `ping` | optional `count` (1–20) | UE only (a gNB gets `ok: false`): pings `REMOTERF_OAI_DN_IP` (default `192.168.70.135`) over the UE interface as a supervised job, bounded by `action_timeout_s`. |
| `load_l1_plugin` | `stage`, `c_code` | Compiles with `REMOTERF_OAI_CC` (default `/usr/bin/gcc`) `-O3 -shared -fPIC` as a supervised job; returns `ok`, `returncode` and the last 8 KiB of output. On success writes the control file. |
| `unload_l1_plugin` | none | Writes the unload control record. |
| `run_xapp` | `code`, `duration_s` (1–600) | Runs the code with the server's `python -I`, env `OAI_SHM_DIR` and `XAPP_OUTPUT=<work_dir>/artifacts/xapp-<n>.json`; SIGALRM ends it at `duration_s`. Returns `returncode`, output and `{"artifact": {"name", "format": "json"}}` when the file exists. |
| `read_csi` | `stream` (`ul_pusch`, `ul_srs` or `dl_ssb`) | Newest consistent entry of `<OAI_SHM_DIR>/<stream>.ring`, published as `csi-<stream>-<n>.c8`: `{"ok": true, "artifact": {"name", "dtype": "<c8", "shape": [d0, d1, d2]}, "metadata", "dropped": 0}`. |
| `capture_csi_burst` | `stream`, `count` (1–256), optional `timeout_s` (≤ 600) | Waits for `count` entries newer than the call, as one artifact of shape `[count, d0, d1, d2]`. `dropped` counts sequence numbers lost to gaps, overwrites or entries still being written. |
| `get_cell_config` | none | Read-only, in-process: parses the operator's gNB conf (`REMOTERF_OAI_GNB_CONF[_<SERIAL>]`) with `REMOTERF_OAI_GNB_ARGS` overrides applied (or parses `REMOTERF_OAI_UE_ARGS` on UE). Returns band, frequencies in Hz (3GPP TS 38.104 ARFCN conversion), numerology/SCS, `prb_count`, OAI-derived `fft_size`, `tdd_pattern` and `mimo_mode` (`null` for unknown fields). |
| `get_link_stats` | none | Read-only, in-process: parses `nrMAC_stats.log` and `nrL1_stats.log` from `work_dir` tolerantly (missing fields are `null`), returning cell summary (PRACH I0, avg I0, blacklisted PRB count), per-UE table and file ages. On UE returns any UE-side stats file or `not_available_on_ue`. |
| `get_ue_mac_table` | none | Read-only, in-process: returns the per-UE table (`rnti`, CQI/RI/PMI, UL-RI/TPMI, PH/PCMAX, DLSCH/ULSCH rounds and errors, BLER, MCS, Qm, NPRB, SNR, RSSI, DL/UL goodput Mbps) plus file ages. On UE returns any UE-side stats or `not_available_on_ue`. |
| `read_ofdm_grid` | optional `timeout_s` (≤ 600) | Read-only, in-process: newest 14-symbol slot resource grid (`dims[1] == 14`) from `<OAI_SHM_DIR>/ofdm_grid.ring`, published as `ofdm_grid-<n>.c8` (`<c8`) plus metadata. Requires a patched OAI; stock OAI gets `ring_missing`. |
| `read_constellation` | optional `timeout_s` (≤ 600) | Read-only, in-process: newest equalized IQ entry from `<OAI_SHM_DIR>/constellation.ring`, published as `constellation-<n>.c8` (`<c8`) plus metadata with `evm_pct`, `evm_db` and `evm_source`. Requires a patched OAI; stock OAI gets `ring_missing`. |
| `throughput_test` | optional `duration_s` (1–60), `direction` (`ul`\|`dl`), `protocol` (`tcp`\|`udp`), `bitrate_mbps`, `parallel` (1–8) | UE only, spends 1 job: runs `iperf3 -J` bound to the UE tunnel IP against operator-configured `REMOTERF_OAI_DN_IP` and returns Mbps, jitter and loss. Fails cleanly with `dn_ip_missing` or `iperf3_missing` when unconfigured. |
| `start_traffic` | optional `duration_s` (1–600), `direction`, `protocol`, `bitrate_mbps`, `parallel` | UE only, at most 1 background run per operation, spends 1 job: launches supervised background `iperf3 -J` against `REMOTERF_OAI_DN_IP` and returns immediately. |
| `stop_traffic` | none | In-process (0 jobs): signals the background `iperf3` job via `work_dir/traffic.stop`, waits briefly for clean JSON flush and returns parsed Mbps, jitter and loss. |
| `capture_air_pcap` | optional `duration_s` (1–60), `max_bytes` (1024–67108864), `snaplen` (0 or 64–65535) | Spends 1 job, gated by `REMOTERF_OAI_ALLOW_PCAP=1` (off by default) and `CAP_NET_RAW`. Runs bounded `tcpdump` on `oaitun_ue1` (UE) or `REMOTERF_OAI_GNB_PCAP_IFNAME` (gNB) and publishes `{"artifact": {"name": "capture-<n>.pcap", "format": "pcap"}}`. |
| `set_live_control` | subset of `mcs_range` `[min, max]`, `ul_prb_blacklist`, `dl_prb_blacklist`, `max_ldpc_iterations` (1–20), `tpmi`, `ri` | gNB only, in-process (0 jobs): validates strictly against cell config PRB count, MIMO antenna ports and 3GPP limits, then sends commands over a persistent short-timeout loopback socket to OAI's telnet server when `--telnetsrv` is set in `REMOTERF_OAI_GNB_ARGS`. Never alters RF frequency, bandwidth or power. |

The read-only telemetry (`get_cell_config`, `get_link_stats`, `get_ue_mac_table`),
ring readers (`read_csi`, `capture_csi_burst`, `read_ofdm_grid`,
`read_constellation`) and live control (`set_live_control`) run in the server
process with no job budget and no `user_code`. Any failure in the expansion
actions returns `{"ok": false, "error": ...}` so the cell is never torn down.
`metadata` for ring streams holds per-entry lists `seq`, `frame`, `slot`,
`snr_db`, `rnti`, `ta` (for CSI and `ofdm_grid`) and `timestamps_s` (server
read time); `read_constellation` also includes `evm_pct`, `evm_db` and
`evm_source`. `dl_ssb` covers only the SSB band, not CSI-RS. A missing ring
(stock OAI) returns `{"ok": false, "error": "ring_missing"}`; a wrong magic,
version, size or non-14-symbol grid `ring_invalid`; a result that would exceed
the artifact bounds (256 entries, 256 MiB) `artifact_limit`; no data before the
wait ends `timeout`. These leave the cell running. Waits end 5 s before
`action_timeout_s`.

Traffic and capture operator settings:
- `REMOTERF_OAI_DN_IP` must be set explicitly for `throughput_test` and
  `start_traffic` (the DN host must run `iperf3 -s`; override binary/port via
  `REMOTERF_OAI_IPERF3` and `REMOTERF_OAI_IPERF3_PORT`, default `5201`).
- `REMOTERF_OAI_ALLOW_PCAP=1` enables `capture_air_pcap` (off by default);
  grant `CAP_NET_RAW` via systemd `AmbientCapabilities=CAP_NET_RAW` or
  `setcap cap_net_raw=ep /usr/bin/tcpdump` (override binary via
  `REMOTERF_OAI_TCPDUMP`), and set `REMOTERF_OAI_GNB_PCAP_IFNAME` for gNB-side
  captures.
- Add `--telnetsrv` (plus optional `--telnetsrv.listenaddr 127.0.0.1` and
  `--telnetsrv.listenport 9090`) to `REMOTERF_OAI_GNB_ARGS` to enable
  `set_live_control`; the adapter sends `mac dl_min_mcs`, `mac dl_max_mcs`,
  `mac ul_min_mcs`, `mac ul_max_mcs`, `mac ul_prb_blacklist`,
  `mac dl_prb_blacklist`, `phy max_ldpc_iterations`, `mac ri` and `mac tpmi`
  over a persistent loopback TCP socket.

The three code actions fail unless `user_code` enables `org.remoterf.oai`. Like
any failed action, a refusal or a job past its wait fails the operation and its
cgroup cleanup stops the cell. Readiness, compile and stop waits end 5 s before
the configured `start_timeout_s`, `action_timeout_s` and `stop_timeout_s`; keep
`duration_s` below `action_timeout_s` for blocking actions (`run_xapp`,
`throughput_test`, `capture_air_pcap`). Each process scope retains at most 4
launches, so one operation allows 3 jobs in total across ping, traffic, packet
capture, compile and xApp; past that they return `{"ok": false, "error":
"job_budget_exhausted"}`.

**Control-file protocol (what a patched OAI must read).** `OAI_PLUGIN_CTRL` is
replaced atomically (`os.replace`) on every change. `{"seq": n, "stage": s,
"path": "/abs/plugin-k.so"}` asks OAI to load that shared object at stage `s`;
`{"seq": n, "stage": null}` unloads. `seq` increases by one per write; apply only
a `seq` newer than the last one applied. Each load uses a new `.so` path. Stock
OAI ignores the file; the patch and stage names must be verified against the
pinned OAI build.

**Ring-buffer format (what a patched OAI must write).** One file per stream in
`$OAI_SHM_DIR`: `ul_pusch.ring`, `ul_srs.ring`, `dl_ssb.ring`, `ofdm_grid.ring`
and `constellation.ring`, sized once and mmapped; all fields little-endian.
Stock OAI writes none of these rings; a patched OAI must write them:

| Part | Layout |
|---|---|
| Header (64 B) | `magic` 8 B `RRFCSI\0\0`, u32 `version` (1), u32 `entry_bytes`, u32 `n_entries`, u32 reserved, u64 `write_seq` (last complete entry; 0 = none), zero padding |
| Entry `s` at `64 + (s % n_entries) * entry_bytes` | u64 `lock` (seqlock), u64 `seq`, u32 `frame`, u32 `slot`, u32 `rnti`, f32 `snr_db`, i32 `ta`, u32 `dims[3]`, then `dims[0]*dims[1]*dims[2]` interleaved int16 I/Q pairs; `48 + 4 * product <= entry_bytes` |

Stream layouts:
- `ul_pusch.ring`, `ul_srs.ring`, `dl_ssb.ring`: channel-estimate tensors `[d0, d1, d2]` with `snr_db` and timing advance `ta`.
- `ofdm_grid.ring`: full 14-symbol NR slot resource grid with `dims = [n_ant, 14, n_sc]` (`dims[1]` must be `14`), `snr_db` and `ta`.
- `constellation.ring`: equalized IQ symbols with `dims = [n_layers, n_sym, n_re]`; `f32` stores `snr_db`, and the `i32` (`ta`) slot stores RMS EVM in thousandths of a percent (`evm_x1000`, e.g. `4250` for `4.25%`; `<= 0` means unset and the adapter derives `evm_pct = 100 * 10^(-snr_db/20)` and `evm_db = -snr_db`).

For each entry the writer increments `lock` (odd), copies the fields and I/Q,
increments `lock` again (even), then stores `write_seq = seq`, with release
ordering and no system call per slot. `seq` starts at 1 and increases by one.
The reader retries an entry whose `lock` is odd or changed during the copy, and
treats an entry whose `seq` differs as overwritten. Each operation gets its own
`OAI_SHM_DIR`, so a later run or a second cell never reads this ring.

## Operator configuration

The server reads `integrations.json` in its RemoteRF configuration root before
opening native inventory.

On Linux, keep `$XDG_CONFIG_HOME/remoterf` aligned with `REMOTERF_CONFIG_DIR`
when isolating a deployment. Setting only an arbitrary `REMOTERF_CONFIG_DIR`
does not relocate the integration configuration/state root used by `db_location`.

This example stays disabled:

```json
{
  "version": 1,
  "enabled": false,
  "manifests": ["integrations/acme_receiver.json"],
  "devices": {
    "7": {"serial": "EXACT_SERIAL", "integrations": ["org.acme.receiver"]},
    "101": {"device_type": "adalm_pluto", "serial": "104473b80a160019efff2c005a01be9b75", "integrations": ["org.acme.pluto_app"]}
  },
  "cgroup_root": "/sys/fs/cgroup/operator-delegated/remoterf",
  "limits": {"org.acme.receiver": {"memory_mib": 1024, "max_pids": 256,
                                   "start_timeout_s": 120, "action_timeout_s": 60}},
  "user_code": [],
  "adapter_options": {}
}
```

Optional `limits` override the per-scope kernel limits by integration ID:
`memory_mib` 16–65536 and `max_pids` 1–4096, integers only (booleans are
rejected); unset fields keep the defaults. `start_timeout_s`, `action_timeout_s`
and `stop_timeout_s` (integers 1–600, default 30) bound that integration's start
work, each action, and stop/cleanup (the adapter stop and the supervisor's
scope stop each get `stop_timeout_s`, so cleanup's deadline is twice it). A cleanup that still cannot be verified at
its deadline keeps the radio fenced. A malformed entry disables
integrations. Entries for undeclared IDs are validated and ignored. Limits are
read at startup and apply to scopes created afterwards.

Optional top-level `adapter_options` maps integration IDs to arbitrary plain JSON
objects (`<= 64` entries, each compact JSON encoding `<= 4096` bytes; invalid
entries — including reserved protocol keys, excessive nesting, or over-budget
entries — fail closed with `invalid_configuration`, and valid entries for
undeclared integration IDs are ignored). `integrations.json` allows up to
384 KiB on disk to accommodate up to `64 x 4096 B` of `adapter_options` while
all other fields remain within the 64 KiB cap. The core framework does not
interpret the contents; it passes a deeply read-only copy to the adapter as
`Context.adapter_options` (`{}` when absent) on both lab and host paths.

Optional top-level `user_code` lists integration IDs (default empty) whose
adapters may run caller-supplied code; adapters receive it as the frozen
`Context.user_code` flag (default `False`, contract stays `0.1`) and must refuse
code-bearing actions without it. It is operator-only; no RPC can set it.

> **Warning:** user code runs **unsandboxed as the lab server user** inside the
> operation's cgroup (only the PID/memory limits apply). It can read and write
> anything that user can. Keep `user_code` empty on any student-facing lab until
> real sandboxing exists; it is for internal testing only. Note that
> `org.remoterf.pluto_fastslot`'s `wasm_enabled` option is a separate,
> reduced-trust operator opt-in for pure-compute Wasm modules that does not
> consult `user_code`; keep that sidecar admin-only (`+SIDECAR`) on
> student-facing labs.

Manifest paths are operator-controlled, relative to this config file
or absolute. `cgroup_root` must be an absolute operator-created path. Config
version must be the integer `1`; `true` and `1.0` are rejected. Missing/broken
optional adapter metadata cannot import the adapter or release native hardware.
Malformed optional configuration disables integrations. Unresolved hardware or
process owners still block unsafe startup even if configuration/package files
were removed. Disabled configuration with no unresolved owner adds no selector
restrictions to existing raw inventories.

For activation, configured gids must match inventory serials. USRP entries omit
`device_type` (or specify `"usrp"`); PoE Pluto entries specify
`"device_type": "adalm_pluto"` with the hex serial (normalized lowercase to
`adalm_pluto:serial:<serial>`). Only `adalm_pluto` rows with `poe: true`, a hex
`serial`, an IPv4 `ip`, and allowed keys (`serial`, `poe`, `ip`, `poe_port`,
`poe_switch`, `poe_user`, boolean `multi_tap`, and valid Pluto lockout keys) qualify; USB Plutos,
`adalm_pluto_mimo`, and `pluto_phaser` never qualify. Every alias of a
configured USRP serial shares one durable gate, and broad/address/composite or
USRP Phaser selectors are rejected while a USRP mapping is active. If a
configured PoE Pluto shares its serial or IPv4 address with any other inventory
row, mapping fails with `ambiguous_hardware`. Changes to the installed physical
mapping, selector or limits require a drained restart; inventory reload cannot
introduce an unfenced alias. An active native session, legacy inventory object,
child handle, worker, opening alias or unfinished cleanup prevents handoff
before existing native resources are released. Audit the entire inventory before
activation. The disabled, owner-free path keeps its existing behavior.

Operator enablement is the only activation gate: top-level `enabled: true`, the
adapter manifest listed in `manifests`, and the integration ID listed for the
radio's exact serial under `devices`. A start for any other radio returns
`unsupported_device`; an ID not enabled for that radio returns
`integration_disabled`. Global schema approval remains a separate gate.

Enablement names an adapter and **profile names**, not a configuration envelope.
Before production activation, constrain the enabled profile to settings tested on
that radio; the example probe's broad validator is not evidence for its entire
range. The runtime does not verify installed adapter or framework code against a
recorded build: the operator is responsible for what is installed. Drain/restart
for config or package upgrades.

Earlier development builds also required a `qualifications` receipt list. That
key is now rejected like any unknown key: a config still containing it fails to
load and integrations stay disabled (fail closed) until the key is removed.

Main-thread server entry points handle SIGTERM through their normal startup/run
cleanup and restore the previous handler afterward. Admission closes before
transport drain. Repeated termination cannot interrupt cleanup, and termination
during a pending restart suppresses re-execution. Embedded off-main-thread callers
retain responsibility for process signals. Native crashes or GIL stalls still
require process isolation; graceful signal handling does not contain them.

## Linux process support and recovery

Application process ownership requires Linux cgroup v2, an exclusive delegated
domain, `pids`/`memory` controllers and `cgroup.kill`. Missing prerequisites fail
closed; there is no PID-name or process-group fallback. Children enter a pinned
owned cgroup before target execution. The bootstrap gets an empty environment;
the target gets only the explicit environment after admission. Descendants stay
inside the owned domain, including double-fork/session-detach attempts covered
by the Linux suite. This is supervision of trusted code, not an arbitrary-code
sandbox or proof of cleanup for external interfaces/shared memory/files.

The durable process registry records boot, delegated-root and scope identities;
hardware ownership records link the exact resource owner. Startup reconciles
these records before inventory acquisition. Unknown, replaced or populated
unlinked scopes block startup. Verified empty unlinked scopes may finish cleanup;
uncertain scopes are never assumed gone because a service restarted.

Native admission is fenced before durable ownership is written. Persistence,
resource creation, native release, adapter hooks and
reacquisition run outside RPC locks. Stop/expiry waits for active hooks to finish;
timeout records failure without pretending code stopped. Native reacquisition
occurs only for still-valid authority and refreshes metadata/root generation.
Radio settings and continuous timestamps are **not** preserved promises.

### PoE ADALM-Pluto handoff and safe-park

PoE Plutos require a physical power-off safe-park at every return to native
control or recovery:

- **Release (`release_native`)**: drops the lab's libiio context via
  `PoePluto.release_context()` and detaches the session device **without**
  cutting PoE power, leaving the powered radio ready for the sidecar.
- **Restore and expiry safe-park (`restore_native` / expired cleanup)**: cuts
  PoE power (`power_down()`) **first** to guarantee any AD9361 DDS tone or TX
  buffer left running by a hung or killed sidecar is physically silenced, and
  only then rebuilds the standby native session schema with configured lockouts.
  If `power_down()` fails or reports `_power_off_failed`, cleanup raises
  `recovery_required` and keeps the hardware owner unresolved rather than
  returning the radio in an unknown TX state.
- **Startup and offline recovery**: server startup reconciliation and offline
  operator recovery (`remoterf_device_core.integrations.operator recover`) cut
  PoE power for any unresolved `adalm_pluto:serial:<hex>` owner before ownership
  can be cleared, failing closed if power-off cannot be verified.

## Host-attached Plutos

RemoteRF hosts (`remoteRF_host`) support application integrations for
operator-configured PoE `adalm_pluto` radios attached directly to the host
(for example, a Raspberry Pi driving PoE Plutos through a MikroTik hEX PoE
switch). All other host devices — USRPs, `usrp_phaser`, `adalm_pluto_mimo`,
`pluto_phaser`, USB Plutos, and unconfigured PoE Plutos — continue to advertise
`application_integrations.enabled: false` (`reason: "unsupported_host"`) and
return `unsupported_host` / `unsupported_device`.

### Host configuration and state

The host reads its own files under the host config root (`~/.config/remoterf/host`
by default, or `$REMOTERF_CONFIG_DIR`):

- `<host config root>/integrations.json`: identical schema and defaults to the
  lab file. When both `integrations.json` and `<host config root>/db/integrations`
  are absent, integrations remain disabled and the host opens no supervisor or
  ownership journal.
- `<host config root>/db/integrations`: host-local ownership journal and cgroup
  process registry (`ownership/` and `processes/`).
- `<host config root>/poe_switch_password`: PoE switch password file used both
  by `PoePluto` and by host startup/operator recovery (falls back to
  `<remoterf root>/poe_switch_password` when the config root is the standard
  `.../remoterf/host` directory).
- `<host config root>/devices.yml`: PoE Pluto entries follow the exact same
  `inventory_pluto` rules as the lab (`device_type: adalm_pluto`,
  `init: {serial: "<hex>", poe: true, ip: "<ipv4>", poe_port: "<port>"}` plus
  optional `poe_switch`, `poe_user`, and Pluto lockout keys).

### Forwarding, authority, and safe-park

The lab server forwards all seven `integration_*` Dynamic v2 methods for host
devices over the existing `HostDynamicV2Proxy` / host tunnel `Invoke` path,
enforcing integration request and response wire validation (plain JSON, no
mutations, no reserved protocol keys, and the 64 KiB / 540 KiB reply budgets).
The maximum `integration_fetch` chunk (384 KiB raw, 524,288 base64 characters)
fits cleanly inside both the 100 MiB lab↔host gRPC tunnel frame limit and the
768 KiB Global relay frame limit.

Reservation authority and function-tag policy remain lab-governed:

- The host checks `_check_blocked_tags` before integration dispatch, enforcing
  both lab-sent blocked tags (such as `TX`) and granted inverted tags (such as
  `+SIDECAR`, which are default-deny unless explicitly granted via `granted_tags`
  or master bypass).
- Sidecars stop automatically when the reservation ends (`reservation_end`),
  when a new holder starts (`reservation_start`), or when the host tunnel
  disconnects; the host binding cuts PoE power (`power_down()`) before
  releasing ownership or restoring native control, failing closed to
  `recovery_required` on any power-off error.
- On host startup, `initialize_integrations` runs before opening local devices,
  cuts PoE power for any unresolved `adalm_pluto:serial:<hex>` owner, leaves
  fenced radios offline during inventory reload, and fails closed if power-off
  fails. Offline recovery inspects unresolved leases first and then recovers
  each owner with the host paths and delegated cgroup root:

```bash
python -m remoterf_device_core.integrations.operator inspect \
  --state-dir ~/.config/remoterf/host/db/integrations \
  --cgroup-root <cgroup_root>

python -m remoterf_device_core.integrations.operator recover \
  --state-dir ~/.config/remoterf/host/db/integrations \
  --cgroup-root <cgroup_root> \
  --physical-id adalm_pluto:serial:<hex_serial> \
  --lease <lease_id> \
  --config-root ~/.config/remoterf/host
```

### Host Linux cgroup v2 requirement (user systemd)

Just like the lab server, the host supervisor requires Linux cgroup v2 with an
exclusive delegated subtree providing `pids` and `memory` controllers and
`cgroup.kill`. When running `remoterf-host.service` as a lingering user service
(`loginctl enable-linger <user>`), create a companion user unit with
`Delegate=pids memory` (like the lab's `remoterf-integrations-cgroup.service`)
that owns the delegated cgroup subtree and starts before `remoterf-host.service`:

```ini
# ~/.config/systemd/user/remoterf-integrations-cgroup.service
[Unit]
Description=Delegated cgroup v2 root for RemoteRF host integrations
Before=remoterf-host.service

[Service]
Type=oneshot
RemainAfterExit=yes
Delegate=pids memory
DelegateSubgroup=holder
ExecStart=/bin/sh -c '\
  cg="$(dirname "/sys/fs/cgroup$(awk -F: '\''$1=="0"{print $3}'\'' /proc/self/cgroup)")"; \
  echo "+pids +memory" > "$cg/cgroup.subtree_control"; \
  mkdir -p "$cg/apps"; \
  echo "+pids +memory" > "$cg/apps/cgroup.subtree_control"'

[Install]
WantedBy=default.target
```

Then set `"cgroup_root"` in `~/.config/remoterf/host/integrations.json` to the
resolved delegated subtree path (for example
`/sys/fs/cgroup/user.slice/user-<uid>.slice/user@<uid>.service/app.slice/remoterf-integrations-cgroup.service/apps`,
not a symlink — `CgroupSupervisor` opens `cgroup_root` with `O_NOFOLLOW`), and
add `Requires=remoterf-integrations-cgroup.service` and
`After=remoterf-integrations-cgroup.service` to `remoterf-host.service`.
Verify that `cat <cgroup_root>/cgroup.subtree_control` lists both `pids` and
`memory`, that `cat <cgroup_root>/cgroup.type` is `domain`, and that
`remoterf-host.service` itself does **not** live inside `<cgroup_root>`.
Keeping `remoterf-integrations-cgroup.service` separate with `RemainAfterExit=yes`
preserves the cgroup root's kernel identity across `remoterf-host.service`
restarts so startup reconciliation and offline recovery remain valid.

Close invalidates public native handles immediately but retains real resources
until active calls/workers end. A refused handoff leaves ordinary UHD usable.
Raw-only reopen after a completed close error remains supported; unfinished
cleanup blocks reopen/reset/diagnostic/reload. This intentional compatibility
change applies even with integrations disabled. Legacy paths, master access,
new opens and diagnostics must honor the same physical gate.

Stop new starts before shutdown or rollback. Keep unresolved owners unavailable.
Remove `limits` (or its timeout fields), `user_code`, and `adapter_options` from `integrations.json`
before rolling back to an older server: it rejects the unknown keys and disables
integrations.
Do not delete journals, kill a PID copied from a file, or remove an adapter to
force reuse. Offline trusted recovery uses `CgroupSupervisor.describe/reopen`,
identity-checked scope stop/release, and the ownership gate's positive verification;
`reconcile_released` handles only its narrow verified-release crash window.
There is no remote recovery RPC. The local-only operator CLI and its managed
resource limits are documented in the [recovery runbook](../tools/qualification/README.md#offline-managed-resource-recovery).
Artifacts are deleted before lease release (operator recovery reports, but is
not blocked by, a failed artifact deletion). Other nonempty work directory
content is retained for review, not recursively deleted.

Session expiry autonomously stops resources and releases the hardware lease only
after verification. The next valid generic request or service shutdown schedules
empty-scope metadata retirement on the shared bounded cleanup pool; bounded empty
scope records can remain until then without retaining hardware or live processes.
Rejected scheduling retains the owner for retry; failed cleanup remains recorded
for operator reconciliation. Discovery never waits for filesystem cleanup.
Controller shutdown allows at most 0.5 seconds total for runtime stop work and
subsequent scope-close jobs, then
refuses completion if ownership/cleanup remains unresolved. No timeout is a
release assertion. Roll back code only after resources and journals are resolved.

## Bundled Pluto fast-slot adapter (`org.remoterf.pluto_fastslot`)

`remoterf-device-core` ships the PoE ADALM-Pluto millisecond-slot sidecar
adapter (`remoterf_device_core.adapters.pluto_fastslot`):

- **Integration ID:** `org.remoterf.pluto_fastslot` (`version: 0.1.0`,
  `contract_version: 0.1`)
- **Factory:** `remoterf_device_core.adapters.pluto_fastslot:create_adapter`
- **Device type:** `adalm_pluto` (configured PoE Plutos only; USB, static-IP,
  unconfigured, MIMO, and Phaser Plutos are refused)
- **Profiles:** `slotted`, `closed_loop`
- **Actions:** `health`, `run`

To locate the installed `integration.json` manifest path in the server or host
Python environment for `integrations.json`'s `"manifests"` array:

```bash
python -c "import pathlib, remoterf_device_core.adapters.pluto_fastslot as m; print(pathlib.Path(m.__file__).with_name('integration.json'))"
```

List that absolute path (or a copy under the config directory) in `"manifests"`,
and add `"org.remoterf.pluto_fastslot"` to the PoE Pluto entry's `"integrations"`
list under `"devices"`. Any Pluto lockout keys configured in `devices.yml` are
passed to the adapter as frozen `device_limits` (invalid lockout configurations
fail closed with `invalid_configuration`).

### Operator `adapter_options` for `org.remoterf.pluto_fastslot`

Unknown keys or invalid values under `"adapter_options": {"org.remoterf.pluto_fastslot": {...}}`
fail closed with `invalid_configuration`:

| Option | Type / range | Default | Purpose |
|---|---|---|---|
| `tx_duty_max_per_100` | int `1..100` | `50` | Maximum TX bursts allowed in any rolling `100 * slot_period` window across both profiles (persisted across runs per worker process). |
| `closed_loop_peers` | list of `<= 16` IPv4/IPv6 CIDR strings | `[]` | Allowed remote UDP controller CIDRs; empty refuses `closed_loop` with `closed_loop_disabled`; `/0`, IPv4 prefixes shorter than `/8`, IPv6 prefixes shorter than `/16`, and non-unicast/dead CIDRs (multicast, unspecified `/32`/`/128`, `0.0.0.0/8`, IPv4 reserved, IPv6 link-local, IPv4-mapped IPv6) fail closed with `invalid_configuration`. Loopback CIDRs (`127.0.0.0/8`, `127.0.0.1/32`, `::1/128`) are allowed for controllers running on the same machine. |
| `closed_loop_heartbeat_max_ms` | int `50..5000` | `1000` | Upper bound on run-configured `heartbeat_ms` dead-man timeout (UDP controller mode). |
| `wasm_enabled` | bool | `false` | Separate, reduced-trust operator opt-in (independent of `user_code`) enabling sandboxed pure-compute WebAssembly (`.wasm`) `closed_loop` controllers. Keep the sidecar admin-only (`+SIDECAR`) on student-facing labs. When `false`, any `wasm` request fails closed with `wasm_disabled`. |
| `wasm_max_memory_mib` | int `1..16` | `4` | Hard linear-memory cap (`Store.set_limits`) per Wasm controller instance. |
| `wasm_max_fuel_per_slot` | int `10000..50000000` | `2000000` | Deterministic per-slot instruction fuel cap for `rrfs_on_obs` (paired with a per-slot wall-clock budget). Exceeding fuel immediately mutes TX and ends with `wasm_fuel_exhausted`; exceeding the wall budget ends with `wasm_timeout`. |
| `wasm_max_init_fuel` | int `10000..100000000` | `10000000` | Deterministic fuel cap for module instantiation (`start`), `rrfs_buf_ptr`, and `rrfs_init` (failures before `rrfs_init` reject the run with an error before RF; failures inside `rrfs_init` end with `wasm_fuel_exhausted` / `wasm_timeout`). |

### `run` action parameters, rolling TX duty cap, start alignment, and gain-first quiet

- **`run` action parameters (per profile):** `run` accepts an optional parameter
  object. In `slotted`, `run` accepts optional `repeat` and `start_at_unix_ms`
  (`null` clears any pending startup timestamp). In `closed_loop`, `run` accepts
  optional `max_slots`, `start_at_unix_ms` (`null` clears any pending startup
  timestamp), and — when started in Wasm mode — optional `wasm` to swap the
  controller module across episodes without restarting the worker; it rejects
  `repeat`. `health` accepts no parameters.
- **Rolling TX duty cap and late-slot skip (both profiles):** Effective cap is
  `min(operator tx_duty_max_per_100, run config tx_duty_max_per_100 if given)`.
  In `slotted`, the validator pre-checks every 100-slot window across
  `schedule x repeat` (counting `l` LBT tokens as potential TX) and refuses
  violations with an error mentioning `tx_duty`. At runtime in both profiles,
  the long-lived worker process keeps one persistent monotonic TX burst start
  timestamp tracker across runs; a TX is allowed only if fewer than `cap` bursts
  started within the last `100 * slot_period` of the current run (so inter-run
  gaps count as idle automatically, while back-to-back runs cannot defeat the
  cap). Any blocked TX becomes an idle slot with CSV reason `duty_blocked` and
  increments `duty_blocked`. `late_skip` rows (written as `idle` with reason
  `late_skip` and counted in `late_skipped`, preserving `row count == slots`)
  occur in two distinct cases:
  1. **Skip-ahead (both profiles):** the slot started more than one full
     `slot_period_us` late (for example after an `iiod` stall). The worker skips
     ahead to the current slot index instead of catching up and bunching TX,
     logging `idle` / `late_skip` with `overrun=1` and (in `closed_loop`) no
     `OBS` (`obs_sent_us` empty) while dropping any queued decisions for skipped
     slots.
  2. **Late-TX guard (`closed_loop` only, both UDP and Wasm):** a scheduled TX
     whose burst would end past `85%` of `slot_period_us` (the validator budgets
     `70%` for `tx_offset_us + slot_samples / sample_rate`; the runtime guard
     adds `15%` scheduling slack; it bounds `tx()` call time plus burst length on
     the host clock, and on-air emission lags `tx()` by the radio's push latency,
     about 2 ms on PoE, so the last `15%` is not guaranteed RF-quiet on short
     slots). The slot still executes as `idle` with reason `late_skip`, `OBS` is
     sent with reason `late_skip` (`obs_sent_us` and `retune_us` populated,
     `call_us` empty), `overrun` is usually `0`, and `radio.tx()` is not called.
     If this triggers, tune `tx_offset_us`, `slot_samples`, and retune/frame-build
     time rather than only widening `slot_period_us`.
- **Start alignment (`start_at_unix_ms`):** Optional positive integer Unix
  timestamp in milliseconds for both profiles (also accepted as a `run` action
  parameter, where `null` clears it). It is not re-checked against the wall clock
  during `integration_start` or worker startup (avoiding races with cold PoE
  boot); if supplied at `integration_start`, it is held once for the first `run`
  and never persists across subsequent runs. At `run` admission it is refused if
  already passed, more than 60 s in the future, or if the wait together with the
  planned slots (and the 5 s `HELLO` handshake bound in `closed_loop`, taking
  `max(5 s, start_wait_s)`) exceeds `action_timeout_s - 5 s`. While waiting, TX
  gain stays muted at `-89.75 dB` and stop/deadline/parent (and heartbeat in
  `closed_loop`) checks keep running; the worker uses coarse slices (`<= 10 ms`)
  until ~3 ms before the target and then short sleeps (`<= 0.5 ms`) and a brief
  spin so slot-0 alignment error is typically `< 0.5 ms`. After the wait, TX
  gain is raised only for transmitting runs (no redundant mute write on RX-only
  runs) and slot-0 start time and wall-clock `start_error_us` are measured at
  the actual slot-0 start after raising TX gain.
- **Gain-first quiet on every exit:** On stop request, deadline, parent exit,
  SIGTERM, hardware error, or controller loss, the worker writes
  `tx_hardwaregain_chan0 = -89.75 dB` first, then disables DDS and cyclic TX,
  then destroys buffers, while PoE safe-park and ownership recovery paths remain
  unchanged.

### `closed_loop` profile: UDP control protocol and sandboxed WebAssembly (`RRFS-WASM v1`)

`closed_loop` runs a hardware-timed slot loop whose per-slot action (`idle`,
`listen`, or `tx` using the built-in burst PHY `adapters/pluto_fastslot/phy.py`)
is supplied by **either** an authenticated remote UDP controller (`controller`)
**or** a sandboxed pure-compute WebAssembly module (`wasm`, mutually exclusive
with `controller`).

- **Configuration keys:** `sample_rate`, `slot_samples`, `channels`, `tx_gain_db`,
  `rx_gain_db` (same rules and lockouts as `slotted`), `slot_period_us` (exact
  integer microseconds `1..2^32-1`, matching the wire `u32` in `HELLO`; auto-sized
  if omitted), `sps` (int `2..16`, default `4`), `rx_samples` (int `256..65536`,
  default `slot_samples`, RX capture window for `listen` slots), `tx_offset_us`
  (number `>= 0`, default `0`, TX burst start offset into the slot so a short TX
  burst can sit inside a wider RX window across independently clocked Plutos;
  stop/heartbeat checks continue during the wait), `power_levels_db` (1–4 floats
  in `[-30, 0]`, default `[0]`, digital IQ scaling only so peak amplitude stays
  `<= 16384 * 10^(p/20)`), `max_slots` (`1..200000`, bounded together with
  `max(5 s HELLO, start_wait_s)` in UDP mode or `start_wait_s` in Wasm mode by
  `action_timeout_s - 5 s`), exactly one of `controller`
  (`{"host": "<IPv4/IPv6 unicast literal>", "port": 1024..65535, "key_b64": "<32 B base64>"}`)
  or `wasm` (`{"module_b64": "<ASCII base64 <= 112 KiB>", "encoding": "raw"|"gzip"}`),
  `heartbeat_ms` (`50..closed_loop_heartbeat_max_ms`, default
  `min(250, closed_loop_heartbeat_max_ms)`; UDP mode only, rejected when `wasm` is set),
  `default_action` (`"listen"|"idle"`, default `"listen"`), and optional
  `tx_duty_max_per_100` and `start_at_unix_ms`.
  - **Minimum burst fit:** Both `slot_samples` and `rx_samples` must be at least
    `phy.frame_samples(0, MCS_16QAM, sps)` (`122 * sps`, the shortest 0-byte PHY
    frame).
  - **Measured network-Pluto slot-window limits:** On network-attached (`iiod`)
    Plutos, FastLock channel hops cost ~1.3 ms per slot and RX captures beyond
    half a slot overrun 10 ms slots. `closed_loop` therefore requires
    `rx_samples / sample_rate <= 50%` of `slot_period_us` and
    `tx_offset_us + slot_samples / sample_rate <= 70%` of `slot_period_us`.
  - **Controller host validation:** `controller.host` must be a usable unicast IP
    literal matching `closed_loop_peers` (loopback `127.0.0.1` / `::1` is
    allowed when matching a configured loopback peer CIDR for a controller on
    the same machine); unspecified, multicast, broadcast
    (including the network and broadcast addresses of any matching IPv4 peer CIDR
    with `prefixlen < 31`), `0.0.0.0/8`, reserved, IPv6 link-local, and
    IPv4-mapped IPv6 addresses are refused even inside a broad operator CIDR.
    Hosts outside `closed_loop_peers` are refused with `closed_loop_peer_denied`;
    empty `closed_loop_peers` refuses with `closed_loop_disabled`.
- **Wire protocol (`remoterf_device_core.adapters.pluto_fastslot.control`, stdlib only):**
  Little-endian UDP datagrams `<= 600` bytes framed as
  `b"RRFS" | version(1) | type | run_nonce(8 B) | body | HMAC-SHA256[:16]`.
  Messages: `HELLO` (type 1, sent every 100 ms up to 5 s; silence ends run with
  `controller_unreachable` and zero RF), `OBS` (type 2, sent immediately after
  each slot's radio operation before deferred CSV/bookkeeping; carries per-slot
  telemetry and optional decoded frame; per-slot reason `missed_decision` flags
  slots that started without a decision), `DECISION` (type 3,
  `{counter u64, for_slot u32, act u8, ch u8, mcs u8, pwr_idx u8, link_id u8, kind u8, seq u16, len u8, payload}`,
  addressed to an explicit future slot within `0..1024` slots ahead; valid
  `DECISION` datagrams arriving for an already-started slot within the last
  1024 slots are dropped and counted in `late_decisions`), `KEEPALIVE` (type 4,
  `{counter u64}`), and `END` (type 5,
  `{end_reason u8, slots u32, late_decisions u32}`).
  Every controller-to-worker message (`DECISION` and `KEEPALIVE`) carries a
  strictly increasing per-run `u64` `counter` covered by the HMAC: the worker
  drops any datagram whose `counter` is `<=` the highest seen this run (only a
  strictly higher counter refreshes the heartbeat, and a `DECISION` only
  replaces an earlier one for the same slot if its counter is higher).
  Freshness uses the kernel receive timestamp (`SO_TIMESTAMPNS` via `recvmsg` on
  Linux, compared against `time.time()`) where available and drain time
  otherwise; any datagram older than `heartbeat_ms` on arrival in the loop is
  dropped and does not refresh the heartbeat.
  Invalid source address, size, framing, nonce, non-finite `inf` telemetry,
  replayed/reordered counter, stale receive timestamp, or HMAC datagrams are
  dropped and counted in `bad_datagrams`.
- **Dead-man mute:** Before every TX (including during any `tx_offset_us` wait)
  and at every slot/wait slice — including the final slot's playout wait — if
  `now - last_valid_datagram > heartbeat_ms`, the worker immediately writes
  TX gain `-89.75 dB`, stops transmitting, runs `quiet_radio`, sends `END`, and
  publishes the CSV and summary with `end_reason: "controller_lost"`.
- **Sandboxed WebAssembly controller (`wasm`, `RRFS-WASM v1` ABI):**
  Install the optional `remoterf-device-core[wasm]` (`wasmtime>=51`) extra on the
  server/host and set `wasm_enabled: true` under `adapter_options["org.remoterf.pluto_fastslot"]`.
  `wasm_enabled` is a separate, reduced-trust operator opt-in that is independent of
  `integrations.json` `user_code` (`closed_loop_peers` is not required for `wasm`).
  Recommend keeping the sidecar admin-only (`+SIDECAR`, default-deny) on
  student-facing labs.
  - **Upload, structural pre-check & compile child process:** `wasm.module_b64`
    (<= 112 KiB ASCII base64) decodes (with optional `encoding: "gzip"`, bounded
    streaming decompression <= 256 KiB to prevent gzip bombs) to a WebAssembly
    v1 binary (`\0asm\x01\x00\x00\x00`). Compilation happens **only** inside a
    short-lived, resource-limited Python child process
    (`remoterf_device_core.adapters.pluto_fastslot.wasm_compile`) spawned by the
    cgroup-supervised worker (never in the server or host process, and never
    in-process inside the long-lived worker). Before spawning the child, a
    pure-Python binary walker rejects malformed sections, declared imports, or
    modules exceeding structural caps: `<= 256` functions, `<= 128` locals per
    function (params + declared locals), `<= 24 KiB` body bytes per function,
    `<= 32` params per function type, and `<= 1` result per function type. The
    compile child runs with closed fds, piped stdio only, a minimal environment
    (preserving `OPENBLAS_NUM_THREADS`, `OMP_NUM_THREADS`, `MKL_NUM_THREADS=1`
    and passing the parent's `sys.path` explicitly), `RLIMIT_CORE=0`,
    `RLIMIT_CPU=3 s`, and on Linux `RLIMIT_DATA=256 MiB` applied before
    importing `wasmtime`, plus a `5 s` parent wall-clock timeout and a `16 MiB`
    cap on serialized output. On success, the worker loads the serialized module
    via `wasmtime.Module.deserialize` on an identically configured `Engine`; any
    timeout, non-zero exit, signal termination, or oversized/invalid output
    raises `ValueError` before any RF access.
  - **Sandbox hardening & resource bounds:** `wasmtime` compiles single-threaded
    (`parallel_compilation=False`) with `consume_fuel=True`,
    `epoch_interruption=True`, and only the pure-compute proposal subset
    (MVP, SIMD, bulk memory, reference types; `wasm_multi_value`, GC,
    `gc_support`, function references, exceptions, stack switching, tail calls,
    relaxed SIMD, custom page sizes, wide arithmetic, threads, multi-memory,
    memory64, and component model are disabled), zero host imports allowed (any
    declared import is rejected before touching RF hardware), `Store.set_limits`
    enforcing `wasm_max_memory_mib` (1–16 MiB), deterministic per-call fuel caps
    (`wasm_max_init_fuel`, `wasm_max_fuel_per_slot`), and epoch-interruption
    per-call wall-clock budgets (`1 s` for instantiation/`rrfs_buf_ptr`/`rrfs_init`;
    per-slot budget for `rrfs_on_obs` derived from `slot_period_us`, clamped to
    `5..100 ms`). Every TX decision still passes the worker's lockout, channel,
    MCS, payload-length, rolling duty-cap, and 85% slot-window late-TX guard
    (validator budgets 70%; runtime allows 15% scheduling slack).
  - **`RRFS-WASM v1` exports & layouts:** The module must export linear memory
    `memory` and three `i32` functions:
    - `rrfs_buf_ptr() -> i32`: base offset in linear memory of a `>= 512`-byte
      scratch buffer (bounds-checked before every read/write).
    - `rrfs_init(hello_len: i32) -> i32`: receives the 15-byte `Hello` struct
      (`<IBBBQ`) at `buf_ptr` before RF setup; returns `0` (ok), `> 0` (initial
      `Decision` byte length), or `< 0` (abort cleanly with `end_reason: "wasm_stopped"`).
    - `rrfs_on_obs(obs_len: i32) -> i32`: receives the `Obs` struct (`<IQBBBffB`
      + optional `<BBHBB` + `payload`) after each slot; returns `0` (no decision),
      `> 0` (byte length of a `Decision` body `<IBBBBBBHB` + `payload[plen]`,
      same fields as UDP `DECISION` minus the `u64` counter, targeting `[s+1, s+1024]`),
      or `< 0` (stop cleanly with `end_reason: "wasm_stopped"`).
    Failures before `rrfs_init` — compile limits, module instantiation (`start`
    section), or `rrfs_buf_ptr` (including fuel or wall-budget exhaustion and
    traps there) — reject the run with an error before any RF access (the worker
    returns `ok: false` and `PlutoFastslot.run()` raises `IntegrationError("run_failed")`)
    and produce no `end_reason` or CSV. The `wasm_trap`, `wasm_fuel_exhausted`,
    and `wasm_timeout` end reasons apply to `rrfs_init` and `rrfs_on_obs` only:
    traps or ABI length errors there immediately mute TX (`-89.75 dB`), run
    `quiet_radio`, and end with `end_reason: "wasm_trap"`; fuel exhaustion ends
    with `end_reason: "wasm_fuel_exhausted"`; exceeding the per-call wall-clock
    budget ends with `end_reason: "wasm_timeout"`.
  - **Client helper & C99 example:** Use `remoterf.integrations.PlutoFastslot` and
    `remoterf.integrations.load_wasm_controller(path_or_bytes, compress=True)`; see
    [examples/integrations/pluto_fastslot_wasm](../examples/integrations/pluto_fastslot_wasm/README.md).
- **Artifacts and summary:** CSV columns are `slot,start_us,action,reason,ch,mcs,pwr_idx,payload_len,energy_dbfs,rx_ok,snr_db,decision_lead_us,duty_in_window,retune_us,overrun,rx_us,demod_us,obs_sent_us,call_us,frame_at_us,cfo_hz`
  (plus `wasm_us` appended for Wasm runs; `rx_us` records the `radio.rx()` capture duration and `demod_us` records `phy.demodulate()` duration on `listen` slots, empty on `tx`/`idle`; `obs_sent_us` records slot start to OBS send/callback on executed slots — including late-TX guard `late_skip` rows — and is empty only on skip-ahead `late_skip` rows where the slot started more than one period late and sent no OBS; `retune_us` records per-direction LO/FastLock retune time).
  Summary includes `slots`, `tx`, `listen`, `idle`, `decision_missed`,
  `late_decisions`, `duty_blocked`, `invalid_decisions`, `rx_ok`, `bad_datagrams`, `end_reason`
  (`completed`, `controller_unreachable`, `controller_lost`, `wasm_stopped`, `wasm_trap`, `wasm_fuel_exhausted`, or `wasm_timeout`),
  `slot_period_us_p50`, `slot_period_us_p99`, `slot_period_us_max`, `overruns`,
  `late_skipped`, `retune_us_p50`, `retune_us_p99`, `rx_us_p50`, `rx_us_p99`,
  `demod_us_p50`, `demod_us_p99`, `obs_sent_us_p50`, `obs_sent_us_p99`
  (plus `wasm_us_p50`, `wasm_us_p99` for Wasm runs),
  `fastlock`, `start_error_us`, and `artifacts`.

Adding the `closed_loop` profile updates only the adapter manifest
(`integration.json`); neither the v1 nor v2 `adalm_pluto` schema hash in
`schemas.json` changes.

## Wire and resource bounds

The integration boundary validates raw JSON **before** the existing UHD
helper/handle decoder on server and host Invoke entry points. It accepts exactly
one named `request`, or the generated positional wire wrapper `__args__:[request]`,
and overload `request` (or the legacy empty overload). No extra kwargs, duplicate
arguments or duplicate JSON fields are accepted. Reserved tags are forbidden
recursively inside request/result objects; native/binary DynamicValue variants
are rejected. Normal UHD codecs and streaming remain on their existing paths.

| Bound | Current default |
|---|---|
| Full encoded protobuf Invoke request | 144 KiB (147,456 B), 75% of the 192 KiB Global relay request frame |
| Plain object request / reply | 128 KiB request envelope; 64 KiB replies; exact built-in JSON types, signed 64-bit integers, finite floats, valid Unicode |
| Payload shape | 16 levels, 4,096 value nodes; lists are allowed; no bytes, NumPy/native arrays, tuples or conversion hooks |
| Manifest / registry / device declarations | 16 KiB per manifest; 64 entries each; operator files 64 KiB (`integrations.json` up to 384 KiB for `adapter_options`; non-`adapter_options` fields stay within 64 KiB) |
| Discovery | At most 8 rows and 48 KiB before envelope headroom; cursor pagination |
| Cached adapter status / action result | 48 KiB each; native refresh metadata 12 KiB |
| Retained controller bindings / runtime operations / action records | 16 / 16 / 64; completed retry outcomes still count |
| Start/action workers / cleanup workers | 4 / 4, bounded queues; per-integration start/action/stop deadlines 1–600 s, default 30 |
| Process scopes / launched processes per scope | 64 / 4 retained launches |
| Process scope kernel limits | 128 PIDs, 512 MiB memory, no sub-cgroups; per-integration `limits` up to 4,096 PIDs, 64 GiB |
| Artifact fetch | 384 KiB raw (524,288 base64 characters) per call, while `RUNNING`; the reply stays about 67% of the 768 KiB relay response frame |
| Artifacts per operation | 256 entries, 256 MiB; checked after readiness and each action, not kernel-enforced |
| Process logs | 64 KiB tail per stdout/stderr stream, continuously drained; not a remote artifact API |
| Journal / shared native cleanup | 64 owners, 64 KiB; 4 cleanup workers, queue 64, at most 8,192 retained jobs |

Reserved keys are `__remoterf_handle_arg__`, `__remoterf_handle__`,
`__remoterf_type__`, `__uhd_type__`, `__remoterf_uhd_helper__`,
`__remoterf_json_type__`, `__args__` and `__kwargs__`. There is no bulk binary
transfer, artifact upload, unbounded log reader or kernel-enforced disk quota.
Do not use work directories for unbounded outputs. These are defensive software
bounds, not measured production capacity, latency or isolation guarantees.

## Version and schema migration gate

Current package versions are core `0.1.27`, server `1.7.55`, host `1.3.31`, and
client `2.13.33`; server and host pin `remoterf-device-core==0.1.27`.

The `usrp` (`0.0.9`) and `usrp_phaser` (`0.1.2`) v1/v2 stock hashes below were
approved on production Global on 2026-11-12 (superseding `0.0.8`/`0.1.1`,
`7276bf3a…`/`61ba38ea…` v2) and are unchanged here. `adalm_pluto` remains at
driver version `0.0.5` with its **unchanged** v1 schema and hash (`93097fbb…`)
so existing v1 Pluto clients continue working without re-approval or driver
updates; only the new opt-in `adalm_pluto` v2 integration schema hash
(`52f1fb90…`) is added and must be approved on Global before any rollout using
it. `DynamicControlV2.GetSchema` returns non-UHD (`family != "uhd-python"`) v2
schemas only when the request advertises `"2.0+integrations"`. All other stock
driver hashes (`adalm_pluto_mimo`, `pluto_phaser`, etc.) are unchanged.

| Driver | v1 | v2 |
|---|---|---|
| `adalm_pluto` (`0.0.5`) | `sha256:93097fbb33d6680473ccb681d1854d031702b216ebd9f35dfd03d58eea797ad5` | `sha256:52f1fb90c0bf9b9d93a96c8f1e2f93571329cc6f8a5e8813b47a354998632daa` |
| `usrp` (`0.0.9`) | `sha256:f147c4398ef70624a877ddb0621ec9403c1f96418c56e275113cccbf76ab8b08` | `sha256:be1ffefaf1a6141aba81e396e76eb30226f50f46fea9f0ebd9f06eb2c32f4500` |
| `usrp_phaser` (`0.1.2`) | `sha256:466fd13e04a6d69723b21f3bce16937b55c174ef290a1af4bf05c2943bf79499` | `sha256:be5641a96dc99c3b8eb874fb6ee67ad6ac9549d19e2beab46899ed80eee8e895` |

Pluto sidecars are opt-in via the `+SIDECAR` function tag on every `adi.Pluto`
integration method except `integration_stop` (`integration_start` and
`integration_call` also retain `TX`). Inverted (`+`) tags are default-deny at
every enforcement point (server v1/v2, host v1/v2, and direct path): by default
only the built-in `admin` group (or the lab master token) can invoke Pluto
sidecars; a non-LAN-only group granting the device can opt in with
`--whitelist-tags SIDECAR` (`lan_only` groups never grant inverted tags, and
`groups edit admin --lan-only` is refused), while `integration_stop` remains
untagged and exempt from diagnostics holds so an active sidecar can always be
stopped. Because v2 policy tags are server/host-only metadata excluded from
`schema_digest`, adding `+SIDECAR` does not affect schema hashes.

Review regenerated `schemas.json`, client snapshot/stub and schema hashes
against the exact release build. Obtain required Global hash approvals **before
any rollout using these new stock hashes**, including a dev canary. Keep the raw
UHD canary separate from application activation. Phaser schema inheritance does
not mean Phaser applications are supported. Adapter-only upgrades leave these
stock hashes unchanged.

The prior client binder was checked against both new manifests: existing native
methods and the six original generic methods bind; the probe now also lists
`integration_fetch` but has not been rerun against the prior client. Cached older schemas retain the
existing explicit refresh/reimport-and-retry behavior; no cache bypass was added.
This is focused compatibility evidence, not a released multi-version/live Global
matrix. Generated stubs now annotate known primitives; unknown/native types
remain `Any`. Test raw client/server/host compatibility before publishing.

## Verification and remaining release gates

Keep three decisions separate: rollout of the framework with integrations
disabled, operator enablement of an adapter, and later OAI support. Passing an
isolated dev radio run does not authorize production activation. Remaining
production work includes:

- A shipped, reviewed service/delegation setup with stable ownership identity
  across server restarts and independent worker cleanup after server/native
  failure. Temporary qualification guardians do not ship this containment.
- Aggregate service CPU, memory, task and retained-directory budgets, followed
  by extended physical-radio soak and ordinary UHD responsiveness/fairness checks.
  Per-scope limits and fake-radio load tests do not establish these budgets.
- Recovery/rollback rehearsal: stop admission, drain, verify managed processes,
  hardware and journals, restart disabled, restore supported prior artifacts and
  schemas, then receive through ordinary UHD. Never downgrade over unresolved
  ownership. Reboot/replaced cgroup identities need an explicit operator procedure.
- A declared supported configuration, inventory, hardware, native-UHD, client
  and route matrix; required release/schema approvals remain separate.
  Receive-only evidence does not qualify TX or unsupported application profiles.

The [Phase 1c evidence summary](qualification/phase1c-2026-11-09.md) links the
recorded software, Linux-process and receive-only hardware results.

The later [dev rollout verification](qualification/phase1c-dev-rollout-2026-11-09.md)
adds deployed synthetic relay/direct routes, three published clients, actual
calendar expiry, service stop/restart, restoration and measured process/runtime
soaks. It also records the required-worker/monitor and SIGTERM cleanup fixes.
Final suites passed core 248, server 1,017 and host 176 tests; documented opt-in
skips remain. The later [exact-build UCLA verification](qualification/phase1c-ucla-exact-build-2026-11-09.md)
qualifies isolated receive-only handoff, autonomous worker cleanup, positive
surviving-process recovery and actual SIGTERM cleanup on that same framework.
Deployed raw UHD receive passed afterward; production remained unchanged and the
reservation was released. An initial failed follow-up receive is retained with
verified cleanup and its diagnostic limits. This is not production activation,
a deployed generic-radio RPC test, real-radio calendar-expiry test or
extended RF soak; the remaining gates in that report still apply.

The [normal-auth cold-process follow-up](qualification/phase1c-cold-auth-2026-11-09.md)
passed 12 real-radio first opens with no test-only warmup and unmodified local
account/calendar/token validation, including six under a one-CPU ceiling. All
opens took 4.709–4.933 seconds and received successfully. CI verified valid slow
opens plus actual private-calendar expiry/cancellation refusal and next-holder
reuse. This closes that narrow cold-process concern for the tested exact build;
the original harness failure's precise cause remains unproven. Public new-server
startup/Global routes, physical power-cycle starts and broader production gates
remain separate.

The [November 10 real-radio dev Global run](qualification/phase1c-ucla-dev-e2e-2026-11-10.md)
then passed normal private-server startup, the since-removed receipt gate,
the generic client lifecycle, receiver-descendant cleanup and actual Global
cancellation/expiry on the unchanged exact build. Independent observations
preceded every post-revocation device RPC; next-holder and unchanged production
UHD receive passed. The temporary account, schema approval, deployment and work
lease were cleaned up, and the physical booking was released. CI passed 83
focused checks without skips. This closes those scoped dev/RX gaps for the
tested radio and configuration; the production gates above remain open.

Deterministic tests cover disabled/broken packages, raw request rejection before
native construction, current authority and cross-session IDs, start/action
retries, cancellation/expiry, journal failures, alias publication/reload races,
metadata refresh, cleanup backpressure, hung/failed cleanup and startup orphans.
Local generated-client gRPC, federation bridge, host refusal and loopback direct
ICE/QUIC routes are exercised with fake radio/controller state. These do not
establish deployed Global authorization, real calendar expiry or real-radio RF
behavior. The [hardware harness](../tools/qualification/README.md) requires an
explicit held reservation and produces evidence, never deployment enablement.

Phase 1c regression runs recorded during implementation:

| Scope | Result |
|---|---|
| macOS shared core | 227 passed, 4 skips |
| Linux installed-wheel shared core | 229 passed, 2 delegated-cgroup tests skipped |
| macOS / Linux host | 176 passed on each |
| macOS client | 634 passed, 1 optional skip |
| Linux installed-wheel server | 988 passed, 5 opt-in historical legacy-pipeline skips |
| Final macOS non-hardware server, completed source | 996 passed, 5 historical legacy skips; 97 subtests; 77.52 seconds |
| Required socket client/server loopback | 1 passed, no skips |
| Startup-abort cleanup | 8 cases passed: certificate/inventory/transport/direct-path failures, with and without cleanup failures |
| CI-box affected startup/lifecycle/controller group | 66 passed |

Focused controller/routes/native-lifetime tests also passed (83); earlier client
schema/binder/schema-review tests passed (45 and 4 subtests). These runs are not
the complete deployed release matrix. CI also builds and smoke
tests independent sample wheels and runs the required client/server loopback
with samples installed but disabled. Run core, server, host and client suites
in separate processes/environments where their driver-registry/dependency
fixtures differ; use fresh test configuration directories. Startup-abort tests
exercise the real journal writer lock with fake hardware/transports: admission
stops, independent cleanup is attempted, the original failure (including an
interrupt) is preserved, and an idle journal can be reopened immediately.
Uncertain ownership still blocks completion. The cleanup retry test waits for
the worker's completion marker, not just the fake scope's earlier `closed` flag.

### Isolated UCLA receive-only evidence — November 9, 2026

The [recorded hardware run](qualification/phase1c-ucla-2026-11-09.json) passed
16:23:55–16:24:42 PST on UCLA USRP00, gid 40, serial `32C78EE`, under approved
booking 1020. It used UHD `4.10.0.main-release`, core `0.1.7.dev0`, server
`1.7.23.dev0` and the independently installed probe `0.1.0`; exact source digests
are retained in the report. RX used channel 0, 1 MS/s, 100 MHz, 0 dB and finite
4,096-sample checks. No TX was performed.

Native RX → supervised application RX → native RX passed, including partial
startup failure after RX, process exit, a delayed stop retaining ownership past
its deadline, injected local expiry during startup/running, and next local-holder
RX. Abrupt test-process death left a surviving application; restart refused native
acquisition until identity-verified cgroup cleanup, after which native RX passed.

This exercised an **isolated local SessionManager/Runtime**, with a cached view
of a real held reservation and injected local revocation. It did not exercise
the deployed generic RPC controller, Global relay/direct fallback,
actual calendar expiry, another hardware profile, Phaser, multi-radio aliases,
OAI, load/soak or production service shutdown. It changed no activation setting
or schema approval.

After that cleanup, a [separate raw-UHD check](qualification/phase1c-ucla-global-rx-2026-11-09.json)
used branch client `2.13.13.dev0` through the unchanged deployed Global/UCLA
service with direct routing disabled. Native open took 2.58 seconds; exact serial
verification, tuning and 4,096 finite RX samples passed, and streamer/root closed.
It used deployed schema
`sha256:69159a5e174635038b732093f12b78f412c422e281bf2855935f8d121f8c7144`.
This is old-server/client compatibility and post-cleanup native proof, **not**
deployment or qualification of the new generic API; no TX was performed.

Keep activation disabled until the exact deployment build, controller/authority
routes and required hardware checks are reviewed and explicit operator
enablement and rollout approvals exist. The isolated pass supplies real
handoff evidence for its recorded radio/profile; it does not waive the remaining
gates. Service death/restart, process recovery, retained settings,
metadata/timebase assumptions, installed-package behavior, supported older-client
routes and measured load/soak still require applicable deployment evidence.
No OAI, host execution, artifacts or production readiness is inferred from this
increment. Schema approval, release publication and deployment activation remain
separate pending decisions.

The following historical sections describe earlier increments only; their
statements about absent features apply to those recorded versions.

## Phase 1a evidence from November 9, 2026

The worktree was based on `8413aa7`. The loopback repair is commit `1a3dcb7`.
Tests use disposable environments and configuration directories. No deployment
service, radio reservation or production package was changed.

| Environment and scope | Result |
|---|---|
| macOS, Python 3.12.10, full non-hardware server suite | 900 passed, 5 opt-in legacy-pipeline skips; 97 subtests passed |
| macOS, Python 3.12.10, full host suite | 147 passed; 39 subtests passed |
| macOS, Python 3.12.10, full client suite excluding integration directory | 626 passed, optional MCP module skipped; 25 subtests passed |
| macOS and CI-box Linux, Python 3.12, shared device-core suite | 55 passed; 9 subtests passed on each |
| CI-box Linux, Python 3.12.16, server/UHD regression group | 93 passed; 6 subtests passed |
| CI-box Linux, Python 3.12.16, full host suite | 147 passed; 39 subtests passed |
| Fresh core/sample wheels, macOS 3.12 and Linux 3.14 | Installed-package smoke passed without native dependencies |
| Sample wheel installed but disabled, macOS 3.12 and Linux 3.14 | Required client/server UHD loopback passed on each |

The server regression group is `test_usrp_client_server_localhost.py`,
`test_dynamic_v2.py`, `test_usrp_preload.py`, `test_default_usrp_schema.py`,
`test_usrp_profiles.py`, `test_reservation_handoff.py`, `test_diag.py`,
`test_host_dynamic_v2.py` and `test_federated_dynamic_v2.py`. It includes existing
raw reopen-after-close-error and legacy-eviction behavior. Test groups run in
separate Python processes to avoid sharing the mutable driver registry.

Server/host tests installed this branch's device-core and federation-core 0.22.0;
the separate client environment installed its declared federation-core 0.16.0.
An additional Linux 3.14 run passed the same core/server regression groups and
146 host tests, with one existing TLS fixture skipped because of stricter
certificate validation (missing Authority Key Identifier). Rechecking under the
CI Python 3.12 line passed all 147 host tests. That 3.14 observation remains a
compatibility follow-up, not evidence of full 3.14 host qualification.

The skipped legacy pipeline requires explicit historical-version fixtures and
was not claimed as passing. No physical-radio, OAI, deployed Global relay or
production soak test was performed. These remain gates for the ownership/RPC
increments; the current sample cannot exercise them.


## Phase 1b evidence from November 9, 2026

The internal runtime (`c7320c3`) and shared native-lifetime changes were tested in isolated
macOS environments and `/tmp/remoterf-phase1b-source` on CI-box. No dev/production
service, inventory, reservation or physical radio was changed. New tests use
deterministic fake native resources and adapters; the required UHD loopback uses
the real client/server transport with fake hardware.

| Environment and scope | Result |
|---|---|
| macOS Python 3.12.10, full non-hardware server suite | 920 passed, 5 opt-in historical legacy-pipeline skips; 97 subtests passed |
| macOS Python 3.12.10, full host suite | 159 passed; 39 subtests passed |
| macOS Python 3.12.10, client suite excluding integration directory | 626 passed, 1 optional MCP skip; 25 subtests passed |
| macOS / CI-box Linux Python 3.12, shared-core suite | 78 passed; 9 subtests passed on each |
| CI-box Python 3.12.16, expanded server/UHD regression group | 127 passed, no skips; 6 subtests passed |
| CI-box Python 3.12.16, full host suite | 159 passed; 39 subtests passed |
| Fresh core/sample wheels without native dependencies, macOS and CI-box Python 3.12 | Metadata/opt-in and durable asynchronous lifecycle smoke passed |
| CI-box installed core wheel and disabled sample wheel | 78 core tests and 21 server ownership/native/required-loopback tests passed in separate processes |

The expanded server group adds `test_native_lifetime.py`,
`test_integration_ownership.py`, `test_home_device_plane.py`, `test_bind_host.py`
and `test_device_init.py` to the Phase 1a group. The Linux installed-wheel run
replaces the editable core install. Core and server tests run in separate
processes because their driver-registry fixtures are not mutually isolated;
combining them causes an unrelated load-order assertion failure. A narrow macOS
diagnostic/native group passed all 40 tests with fresh XDG directories. Reusing
prior test configuration exposed three `prompt_toolkit` closed-stdout failures;
the same three failures reproduce on the pre-1b `f62da0a` source (25 diagnostic
tests pass there with fresh configuration). This is recorded as a test-environment
isolation limitation, not hidden by weakening assertions.

New coverage includes late child publication, pending RX/TX worker retention,
failed-open secondary cleanup, inventory/token changes during admission, expiry
during open/start/reacquisition, duplicate requests, bounded outcome retention, hung start/stop, independent device cleanup,
slow/disk-full/corrupt/duplicate-key journals, writer exclusion, abrupt process
exit and restart fencing, legacy/reload/availability guards, deferred reset,
shutdown exceptions/queue failure and in-process restart after native drain.
An unknown native/adapter failure produces a phase-specific safe code; exception
messages and credentials are not copied into cached operation status.

Stock driver/schema/protocol/client files are unchanged relative to Phase 1a.
No supported older-client matrix, actual hardware release/reacquisition,
deployed Global/direct-route test, service SIGTERM/orphan-process recovery or
production throughput/soak qualification is claimed. Defaults remain provisional
until those gates pass; application activation remains unavailable.
