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

import math
import pickle
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np

# Ensure optional hardware imports resolve cleanly on dev hosts without pyadi/libiio.
if "adi" not in sys.modules:
    adi_stub = types.ModuleType("adi")
    cn_stub = types.ModuleType("adi.cn0566")
    cn_stub.CN0566 = None
    adi_stub.cn0566 = cn_stub
    sys.modules["adi"] = adi_stub
    sys.modules["adi.cn0566"] = cn_stub

from remoterf_device_core import manifest
from remoterf_device_core.drivers.adalm_pluto.pluto_schema import (
    RemoteRFPolicyError,
    parse_lockouts,
)
from remoterf_device_core.drivers.pluto_phaser import pluto_phaser_schema as pps
from remoterf_device_core.drivers.pluto_phaser.pluto_phaser_schema import PlutoPhaserSchema


class _FakeElement:
    def __init__(self):
        self.rx_gain = 127
        self.rx_phase = 0.0
        self.rx_attenuator = False


class _FakeGpios:
    def __init__(self):
        self.gpio_vctrl_1 = 1
        self.gpio_vctrl_2 = 1  # Mirrors ADI CN0566.__init__ enabling TX LO by default
        self.gpio_tx_sw = 1


class _FakeCN0566:
    def __init__(self, uri="ip:localhost"):
        self.uri = uri
        self.sdr = None
        self.SignalFreq = None
        self.frequency = 3_000_000_000
        self.freq_dev_range = 0
        self.freq_dev_step = 0
        self.freq_dev_time = 1000
        self.delay_word = 4095
        self.delay_clk = "PFD"
        self.delay_start_en = 0
        self.ramp_delay_en = 0
        self.trig_delay_en = 0
        self.sing_ful_tri = 0
        self.tx_trig_en = 0
        self.ramp_mode = "disabled"
        self.enable = 0
        self.gcal = [1.0] * 8
        self.pcal = [0.0] * 8
        self.ccal = [0.0, 0.0]
        self._gpios = _FakeGpios()
        self.elements = {i: _FakeElement() for i in range(1, 9)}
        self.configured_modes = []
        self.latch_rx_count = 0
        self.last_phase_diff = None

    def configure(self, device_mode="rx"):
        self.configured_modes.append(device_mode)

    def latch_rx_settings(self):
        self.latch_rx_count += 1

    def set_beam_phase_diff(self, ph_diff):
        self.last_phase_diff = ph_diff
        for ch in range(8):
            self.elements[ch + 1].rx_phase = ((round(ph_diff * ch / 2.8125) * 2.8125) + self.pcal[ch]) % 360.0
        self.latch_rx_settings()

    def load_gain_cal(self, filename):
        with open(filename, "rb") as f:
            self.gcal = pickle.load(f)

    def load_phase_cal(self, filename):
        with open(filename, "rb") as f:
            self.pcal = pickle.load(f)

    def load_channel_cal(self, filename):
        with open(filename, "rb") as f:
            self.ccal = pickle.load(f)

    def read_monitor(self, verbose=False):
        return [36.0, 1.80, 3.01, 3.30, 4.50, 12.0, 5.02, 0.45, 7.2]


class _FakeRxAdc:
    def __init__(self):
        self.kernel_buffers = 4

    def set_kernel_buffers_count(self, n):
        self.kernel_buffers = n


class _FakePlutoMIMO:
    def __init__(self, uri="ip:192.168.4.120:50901", hw_serial="104473e6a60f"):
        self.uri = uri
        self._ctx = types.SimpleNamespace(attrs={"hw_serial": hw_serial})
        self._rxadc = _FakeRxAdc()
        self._txdac = object()
        self.sample_rate = 30_720_000
        self.rx_lo = 2_200_000_000
        self.tx_lo = 2_200_000_000
        self.rx_rf_bandwidth = 18_000_000
        self.tx_rf_bandwidth = 18_000_000
        self.rx_buffer_size = 1024
        self.rx_enabled_channels = [0, 1]
        self.tx_enabled_channels = [0, 1]
        self.gain_control_mode_chan0 = "slow_attack"
        self.gain_control_mode_chan1 = "slow_attack"
        self.rx_hardwaregain_chan0 = 10.0
        self.rx_hardwaregain_chan1 = 10.0
        self.tx_hardwaregain_chan0 = -10.0
        self.tx_hardwaregain_chan1 = -10.0
        self.tx_cyclic_buffer = True
        self.loopback = 0
        self.dds_scales = [0.5] * 8
        self.rx_output_type = "raw"
        self.rx_annotated = False
        self.dds_disabled = False
        self.tx_destroyed = False
        self.rx_destroyed = False

    def disable_dds(self):
        self.dds_disabled = True

    def tx_destroy_buffer(self):
        self.tx_destroyed = True

    def rx_destroy_buffer(self):
        self.rx_destroyed = True

    def rx(self):
        return np.zeros((2, self.rx_buffer_size), dtype=np.complex64)


class PlutoPhaserSchemaTests(unittest.TestCase):
    def _make_bound(self, **init_kwargs):
        created = {}

        def fake_ad9361(uri):
            sdr = _FakePlutoMIMO(uri=uri, hw_serial="104473e6a60f")
            created["sdr"] = sdr
            return sdr

        def fake_cn0566(uri="ip:localhost"):
            ph = _FakeCN0566(uri=uri)
            created["phaser"] = ph
            return ph

        with patch.object(pps.adi, "ad9361", side_effect=fake_ad9361, create=True), \
             patch.object(pps, "CN0566", fake_cn0566):
            raw = PlutoPhaserSchema.make_device(**init_kwargs)
        self.assertIsNotNone(raw)
        schema = PlutoPhaserSchema()
        schema.bind(raw)
        return schema, created["sdr"], created["phaser"]

    def test_connect_via_ip_derives_both_uris_and_parks_tx_safe(self):
        schema, sdr, ph = self._make_bound(ip="192.168.4.120", sample_rate=10_000_000)
        self.assertEqual(sdr.uri, "ip:192.168.4.120:50901")
        self.assertEqual(ph.uri, "ip:192.168.4.120")
        self.assertEqual(sdr._rxadc.kernel_buffers, 1)
        self.assertEqual(sdr.gain_control_mode_chan0, "manual")
        self.assertEqual(sdr.gain_control_mode_chan1, "manual")
        self.assertEqual(sdr.tx_hardwaregain_chan0, -89.75)
        self.assertEqual(sdr.tx_hardwaregain_chan1, -89.75)
        self.assertTrue(sdr.dds_disabled)
        self.assertEqual(sdr.sample_rate, 10_000_000)
        # CN0566.__init__ defaults gpio_vctrl_2=1; connect_pluto_phaser must park it OFF.
        self.assertEqual(ph._gpios.gpio_vctrl_1, 1)
        self.assertEqual(ph._gpios.gpio_vctrl_2, 0)
        self.assertEqual(ph._gpios.gpio_tx_sw, 0)
        self.assertEqual(ph.ramp_mode, "disabled")
        self.assertEqual(ph.configured_modes, ["rx"])

        state = schema.dispatch("call_phaser_get_state", {})
        self.assertTrue(state["connected"])
        self.assertEqual(state["phaser_uri"], "ip:192.168.4.120")
        self.assertEqual(state["sdr_uri"], "ip:192.168.4.120:50901")
        self.assertEqual(state["gpio_vctrl_2"], 0)

    def test_serial_mismatch_refuses_connection(self):
        with patch.object(pps.adi, "ad9361", return_value=_FakePlutoMIMO(hw_serial="ACTUAL"), create=True), \
             patch.object(pps, "CN0566", _FakeCN0566):
            raw = PlutoPhaserSchema.make_device(ip="192.168.4.120", serial="EXPECTED")
        self.assertIsNone(raw)

    def test_beamforming_lo_gains_phases_and_angle(self):
        schema, sdr, ph = self._make_bound(ip="192.168.4.120")
        res = schema.dispatch("call_phaser_set_lo_freq", {"signal_freq": 10.5e9})
        self.assertEqual(res["if_freq"], 2.2e9)
        self.assertEqual(res["vco_freq"], 12.7e9)
        self.assertEqual(ph.frequency, int(12.7e9) // 4)

        before_latch = ph.latch_rx_count
        schema.dispatch("call_phaser_set_gain_all", {"gain": 64})
        self.assertEqual([ph.elements[i].rx_gain for i in range(1, 9)], [64] * 8)
        self.assertEqual(ph.latch_rx_count, before_latch + 1)

        schema.dispatch("call_phaser_set_gain", {"channel": 0, "gain": 0})
        self.assertEqual(ph.elements[1].rx_gain, 0)
        self.assertTrue(ph.elements[1].rx_attenuator)

        taper = [30, 60, 90, 120, 120, 90, 60, 30]
        applied = schema.dispatch("call_phaser_set_gains", {"gains": taper})
        self.assertEqual(applied, taper)

        schema.dispatch("call_phaser_set_phases", {"phases_deg": [0, 45, 90, 135, 180, 225, 270, 315]})
        self.assertEqual(ph.elements[3].rx_phase, 90.0)

        steer = schema.dispatch("call_phaser_set_rx_beam_angle", {"beam_angle_deg": 30.0})
        expected = 360.0 * 10.5e9 * 0.014 / 299_792_458.0 * math.sin(math.radians(30.0))
        self.assertAlmostEqual(steer["phase_diff_deg"], expected, places=6)
        self.assertAlmostEqual(ph.last_phase_diff, expected, places=6)

        with self.assertRaises(ValueError):
            schema.dispatch("call_phaser_set_rx_beam_angle", {"beam_angle_deg": 95.0})

    def test_calibration_loading_and_monitor(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "gain_cal_val.pkl").write_bytes(pickle.dumps([0.5] * 8))
            (p / "phase_cal_val.pkl").write_bytes(pickle.dumps([10.0] * 8))
            (p / "channel_cal_val.pkl").write_bytes(pickle.dumps([1.0, -1.0]))
            schema, _, ph = self._make_bound(ip="192.168.4.120", cal_dir=td)
            cal = schema.dispatch("call_phaser_get_cal", {})
            self.assertEqual(cal["gain_cal"], [0.5] * 8)
            self.assertEqual(cal["phase_cal"], [10.0] * 8)
            self.assertEqual(cal["channel_cal"], [1.0, -1.0])

            applied = schema.dispatch("call_phaser_set_gain", {"channel": 2, "gain": 100, "apply_cal": True})
            self.assertEqual(applied, 50)
            self.assertEqual(ph.elements[3].rx_gain, 50)

            mon = schema.dispatch("call_phaser_read_monitor", {})
            self.assertEqual(mon["temp_c"], 36.0)
            self.assertEqual(mon["vinput_v"], 5.02)

    def test_tx_methods_tagged_and_ramp_controls(self):
        schema, _, ph = self._make_bound(ip="192.168.4.120")
        for name in ("call_phaser_set_tx_switch", "call_phaser_set_tx_path", "call_phaser_configure_ramp"):
            self.assertEqual(schema.get_method_tags(name), ("TX",), f"{name} must carry tag='TX'")
        for name in ("call_phaser_set_rx_beam_angle", "call_phaser_disable_ramp", "call_phaser_read_monitor"):
            self.assertEqual(schema.get_method_tags(name), ())

        schema.dispatch("call_phaser_set_tx_path", {"enabled": True})
        self.assertEqual(ph._gpios.gpio_vctrl_2, 1)
        schema.dispatch("call_phaser_set_tx_switch", {"value": 1})
        self.assertEqual(ph._gpios.gpio_tx_sw, 1)

        ramp = schema.dispatch("call_phaser_configure_ramp", {"bw_hz": 500e6, "ramp_time_us": 1200, "num_steps": 1000})
        self.assertEqual(ramp["freq_dev_range"], 125_000_000)
        self.assertEqual(ramp["freq_dev_step"], 125_000)
        self.assertEqual(ph.ramp_mode, "continuous_triangular")

        schema.dispatch("call_phaser_disable_ramp", {})
        self.assertEqual(ph.ramp_mode, "disabled")

    def test_reset_for_next_holder_parks_phaser_and_pluto(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "gain_cal_val.pkl").write_bytes(pickle.dumps([0.8] * 8))
            (p / "phase_cal_val.pkl").write_bytes(pickle.dumps([15.0] * 8))
            (p / "channel_cal_val.pkl").write_bytes(pickle.dumps([1.875, 0.0]))
            schema, sdr, ph = self._make_bound(ip="192.168.4.120", cal_dir=td)
            schema.dispatch("call_phaser_set_lo_freq", {"signal_freq": 10_418_418_000})
            schema.dispatch("call_phaser_set_cal", {
                "gain_cal": [0.25] * 8,
                "phase_cal": [90.0] * 8,
                "channel_cal": [5.0, -5.0],
            })
            schema.dispatch("call_phaser_set_gain", {"channel": 3, "gain": 0})
            self.assertTrue(ph.elements[4].rx_attenuator)
            schema.dispatch("call_phaser_set_tx_path", {"enabled": True})
            schema.dispatch("call_phaser_set_tx_switch", {"value": 1})
            schema.dispatch("call_phaser_configure_ramp", {"bw_hz": 200e6})
            sdr.tx_hardwaregain_chan0 = -5.0
            sdr.gain_control_mode_chan0 = "slow_attack"

            schema.reset_for_next_holder()

            self.assertEqual(ph.ramp_mode, "disabled")
            self.assertEqual(ph._gpios.gpio_vctrl_2, 0)
            self.assertEqual(ph._gpios.gpio_tx_sw, 0)
            self.assertEqual(ph.last_phase_diff, 0.0)
            self.assertFalse(any(ph.elements[i].rx_attenuator for i in range(1, 9)))
            self.assertIsNone(ph.SignalFreq)
            self.assertEqual(ph.gcal, [0.8] * 8)
            self.assertEqual(ph.pcal, [15.0] * 8)
            self.assertEqual(ph.ccal, [1.875, 0.0])
            self.assertEqual(sdr.tx_hardwaregain_chan0, -89.75)
            self.assertEqual(sdr.gain_control_mode_chan0, "manual")
            self.assertTrue(sdr.rx_destroyed)
            self.assertTrue(sdr.tx_destroyed)

    def test_mimo_channel_switch_destroys_buffers_when_changed(self):
        schema, sdr, _ = self._make_bound(ip="192.168.4.120")
        sdr.rx_destroyed = False
        sdr.tx_destroyed = False

        # Setting the same enabled channels leaves buffers intact.
        schema.dispatch("set_rx_enabled_channels", {"value": [0, 1]})
        schema.dispatch("set_tx_enabled_channels", {"value": [0, 1]})
        self.assertFalse(sdr.rx_destroyed)
        self.assertFalse(sdr.tx_destroyed)

        # Changing enabled channels destroys the corresponding buffer first.
        schema.dispatch("set_rx_enabled_channels", {"value": [0]})
        self.assertTrue(sdr.rx_destroyed)
        self.assertEqual(sdr.rx_enabled_channels, [0])

        schema.dispatch("set_tx_enabled_channels", {"value": [1]})
        self.assertTrue(sdr.tx_destroyed)
        self.assertEqual(sdr.tx_enabled_channels, [1])

        # Handle None current channels cleanly without raising TypeError.
        sdr.rx_enabled_channels = None
        sdr.rx_destroyed = False
        schema.dispatch("set_rx_enabled_channels", {"value": [0, 1]})
        self.assertTrue(sdr.rx_destroyed)
        self.assertEqual(sdr.rx_enabled_channels, [0, 1])

    def test_tx_disabled_lockout_allows_phaser_rx_and_blocks_phaser_tx(self):
        schema, _, ph = self._make_bound(ip="192.168.4.120")
        schema.configure_lockouts(parse_lockouts({"tx_enabled": False, "admin_group_override": True}))

        # Every exposed call_phaser_* method must be accounted for in the lockout sets.
        phaser_methods = {m for m in schema._exposed if m.startswith("call_phaser_")}
        self.assertEqual(
            phaser_methods,
            schema._EXTRA_LOCKOUT_RX_METHODS | schema._EXTRA_LOCKOUT_TX_METHODS,
        )

        # RX beamforming, PLL, monitor, cal, and disable-ramp must work under tx_enabled=False.
        schema.dispatch("call_phaser_set_lo_freq", {"signal_freq": 10_418_418_000})
        schema.dispatch("call_phaser_set_rx_beam_angle", {"beam_angle_deg": 15.0})
        schema.dispatch("call_phaser_set_gain_all", {"gain": 64})
        self.assertEqual(schema.dispatch("call_phaser_read_monitor", {})["temp_c"], 36.0)
        self.assertEqual(schema.dispatch("call_phaser_disable_ramp", {})["ramp_mode"], "disabled")

        # Phaser TX/ramp methods must be blocked under tx_enabled=False.
        for fn, args in (
            ("call_phaser_set_tx_path", {"enabled": True}),
            ("call_phaser_set_tx_switch", {"value": 1}),
            ("call_phaser_configure_ramp", {"bw_hz": 200e6}),
        ):
            with self.assertRaisesRegex(RemoteRFPolicyError, "receive-only"):
                schema.dispatch(fn, args)
        self.assertEqual(ph._gpios.gpio_vctrl_2, 0)

        # Admin lockout bypass restores TX control.
        schema.lockout_bypass = True
        schema.dispatch("call_phaser_set_tx_path", {"enabled": True})
        self.assertEqual(ph._gpios.gpio_vctrl_2, 1)

    def test_lockout_compatibility_and_manifest_hash(self):
        self.assertEqual(PlutoPhaserSchema.dispatch.__qualname__, "PlutoSchema.dispatch")
        self.assertFalse(PlutoPhaserSchema.supports_freq_limits)
        # All pluto_phaser init keys must be accepted by parse_lockouts without error.
        cfg = parse_lockouts({
            "ip": "192.168.4.120",
            "phaser_uri": "ip:192.168.4.120",
            "sdr_uri": "ip:192.168.4.120:50901",
            "pluto_port": 50901,
            "serial": "104473e6a60f",
            "cal_dir": "/tmp/cal",
            "element_spacing": 0.014,
            "tx_enabled": False,
        })
        self.assertIsNotNone(cfg)
        self.assertFalse(cfg["tx_enabled"])

        hashes = {row["device_type"]: row["v1"] for row in manifest.load()}
        self.assertIn("pluto_phaser", hashes)
        self.assertEqual(PlutoPhaserSchema().get_idl_hash(), hashes["pluto_phaser"])


if __name__ == "__main__":
    unittest.main()
