"""Supervised long-lived worker for ADALM-Pluto ms-level slotted TX/RX execution.

Imports pyadi-iio (adi) lazily only when opening a real radio. Validates its
startup specification and re-validates every job before touching hardware,
checks hw_serial before any TX or configuration, never enables DDS/cyclic TX/RF
loopback, and always restores a quiet radio state after each job and in finally.
"""
from __future__ import annotations

import argparse
from array import array
import csv
import json
import math
import os
from pathlib import Path
import re
import signal
import stat
import sys
import threading
import time

import numpy as np

from remoterf_device_core.integrations._process_worker import _set_pdeathsig

from .validator import (
    MIN_TX_GAIN_DB,
    decode_waveform,
    parse_device_limits,
    parse_schedule,
    validate_configuration,
    validate_selector,
)


MARKER = "RRF_PLUTO_FASTSLOT "
RX_FULL_SCALE = 2048.0  # 12-bit signed AD9361 ADC full scale in pyadi-iio
MIN_ENERGY_DBFS = -120.0
WORKER_POLL_INTERVAL_S = 0.005
MAX_SLEEP_SLICE_S = 0.02
WORKER_DEADLINE_MARGIN_S = 3.5
MAX_RF_BANDWIDTH_HZ = 56_000_000
ARTIFACT_NAME_RE = re.compile(r"run-\d{4,}\.csv")
JOB_NAME_RE = re.compile(r"run-(\d{4,})\.json")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s'\"(=:]))/(?:[\w.\-]+/)*[\w.\-]+")
_MAX_ERROR_CHARS = 200
_MAX_JOB_BYTES = 256 * 1024


class _WorkerTerminated(BaseException):
    """Raised on SIGTERM so finally blocks quiet the radio without except Exception swallowing it."""


class _WorkerStopped(BaseException):
    """Raised when the stop sentinel file is observed during an active job."""


class _QuietRadioError(RuntimeError):
    """Raised when hardware quieting fails so the worker exits non-zero into PoE safe-park."""


def sanitize_error(text: str) -> str:
    """Return a short, single-line error string without paths or IP addresses."""
    cleaned = " ".join(str(text or "worker error").split())
    cleaned = _IPV4_RE.sub("<redacted>", cleaned)
    cleaned = _PATH_RE.sub("<path>", cleaned)
    cleaned = "".join(ch for ch in cleaned if 32 <= ord(ch) <= 126)
    cleaned = cleaned.strip() or "worker error"
    return cleaned[:_MAX_ERROR_CHARS]


def write_json_atomic(path: Path, payload: dict) -> None:
    """Write a JSON object atomically via a dot-prefixed temp file and os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def read_json_file(path: Path, *, max_bytes: int = _MAX_JOB_BYTES) -> dict:
    """Read a bounded JSON object from a regular non-symlink file."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("JSON file must be a regular file")
        fh = os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise
    with fh:
        raw = fh.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise ValueError("JSON file exceeds maximum size")
    parsed = json.loads(raw.decode("utf-8"))
    if type(parsed) is not dict:
        raise ValueError("JSON payload must be an object")
    return parsed


def _connect_pluto(uri: str):
    import adi

    return adi.Pluto(uri)


def read_hw_serial(radio) -> str:
    """Read hw_serial from the connected Pluto's IIO context attributes."""
    ctx = getattr(radio, "ctx", None) or getattr(radio, "_ctx", None)
    if ctx is None:
        return ""
    attrs = getattr(ctx, "attrs", None)
    if attrs is None:
        return ""
    raw = attrs.get("hw_serial", "")
    if hasattr(raw, "value"):
        raw = raw.value
    return str(raw or "").strip()


def _get_phy_device(radio):
    ctrl = getattr(radio, "_ctrl", None)
    if ctrl is not None:
        return ctrl
    ctx = getattr(radio, "ctx", None) or getattr(radio, "_ctx", None)
    if ctx is not None and hasattr(ctx, "find_device"):
        return ctx.find_device("ad9361-phy")
    return None


def find_fastlock_channels(radio):
    """Return (rx_altvoltage0, tx_altvoltage1) if AD9361 FastLock attrs exist."""
    phy = _get_phy_device(radio)
    if phy is None or not hasattr(phy, "find_channel"):
        return None
    rx_ch = phy.find_channel("altvoltage0", True)
    tx_ch = phy.find_channel("altvoltage1", True)
    if rx_ch is None or tx_ch is None:
        return None
    rx_attrs = getattr(rx_ch, "attrs", None)
    tx_attrs = getattr(tx_ch, "attrs", None)
    if not rx_attrs or not tx_attrs:
        return None
    if (
        "fastlock_store" in rx_attrs
        and "fastlock_recall" in rx_attrs
        and "fastlock_store" in tx_attrs
        and "fastlock_recall" in tx_attrs
    ):
        return rx_ch, tx_ch
    return None


def _zero_dds_scales(radio) -> None:
    if hasattr(radio, "dds_scales"):
        scales = radio.dds_scales
        if scales is not None:
            radio.dds_scales = [0] * len(scales)


def quiet_radio(radio) -> None:
    """Destroy TX/RX buffers, disable DDS, reset filters/channels, and mute TX gain.

    Attempts every teardown step even if one fails or SIGTERM arrives mid-cleanup,
    then re-raises so callers cannot continue with an unverified radio state.
    """
    steps = [
        lambda: radio.tx_destroy_buffer() if hasattr(radio, "tx_destroy_buffer") else None,
        lambda: radio.rx_destroy_buffer() if hasattr(radio, "rx_destroy_buffer") else None,
        lambda: radio.disable_dds() if hasattr(radio, "disable_dds") else None,
        lambda: _zero_dds_scales(radio),
        lambda: setattr(radio, "tx_hardwaregain_chan0", MIN_TX_GAIN_DB),
        lambda: setattr(radio, "tx_hardwaregain_chan1", MIN_TX_GAIN_DB) if hasattr(radio, "tx_hardwaregain_chan1") else None,
        lambda: setattr(radio, "tx_cyclic_buffer", False) if hasattr(radio, "tx_cyclic_buffer") else None,
        lambda: setattr(radio, "loopback", 0) if hasattr(radio, "loopback") else None,
        lambda: setattr(radio, "rx_dec8_filter_en", False) if hasattr(radio, "rx_dec8_filter_en") else None,
        lambda: setattr(radio, "tx_int8_filter_en", False) if hasattr(radio, "tx_int8_filter_en") else None,
        lambda: setattr(radio, "rx_enabled_channels", [0]) if hasattr(radio, "rx_enabled_channels") else None,
        lambda: setattr(radio, "tx_enabled_channels", [0]) if hasattr(radio, "tx_enabled_channels") else None,
    ]
    step_error: Exception | None = None
    fatal_exc: BaseException | None = None
    for step in steps:
        try:
            step()
        except Exception as exc:
            if step_error is None:
                step_error = exc
        except BaseException as exc:
            if fatal_exc is None:
                fatal_exc = exc
    if step_error is not None:
        raise _QuietRadioError(f"failed to quiet radio: {step_error}") from step_error
    if fatal_exc is not None:
        raise fatal_exc


def _close_radio(radio) -> None:
    close = getattr(radio, "close", None)
    if callable(close):
        try:
            close()
        except Exception:
            pass


def compute_energy_dbfs(samples: np.ndarray) -> float:
    """Compute mean complex RX power in dBFS relative to 12-bit AD9361 full scale."""
    arr = np.asarray(samples, dtype=np.complex128).ravel()
    if arr.size == 0:
        return MIN_ENERGY_DBFS
    mean_power = float(np.mean(arr.real * arr.real + arr.imag * arr.imag))
    if not math.isfinite(mean_power) or mean_power <= 0.0:
        return MIN_ENERGY_DBFS
    norm_power = mean_power / (RX_FULL_SCALE * RX_FULL_SCALE)
    if norm_power <= 1e-12:
        return MIN_ENERGY_DBFS
    return 10.0 * math.log10(norm_power)


def _prepare_detector(raw_waveforms: dict[str, np.ndarray], slot_samples: int):
    if not raw_waveforms:
        return None
    n_fft = 1 << max(1, (2 * slot_samples - 2)).bit_length()
    templates = []
    for name in sorted(raw_waveforms):
        wf = np.asarray(raw_waveforms[name], dtype=np.complex128)
        w_energy = float(np.vdot(wf, wf).real)
        w_fft_conj = np.conj(np.fft.fft(wf, n=n_fft))
        templates.append((name, wf.size, w_energy, w_fft_conj))
    return n_fft, templates


def detect_waveforms(rx_samples: np.ndarray, detector):
    """Run FFT normalized cross-correlation against each waveform template.

    Returns (per_wf_dict, best_name, best_peak, best_offset).
    """
    n_fft, templates = detector
    x = np.asarray(rx_samples, dtype=np.complex128).ravel()
    n = x.size
    x_fft = np.fft.fft(x, n=n_fft)
    x_pow = x.real * x.real + x.imag * x.imag
    csum = np.empty(n + 1, dtype=np.float64)
    csum[0] = 0.0
    np.cumsum(x_pow, out=csum[1:])

    per_wf: dict[str, tuple[float, int]] = {}
    best_name = ""
    best_peak = -1.0
    best_offset = 0

    for name, m, w_energy, w_fft_conj in templates:
        if m <= 0 or m > n or w_energy <= 0.0:
            peak, offset = 0.0, 0
        else:
            valid = n - m + 1
            corr = np.fft.ifft(x_fft * w_fft_conj)[:valid]
            win_energy = csum[m:] - csum[:valid]
            denom = np.sqrt(np.maximum(win_energy * w_energy, 0.0))
            rho = np.zeros(valid, dtype=np.float64)
            mask = denom > 1e-12
            if np.any(mask):
                rho[mask] = np.abs(corr[mask]) / denom[mask]
            offset = int(np.argmax(rho))
            peak = min(1.0, float(rho[offset]))
            if not math.isfinite(peak):
                peak, offset = 0.0, 0
        per_wf[name] = (peak, offset)
        if peak > best_peak:
            best_peak = peak
            best_offset = offset
            best_name = name

    if best_peak < 0.0:
        best_peak = 0.0
    return per_wf, best_name, best_peak, best_offset


def _validate_job_common(job: dict):
    if type(job) is not dict:
        raise ValueError("job payload must be an object")
    selector = validate_selector(job.get("selector"))
    limits = parse_device_limits(job.get("device_limits"))
    action_timeout_s = job.get("action_timeout_s", 30.0)
    cfg = validate_configuration(
        job.get("profile"),
        job.get("configuration"),
        device_limits=job.get("device_limits"),
        action_timeout_s=action_timeout_s,
    )
    return selector, limits, cfg, float(action_timeout_s)


def _verify_serial(radio, expected_serial: str) -> str:
    actual = read_hw_serial(radio)
    if not actual or actual.lower() != expected_serial.lower():
        raise RuntimeError("connected Pluto hw_serial does not match selector")
    return actual


def _refresh_lo_cache(radio) -> None:
    """Read back rx_lo/tx_lo so Linux CCF refreshes core->rate after FastLock recall."""
    if hasattr(radio, "rx_lo"):
        _ = radio.rx_lo
    if hasattr(radio, "tx_lo"):
        _ = radio.tx_lo


def _initial_quiet(radio) -> None:
    radio.disable_dds()
    _zero_dds_scales(radio)
    if hasattr(radio, "tx_destroy_buffer"):
        radio.tx_destroy_buffer()
    if hasattr(radio, "rx_destroy_buffer"):
        radio.rx_destroy_buffer()
    if hasattr(radio, "loopback"):
        radio.loopback = 0
    if hasattr(radio, "tx_cyclic_buffer"):
        radio.tx_cyclic_buffer = False
    radio.tx_hardwaregain_chan0 = MIN_TX_GAIN_DB
    if hasattr(radio, "tx_hardwaregain_chan1"):
        radio.tx_hardwaregain_chan1 = MIN_TX_GAIN_DB
    if hasattr(radio, "rx_dec8_filter_en"):
        radio.rx_dec8_filter_en = False
    if hasattr(radio, "tx_int8_filter_en"):
        radio.tx_int8_filter_en = False
    if hasattr(radio, "rx_enabled_channels"):
        radio.rx_enabled_channels = [0]
    if hasattr(radio, "tx_enabled_channels"):
        radio.tx_enabled_channels = [0]


def run_probe(job: dict, *, radio=None) -> dict:
    """Validate job, verify Pluto serial, check FastLock support, leave radio quiet."""
    selector, _limits, _cfg, _action_timeout_s = _validate_job_common(job)
    owned = radio is None
    if owned:
        radio = _connect_pluto(selector["uri"])
    try:
        _verify_serial(radio, selector["serial"])
        try:
            _initial_quiet(radio)
            fastlock = find_fastlock_channels(radio) is not None
        finally:
            quiet_radio(radio)
    finally:
        if owned:
            _close_radio(radio)
    return {
        "event": "probe",
        "ok": True,
        "serial": selector["serial"],
        "fastlock": bool(fastlock),
    }


def _percentiles_us(values: list[float]) -> tuple[float, float, float]:
    if not values:
        return 0.0, 0.0, 0.0
    arr = np.asarray(values, dtype=np.float64)
    p50 = float(np.percentile(arr, 50))
    p99 = float(np.percentile(arr, 99))
    vmax = float(np.max(arr))
    return (
        round(p50, 3) if math.isfinite(p50) else 0.0,
        round(p99, 3) if math.isfinite(p99) else 0.0,
        round(vmax, 3) if math.isfinite(vmax) else 0.0,
    )


def _csv_header(*, detect: bool, wf_names: list[str]) -> list[str]:
    header = [
        "slot",
        "start_us",
        "kind",
        "channel",
        "waveform",
        "energy_dbfs",
        "detect_peak",
        "detect_offset",
        "detect_waveform",
    ]
    if detect:
        for name in wf_names:
            header.append(f"detect_{name}_peak")
            header.append(f"detect_{name}_offset")
    header.extend(["retune_us", "overrun"])
    return header


class _AtomicCsvStream:
    """Stream CSV rows to a dot-prefixed temp file; publish via fsync + os.replace."""

    def __init__(
        self,
        artifacts_dir: Path,
        artifact_name: str,
        *,
        detect: bool,
        wf_names: list[str],
    ) -> None:
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        self._tmp_path = artifacts_dir / f".{artifact_name}.{os.getpid()}.{threading.get_ident()}.tmp"
        self._final_path = artifacts_dir / artifact_name
        self._fh = None
        try:
            self._fh = self._tmp_path.open("w", encoding="utf-8", newline="", buffering=65536)
            self._writer = csv.writer(self._fh)
            self._writer.writerow(_csv_header(detect=detect, wf_names=wf_names))
        except BaseException:
            self.abort()
            raise

    def writerow(self, row: list) -> None:
        self._writer.writerow(row)

    def publish(self) -> None:
        if self._fh is None:
            return
        try:
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._fh.close()
            self._fh = None
            os.replace(self._tmp_path, self._final_path)
        except BaseException:
            self.abort()
            raise

    def abort(self) -> None:
        fh = self._fh
        self._fh = None
        if fh is not None:
            try:
                fh.close()
            except OSError:
                pass
        try:
            self._tmp_path.unlink(missing_ok=True)
        except OSError:
            pass


def run_plan(
    job: dict,
    *,
    radio=None,
    artifacts_dir: Path | None = None,
    clock=time.monotonic,
    sleep=time.sleep,
    stop_check=None,
    getppid=None,
    parent_pid: int | None = None,
) -> dict:
    """Re-validate job, execute slotted TX/RX schedule on Pluto, publish CSV artifact."""
    selector, limits, cfg, action_timeout_s = _validate_job_common(job)
    artifact_name = job.get("artifact_name")
    if type(artifact_name) is not str or not ARTIFACT_NAME_RE.fullmatch(artifact_name):
        raise ValueError("invalid artifact_name")
    out_dir = Path(artifacts_dir) if artifacts_dir is not None else (Path.cwd() / "artifacts")

    t_job_start = clock()
    job_deadline_s = t_job_start + max(0.5, action_timeout_s - WORKER_DEADLINE_MARGIN_S)

    sample_rate = cfg["sample_rate"]
    slot_samples = cfg["slot_samples"]
    slot_period_us = cfg["slot_period_us"]
    channels = list(cfg["channels"])
    tx_gain_db = cfg["tx_gain_db"]
    rx_gain_db = cfg["rx_gain_db"]
    repeat = cfg["repeat"]
    lbt_threshold_db = cfg["lbt_threshold_db"]
    detect_enabled = cfg["detect"]

    raw_waveforms: dict[str, np.ndarray] = {}
    tx_waveforms: dict[str, np.ndarray] = {}
    wf_names = sorted(cfg["waveforms"].keys())
    for name in wf_names:
        wf = decode_waveform(cfg["waveforms"][name], max_samples=slot_samples)
        raw_waveforms[name] = wf
        if wf.size == slot_samples:
            tx_waveforms[name] = wf
        else:
            padded = np.zeros(slot_samples, dtype=np.complex64)
            padded[: wf.size] = wf
            tx_waveforms[name] = padded

    parsed_tokens = parse_schedule(
        cfg["schedule"],
        num_channels=len(channels),
        waveforms=raw_waveforms,
    )
    has_tx = any(kind in ("t", "l") for kind, _, _ in parsed_tokens)
    if has_tx and not limits.tx_enabled:
        raise ValueError("TX is disabled on this device (receive-only)")
    if has_tx and limits.tx_allowed_channels is not None and 0 not in limits.tx_allowed_channels:
        raise ValueError("TX channel 0 is not allowed on this device")

    detector = _prepare_detector(raw_waveforms, slot_samples) if detect_enabled else None

    getppid_fn = os.getppid if getppid is None else getppid
    expected_ppid = getppid_fn() if parent_pid is None else parent_pid

    def _parent_dead() -> bool:
        return getppid_fn() != expected_ppid

    def _check_stop_and_deadline() -> None:
        if _parent_dead():
            raise _WorkerTerminated("parent process exited")
        if stop_check is not None and stop_check():
            raise _WorkerStopped("worker stop requested")
        if clock() >= job_deadline_s:
            raise RuntimeError("run exceeded action time budget")

    def _sleep_until(target_s: float) -> float:
        while True:
            if _parent_dead():
                raise _WorkerTerminated("parent process exited")
            if stop_check is not None and stop_check():
                raise _WorkerStopped("worker stop requested")
            now = clock()
            if now >= job_deadline_s:
                raise RuntimeError("run exceeded action time budget")
            remaining = target_s - now
            if remaining <= 0.0:
                return now
            step = min(remaining, MAX_SLEEP_SLICE_S, max(0.0, job_deadline_s - now))
            if step > 0.0:
                sleep(step)

    if _parent_dead():
        raise _WorkerTerminated("parent process exited")

    owned = radio is None
    if owned:
        radio = _connect_pluto(selector["uri"])

    achieved_periods_us = array("d")
    retune_samples_us = array("d")
    prev_slot_start_s: float | None = None
    slot_idx = 0
    overruns = 0
    tx_slots = 0
    rx_slots = 0
    lbt_deferrals = 0
    use_fastlock = False
    duration_s = 0.0
    csv_stream: _AtomicCsvStream | None = None

    try:
        try:
            # Verify hw_serial before any TX, configuration, or artifact file creation.
            _verify_serial(radio, selector["serial"])
            try:
                # Disable DDS first thing, non-cyclic TX, no RF loopback, reset filters/channels.
                _initial_quiet(radio)

                radio.sample_rate = int(sample_rate)
                rf_bw = min(int(sample_rate), MAX_RF_BANDWIDTH_HZ)
                if hasattr(radio, "rx_rf_bandwidth"):
                    radio.rx_rf_bandwidth = rf_bw
                if hasattr(radio, "tx_rf_bandwidth"):
                    radio.tx_rf_bandwidth = rf_bw
                radio.gain_control_mode_chan0 = "manual"
                radio.rx_hardwaregain_chan0 = float(rx_gain_db)
                if hasattr(radio, "rx_enabled_channels"):
                    radio.rx_enabled_channels = [0]
                radio.rx_buffer_size = int(slot_samples)

                rxadc = getattr(radio, "_rxadc", None)
                if rxadc is not None and hasattr(rxadc, "set_kernel_buffers_count"):
                    rxadc.set_kernel_buffers_count(1)
                if hasattr(radio, "_rx_buffer_num_blocks"):
                    radio._rx_buffer_num_blocks = 1

                if hasattr(radio, "tx_enabled_channels"):
                    radio.tx_enabled_channels = [0]

                # Refresh Linux CCF core->rate from hardware before writing LOs so a prior
                # fastlock_recall cannot cause clk_set_rate to skip a real frequency change.
                _refresh_lo_cache(radio)

                # Store validated channel frequencies as AD9361 FastLock profiles while TX is quiet.
                stored_profiles: set[int] = set()
                fl_channels = find_fastlock_channels(radio)
                if fl_channels is not None:
                    rx_fl_ch, tx_fl_ch = fl_channels
                    fl_ok = True
                    for idx, freq in enumerate(channels):
                        _check_stop_and_deadline()
                        radio.rx_lo = int(freq)
                        radio.tx_lo = int(freq)
                        try:
                            rx_fl_ch.attrs["fastlock_store"].value = str(idx)
                            tx_fl_ch.attrs["fastlock_store"].value = str(idx)
                        except Exception:
                            stored_profiles.clear()
                            fl_ok = False
                            break
                        stored_profiles.add(idx)
                    use_fastlock = fl_ok

                current_channel: int | None = None

                def tune_channel(chan_idx: int) -> float:
                    nonlocal current_channel
                    if chan_idx < 0 or chan_idx >= len(channels):
                        raise RuntimeError("channel index out of validated bounds")
                    if current_channel == chan_idx:
                        return 0.0
                    t0 = clock()
                    if use_fastlock:
                        if chan_idx not in stored_profiles:
                            raise RuntimeError("refusing to recall unstored FastLock profile")
                        rx_fl_ch.attrs["fastlock_recall"].value = str(chan_idx)
                        tx_fl_ch.attrs["fastlock_recall"].value = str(chan_idx)
                    else:
                        freq = int(channels[chan_idx])
                        radio.rx_lo = freq
                        radio.tx_lo = freq
                    dt_us = max(0.0, (clock() - t0) * 1_000_000.0)
                    retune_samples_us.append(dt_us)
                    current_channel = chan_idx
                    return dt_us

                # Always tune onto a validated channel BEFORE raising TX gain.
                _check_stop_and_deadline()
                initial_chan = next((ch for _, ch, _ in parsed_tokens if ch is not None), 0)
                tune_channel(initial_chan)

                # Raise TX gain only after serial verification, tuning, and stop/deadline check.
                _check_stop_and_deadline()
                if has_tx:
                    radio.tx_hardwaregain_chan0 = float(tx_gain_db)
                else:
                    radio.tx_hardwaregain_chan0 = MIN_TX_GAIN_DB

                csv_stream = _AtomicCsvStream(
                    out_dir,
                    artifact_name,
                    detect=detect_enabled,
                    wf_names=wf_names,
                )

                period_s = float(slot_period_us) / 1_000_000.0
                t_run_start = clock()

                def begin_slot() -> tuple[float, float, float]:
                    nonlocal prev_slot_start_s
                    scheduled_s = t_run_start + slot_idx * period_s
                    actual_s = _sleep_until(scheduled_s)
                    if prev_slot_start_s is not None:
                        achieved_periods_us.append(max(0.0, (actual_s - prev_slot_start_s) * 1_000_000.0))
                    prev_slot_start_s = actual_s
                    start_us = max(0.0, (actual_s - t_run_start) * 1_000_000.0)
                    return scheduled_s, actual_s, start_us

                def finish_row(
                    scheduled_s: float,
                    start_us: float,
                    kind: str,
                    channel,
                    waveform: str,
                    energy_dbfs,
                    det_peak,
                    det_offset,
                    det_wf: str,
                    per_wf: dict[str, tuple[float, int]] | None,
                    retune_us: float,
                ) -> None:
                    nonlocal slot_idx, overruns
                    end_s = clock()
                    overrun = 1 if end_s > (scheduled_s + period_s) else 0
                    overruns += overrun
                    row = [
                        slot_idx,
                        f"{start_us:.3f}",
                        kind,
                        "" if channel is None else channel,
                        waveform,
                        "" if energy_dbfs is None else f"{energy_dbfs:.3f}",
                        "" if det_peak is None else f"{det_peak:.6f}",
                        "" if det_offset is None else det_offset,
                        det_wf,
                    ]
                    if detect_enabled:
                        for name in wf_names:
                            if per_wf is not None and name in per_wf:
                                pk, off = per_wf[name]
                                row.append(f"{pk:.6f}")
                                row.append(off)
                            else:
                                row.append("")
                                row.append("")
                    row.extend([f"{retune_us:.3f}", overrun])
                    csv_stream.writerow(row)
                    slot_idx += 1

                def do_rx_slot(kind: str, chan_idx: int, wf_label: str) -> float:
                    nonlocal rx_slots
                    scheduled_s, _actual_s, start_us = begin_slot()
                    retune_us = tune_channel(chan_idx)
                    _check_stop_and_deadline()
                    samples = np.asarray(radio.rx(), dtype=np.complex128).ravel()
                    if samples.size == 0 or not np.isfinite(samples).all():
                        raise RuntimeError("radio returned invalid RX samples")
                    rx_slots += 1
                    energy = compute_energy_dbfs(samples)
                    det_peak = None
                    det_offset = None
                    det_wf = ""
                    per_wf = None
                    if detector is not None:
                        per_wf, det_wf, det_peak, det_offset = detect_waveforms(samples, detector)
                    finish_row(
                        scheduled_s, start_us, kind, chan_idx, wf_label,
                        energy, det_peak, det_offset, det_wf, per_wf, retune_us,
                    )
                    return energy

                def do_tx_slot(kind: str, chan_idx: int, wf_name: str) -> None:
                    nonlocal tx_slots
                    scheduled_s, _actual_s, start_us = begin_slot()
                    retune_us = tune_channel(chan_idx)
                    _check_stop_and_deadline()
                    radio.tx(tx_waveforms[wf_name])
                    tx_slots += 1
                    finish_row(
                        scheduled_s, start_us, kind, chan_idx, wf_name,
                        None, None, None, "", None, retune_us,
                    )

                def do_idle_slot(kind: str, chan_idx, wf_label: str) -> None:
                    scheduled_s, _actual_s, start_us = begin_slot()
                    finish_row(
                        scheduled_s, start_us, kind, chan_idx, wf_label,
                        None, None, None, "", None, 0.0,
                    )

                for _rep in range(repeat):
                    for tok_kind, chan_idx, wf_name in parsed_tokens:
                        if tok_kind == "i":
                            do_idle_slot("idle", None, "")
                        elif tok_kind == "r":
                            do_rx_slot("rx", chan_idx, "")
                        elif tok_kind == "t":
                            do_tx_slot("tx", chan_idx, wf_name)
                        elif tok_kind == "l":
                            energy = do_rx_slot("lbt_rx", chan_idx, wf_name)
                            if energy < lbt_threshold_db:
                                do_tx_slot("lbt_tx", chan_idx, wf_name)
                            else:
                                lbt_deferrals += 1
                                do_idle_slot("lbt_defer", chan_idx, wf_name)

                # Wait for the final slot's scheduled playout before muting TX and destroying DMA buffers.
                if slot_idx > 0:
                    _sleep_until(t_run_start + slot_idx * period_s)

                duration_s = max(0.0, clock() - t_run_start)
            finally:
                quiet_radio(radio)
        finally:
            if owned:
                _close_radio(radio)
        if csv_stream is not None:
            csv_stream.publish()
    except BaseException:
        if csv_stream is not None:
            csv_stream.abort()
        raise

    if achieved_periods_us:
        p50_us, p99_us, max_us = _percentiles_us(achieved_periods_us)
    else:
        p50_us, p99_us, max_us = _percentiles_us([duration_s * 1_000_000.0])
    retune_p50_us, retune_p99_us, _ = _percentiles_us(retune_samples_us)

    return {
        "event": "run",
        "ok": True,
        "slots": slot_idx,
        "duration_s": round(duration_s, 6),
        "slot_period_us_p50": p50_us,
        "slot_period_us_p99": p99_us,
        "slot_period_us_max": max_us,
        "overruns": overruns,
        "tx_slots": tx_slots,
        "rx_slots": rx_slots,
        "lbt_deferrals": lbt_deferrals,
        "fastlock": bool(use_fastlock),
        "retune_us_p50": retune_p50_us,
        "retune_us_p99": retune_p99_us,
        "artifacts": [artifact_name],
    }


def _next_job(jobs_dir: Path, seen: set[str]) -> tuple[Path, str] | None:
    if not jobs_dir.is_dir():
        return None
    candidates: list[tuple[int, str, str]] = []
    try:
        with os.scandir(jobs_dir) as entries:
            for entry in entries:
                name = entry.name
                if name.startswith(".") or name in seen:
                    continue
                match = JOB_NAME_RE.fullmatch(name)
                if match is not None:
                    candidates.append((int(match.group(1)), name, match.group(1)))
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort()
    _, name, run_num = candidates[0]
    return jobs_dir / name, run_num


def _process_job_file(
    job_path: Path,
    *,
    run_num: str,
    results_dir: Path,
    artifacts_dir: Path,
    radio,
    startup_selector: dict[str, str],
    startup_limits,
    stop_check,
    clock=time.monotonic,
    sleep=time.sleep,
    getppid=None,
    parent_pid: int | None = None,
) -> bool:
    """Validate and execute one queued job file; return True if stop was requested."""
    job_stem = f"run-{run_num}"
    expected_artifact = f"{job_stem}.csv"
    result_path = results_dir / f"{job_stem}.json"
    stopped = False
    try:
        job = read_json_file(job_path)
        job_id = job.get("job_id")
        if job_id is not None and job_id != job_stem:
            raise ValueError("job_id does not match job filename")
        if job.get("artifact_name") != expected_artifact:
            raise ValueError("artifact_name does not match job filename")
        job_selector = validate_selector(job.get("selector"))
        if job_selector != startup_selector:
            raise ValueError("job selector does not match worker selector")
        job_limits = parse_device_limits(job.get("device_limits"))
        if job_limits != startup_limits:
            raise ValueError("job device_limits do not match worker limits")
        summary = run_plan(
            job,
            radio=radio,
            artifacts_dir=artifacts_dir,
            clock=clock,
            sleep=sleep,
            stop_check=stop_check,
            getppid=getppid,
            parent_pid=parent_pid,
        )
        write_json_atomic(result_path, summary)
    except _WorkerStopped:
        stopped = True
    except (_WorkerTerminated, KeyboardInterrupt, _QuietRadioError):
        raise
    except BaseException as exc:
        if isinstance(exc, SystemExit):
            raise
        err_payload = {
            "event": "run",
            "ok": False,
            "error": sanitize_error(str(exc) or type(exc).__name__),
        }
        write_json_atomic(result_path, err_payload)
    finally:
        try:
            job_path.unlink(missing_ok=True)
        except OSError:
            pass
    return stopped


def run_worker_loop(
    work_dir: Path,
    *,
    radio=None,
    poll_interval_s: float = WORKER_POLL_INTERVAL_S,
    clock=time.monotonic,
    sleep=time.sleep,
    getppid=None,
    parent_pid: int | None = None,
) -> int:
    """Connect once, verify serial, probe FastLock, signal readiness, and serve jobs."""
    work_dir = Path(work_dir)
    if not work_dir.is_absolute() or not work_dir.is_dir() or work_dir.is_symlink():
        raise ValueError("work_dir must be an absolute existing directory")

    getppid_fn = os.getppid if getppid is None else getppid
    expected_ppid = getppid_fn() if parent_pid is None else parent_pid

    def _parent_dead() -> bool:
        return getppid_fn() != expected_ppid

    startup_spec = read_json_file(work_dir / "worker.json")
    startup_selector, startup_limits, _startup_cfg, _action_timeout_s = _validate_job_common(startup_spec)

    jobs_dir = work_dir / "jobs"
    results_dir = work_dir / "results"
    artifacts_dir = work_dir / "artifacts"
    jobs_dir.mkdir(exist_ok=True)
    results_dir.mkdir(exist_ok=True)
    artifacts_dir.mkdir(exist_ok=True)
    ready_path = work_dir / "ready.json"
    stop_path = work_dir / "stop"

    if _parent_dead():
        raise _WorkerTerminated("parent process exited")

    owned = radio is None
    if owned:
        radio = _connect_pluto(startup_selector["uri"])
    try:
        # Verify hw_serial before touching any radio state.
        _verify_serial(radio, startup_selector["serial"])
        try:
            _initial_quiet(radio)
            fastlock = find_fastlock_channels(radio) is not None
            quiet_radio(radio)
            if _parent_dead():
                raise _WorkerTerminated("parent process exited")
            if stop_path.exists():
                return 0
            write_json_atomic(
                ready_path,
                {
                    "event": "ready",
                    "ok": True,
                    "serial": startup_selector["serial"],
                    "fastlock": bool(fastlock),
                },
            )
            seen_jobs: set[str] = set()
            while not stop_path.exists():
                if _parent_dead():
                    raise _WorkerTerminated("parent process exited")
                found = _next_job(jobs_dir, seen_jobs)
                if found is None:
                    sleep(poll_interval_s)
                    continue
                job_path, run_num = found
                seen_jobs.add(job_path.name)
                if _process_job_file(
                    job_path,
                    run_num=run_num,
                    results_dir=results_dir,
                    artifacts_dir=artifacts_dir,
                    radio=radio,
                    startup_selector=startup_selector,
                    startup_limits=startup_limits,
                    stop_check=stop_path.exists,
                    clock=clock,
                    sleep=sleep,
                    getppid=getppid_fn,
                    parent_pid=expected_ppid,
                ):
                    break
        finally:
            quiet_radio(radio)
    finally:
        if owned:
            _close_radio(radio)
    return 0


def _install_sigterm_handler() -> None:
    def _on_term(_signum, _frame):
        raise _WorkerTerminated("worker terminated")

    signal.signal(signal.SIGTERM, _on_term)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work-dir", required=True)
    args = parser.parse_args(argv)
    _install_sigterm_handler()
    initial_ppid = os.getppid()
    try:
        _set_pdeathsig(signal.SIGTERM)
        return run_worker_loop(Path(args.work_dir), parent_pid=initial_ppid)
    except _WorkerTerminated:
        err = {"event": "error", "ok": False, "error": "worker terminated"}
        print(MARKER + json.dumps(err, separators=(",", ":"), allow_nan=False), flush=True)
        return 143
    except BaseException as exc:
        if isinstance(exc, SystemExit):
            raise
        err = {
            "event": "error",
            "ok": False,
            "error": sanitize_error(str(exc) or type(exc).__name__),
        }
        print(MARKER + json.dumps(err, separators=(",", ":"), allow_nan=False), flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
