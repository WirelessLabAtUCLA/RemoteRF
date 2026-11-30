# Copyright (C) 2026 RemoteRF
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU General Public License as published by
# the Free Software Foundation, either version 3 of the License, or
# (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU General Public License for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program.  If not, see <https://www.gnu.org/licenses/>.

from __future__ import annotations

import importlib.util
import sys
import threading
import time
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

try:
    import remoterf_device_core.drivers.krakensdr.kraken_device  # noqa: F401
except ImportError:
    # kraken_device needs scipy and pyrtlsdr; the schema only needs the name.
    _stub = types.ModuleType("remoterf_device_core.drivers.krakensdr.kraken_device")
    _stub.KrakenSDR = type("KrakenSDR", (), {"DEFAULT_SERIALS": ["1000", "1001", "1002", "1003", "1004"]})
    sys.modules[_stub.__name__] = _stub

from remoteRF_host.drivers.krakensdr.krakensdr_schema import (
    KrakenSDRDevice,
    KrakenSDRSchema,
    _MAX_SAMPLES_PER_CHANNEL,
)


class FakeKrakenSDR:
    num_channels = 5
    active_serials = ["1000", "1001", "1002", "1003", "1004"]

    def __init__(self):
        self.center_freq = 100.0e6
        self.sample_rate = 2.048e6
        self.gain = 25.4
        self.noise_source_active = False
        self.reads = []
        self.calibrations = []
        self.stream_generation = 1
        self.dropped_buffers = 0
        self.valid_gains_db = [0.0, 0.9, 49.6]
        self.delays = np.zeros(self.num_channels, dtype=int)
        self.phases = np.zeros(self.num_channels)
        self.peaks = np.ones(self.num_channels)
        self.stream = None

    def set_noise_source(self, enable):
        self.noise_source_active = bool(enable)

    def read_samples(self, num_samples=32768, parallel=True):
        self.reads.append(num_samples)
        if self.stream is not None:
            return self.stream[:, :num_samples].copy()
        return np.ones((self.num_channels, num_samples), dtype=np.complex64)

    def close(self):
        pass

    def get_powers_dbfs(self, samples):
        return np.zeros(samples.shape[0], dtype=np.float32)

    def calibrate_delays_and_phases(self, num_samples=65536, max_lag_search=None):
        self.calibrations.append(num_samples)
        self.max_lag_search = max_lag_search
        return {"delays": self.delays, "phase_offsets_deg": self.phases, "correlation_peaks": self.peaks}


def _load_real_kraken_sdr_class(rtlsdr_cls=None):
    import remoterf_device_core.drivers.krakensdr as kraken_pkg

    kraken_path = Path(kraken_pkg.__file__).resolve().parent / "kraken_device.py"
    fake_rtlsdr = types.ModuleType("rtlsdr")
    fake_rtlsdr.RtlSdr = rtlsdr_cls or type("RtlSdr", (), {})
    fake_scipy = types.ModuleType("scipy")
    fake_scipy.signal = types.ModuleType("scipy.signal")
    spec = importlib.util.spec_from_file_location("_test_kraken_device_isolated", kraken_path)
    mod = importlib.util.module_from_spec(spec)
    with patch.dict(
        sys.modules,
        {"rtlsdr": fake_rtlsdr, "scipy": fake_scipy, "scipy.signal": fake_scipy.signal},
    ):
        spec.loader.exec_module(mod)
    return mod.KrakenSDR


class FakeAsyncRtlSdr:
    """Streams a shared uint8 IQ sequence through read_bytes_async, starting at a per-tuner offset."""

    SERIALS = ["1000", "1001", "1002", "1003", "1004"]
    OFFSETS = [0, 7, 100, 3, 50]  # samples
    STREAM = np.random.default_rng(1).integers(0, 256, size=2 * 300_000, dtype=np.uint8)
    instances = []

    @classmethod
    def get_device_serial_addresses(cls):
        return list(cls.SERIALS)

    @classmethod
    def get_device_index_by_serial(cls, serial):
        return cls.SERIALS.index(serial)

    def __init__(self, idx):
        self.idx = idx
        self.device_opened = True
        self.sample_rate = 2.048e6
        self.center_freq = 100e6
        self.gain = 25.4
        self.valid_gains_db = [0.0, 0.9, 49.6]
        self._cancel = threading.Event()
        self.async_starts = 0
        FakeAsyncRtlSdr.instances.append(self)

    def set_bias_tee(self, enable):
        pass

    def read_bytes_async(self, callback, num_bytes):
        self.async_starts += 1
        pos = 2 * self.OFFSETS[self.idx]
        while not self._cancel.is_set():
            chunk = np.take(self.STREAM, np.arange(pos, pos + num_bytes), mode="wrap")
            callback(chunk, None)
            pos += num_bytes
            time.sleep(0.002)
        self._cancel.clear()

    def cancel_read_async(self):
        self._cancel.set()

    def close(self):
        self.device_opened = False


def _bound_schema():
    device = KrakenSDRDevice(center_freq=433.92e6, sample_rate=2.4e6, gain=10.0)
    native = FakeKrakenSDR()
    device.sdr = native
    schema = KrakenSDRSchema()
    schema.bind(device)
    return schema, device, native


class KrakenSDRSchemaTests(unittest.TestCase):
    def test_reset_turns_noise_source_off_and_restores_defaults(self):
        schema, device, native = _bound_schema()
        schema.call_configure(freq=915e6, rate=1.024e6, gain=40.0)
        schema.set_noise_source(True)
        schema.call_capture_spectrum(fft_size=1024, decay=0.5)

        schema.reset_for_next_holder()

        self.assertFalse(native.noise_source_active)
        self.assertEqual(native.center_freq, 433.92e6)
        self.assertEqual(native.sample_rate, 2.4e6)
        self.assertEqual(native.gain, 10.0)
        self.assertIsNone(device._smoothed_psd)

    def test_reset_without_device_is_a_noop(self):
        KrakenSDRSchema().reset_for_next_holder()

    def test_device_opened_guards_all_five_tuners_and_skips_closed_during_reset(self):
        KrakenSDR = _load_real_kraken_sdr_class()

        class FakeTuner:
            def __init__(self, idx):
                self.idx = idx
                self.device_opened = True
                self._sample_rate = 1.024e6
                self._center_freq = 915e6
                self._gain = 40.0
                self.bias_tee = True

            def _check(self, op):
                assert self.device_opened, f"tuner {self.idx} {op} through freed handle"

            @property
            def sample_rate(self):
                return self._sample_rate

            @sample_rate.setter
            def sample_rate(self, value):
                self._check("sample_rate")
                self._sample_rate = value

            @property
            def center_freq(self):
                return self._center_freq

            @center_freq.setter
            def center_freq(self, value):
                self._check("center_freq")
                self._center_freq = value

            @property
            def gain(self):
                return self._gain

            @gain.setter
            def gain(self, value):
                self._check("gain")
                self._gain = value

            def set_bias_tee(self, enable):
                self._check("set_bias_tee")
                self.bias_tee = bool(enable)

            def read_samples(self, count):
                self._check("read_samples")
                return np.ones(count, dtype=np.complex64)

            def close(self):
                self._check("close")
                self.device_opened = False

        sdr = KrakenSDR.__new__(KrakenSDR)
        sdr.sdrs = [FakeTuner(i) for i in range(5)]
        sdr.num_channels = 5
        sdr.active_serials = ["1000", "1001", "1002", "1003", "1004"]
        sdr._sample_rate = 1.024e6
        sdr._center_freq = 915e6
        sdr._gain = 40.0
        sdr._noise_source_active = True

        sdr.sdrs[2].device_opened = False

        with self.assertRaisesRegex(RuntimeError, "closed"):
            sdr.read_samples(512, parallel=False)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            sdr.calibrate_delays_and_phases(num_samples=512)
        with self.assertRaisesRegex(RuntimeError, "closed"):
            sdr.center_freq = 100e6
        with self.assertRaisesRegex(RuntimeError, "closed"):
            sdr.sample_rate = 2.048e6
        with self.assertRaisesRegex(RuntimeError, "closed"):
            sdr.gain = 20.0

        device = KrakenSDRDevice(center_freq=433.92e6, sample_rate=2.4e6, gain=10.0)
        device.sdr = sdr
        schema = KrakenSDRSchema()
        schema.bind(device)

        with patch("time.sleep"):
            schema.reset_for_next_holder()

        self.assertFalse(sdr.noise_source_active)
        self.assertFalse(sdr.sdrs[0].bias_tee)
        for idx in (0, 1, 3, 4):
            self.assertEqual(sdr.sdrs[idx].sample_rate, 2.4e6)
            self.assertEqual(sdr.sdrs[idx].center_freq, 433.92e6)
            self.assertEqual(sdr.sdrs[idx].gain, 10.0)
        self.assertEqual(sdr.sdrs[2].center_freq, 915e6)

        sdr.sdrs[0].device_opened = False
        with self.assertRaisesRegex(RuntimeError, "closed"):
            sdr.set_noise_source(False)
        sdr.close()
        self.assertEqual(sdr.sdrs, [])

        # Real KrakenSDR.reset_defaults isolates a single tuner setter failure
        # and does not overwrite the tracked attribute when any tuner failed.
        class FailingRateTuner(FakeTuner):
            @FakeTuner.sample_rate.setter
            def sample_rate(self, value):
                self._check("sample_rate")
                raise OSError("tuner 1 rate write failed")

        sdr2 = KrakenSDR.__new__(KrakenSDR)
        sdr2.sdrs = [FailingRateTuner(i) if i == 1 else FakeTuner(i) for i in range(5)]
        sdr2.num_channels = 5
        sdr2.active_serials = ["1000", "1001", "1002", "1003", "1004"]
        sdr2._sample_rate = 1.024e6
        sdr2._center_freq = 915e6
        sdr2._gain = 40.0
        sdr2._noise_source_active = True

        device2 = KrakenSDRDevice(center_freq=433.92e6, sample_rate=2.4e6, gain=10.0)
        device2.sdr = sdr2
        schema2 = KrakenSDRSchema()
        schema2.bind(device2)
        with patch("time.sleep"), self.assertRaisesRegex(OSError, "tuner 1 rate write failed"):
            schema2.reset_for_next_holder()
        self.assertFalse(sdr2.noise_source_active)
        self.assertEqual(sdr2.sample_rate, 1.024e6)
        self.assertEqual(sdr2.center_freq, 433.92e6)
        self.assertEqual(sdr2.gain, 10.0)
        for idx in (0, 2, 3, 4):
            self.assertEqual(sdr2.sdrs[idx].sample_rate, 2.4e6)
        for idx in range(5):
            self.assertEqual(sdr2.sdrs[idx].center_freq, 433.92e6)
            self.assertEqual(sdr2.sdrs[idx].gain, 10.0)

    def test_reset_isolates_failures_clears_psd_and_restores_is_running(self):
        class FailingNoiseSourceFake(FakeKrakenSDR):
            def set_noise_source(self, enable):
                if not enable:
                    raise OSError("bias tee off failed")
                super().set_noise_source(enable)

        device = KrakenSDRDevice(
            center_freq=433.92e6,
            sample_rate=2.4e6,
            gain=10.0,
            auto_start=True,
        )
        native = FailingNoiseSourceFake()
        device.sdr = native
        device._is_running = True
        schema = KrakenSDRSchema()
        schema.bind(device)

        schema.call_configure(freq=915e6, rate=1.024e6, gain=40.0)
        schema.call_capture_spectrum(fft_size=1024, decay=0.5)
        self.assertEqual(device._smoothed_psd.shape, (5, 1024))

        spec_big = schema.call_capture_spectrum(fft_size=2048, decay=0.5)
        self.assertEqual(spec_big["psd_dbfs"].shape, (5, 2048))

        device._is_running = False
        self.assertFalse(schema.get_is_running())

        with self.assertRaisesRegex(OSError, "bias tee off failed"):
            schema.reset_for_next_holder()

        self.assertEqual(native.sample_rate, 2.4e6)
        self.assertEqual(native.center_freq, 433.92e6)
        self.assertEqual(native.gain, 10.0)
        self.assertIsNone(device._smoothed_psd)
        self.assertTrue(schema.get_is_running())

        spec_next = schema.call_capture_spectrum(fft_size=4096, decay=0.5)
        self.assertEqual(spec_next["psd_dbfs"].shape, (5, 4096))

        schema2, device2, _native2 = _bound_schema()
        device2._is_running = True
        schema2.call_stop()
        self.assertFalse(schema2.get_is_running())
        schema2.reset_for_next_holder()
        self.assertTrue(schema2.get_is_running())

    def test_unaligned_counts_read_whole_packets_and_slice(self):
        schema, _device, native = _bound_schema()

        samples = schema.call_capture_samples(num_samples=1000)
        self.assertEqual(samples.shape, (5, 1000))
        self.assertTrue(samples.flags["C_CONTIGUOUS"])
        self.assertEqual(schema.call_read_samples(num_samples=257).shape, (5, 257))
        self.assertEqual(schema.call_read_frame(num_samples=300)["samples_shape"], [5, 300])
        spectrum = schema.call_capture_spectrum(fft_size=1000)
        self.assertEqual(spectrum["psd_dbfs"].shape, (5, 1000))
        schema.call_calibrate(num_samples=1000)

        self.assertEqual(native.reads, [1024, 512, 512, 1024])
        self.assertEqual(native.calibrations, [1024])

    def test_rejects_out_of_range_counts_before_reading(self):
        schema, _device, native = _bound_schema()
        calls = (
            lambda n: schema.call_capture_samples(num_samples=n),
            lambda n: schema.call_read_samples(num_samples=n),
            lambda n: schema.call_read_frame(num_samples=n),
            lambda n: schema.call_capture_spectrum(fft_size=n),
            lambda n: schema.call_calibrate(num_samples=n),
        )
        for call in calls:
            for bad in (0, -256, _MAX_SAMPLES_PER_CHANNEL + 1):
                with self.assertRaises(ValueError):
                    call(bad)
        self.assertEqual(native.reads, [])
        self.assertEqual(native.calibrations, [])


    def test_calibrated_capture_slices_delays_and_rotates_phases(self):
        schema, _device, native = _bound_schema()
        native.delays = np.array([0, 3, -2, 5, 0])
        native.phases = np.array([0.0, 30.0, -45.0, 90.0, 180.0])
        rng = np.random.default_rng(0)
        x = (rng.standard_normal(4096) + 1j * rng.standard_normal(4096)).astype(np.complex64)
        base = 5
        k = np.arange(3000)
        native.stream = np.array([
            x[k - d + base] * np.exp(1j * np.deg2rad(p))
            for d, p in zip(native.delays, native.phases)
        ], dtype=np.complex64)

        self.assertFalse(schema.get_is_calibrated())
        with self.assertRaisesRegex(RuntimeError, "not calibrated"):
            schema.call_capture_samples(num_samples=1000, calibrated=True)

        result = schema.call_calibrate(num_samples=1024)
        self.assertTrue(result["calibrated"])
        self.assertEqual(result["rejected_channels"], [])
        self.assertEqual(native.max_lag_search, 4096)
        self.assertTrue(schema.get_is_calibrated())

        out = schema.call_capture_samples(num_samples=1000, calibrated=True)
        self.assertEqual(out.shape, (5, 1000))
        # Reads n + (max delay - min delay) samples, rounded to whole packets.
        self.assertEqual(native.reads[-1], 1024)
        expected = x[base + 2:base + 2 + 1000]
        for ch in range(5):
            np.testing.assert_allclose(out[ch], expected, rtol=1e-5, atol=1e-5)
        np.testing.assert_allclose(
            schema.call_read_samples(num_samples=1000, calibrated=True), out, atol=1e-5
        )
        raw = schema.call_capture_samples(num_samples=1000)
        np.testing.assert_array_equal(raw, native.stream[:, :1000])

    def test_calibration_invalidated_by_retune_rate_gain_stream_restart_and_drops(self):
        schema, device, native = _bound_schema()

        def stream_restart():
            native.stream_generation += 1

        def dropped_buffer():
            native.dropped_buffers += 1

        cases = (
            (lambda: schema.set_center_freq(915e6), "center_freq"),
            (lambda: schema.set_sample_rate(2.048e6), "sample_rate"),
            (lambda: schema.set_gain(20.0), "gain"),
            (lambda: schema.call_configure(freq=433e6), "center_freq"),
            (stream_restart, "stream restarted"),
            (dropped_buffer, "dropped buffer"),
            (schema.reset_for_next_holder, "reservation ended"),
        )
        for change, reason in cases:
            schema.call_calibrate(num_samples=1024)
            self.assertTrue(schema.get_is_calibrated())
            change()
            self.assertFalse(schema.get_is_calibrated(), reason)
            state = schema.get_calibration_state()
            self.assertFalse(state["calibrated"])
            self.assertIn(reason, state["reason"])
            with self.assertRaisesRegex(RuntimeError, "not calibrated"):
                schema.call_capture_samples(num_samples=256, calibrated=True)

        schema.call_calibrate(num_samples=1024)
        device.close()
        self.assertFalse(device.is_calibrated)

    def test_low_correlation_channel_is_rejected(self):
        schema, _device, native = _bound_schema()
        native.peaks = np.array([1.0, 0.9, 0.9, 0.2, 0.9])
        result = schema.call_calibrate(num_samples=1024)
        self.assertFalse(result["calibrated"])
        self.assertEqual(result["rejected_channels"], [3])
        self.assertFalse(schema.get_is_calibrated())
        self.assertIn("[3]", schema.get_calibration_state()["reason"])

    def test_getters_and_driver_version(self):
        schema, _device, native = _bound_schema()
        self.assertEqual(schema.get_valid_gains_db(), [0.0, 0.9, 49.6])
        self.assertEqual(KrakenSDRDevice().valid_gains_db, [])
        native.delays = np.array([0, 1, 2, 3, 4])
        native.phases = np.array([0.0, 10.0, 20.0, 30.0, 40.0])
        schema.call_calibrate(num_samples=1024)
        state = schema.get_calibration_state()
        self.assertTrue(state["calibrated"])
        self.assertEqual(state["delays"], [0, 1, 2, 3, 4])
        np.testing.assert_allclose(state["phase_offsets_deg"], [0, 10, 20, 30, 40])
        self.assertEqual(state["center_freq"], 100e6)
        self.assertTrue(schema.get_stream_stats()["is_calibrated"])
        self.assertEqual(schema.get_stream_stats()["dropped_buffers"], 0)
        self.assertEqual(KrakenSDRSchema.driver_version, "0.2.0")
        self.assertEqual(schema.get_device_info()["driver_version"], "0.2.0")
        idl = schema.get_idl()
        for name in ("get_is_calibrated", "get_calibration_state", "get_valid_gains_db"):
            self.assertIn(name, idl["getters"])

    def test_streaming_reader_keeps_channel_offsets_across_reads(self):
        FakeAsyncRtlSdr.instances = []
        KrakenSDR = _load_real_kraken_sdr_class(FakeAsyncRtlSdr)
        sdr = KrakenSDR(sample_rate=2.048e6, center_freq=100e6, gain=25.4)
        try:
            offsets = FakeAsyncRtlSdr.OFFSETS
            n = 4096

            def check_aligned(samples):
                self.assertEqual(samples.shape, (5, n))
                for ch in range(5):
                    span = n - max(offsets)
                    np.testing.assert_array_equal(
                        samples[ch, :span], samples[0, offsets[ch]:offsets[ch] + span]
                    )

            generation = sdr.stream_generation
            first = sdr.read_samples(n)
            check_aligned(first)
            check_aligned(sdr.read_samples(n))
            self.assertFalse(np.array_equal(first, sdr.read_samples(n)))

            sdr.center_freq = 915e6
            sdr.gain = 10.0
            self.assertEqual(sdr.stream_generation, generation)
            self.assertTrue(all(t.async_starts == 1 for t in FakeAsyncRtlSdr.instances))
            check_aligned(sdr.read_samples(n))

            sdr.sample_rate = 2.4e6
            self.assertEqual(sdr.stream_generation, generation + 1)
            self.assertTrue(all(t.sample_rate == 2.4e6 for t in FakeAsyncRtlSdr.instances))
            check_aligned(sdr.read_samples(n))
            self.assertEqual(sdr.dropped_buffers, 0)
            self.assertEqual(sdr.valid_gains_db, [0.0, 0.9, 49.6])

            # A short buffer counts as a drop.
            sdr._push(1, sdr.stream_generation, np.zeros(512, dtype=np.uint8))
            self.assertEqual(sdr.dropped_buffers, 1)
        finally:
            sdr.close()
        self.assertEqual(sdr.sdrs, [])
        self.assertFalse(any(t.is_alive() for t in threading.enumerate() if t.name.startswith("KrakenRead")))


if __name__ == "__main__":
    unittest.main()
