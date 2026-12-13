"""Supervised long-lived worker for ADALM-Pluto ms-level slotted and closed-loop TX/RX execution.

Imports pyadi-iio (adi) lazily only when opening a real radio and imports phy lazily
only inside the closed_loop path. Validates its startup specification and re-validates
every job before touching hardware, checks hw_serial before any TX or configuration,
never enables DDS/cyclic TX/RF loopback, enforces rolling TX duty caps and dead-man
heartbeat muting, and always restores a quiet radio state gain-first on every exit.
"""
from __future__ import annotations

import argparse
from array import array
import base64
from collections.abc import Mapping
import csv
import gc
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import stat
import sys
import threading
import time
import weakref

import numpy as np

from remoterf_device_core.integrations._process_worker import _set_pdeathsig
from remoterf_device_core.integrations.payload import IntegrationError

from . import control
from .validator import (
    CLOSED_LOOP_PROFILE,
    DUTY_WINDOW_SLOTS,
    HELLO_TIMEOUT_S,
    MAX_IQ_AMPLITUDE,
    MIN_TX_GAIN_DB,
    decode_waveform,
    parse_adapter_options,
    parse_device_limits,
    parse_schedule,
    validate_configuration,
    validate_selector,
)


MARKER = "RRF_PLUTO_FASTSLOT "
RX_FULL_SCALE = 2048.0  # 12-bit signed AD9361 ADC full scale in pyadi-iio
MIN_ENERGY_DBFS = -120.0
WORKER_POLL_INTERVAL_S = 0.005
MAX_SLEEP_SLICE_S = 0.01
START_ALIGN_FINE_WINDOW_S = 0.003
START_ALIGN_FINE_SLEEP_S = 0.0005
START_ALIGN_SPIN_WINDOW_S = 0.0005
WORKER_DEADLINE_MARGIN_S = 3.5
MAX_RF_BANDWIDTH_HZ = 56_000_000
HELLO_INTERVAL_S = 0.1
MAX_DECISION_LEAD_SLOTS = 1024
END_REPEAT_COUNT = 3
MAX_DRAIN_PER_CALL = 256
_CLOSED_LOOP_CSV_FLUSH_BATCH = 256
_CLOSED_LOOP_CSV_FLUSH_SLACK_S = 0.002
ARTIFACT_NAME_RE = re.compile(r"run-\d{4,}\.csv")
JOB_NAME_RE = re.compile(r"run-(\d{4,})\.json")
_IPV4_RE = re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}\b")
_PATH_RE = re.compile(r"(?:(?<=^)|(?<=[\s'\"(=:]))/(?:[\w.\-]+/)*[\w.\-]+")
_MAX_ERROR_CHARS = 200
_MAX_JOB_BYTES = 256 * 1024
_CONFIGURED_SAMPLE_RATES: weakref.WeakKeyDictionary[object, int] = weakref.WeakKeyDictionary()


def _phy():
    """Load the built-in burst PHY lazily (closed_loop path only)."""
    from . import phy

    return phy


class _WorkerTerminated(BaseException):
    """Raised on SIGTERM so finally blocks quiet the radio without except Exception swallowing it."""


class _WorkerStopped(BaseException):
    """Raised when the stop sentinel file is observed during an active job."""


class _QuietRadioError(RuntimeError):
    """Raised when hardware quieting fails so the worker exits non-zero into PoE safe-park."""


class _RollingDutyTracker:
    """100-slot sliding window tracker enforcing at most cap TX slots per window."""

    def __init__(self, cap: int, window: int = DUTY_WINDOW_SLOTS) -> None:
        self.cap = int(cap)
        self.window = int(window)
        self._ring = [0] * self.window
        self._pos = 0
        self._count = 0

    @property
    def current_count(self) -> int:
        return self._count

    def can_tx(self) -> bool:
        return (self._count - self._ring[self._pos] + 1) <= self.cap

    def record(self, transmitted: bool) -> int:
        flag = 1 if transmitted else 0
        self._count += flag - self._ring[self._pos]
        self._ring[self._pos] = flag
        self._pos = (self._pos + 1) % self.window
        return self._count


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


def _has_attr(obj, name: str) -> bool:
    """Check attribute presence without triggering pyadi-iio property getters over IIO."""
    return name in getattr(obj, "__dict__", ()) or hasattr(type(obj), name)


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
    if not _has_attr(radio, "dds_scales"):
        return
    num_tx = getattr(radio, "_num_tx_channels", None)
    if type(num_tx) is int and num_tx > 0:
        radio.dds_scales = [0] * (num_tx * 2)
        return
    scales = radio.dds_scales
    if scales is not None:
        radio.dds_scales = [0] * len(scales)


def _clear_fpga_filter(radio, attr: str) -> None:
    if _has_attr(radio, attr) and getattr(radio, attr):
        setattr(radio, attr, False)


def quiet_radio(radio) -> None:
    """Mute TX gain FIRST, disable DDS and cyclic mode, destroy buffers, and reset hygiene.

    Attempts every teardown step even if one fails or SIGTERM arrives mid-cleanup,
    then re-raises so callers cannot continue with an unverified radio state.
    """
    retry_cyclic = False

    def _disable_cyclic_first() -> None:
        nonlocal retry_cyclic
        if not _has_attr(radio, "tx_cyclic_buffer"):
            return
        try:
            radio.tx_cyclic_buffer = False
        except Exception:
            # pyadi-iio raises if _txbuf is still allocated; retry right after tx_destroy_buffer.
            if getattr(radio, "_txbuf", None):
                retry_cyclic = True
                return
            raise

    def _disable_cyclic_retry() -> None:
        if retry_cyclic and _has_attr(radio, "tx_cyclic_buffer"):
            radio.tx_cyclic_buffer = False

    steps = [
        lambda: setattr(radio, "tx_hardwaregain_chan0", MIN_TX_GAIN_DB),
        lambda: setattr(radio, "tx_hardwaregain_chan1", MIN_TX_GAIN_DB) if _has_attr(radio, "tx_hardwaregain_chan1") else None,
        lambda: radio.disable_dds() if _has_attr(radio, "disable_dds") else None,
        lambda: _zero_dds_scales(radio),
        _disable_cyclic_first,
        lambda: radio.tx_destroy_buffer() if _has_attr(radio, "tx_destroy_buffer") else None,
        lambda: radio.rx_destroy_buffer() if _has_attr(radio, "rx_destroy_buffer") else None,
        _disable_cyclic_retry,
        lambda: setattr(radio, "loopback", 0) if _has_attr(radio, "loopback") else None,
        lambda: _clear_fpga_filter(radio, "rx_dec8_filter_en"),
        lambda: _clear_fpga_filter(radio, "tx_int8_filter_en"),
        lambda: setattr(radio, "rx_enabled_channels", [0]) if _has_attr(radio, "rx_enabled_channels") else None,
        lambda: setattr(radio, "tx_enabled_channels", [0]) if _has_attr(radio, "tx_enabled_channels") else None,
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


def _validate_job_common(
    job: dict,
    *,
    wall_clock=time.time,
    check_start_at_clock: bool = True,
):
    if type(job) is not dict:
        raise ValueError("job payload must be an object")
    selector = validate_selector(job.get("selector"))
    limits = parse_device_limits(job.get("device_limits"))
    adapter_opts = parse_adapter_options(job.get("adapter_options"))
    action_timeout_s = job.get("action_timeout_s", 30.0)
    cfg = validate_configuration(
        job.get("profile"),
        job.get("configuration"),
        device_limits=job.get("device_limits"),
        action_timeout_s=action_timeout_s,
        adapter_options=job.get("adapter_options"),
        wall_clock=wall_clock,
        check_start_at_clock=check_start_at_clock,
    )
    return selector, limits, adapter_opts, cfg, float(action_timeout_s)


def _wait_for_start_at(
    target_wall_s: float,
    *,
    clock,
    wall_clock,
    sleep,
    job_deadline_s: float,
    check_stop_and_deadline,
    on_poll=None,
) -> bool:
    """Wait until wall_clock() >= target_wall_s with coarse sleeps then fine/spin approach.

    Uses coarse slices (<= MAX_SLEEP_SLICE_S) until ~3 ms before target_wall_s, then short
    sleeps (<= 0.5 ms) and a brief spin (< 0.5 ms on real time.sleep) so slot-0 start error
    is typically < 0.5 ms while stop/deadline/parent/heartbeat checks keep running.
    Returns True if on_poll() signals early termination (e.g. controller heartbeat lost).
    """
    real_sleep = sleep is time.sleep
    coarse_cutoff = START_ALIGN_FINE_WINDOW_S + 0.0001
    fine_cutoff = START_ALIGN_SPIN_WINDOW_S + 0.0001
    while True:
        check_stop_and_deadline()
        if on_poll is not None and on_poll():
            return True
        rem_wall = target_wall_s - float(wall_clock())
        if rem_wall <= 0.0:
            return False
        rem_deadline = max(0.0, job_deadline_s - clock())
        if rem_wall > coarse_cutoff:
            step = min(
                rem_wall - START_ALIGN_FINE_WINDOW_S,
                MAX_SLEEP_SLICE_S,
                rem_deadline,
            )
            if step > 0.0:
                sleep(step)
        elif rem_wall > fine_cutoff:
            step = min(
                rem_wall - START_ALIGN_SPIN_WINDOW_S,
                START_ALIGN_FINE_SLEEP_S,
                rem_deadline,
            )
            if step > 0.0:
                sleep(step)
        elif not real_sleep:
            step = min(rem_wall, 0.0001, rem_deadline)
            if step > 0.0:
                sleep(step)


def _verify_serial(radio, expected_serial: str) -> str:
    actual = read_hw_serial(radio)
    if not actual or actual.lower() != expected_serial.lower():
        raise RuntimeError("connected Pluto hw_serial does not match selector")
    return actual


def _refresh_lo_cache(radio) -> None:
    """Read back rx_lo/tx_lo so Linux CCF refreshes core->rate after FastLock recall."""
    if _has_attr(radio, "rx_lo"):
        _ = radio.rx_lo
    if _has_attr(radio, "tx_lo"):
        _ = radio.tx_lo


def _initial_quiet(radio) -> None:
    radio.disable_dds()
    radio.tx_hardwaregain_chan0 = MIN_TX_GAIN_DB
    if _has_attr(radio, "tx_hardwaregain_chan1"):
        radio.tx_hardwaregain_chan1 = MIN_TX_GAIN_DB
    _zero_dds_scales(radio)
    if _has_attr(radio, "tx_destroy_buffer"):
        radio.tx_destroy_buffer()
    if _has_attr(radio, "rx_destroy_buffer"):
        radio.rx_destroy_buffer()
    if _has_attr(radio, "loopback"):
        radio.loopback = 0
    if _has_attr(radio, "tx_cyclic_buffer"):
        radio.tx_cyclic_buffer = False
    _clear_fpga_filter(radio, "rx_dec8_filter_en")
    _clear_fpga_filter(radio, "tx_int8_filter_en")
    if _has_attr(radio, "rx_enabled_channels"):
        radio.rx_enabled_channels = [0]
    if _has_attr(radio, "tx_enabled_channels"):
        radio.tx_enabled_channels = [0]


def _configure_sample_rate(radio, sample_rate: int) -> None:
    sr_int = int(sample_rate)
    cached = None
    try:
        cached = _CONFIGURED_SAMPLE_RATES.get(radio)
    except TypeError:
        cached = None
    if cached == sr_int:
        try:
            if int(round(float(radio.sample_rate))) == sr_int:
                return
        except Exception:
            pass
    radio.sample_rate = sr_int
    try:
        _CONFIGURED_SAMPLE_RATES[radio] = sr_int
    except TypeError:
        pass


def _setup_radio_and_fastlock(
    radio,
    *,
    sample_rate: int,
    rx_gain_db: float,
    rx_buffer_size: int,
    channels: list[int],
    clock,
    check_stop,
):
    """Quiet radio, configure sample rate/RX/buffers, store FastLock profiles, return tuner."""
    check_stop()
    _initial_quiet(radio)
    check_stop()

    _configure_sample_rate(radio, int(sample_rate))
    check_stop()

    rf_bw = min(int(sample_rate), MAX_RF_BANDWIDTH_HZ)
    if _has_attr(radio, "rx_rf_bandwidth"):
        radio.rx_rf_bandwidth = rf_bw
    if _has_attr(radio, "tx_rf_bandwidth"):
        radio.tx_rf_bandwidth = rf_bw
    check_stop()

    radio.gain_control_mode_chan0 = "manual"
    radio.rx_hardwaregain_chan0 = float(rx_gain_db)
    if _has_attr(radio, "rx_enabled_channels"):
        radio.rx_enabled_channels = [0]
    radio.rx_buffer_size = int(rx_buffer_size)

    rxadc = getattr(radio, "_rxadc", None)
    if rxadc is not None and hasattr(rxadc, "set_kernel_buffers_count"):
        rxadc.set_kernel_buffers_count(1)
    if _has_attr(radio, "_rx_buffer_num_blocks"):
        radio._rx_buffer_num_blocks = 1

    if _has_attr(radio, "tx_enabled_channels"):
        radio.tx_enabled_channels = [0]
    check_stop()

    # Refresh Linux CCF core->rate from hardware before writing LOs so a prior
    # fastlock_recall cannot cause clk_set_rate to skip a real frequency change.
    _refresh_lo_cache(radio)
    check_stop()

    stored_profiles: set[int] = set()
    fl_channels = find_fastlock_channels(radio)
    use_fastlock = False
    rx_fl_ch = tx_fl_ch = None
    if fl_channels is not None:
        rx_fl_ch, tx_fl_ch = fl_channels
        fl_ok = True
        for idx, freq in enumerate(channels):
            check_stop()
            radio.rx_lo = int(freq)
            check_stop()
            radio.tx_lo = int(freq)
            check_stop()
            try:
                rx_fl_ch.attrs["fastlock_store"].value = str(idx)
                tx_fl_ch.attrs["fastlock_store"].value = str(idx)
            except Exception:
                stored_profiles.clear()
                fl_ok = False
                break
            stored_profiles.add(idx)
        use_fastlock = fl_ok

    current_rx_channel: list[int | None] = [None]
    current_tx_channel: list[int | None] = [None]
    retune_samples_us = array("d")
    rx_recall_attr = rx_fl_ch.attrs["fastlock_recall"] if use_fastlock else None
    tx_recall_attr = tx_fl_ch.attrs["fastlock_recall"] if use_fastlock else None
    profile_strs = tuple(str(i) for i in range(len(channels)))
    channel_freqs = tuple(int(f) for f in channels)

    def tune_rx(chan_idx: int) -> float:
        if chan_idx < 0 or chan_idx >= len(channel_freqs):
            raise RuntimeError("channel index out of validated bounds")
        if current_rx_channel[0] == chan_idx:
            return 0.0
        t0 = clock()
        if use_fastlock:
            if chan_idx not in stored_profiles:
                raise RuntimeError("refusing to recall unstored FastLock profile")
            rx_recall_attr.value = profile_strs[chan_idx]
        else:
            radio.rx_lo = channel_freqs[chan_idx]
        dt_us = max(0.0, (clock() - t0) * 1_000_000.0)
        retune_samples_us.append(dt_us)
        current_rx_channel[0] = chan_idx
        return dt_us

    def tune_tx(chan_idx: int) -> float:
        if chan_idx < 0 or chan_idx >= len(channel_freqs):
            raise RuntimeError("channel index out of validated bounds")
        if current_tx_channel[0] == chan_idx:
            return 0.0
        t0 = clock()
        if use_fastlock:
            if chan_idx not in stored_profiles:
                raise RuntimeError("refusing to recall unstored FastLock profile")
            tx_recall_attr.value = profile_strs[chan_idx]
        else:
            radio.tx_lo = channel_freqs[chan_idx]
        dt_us = max(0.0, (clock() - t0) * 1_000_000.0)
        retune_samples_us.append(dt_us)
        current_tx_channel[0] = chan_idx
        return dt_us

    return (
        use_fastlock,
        tune_rx,
        tune_tx,
        current_rx_channel,
        current_tx_channel,
        retune_samples_us,
    )


def run_probe(job: dict, *, radio=None) -> dict:
    """Validate job, verify Pluto serial, check FastLock support, leave radio quiet."""
    selector, _limits, _opts, _cfg, _action_timeout_s = _validate_job_common(
        job, check_start_at_clock=False
    )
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


def _percentiles_us(values) -> tuple[float, float, float]:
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
    header.extend(["retune_us", "overrun", "reason"])
    return header


def _closed_loop_csv_header() -> list[str]:
    return [
        "slot",
        "start_us",
        "action",
        "reason",
        "ch",
        "mcs",
        "pwr_idx",
        "payload_len",
        "energy_dbfs",
        "rx_ok",
        "snr_db",
        "decision_lead_us",
        "duty_in_window",
        "retune_us",
        "overrun",
        "rx_us",
        "demod_us",
        "obs_sent_us",
    ]


class _AtomicCsvStream:
    """Stream CSV rows to a dot-prefixed temp file; publish via fsync + os.replace."""

    def __init__(
        self,
        artifacts_dir: Path,
        artifact_name: str,
        *,
        header: list[str],
    ) -> None:
        artifacts_dir.mkdir(parents=True, exist_ok=True)
        self._tmp_path = artifacts_dir / f".{artifact_name}.{os.getpid()}.{threading.get_ident()}.tmp"
        self._final_path = artifacts_dir / artifact_name
        self._fh = None
        try:
            self._fh = self._tmp_path.open("w", encoding="utf-8", newline="", buffering=65536)
            self._writer = csv.writer(self._fh)
            self._writer.writerow(header)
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


def _compute_max_payload(phy_mod, slot_samples: int, sps: int) -> int:
    max_cap = min(control.MAX_PAYLOAD, int(getattr(phy_mod, "MAX_PAYLOAD", control.MAX_PAYLOAD)))
    best = 0
    for mcs in (phy_mod.MCS_BPSK, phy_mod.MCS_QPSK, phy_mod.MCS_16QAM):
        if phy_mod.frame_samples(0, mcs, sps) > slot_samples:
            continue
        lo, hi = 0, max_cap
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if phy_mod.frame_samples(mid, mcs, sps) <= slot_samples:
                lo = mid
            else:
                hi = mid - 1
        if lo > best:
            best = lo
    return best


def run_closed_loop(
    job: dict,
    *,
    radio=None,
    artifacts_dir: Path | None = None,
    clock=time.monotonic,
    wall_clock=time.time,
    sleep=time.sleep,
    stop_check=None,
    getppid=None,
    parent_pid: int | None = None,
) -> dict:
    """Re-validate job, run UDP closed-loop slot loop with dead-man mute, publish CSV."""
    selector, limits, adapter_opts, cfg, action_timeout_s = _validate_job_common(
        job, wall_clock=wall_clock
    )
    artifact_name = job.get("artifact_name")
    if type(artifact_name) is not str or not ARTIFACT_NAME_RE.fullmatch(artifact_name):
        raise ValueError("invalid artifact_name")
    out_dir = Path(artifacts_dir) if artifacts_dir is not None else (Path.cwd() / "artifacts")

    t_job_start = clock()
    job_deadline_s = t_job_start + max(0.5, action_timeout_s - WORKER_DEADLINE_MARGIN_S)

    phy_mod = _phy()

    sample_rate = cfg["sample_rate"]
    slot_samples = cfg["slot_samples"]
    rx_samples = cfg["rx_samples"]
    tx_offset_us = cfg["tx_offset_us"]
    tx_offset_s = float(tx_offset_us) / 1_000_000.0
    slot_period_us = cfg["slot_period_us"]
    channels = list(cfg["channels"])
    tx_gain_db = cfg["tx_gain_db"]
    rx_gain_db = cfg["rx_gain_db"]
    sps = cfg["sps"]
    power_levels_db = list(cfg["power_levels_db"])
    max_slots = cfg["max_slots"]
    ctrl_cfg = cfg["controller"]
    ctrl_host = ctrl_cfg["host"]
    ctrl_port = int(ctrl_cfg["port"])
    key = base64.b64decode(ctrl_cfg["key_b64"].encode("ascii"), validate=True)
    heartbeat_ms = int(cfg["heartbeat_ms"])
    heartbeat_s = heartbeat_ms / 1000.0
    default_action = cfg["default_action"]
    start_at_unix_ms = cfg.get("start_at_unix_ms")

    cfg_duty = cfg.get("tx_duty_max_per_100")
    effective_duty_cap = (
        min(adapter_opts.tx_duty_max_per_100, cfg_duty)
        if cfg_duty is not None
        else adapter_opts.tx_duty_max_per_100
    )
    duty = _RollingDutyTracker(effective_duty_cap)

    tx_allowed = limits.tx_enabled and (
        limits.tx_allowed_channels is None or 0 in limits.tx_allowed_channels
    )
    valid_mcs = {phy_mod.MCS_BPSK, phy_mod.MCS_QPSK, phy_mod.MCS_16QAM}
    phy_max_payload = min(control.MAX_PAYLOAD, int(phy_mod.MAX_PAYLOAD))
    max_payload = _compute_max_payload(phy_mod, slot_samples, sps)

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

    if _parent_dead():
        raise _WorkerTerminated("parent process exited")

    run_nonce = control.generate_nonce()
    ctrl_ip = ipaddress.ip_address(ctrl_host)
    sock_family = socket.AF_INET6 if ctrl_ip.version == 6 else socket.AF_INET
    bind_host = "::" if sock_family == socket.AF_INET6 else "0.0.0.0"
    ctrl_addr = (ctrl_host, ctrl_port)

    sock = socket.socket(sock_family, socket.SOCK_DGRAM)
    sock.bind((bind_host, 0))
    sock.setblocking(False)

    def _send_udp(pkt: bytes) -> None:
        try:
            sock.sendto(pkt, ctrl_addr)
        except OSError:
            pass

    def _send_end(reason_name: str, slots_done: int, late_count: int = 0) -> None:
        code = control.END_REASON_CODES.get(reason_name, control.END_ERROR)
        pkt = control.encode_end(
            key,
            run_nonce,
            control.End(
                end_reason=code,
                slots=slots_done,
                late_decisions=min(max(0, int(late_count)), 0xFFFFFFFF),
            ),
        )
        for _ in range(END_REPEAT_COUNT):
            _send_udp(pkt)

    owned = radio is None
    if owned:
        try:
            radio = _connect_pluto(selector["uri"])
        except BaseException:
            sock.close()
            raise

    achieved_periods_us = array("d")
    retune_samples_us = array("d")
    rx_samples_us = array("d")
    demod_samples_us = array("d")
    obs_sent_samples_us = array("d")
    sample_rate_f = float(sample_rate)
    prev_slot_start_s: float | None = None
    slot_idx = 0
    overruns = 0
    tx_count = 0
    listen_count = 0
    idle_count = 0
    decision_missed = 0
    late_decisions = 0
    duty_blocked = 0
    invalid_decisions = 0
    rx_ok_count = 0
    bad_datagrams = 0
    use_fastlock = False
    duration_s = 0.0
    start_error_us: float | None = None
    end_reason: str | None = None
    csv_stream: _AtomicCsvStream | None = None
    gc_restore = False

    last_valid_rx_s: float | None = None
    pending_decisions: dict[int, tuple[control.Decision, float]] = {}
    pending_csv_rows: list[tuple] = []
    power_scales = [float(MAX_IQ_AMPLITUDE) * (10.0 ** (p / 20.0)) for p in power_levels_db]
    tx_buf = np.zeros(slot_samples, dtype=np.complex64)
    prev_tx_len = 0
    action_names = control.ACTION_NAMES
    reason_names = control.REASON_NAMES
    rx_fs_sq = RX_FULL_SCALE * RX_FULL_SCALE

    def _flush_csv_rows() -> None:
        if not pending_csv_rows or csv_stream is None:
            return
        writer = csv_stream.writerow
        for (
            row_s,
            row_start_us,
            row_act,
            row_reason,
            row_ch,
            row_mcs,
            row_pwr,
            row_plen,
            row_energy,
            row_rx_ok,
            row_snr,
            row_lead,
            row_duty,
            row_retune,
            row_overrun,
            row_rx_us,
            row_demod_us,
            row_obs_sent_us,
        ) in pending_csv_rows:
            writer([
                row_s,
                f"{row_start_us:.3f}",
                action_names[row_act],
                reason_names[row_reason],
                "" if row_ch is None else row_ch,
                row_mcs,
                row_pwr,
                row_plen,
                "" if row_energy is None else f"{row_energy:.3f}",
                1 if row_rx_ok else 0,
                "" if math.isnan(row_snr) else f"{row_snr:.3f}",
                "" if row_lead is None else f"{row_lead:.3f}",
                row_duty,
                f"{row_retune:.3f}",
                row_overrun,
                "" if row_rx_us is None else f"{row_rx_us:.3f}",
                "" if row_demod_us is None else f"{row_demod_us:.3f}",
                f"{row_obs_sent_us:.3f}",
            ])
        pending_csv_rows.clear()

    def _drain_socket(min_slot: int) -> None:
        nonlocal last_valid_rx_s, bad_datagrams, late_decisions
        for _ in range(MAX_DRAIN_PER_CALL):
            try:
                pkt, addr = sock.recvfrom(control.MAX_DATAGRAM_BYTES + 1)
            except BlockingIOError:
                break
            except OSError:
                break
            if len(pkt) > control.MAX_DATAGRAM_BYTES or not control.source_matches(addr, ctrl_host, ctrl_port):
                bad_datagrams += 1
                continue
            decoded = control.decode_datagram(
                pkt,
                key,
                expected_nonce=run_nonce,
                expected_types=(control.MSG_DECISION, control.MSG_KEEPALIVE),
            )
            if decoded is None:
                bad_datagrams += 1
                continue
            rx_now = clock()
            last_valid_rx_s = rx_now
            msg_type, _nonce, msg = decoded
            if msg_type == control.MSG_DECISION:
                if min_slot <= msg.for_slot <= min_slot + MAX_DECISION_LEAD_SLOTS:
                    pending_decisions[msg.for_slot] = (msg, rx_now)
                elif msg.for_slot < min_slot and (min_slot - msg.for_slot) <= MAX_DECISION_LEAD_SLOTS:
                    late_decisions += 1

    def _heartbeat_stale(now: float) -> bool:
        return last_valid_rx_s is None or (now - last_valid_rx_s) > heartbeat_s

    def _mute_now() -> None:
        radio.tx_hardwaregain_chan0 = MIN_TX_GAIN_DB

    def _wait_for_target_monotone(
        target_s: float,
        *,
        check_heartbeat: bool,
        min_slot: int,
        flush_csv: bool = False,
    ) -> tuple[float, bool]:
        while True:
            _check_stop_and_deadline()
            _drain_socket(min_slot)
            now = clock()
            if check_heartbeat and _heartbeat_stale(now):
                _mute_now()
                return now, True
            remaining = target_s - now
            if remaining <= 0.0:
                return now, False
            if flush_csv and pending_csv_rows and remaining > _CLOSED_LOOP_CSV_FLUSH_SLACK_S:
                _flush_csv_rows()
                now = clock()
                remaining = target_s - now
                if remaining <= 0.0:
                    continue
            step = min(remaining, MAX_SLEEP_SLICE_S, max(0.0, job_deadline_s - now))
            if step > 0.0:
                sleep(step)

    try:
        try:
            _verify_serial(radio, selector["serial"])
            try:
                (
                    use_fastlock,
                    tune_rx,
                    tune_tx,
                    current_rx_channel,
                    _current_tx_channel,
                    retune_samples_us,
                ) = _setup_radio_and_fastlock(
                    radio,
                    sample_rate=sample_rate,
                    rx_gain_db=rx_gain_db,
                    rx_buffer_size=rx_samples,
                    channels=channels,
                    clock=clock,
                    check_stop=_check_stop_and_deadline,
                )

                _check_stop_and_deadline()
                tune_rx(0)
                tune_tx(0)
                # Keep TX muted throughout handshake and optional start_at_unix_ms wait.
                radio.tx_hardwaregain_chan0 = MIN_TX_GAIN_DB

                csv_stream = _AtomicCsvStream(
                    out_dir,
                    artifact_name,
                    header=_closed_loop_csv_header(),
                )

                # Handshake: send HELLO every 100 ms up to 5 s until first valid controller datagram.
                first_slot_unix_us = int(start_at_unix_ms) * 1000 if start_at_unix_ms is not None else 0
                hello_pkt = control.encode_hello(
                    key,
                    run_nonce,
                    control.Hello(
                        slot_period_us=int(slot_period_us),
                        channels=len(channels),
                        power_levels=len(power_levels_db),
                        max_payload=max_payload,
                        first_slot_unix_us=first_slot_unix_us,
                    ),
                )
                handshake_start_s = clock()
                handshake_deadline_s = handshake_start_s + HELLO_TIMEOUT_S
                next_hello_s = handshake_start_s
                while last_valid_rx_s is None:
                    _check_stop_and_deadline()
                    now = clock()
                    if now >= next_hello_s:
                        _send_udp(hello_pkt)
                        next_hello_s = now + HELLO_INTERVAL_S
                    _drain_socket(0)
                    if last_valid_rx_s is not None:
                        break
                    now = clock()
                    if now >= handshake_deadline_s:
                        end_reason = "controller_unreachable"
                        break
                    step = min(
                        MAX_SLEEP_SLICE_S,
                        max(0.0, next_hello_s - now),
                        max(0.0, handshake_deadline_s - now),
                        max(0.0, job_deadline_s - now),
                    )
                    if step > 0.0:
                        sleep(step)

                # Optional wall-clock start alignment (radio stays quiet while waiting).
                if end_reason is None and start_at_unix_ms is not None:
                    def _poll_start_wait() -> bool:
                        _drain_socket(0)
                        if _heartbeat_stale(clock()):
                            _mute_now()
                            return True
                        return False

                    if _wait_for_start_at(
                        float(start_at_unix_ms) / 1000.0,
                        clock=clock,
                        wall_clock=wall_clock,
                        sleep=sleep,
                        job_deadline_s=job_deadline_s,
                        check_stop_and_deadline=_check_stop_and_deadline,
                        on_poll=_poll_start_wait,
                    ):
                        end_reason = "controller_lost"

                if end_reason is None:
                    _check_stop_and_deadline()
                    _drain_socket(0)
                    if _heartbeat_stale(clock()):
                        _mute_now()
                        end_reason = "controller_lost"
                    else:
                        period_s = float(slot_period_us) / 1_000_000.0
                        t_run_start = clock()
                        t_run_wall_s = float(wall_clock())
                        if start_at_unix_ms is not None:
                            start_error_us = round(
                                (t_run_wall_s - (float(start_at_unix_ms) / 1000.0)) * 1_000_000.0, 3
                            )
                        if tx_allowed:
                            radio.tx_hardwaregain_chan0 = float(tx_gain_db)
                        else:
                            radio.tx_hardwaregain_chan0 = MIN_TX_GAIN_DB

                        if gc.isenabled():
                            gc.disable()
                            gc_restore = True

                        for _ in range(max_slots):
                            s = slot_idx
                            scheduled_s = t_run_start + s * period_s
                            actual_s, lost = _wait_for_target_monotone(
                                scheduled_s, check_heartbeat=True, min_slot=s, flush_csv=True
                            )
                            if lost:
                                end_reason = "controller_lost"
                                break

                            dec_entry = pending_decisions.pop(s, None)

                            dec: control.Decision | None = None
                            chosen_act = control.ACT_IDLE
                            chosen_reason = control.REASON_OK
                            chosen_ch: int | None = None

                            if dec_entry is None:
                                decision_missed += 1
                                chosen_reason = control.REASON_MISSED_DECISION
                                if default_action == "listen":
                                    chosen_act = control.ACT_LISTEN
                                    chosen_ch = current_rx_channel[0] if current_rx_channel[0] is not None else 0
                                else:
                                    chosen_act = control.ACT_IDLE
                                    chosen_ch = None
                            else:
                                dec = dec_entry[0]
                                if dec.act == control.ACT_IDLE:
                                    chosen_act = control.ACT_IDLE
                                    chosen_reason = control.REASON_OK
                                    chosen_ch = None
                                elif dec.act == control.ACT_LISTEN:
                                    if dec.ch < len(channels):
                                        chosen_act = control.ACT_LISTEN
                                        chosen_reason = control.REASON_OK
                                        chosen_ch = dec.ch
                                    else:
                                        invalid_decisions += 1
                                        chosen_act = control.ACT_IDLE
                                        chosen_reason = control.REASON_INVALID_DECISION
                                elif dec.act == control.ACT_TX:
                                    valid_tx = (
                                        tx_allowed
                                        and dec.ch < len(channels)
                                        and dec.mcs in valid_mcs
                                        and dec.pwr_idx < len(power_levels_db)
                                        and len(dec.payload) <= phy_max_payload
                                        and phy_mod.frame_samples(len(dec.payload), dec.mcs, sps) <= slot_samples
                                    )
                                    if not valid_tx:
                                        invalid_decisions += 1
                                        chosen_act = control.ACT_IDLE
                                        chosen_reason = control.REASON_INVALID_DECISION
                                    elif not duty.can_tx():
                                        duty_blocked += 1
                                        chosen_act = control.ACT_IDLE
                                        chosen_reason = control.REASON_DUTY_BLOCKED
                                    else:
                                        chosen_act = control.ACT_TX
                                        chosen_reason = control.REASON_OK
                                        chosen_ch = dec.ch
                                else:
                                    invalid_decisions += 1
                                    chosen_act = control.ACT_IDLE
                                    chosen_reason = control.REASON_INVALID_DECISION

                            retune_us = 0.0
                            rx_us: float | None = None
                            demod_us: float | None = None
                            energy_dbfs: float | None = None
                            snr_db = float("nan")
                            rx_ok_flag = False
                            rx_frame = None
                            controller_lost_mid_slot = False

                            if chosen_act == control.ACT_TX:
                                assert dec is not None and chosen_ch is not None
                                retune_us = tune_tx(chosen_ch)
                                frame = phy_mod.Frame(
                                    link_id=dec.link_id,
                                    kind=dec.kind,
                                    seq=dec.seq,
                                    mcs=dec.mcs,
                                    payload=dec.payload,
                                )
                                iq = np.asarray(phy_mod.modulate(frame, sps), dtype=np.complex128).ravel()
                                if iq.size > slot_samples:
                                    raise RuntimeError("PHY modulate produced invalid waveform")
                                if iq.size > 0:
                                    iq_p = float(np.vdot(iq, iq).real)
                                    if not math.isfinite(iq_p) and not np.isfinite(iq).all():
                                        raise RuntimeError("PHY modulate produced invalid waveform")
                                    peak_sq = float(np.max(iq.real * iq.real + iq.imag * iq.imag))
                                    if not math.isfinite(peak_sq):
                                        raise RuntimeError("PHY modulate produced invalid waveform")
                                    if peak_sq > 1.0:
                                        iq = iq / math.sqrt(peak_sq)
                                scale = power_scales[dec.pwr_idx]
                                tx_buf[: iq.size] = iq * scale
                                if iq.size < prev_tx_len:
                                    tx_buf[iq.size : prev_tx_len] = 0.0
                                prev_tx_len = iq.size

                                lost_before_tx = False
                                if tx_offset_s > 0.0:
                                    _, lost_before_tx = _wait_for_target_monotone(
                                        scheduled_s + tx_offset_s,
                                        check_heartbeat=True,
                                        min_slot=s + 1,
                                    )
                                if not lost_before_tx:
                                    _drain_socket(s + 1)
                                    _check_stop_and_deadline()
                                    if _heartbeat_stale(clock()):
                                        _mute_now()
                                        lost_before_tx = True
                                if lost_before_tx:
                                    chosen_act = control.ACT_IDLE
                                    chosen_reason = control.REASON_HEARTBEAT_STALE
                                    chosen_ch = None
                                    controller_lost_mid_slot = True
                                else:
                                    radio.tx(tx_buf)
                            elif chosen_act == control.ACT_LISTEN:
                                assert chosen_ch is not None
                                retune_us = tune_rx(chosen_ch)
                                _check_stop_and_deadline()
                                t_rx0 = clock()
                                raw_rx = radio.rx()
                                t_rx1 = clock()
                                rx_us = max(0.0, (t_rx1 - t_rx0) * 1_000_000.0)
                                rx_samples_us.append(rx_us)
                                if (
                                    type(raw_rx) is np.ndarray
                                    and raw_rx.dtype == np.complex128
                                    and raw_rx.ndim == 1
                                    and raw_rx.flags.c_contiguous
                                ):
                                    samples = raw_rx
                                else:
                                    samples = np.ascontiguousarray(raw_rx, dtype=np.complex128).ravel()
                                if samples.size == 0:
                                    raise RuntimeError("radio returned invalid RX samples")
                                f_samples = samples.view(np.float64)
                                total_power = float(np.dot(f_samples, f_samples))
                                if math.isfinite(total_power):
                                    norm_power = (total_power / samples.size) / rx_fs_sq
                                    energy_dbfs = (
                                        MIN_ENERGY_DBFS
                                        if norm_power <= 1e-12
                                        else 10.0 * math.log10(norm_power)
                                    )
                                else:
                                    if not np.isfinite(samples).all():
                                        raise RuntimeError("radio returned invalid RX samples")
                                    energy_dbfs = compute_energy_dbfs(samples)
                                t_demod0 = clock()
                                rx_frame, rx_info = phy_mod.demodulate(samples, sps, sample_rate_f)
                                t_demod1 = clock()
                                demod_us = max(0.0, (t_demod1 - t_demod0) * 1_000_000.0)
                                demod_samples_us.append(demod_us)
                                if type(rx_info) is dict or isinstance(rx_info, Mapping):
                                    raw_snr = rx_info.get("snr_db")
                                    if type(raw_snr) in (int, float) and math.isfinite(raw_snr):
                                        snr_db = float(raw_snr)
                                if rx_frame is not None:
                                    rx_ok_flag = True

                            # Send OBS immediately after the slot's radio op, before bookkeeping/CSV.
                            slot_start_unix_us = max(
                                0, int(round((t_run_wall_s + (actual_s - t_run_start)) * 1_000_000.0))
                            )
                            obs_msg = control.Obs(
                                slot=s,
                                slot_start_unix_us=slot_start_unix_us,
                                action=chosen_act,
                                reason=chosen_reason,
                                ch=0 if chosen_ch is None else chosen_ch,
                                energy_dbfs=float("nan") if energy_dbfs is None else energy_dbfs,
                                snr_db=snr_db,
                                rx_ok=rx_ok_flag,
                                link_id=int(rx_frame.link_id) if rx_frame is not None else 0,
                                kind=int(rx_frame.kind) if rx_frame is not None else 0,
                                seq=int(rx_frame.seq) if rx_frame is not None else 0,
                                mcs=int(rx_frame.mcs) if rx_frame is not None else 0,
                                payload=bytes(rx_frame.payload) if rx_frame is not None else b"",
                            )
                            _send_udp(control.encode_obs(key, run_nonce, obs_msg))
                            t_obs_sent = clock()
                            obs_sent_us = max(0.0, (t_obs_sent - actual_s) * 1_000_000.0)
                            obs_sent_samples_us.append(obs_sent_us)

                            # Deferred per-slot bookkeeping and buffered CSV queueing (off critical path).
                            csv_mcs: int | str = ""
                            csv_pwr_idx: int | str = ""
                            csv_payload_len: int | str = ""
                            if chosen_act == control.ACT_TX:
                                assert dec is not None
                                duty_in_win = duty.record(True)
                                tx_count += 1
                                csv_mcs = dec.mcs
                                csv_pwr_idx = dec.pwr_idx
                                csv_payload_len = len(dec.payload)
                            elif chosen_act == control.ACT_LISTEN:
                                duty_in_win = duty.record(False)
                                listen_count += 1
                                if rx_frame is not None:
                                    rx_ok_count += 1
                                    csv_mcs = int(rx_frame.mcs)
                                    csv_payload_len = len(rx_frame.payload)
                            else:
                                duty_in_win = duty.record(False)
                                idle_count += 1

                            if prev_slot_start_s is not None:
                                achieved_periods_us.append(max(0.0, (actual_s - prev_slot_start_s) * 1_000_000.0))
                            prev_slot_start_s = actual_s
                            start_us = max(0.0, (actual_s - t_run_start) * 1_000_000.0)
                            decision_lead_us = (
                                None
                                if dec_entry is None
                                else round((actual_s - dec_entry[1]) * 1_000_000.0, 3)
                            )

                            end_s = clock()
                            overrun = 1 if end_s > (scheduled_s + period_s) else 0
                            overruns += overrun

                            pending_csv_rows.append((
                                s,
                                start_us,
                                chosen_act,
                                chosen_reason,
                                chosen_ch,
                                csv_mcs,
                                csv_pwr_idx,
                                csv_payload_len,
                                energy_dbfs,
                                rx_ok_flag,
                                snr_db,
                                decision_lead_us,
                                duty_in_win,
                                retune_us,
                                overrun,
                                rx_us,
                                demod_us,
                                obs_sent_us,
                            ))
                            if len(pending_csv_rows) >= _CLOSED_LOOP_CSV_FLUSH_BATCH:
                                _flush_csv_rows()

                            if pending_decisions:
                                for stale_slot in [k for k in pending_decisions if k <= s]:
                                    del pending_decisions[stale_slot]

                            slot_idx += 1

                            if controller_lost_mid_slot:
                                end_reason = "controller_lost"
                                break

                        if end_reason is None:
                            if slot_idx > 0:
                                _, lost_at_end = _wait_for_target_monotone(
                                    t_run_start + slot_idx * period_s,
                                    check_heartbeat=True,
                                    min_slot=slot_idx,
                                    flush_csv=True,
                                )
                                end_reason = "controller_lost" if lost_at_end else "completed"
                            else:
                                end_reason = "completed"

                        duration_s = max(0.0, clock() - t_run_start)
                        if gc_restore:
                            gc.enable()
                            gc_restore = False
            except _WorkerStopped:
                try:
                    quiet_radio(radio)
                finally:
                    _send_end("stopped", slot_idx, late_decisions)
                raise
            except _WorkerTerminated:
                try:
                    quiet_radio(radio)
                finally:
                    _send_end("stopped", slot_idx, late_decisions)
                raise
            except BaseException as exc:
                reason = "deadline" if isinstance(exc, RuntimeError) and "time budget" in str(exc) else "error"
                try:
                    quiet_radio(radio)
                finally:
                    _send_end(reason, slot_idx, late_decisions)
                raise
            else:
                quiet_radio(radio)
                _send_end(end_reason or "completed", slot_idx, late_decisions)
        finally:
            if gc_restore:
                gc.enable()
                gc_restore = False
            sock.close()
            if owned:
                _close_radio(radio)
        if csv_stream is not None:
            _flush_csv_rows()
            csv_stream.publish()
    except BaseException:
        if csv_stream is not None:
            csv_stream.abort()
        raise

    if achieved_periods_us:
        p50_us, p99_us, max_us = _percentiles_us(achieved_periods_us)
    elif slot_idx > 0:
        p50_us, p99_us, max_us = _percentiles_us([duration_s * 1_000_000.0])
    else:
        p50_us, p99_us, max_us = 0.0, 0.0, 0.0
    retune_p50_us, retune_p99_us, _ = _percentiles_us(retune_samples_us)
    rx_p50_us, rx_p99_us, _ = _percentiles_us(rx_samples_us)
    demod_p50_us, demod_p99_us, _ = _percentiles_us(demod_samples_us)
    obs_sent_p50_us, obs_sent_p99_us, _ = _percentiles_us(obs_sent_samples_us)

    return {
        "event": "run",
        "ok": True,
        "profile": CLOSED_LOOP_PROFILE,
        "slots": slot_idx,
        "duration_s": round(duration_s, 6),
        "tx": tx_count,
        "listen": listen_count,
        "idle": idle_count,
        "decision_missed": decision_missed,
        "late_decisions": late_decisions,
        "duty_blocked": duty_blocked,
        "invalid_decisions": invalid_decisions,
        "rx_ok": rx_ok_count,
        "bad_datagrams": bad_datagrams,
        "end_reason": end_reason or "completed",
        "slot_period_us_p50": p50_us,
        "slot_period_us_p99": p99_us,
        "slot_period_us_max": max_us,
        "overruns": overruns,
        "fastlock": bool(use_fastlock),
        "retune_us_p50": retune_p50_us,
        "retune_us_p99": retune_p99_us,
        "rx_us_p50": rx_p50_us,
        "rx_us_p99": rx_p99_us,
        "demod_us_p50": demod_p50_us,
        "demod_us_p99": demod_p99_us,
        "obs_sent_us_p50": obs_sent_p50_us,
        "obs_sent_us_p99": obs_sent_p99_us,
        "start_error_us": start_error_us,
        "artifacts": [artifact_name],
    }


def run_plan(
    job: dict,
    *,
    radio=None,
    artifacts_dir: Path | None = None,
    clock=time.monotonic,
    wall_clock=time.time,
    sleep=time.sleep,
    stop_check=None,
    getppid=None,
    parent_pid: int | None = None,
) -> dict:
    """Re-validate job, execute slotted or closed_loop run on Pluto, publish CSV artifact."""
    if isinstance(job, Mapping) and job.get("profile") == CLOSED_LOOP_PROFILE:
        return run_closed_loop(
            job,
            radio=radio,
            artifacts_dir=artifacts_dir,
            clock=clock,
            wall_clock=wall_clock,
            sleep=sleep,
            stop_check=stop_check,
            getppid=getppid,
            parent_pid=parent_pid,
        )

    selector, limits, adapter_opts, cfg, action_timeout_s = _validate_job_common(
        job, wall_clock=wall_clock
    )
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
    start_at_unix_ms = cfg.get("start_at_unix_ms")

    cfg_duty = cfg.get("tx_duty_max_per_100")
    effective_duty_cap = (
        min(adapter_opts.tx_duty_max_per_100, cfg_duty)
        if cfg_duty is not None
        else adapter_opts.tx_duty_max_per_100
    )
    duty = _RollingDutyTracker(effective_duty_cap)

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
    duty_blocked = 0
    use_fastlock = False
    duration_s = 0.0
    start_error_us: float | None = None
    csv_stream: _AtomicCsvStream | None = None
    gc_restore = False

    try:
        try:
            # Verify hw_serial before any TX, configuration, or artifact file creation.
            _verify_serial(radio, selector["serial"])
            try:
                (
                    use_fastlock,
                    tune_rx,
                    tune_tx,
                    _current_rx_channel,
                    _current_tx_channel,
                    retune_samples_us,
                ) = _setup_radio_and_fastlock(
                    radio,
                    sample_rate=sample_rate,
                    rx_gain_db=rx_gain_db,
                    rx_buffer_size=slot_samples,
                    channels=channels,
                    clock=clock,
                    check_stop=_check_stop_and_deadline,
                )

                # Always tune onto a validated channel BEFORE raising TX gain.
                _check_stop_and_deadline()
                initial_chan = next((ch for _, ch, _ in parsed_tokens if ch is not None), 0)
                tune_rx(initial_chan)
                tune_tx(initial_chan)

                csv_stream = _AtomicCsvStream(
                    out_dir,
                    artifact_name,
                    header=_csv_header(detect=detect_enabled, wf_names=wf_names),
                )

                # Wait for optional wall-clock start alignment while radio stays quiet.
                if start_at_unix_ms is not None:
                    radio.tx_hardwaregain_chan0 = MIN_TX_GAIN_DB
                    _wait_for_start_at(
                        float(start_at_unix_ms) / 1000.0,
                        clock=clock,
                        wall_clock=wall_clock,
                        sleep=sleep,
                        job_deadline_s=job_deadline_s,
                        check_stop_and_deadline=_check_stop_and_deadline,
                    )

                # Anchor slot-0 start time immediately after the start wait, then raise TX gain.
                _check_stop_and_deadline()
                period_s = float(slot_period_us) / 1_000_000.0
                t_run_start = clock()
                if start_at_unix_ms is not None:
                    start_error_us = round(
                        (float(wall_clock()) - (float(start_at_unix_ms) / 1000.0)) * 1_000_000.0, 3
                    )
                if has_tx:
                    radio.tx_hardwaregain_chan0 = float(tx_gain_db)
                else:
                    radio.tx_hardwaregain_chan0 = MIN_TX_GAIN_DB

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
                    reason: str = "",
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
                    row.extend([f"{retune_us:.3f}", overrun, reason])
                    csv_stream.writerow(row)
                    slot_idx += 1

                def do_rx_slot(kind: str, chan_idx: int, wf_label: str) -> float:
                    nonlocal rx_slots
                    scheduled_s, _actual_s, start_us = begin_slot()
                    retune_us = tune_rx(chan_idx)
                    _check_stop_and_deadline()
                    samples = np.asarray(radio.rx(), dtype=np.complex128).ravel()
                    if samples.size == 0 or not np.isfinite(samples).all():
                        raise RuntimeError("radio returned invalid RX samples")
                    rx_slots += 1
                    duty.record(False)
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
                    nonlocal tx_slots, duty_blocked
                    scheduled_s, _actual_s, start_us = begin_slot()
                    if not duty.can_tx():
                        duty_blocked += 1
                        duty.record(False)
                        finish_row(
                            scheduled_s, start_us, "idle", chan_idx, wf_name,
                            None, None, None, "", None, 0.0, reason="duty_blocked",
                        )
                        return
                    retune_us = tune_tx(chan_idx)
                    _check_stop_and_deadline()
                    radio.tx(tx_waveforms[wf_name])
                    duty.record(True)
                    tx_slots += 1
                    finish_row(
                        scheduled_s, start_us, kind, chan_idx, wf_name,
                        None, None, None, "", None, retune_us,
                    )

                def do_idle_slot(kind: str, chan_idx, wf_label: str) -> None:
                    scheduled_s, _actual_s, start_us = begin_slot()
                    duty.record(False)
                    finish_row(
                        scheduled_s, start_us, kind, chan_idx, wf_label,
                        None, None, None, "", None, 0.0,
                    )

                if gc.isenabled():
                    gc.disable()
                    gc_restore = True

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
                if gc_restore:
                    gc.enable()
                    gc_restore = False
            finally:
                quiet_radio(radio)
        finally:
            if gc_restore:
                gc.enable()
                gc_restore = False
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
        "duty_blocked": duty_blocked,
        "fastlock": bool(use_fastlock),
        "retune_us_p50": retune_p50_us,
        "retune_us_p99": retune_p99_us,
        "start_error_us": start_error_us,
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
    startup_profile: str,
    startup_selector: dict[str, str],
    startup_limits,
    startup_adapter_options,
    stop_check,
    clock=time.monotonic,
    wall_clock=time.time,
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
        if job.get("profile") != startup_profile:
            raise ValueError("job profile does not match worker profile")
        job_selector = validate_selector(job.get("selector"))
        if job_selector != startup_selector:
            raise ValueError("job selector does not match worker selector")
        job_limits = parse_device_limits(job.get("device_limits"))
        if job_limits != startup_limits:
            raise ValueError("job device_limits do not match worker limits")
        job_opts = parse_adapter_options(job.get("adapter_options"))
        if job_opts != startup_adapter_options:
            raise ValueError("job adapter_options do not match worker options")
        summary = run_plan(
            job,
            radio=radio,
            artifacts_dir=artifacts_dir,
            clock=clock,
            wall_clock=wall_clock,
            sleep=sleep,
            stop_check=stop_check,
            getppid=getppid,
            parent_pid=parent_pid,
        )
        # Unlink job file before publishing result so callers see an empty jobs/ dir immediately.
        try:
            job_path.unlink(missing_ok=True)
        except OSError:
            pass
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
        if isinstance(exc, IntegrationError):
            err_payload["code"] = exc.code
        try:
            job_path.unlink(missing_ok=True)
        except OSError:
            pass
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
    wall_clock=time.time,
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
    startup_profile = startup_spec.get("profile")
    startup_selector, startup_limits, startup_opts, _startup_cfg, _action_timeout_s = _validate_job_common(
        startup_spec, wall_clock=wall_clock, check_start_at_clock=False
    )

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
                    startup_profile=startup_profile,
                    startup_selector=startup_selector,
                    startup_limits=startup_limits,
                    startup_adapter_options=startup_opts,
                    stop_check=stop_path.exists,
                    clock=clock,
                    wall_clock=wall_clock,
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
