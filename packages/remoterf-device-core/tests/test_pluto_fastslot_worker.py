"""Worker tests with a fake Pluto object (no hardware, no libiio)."""
from __future__ import annotations

import base64
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from remoterf_device_core.adapters.pluto_fastslot.validator import (
    MIN_TX_GAIN_DB,
    serialize_device_limits,
    validate_configuration,
)
from remoterf_device_core.adapters.pluto_fastslot.worker import (
    MARKER,
    run_plan,
    run_probe,
    run_worker_loop,
    sanitize_error,
    write_json_atomic,
)


class _Attr:
    def __init__(self, name: str, log: list):
        self._name = name
        self._log = log
        self._value = ""

    @property
    def value(self):
        return self._value

    @value.setter
    def value(self, val):
        self._value = str(val)
        self._log.append((self._name, str(val)))


class FakePluto:
    """Strict fake adi.Pluto recording every write, TX/RX call, and FastLock op."""

    def __init__(
        self,
        *,
        serial: str = "10447392da11",
        fastlock: bool = True,
        rx_queue: list[np.ndarray] | None = None,
        fail_on_tx_call: int | None = None,
        fail_on_rx_call: int | None = None,
        on_tx=None,
        on_rx=None,
    ):
        self._ctx = SimpleNamespace(attrs={"hw_serial": serial})
        self.fastlock_ops: list[tuple[str, str]] = []
        self.events: list[tuple[str, object]] = []
        self.tx_calls: list[dict] = []
        self.rx_calls: list[dict] = []
        self.lo_writes: list[tuple[str, int]] = []
        self.kernel_buffers_count: int | None = None
        self._rx_queue = list(rx_queue or [])
        self._fail_on_tx_call = fail_on_tx_call
        self._fail_on_rx_call = fail_on_rx_call
        self._on_tx = on_tx
        self._on_rx = on_rx

        self._tx_lo = 2_400_000_000
        self._rx_lo = 2_400_000_000
        self._sample_rate = 2_000_000
        self._tx_gain = -10.0
        self._rx_gain = 0.0
        self._gain_mode = "slow_attack"
        self._rx_buffer_size = 1024
        self._tx_cyclic_buffer = False
        self._loopback = 0
        self._dds_scales = [0.5, 0.5, 0.5, 0.5]
        self._dds_enabled = [1, 1, 1, 1]
        self.dds_ever_enabled = False
        self.cyclic_ever_enabled = False
        self.rf_loopback_ever_enabled = False
        self.tx_buffer_destroyed = 0
        self.rx_buffer_destroyed = 0
        self.disable_dds_calls = 0
        self.rx_enabled_channels = [0]
        self.tx_enabled_channels = [0]
        self.closed = False

        self._rxadc = SimpleNamespace(set_kernel_buffers_count=self._set_kbuf)

        if fastlock:
            rx_ch = SimpleNamespace(
                attrs={
                    "fastlock_store": _Attr("rx_store", self.fastlock_ops),
                    "fastlock_recall": _Attr("rx_recall", self.fastlock_ops),
                }
            )
            tx_ch = SimpleNamespace(
                attrs={
                    "fastlock_store": _Attr("tx_store", self.fastlock_ops),
                    "fastlock_recall": _Attr("tx_recall", self.fastlock_ops),
                }
            )
            chans = {("altvoltage0", True): rx_ch, ("altvoltage1", True): tx_ch}
        else:
            rx_ch = SimpleNamespace(attrs={"frequency": _Attr("rx_freq", self.fastlock_ops)})
            tx_ch = SimpleNamespace(attrs={"frequency": _Attr("tx_freq", self.fastlock_ops)})
            chans = {("altvoltage0", True): rx_ch, ("altvoltage1", True): tx_ch}
        self._ctrl = SimpleNamespace(find_channel=lambda name, out=False: chans.get((name, out)))

    def _set_kbuf(self, count: int):
        self.kernel_buffers_count = count
        self.events.append(("kernel_buffers", count))

    @property
    def ctx(self):
        return self._ctx

    @property
    def sample_rate(self):
        return self._sample_rate

    @sample_rate.setter
    def sample_rate(self, value):
        assert type(value) is int
        self._sample_rate = value
        self.events.append(("sample_rate", value))

    @property
    def rx_lo(self):
        return self._rx_lo

    @rx_lo.setter
    def rx_lo(self, value):
        assert type(value) is int
        self._rx_lo = value
        self.lo_writes.append(("rx", value))
        self.events.append(("rx_lo", value))

    @property
    def tx_lo(self):
        return self._tx_lo

    @tx_lo.setter
    def tx_lo(self, value):
        assert type(value) is int
        self._tx_lo = value
        self.lo_writes.append(("tx", value))
        self.events.append(("tx_lo", value))

    @property
    def tx_hardwaregain_chan0(self):
        return self._tx_gain

    @tx_hardwaregain_chan0.setter
    def tx_hardwaregain_chan0(self, value):
        self._tx_gain = float(value)
        self.events.append(("tx_gain", float(value)))

    @property
    def rx_hardwaregain_chan0(self):
        return self._rx_gain

    @rx_hardwaregain_chan0.setter
    def rx_hardwaregain_chan0(self, value):
        assert self._gain_mode == "manual"
        self._rx_gain = float(value)
        self.events.append(("rx_gain", float(value)))

    @property
    def gain_control_mode_chan0(self):
        return self._gain_mode

    @gain_control_mode_chan0.setter
    def gain_control_mode_chan0(self, value):
        self._gain_mode = value
        self.events.append(("gain_mode", value))

    @property
    def rx_buffer_size(self):
        return self._rx_buffer_size

    @rx_buffer_size.setter
    def rx_buffer_size(self, value):
        assert type(value) is int
        self._rx_buffer_size = value
        self.events.append(("rx_buffer_size", value))

    @property
    def tx_cyclic_buffer(self):
        return self._tx_cyclic_buffer

    @tx_cyclic_buffer.setter
    def tx_cyclic_buffer(self, value):
        if value:
            self.cyclic_ever_enabled = True
        self._tx_cyclic_buffer = bool(value)
        self.events.append(("tx_cyclic_buffer", bool(value)))

    @property
    def loopback(self):
        return self._loopback

    @loopback.setter
    def loopback(self, value):
        if value == 2:
            self.rf_loopback_ever_enabled = True
        self._loopback = value

    @property
    def dds_scales(self):
        return list(self._dds_scales)

    @dds_scales.setter
    def dds_scales(self, value):
        if any(v != 0 for v in value):
            self.dds_ever_enabled = True
        self._dds_scales = list(value)

    @property
    def dds_enabled(self):
        return list(self._dds_enabled)

    @dds_enabled.setter
    def dds_enabled(self, value):
        if any(v for v in value):
            self.dds_ever_enabled = True
        self._dds_enabled = list(value)

    def dds_single_tone(self, *args, **kwargs):
        self.dds_ever_enabled = True
        raise AssertionError("dds_single_tone must never be called")

    def dds_dual_tone(self, *args, **kwargs):
        self.dds_ever_enabled = True
        raise AssertionError("dds_dual_tone must never be called")

    def disable_dds(self):
        self.disable_dds_calls += 1
        self._dds_enabled = [0, 0, 0, 0]
        self.events.append(("disable_dds", self.disable_dds_calls))

    def tx_destroy_buffer(self):
        self.tx_buffer_destroyed += 1
        self.events.append(("tx_destroy_buffer", self.tx_buffer_destroyed))

    def rx_destroy_buffer(self):
        self.rx_buffer_destroyed += 1
        self.events.append(("rx_destroy_buffer", self.rx_buffer_destroyed))

    def tx(self, samples):
        idx = len(self.tx_calls)
        if self._fail_on_tx_call is not None and idx == self._fail_on_tx_call:
            raise OSError("injected TX hardware fault")
        self.tx_calls.append({"len": len(samples), "tx_gain": self._tx_gain, "samples": np.array(samples)})
        self.events.append(("tx", len(samples)))
        if self._on_tx is not None:
            self._on_tx(idx)

    def rx(self):
        idx = len(self.rx_calls)
        if self._fail_on_rx_call is not None and idx == self._fail_on_rx_call:
            raise OSError("injected RX hardware fault")
        if self._rx_queue:
            data = self._rx_queue.pop(0)
        else:
            data = np.zeros(self._rx_buffer_size, dtype=np.complex128)
        self.rx_calls.append({"len": len(data)})
        self.events.append(("rx", len(data)))
        if self._on_rx is not None:
            self._on_rx(idx)
        return data

    def close(self):
        self.closed = True


class FakeClock:
    def __init__(self, step_s: float = 0.0001):
        self.now = 100.0
        self._step = step_s

    def __call__(self) -> float:
        t = self.now
        self.now += self._step
        return t

    def sleep(self, dt: float) -> None:
        if dt > 0:
            self.now += dt


def _encode_iq(samples: np.ndarray) -> str:
    arr = np.asarray(samples, dtype=np.complex128)
    interleaved = np.empty(arr.size * 2, dtype="<i2")
    interleaved[0::2] = np.round(arr.real).astype("<i2")
    interleaved[1::2] = np.round(arr.imag).astype("<i2")
    return base64.b64encode(interleaved.tobytes()).decode("ascii")


def _make_job(
    *,
    serial: str = "10447392da11",
    channels: list[int] | None = None,
    schedule: str = "t0:p0 r1 i",
    repeat: int = 1,
    slot_samples: int = 512,
    slot_period_us: int = 1000,
    waveforms: dict[str, str] | None = None,
    detect: bool = False,
    lbt_threshold_db: float = -60.0,
    artifact_name: str = "run-0001.csv",
    job_id: str = "run-0001",
    limits_override: dict | None = None,
    no_lockouts: bool = False,
    tx_gain_db: float = -15.0,
    adapter_options: dict | None = None,
    tx_duty_max_per_100: int | None = None,
    start_at_unix_ms: int | None = None,
    wall_clock=time.time,
) -> dict:
    if no_lockouts:
        serialized_limits = serialize_device_limits(None)
    else:
        limits = {
            "tx_min_freq": 902_000_000,
            "tx_max_freq": 928_000_000,
            "tx_max_gain_db": -10.0,
            "tx_enabled": True,
        }
        if limits_override:
            limits.update(limits_override)
        serialized_limits = serialize_device_limits(limits)
    if waveforms is None:
        waveforms = {"p0": _encode_iq(np.full(64, 4096 + 0j))}
    raw_cfg = {
        "sample_rate": 2_000_000,
        "slot_samples": slot_samples,
        "slot_period_us": slot_period_us,
        "channels": channels if channels is not None else [915_000_000, 920_000_000],
        "tx_gain_db": tx_gain_db,
        "rx_gain_db": 25.0,
        "waveforms": waveforms,
        "schedule": schedule,
        "repeat": repeat,
        "lbt_threshold_db": lbt_threshold_db,
        "detect": detect,
    }
    if tx_duty_max_per_100 is not None:
        raw_cfg["tx_duty_max_per_100"] = tx_duty_max_per_100
    if start_at_unix_ms is not None:
        raw_cfg["start_at_unix_ms"] = start_at_unix_ms
    cfg = validate_configuration(
        "slotted",
        raw_cfg,
        device_limits=serialized_limits,
        adapter_options=adapter_options,
        wall_clock=wall_clock,
    )
    job = {
        "mode": "run",
        "job_id": job_id,
        "selector": {"serial": serial, "uri": "ip:192.168.4.101"},
        "device_limits": serialized_limits,
        "profile": "slotted",
        "configuration": cfg,
        "action_timeout_s": 30.0,
        "artifact_name": artifact_name,
    }
    if adapter_options is not None:
        job["adapter_options"] = adapter_options
    return job


def _wait_for(predicate, timeout_s: float = 5.0) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition not met before timeout")


def test_probe_checks_serial_fastlock_and_quiets_radio():
    job = _make_job()
    radio_fl = FakePluto(serial="10447392da11", fastlock=True)
    res_fl = run_probe(job, radio=radio_fl)
    assert res_fl == {"event": "probe", "ok": True, "serial": "10447392da11", "fastlock": True}
    assert radio_fl.disable_dds_calls >= 1
    assert radio_fl.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert not radio_fl.dds_ever_enabled
    assert not radio_fl.tx_calls

    radio_no_fl = FakePluto(serial="10447392da11", fastlock=False)
    res_no_fl = run_probe(job, radio=radio_no_fl)
    assert res_no_fl["fastlock"] is False


def test_fastlock_path_safety_and_atomic_csv(tmp_path, monkeypatch):
    job = _make_job(channels=[915_000_000, 920_000_000], schedule="t0:p0 r1 t1:p0 i", repeat=2)
    radio = FakePluto(fastlock=True)
    clock = FakeClock(step_s=0.00005)
    artifacts_dir = tmp_path / "artifacts"

    replace_calls = []
    real_replace = os.replace

    def spy_replace(src, dst):
        replace_calls.append((Path(src).name, Path(dst).name))
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", spy_replace)
    summary = run_plan(job, radio=radio, artifacts_dir=artifacts_dir, clock=clock, sleep=clock.sleep)

    assert summary["ok"] is True
    assert summary["fastlock"] is True
    assert summary["slots"] == 8
    assert summary["tx_slots"] == 4
    assert summary["rx_slots"] == 2
    assert summary["lbt_deferrals"] == 0
    assert summary["artifacts"] == ["run-0001.csv"]
    assert radio.kernel_buffers_count == 1

    # Safety invariants: never DDS, cyclic TX, or RF loopback; DDS disabled first thing.
    assert radio.events[0][0] == "disable_dds"
    assert not radio.dds_ever_enabled
    assert not radio.cyclic_ever_enabled
    assert not radio.rf_loopback_ever_enabled
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert radio.tx_buffer_destroyed >= 2  # initial + finally
    assert radio.rx_buffer_destroyed >= 2

    # Only validated frequencies written to LO, and only stored FastLock indexes recalled.
    valid_freqs = {915_000_000, 920_000_000}
    assert all(freq in valid_freqs for _, freq in radio.lo_writes)
    stored = {val for op, val in radio.fastlock_ops if op.endswith("_store")}
    recalled = {val for op, val in radio.fastlock_ops if op.endswith("_recall")}
    assert stored == {"0", "1"}
    assert recalled <= stored

    # TX waveforms padded to constant slot_samples so pyadi buffer size never changes;
    # first call is the muted zero-buffer setup prime, followed by the 4 scheduled TX slots.
    assert len(radio.tx_calls) == 5
    assert all(call["len"] == 512 for call in radio.tx_calls)
    assert radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB
    assert np.all(radio.tx_calls[0]["samples"] == 0)
    assert all(call["tx_gain"] == -15.0 for call in radio.tx_calls[1:])

    # Atomic CSV publication via temp + os.replace; no leftover temp files.
    assert len(replace_calls) == 1
    assert replace_calls[0][0].startswith(".run-0001.csv.")
    assert replace_calls[0][1] == "run-0001.csv"
    assert [p.name for p in artifacts_dir.iterdir()] == ["run-0001.csv"]

    with (artifacts_dir / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 8
    assert [r["kind"] for r in rows] == ["tx", "rx", "tx", "idle", "tx", "rx", "tx", "idle"]


def test_fallback_plain_lo_writes_when_fastlock_missing(tmp_path):
    job = _make_job(channels=[912_000_000, 918_000_000], schedule="t0:p0 r1 t0:p0 t1:p0", repeat=1)
    radio = FakePluto(fastlock=False)
    clock = FakeClock(step_s=0.00005)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)

    assert summary["ok"] is True
    assert summary["fastlock"] is False
    assert not radio.fastlock_ops
    assert radio.lo_writes == [
        ("rx", 912_000_000),
        ("tx", 912_000_000),
        ("rx", 918_000_000),
        ("tx", 918_000_000),
    ]
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB


def test_lbt_transmit_vs_defer(tmp_path):
    quiet_rx = np.zeros(512, dtype=np.complex128)
    loud_rx = np.full(512, 200.0 + 0j, dtype=np.complex128)
    job = _make_job(
        channels=[915_000_000],
        schedule="l0:p0 l0:p0",
        repeat=1,
        lbt_threshold_db=-60.0,
    )
    radio = FakePluto(rx_queue=[np.zeros(512, dtype=np.complex128), quiet_rx, loud_rx])  # setup RX prime + 2 LBT senses
    clock = FakeClock(step_s=0.00005)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)

    assert summary["slots"] == 4
    assert summary["rx_slots"] == 2
    assert summary["tx_slots"] == 1
    assert summary["lbt_deferrals"] == 1
    assert len(radio.tx_calls) == 2  # muted zero-buffer setup prime + 1 lbt_tx
    assert radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio.tx_calls[0]["samples"] == 0)
    assert radio.tx_calls[1]["tx_gain"] == -15.0

    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["kind"] for r in rows] == ["lbt_rx", "lbt_tx", "lbt_rx", "lbt_defer"]
    assert float(rows[0]["energy_dbfs"]) < -60.0
    assert float(rows[2]["energy_dbfs"]) > -30.0


def test_detect_fft_cross_correlation_finds_exact_offset_and_peak(tmp_path):
    rng = np.random.default_rng(7)
    wf_a = (rng.choice([-1, 1], size=64) * 4000).astype(np.complex128)
    wf_b = (rng.choice([-1, 1], size=64) * 4000).astype(np.complex128)
    rx_buf = np.zeros(512, dtype=np.complex128)
    expected_offset = 137
    rx_buf[expected_offset : expected_offset + 64] = wf_b * 0.25

    job = _make_job(
        channels=[915_000_000],
        waveforms={"alpha": _encode_iq(wf_a), "beta": _encode_iq(wf_b)},
        schedule="r0",
        detect=True,
    )
    radio = FakePluto(rx_queue=[np.zeros(512, dtype=np.complex128), rx_buf])  # setup RX prime + r0 capture
    clock = FakeClock(step_s=0.00005)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True

    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    row = rows[0]
    assert row["detect_waveform"] == "beta"
    assert int(row["detect_offset"]) == expected_offset
    assert float(row["detect_peak"]) == pytest.approx(1.0, abs=1e-4)
    assert int(row["detect_beta_offset"]) == expected_offset
    assert float(row["detect_beta_peak"]) == pytest.approx(1.0, abs=1e-4)
    assert float(row["detect_alpha_peak"]) < 0.6


def test_finally_quiets_radio_after_injected_exception(tmp_path):
    job = _make_job(schedule="t0:p0 t0:p0", repeat=1)
    radio = FakePluto(fail_on_tx_call=2)
    clock = FakeClock(step_s=0.00005)
    artifacts_dir = tmp_path / "artifacts"

    with pytest.raises(OSError, match="injected TX hardware fault"):
        run_plan(job, radio=radio, artifacts_dir=artifacts_dir, clock=clock, sleep=clock.sleep)

    assert len(radio.tx_calls) == 2  # muted setup prime + slot 0 TX; slot 1 TX raised
    assert radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio.tx_calls[0]["samples"] == 0)
    assert radio.tx_calls[1]["tx_gain"] == -15.0
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert radio.tx_buffer_destroyed >= 2
    assert radio.rx_buffer_destroyed >= 2
    assert radio.disable_dds_calls >= 2
    assert all(v == 0 for v in radio.dds_scales)
    assert not radio.dds_ever_enabled
    assert not (artifacts_dir / "run-0001.csv").exists()


def test_serial_mismatch_aborts_before_any_tx_or_config(tmp_path):
    job = _make_job(serial="10447392da11", schedule="t0:p0")
    radio = FakePluto(serial="deadbeef0000")

    with pytest.raises(RuntimeError, match="hw_serial"):
        run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts")
    assert not radio.tx_calls
    assert not radio.rx_calls
    assert not radio.lo_writes
    assert not radio.events

    with pytest.raises(RuntimeError, match="hw_serial"):
        run_probe(job, radio=radio)
    assert not radio.events

    # Also verify run_worker_loop aborts before touching radio or writing ready.json.
    write_json_atomic(tmp_path / "worker.json", job)
    with pytest.raises(RuntimeError, match="hw_serial"):
        run_worker_loop(tmp_path, radio=radio)
    assert not radio.events
    assert not (tmp_path / "ready.json").exists()


def test_worker_revalidates_tampered_job_and_subprocess_rejects_bad_worker_spec(tmp_path):
    job = _make_job()
    job["configuration"]["channels"] = [902_000_000]
    radio = FakePluto()

    with pytest.raises(ValueError, match="TX refused"):
        run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts")
    assert not radio.tx_calls
    assert not radio.events

    # Real subprocess invocation with -I -u -m on a tampered worker.json fails before connecting.
    work_dir = tmp_path / "sub_tampered"
    work_dir.mkdir()
    write_json_atomic(work_dir / "worker.json", job)
    proc = subprocess.run(
        [
            str(Path(sys.executable).absolute()),
            "-I",
            "-u",
            "-m",
            "remoterf_device_core.adapters.pluto_fastslot.worker",
            "--work-dir",
            str(work_dir),
        ],
        cwd=work_dir,
        env={"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 1
    assert not (work_dir / "ready.json").exists()
    marker_lines = [line for line in proc.stdout.splitlines() if line.startswith(MARKER)]
    assert len(marker_lines) == 1
    payload = json.loads(marker_lines[0][len(MARKER) :])
    assert payload["ok"] is False
    assert "TX refused" in payload["error"]

    # Real subprocess also fails closed on partial lockouts (TX range without gain cap).
    work_partial = tmp_path / "sub_partial"
    work_partial.mkdir()
    partial_spec = _make_job()
    partial_spec["device_limits"] = {"tx_min_freq": 902e6, "tx_max_freq": 928e6}
    write_json_atomic(work_partial / "worker.json", partial_spec)
    proc2 = subprocess.run(
        [
            str(Path(sys.executable).absolute()),
            "-I",
            "-u",
            "-m",
            "remoterf_device_core.adapters.pluto_fastslot.worker",
            "--work-dir",
            str(work_partial),
        ],
        cwd=work_partial,
        env={"LANG": "C.UTF-8", "LC_ALL": "C.UTF-8"},
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc2.returncode == 1
    assert not (work_partial / "ready.json").exists()
    marker_lines2 = [line for line in proc2.stdout.splitlines() if line.startswith(MARKER)]
    assert len(marker_lines2) == 1
    assert json.loads(marker_lines2[0][len(MARKER) :])["ok"] is False


def test_long_lived_worker_loop_serves_many_jobs_revalidates_and_stops_cleanly(tmp_path):
    startup_spec = _make_job(schedule="t0:p0 r1 i", repeat=1)
    write_json_atomic(tmp_path / "worker.json", startup_spec)
    radio = FakePluto(fastlock=True)

    result_box: dict = {}

    def _run():
        try:
            result_box["rc"] = run_worker_loop(tmp_path, radio=radio, poll_interval_s=0.005)
        except BaseException as exc:
            result_box["exc"] = exc

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    try:
        _wait_for(lambda: (tmp_path / "ready.json").exists())
        ready = json.loads((tmp_path / "ready.json").read_text(encoding="utf-8"))
        assert ready == {
            "event": "ready",
            "ok": True,
            "serial": "10447392da11",
            "fastlock": True,
        }
        assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB

        # Run 5 valid jobs (> round-1 limit of 3) on the single worker.
        for idx in range(1, 6):
            stem = f"run-{idx:04d}"
            job = _make_job(
                schedule="t0:p0 r1 i",
                repeat=idx,
                job_id=stem,
                artifact_name=f"{stem}.csv",
                slot_period_us=500,
            )
            write_json_atomic(tmp_path / "jobs" / f"{stem}.json", job)
            res_path = tmp_path / "results" / f"{stem}.json"
            _wait_for(res_path.exists)
            _wait_for(lambda p=tmp_path / "jobs" / f"{stem}.json": not p.exists())
            res = json.loads(res_path.read_text(encoding="utf-8"))
            assert res["ok"] is True
            assert res["slots"] == 3 * idx
            assert res["artifacts"] == [f"{stem}.csv"]
            assert (tmp_path / "artifacts" / f"{stem}.csv").is_file()
            assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB

        # Tampered job (relaxed limits / out-of-band LO) is refused without touching radio.
        tx_before = len(radio.tx_calls)
        tampered = _make_job(job_id="run-0006", artifact_name="run-0006.csv")
        tampered["device_limits"] = None
        tampered["configuration"]["channels"] = [2_450_000_000]
        write_json_atomic(tmp_path / "jobs" / "run-0006.json", tampered)
        _wait_for(lambda: (tmp_path / "results" / "run-0006.json").exists())
        _wait_for(lambda: not (tmp_path / "jobs" / "run-0006.json").exists())
        bad_res = json.loads((tmp_path / "results" / "run-0006.json").read_text(encoding="utf-8"))
        assert bad_res["ok"] is False
        assert "device_limits" in bad_res["error"]
        assert len(radio.tx_calls) == tx_before
        assert not (tmp_path / "artifacts" / "run-0006.csv").exists()

        # Worker stays alive and serves job 7 cleanly.
        job7 = _make_job(job_id="run-0007", artifact_name="run-0007.csv", slot_period_us=500)
        write_json_atomic(tmp_path / "jobs" / "run-0007.json", job7)
        _wait_for(lambda: (tmp_path / "results" / "run-0007.json").exists())
        res7 = json.loads((tmp_path / "results" / "run-0007.json").read_text(encoding="utf-8"))
        assert res7["ok"] is True

        # Stop file exits cleanly and quiets radio in finally.
        (tmp_path / "stop").write_text("stop\n", encoding="utf-8")
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert "exc" not in result_box
        assert result_box["rc"] == 0
        assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
        assert not radio.dds_ever_enabled
        assert not radio.cyclic_ever_enabled
        assert not radio.rf_loopback_ever_enabled
    finally:
        (tmp_path / "stop").write_text("stop\n", encoding="utf-8")
        t.join(timeout=2.0)


def test_worker_loop_aborts_active_job_on_stop_file_and_quiets_radio(tmp_path):
    startup_spec = _make_job(schedule="t0:p0", repeat=1, slot_period_us=500)
    write_json_atomic(tmp_path / "worker.json", startup_spec)
    stop_path = tmp_path / "stop"

    def _trigger_stop_after_first_tx(idx: int):
        if idx == 1:
            stop_path.write_text("stop\n", encoding="utf-8")

    radio = FakePluto(fastlock=True, on_tx=_trigger_stop_after_first_tx)
    result_box: dict = {}

    def _run():
        result_box["rc"] = run_worker_loop(tmp_path, radio=radio, poll_interval_s=0.005)

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    try:
        _wait_for(lambda: (tmp_path / "ready.json").exists())
        long_job = _make_job(schedule="t0:p0", repeat=50, slot_period_us=500)
        write_json_atomic(tmp_path / "jobs" / "run-0001.json", long_job)
        t.join(timeout=5.0)
        assert not t.is_alive()
        assert result_box["rc"] == 0
        # Aborted right after slot 0 TX (call 1; call 0 is the muted setup prime), radio quieted, no partial CSV.
        assert len(radio.tx_calls) == 2
        assert radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio.tx_calls[0]["samples"] == 0)
        assert radio.tx_calls[1]["tx_gain"] == -15.0
        assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
        assert not (tmp_path / "artifacts" / "run-0001.csv").exists()
        assert not (tmp_path / "jobs" / "run-0001.json").exists()
    finally:
        stop_path.write_text("stop\n", encoding="utf-8")
        t.join(timeout=2.0)


def test_run_plan_hardware_bounds_no_lockouts(tmp_path):
    job = _make_job(
        no_lockouts=True,
        channels=[2_450_000_000, 3_799_000_000],
        tx_gain_db=0.0,
        schedule="t0:p0 r1",
    )
    radio = FakePluto(fastlock=True)
    clock = FakeClock(step_s=0.00005)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True
    assert summary["tx_slots"] == 1
    assert radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio.tx_calls[0]["samples"] == 0)
    assert radio.tx_calls[1]["tx_gain"] == 0.0
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB


def test_sanitize_error_redacts_paths_and_ips():
    msg = sanitize_error("failed at /tmp/secret/job.json for ip:192.168.4.101 at 20 MS/s\nextra")
    assert "/tmp/secret" not in msg
    assert "192.168.4.101" not in msg
    assert "20 MS/s" in msg
    assert "\n" not in msg


def test_fastlock_store_error_falls_back_to_plain_lo(tmp_path):
    job = _make_job(channels=[912_000_000, 918_000_000], schedule="t0:p0 r1", repeat=1)
    radio = FakePluto(fastlock=True)

    class FailingAttr:
        @property
        def value(self):
            return ""

        @value.setter
        def value(self, _val):
            raise OSError("fastlock store unsupported")

    radio._ctrl.find_channel("altvoltage1", True).attrs["fastlock_store"] = FailingAttr()
    clock = FakeClock(step_s=0.00005)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True
    assert summary["fastlock"] is False
    assert ("rx", 918_000_000) in radio.lo_writes
    assert ("tx", 918_000_000) not in radio.lo_writes


def test_rx_only_plan_never_raises_tx_gain_or_transmits(tmp_path):
    job = _make_job(
        channels=[915_000_000],
        schedule="r0 i",
        limits_override={"tx_enabled": False},
    )
    radio = FakePluto(fastlock=True)
    clock = FakeClock(step_s=0.00005)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True
    assert summary["tx_slots"] == 0
    assert summary["rx_slots"] == 1
    assert not radio.tx_calls
    tx_gain_writes = [val for name, val in radio.events if name == "tx_gain"]
    assert tx_gain_writes and all(val == MIN_TX_GAIN_DB for val in tx_gain_writes)


def test_overrun_flag_recorded_when_slot_exceeds_period(tmp_path):
    job = _make_job(channels=[915_000_000], schedule="r0 i", slot_period_us=500, repeat=1)
    radio = FakePluto(fastlock=True)
    clock = FakeClock(step_s=0.0006)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)
    assert summary["overruns"] == 2
    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["overrun"] for r in rows] == ["1", "1"]


def test_quiet_radio_attempts_all_steps_and_raises_and_exits_worker(tmp_path):
    from remoterf_device_core.adapters.pluto_fastslot.worker import _QuietRadioError, quiet_radio

    radio = FakePluto(fastlock=True)
    radio.tx_hardwaregain_chan0 = 0.0
    orig_tx_destroy = radio.tx_destroy_buffer

    def fail_first_destroy():
        orig_tx_destroy()
        raise OSError("iio link dropped")

    radio.tx_destroy_buffer = fail_first_destroy
    with pytest.raises(_QuietRadioError, match="iio link dropped"):
        quiet_radio(radio)
    # Every subsequent quiet step still ran despite tx_destroy_buffer failing.
    assert radio.rx_buffer_destroyed >= 1
    assert radio.disable_dds_calls >= 1
    assert all(v == 0 for v in radio.dds_scales)
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB

    # In run_worker_loop, a quiet_radio failure after a completed run must exit non-zero
    # (never report ok=True or keep looping) so Runtime triggers PoE safe-park.
    startup_spec = _make_job(schedule="t0:p0", repeat=1, slot_period_us=500)
    write_json_atomic(tmp_path / "worker.json", startup_spec)
    radio2 = FakePluto(fastlock=True)
    destroy_count = [0]
    real_destroy = radio2.tx_destroy_buffer

    def fail_after_run_destroy():
        destroy_count[0] += 1
        real_destroy()
        # 1: startup _initial_quiet, 2: startup quiet_radio, 3: run _initial_quiet, 4+: post-run quiet_radio
        if destroy_count[0] >= 4:
            raise OSError("ethernet socket lost during quiet")

    radio2.tx_destroy_buffer = fail_after_run_destroy
    write_json_atomic(tmp_path / "jobs" / "run-0001.json", _make_job(schedule="t0:p0", repeat=1, slot_period_us=500))
    with pytest.raises(_QuietRadioError, match="ethernet socket lost"):
        run_worker_loop(tmp_path, radio=radio2, poll_interval_s=0.005)
    assert not (tmp_path / "artifacts" / "run-0001.csv").exists()
    assert not (tmp_path / "results" / "run-0001.json").exists()


def test_long_slot_period_sleeps_in_bounded_slices_and_prevents_post_stop_tx(tmp_path):
    from remoterf_device_core.adapters.pluto_fastslot.worker import MAX_SLEEP_SLICE_S, _WorkerStopped

    job = _make_job(channels=[915_000_000], schedule="r0 t0:p0", slot_period_us=2_000_000, repeat=1)
    radio = FakePluto(fastlock=True)
    clock = FakeClock(step_s=0.0001)
    sleep_slices: list[float] = []
    stop_flag = [False]

    def recorded_sleep(dt: float):
        sleep_slices.append(dt)
        clock.sleep(dt)
        if sum(sleep_slices) >= 0.05:
            stop_flag[0] = True

    with pytest.raises(_WorkerStopped):
        run_plan(
            job,
            radio=radio,
            artifacts_dir=tmp_path / "artifacts",
            clock=clock,
            sleep=recorded_sleep,
            stop_check=lambda: stop_flag[0],
        )
    assert sleep_slices
    assert all(dt <= MAX_SLEEP_SLICE_S + 1e-9 for dt in sleep_slices)
    # Only the muted zero-buffer setup prime ran; never transmits scheduled TX after stop requested mid-sleep.
    assert len(radio.tx_calls) == 1
    assert radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio.tx_calls[0]["samples"] == 0)
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert not list((tmp_path / "artifacts").iterdir())


def test_sigterm_baseexception_not_swallowed_by_fastlock_or_quiet_radio(tmp_path):
    from remoterf_device_core.adapters.pluto_fastslot.worker import _WorkerTerminated, quiet_radio

    # 1. _WorkerTerminated during fastlock_store must abort immediately without raising TX gain.
    job = _make_job(channels=[915_000_000, 920_000_000], schedule="t0:p0", repeat=1)
    radio = FakePluto(fastlock=True)

    class TermAttr:
        @property
        def value(self):
            return ""

        @value.setter
        def value(self, _val):
            raise _WorkerTerminated("SIGTERM during fastlock_store")

    radio._ctrl.find_channel("altvoltage1", True).attrs["fastlock_store"] = TermAttr()
    with pytest.raises(_WorkerTerminated):
        run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=FakeClock(), sleep=lambda _: None)
    assert radio.tx_calls == []
    assert all(val == MIN_TX_GAIN_DB for name, val in radio.events if name == "tx_gain")
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB

    # 2. _WorkerTerminated mid-quiet_radio still finishes all quiet steps before re-raising.
    radio2 = FakePluto(fastlock=True)
    radio2.tx_hardwaregain_chan0 = 0.0
    radio2.tx_destroy_buffer = lambda: (_ for _ in ()).throw(_WorkerTerminated("SIGTERM during quiet"))
    with pytest.raises(_WorkerTerminated):
        quiet_radio(radio2)
    assert radio2.rx_buffer_destroyed == 1
    assert radio2.disable_dds_calls == 1
    assert radio2.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB


def test_overrunning_run_enforces_wall_clock_deadline_and_quiets_radio(tmp_path):
    job = _make_job(
        channels=[915_000_000],
        schedule="t0:p0",
        slot_period_us=150_000,
        repeat=20,
        adapter_options={"tx_duty_max_per_100": 100},
    )
    job["action_timeout_s"] = 8.0  # budget = 3.0 s, worker deadline = 4.5 s
    clock = FakeClock(step_s=0.0001)

    class SlowSetupPluto(FakePluto):
        @FakePluto.rx_hardwaregain_chan0.setter
        def rx_hardwaregain_chan0(self, value):
            clock.sleep(2.5)
            FakePluto.rx_hardwaregain_chan0.fset(self, value)

    # Setup consumes 2.5 s and each TX overruns to 0.2 s, hitting the 4.5 s wall-clock deadline mid-run.
    radio = SlowSetupPluto(fastlock=True, on_tx=lambda _idx: clock.sleep(0.2))
    artifacts_dir = tmp_path / "artifacts"

    with pytest.raises(RuntimeError, match="time budget"):
        run_plan(job, radio=radio, artifacts_dir=artifacts_dir, clock=clock, sleep=clock.sleep)
    assert 1 <= len(radio.tx_calls) < 20
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert not list(artifacts_dir.iterdir())


def test_hardware_init_resets_filters_channels_chan1_rf_bw_tunes_before_gain_and_refreshes_lo(tmp_path):
    class ExtendedFakePluto(FakePluto):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.rx_dec8_filter_en = True
            self.tx_int8_filter_en = True
            self.rx_enabled_channels = [0, 1]
            self.tx_enabled_channels = [0, 1]
            self.tx_hardwaregain_chan1 = -5.0
            self.rx_rf_bandwidth = 200_000
            self.tx_rf_bandwidth = 200_000
            self.lo_reads: list[str] = []

        @property
        def rx_lo(self):
            self.lo_reads.append("rx")
            return self._rx_lo

        @rx_lo.setter
        def rx_lo(self, value):
            FakePluto.rx_lo.fset(self, value)

        @property
        def tx_lo(self):
            self.lo_reads.append("tx")
            return self._tx_lo

        @tx_lo.setter
        def tx_lo(self, value):
            FakePluto.tx_lo.fset(self, value)

    # 1. Resets dec8/int8/enabled_channels/chan1, sets rf_bandwidth, refreshes LO reads, tunes BEFORE raising tx_gain.
    radio = ExtendedFakePluto(fastlock=False)
    job = _make_job(channels=[915_000_000], schedule="i t0:p0", repeat=1)
    clock = FakeClock(step_s=0.00005)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True
    assert radio.rx_dec8_filter_en is False
    assert radio.tx_int8_filter_en is False
    assert radio.rx_enabled_channels == [0]
    assert radio.tx_enabled_channels == [0]
    assert radio.tx_hardwaregain_chan1 == MIN_TX_GAIN_DB
    assert radio.rx_rf_bandwidth == 2_000_000
    assert radio.tx_rf_bandwidth == 2_000_000
    assert "rx" in radio.lo_reads and "tx" in radio.lo_reads
    tx_lo_idx = next(i for i, ev in enumerate(radio.events) if ev == ("tx_lo", 915_000_000))
    tx_gain_raise_idx = next(i for i, ev in enumerate(radio.events) if ev == ("tx_gain", -15.0))
    assert tx_lo_idx < tx_gain_raise_idx

    # 2. Actual LO write error during FastLock setup is NOT swallowed into fallback or TX gain raise.
    radio_lo_err = FakePluto(fastlock=True)

    def broken_tx_lo(_self, _val):
        raise OSError("AD9361 synth unlock")

    radio_lo_err.__class__ = type("BrokenLoPluto", (FakePluto,), {"tx_lo": property(FakePluto.tx_lo.fget, broken_tx_lo)})
    with pytest.raises(OSError, match="synth unlock"):
        run_plan(job, radio=radio_lo_err, artifacts_dir=tmp_path / "artifacts2", clock=FakeClock(), sleep=lambda _: None)
    assert all(val == MIN_TX_GAIN_DB for name, val in radio_lo_err.events if name == "tx_gain")
    assert radio_lo_err.tx_calls == []


def test_final_slot_waits_for_playout_before_quiet_radio(tmp_path):
    job = _make_job(channels=[915_000_000], schedule="t0:p0", slot_period_us=65_536, repeat=1)
    clock = FakeClock(step_s=0.0001)
    tx_times: list[float] = []
    quiet_times: list[float] = []

    class TimedPluto(FakePluto):
        def tx(self, samples):
            if self._tx_gain > MIN_TX_GAIN_DB:
                tx_times.append(clock.now)
            super().tx(samples)

        def tx_destroy_buffer(self):
            if tx_times:
                quiet_times.append(clock.now)
            super().tx_destroy_buffer()

    radio = TimedPluto(fastlock=True)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True
    assert len(tx_times) == 1 and len(quiet_times) >= 1
    assert (quiet_times[0] - tx_times[0]) >= 0.065
    assert summary["duration_s"] >= 0.065


def test_csv_streams_to_temp_file_during_run_and_cleans_up_on_abort(tmp_path):
    artifacts_dir = tmp_path / "artifacts"
    seen_during_tx: list[list[str]] = []

    def inspect_dir(idx: int):
        if idx > 0:
            seen_during_tx.append(sorted(p.name for p in artifacts_dir.iterdir()))

    job = _make_job(channels=[915_000_000], schedule="t0:p0", repeat=3)
    radio = FakePluto(fastlock=True, on_tx=inspect_dir)
    clock = FakeClock(step_s=0.00005)
    summary = run_plan(job, radio=radio, artifacts_dir=artifacts_dir, clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True
    assert len(seen_during_tx) == 3
    # During execution, only a dot-prefixed temp file exists (never the final CSV).
    assert all(len(names) == 1 and names[0].startswith(".run-0001.csv.") for names in seen_during_tx)
    # After completion, only the final CSV exists.
    assert [p.name for p in artifacts_dir.iterdir()] == ["run-0001.csv"]

    # On mid-run failure, the streamed temp file is unlinked cleanly with no leftovers.
    artifacts_err = tmp_path / "artifacts_err"
    radio_fail = FakePluto(fastlock=True, fail_on_tx_call=2)
    with pytest.raises(OSError, match="injected TX hardware fault"):
        run_plan(job, radio=radio_fail, artifacts_dir=artifacts_err, clock=FakeClock(), sleep=lambda _: None)
    assert list(artifacts_err.iterdir()) == []


def test_quiet_radio_writes_gain_first_and_handles_pyadi_txbuf_guard():
    from remoterf_device_core.adapters.pluto_fastslot.worker import quiet_radio

    radio = FakePluto(fastlock=True)
    radio.tx_hardwaregain_chan0 = -10.0
    radio.events.clear()
    quiet_radio(radio)

    names = [ev[0] for ev in radio.events]
    assert radio.events[0] == ("tx_gain", MIN_TX_GAIN_DB)
    assert names.index("tx_gain") < names.index("disable_dds")
    assert names.index("disable_dds") < names.index("tx_cyclic_buffer")
    assert names.index("tx_cyclic_buffer") < names.index("tx_destroy_buffer")
    assert names.index("tx_destroy_buffer") < names.index("rx_destroy_buffer")

    # Simulate real pyadi-iio where tx_cyclic_buffer setter raises while _txbuf is non-None.
    class PyadiLikePluto(FakePluto):
        def __init__(self):
            super().__init__(fastlock=True)
            self._txbuf = object()

        @property
        def tx_cyclic_buffer(self):
            return self._tx_cyclic_buffer

        @tx_cyclic_buffer.setter
        def tx_cyclic_buffer(self, value):
            if self._txbuf:
                raise Exception("TX buffer already created")
            self._tx_cyclic_buffer = bool(value)
            self.events.append(("tx_cyclic_buffer", bool(value)))

        def tx_destroy_buffer(self):
            self._txbuf = None
            super().tx_destroy_buffer()

    pyadi_radio = PyadiLikePluto()
    pyadi_radio.tx_hardwaregain_chan0 = -15.0
    pyadi_radio.events.clear()
    quiet_radio(pyadi_radio)
    assert pyadi_radio.events[0] == ("tx_gain", MIN_TX_GAIN_DB)
    assert pyadi_radio._txbuf is None
    assert pyadi_radio.tx_cyclic_buffer is False
    py_names = [ev[0] for ev in pyadi_radio.events]
    assert py_names.index("tx_gain") < py_names.index("disable_dds") < py_names.index("tx_destroy_buffer")


def test_stop_request_writes_min_gain_first_within_200ms(tmp_path):
    from remoterf_device_core.adapters.pluto_fastslot.worker import _WorkerStopped

    gain_mute_ts: list[float] = []
    stop_flag = threading.Event()
    tx_started = threading.Event()

    class TimedStopPluto(FakePluto):
        def tx(self, samples):
            super().tx(samples)
            if self._tx_gain > MIN_TX_GAIN_DB:
                tx_started.set()

        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) == MIN_TX_GAIN_DB and stop_flag.is_set():
                gain_mute_ts.append(time.monotonic())

    radio = TimedStopPluto(fastlock=True)
    # 50 ms slot period -> worker is inside _sleep_until when stop triggers.
    job = _make_job(channels=[915_000_000], schedule="t0:p0 i", slot_period_us=50_000, repeat=40)
    exc_box: dict[str, BaseException] = {}
    t_done_box: list[float] = []

    def _run():
        try:
            run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", stop_check=stop_flag.is_set)
        except BaseException as exc:
            exc_box["exc"] = exc
        finally:
            t_done_box.append(time.monotonic())

    t = threading.Thread(target=_run, daemon=True)
    t.start()
    assert tx_started.wait(timeout=2.0)
    events_before_stop = len(radio.events)
    t_stop = time.monotonic()
    stop_flag.set()
    t.join(timeout=2.0)
    assert not t.is_alive()
    assert isinstance(exc_box.get("exc"), _WorkerStopped)
    assert gain_mute_ts
    gain_latency_s = gain_mute_ts[0] - t_stop
    teardown_latency_s = t_done_box[0] - t_stop
    assert gain_latency_s < 0.2, f"gain mute took {gain_latency_s:.4f}s >= 0.2s"
    assert teardown_latency_s < 0.5, f"full teardown took {teardown_latency_s:.4f}s >= 0.5s"

    # Assert teardown write order after stop: gain -89.75 written FIRST before DDS/cyclic/destroy.
    tail = radio.events[events_before_stop:]
    tail_names = [ev[0] for ev in tail]
    gain_idx = tail.index(("tx_gain", MIN_TX_GAIN_DB))
    assert gain_idx == 0
    assert gain_idx < tail_names.index("disable_dds")
    assert tail_names.index("disable_dds") < tail_names.index("tx_cyclic_buffer")
    assert tail_names.index("tx_cyclic_buffer") < tail_names.index("tx_destroy_buffer")


def test_slotted_runtime_duty_blocking_defense_in_depth(tmp_path, monkeypatch):
    from remoterf_device_core.adapters.pluto_fastslot import validator

    # Bypass static check only to prove the worker's runtime 100-slot ring independently blocks TX.
    monkeypatch.setattr(validator, "check_static_tx_duty", lambda *a, **kw: None)
    # Slotted runs must not load the PHY; other tests may already have imported it.
    monkeypatch.delitem(sys.modules, "remoterf_device_core.adapters.pluto_fastslot.phy", raising=False)
    # 102 slots: cap=2 -> slots 0, 1 TX; slots 2..99 blocked; slot 100 allowed again (slot 0 fell out);
    # slot 101 allowed again (slot 1 fell out).
    job = _make_job(
        channels=[915_000_000],
        schedule="t0:p0",
        repeat=102,
        slot_period_us=500,
        adapter_options={"tx_duty_max_per_100": 2},
    )
    radio = FakePluto(fastlock=True)
    clock = FakeClock(step_s=0.00002)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)

    assert summary["ok"] is True
    assert summary["slots"] == 102
    assert summary["tx_slots"] == 4
    assert summary["duty_blocked"] == 98
    assert len(radio.tx_calls) == 5  # 1 muted setup prime + 4 scheduled TX
    assert sum(c["tx_gain"] > MIN_TX_GAIN_DB for c in radio.tx_calls) == 4
    assert "remoterf_device_core.adapters.pluto_fastslot.phy" not in sys.modules

    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 102
    assert [rows[i]["kind"] for i in (0, 1, 2, 99, 100, 101)] == ["tx", "tx", "idle", "idle", "tx", "tx"]
    assert [rows[i]["reason"] for i in (0, 1, 2, 99, 100, 101)] == ["", "", "duty_blocked", "duty_blocked", "", ""]


def test_start_at_unix_ms_aligns_and_stop_while_waiting_keeps_radio_quiet(tmp_path):
    from remoterf_device_core.adapters.pluto_fastslot.worker import _WorkerStopped

    # 1. Deterministic future alignment with synced monotonic/wall clock.
    base_wall = 1_750_000_000.0
    clock = FakeClock(step_s=0.0001)
    start_clock = clock.now

    def fake_wall() -> float:
        return base_wall + (clock.now - start_clock)

    target_ms = int((base_wall + 0.15) * 1000)
    tx_wall_times: list[float] = []
    gain_raise_wall_times: list[float] = []

    class WallRecordingPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                gain_raise_wall_times.append(fake_wall())

        def tx(self, samples):
            if self._tx_gain > MIN_TX_GAIN_DB:
                tx_wall_times.append(fake_wall())
            super().tx(samples)

    job = _make_job(
        channels=[915_000_000],
        schedule="t0:p0 i",
        repeat=1,
        slot_period_us=1000,
        start_at_unix_ms=target_ms,
        wall_clock=fake_wall,
    )
    radio = WallRecordingPluto(fastlock=True)
    summary = run_plan(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "artifacts",
        clock=clock,
        wall_clock=fake_wall,
        sleep=clock.sleep,
    )
    assert summary["ok"] is True
    assert gain_raise_wall_times and gain_raise_wall_times[0] >= target_ms / 1000.0
    assert tx_wall_times and tx_wall_times[0] >= target_ms / 1000.0
    assert summary["start_error_us"] is not None
    assert abs(summary["start_error_us"]) < 2000.0

    # 2. Stop while waiting for start_at_unix_ms keeps radio completely quiet (never raises TX gain!).
    clock2 = FakeClock(step_s=0.0001)
    start_clock2 = clock2.now
    wall2 = lambda: base_wall + (clock2.now - start_clock2)
    target_ms2 = int((base_wall + 5.0) * 1000)
    stop_flag = [False]

    def stop_during_wait(dt: float):
        clock2.sleep(dt)
        if clock2.now - start_clock2 >= 0.03:
            stop_flag[0] = True

    job2 = _make_job(
        channels=[915_000_000],
        schedule="t0:p0",
        repeat=1,
        start_at_unix_ms=target_ms2,
        wall_clock=wall2,
    )
    radio2 = FakePluto(fastlock=True)
    with pytest.raises(_WorkerStopped):
        run_plan(
            job2,
            radio=radio2,
            artifacts_dir=tmp_path / "artifacts2",
            clock=clock2,
            wall_clock=wall2,
            sleep=stop_during_wait,
            stop_check=lambda: stop_flag[0],
        )
    assert len(radio2.tx_calls) == 1
    assert radio2.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio2.tx_calls[0]["samples"] == 0)
    assert all(val == MIN_TX_GAIN_DB for name, val in radio2.events if name == "tx_gain")
    assert radio2.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert not (tmp_path / "artifacts2").exists() or not list((tmp_path / "artifacts2").iterdir())


def test_start_alignment_two_stage_sleep_and_sub_500us_accuracy(tmp_path):
    from remoterf_device_core.adapters.pluto_fastslot.worker import (
        MAX_SLEEP_SLICE_S,
        START_ALIGN_FINE_SLEEP_S,
        _WorkerStopped,
    )

    # 1. Deterministic clock: coarse sleeps (<= 10 ms) down to ~3 ms before target, then short
    # fine sleeps (<= 0.5 ms), landing well within < 500 us while radio stays quiet until target.
    base_wall = 1_750_000_000.0
    clock = FakeClock(step_s=0.00001)
    start_clock = clock.now
    wall = lambda: base_wall + (clock.now - start_clock)
    target_ms = int((base_wall + 0.035) * 1000)

    recorded_sleeps: list[tuple[float, float]] = []

    def tracking_sleep(dt: float) -> None:
        rem_before = (target_ms / 1000.0) - wall()
        recorded_sleeps.append((rem_before, dt))
        clock.sleep(dt)

    job = _make_job(
        channels=[915_000_000],
        schedule="t0:p0",
        repeat=1,
        slot_period_us=1000,
        start_at_unix_ms=target_ms,
        wall_clock=wall,
    )
    radio = FakePluto(fastlock=True)
    summary = run_plan(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "det_art",
        clock=clock,
        wall_clock=wall,
        sleep=tracking_sleep,
    )
    assert summary["ok"] is True
    assert summary["start_error_us"] is not None
    assert abs(summary["start_error_us"]) < 500.0

    # Verify coarse phase (>= 2 slices of ~10 ms) followed by fine phase (slices <= 0.5 ms inside last 3 ms).
    wait_sleeps = [(rem, dt) for rem, dt in recorded_sleeps if rem > 0.0]
    coarse = [dt for rem, dt in wait_sleeps if rem > 0.0031]
    fine = [dt for rem, dt in wait_sleeps if 0.0 < rem <= 0.0031]
    assert coarse and all(dt <= MAX_SLEEP_SLICE_S + 1e-9 for dt in coarse)
    assert any(dt >= 0.009 for dt in coarse)
    assert len(fine) >= 3
    assert all(dt <= START_ALIGN_FINE_SLEEP_S + 1e-9 for dt in fine)

    # 2. Real wall clock: coarse sleeps + fine sleeps + final spin achieve < 500 us error on FakePluto.
    errors_us: list[float] = []
    for idx in range(3):
        real_target_ms = int((time.time() + 0.035) * 1000)
        gain_wall: list[float] = []

        class RealWallPluto(FakePluto):
            @FakePluto.tx_hardwaregain_chan0.setter
            def tx_hardwaregain_chan0(self, value):
                FakePluto.tx_hardwaregain_chan0.fset(self, value)
                if float(value) > MIN_TX_GAIN_DB:
                    gain_wall.append(time.time())

        real_radio = RealWallPluto(fastlock=True)
        real_job = _make_job(
            channels=[915_000_000],
            schedule="t0:p0",
            repeat=1,
            slot_period_us=1000,
            start_at_unix_ms=real_target_ms,
        )
        res = run_plan(real_job, radio=real_radio, artifacts_dir=tmp_path / f"real_art_{idx}")
        assert res["ok"] is True
        assert gain_wall and gain_wall[0] >= (real_target_ms / 1000.0) - 0.0001
        assert res["start_error_us"] is not None
        errors_us.append(abs(res["start_error_us"]))
    assert float(np.median(errors_us)) < 500.0, f"median start error {errors_us} >= 500 us"

    # 3. Stop triggered inside the final < 3 ms approach still aborts cleanly with radio quiet.
    clock3 = FakeClock(step_s=0.00001)
    start_clock3 = clock3.now
    wall3 = lambda: base_wall + (clock3.now - start_clock3)
    target_ms3 = int((base_wall + 0.025) * 1000)
    stop_flag3 = [False]

    def stop_in_fine_window(dt: float) -> None:
        clock3.sleep(dt)
        if (target_ms3 / 1000.0) - wall3() <= 0.002:
            stop_flag3[0] = True

    job3 = _make_job(
        channels=[915_000_000],
        schedule="t0:p0",
        repeat=1,
        slot_period_us=1000,
        start_at_unix_ms=target_ms3,
        wall_clock=wall3,
    )
    radio3 = FakePluto(fastlock=True)
    with pytest.raises(_WorkerStopped):
        run_plan(
            job3,
            radio=radio3,
            artifacts_dir=tmp_path / "fine_stop",
            clock=clock3,
            wall_clock=wall3,
            sleep=stop_in_fine_window,
            stop_check=lambda: stop_flag3[0],
        )
    assert len(radio3.tx_calls) == 1
    assert radio3.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio3.tx_calls[0]["samples"] == 0)
    assert all(val == MIN_TX_GAIN_DB for name, val in radio3.events if name == "tx_gain")


def test_p1_slotted_per_direction_fastlock_recalls_r_t_l_and_safety(tmp_path):
    """P1 regression (slotted): r/t/l tokens recall only the direction used; LBT recalls RX then TX."""
    quiet_rx = np.zeros(512, dtype=np.complex128)
    loud_rx = np.full(512, 200.0 + 0j, dtype=np.complex128)
    channels = [910_000_000, 914_000_000, 918_000_000, 922_000_000]
    job = _make_job(
        channels=channels,
        schedule="r1 t2:p0 r1 l3:p0 l0:p0",
        repeat=1,
        lbt_threshold_db=-60.0,
        adapter_options={"tx_duty_max_per_100": 100},
    )

    op_log: list[tuple[str, object]] = []
    cur_tx_profile = [None]

    class OrderedFastLockPluto(FakePluto):
        def __init__(self, **kw):
            super().__init__(**kw)
            rx_ch = self._ctrl.find_channel("altvoltage0", True)
            tx_ch = self._ctrl.find_channel("altvoltage1", True)
            orig_rx = rx_ch.attrs["fastlock_recall"]
            orig_tx = tx_ch.attrs["fastlock_recall"]

            class LoggingRecall:
                def __init__(self, orig, label, is_tx):
                    self._orig = orig
                    self._label = label
                    self._is_tx = is_tx

                @property
                def value(self):
                    return self._orig.value

                @value.setter
                def value(self, val):
                    self._orig.value = val
                    if self._is_tx:
                        cur_tx_profile[0] = str(val)
                    op_log.append((self._label, str(val)))

            rx_ch.attrs["fastlock_recall"] = LoggingRecall(orig_rx, "rx_recall", False)
            tx_ch.attrs["fastlock_recall"] = LoggingRecall(orig_tx, "tx_recall", True)

        def rx(self):
            op_log.append(("rx", None))
            return super().rx()

        def tx(self, samples):
            op_log.append(("tx", cur_tx_profile[0]))
            super().tx(samples)

    radio = OrderedFastLockPluto(
        fastlock=True,
        rx_queue=[np.zeros(512, dtype=np.complex128), quiet_rx, quiet_rx, quiet_rx, loud_rx],  # setup RX prime + 4 RX/LBT slots
    )
    clock = FakeClock(step_s=0.00005)
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)

    assert summary["ok"] is True
    assert summary["fastlock"] is True
    assert summary["tx_slots"] == 2
    assert summary["rx_slots"] == 4
    assert summary["lbt_deferrals"] == 1

    # Startup tunes both RX and TX to initial channel 1 and primes TX (muted) and RX buffers before TX gain is raised.
    # Slot 0 (r1): RX already on 1 -> 0 recalls -> rx
    # Slot 1 (t2:p0): ONLY tx_recall("2") -> tx on profile "2"
    # Slot 2 (r1): RX STILL on 1 -> 0 recalls -> rx
    # Slot 3 (l3:p0 quiet): lbt_rx ONLY rx_recall("3") -> rx; then lbt_tx ONLY tx_recall("3") -> tx on "3"
    # Slot 5 (l0:p0 loud): lbt_rx ONLY rx_recall("0") -> rx; lbt_defer -> NO tx_recall!
    assert op_log == [
        ("rx_recall", "1"),
        ("tx_recall", "1"),
        ("tx", "1"),
        ("rx", None),
        ("rx", None),
        ("tx_recall", "2"),
        ("tx", "2"),
        ("rx", None),
        ("rx_recall", "3"),
        ("rx", None),
        ("tx_recall", "3"),
        ("tx", "3"),
        ("rx_recall", "0"),
        ("rx", None),
    ]

    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["kind"] for r in rows] == ["rx", "tx", "rx", "lbt_rx", "lbt_tx", "lbt_rx", "lbt_defer"]
    assert float(rows[0]["retune_us"]) == 0.0
    assert float(rows[1]["retune_us"]) > 0.0
    assert float(rows[2]["retune_us"]) == 0.0
    assert float(rows[3]["retune_us"]) > 0.0
    assert float(rows[4]["retune_us"]) > 0.0
    assert float(rows[5]["retune_us"]) > 0.0
    assert float(rows[6]["retune_us"]) == 0.0


def test_p2_slotted_gc_disabled_in_slot_loop_and_restored_on_error(tmp_path):
    """P2 regression (slotted): GC disabled inside slot loop and restored on normal/error exits."""
    import gc

    was_enabled = gc.isenabled()
    gc.enable()
    try:
        observed_normal: list[bool] = []

        class GcCheckPluto(FakePluto):
            def tx(self, samples):
                if self._tx_gain > MIN_TX_GAIN_DB:
                    observed_normal.append(gc.isenabled())
                super().tx(samples)

            def rx(self):
                if self._tx_gain > MIN_TX_GAIN_DB:
                    observed_normal.append(gc.isenabled())
                return super().rx()

        job = _make_job(schedule="t0:p0 r1", repeat=1)
        clock = FakeClock(step_s=0.00005)
        res = run_plan(job, radio=GcCheckPluto(fastlock=True), artifacts_dir=tmp_path / "ok", clock=clock, sleep=clock.sleep)
        assert res["ok"] is True
        assert observed_normal == [False, False]
        assert gc.isenabled() is True

        # Injected hardware error inside slot loop must still restore GC.
        observed_err: list[bool] = []

        class GcErrPluto(FakePluto):
            def tx(self, samples):
                if self._tx_gain > MIN_TX_GAIN_DB:
                    observed_err.append(gc.isenabled())
                super().tx(samples)

        with pytest.raises(OSError, match="injected TX hardware fault"):
            run_plan(
                job,
                radio=GcErrPluto(fastlock=True, fail_on_tx_call=1),
                artifacts_dir=tmp_path / "err",
                clock=FakeClock(step_s=0.00005),
                sleep=lambda _: None,
            )
        assert observed_err == [False]
        assert gc.isenabled() is True

        # Caller with GC already disabled keeps GC disabled on return.
        gc.disable()
        res_off = run_plan(
            job,
            radio=FakePluto(fastlock=True),
            artifacts_dir=tmp_path / "off",
            clock=FakeClock(step_s=0.00005),
            sleep=lambda _: None,
        )
        assert res_off["ok"] is True
        assert gc.isenabled() is False
    finally:
        if was_enabled:
            gc.enable()
        else:
            gc.disable()


def test_h3_1_persistent_time_based_duty_cap_across_back_to_back_runs(tmp_path):
    """H3-1 regression: back-to-back slotted runs on one worker cannot exceed cap; gaps age out bursts."""
    opts = {"tx_duty_max_per_100": 5}
    startup_spec = _make_job(
        channels=[915_000_000],
        schedule="t0:p0",
        repeat=5,
        slot_period_us=1000,
        adapter_options=opts,
    )
    write_json_atomic(tmp_path / "worker.json", startup_spec)
    radio = FakePluto(fastlock=True)
    clock = FakeClock(step_s=0.00001)

    # Queue run 1 and run 2 immediately back-to-back (both pass static check: 5 <= 5).
    for idx in (1, 2):
        stem = f"run-{idx:04d}"
        job = _make_job(
            channels=[915_000_000],
            schedule="t0:p0",
            repeat=5,
            slot_period_us=1000,
            job_id=stem,
            artifact_name=f"{stem}.csv",
            adapter_options=opts,
        )
        write_json_atomic(tmp_path / "jobs" / f"{stem}.json", job)

    phase = [0]

    def controlled_sleep(dt: float) -> None:
        clock.sleep(dt)
        # Once run-0001 and run-0002 both finish, advance clock past 100 * 1 ms (100 ms) idle gap
        # and enqueue run-0003; once run-0003 finishes, stop the worker cleanly.
        if phase[0] == 0 and (tmp_path / "results" / "run-0002.json").exists():
            phase[0] = 1
            clock.sleep(0.110)  # 110 ms idle gap > 100 ms duty window
            job3 = _make_job(
                channels=[915_000_000],
                schedule="t0:p0",
                repeat=5,
                slot_period_us=1000,
                job_id="run-0003",
                artifact_name="run-0003.csv",
                adapter_options=opts,
            )
            write_json_atomic(tmp_path / "jobs" / "run-0003.json", job3)
        elif phase[0] == 1 and (tmp_path / "results" / "run-0003.json").exists():
            phase[0] = 2
            (tmp_path / "stop").write_text("stop\n", encoding="utf-8")

    rc = run_worker_loop(
        tmp_path,
        radio=radio,
        poll_interval_s=0.002,
        clock=clock,
        sleep=controlled_sleep,
    )
    assert rc == 0

    res1 = json.loads((tmp_path / "results" / "run-0001.json").read_text(encoding="utf-8"))
    res2 = json.loads((tmp_path / "results" / "run-0002.json").read_text(encoding="utf-8"))
    res3 = json.loads((tmp_path / "results" / "run-0003.json").read_text(encoding="utf-8"))

    # Run 1 uses all 5 bursts in the 100 ms window.
    assert res1["ok"] is True and res1["tx_slots"] == 5 and res1["duty_blocked"] == 0
    # Run 2 starts immediately (< 100 ms after run 1's bursts): ALL 5 TX slots must be blocked!
    assert res2["ok"] is True and res2["tx_slots"] == 0 and res2["duty_blocked"] == 5
    # After 110 ms idle gap (> 100 * 1 ms window), Run 3's bursts are allowed again.
    assert res3["ok"] is True and res3["tx_slots"] == 5 and res3["duty_blocked"] == 0
    assert len(radio.tx_calls) == 13  # 3 muted setup primes + 10 scheduled TX bursts
    assert sum(c["tx_gain"] > MIN_TX_GAIN_DB for c in radio.tx_calls) == 10

    with (tmp_path / "artifacts" / "run-0002.csv").open(encoding="utf-8") as fh:
        rows2 = list(csv.DictReader(fh))
    assert len(rows2) == 5
    assert all(r["kind"] == "idle" and r["reason"] == "duty_blocked" for r in rows2)


def test_h3_3_slotted_stalled_loop_skips_late_slots_without_tx_bunching(tmp_path):
    """H3-3 regression: stalled slotted loop skips >1-period-late slots with late_skip instead of bunching TX."""
    clock = FakeClock(step_s=0.00001)
    tx_times: list[float] = []

    def stall_first_tx(idx: int) -> None:
        if idx == 0:
            return  # muted setup prime
        tx_times.append(clock.now)
        if idx == 1:
            # Stall 45 ms inside slot 0 of a 10 ms slot period -> slots 1, 2, 3 are >1 period late.
            clock.sleep(0.045)

    radio = FakePluto(fastlock=True, on_tx=stall_first_tx)
    job = _make_job(
        channels=[915_000_000],
        schedule="t0:p0",
        repeat=10,
        slot_period_us=10_000,
        adapter_options={"tx_duty_max_per_100": 100},
    )
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts", clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True
    assert summary["slots"] == 10
    assert summary["late_skipped"] == 3
    assert summary["tx_slots"] == 7
    assert len(radio.tx_calls) == 8  # 1 muted setup prime + 7 scheduled TX

    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 10
    assert [int(r["slot"]) for r in rows] == list(range(10))
    assert [r["kind"] for r in rows] == ["tx", "idle", "idle", "idle", "tx", "tx", "tx", "tx", "tx", "tx"]
    assert [r["reason"] for r in rows] == [
        "", "late_skip", "late_skip", "late_skip", "", "", "", "", "", ""
    ]
    # After skipping to slot 4 (at t=45 ms), subsequent TXs are spaced on schedule (never bunched back-to-back).
    assert (tx_times[1] - tx_times[0]) >= 0.044
    for prev_t, next_t in zip(tx_times[2:], tx_times[3:]):
        assert (next_t - prev_t) >= 0.009

    # LBT safety: if lbt_rx (slot 2) is skipped as late_skip and we land on lbt_tx (slot 3),
    # slot 3 MUST defer instead of transmitting without listening.
    clock_lbt = FakeClock(step_s=0.00001)
    quiet = np.zeros(512, dtype=np.complex128)
    radio_lbt = FakePluto(
        fastlock=True,
        rx_queue=[quiet, quiet, quiet],
        on_tx=lambda idx: clock_lbt.sleep(0.025) if idx == 1 else None,
    )
    job_lbt = _make_job(
        channels=[915_000_000],
        schedule="l0:p0",
        repeat=3,  # 6 slots: 0=lbt_rx, 1=lbt_tx (stalls 25ms -> skips slot 2), 3=lbt_tx (must defer), 4=lbt_rx, 5=lbt_tx
        slot_period_us=10_000,
        adapter_options={"tx_duty_max_per_100": 100},
    )
    summary_lbt = run_plan(
        job_lbt, radio=radio_lbt, artifacts_dir=tmp_path / "artifacts_lbt", clock=clock_lbt, sleep=clock_lbt.sleep
    )
    assert summary_lbt["slots"] == 6
    assert summary_lbt["late_skipped"] == 1
    assert summary_lbt["lbt_deferrals"] == 1
    assert summary_lbt["tx_slots"] == 2
    with (tmp_path / "artifacts_lbt" / "run-0001.csv").open(encoding="utf-8") as fh:
        lbt_rows = list(csv.DictReader(fh))
    assert [r["kind"] for r in lbt_rows] == ["lbt_rx", "lbt_tx", "idle", "lbt_defer", "lbt_rx", "lbt_tx"]
    assert lbt_rows[2]["reason"] == "late_skip"


def test_new1_slotted_start_at_anchors_after_gain_raise_and_skips_redundant_rx_mute(tmp_path):
    """NEW-1 regression (slotted): start_error_us & t_run_start follow gain write; RX-only skips redundant mute."""
    # 1. Slow iiod TX gain write (1.5 ms): start_error_us must include the gain-write latency,
    # and slot 0 must NOT falsely overrun a tight 2 ms slot period.
    base_wall = 1_750_000_000.0
    clock = FakeClock(step_s=0.00001)
    start_clock = clock.now
    wall = lambda: base_wall + (clock.now - start_clock)
    target_ms = int((base_wall + 0.030) * 1000)

    class SlowGainPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            if float(value) > MIN_TX_GAIN_DB:
                clock.sleep(0.0015)  # simulate 1.5 ms iiod RPC
            FakePluto.tx_hardwaregain_chan0.fset(self, value)

    job_tx = _make_job(
        channels=[915_000_000],
        schedule="t0:p0 i",
        repeat=1,
        slot_period_us=2000,
        start_at_unix_ms=target_ms,
        wall_clock=wall,
    )
    radio_tx = SlowGainPluto(fastlock=True)
    res_tx = run_plan(
        job_tx,
        radio=radio_tx,
        artifacts_dir=tmp_path / "new1_tx",
        clock=clock,
        wall_clock=wall,
        sleep=clock.sleep,
    )
    assert res_tx["ok"] is True
    assert res_tx["start_error_us"] is not None
    assert res_tx["start_error_us"] >= 1400.0, f"expected >= 1400 us after 1.5 ms gain RPC, got {res_tx['start_error_us']}"
    assert res_tx["overruns"] == 0

    # 2. RX-only run with start_at_unix_ms performs NO redundant MIN_TX_GAIN_DB write after the wait.
    clock_rx = FakeClock(step_s=0.00001)
    start_clock_rx = clock_rx.now
    wall_rx = lambda: base_wall + (clock_rx.now - start_clock_rx)
    target_ms_rx = int((base_wall + 0.025) * 1000)

    radio_rx = FakePluto(fastlock=True)
    events_in_wait: list[int] = []

    def spy_sleep(dt: float) -> None:
        if wall_rx() < target_ms_rx / 1000.0:
            events_in_wait.append(len(radio_rx.events))
        clock_rx.sleep(dt)

    job_rx = _make_job(
        channels=[915_000_000],
        schedule="r0 i",
        repeat=1,
        slot_period_us=2000,
        start_at_unix_ms=target_ms_rx,
        wall_clock=wall_rx,
    )
    res_rx = run_plan(
        job_rx,
        radio=radio_rx,
        artifacts_dir=tmp_path / "new1_rx",
        clock=clock_rx,
        wall_clock=wall_rx,
        sleep=spy_sleep,
    )
    assert res_rx["ok"] is True
    assert events_in_wait
    wait_end_idx = events_in_wait[-1]
    slot_rx_idx = next(
        i for i, ev in enumerate(radio_rx.events) if i >= wait_end_idx and ev[0] == "rx"
    )
    post_wait_before_rx = radio_rx.events[wait_end_idx:slot_rx_idx]
    assert not any(ev[0] == "tx_gain" for ev in post_wait_before_rx), (
        f"unexpected redundant tx_gain write after start_at wait: {post_wait_before_rx}"
    )


def test_setup_parks_tx_lo_before_rate_change_and_skips_unchanged_rate(tmp_path):
    """A sample-rate write re-runs AD9361 calibrations that radiate at the current TX LO:
    the TX LO goes to a validated channel first, and an already-correct rate is not rewritten
    on a fresh reconnect (exact or clock-quantized readback)."""
    job = _make_job(channels=[915_000_000, 915_200_000], schedule="r0 r1", repeat=1)
    clock = FakeClock(step_s=0.00005)

    radio1 = FakePluto(fastlock=True)
    radio1._sample_rate = 30_720_000  # cold-boot default
    assert run_plan(job, radio=radio1, artifacts_dir=tmp_path / "a1", clock=clock, sleep=clock.sleep)["ok"] is True
    rate_idx = radio1.events.index(("sample_rate", 2_000_000))
    assert ("tx_lo", 915_000_000) in radio1.events[:rate_idx]

    # Fresh fake instance per run simulates reconnect at exact 2_000_000 and quantized 1_999_999.
    radio2 = FakePluto(fastlock=True)
    radio2._sample_rate = 2_000_000
    assert run_plan(job, radio=radio2, artifacts_dir=tmp_path / "a2", clock=clock, sleep=clock.sleep)["ok"] is True
    assert not [ev for ev in radio2.events if ev[0] == "sample_rate"]

    radio3 = FakePluto(fastlock=True)
    radio3._sample_rate = 1_999_999  # clock-quantized readback seen on a PoE Pluto
    assert run_plan(job, radio=radio3, artifacts_dir=tmp_path / "a3", clock=clock, sleep=clock.sleep)["ok"] is True
    assert not [ev for ev in radio3.events if ev[0] == "sample_rate"]


def test_start_at_anchors_slot_grid_despite_slow_tx_gain_write(tmp_path):
    """Two radios started with one start_at_unix_ms must share one slot grid: a slow TX gain
    write (a network attribute write on a PoE Pluto) must not shift the TX radio's slots."""
    base_wall = 1_750_000_000.0
    clock = FakeClock(step_s=0.00001)
    start_clock = clock.now

    def fake_wall() -> float:
        return base_wall + (clock.now - start_clock)

    target_ms = int((base_wall + 0.15) * 1000)
    tx_wall_times: list[float] = []

    class SlowGainPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                clock.now += 0.003  # 3 ms gain write

        def tx(self, samples):
            if self._tx_gain > MIN_TX_GAIN_DB:
                tx_wall_times.append(fake_wall())
            super().tx(samples)

    job = _make_job(channels=[915_000_000], schedule="i t0:p0 i i t0:p0", repeat=1, slot_period_us=10_000,
                    start_at_unix_ms=target_ms, wall_clock=fake_wall)
    summary = run_plan(job, radio=SlowGainPluto(fastlock=True), artifacts_dir=tmp_path / "a",
                       clock=clock, wall_clock=fake_wall, sleep=clock.sleep)
    assert summary["ok"] is True
    assert summary["start_error_us"] >= 3000.0  # late by the gain write...
    start = target_ms / 1000.0
    # ...but the TX slots (1 and 4) still start on the shared grid, not 3 ms later.
    assert [round((t - start) * 1000.0, 1) for t in tx_wall_times] == [10.0, 40.0]


def test_f1_slotted_tx_buffer_prime_order_and_rx_only_no_tx(tmp_path):
    """F1: TX-capable slotted runs push one muted zero buffer of slot_samples during setup; RX-only never calls tx()."""
    from remoterf_device_core.adapters.pluto_fastslot.worker import _WorkerStopped

    call_log: list[tuple] = []

    class OrderPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            call_log.append(("tx_gain", float(value)))

        def tx(self, samples):
            call_log.append((
                "tx",
                len(samples),
                samples.dtype,
                bool(np.all(samples == 0)),
                self._tx_gain,
            ))
            super().tx(samples)

    # 1. TX-capable job: muted zero prime happens after FastLock setup and before gain raise & scheduled TX.
    radio = OrderPluto(fastlock=True)
    job_tx = _make_job(channels=[915_000_000, 920_000_000], schedule="t0:p0 r1", slot_samples=1024, repeat=1)
    clock = FakeClock(step_s=0.00005)
    summary = run_plan(job_tx, radio=radio, artifacts_dir=tmp_path / "f1_tx", clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True
    assert summary["tx_slots"] == 1
    assert len(radio.tx_calls) == 2

    # Prime is a complex64 all-zero buffer of length slot_samples at MIN_TX_GAIN_DB, before gain raise & scheduled TX.
    prime_ev = ("tx", 1024, np.dtype(np.complex64), True, MIN_TX_GAIN_DB)
    gain_raise_ev = ("tx_gain", -15.0)
    sched_tx_ev = ("tx", 1024, np.dtype(np.complex64), False, -15.0)
    assert prime_ev in call_log
    assert gain_raise_ev in call_log
    assert sched_tx_ev in call_log
    assert call_log.index(prime_ev) < call_log.index(gain_raise_ev) < call_log.index(sched_tx_ev)
    # FastLock setup finished before the prime (tx_lo writes for FastLock precede the prime event in radio.events).
    last_fl_lo_idx = max(i for i, ev in enumerate(radio.events) if ev[0] == "tx_lo")
    first_tx_idx = next(i for i, ev in enumerate(radio.events) if ev[0] == "tx")
    first_gain_raise_idx = radio.events.index(("tx_gain", -15.0))
    assert last_fl_lo_idx < first_tx_idx < first_gain_raise_idx

    # 2. Stop triggered during the prime aborts before raising TX gain or running slot 0.
    stop_flag = [False]
    radio_stop = FakePluto(fastlock=True, on_tx=lambda _idx: stop_flag.__setitem__(0, True))
    with pytest.raises(_WorkerStopped):
        run_plan(
            job_tx,
            radio=radio_stop,
            artifacts_dir=tmp_path / "f1_stop",
            clock=FakeClock(step_s=0.00005),
            sleep=lambda _: None,
            stop_check=lambda: stop_flag[0],
        )
    assert len(radio_stop.tx_calls) == 1
    assert all(val == MIN_TX_GAIN_DB for name, val in radio_stop.events if name == "tx_gain")

    # 3. RX-only schedule makes NO tx() call (even when device limits allow TX).
    radio_rx = FakePluto(fastlock=True)
    job_rx = _make_job(channels=[915_000_000], schedule="r0 i", slot_samples=1024, repeat=1)
    summary_rx = run_plan(job_rx, radio=radio_rx, artifacts_dir=tmp_path / "f1_rx", clock=FakeClock(step_s=0.00005), sleep=lambda _: None)
    assert summary_rx["ok"] is True
    assert radio_rx.tx_calls == []


def test_r1_slotted_slot0_late_skip_real_start_us_and_backward_step(tmp_path):
    """R1: slotted slot 0 goes through _sleep_until and late_skip; logs real start_us and waits on negative lateness."""
    base_wall = 1_750_000_000.0

    # 1. Worker late by > 1 period (25 ms on 10 ms slots) with slot 0 = TX -> slot 0 is late_skip, NO scheduled tx().
    clock1 = FakeClock(step_s=0.00001)
    start_c1 = clock1.now
    wall1 = lambda: base_wall + (clock1.now - start_c1)
    target_ms1 = int((base_wall + 0.050) * 1000)

    class VeryLateGainPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                clock1.now += 0.025  # 25 ms late (> 10 ms period)

    radio1 = VeryLateGainPluto(fastlock=True)
    job1 = _make_job(
        channels=[915_000_000],
        schedule="t0:p0 r0 r0 r0",
        repeat=1,
        slot_period_us=10_000,
        start_at_unix_ms=target_ms1,
        wall_clock=wall1,
    )
    res1 = run_plan(job1, radio=radio1, artifacts_dir=tmp_path / "r1_late", clock=clock1, wall_clock=wall1, sleep=clock1.sleep)
    assert res1["ok"] is True
    assert res1["tx_slots"] == 0
    assert res1["late_skipped"] == 2
    assert res1["rx_slots"] == 2
    # Only the muted setup prime ran; slot 0 NEVER transmitted!
    assert sum(c["tx_gain"] > MIN_TX_GAIN_DB for c in radio1.tx_calls) == 0
    with (tmp_path / "r1_late" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows1 = list(csv.DictReader(fh))
    assert [r["kind"] for r in rows1] == ["idle", "idle", "rx", "rx"]
    assert [r["reason"] for r in rows1] == ["late_skip", "late_skip", "", ""]
    assert float(rows1[0]["start_us"]) >= 24_000.0

    # 2. Slightly late worker (< 1 period: 3 ms on 10 ms slots) transmits slot 0 and logs real start_us (~3000 us).
    clock2 = FakeClock(step_s=0.00001)
    start_c2 = clock2.now
    wall2 = lambda: base_wall + (clock2.now - start_c2)
    target_ms2 = int((base_wall + 0.050) * 1000)

    class SlightlyLateGainPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                clock2.now += 0.003  # 3 ms late (< 10 ms period)

    radio2 = SlightlyLateGainPluto(fastlock=True)
    job2 = _make_job(
        channels=[915_000_000],
        schedule="t0:p0 r0",
        repeat=1,
        slot_period_us=10_000,
        start_at_unix_ms=target_ms2,
        wall_clock=wall2,
    )
    res2 = run_plan(job2, radio=radio2, artifacts_dir=tmp_path / "r1_slight", clock=clock2, wall_clock=wall2, sleep=clock2.sleep)
    assert res2["ok"] is True
    assert res2["tx_slots"] == 1
    assert res2["late_skipped"] == 0
    assert sum(c["tx_gain"] > MIN_TX_GAIN_DB for c in radio2.tx_calls) == 1
    with (tmp_path / "r1_slight" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows2 = list(csv.DictReader(fh))
    assert [r["kind"] for r in rows2] == ["tx", "rx"]
    assert [r["reason"] for r in rows2] == ["", ""]
    assert float(rows2[0]["start_us"]) >= 2900.0
    assert float(rows2[1]["start_us"]) == pytest.approx(10_000.0, abs=200.0)

    # 3. Negative lateness from a backward wall-clock step waits for the shared start instead of firing slot 0 early.
    clock3 = FakeClock(step_s=0.00001)
    start_c3 = clock3.now
    wall_offset = [0.0]
    wall3 = lambda: base_wall + (clock3.now - start_c3) + wall_offset[0]
    target_ms3 = int((base_wall + 0.050) * 1000)
    op_times: list[float] = []

    class StepBackPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                wall_offset[0] = -0.005  # backward NTP step of 5 ms right before anchor read

        def tx(self, samples):
            if self._tx_gain > MIN_TX_GAIN_DB:
                op_times.append(clock3.now)
            super().tx(samples)

        def rx(self):
            if self._tx_gain > MIN_TX_GAIN_DB:
                op_times.append(clock3.now)
            return super().rx()

    radio3 = StepBackPluto(fastlock=True)
    job3 = _make_job(
        channels=[915_000_000],
        schedule="t0:p0 r0",
        repeat=1,
        slot_period_us=10_000,
        start_at_unix_ms=target_ms3,
        wall_clock=wall3,
    )
    res3 = run_plan(job3, radio=radio3, artifacts_dir=tmp_path / "r1_back", clock=clock3, wall_clock=wall3, sleep=clock3.sleep)
    assert res3["ok"] is True
    assert res3["start_error_us"] < -4000.0
    assert len(op_times) == 2
    # Slot 0 waited the 5 ms before transmitting, so slot 1 RX is ~10 ms after slot 0 TX (not ~15 ms).
    assert (op_times[1] - op_times[0]) == pytest.approx(0.010, abs=0.0005)


def test_r5_r6_r7_setup_bandwidth_park_order_tolerance_readback_and_stop_checks(tmp_path):
    """R5/R6/R7: bandwidth park order, skip unchanged, tolerance/exception readback, post-rate BW check, stop & tx_lo readback."""
    from remoterf_device_core.adapters.pluto_fastslot.worker import _WorkerStopped

    class BwFakePluto(FakePluto):
        def __init__(
            self,
            *,
            rx_bw: int = 2_000_000,
            tx_bw: int = 2_000_000,
            on_rate_set=None,
            on_rx_bw_set=None,
            tx_lo_readback=None,
            raise_get: set[str] | None = None,
            **kw,
        ):
            super().__init__(**kw)
            self._rx_bw = rx_bw
            self._tx_bw = tx_bw
            self._on_rate_set = on_rate_set
            self._on_rx_bw_set = on_rx_bw_set
            self._tx_lo_readback = tx_lo_readback
            self._raise_get = set(raise_get or ())

        @property
        def sample_rate(self):
            if "sample_rate" in self._raise_get:
                raise OSError("iio sample_rate read error")
            return self._sample_rate

        @sample_rate.setter
        def sample_rate(self, value):
            FakePluto.sample_rate.fset(self, value)
            if self._on_rate_set is not None:
                self._on_rate_set(self, value)

        @property
        def rx_rf_bandwidth(self):
            if "rx_rf_bandwidth" in self._raise_get:
                raise OSError("iio rx_rf_bandwidth read error")
            return self._rx_bw

        @rx_rf_bandwidth.setter
        def rx_rf_bandwidth(self, value):
            assert type(value) is int
            self._rx_bw = value
            self.events.append(("rx_rf_bandwidth", value))
            if self._on_rx_bw_set is not None:
                self._on_rx_bw_set(self, value)

        @property
        def tx_rf_bandwidth(self):
            if "tx_rf_bandwidth" in self._raise_get:
                raise OSError("iio tx_rf_bandwidth read error")
            return self._tx_bw

        @tx_rf_bandwidth.setter
        def tx_rf_bandwidth(self, value):
            assert type(value) is int
            self._tx_bw = value
            self.events.append(("tx_rf_bandwidth", value))

        @property
        def tx_lo(self):
            if self._tx_lo_readback is not None:
                return self._tx_lo_readback(self._tx_lo)
            return self._tx_lo

        @tx_lo.setter
        def tx_lo(self, value):
            FakePluto.tx_lo.fset(self, value)

    job = _make_job(channels=[915_000_000, 920_000_000], schedule="t0:p0 r1", repeat=1)
    clock = FakeClock(step_s=0.00005)

    # 1. R7(b): bandwidth writes happen AFTER tx_lo park; unchanged bandwidth is NOT rewritten on next run.
    radio1 = BwFakePluto(fastlock=True, rx_bw=18_000_000, tx_bw=18_000_000)
    assert run_plan(job, radio=radio1, artifacts_dir=tmp_path / "b1", clock=clock, sleep=clock.sleep)["ok"] is True
    park_idx = radio1.events.index(("tx_lo", 915_000_000))
    rx_bw_idx = radio1.events.index(("rx_rf_bandwidth", 2_000_000))
    tx_bw_idx = radio1.events.index(("tx_rf_bandwidth", 2_000_000))
    assert park_idx < rx_bw_idx and park_idx < tx_bw_idx
    assert not [ev for ev in radio1.events if ev[0] == "sample_rate"]

    radio1.events.clear()
    assert run_plan(job, radio=radio1, artifacts_dir=tmp_path / "b2", clock=clock, sleep=clock.sleep)["ok"] is True
    assert not [ev for ev in radio1.events if ev[0] in ("sample_rate", "rx_rf_bandwidth", "tx_rf_bandwidth")]

    # 2. R7(c): 2_100_000 readback MUST be written; 1_999_999 MUST NOT; raising getter MUST write.
    radio_tol_hi = BwFakePluto(fastlock=True, rx_bw=2_100_000, tx_bw=2_100_000)
    radio_tol_hi._sample_rate = 2_100_000
    assert run_plan(job, radio=radio_tol_hi, artifacts_dir=tmp_path / "b3", clock=clock, sleep=clock.sleep)["ok"] is True
    assert ("sample_rate", 2_000_000) in radio_tol_hi.events
    assert ("rx_rf_bandwidth", 2_000_000) in radio_tol_hi.events
    assert ("tx_rf_bandwidth", 2_000_000) in radio_tol_hi.events

    radio_tol_ok = BwFakePluto(fastlock=True, rx_bw=1_999_999, tx_bw=1_999_999)
    radio_tol_ok._sample_rate = 1_999_999
    assert run_plan(job, radio=radio_tol_ok, artifacts_dir=tmp_path / "b4", clock=clock, sleep=clock.sleep)["ok"] is True
    assert not [ev for ev in radio_tol_ok.events if ev[0] in ("sample_rate", "rx_rf_bandwidth", "tx_rf_bandwidth")]

    radio_exc = BwFakePluto(fastlock=True, raise_get={"sample_rate", "rx_rf_bandwidth"})
    assert run_plan(job, radio=radio_exc, artifacts_dir=tmp_path / "b5", clock=clock, sleep=clock.sleep)["ok"] is True
    assert ("sample_rate", 2_000_000) in radio_exc.events
    assert ("rx_rf_bandwidth", 2_000_000) in radio_exc.events
    assert radio_exc.events.index(("tx_lo", 915_000_000)) < radio_exc.events.index(("sample_rate", 2_000_000))

    # 3. R6: bandwidth attributes are evaluated AFTER sample_rate write (which may change them).
    def mutate_bw_on_rate(r, _val):
        r._rx_bw = 18_000_000  # moved away from 2 MHz -> must now be written
        r._tx_bw = 2_000_000   # auto-updated to 2 MHz -> must NOT be redundantly written

    radio_post = BwFakePluto(fastlock=True, rx_bw=2_000_000, tx_bw=18_000_000, on_rate_set=mutate_bw_on_rate)
    radio_post._sample_rate = 30_720_000
    assert run_plan(job, radio=radio_post, artifacts_dir=tmp_path / "b6", clock=clock, sleep=clock.sleep)["ok"] is True
    assert ("sample_rate", 2_000_000) in radio_post.events
    assert ("rx_rf_bandwidth", 2_000_000) in radio_post.events
    assert ("tx_rf_bandwidth", 2_000_000) not in radio_post.events

    # 4. R5: check_stop() runs between sample_rate write and each bandwidth write.
    stop_after_rate = [False]
    radio_stop1 = BwFakePluto(
        fastlock=True,
        rx_bw=18_000_000,
        tx_bw=18_000_000,
        on_rate_set=lambda _r, _v: stop_after_rate.__setitem__(0, True),
    )
    radio_stop1._sample_rate = 30_720_000
    with pytest.raises(_WorkerStopped):
        run_plan(
            job,
            radio=radio_stop1,
            artifacts_dir=tmp_path / "b7",
            clock=clock,
            sleep=clock.sleep,
            stop_check=lambda: stop_after_rate[0],
        )
    assert ("sample_rate", 2_000_000) in radio_stop1.events
    assert not [ev for ev in radio_stop1.events if ev[0] in ("rx_rf_bandwidth", "tx_rf_bandwidth")]

    stop_after_rxbw = [False]
    radio_stop2 = BwFakePluto(
        fastlock=True,
        rx_bw=18_000_000,
        tx_bw=18_000_000,
        on_rx_bw_set=lambda _r, _v: stop_after_rxbw.__setitem__(0, True),
    )
    with pytest.raises(_WorkerStopped):
        run_plan(
            job,
            radio=radio_stop2,
            artifacts_dir=tmp_path / "b8",
            clock=clock,
            sleep=clock.sleep,
            stop_check=lambda: stop_after_rxbw[0],
        )
    assert ("rx_rf_bandwidth", 2_000_000) in radio_stop2.events
    assert ("tx_rf_bandwidth", 2_000_000) not in radio_stop2.events

    # 5. R5: tx_lo readback verifies park within 1000 Hz (allows RFPLL quantization, aborts on stale/bad LO).
    radio_quant = BwFakePluto(fastlock=True, tx_lo_readback=lambda lo: lo + 5)
    radio_quant._sample_rate = 30_720_000
    assert run_plan(job, radio=radio_quant, artifacts_dir=tmp_path / "b9", clock=clock, sleep=clock.sleep)["ok"] is True
    assert ("sample_rate", 2_000_000) in radio_quant.events

    radio_stale_lo = BwFakePluto(fastlock=True, tx_lo_readback=lambda _lo: 2_400_000_000)
    radio_stale_lo._sample_rate = 30_720_000
    with pytest.raises(RuntimeError, match="park TX LO"):
        run_plan(job, radio=radio_stale_lo, artifacts_dir=tmp_path / "b10", clock=clock, sleep=clock.sleep)
    assert not [ev for ev in radio_stale_lo.events if ev[0] in ("sample_rate", "rx_rf_bandwidth", "tx_rf_bandwidth")]

    radio_off_lo = BwFakePluto(fastlock=True, tx_lo_readback=lambda lo: lo + 1001)
    radio_off_lo._sample_rate = 30_720_000
    with pytest.raises(RuntimeError, match="park TX LO"):
        run_plan(job, radio=radio_off_lo, artifacts_dir=tmp_path / "b11", clock=clock, sleep=clock.sleep)
    assert not [ev for ev in radio_off_lo.events if ev[0] in ("sample_rate", "rx_rf_bandwidth", "tx_rf_bandwidth")]


def test_c2_tx_disabled_and_rx_only_park_tx_lo_and_skip_tx_setup(tmp_path):
    """C2: TX-disabled & RX-only runs park tx_lo at park_tx_lo (never protected RX channels),
    skip tx_rf_bandwidth/TX FastLock/TX prime, and refuse tune_tx; TX jobs behave as before."""
    from remoterf_device_core.adapters.pluto_fastslot.worker import _setup_radio_and_fastlock
    from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts

    class BwTrackPluto(FakePluto):
        def __init__(self, *, rx_bw: int = 18_000_000, tx_bw: int = 18_000_000, **kw):
            super().__init__(**kw)
            self._rx_bw = rx_bw
            self._tx_bw = tx_bw
            self.cal_writes: list[tuple[str, int, int]] = []

        @FakePluto.sample_rate.setter
        def sample_rate(self, value):
            FakePluto.sample_rate.fset(self, value)
            self.cal_writes.append(("sample_rate", value, self._tx_lo))

        @property
        def rx_rf_bandwidth(self):
            return self._rx_bw

        @rx_rf_bandwidth.setter
        def rx_rf_bandwidth(self, value):
            assert type(value) is int
            self._rx_bw = value
            self.events.append(("rx_rf_bandwidth", value))
            self.cal_writes.append(("rx_rf_bandwidth", value, self._tx_lo))

        @property
        def tx_rf_bandwidth(self):
            return self._tx_bw

        @tx_rf_bandwidth.setter
        def tx_rf_bandwidth(self, value):
            assert type(value) is int
            self._tx_bw = value
            self.events.append(("tx_rf_bandwidth", value))
            self.cal_writes.append(("tx_rf_bandwidth", value, self._tx_lo))

    clock = FakeClock(step_s=0.00005)

    # 1. TX-disabled device with RX-only job at 1090 MHz parks tx_lo at 915 MHz (park_tx_lo),
    # never writes 1090 MHz to tx_lo, writes no tx_rf_bandwidth, stores no TX FastLock, no TX prime.
    rx_only_lockouts = parse_lockouts({
        "tx_enabled": False,
        "rx_allow": [[1_089_000_000, 1_091_000_000]],
    })
    serialized_rx_only = serialize_device_limits(rx_only_lockouts)
    assert serialized_rx_only["tx_enabled"] is False
    assert serialized_rx_only["park_tx_lo"] == 915_000_000.0

    cfg_1090 = validate_configuration(
        "slotted",
        {
            "sample_rate": 2_000_000,
            "slot_samples": 512,
            "slot_period_us": 1000,
            "channels": [1_090_000_000],
            "tx_gain_db": MIN_TX_GAIN_DB,
            "rx_gain_db": 20.0,
            "schedule": "r0",
            "repeat": 1,
        },
        device_limits=serialized_rx_only,
    )
    job_1090 = {
        "mode": "run",
        "job_id": "run-0001",
        "selector": {"serial": "10447392da11", "uri": "ip:192.168.4.101"},
        "device_limits": serialized_rx_only,
        "profile": "slotted",
        "configuration": cfg_1090,
        "action_timeout_s": 30.0,
        "artifact_name": "run-0001.csv",
    }

    radio_rx_dev = BwTrackPluto(fastlock=True)
    radio_rx_dev._sample_rate = 30_720_000
    radio_rx_dev._tx_lo = 2_450_000_000
    res1 = run_plan(job_1090, radio=radio_rx_dev, artifacts_dir=tmp_path / "c2_rx_dev", clock=clock, sleep=clock.sleep)
    assert res1["ok"] is True
    assert res1["fastlock"] is True
    assert radio_rx_dev.cal_writes == [
        ("sample_rate", 2_000_000, 915_000_000),
        ("rx_rf_bandwidth", 2_000_000, 915_000_000),
    ]
    assert not any(lo == 1_090_000_000 for kind, lo in radio_rx_dev.lo_writes if kind == "tx")
    assert ("tx", 915_000_000) in radio_rx_dev.lo_writes
    assert radio_rx_dev._tx_bw == 18_000_000
    assert not any(op.startswith("tx_") for op, _ in radio_rx_dev.fastlock_ops)
    assert ("rx_store", "0") in radio_rx_dev.fastlock_ops
    assert radio_rx_dev.tx_calls == []

    # v1 RX-only handoff (sample_rate and rx_rf_bandwidth already 2 MS/s, tx_rf_bandwidth still 18 MHz):
    # no calibration writes and no tx_lo write at all.
    radio_handoff = BwTrackPluto(fastlock=True, rx_bw=2_000_000, tx_bw=18_000_000)
    radio_handoff._sample_rate = 2_000_000
    radio_handoff._tx_lo = 915_000_000
    res_ho = run_plan(job_1090, radio=radio_handoff, artifacts_dir=tmp_path / "c2_ho", clock=clock, sleep=clock.sleep)
    assert res_ho["ok"] is True
    assert radio_handoff.cal_writes == []
    assert not any(kind == "tx" for kind, _ in radio_handoff.lo_writes)

    # 2. TX-allowed device running an RX-only schedule writes no tx_rf_bandwidth, stores no TX FastLock,
    # parks tx_lo on park_tx_lo (915 MHz) instead of channels[0] (920 MHz), and does not prime TX.
    job_tx_allowed_rx = _make_job(
        channels=[920_000_000, 921_000_000],
        schedule="r0 r1",
        repeat=1,
        limits_override={"park_tx_lo": 915_000_000},
    )
    radio_rx_job = BwTrackPluto(fastlock=True)
    radio_rx_job._sample_rate = 30_720_000
    radio_rx_job._tx_lo = 2_450_000_000
    res2 = run_plan(job_tx_allowed_rx, radio=radio_rx_job, artifacts_dir=tmp_path / "c2_rx_job", clock=clock, sleep=clock.sleep)
    assert res2["ok"] is True
    assert res2["fastlock"] is True
    assert radio_rx_job.cal_writes == [
        ("sample_rate", 2_000_000, 915_000_000),
        ("rx_rf_bandwidth", 2_000_000, 915_000_000),
    ]
    assert radio_rx_job._tx_bw == 18_000_000
    assert not any(op.startswith("tx_") for op, _ in radio_rx_job.fastlock_ops)
    assert {v for op, v in radio_rx_job.fastlock_ops if op == "rx_store"} == {"0", "1"}
    assert radio_rx_job.tx_calls == []

    # 3. TX job on the same TX-allowed device behaves as before: parks on channels[0] (920 MHz),
    # writes rx_rf_bandwidth and tx_rf_bandwidth, stores TX & RX FastLock profiles, and primes TX.
    job_tx = _make_job(
        channels=[920_000_000, 921_000_000],
        schedule="t0:p0 r1",
        repeat=1,
        limits_override={"park_tx_lo": 915_000_000},
    )
    radio_tx_job = BwTrackPluto(fastlock=True)
    radio_tx_job._sample_rate = 30_720_000
    radio_tx_job._tx_lo = 2_450_000_000
    res3 = run_plan(job_tx, radio=radio_tx_job, artifacts_dir=tmp_path / "c2_tx_job", clock=clock, sleep=clock.sleep)
    assert res3["ok"] is True
    assert res3["fastlock"] is True
    assert res3["tx_slots"] == 1
    assert radio_tx_job.cal_writes == [
        ("sample_rate", 2_000_000, 920_000_000),
        ("rx_rf_bandwidth", 2_000_000, 920_000_000),
        ("tx_rf_bandwidth", 2_000_000, 920_000_000),
    ]
    assert {v for op, v in radio_tx_job.fastlock_ops if op == "tx_store"} == {"0", "1"}
    assert {v for op, v in radio_tx_job.fastlock_ops if op == "rx_store"} == {"0", "1"}
    assert len(radio_tx_job.tx_calls) == 2

    # 4. Direct _setup_radio_and_fastlock with use_tx=False returns a tune_tx that refuses if called.
    radio_direct = BwTrackPluto(fastlock=True)
    _, _tune_rx, tune_tx, _, _, _ = _setup_radio_and_fastlock(
        radio_direct,
        sample_rate=2_000_000,
        rx_gain_db=10.0,
        rx_buffer_size=512,
        channels=[1_090_000_000],
        clock=clock,
        check_stop=lambda: None,
        use_tx=False,
        tx_allowed=False,
        park_tx_lo=915_000_000.0,
    )
    with pytest.raises(RuntimeError, match="TX tuning is disabled"):
        tune_tx(0)


def test_c3_sample_rate_skip_requires_fir_enabled_when_attr_present(tmp_path):
    """C3: matching sample_rate readback is NOT skipped when AD9361 voltage_filter_fir_en reads 0
    (or errors); write runs with tx_lo park first. fir_en==1 or absent attr skips the write."""

    class FirFakePluto(FakePluto):
        def __init__(self, *, fir_en: str | None = "0", raise_fir: bool = False, **kw):
            super().__init__(**kw)
            self._fir_en = fir_en
            self._raise_fir = raise_fir
            orig_ctrl = self._ctrl

            class _FirAttr:
                @property
                def value(_self):
                    if self._raise_fir:
                        raise OSError("iio fir_en read error")
                    return self._fir_en

                @value.setter
                def value(_self, val):
                    self._fir_en = str(val)

            out_ch = SimpleNamespace(attrs={"voltage_filter_fir_en": _FirAttr()})

            def find_channel(name, out=False):
                if (name, out) == ("out", False) and self._fir_en is not None:
                    return out_ch
                return orig_ctrl.find_channel(name, out)

            self._ctrl = SimpleNamespace(find_channel=find_channel)

        @FakePluto.sample_rate.setter
        def sample_rate(self, value):
            FakePluto.sample_rate.fset(self, value)
            self._fir_en = "1"

    clock = FakeClock(step_s=0.00005)
    job = _make_job(channels=[915_000_000], schedule="r0", repeat=1)

    # 1. Rate matches (2 MS/s) but voltage_filter_fir_en == "0" -> write happens with tx_lo park first.
    radio_fir0 = FirFakePluto(fastlock=True, fir_en="0")
    radio_fir0._sample_rate = 2_000_000
    assert run_plan(job, radio=radio_fir0, artifacts_dir=tmp_path / "c3_0", clock=clock, sleep=clock.sleep)["ok"] is True
    rate_idx = radio_fir0.events.index(("sample_rate", 2_000_000))
    assert ("tx_lo", 915_000_000) in radio_fir0.events[:rate_idx]
    assert radio_fir0._fir_en == "1"

    # 2. Fresh radio with matching rate AND voltage_filter_fir_en == "1" -> skipped (no rate write, no tx_lo park).
    radio_fir1 = FirFakePluto(fastlock=True, fir_en="1")
    radio_fir1._sample_rate = 2_000_000
    assert run_plan(job, radio=radio_fir1, artifacts_dir=tmp_path / "c3_1", clock=clock, sleep=clock.sleep)["ok"] is True
    assert not [ev for ev in radio_fir1.events if ev[0] == "sample_rate"]
    assert not [ev for ev in radio_fir1.events if ev[0] == "tx_lo"]

    # 3. Missing out / voltage_filter_fir_en attr (test fakes) does NOT force a write.
    radio_no_attr = FirFakePluto(fastlock=True, fir_en=None)
    radio_no_attr._sample_rate = 2_000_000
    assert run_plan(job, radio=radio_no_attr, artifacts_dir=tmp_path / "c3_none", clock=clock, sleep=clock.sleep)["ok"] is True
    assert not [ev for ev in radio_no_attr.events if ev[0] == "sample_rate"]

    # 4. Error reading voltage_filter_fir_en forces a write with tx_lo park first.
    radio_err = FirFakePluto(fastlock=True, fir_en="1", raise_fir=True)
    radio_err._sample_rate = 2_000_000
    assert run_plan(job, radio=radio_err, artifacts_dir=tmp_path / "c3_err", clock=clock, sleep=clock.sleep)["ok"] is True
    rate_idx_err = radio_err.events.index(("sample_rate", 2_000_000))
    assert ("tx_lo", 915_000_000) in radio_err.events[:rate_idx_err]


def test_f2_slotted_rx_buffer_prime_before_slot0_and_skipped_for_tx_only(tmp_path):
    """F2 (slotted): RX/LBT plans prime the RX buffer during setup before slot 0; TX/idle-only plans skip it."""
    from remoterf_device_core.adapters.pluto_fastslot.worker import _WorkerStopped

    base_wall = 1_750_000_000.0
    clock = FakeClock(step_s=0.00001)
    start_clock = clock.now
    wall = lambda: base_wall + (clock.now - start_clock)
    target_ms = int((base_wall + 0.040) * 1000)
    target_s = target_ms / 1000.0

    rx_wall_times: list[float] = []
    rx_tx_gains: list[float] = []

    class TimedRxPrimePluto(FakePluto):
        def rx(self):
            rx_wall_times.append(wall())
            rx_tx_gains.append(self._tx_gain)
            return super().rx()

    # 1. Plan with TX + RX: priming rx() runs during setup (after rx_buffer_size/kernel_buffers/TX prime,
    # while TX is muted, and strictly before start_at_unix_ms / gain raise / slot 0).
    radio = TimedRxPrimePluto(fastlock=True)
    job_rx = _make_job(
        channels=[915_000_000, 920_000_000],
        schedule="t0:p0 r1",
        slot_samples=1024,
        slot_period_us=5000,
        repeat=1,
        start_at_unix_ms=target_ms,
        wall_clock=wall,
    )
    summary = run_plan(
        job_rx,
        radio=radio,
        artifacts_dir=tmp_path / "f2_rx",
        clock=clock,
        wall_clock=wall,
        sleep=clock.sleep,
    )
    assert summary["ok"] is True
    assert summary["rx_slots"] == 1
    assert len(radio.rx_calls) == 2  # 1 setup prime + 1 scheduled r1
    assert all(c["len"] == 1024 for c in radio.rx_calls)
    assert rx_tx_gains == [MIN_TX_GAIN_DB, -15.0]
    assert rx_wall_times[0] < target_s <= rx_wall_times[1]
    kbuf_idx = radio.events.index(("kernel_buffers", 1))
    first_tx_idx = next(i for i, ev in enumerate(radio.events) if ev[0] == "tx")
    rx_indices = [i for i, ev in enumerate(radio.events) if ev[0] == "rx"]
    gain_raise_idx = radio.events.index(("tx_gain", -15.0))
    assert len(rx_indices) == 2
    assert kbuf_idx < first_tx_idx < rx_indices[0] < gain_raise_idx < rx_indices[1]

    # 2. LBT plan also primes the RX buffer before gain raise and slot 0.
    radio_lbt = FakePluto(fastlock=True)
    job_lbt = _make_job(channels=[915_000_000], schedule="l0:p0", slot_samples=512, repeat=1)
    res_lbt = run_plan(
        job_lbt, radio=radio_lbt, artifacts_dir=tmp_path / "f2_lbt", clock=FakeClock(step_s=0.00005), sleep=lambda _: None
    )
    assert res_lbt["ok"] is True and res_lbt["rx_slots"] == 1
    lbt_rx_indices = [i for i, ev in enumerate(radio_lbt.events) if ev[0] == "rx"]
    lbt_gain_idx = radio_lbt.events.index(("tx_gain", -15.0))
    assert len(lbt_rx_indices) == 2
    assert lbt_rx_indices[0] < lbt_gain_idx < lbt_rx_indices[1]

    # 3. Stop triggered during RX priming aborts before raising TX gain or publishing CSV.
    stop_flag = [False]
    radio_stop = FakePluto(fastlock=True, on_rx=lambda _idx: stop_flag.__setitem__(0, True))
    with pytest.raises(_WorkerStopped):
        run_plan(
            job_lbt,
            radio=radio_stop,
            artifacts_dir=tmp_path / "f2_stop",
            clock=FakeClock(step_s=0.00005),
            sleep=lambda _: None,
            stop_check=lambda: stop_flag[0],
        )
    assert len(radio_stop.rx_calls) == 1
    assert all(val == MIN_TX_GAIN_DB for name, val in radio_stop.events if name == "tx_gain")
    assert not (tmp_path / "f2_stop").exists() or not list((tmp_path / "f2_stop").iterdir())

    # 4. TX-only and idle-only plans make NO priming rx() call.
    radio_tx_only = FakePluto(fastlock=True)
    job_tx_only = _make_job(channels=[915_000_000], schedule="t0:p0", slot_samples=512, repeat=2)
    res_tx = run_plan(
        job_tx_only, radio=radio_tx_only, artifacts_dir=tmp_path / "f2_tx_only", clock=FakeClock(step_s=0.00005), sleep=lambda _: None
    )
    assert res_tx["ok"] is True and res_tx["tx_slots"] == 2 and res_tx["rx_slots"] == 0
    assert radio_tx_only.rx_calls == []

    radio_idle = FakePluto(fastlock=True)
    job_idle = _make_job(channels=[915_000_000], schedule="i", slot_samples=512, repeat=2)
    res_idle = run_plan(
        job_idle, radio=radio_idle, artifacts_dir=tmp_path / "f2_idle", clock=FakeClock(step_s=0.00005), sleep=lambda _: None
    )
    assert res_idle["ok"] is True and res_idle["rx_slots"] == 0
    assert radio_idle.rx_calls == []


def test_n1_slotted_non_default_park_tx_lo_plumbed_to_setup(tmp_path):
    """N1 (slotted): non-default limits.park_tx_lo (mid-TX-range or explicit) is plumbed
    into _setup_radio_and_fastlock and holds tx_lo across every sample_rate/rf_bandwidth write."""
    from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts

    class BwTrackPluto(FakePluto):
        def __init__(self, **kw):
            super().__init__(**kw)
            self._rx_bw = 18_000_000
            self._tx_bw = 18_000_000
            self.cal_writes: list[tuple[str, int, int]] = []

        @FakePluto.sample_rate.setter
        def sample_rate(self, value):
            FakePluto.sample_rate.fset(self, value)
            self.cal_writes.append(("sample_rate", value, self._tx_lo))

        @property
        def rx_rf_bandwidth(self):
            return self._rx_bw

        @rx_rf_bandwidth.setter
        def rx_rf_bandwidth(self, value):
            assert type(value) is int
            self._rx_bw = value
            self.cal_writes.append(("rx_rf_bandwidth", value, self._tx_lo))

        @property
        def tx_rf_bandwidth(self):
            return self._tx_bw

        @tx_rf_bandwidth.setter
        def tx_rf_bandwidth(self, value):
            assert type(value) is int
            self._tx_bw = value
            self.cal_writes.append(("tx_rf_bandwidth", value, self._tx_lo))

    clock = FakeClock(step_s=0.00005)

    # 1. TX-disabled device with 2.4..2.4835 GHz TX range -> default park is midpoint 2441.75 MHz.
    lockouts_24 = parse_lockouts({
        "tx_min_freq": 2_400_000_000,
        "tx_max_freq": 2_483_500_000,
        "tx_max_gain_db": -10.0,
        "tx_enabled": False,
    })
    ser_24 = serialize_device_limits(lockouts_24)
    assert ser_24["park_tx_lo"] == 2_441_750_000.0
    cfg_24 = validate_configuration(
        "slotted",
        {
            "sample_rate": 2_000_000,
            "slot_samples": 512,
            "slot_period_us": 1000,
            "channels": [2_412_000_000],
            "tx_gain_db": MIN_TX_GAIN_DB,
            "rx_gain_db": 20.0,
            "schedule": "r0",
            "repeat": 1,
        },
        device_limits=ser_24,
    )
    job_24 = {
        "mode": "run",
        "job_id": "run-0001",
        "selector": {"serial": "10447392da11", "uri": "ip:192.168.4.101"},
        "device_limits": ser_24,
        "profile": "slotted",
        "configuration": cfg_24,
        "action_timeout_s": 30.0,
        "artifact_name": "run-0001.csv",
    }
    radio_24 = BwTrackPluto(fastlock=True)
    radio_24._sample_rate = 30_720_000
    radio_24._tx_lo = 1_500_000_000
    res_24 = run_plan(job_24, radio=radio_24, artifacts_dir=tmp_path / "n1_24", clock=clock, sleep=clock.sleep)
    assert res_24["ok"] is True
    assert radio_24.cal_writes == [
        ("sample_rate", 2_000_000, 2_441_750_000),
        ("rx_rf_bandwidth", 2_000_000, 2_441_750_000),
    ]
    assert not any(lo in (915_000_000, 2_412_000_000) for kind, lo in radio_24.lo_writes if kind == "tx")
    assert radio_24._tx_bw == 18_000_000
    assert radio_24.tx_calls == []

    # 2. Explicit park_tx_lo=905 MHz on an RX-only schedule (channels[0]=920 MHz).
    job_905 = _make_job(
        channels=[920_000_000],
        schedule="r0",
        repeat=1,
        limits_override={"park_tx_lo": 905_000_000},
    )
    radio_905 = BwTrackPluto(fastlock=True)
    radio_905._sample_rate = 30_720_000
    radio_905._tx_lo = 1_500_000_000
    res_905 = run_plan(job_905, radio=radio_905, artifacts_dir=tmp_path / "n1_905", clock=clock, sleep=clock.sleep)
    assert res_905["ok"] is True
    assert radio_905.cal_writes == [
        ("sample_rate", 2_000_000, 905_000_000),
        ("rx_rf_bandwidth", 2_000_000, 905_000_000),
    ]
    assert not any(lo in (915_000_000, 920_000_000) for kind, lo in radio_905.lo_writes if kind == "tx")
    assert radio_905._tx_bw == 18_000_000
    assert radio_905.tx_calls == []


def test_n3_slotted_late_skip_clears_stale_lbt_clear_flag(tmp_path):
    """N3: if slot 0 (l_rx) reads clear and stalls so slot 1 (l_tx) and slot 2 (next l_rx)
    are late-skipped, slot 3 (following l_tx) MUST defer (lbt_defer, no TX) rather than
    consuming the stale last_lbt_clear from slot 0."""
    clock = FakeClock(step_s=0.00001)
    quiet = np.zeros(512, dtype=np.complex128)

    def stall_on_first_lbt_rx(idx: int) -> None:
        # idx == 0 is the setup RX buffer prime; idx == 1 is slot 0 (l_rx).
        if idx == 1:
            # Stall 35 ms (>3 periods of 10 ms) so slot 1 (l_tx) and slot 2 (l_rx) are late-skipped,
            # landing directly on slot 3 (l_tx) while last_lbt_clear from slot 0 would still be True
            # unless the late-skip loop resets it.
            clock.sleep(0.035)

    radio = FakePluto(
        fastlock=True,
        rx_queue=[quiet, quiet],
        on_rx=stall_on_first_lbt_rx,
    )
    job = _make_job(
        channels=[915_000_000, 920_000_000],
        schedule="l0:p0 l1:p0",
        repeat=1,
        slot_period_us=10_000,
        lbt_threshold_db=-60.0,
        adapter_options={"tx_duty_max_per_100": 100},
    )
    summary = run_plan(job, radio=radio, artifacts_dir=tmp_path / "n3_lbt", clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True
    assert summary["slots"] == 4
    assert summary["rx_slots"] == 1
    assert summary["late_skipped"] == 2
    assert summary["lbt_deferrals"] == 1
    assert summary["tx_slots"] == 0
    # Only the muted zero-buffer setup prime was sent to radio.tx(); no scheduled TX fired.
    assert len(radio.tx_calls) == 1
    assert radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB
    assert np.all(radio.tx_calls[0]["samples"] == 0)

    with (tmp_path / "n3_lbt" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["kind"] for r in rows] == ["lbt_rx", "idle", "idle", "lbt_defer"]
    assert [r["reason"] for r in rows] == ["", "late_skip", "late_skip", ""]
    assert float(rows[0]["energy_dbfs"]) < -60.0
