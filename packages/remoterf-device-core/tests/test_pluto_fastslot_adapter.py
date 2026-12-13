"""Adapter lifecycle and manifest/registry tests for pluto_fastslot (no hardware)."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from threading import Event, Thread
import time
from types import MappingProxyType, SimpleNamespace

import numpy as np
import pytest

from remoterf_device_core.adapters import pluto_fastslot
from remoterf_device_core.adapters.pluto_fastslot import PlutoFastslot, create_adapter
from remoterf_device_core.adapters.pluto_fastslot.validator import MIN_TX_GAIN_DB
from remoterf_device_core.adapters.pluto_fastslot.worker import (
    MARKER,
    run_worker_loop,
    sanitize_error,
    write_json_atomic,
)
from remoterf_device_core.integrations import Manifest, Registry, object_data
from remoterf_device_core.integrations.ownership import Gate, Journal
from remoterf_device_core.integrations.runtime import Binding, Runtime
from test_pluto_fastslot_worker import FakePluto


def _encode_iq(samples: np.ndarray) -> str:
    arr = np.asarray(samples, dtype=np.complex128)
    interleaved = np.empty(arr.size * 2, dtype="<i2")
    interleaved[0::2] = np.round(arr.real).astype("<i2")
    interleaved[1::2] = np.round(arr.imag).astype("<i2")
    return base64.b64encode(interleaved.tobytes()).decode("ascii")


def _limits(**overrides) -> MappingProxyType:
    data = {
        "tx_min_freq": 902_000_000,
        "tx_max_freq": 928_000_000,
        "tx_max_gain_db": -10.0,
        "tx_enabled": True,
    }
    data.update(overrides)
    return MappingProxyType(data)


def _config(**overrides) -> dict:
    base = {
        "sample_rate": 2_000_000,
        "slot_samples": 4096,
        "channels": [915_000_000, 920_000_000],
        "tx_gain_db": -20.0,
        "rx_gain_db": 30.0,
        "waveforms": {"p0": _encode_iq(np.full(64, 2000 + 0j))},
        "schedule": "t0:p0 r1 i",
        "repeat": 2,
    }
    base.update(overrides)
    return base


class ThreadedWorkerProcesses:
    """Runs the real long-lived worker loop in a background thread against a FakePluto."""

    def __init__(self, radio: FakePluto | None = None, *, stop_ok: bool = True):
        self.radio = radio if radio is not None else FakePluto(fastlock=True)
        self.stop_ok = stop_ok
        self.launches: list[tuple[list[str], dict]] = []
        self.stop_calls: list[dict] = []
        self._procs: dict[str, dict] = {}
        self._threads: list[Thread] = []

    def launch(self, argv, **kwargs):
        self.launches.append((list(argv), dict(kwargs)))
        pid = f"worker-{len(self.launches)}"
        work_dir = Path(argv[argv.index("--work-dir") + 1])
        record = {"id": pid, "returncode": None, "logs_drained": False, "stdout": b"", "work_dir": work_dir}
        self._procs[pid] = record

        def _target():
            try:
                rc = run_worker_loop(work_dir, radio=self.radio, poll_interval_s=0.005)
                record["returncode"] = rc
            except BaseException as exc:
                err = {"event": "error", "ok": False, "error": sanitize_error(str(exc) or type(exc).__name__)}
                record["stdout"] = (MARKER + json.dumps(err) + "\n").encode("utf-8")
                record["returncode"] = 1
            finally:
                record["logs_drained"] = True

        t = Thread(target=_target, daemon=True)
        t.start()
        self._threads.append(t)
        return pid

    def snapshot(self):
        return {
            "processes": [
                {"id": p["id"], "returncode": p["returncode"], "logs_drained": p["logs_drained"]}
                for p in self._procs.values()
            ]
        }

    def log_tail(self, process_id, stream):
        if stream == "stdout":
            return self._procs[process_id]["stdout"]
        return b""

    def stop(self, **kwargs):
        self.stop_calls.append(kwargs)
        for p in self._procs.values():
            (p["work_dir"] / "stop").write_text("stop\n", encoding="utf-8")
        for t in self._threads:
            t.join(timeout=2.0)
        for p in self._procs.values():
            if p["returncode"] is None:
                p["returncode"] = -9
                p["logs_drained"] = True
        return self.stop_ok


class ControlledFakeProcesses:
    """Deterministic fake process supervisor for edge/error scenarios."""

    def __init__(
        self,
        *,
        fastlock: bool = True,
        start_rc: int | None = None,
        start_error: str | None = None,
        ready_serial: str | None = None,
        hang_start: bool = False,
        run_error: str | None = None,
        write_artifact: bool = True,
        hang_run: bool = False,
        run_gate: Event | None = None,
        job_seen: Event | None = None,
        crash_on_job: bool = False,
        crash_error: str = "radio lost at /dev/iio0 ip:192.168.4.101",
    ):
        self.launches: list[tuple[list[str], dict]] = []
        self.stop_calls: list[dict] = []
        self.stop_ok = True
        self.fastlock = fastlock
        self.start_rc = start_rc
        self.start_error = start_error
        self.ready_serial = ready_serial
        self.hang_start = hang_start
        self.run_error = run_error
        self.write_artifact = write_artifact
        self.hang_run = hang_run
        self.run_gate = run_gate
        self.job_seen = job_seen
        self.crash_on_job = crash_on_job
        self.crash_error = crash_error
        self._procs: dict[str, dict] = {}
        self._stop_evt = Event()
        self._threads: list[Thread] = []

    def launch(self, argv, **kwargs):
        self.launches.append((list(argv), dict(kwargs)))
        pid = f"proc-{len(self.launches)}"
        work_dir = Path(argv[argv.index("--work-dir") + 1])
        spec = json.loads((work_dir / "worker.json").read_text(encoding="utf-8"))
        rec = {"id": pid, "returncode": None, "logs_drained": False, "stdout": b"", "work_dir": work_dir}
        self._procs[pid] = rec

        if self.hang_start:
            return pid

        if self.start_rc is not None:
            payload = {"event": "error", "ok": False, "error": self.start_error or "probe failed at /tmp/x ip:192.168.4.101"}
            rec["stdout"] = (MARKER + json.dumps(payload) + "\n").encode("utf-8")
            rec["returncode"] = self.start_rc
            rec["logs_drained"] = True
            return pid

        serial = self.ready_serial if self.ready_serial is not None else spec["selector"]["serial"]
        write_json_atomic(
            work_dir / "ready.json",
            {"event": "ready", "ok": True, "serial": serial, "fastlock": self.fastlock},
        )

        def _serve():
            jobs_dir = work_dir / "jobs"
            results_dir = work_dir / "results"
            artifacts_dir = work_dir / "artifacts"
            stop_file = work_dir / "stop"
            seen: set[str] = set()
            while not self._stop_evt.is_set() and rec["returncode"] is None:
                if stop_file.exists():
                    rec["returncode"] = 0
                    rec["logs_drained"] = True
                    return
                candidates = sorted(
                    p for p in jobs_dir.iterdir() if p.name.startswith("run-") and p.name.endswith(".json") and p.name not in seen
                ) if jobs_dir.is_dir() else []
                if not candidates:
                    time.sleep(0.005)
                    continue
                job_path = candidates[0]
                seen.add(job_path.name)
                if self.job_seen is not None:
                    self.job_seen.set()
                if self.hang_run:
                    while not self._stop_evt.is_set() and rec["returncode"] is None:
                        time.sleep(0.005)
                    return
                if self.run_gate is not None:
                    self.run_gate.wait(timeout=5.0)
                if self.crash_on_job:
                    self.kill_worker(pid, rc=1, error=self.crash_error)
                    return
                job = json.loads(job_path.read_text(encoding="utf-8"))
                artifact_name = job["artifact_name"]
                res_path = results_dir / job_path.name
                if self.run_error is not None:
                    write_json_atomic(res_path, {"event": "run", "ok": False, "error": self.run_error})
                else:
                    if self.write_artifact:
                        artifacts_dir.mkdir(exist_ok=True)
                        (artifacts_dir / artifact_name).write_text("slot,kind\n0,tx\n", encoding="utf-8")
                    cfg = job["configuration"]
                    tokens = cfg["schedule"].split()
                    slots = sum(2 if tok.startswith("l") else 1 for tok in tokens) * cfg["repeat"]
                    write_json_atomic(
                        res_path,
                        {
                            "event": "run",
                            "ok": True,
                            "slots": slots,
                            "duration_s": 0.012,
                            "slot_period_us_p50": 2048.5,
                            "slot_period_us_p99": 2060.0,
                            "slot_period_us_max": 2075.0,
                            "overruns": 0,
                            "tx_slots": cfg["repeat"],
                            "rx_slots": cfg["repeat"],
                            "lbt_deferrals": 0,
                            "fastlock": self.fastlock,
                            "retune_us_p50": 45.0,
                            "retune_us_p99": 60.0,
                            "artifacts": [artifact_name],
                        },
                    )
                job_path.unlink(missing_ok=True)

        t = Thread(target=_serve, daemon=True)
        t.start()
        self._threads.append(t)
        return pid

    def kill_worker(self, process_id: str | None = None, *, rc: int = -9, error: str | None = None):
        target = process_id or next(iter(self._procs))
        rec = self._procs[target]
        if error is not None:
            rec["stdout"] = (MARKER + json.dumps({"event": "error", "ok": False, "error": error}) + "\n").encode("utf-8")
        rec["returncode"] = rc
        rec["logs_drained"] = True

    def snapshot(self):
        return {
            "processes": [
                {"id": p["id"], "returncode": p["returncode"], "logs_drained": p["logs_drained"]}
                for p in self._procs.values()
            ]
        }

    def log_tail(self, process_id, stream):
        if stream == "stdout":
            return self._procs[process_id]["stdout"]
        return b""

    def stop(self, **kwargs):
        self.stop_calls.append(kwargs)
        self._stop_evt.set()
        for p in self._procs.values():
            if p["returncode"] is None:
                p["returncode"] = -9
                p["logs_drained"] = True
        for t in self._threads:
            t.join(timeout=2.0)
        return self.stop_ok


_UNSET = object()


def _context(
    tmp_path: Path,
    *,
    processes=None,
    device_limits=_UNSET,
    adapter_options=None,
    selector=None,
    device_type: str = "adalm_pluto",
    start_timeout_s: float = 30.0,
    action_timeout_s: float = 30.0,
    stop_timeout_s: float = 30.0,
):
    (tmp_path / "artifacts").mkdir(exist_ok=True)
    return SimpleNamespace(
        device_id="7",
        device_type=device_type,
        generation=1,
        work_dir=tmp_path,
        cancelled=Event(),
        selector={"serial": "10447392da11", "uri": "ip:192.168.4.101"} if selector is None else selector,
        processes=processes if processes is not None else ControlledFakeProcesses(),
        device_limits=_limits() if device_limits is _UNSET else device_limits,
        adapter_options=MappingProxyType({}) if adapter_options is None else adapter_options,
        start_timeout_s=start_timeout_s,
        action_timeout_s=action_timeout_s,
        stop_timeout_s=stop_timeout_s,
    )


def test_manifest_loads_through_registry_and_creates_adapter(tmp_path):
    manifest_path = Path(pluto_fastslot.__file__).with_name("integration.json")
    manifest = Manifest.from_file(manifest_path)
    assert manifest.integration_id == "org.remoterf.pluto_fastslot"
    assert manifest.version == "0.1.0"
    assert manifest.contract_version == "0.1"
    assert manifest.factory == "remoterf_device_core.adapters.pluto_fastslot:create_adapter"
    assert manifest.device_types == ("adalm_pluto",)
    assert manifest.profiles == ("slotted", "closed_loop")
    assert manifest.actions == ("health", "run")

    registry = Registry([manifest], enabled={"7": [manifest.integration_id]})
    pluto_rows = registry.discover(device_id="7", device_type="adalm_pluto")
    assert len(pluto_rows) == 1
    assert pluto_rows[0]["enabled"] is True
    assert pluto_rows[0]["compatible"] is True

    usrp_rows = registry.discover(device_id="7", device_type="usrp")
    assert usrp_rows[0]["compatible"] is False

    ctx = _context(tmp_path)
    adapter = registry.create(manifest.integration_id, ctx)
    assert isinstance(adapter, PlutoFastslot)
    assert not ctx.processes.launches  # construction is side-effect free


def test_single_long_lived_worker_runs_more_than_three_times_and_stops_cleanly(tmp_path):
    radio = FakePluto(serial="10447392da11", fastlock=True)
    procs = ThreadedWorkerProcesses(radio)
    ctx = _context(tmp_path, processes=procs)
    adapter = create_adapter(ctx)
    assert not procs.launches

    adapter.start("slotted", _config(slot_samples=512, slot_period_us=500, repeat=1))

    # Exactly ONE worker launched with required_while_running=True, -I -u -m, minimal env.
    assert len(procs.launches) == 1
    argv, kw = procs.launches[0]
    assert Path(argv[0]).is_absolute()
    assert argv[1:5] == ["-I", "-u", "-m", "remoterf_device_core.adapters.pluto_fastslot.worker"]
    assert argv[5:] == ["--work-dir", str(tmp_path)]
    assert kw["required_while_running"] is True
    assert kw["cwd"] == tmp_path
    assert kw["env"] == {
        "LANG": "C.UTF-8",
        "LC_ALL": "C.UTF-8",
        "HOME": str(tmp_path),
        "OPENBLAS_NUM_THREADS": "1",
        "OMP_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
    }

    st = adapter.status()
    assert st["ready"] is True
    assert st["worker_alive"] is True
    assert st["fastlock"] is True
    assert adapter.call("health", {}) == st
    assert len(procs.launches) == 1

    # Run 5 times (> framework's 4-launch scope cap!) on the single worker.
    for idx in range(1, 6):
        params = {"repeat": idx} if idx > 1 else {}
        res = adapter.call("run", params)
        assert object_data(res) == res
        assert res["ok"] is True
        assert res["slots"] == 3 * idx
        assert res["fastlock"] is True
        assert res["artifacts"] == [f"run-{idx:04d}.csv"]
        assert (tmp_path / "artifacts" / f"run-{idx:04d}.csv").is_file()
        assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB

    assert len(procs.launches) == 1
    assert adapter.status()["runs"] == 5
    # All job files were deleted by the worker after writing results.
    assert list((tmp_path / "jobs").iterdir()) == []

    # Idempotent stop writes stop sentinel, lets worker quiet radio & exit, then calls processes.stop.
    adapter.stop()
    adapter.stop()
    assert (tmp_path / "stop").exists()
    assert len(procs.stop_calls) == 1
    assert 0.5 <= procs.stop_calls[0]["timeout"] <= 25.0
    assert adapter.status() == {"ready": False, "stopped": True}
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB


def test_hardware_bounds_mode_in_adapter_when_no_lockouts(tmp_path):
    for limits_val in (None, {}):
        run_dir = tmp_path / ("none" if limits_val is None else "empty")
        run_dir.mkdir()
        radio = FakePluto(serial="10447392da11", fastlock=True)
        procs = ThreadedWorkerProcesses(radio)
        ctx = _context(run_dir, processes=procs, device_limits=limits_val)
        adapter = create_adapter(ctx)

        # Out of AD9363 hardware bounds is refused without launching worker.
        with pytest.raises(ValueError, match="refused"):
            adapter.start("slotted", _config(channels=[325_999_999]))
        assert not procs.launches

        # Within hardware bounds (e.g. 2.45 GHz, 0 dB gain) starts and runs cleanly.
        adapter.start(
            "slotted",
            _config(
                channels=[2_450_000_000],
                tx_gain_db=0.0,
                slot_samples=512,
                slot_period_us=500,
                schedule="t0:p0 r0",
                repeat=1,
            ),
        )
        res = adapter.call("run", {})
        assert res["ok"] is True
        assert radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB
        assert radio.tx_calls[1]["tx_gain"] == 0.0
        adapter.stop()


def test_start_refuses_partial_limits_or_cancelled_without_launching(tmp_path):
    for partial in (
        {"tx_min_freq": 902e6, "tx_max_freq": 928e6},
        {"tx_max_gain_db": -10.0},
    ):
        ctx_partial = _context(tmp_path, device_limits=partial)
        with pytest.raises(ValueError):
            create_adapter(ctx_partial).start("slotted", _config())
        assert not ctx_partial.processes.launches

    ctx_cancelled = _context(tmp_path)
    ctx_cancelled.cancelled.set()
    with pytest.raises(RuntimeError, match="cancelled"):
        create_adapter(ctx_cancelled).start("slotted", _config())
    assert not ctx_cancelled.processes.launches


def test_start_fails_on_worker_exit_or_serial_mismatch(tmp_path):
    ctx_err = _context(tmp_path, processes=ControlledFakeProcesses(start_rc=1))
    with pytest.raises(RuntimeError) as exc_info:
        create_adapter(ctx_err).start("slotted", _config())
    assert "probe failed" in str(exc_info.value)
    assert "/tmp/x" not in str(exc_info.value)
    assert "192.168.4.101" not in str(exc_info.value)

    ctx_mismatch = _context(tmp_path, processes=ControlledFakeProcesses(ready_serial="wrongserial"))
    with pytest.raises(RuntimeError):
        create_adapter(ctx_mismatch).start("slotted", _config())


def test_concurrent_run_while_in_flight_is_refused(tmp_path):
    gate = Event()
    seen = Event()
    procs = ControlledFakeProcesses(run_gate=gate, job_seen=seen)
    ctx = _context(tmp_path, processes=procs)
    adapter = create_adapter(ctx)
    adapter.start("slotted", _config(repeat=1))

    first_result: dict = {}

    def _run_first():
        first_result["res"] = adapter.call("run", {})

    t = Thread(target=_run_first, daemon=True)
    t.start()
    try:
        assert seen.wait(timeout=2.0)
        second = adapter.call("run", {})
        assert second["ok"] is False
        assert "already in progress" in second["error"]
        assert adapter.status()["runs"] == 1
    finally:
        gate.set()
        t.join(timeout=5.0)

    assert first_result["res"]["ok"] is True
    assert first_result["res"]["artifacts"] == ["run-0001.csv"]
    adapter.stop()


def test_worker_death_while_idle_reported_in_status_and_blocks_further_runs(tmp_path):
    procs = ControlledFakeProcesses()
    ctx = _context(tmp_path, processes=procs)
    adapter = create_adapter(ctx)
    adapter.start("slotted", _config(repeat=1))

    assert adapter.call("run", {})["ok"] is True

    # Simulate unexpected worker crash with sensitive path/IP in error marker.
    procs.kill_worker(rc=1, error="segfault at /var/run/pluto ip:192.168.4.101")

    st = adapter.status()
    assert st["ready"] is False
    assert st["worker_alive"] is False
    assert "/var/run/pluto" not in st["error"]
    assert "192.168.4.101" not in st["error"]
    assert adapter.call("health", {}) == st

    # Further runs fail immediately with a sanitized error and do not bump run count.
    res = adapter.call("run", {})
    assert res["ok"] is False
    assert "/var/run/pluto" not in res["error"]
    assert "192.168.4.101" not in res["error"]
    assert adapter.status()["runs"] == 1
    assert list((tmp_path / "jobs").iterdir()) == []
    adapter.stop()


def test_worker_death_mid_run_returns_sanitized_error(tmp_path):
    procs = ControlledFakeProcesses(
        crash_on_job=True,
        crash_error="IIO fault at /sys/bus/iio/0 ip:192.168.4.101",
    )
    ctx = _context(tmp_path, processes=procs)
    adapter = create_adapter(ctx)
    adapter.start("slotted", _config(repeat=1))

    res = adapter.call("run", {})
    assert res["ok"] is False
    assert "IIO fault" in res["error"]
    assert "/sys/bus/iio/0" not in res["error"]
    assert "192.168.4.101" not in res["error"]
    assert list((tmp_path / "jobs").iterdir()) == []

    st = adapter.status()
    assert st["ready"] is False
    assert st["worker_alive"] is False
    adapter.stop()


def test_run_failures_return_sanitized_ok_false(tmp_path, monkeypatch):
    procs = ControlledFakeProcesses(fastlock=False)
    ctx = _context(tmp_path, processes=procs, action_timeout_s=10.0)
    adapter = create_adapter(ctx)
    adapter.start("slotted", _config(repeat=1))
    assert adapter.status()["fastlock"] is False

    # Invalid repeat override (exceeds 5 s budget)
    bad_rep = adapter.call("run", {"repeat": 1000})
    assert bad_rep["ok"] is False
    assert "duration" in bad_rep["error"]

    # Extra unknown parameter
    bad_param = adapter.call("run", {"repeat": 1, "uri": "ip:1.2.3.4"})
    assert bad_param["ok"] is False

    # Worker job failure with IP/path gets sanitized; worker remains usable.
    procs.run_error = "radio error at /var/log/x ip:192.168.4.101"
    fail_res = adapter.call("run", {})
    assert fail_res["ok"] is False
    assert "/var/log/x" not in fail_res["error"]
    assert "192.168.4.101" not in fail_res["error"]

    # Missing artifact file returns ok=False.
    procs.run_error = None
    procs.write_artifact = False
    miss_res = adapter.call("run", {})
    assert miss_res["ok"] is False
    assert "artifact" in miss_res["error"]

    # Timeout stops hung worker and raises so Runtime fails into _stop() + PoE safe-park.
    procs.write_artifact = True
    procs.hang_run = True
    monkeypatch.setattr(pluto_fastslot, "POLL_INTERVAL_S", 0.005)
    monkeypatch.setattr(adapter, "_run_wait_s", lambda _t: 0.05)
    monkeypatch.setattr(adapter, "_bound", lambda name, margin=5.0: 0.05)
    with pytest.raises(RuntimeError, match="timed out"):
        adapter.call("run", {})
    assert len(procs.stop_calls) == 1
    assert adapter.status()["worker_alive"] is False


def test_call_validation_and_stop_failure_retry(tmp_path):
    procs = ControlledFakeProcesses()
    procs.stop_ok = False
    ctx = _context(tmp_path, processes=procs)
    adapter = create_adapter(ctx)

    with pytest.raises(ValueError):
        adapter.call("health", {"extra": 1})
    with pytest.raises(ValueError):
        adapter.call("unknown", {})
    with pytest.raises(ValueError):
        adapter.call("run", "not-a-dict")

    # Calling run before start returns ok=False
    assert adapter.call("run", {})["ok"] is False

    # Failed stop raises and allows retry
    with pytest.raises(RuntimeError, match="could not be verified"):
        adapter.stop()
    procs.stop_ok = True
    adapter.stop()
    adapter.stop()
    assert len(procs.stop_calls) == 2


def test_adapter_validate_rejects_wrong_device_type_and_bad_selector(tmp_path):
    with pytest.raises(ValueError, match="device_type"):
        create_adapter(_context(tmp_path, device_type="usrp")).validate("slotted", _config())
    with pytest.raises(ValueError, match="uri"):
        create_adapter(
            _context(tmp_path, selector={"serial": "10447392da11", "uri": "usb:1.2.3"})
        ).validate("slotted", _config())


def test_start_times_out_when_worker_never_signals_ready(tmp_path, monkeypatch):
    ctx = _context(tmp_path, processes=ControlledFakeProcesses(hang_start=True), start_timeout_s=1.0)
    monkeypatch.setattr(pluto_fastslot, "POLL_INTERVAL_S", 0.005)
    adapter = create_adapter(ctx)
    monkeypatch.setattr(adapter, "_bound", lambda name, margin=5.0: 0.05)
    with pytest.raises(RuntimeError, match="readiness"):
        adapter.start("slotted", _config())
    assert (tmp_path / "stop").exists()


def _wait_until(predicate, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition not met before timeout")


def test_runtime_end_to_end_multi_run_fetch_and_clean_stop(tmp_path):
    manifest_path = Path(pluto_fastslot.__file__).with_name("integration.json")
    manifest = Manifest.from_file(manifest_path)
    registry = Registry([manifest], enabled={"7": [manifest.integration_id]})

    journal = Journal(tmp_path / "ownership")
    gate = Gate("pluto:10447392da11", journal)
    work_dir = tmp_path / "work"
    (work_dir / "artifacts").mkdir(parents=True)
    radio = FakePluto(serial="10447392da11", fastlock=True)
    procs = ThreadedWorkerProcesses(radio)
    native = {"held": True}

    def _resource_failure():
        rows = procs.snapshot()["processes"]
        if any(r["returncode"] is not None for r in rows):
            return "process_exited"
        return None

    binding = Binding(
        gate=gate,
        device_id="7",
        device_type="adalm_pluto",
        session_id="sess-1",
        generation=1,
        work_dir=work_dir,
        authority=lambda: True,
        release_native=lambda: native.update(held=False),
        native_released=lambda: not native["held"],
        restore_native=lambda: native.update(held=True),
        resources_released=lambda: all(r["returncode"] is not None for r in procs.snapshot()["processes"]),
        selector={"serial": "10447392da11", "uri": "ip:192.168.4.101"},
        processes=procs,
        finalize=lambda: procs.stop(timeout=2.0),
        resource_failure=_resource_failure,
    )
    runtime = Runtime(registry, capacity=2, workers=2, timeout=30.0)
    try:
        # Stock Context has no device_limits -> hardware-bounds path applies cleanly.
        cfg = _config(
            channels=[2_450_000_000],
            tx_gain_db=0.0,
            slot_samples=512,
            slot_period_us=500,
            schedule="t0:p0 r0",
            repeat=1,
        )
        op_id = runtime.start(binding, manifest.integration_id, "slotted", cfg, request_key="start-1")["operation_id"]
        _wait_until(lambda: runtime.status(binding, op_id)["state"] == "RUNNING")
        assert len(procs.launches) == 1
        assert procs.launches[0][1]["required_while_running"] is True

        # Execute 4 runs through Runtime on the single long-lived worker.
        for i in range(1, 5):
            act_id = runtime.call(binding, op_id, "run", {"repeat": i}, request_key=f"run-{i}")["action_id"]
            _wait_until(lambda aid=act_id: runtime.action_status(binding, op_id, aid)["state"] == "SUCCEEDED")
            act = runtime.action_status(binding, op_id, act_id)
            assert act["result"]["ok"] is True
            assert act["result"]["slots"] == 2 * i
            assert act["result"]["artifacts"] == [f"run-{i:04d}.csv"]

        assert len(procs.launches) == 1
        chunk = runtime.fetch(binding, op_id, "run-0004.csv", 0)
        assert chunk["eof"] is True
        csv_text = base64.b64decode(chunk["data"]).decode("utf-8")
        assert csv_text.startswith("slot,start_us,kind,")

        runtime.stop(binding, op_id)
        _wait_until(lambda: runtime.drained(binding))
        final_st = runtime.status(binding, op_id)
        assert final_st["state"] == "IDLE"
        assert final_st["released"] is True
        assert native["held"] is True
        assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    finally:
        runtime.shutdown()
        _wait_until(lambda: runtime.drained(binding))
        runtime.close()
        journal.close()


@pytest.mark.parametrize("stop_mode", ["ok", "returns_false", "raises"])
def test_run_timeout_raises_and_triggers_runtime_cleanup_and_safe_park(tmp_path, monkeypatch, stop_mode):
    manifest_path = Path(pluto_fastslot.__file__).with_name("integration.json")
    manifest = Manifest.from_file(manifest_path)
    registry = Registry([manifest], enabled={"7": [manifest.integration_id]})

    journal = Journal(tmp_path / "ownership")
    gate = Gate("pluto:10447392da11", journal)
    work_dir = tmp_path / "work"
    (work_dir / "artifacts").mkdir(parents=True)
    procs = ControlledFakeProcesses(hang_run=True)
    if stop_mode == "returns_false":
        procs.stop_ok = False
    elif stop_mode == "raises":
        def boom_stop(**kwargs):
            procs.stop_calls.append(kwargs)
            raise OSError("cgroup.kill write failed")
        procs.stop = boom_stop

    native = {"held": True, "parked": False}
    restore_calls = []

    def restore_native():
        restore_calls.append("restore")
        native["parked"] = True
        native["held"] = True

    def resources_released():
        if stop_mode != "ok":
            return False
        return all(r["returncode"] is not None for r in procs.snapshot()["processes"])

    monkeypatch.setattr(pluto_fastslot, "POLL_INTERVAL_S", 0.005)
    monkeypatch.setattr(PlutoFastslot, "_run_wait_s", lambda self, _t: 0.05)
    monkeypatch.setattr(PlutoFastslot, "_bound", lambda self, name, margin=5.0: 0.05)

    binding = Binding(
        gate=gate,
        device_id="7",
        device_type="adalm_pluto",
        session_id="sess-timeout",
        generation=1,
        work_dir=work_dir,
        authority=lambda: True,
        release_native=lambda: native.update(held=False),
        native_released=lambda: not native["held"],
        restore_native=restore_native,
        resources_released=resources_released,
        selector={"serial": "10447392da11", "uri": "ip:192.168.4.101"},
        processes=procs,
        finalize=lambda: (None if procs.stop(timeout=0.05) else (_ for _ in ()).throw(RuntimeError("stop failed"))),
        park_native=lambda: native.update(parked=True),
    )
    runtime = Runtime(registry, capacity=2, workers=2, timeout=30.0)
    try:
        cfg = _config(channels=[2_450_000_000], tx_gain_db=0.0, slot_samples=512, slot_period_us=500, schedule="t0:p0", repeat=1)
        op_id = runtime.start(binding, manifest.integration_id, "slotted", cfg, request_key="start-to")["operation_id"]
        _wait_until(lambda: runtime.status(binding, op_id)["state"] == "RUNNING")

        act_id = runtime.call(binding, op_id, "run", {}, request_key="run-to")["action_id"]
        _wait_until(lambda: runtime.action_status(binding, op_id, act_id)["state"] == "ERROR")
        _wait_until(lambda: not runtime._operations[op_id]["active"] and not runtime._operations[op_id]["cleanup"])

        act = runtime.action_status(binding, op_id, act_id)
        assert act["state"] == "ERROR"
        op_st = runtime.status(binding, op_id)
        assert op_st["state"] == "ERROR"
        if stop_mode == "ok":
            # Runtime ran _stop() -> restore_native (safe-park) well before the 30 s Runtime deadline.
            assert op_st["released"] is True
            assert restore_calls == ["restore"]
            assert native["parked"] is True
        else:
            # Hung process could not be stopped -> must stay fenced in recovery_required, NEVER SUCCEEDED.
            assert op_st["released"] is False
            assert gate.snapshot()["blocked"] is True
    finally:
        if not runtime.drained(binding):
            procs._stop_evt.set()
            for p in procs._procs.values():
                p["returncode"] = -9
                p["logs_drained"] = True
            for t in procs._threads:
                t.join(timeout=2.0)
            native["held"] = False
            runtime.recover(binding, op_id, verify=lambda: True)
        runtime.shutdown()
        _wait_until(lambda: runtime.drained(binding))
        runtime.close()
        journal.close()


def test_adapter_options_validation_and_start_at_run_override(tmp_path):
    from remoterf_device_core.integrations import IntegrationError

    # Bad adapter_options refused at validate() with IntegrationError('invalid_configuration').
    bad_ctx = _context(tmp_path, adapter_options=MappingProxyType({"bad_opt": 1}))
    with pytest.raises(IntegrationError) as exc:
        create_adapter(bad_ctx).validate("slotted", _config())
    assert exc.value.code == "invalid_configuration"

    # Run action supports optional start_at_unix_ms override and returns start_error_us & duty_blocked.
    radio = FakePluto(serial="10447392da11", fastlock=True)
    procs = ThreadedWorkerProcesses(radio)
    ctx = _context(tmp_path, processes=procs)
    adapter = create_adapter(ctx)
    adapter.start("slotted", _config(slot_samples=512, slot_period_us=500, repeat=1))
    try:
        # Past start_at_unix_ms refused as ok=False without crashing worker.
        past = adapter.call("run", {"start_at_unix_ms": int((time.time() - 5.0) * 1000)})
        assert past["ok"] is False
        assert "passed" in past["error"]

        # Valid near-future start_at_unix_ms succeeds and reports start_error_us.
        target_ms = int((time.time() + 0.08) * 1000)
        res = adapter.call("run", {"start_at_unix_ms": target_ms})
        assert res["ok"] is True
        assert res["duty_blocked"] == 0
        assert res["start_error_us"] is not None
        assert abs(res["start_error_us"]) < 100_000.0
    finally:
        adapter.stop()


def test_extract_run_summary_closed_loop_includes_and_validates_late_decisions():
    base = {
        "ok": True,
        "end_reason": "completed",
        "slots": 10,
        "tx": 3,
        "listen": 4,
        "idle": 3,
        "decision_missed": 2,
        "late_decisions": 5,
        "duty_blocked": 0,
        "invalid_decisions": 1,
        "rx_ok": 2,
        "bad_datagrams": 0,
        "overruns": 0,
        "late_skipped": 2,
        "duration_s": 0.1,
        "slot_period_us_p50": 10_000.0,
        "slot_period_us_p99": 10_100.0,
        "slot_period_us_max": 10_200.0,
        "retune_us_p50": 50.0,
        "retune_us_p99": 60.0,
        "fastlock": True,
        "start_error_us": None,
    }
    summary = pluto_fastslot._extract_run_summary(
        base, "run-0001.csv", profile=pluto_fastslot.CLOSED_LOOP_PROFILE
    )
    assert summary["late_decisions"] == 5
    assert summary["late_skipped"] == 2
    assert summary["decision_missed"] == 2
    assert summary["artifacts"] == ["run-0001.csv"]
    assert "demod_us_p50" not in summary

    timed = pluto_fastslot._extract_run_summary(
        dict(base, rx_us_p50=2100.0, rx_us_p99=2600.0, demod_us_p50=400.0, demod_us_p99=None,
             obs_sent_us_p50=4300.0, obs_sent_us_p99=6000.0),
        "run-0001.csv", profile=pluto_fastslot.CLOSED_LOOP_PROFILE,
    )
    assert timed["rx_us_p50"] == 2100.0 and timed["obs_sent_us_p99"] == 6000.0
    assert "demod_us_p99" not in timed
    with pytest.raises(ValueError, match="demod_us_p50"):
        pluto_fastslot._extract_run_summary(
            dict(base, demod_us_p50=float("nan")), "run-0001.csv", profile=pluto_fastslot.CLOSED_LOOP_PROFILE
        )

    for field in ("late_decisions", "late_skipped"):
        for bad_val in (-1, True, 1.5, None):
            bad = dict(base, **{field: bad_val})
            with pytest.raises(ValueError, match=field):
                pluto_fastslot._extract_run_summary(
                    bad, "run-0001.csv", profile=pluto_fastslot.CLOSED_LOOP_PROFILE
                )
        missing = dict(base)
        del missing[field]
        with pytest.raises(ValueError, match=field):
            pluto_fastslot._extract_run_summary(
                missing, "run-0001.csv", profile=pluto_fastslot.CLOSED_LOOP_PROFILE
            )

    # Slotted summary preserves optional late_skipped when present and validates its type/range.
    slotted_base = {
        "ok": True,
        "slots": 10,
        "overruns": 2,
        "tx_slots": 4,
        "rx_slots": 4,
        "lbt_deferrals": 0,
        "duty_blocked": 0,
        "late_skipped": 2,
        "duration_s": 0.1,
        "slot_period_us_p50": 10_000.0,
        "slot_period_us_p99": 10_100.0,
        "slot_period_us_max": 10_200.0,
        "retune_us_p50": 50.0,
        "retune_us_p99": 60.0,
        "fastlock": True,
        "start_error_us": None,
    }
    slotted_summary = pluto_fastslot._extract_run_summary(
        slotted_base, "run-0001.csv", profile=pluto_fastslot.PROFILE
    )
    assert slotted_summary["late_skipped"] == 2
    with pytest.raises(ValueError, match="late_skipped"):
        pluto_fastslot._extract_run_summary(
            dict(slotted_base, late_skipped=-1), "run-0001.csv", profile=pluto_fastslot.PROFILE
        )


def test_start_at_unix_ms_not_rechecked_at_startup_and_consumed_or_cleared(tmp_path):
    # 1. Past start_at_unix_ms (simulating a cold PoE boot delay between pre-validation and start)
    # does NOT fail adapter.validate / adapter.start / worker startup, is stripped from worker.json,
    # and can be cleared with {"start_at_unix_ms": None}.
    dir1 = tmp_path / "cold_poe"
    dir1.mkdir()
    radio1 = FakePluto(serial="10447392da11", fastlock=True)
    procs1 = ThreadedWorkerProcesses(radio1)
    adapter1 = create_adapter(_context(dir1, processes=procs1))
    past_ts = int((time.time() - 5.0) * 1000)
    adapter1.start("slotted", _config(slot_samples=512, slot_period_us=500, repeat=1, start_at_unix_ms=past_ts))
    try:
        worker_spec = json.loads((dir1 / "worker.json").read_text(encoding="utf-8"))
        assert "start_at_unix_ms" not in worker_spec["configuration"]

        # Calling run({}) hits the expired pending start_at_unix_ms and auto-clears it,
        # so the worker is NOT bricked for subsequent runs.
        res_expired = adapter1.call("run", {})
        assert res_expired["ok"] is False
        assert "already passed" in res_expired["error"]

        res_next = adapter1.call("run", {})
        assert res_next["ok"] is True
        assert res_next["start_error_us"] is None

        # Explicit None is accepted on run even when no pending start_at_unix_ms remains.
        res_none = adapter1.call("run", {"start_at_unix_ms": None})
        assert res_none["ok"] is True
        assert res_none["start_error_us"] is None
    finally:
        adapter1.stop()

    # 2. Startup start_at_unix_ms is consumed by Run 1 and does NOT persist to Run 2.
    dir2 = tmp_path / "consumed"
    dir2.mkdir()
    radio2 = FakePluto(serial="10447392da11", fastlock=True)
    procs2 = ThreadedWorkerProcesses(radio2)
    adapter2 = create_adapter(_context(dir2, processes=procs2))
    target_ms = int((time.time() + 0.08) * 1000)
    adapter2.start("slotted", _config(slot_samples=512, slot_period_us=500, repeat=1, start_at_unix_ms=target_ms))
    try:
        run1 = adapter2.call("run", {})
        assert run1["ok"] is True
        assert run1["start_error_us"] is not None

        # Now target_ms is in the past; Run 2 with {} succeeds unaligned instead of failing!
        run2 = adapter2.call("run", {})
        assert run2["ok"] is True
        assert run2["start_error_us"] is None
    finally:
        adapter2.stop()

    # 3. Passing {"start_at_unix_ms": None} on Run 1 clears a future startup start_at_unix_ms immediately.
    dir3 = tmp_path / "cleared"
    dir3.mkdir()
    radio3 = FakePluto(serial="10447392da11", fastlock=True)
    procs3 = ThreadedWorkerProcesses(radio3)
    adapter3 = create_adapter(_context(dir3, processes=procs3))
    far_future_ms = int((time.time() + 15.0) * 1000)
    adapter3.start("slotted", _config(slot_samples=512, slot_period_us=500, repeat=1, start_at_unix_ms=far_future_ms))
    try:
        t0 = time.monotonic()
        run_cleared = adapter3.call("run", {"start_at_unix_ms": None})
        elapsed = time.monotonic() - t0
        assert run_cleared["ok"] is True
        assert run_cleared["start_error_us"] is None
        assert elapsed < 2.0  # ran immediately instead of waiting 15 s
        run_after = adapter3.call("run", {})
        assert run_after["ok"] is True
        assert run_after["start_error_us"] is None
    finally:
        adapter3.stop()
