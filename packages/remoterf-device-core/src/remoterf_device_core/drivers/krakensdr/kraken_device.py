"""
kraken_device.py - Python interface for KrakenSDR (5-channel coherent SDR)

KrakenSDR contains 5x RTL2832U tuners sharing a common clock (TCXO) and an
onboard calibration noise source controlled via GPIO on Tuner 0 (serial 1000).

Default Serial Mapping:
  - Channel 0: Serial 1000 (controls noise source switch via bias tee GPIO)
  - Channel 1: Serial 1001
  - Channel 2: Serial 1002
  - Channel 3: Serial 1003
  - Channel 4: Serial 1004

Each tuner streams continuously (rtlsdr_read_async) into its own ring buffer
with a monotonic sample counter, so consecutive reads keep a constant
inter-channel sample offset that calibrate_delays_and_phases() can measure.
"""

import threading
import time
from typing import List, Optional, Tuple, Dict
import numpy as np
from scipy import signal
from rtlsdr import RtlSdr


class KrakenSDR:
    """Interface for KrakenSDR 5-channel receiver."""

    DEFAULT_SERIALS = ['1000', '1001', '1002', '1003', '1004']
    RING_SAMPLES = 1 << 20
    ASYNC_READ_BYTES = 2 * 16384

    _streaming = False
    _stream_generation = 0
    _dropped_buffers = 0
    _reader_failed = False

    def __init__(
        self,
        serials: Optional[List[str]] = None,
        sample_rate: float = 2.048e6,
        center_freq: float = 100.0e6,
        gain: float = 25.4,
    ):
        """
        Initialize KrakenSDR.

        :param serials: List of tuner serial numbers to open (default: ['1000', ..., '1004'])
        :param sample_rate: Sample rate in Hz (e.g. 2.048e6 or 2.4e6)
        :param center_freq: Center frequency in Hz (e.g. 100e6)
        :param gain: Tuner gain in dB or 'auto'
        """
        self.target_serials = serials or self.DEFAULT_SERIALS
        self.num_channels = len(self.target_serials)
        self.sdrs: List[RtlSdr] = []
        self.active_serials: List[str] = []
        self._sample_rate = sample_rate
        self._center_freq = center_freq
        self._gain = gain
        self._noise_source_active = False
        self._cond = threading.Condition()
        self._rings: List[np.ndarray] = []
        self._counts: List[int] = []
        self._reader_threads: List[threading.Thread] = []
        self._reader_failed = False

        self._connect()

    def _connect(self):
        """Find and open all target RTL-SDR tuners by serial number."""
        available_serials = RtlSdr.get_device_serial_addresses()
        print(f"[KrakenSDR] Detected {len(available_serials)} RTL-SDR devices: {available_serials}")

        for s in self.target_serials:
            if s not in available_serials:
                raise RuntimeError(
                    f"[KrakenSDR] Expected tuner with serial '{s}' not found. "
                    f"Available serials: {available_serials}"
                )
            idx = RtlSdr.get_device_index_by_serial(s)
            sdr = RtlSdr(idx)
            sdr.sample_rate = self._sample_rate
            sdr.center_freq = self._center_freq
            sdr.gain = self._gain
            self.sdrs.append(sdr)
            self.active_serials.append(s)

        # Ensure noise source is OFF initially
        self.set_noise_source(False)
        self._start_streams()
        print(f"[KrakenSDR] Successfully opened {len(self.sdrs)} tuners (Serials: {self.active_serials}).")

    def _start_streams(self) -> None:
        """Start one persistent async reader per open tuner."""
        with self._cond:
            self._stream_generation += 1
            generation = self._stream_generation
            self._rings = [np.zeros(2 * self.RING_SAMPLES, dtype=np.uint8) for _ in self.sdrs]
            self._counts = [0] * len(self.sdrs)
            self._reader_failed = False
            self._streaming = True
            self._reader_threads = [
                threading.Thread(
                    target=self._reader, args=(ch, sdr, generation),
                    name=f"KrakenRead{ch}", daemon=True,
                )
                for ch, sdr in enumerate(self.sdrs)
                if not self._is_closed(sdr)
            ]
            threads = list(self._reader_threads)
        for t in threads:
            t.start()

    def _stop_streams(self) -> None:
        """Cancel every async reader and wait for its thread."""
        if not self._streaming:
            return
        with self._cond:
            self._streaming = False
            threads, self._reader_threads = self._reader_threads, []
            self._cond.notify_all()
        for sdr in self.sdrs:
            if self._is_closed(sdr):
                continue
            try:
                sdr.cancel_read_async()
            except Exception:
                pass
        for t in threads:
            t.join(timeout=2.0)

    def _reader(self, ch: int, sdr, generation: int) -> None:
        def on_bytes(values, _context=None):
            self._push(ch, generation, np.frombuffer(values, dtype=np.uint8))

        try:
            sdr.read_bytes_async(on_bytes, self.ASYNC_READ_BYTES)
        except Exception as exc:
            print(f"[KrakenSDR] Reader for channel {ch} failed: {exc}")
        with self._cond:
            # The reader returned without being cancelled: samples were lost.
            if self._streaming and generation == self._stream_generation:
                self._reader_failed = True
                self._dropped_buffers += 1
            self._cond.notify_all()

    def _push(self, ch: int, generation: int, data: np.ndarray) -> None:
        with self._cond:
            if not self._streaming or generation != self._stream_generation:
                return
            if data.size < self.ASYNC_READ_BYTES:
                self._dropped_buffers += 1
            data = data[: data.size // 2 * 2]
            ring = self._rings[ch]
            start = (2 * self._counts[ch]) % ring.size
            first = min(data.size, ring.size - start)
            ring[start:start + first] = data[:first]
            ring[: data.size - first] = data[first:]
            self._counts[ch] += data.size // 2
            self._cond.notify_all()

    def _ring_bytes(self, ch: int, first_sample: int, num_samples: int) -> np.ndarray:
        ring = self._rings[ch]
        start = (2 * first_sample) % ring.size
        end = start + 2 * num_samples
        if end <= ring.size:
            return ring[start:end].copy()
        return np.concatenate((ring[start:], ring[: end - ring.size]))

    @property
    def stream_generation(self) -> int:
        """Increments whenever the streams restart (inter-channel offsets change)."""
        return self._stream_generation

    @property
    def dropped_buffers(self) -> int:
        """Short or lost async buffers since the device was opened."""
        return self._dropped_buffers

    @staticmethod
    def _is_closed(sdr) -> bool:
        return getattr(sdr, "device_opened", True) is False

    def _require_open(self, sdr) -> None:
        if self._is_closed(sdr):
            raise RuntimeError("KrakenSDR tuner is closed")

    @property
    def sample_rate(self) -> float:
        return self._sample_rate

    @sample_rate.setter
    def sample_rate(self, rate: float):
        for sdr in self.sdrs:
            self._require_open(sdr)
        was_streaming = self._streaming
        self._stop_streams()
        try:
            for sdr in self.sdrs:
                sdr.sample_rate = rate
            self._sample_rate = rate
        finally:
            if was_streaming:
                self._start_streams()

    @property
    def center_freq(self) -> float:
        return self._center_freq

    @center_freq.setter
    def center_freq(self, freq: float):
        for sdr in self.sdrs:
            self._require_open(sdr)
        for sdr in self.sdrs:
            sdr.center_freq = freq
        self._center_freq = freq

    @property
    def gain(self):
        return self._gain

    @property
    def valid_gains_db(self) -> List[float]:
        if not self.sdrs:
            return []
        return [float(g) for g in self.sdrs[0].valid_gains_db]

    @gain.setter
    def gain(self, gain):
        for sdr in self.sdrs:
            self._require_open(sdr)
        for sdr in self.sdrs:
            sdr.gain = gain
        self._gain = gain

    def set_noise_source(self, enable: bool):
        """
        Turn the onboard broadband calibration noise source ON or OFF.
        Controlled via Tuner 0 (Serial 1000) GPIO / bias tee.
        When ON: all 5 channels are disconnected from antennas and connected
                 to the internal noise source for phase/delay calibration.
        When OFF: all 5 channels are connected to their respective external antennas.
        """
        if not self.sdrs:
            return
        self._require_open(self.sdrs[0])
        # Channel 0 (serial 1000) controls the noise generator switch
        self.sdrs[0].set_bias_tee(bool(enable))
        self._noise_source_active = bool(enable)
        # Brief settling time for RF switch and noise diode
        time.sleep(0.05)

    def reset_defaults(self, *, sample_rate: float, center_freq: float, gain) -> None:
        """Turn the noise source off and restore RF defaults on every open tuner."""
        errors = []

        def attempt(sdr, step):
            if self._is_closed(sdr):
                return
            try:
                step()
            except Exception as exc:
                errors.append(exc)

        if self.sdrs:
            attempt(self.sdrs[0], lambda: self.set_noise_source(False))

        restart = self._streaming and sample_rate != self._sample_rate
        if restart:
            self._stop_streams()
        for attr, private_attr, value in (
            ("sample_rate", "_sample_rate", sample_rate),
            ("center_freq", "_center_freq", center_freq),
            ("gain", "_gain", gain),
        ):
            failed_attr = False
            any_open = False
            for sdr in self.sdrs:
                if self._is_closed(sdr):
                    continue
                any_open = True
                before = len(errors)
                attempt(sdr, lambda sdr=sdr, attr=attr, value=value: setattr(sdr, attr, value))
                if len(errors) > before:
                    failed_attr = True
            if any_open and not failed_attr and all(not self._is_closed(s) for s in self.sdrs):
                setattr(self, private_attr, value)

        if restart:
            try:
                self._start_streams()
            except Exception as exc:
                errors.append(exc)

        if errors:
            raise errors[0]

    @property
    def noise_source_active(self) -> bool:
        return self._noise_source_active

    def read_samples(self, num_samples: int = 32768, parallel: bool = True) -> np.ndarray:
        """
        Read the newest I/Q samples from all channels at a common counter snapshot.

        Waits until every channel has num_samples new samples since the call,
        then returns the same sample-counter range from each channel's ring.

        :param num_samples: Number of complex samples to read per channel.
        :param parallel: Ignored; all channels always stream concurrently.
        :return: 2D numpy array of complex64 with shape (num_channels, num_samples).
        """
        for sdr in self.sdrs:
            self._require_open(sdr)
        count = int(num_samples)
        if count <= 0 or count > self.RING_SAMPLES:
            raise ValueError(f"num_samples must be between 1 and {self.RING_SAMPLES}")
        if self._reader_failed or not self._streaming:
            self._stop_streams()
            self._start_streams()

        deadline = time.monotonic() + 2.0 + 4.0 * count / float(self._sample_rate)
        with self._cond:
            target = min(self._counts) + count
            while min(self._counts) < target:
                if self._reader_failed or not self._streaming:
                    raise RuntimeError("KrakenSDR stream stopped during read")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise RuntimeError(f"KrakenSDR read timed out waiting for {count} samples")
                self._cond.wait(remaining)
            end = min(self._counts)
            if max(self._counts) - (end - count) > self.RING_SAMPLES:
                raise RuntimeError("KrakenSDR channels drifted apart beyond the ring buffer")
            raw = [self._ring_bytes(ch, end - count, count) for ch in range(len(self._rings))]

        iq = np.array(raw, dtype=np.float32)
        iq /= 127.5
        iq -= 1.0
        return (iq[:, 0::2] + 1j * iq[:, 1::2]).astype(np.complex64)

    def get_powers_dbfs(self, samples: np.ndarray) -> np.ndarray:
        """
        Compute mean power in dBFS for each channel.
        :param samples: Array of shape (num_channels, num_samples).
        :return: Array of shape (num_channels,) containing power in dBFS.
        """
        mean_pwr = np.mean(np.abs(samples) ** 2, axis=1)
        return 10.0 * np.log10(mean_pwr + 1e-12)

    def calibrate_delays_and_phases(
        self, num_samples: int = 65536, max_lag_search: Optional[int] = None
    ) -> Dict[str, np.ndarray]:
        """
        Perform sample delay synchronization and phase calibration using the onboard noise source.

        1. Enables onboard noise source (all channels receive identical broadband noise).
        2. Captures simultaneous sample buffers across all 5 channels.
        3. Disables onboard noise source.
        4. Cross-correlates Channel 0 against Channels 1..N-1.
        5. Calculates the exact integer sample delay (lag) and phase offset for each channel.

        :param num_samples: Number of samples to capture for calibration.
        :param max_lag_search: Optional limit on lag search range in samples.
        :return: Dictionary containing 'delays' (integer sample lags) and 'phase_offsets_deg'.
        """
        for sdr in self.sdrs:
            self._require_open(sdr)
        print("[KrakenSDR] Enabling noise source for calibration...")
        self.set_noise_source(True)
        try:
            # Discard one read to flush any previous buffers
            _ = self.read_samples(8192, parallel=True)
            noise_samples = self.read_samples(num_samples, parallel=True)
        finally:
            if self.sdrs and not self._is_closed(self.sdrs[0]):
                self.set_noise_source(False)
            print("[KrakenSDR] Noise source disabled.")

        ref = noise_samples[0]
        ref_norm = np.linalg.norm(ref)

        delays = np.zeros(self.num_channels, dtype=int)
        phase_offsets_deg = np.zeros(self.num_channels, dtype=float)
        corr_peaks = np.zeros(self.num_channels, dtype=float)

        for ch in range(self.num_channels):
            if ch == 0:
                corr_peaks[0] = 1.0
                delays[0] = 0
                phase_offsets_deg[0] = 0.0
                continue

            sig = noise_samples[ch]
            sig_norm = np.linalg.norm(sig)
            
            # Cross-correlation via FFT
            corr = signal.correlate(sig, ref, mode='full')
            lags = signal.correlation_lags(len(sig), len(ref))

            if max_lag_search is not None:
                mask = np.abs(lags) <= max_lag_search
                corr_sub = corr[mask]
                lags_sub = lags[mask]
                peak_idx = np.argmax(np.abs(corr_sub))
                best_lag = lags_sub[peak_idx]
                peak_val = corr_sub[peak_idx]
            else:
                peak_idx = np.argmax(np.abs(corr))
                best_lag = lags[peak_idx]
                peak_val = corr[peak_idx]

            norm_peak = np.abs(peak_val) / (sig_norm * ref_norm + 1e-12)
            phase_deg = np.angle(peak_val, deg=True)

            delays[ch] = best_lag
            phase_offsets_deg[ch] = phase_deg
            corr_peaks[ch] = norm_peak

        return {
            'delays': delays,
            'phase_offsets_deg': phase_offsets_deg,
            'correlation_peaks': corr_peaks,
            'noise_samples': noise_samples,
        }

    def close(self):
        """Close all tuners safely."""
        self._stop_streams()
        if self.sdrs and not self._is_closed(self.sdrs[0]):
            try:
                self.set_noise_source(False)
            except Exception:
                pass
        for sdr in self.sdrs:
            if self._is_closed(sdr):
                continue
            try:
                sdr.close()
            except Exception:
                pass
        self.sdrs.clear()
        print("[KrakenSDR] All SDR devices closed.")

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
