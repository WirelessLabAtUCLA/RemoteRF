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

# SAMPLE schema for ADI Pluto SDR in AD9361 MIMO / 2R2T mode.
# Place into -> ~/.config/remoterf/drivers and restart server to utilize!

from remoterf_device_core.idl import idl_register, idl_expose
from remoterf_device_core.drivers.adalm_pluto.pluto_schema import PlutoSchema

import subprocess
import re
from pathlib import Path

import adi


def _normalize_channels(value, default):
    if value is None:
        return list(default)
    if isinstance(value, str):
        if not value.strip():
            return list(default)
        return [int(part.strip()) for part in value.split(",") if part.strip()]
    return [int(ch) for ch in value]


def _get_attr(device, *names):
    for name in names:
        if hasattr(device, name):
            return getattr(device, name)
    raise AttributeError(f"{device!r} has none of: {', '.join(names)}")


def _set_attr(device, value, *names):
    for name in names:
        if hasattr(device, name):
            setattr(device, name, value)
            return
    raise AttributeError(f"{device!r} has none of: {', '.join(names)}")


def _fpga_rates(device, output):
    """The FPGA filter block's sampling_frequency_available, as pyadi-iio's
    Pluto._get_rates reads it; adi.ad9361 lacks that mixin."""
    dev = device._txdac if output else device._rxadc
    getter = getattr(device, "_get_rates", None)
    if callable(getter):
        return getter(dev, output)
    if not callable(getattr(device, "_get_iio_attr_str", None)):
        raise NotImplementedError(f"{device!r} does not expose the FPGA filter rates")
    sfa = device._get_iio_attr_str("voltage0", "sampling_frequency_available", output, dev)
    return [int(rate) for rate in sfa.strip().replace("[", "").replace("]", "").split()]


def _fpga_filter_enabled(device, output):
    dev = device._txdac if output else device._rxadc
    rates = _fpga_rates(device, output)
    return device._get_iio_attr("voltage0", "sampling_frequency", output, dev) == min(rates)


def _set_fpga_filter(device, output, value):
    dev = device._txdac if output else device._rxadc
    rates = _fpga_rates(device, output)
    device._set_iio_attr("voltage0", "sampling_frequency", output, rates[1] if value else rates[0], dev)


def _apply_initial_settings(device, settings):
    int_attrs = (
        "sample_rate",
        "rx_lo",
        "tx_lo",
        "rx_rf_bandwidth",
        "tx_rf_bandwidth",
        "rx_buffer_size",
    )
    for attr in int_attrs:
        value = settings.get(attr)
        if value is not None:
            setattr(device, attr, int(value))


# == PLUTO MIMO Connection Logic ==

def _usb_address_for_port(port):
    """The libiio usb address (bus.address.interface) now behind a physical
    USB port path such as "1-2.3" (Linux sysfs)."""
    base = Path("/sys/bus/usb/devices") / port
    try:
        prefix = f"{int((base / 'busnum').read_text())}.{int((base / 'devnum').read_text())}."
    except (OSError, ValueError):
        return ""
    out = subprocess.check_output(["iio_info", "-s"], text=True, stderr=subprocess.STDOUT)
    for address in re.findall(r"\[usb:([^\]]+)\]", out):
        if address.startswith(prefix):
            return address.strip()
    return ""


def connect_pluto_mimo(
    *,
    serial="",
    usb="",
    usb_port="",
    rx_enabled_channels=None,
    tx_enabled_channels=None,
    initial_settings=None,
):
    serial = (serial or "").strip()
    usb = (usb or "").strip()
    usb_port = (usb_port or "").strip()
    if not serial and not usb and not usb_port:
        print("An adalm_pluto_mimo serial, usb bus address or usb_port must be provided")
        return None

    try:
        if usb_port:
            # A board without a serial keeps its port across re-enumeration;
            # its bus address does not.
            usb = _usb_address_for_port(usb_port)
            if not usb:
                print(f"No adalm_pluto_mimo device found on USB port {usb_port}")
                return None

        if not usb:
            out = subprocess.check_output(
                ["iio_info", "-s"],
                text=True,
                stderr=subprocess.STDOUT,
            )

            for line in out.splitlines():
                if (f"serial={serial}" in line) or (f"hw_serial={serial}" in line):
                    m = re.search(r"\[usb:([^\]]+)\]", line)
                    if m:
                        usb = m.group(1).strip()
                        break

            if not usb:
                print(f"No adalm_pluto_mimo device found with serial {serial}")
                return None

        dev = adi.ad9361(f"usb:{usb}")
        dev.rx_enabled_channels = _normalize_channels(rx_enabled_channels, [0, 1])
        dev.tx_enabled_channels = _normalize_channels(tx_enabled_channels, [0, 1])
        _apply_initial_settings(dev, initial_settings or {})
        from remoterf_device_core.utils.ansi_codes import Sty, printf

        printf(f"Connected to adalm_pluto_mimo serial={serial} via usb:{usb}", Sty.GRAY)
        return dev

    except Exception as e:
        from remoterf_device_core.utils.ansi_codes import Sty, printf

        printf(f"Failed to connect to adalm_pluto_mimo serial={serial}: {e}", Sty.GRAY)
        return None


# ========================= PLUTO MIMO Schema =========================

@idl_register("adalm_pluto_mimo")
class PlutoMIMOSchema(PlutoSchema):

    device_type = "adalm_pluto_mimo"
    client_class = "PlutoMIMO"
    driver_version = "0.0.3"

    @staticmethod
    def make_device(**kwargs):
        return connect_pluto_mimo(
            serial=kwargs.get("serial"),
            usb=kwargs.get("usb"),
            usb_port=kwargs.get("usb_port"),
            rx_enabled_channels=kwargs.get("rx_enabled_channels"),
            tx_enabled_channels=kwargs.get("tx_enabled_channels"),
            initial_settings=kwargs,
        )

    def _reset_fpga_filters(self, radio, attempt):
        has_rates = callable(getattr(radio, "_get_rates", None)) or callable(
            getattr(radio, "_get_iio_attr_str", None)
        )
        can_set_iio = has_rates and callable(getattr(radio, "_set_iio_attr", None))
        if can_set_iio and hasattr(radio, "_rxadc"):
            attempt(lambda: _set_fpga_filter(radio, False, False))
        elif hasattr(radio, "rx_dec8_filter_en"):
            attempt(lambda: setattr(radio, "rx_dec8_filter_en", False))
        if can_set_iio and hasattr(radio, "_txdac"):
            attempt(lambda: _set_fpga_filter(radio, True, False))
        elif hasattr(radio, "tx_int8_filter_en"):
            attempt(lambda: setattr(radio, "tx_int8_filter_en", False))

    # region MIMO channel selection

    @idl_expose(kind="get")
    def get_mode(self):
        return "mimo"

    @idl_expose(kind="get")
    def get_rx_enabled_channels(self):
        return list(self.device.rx_enabled_channels)

    @idl_expose(kind="set")
    def set_rx_enabled_channels(self, value):
        channels = _normalize_channels(value, [0, 1])
        raw_current = getattr(self.device, "rx_enabled_channels", None)
        current = [int(ch) for ch in raw_current] if raw_current is not None else []
        # pyadi only reconfigures active RX channels when the buffer is recreated.
        if channels != current and callable(getattr(self.device, "rx_destroy_buffer", None)):
            self.device.rx_destroy_buffer()
        self.device.rx_enabled_channels = channels

    @idl_expose(kind="get")
    def get_tx_enabled_channels(self):
        return list(self.device.tx_enabled_channels)

    @idl_expose(kind="set", tag="TX")
    def set_tx_enabled_channels(self, value):
        channels = _normalize_channels(value, [0, 1])
        raw_current = getattr(self.device, "tx_enabled_channels", None)
        current = [int(ch) for ch in raw_current] if raw_current is not None else []
        if channels != current and callable(getattr(self.device, "tx_destroy_buffer", None)):
            self.device.tx_destroy_buffer()
        self.device.tx_enabled_channels = channels

    # endregion

    # region channel 1 controls

    @idl_expose(kind="get")
    def get_gain_control_mode_chan1(self):
        return self.device.gain_control_mode_chan1

    @idl_expose(kind="set")
    def set_gain_control_mode_chan1(self, value):
        self.device.gain_control_mode_chan1 = value

    @idl_expose(kind="get")
    def get_rx_hardwaregain_chan1(self):
        """RX channel 1 hardware gain (dB)."""
        return _get_attr(self.device, "rx_hardwaregain_chan1", "hardwaregain_chan1")

    @idl_expose(kind="set")
    def set_rx_hardwaregain_chan1(self, value):
        """RX channel 1 hardware gain (dB)."""
        _set_attr(self.device, value, "rx_hardwaregain_chan1", "hardwaregain_chan1")

    @idl_expose(kind="get")
    def get_tx_hardwaregain_chan1(self):
        return self.device.tx_hardwaregain_chan1

    @idl_expose(kind="set", tag="TX")
    def set_tx_hardwaregain_chan1(self, value):
        self.device.tx_hardwaregain_chan1 = value

    # endregion

    # region AD9361 gain compatibility

    @idl_expose(kind="get")
    def get_rx_hardwaregain_chan0(self):
        """RX channel 0 hardware gain (dB)."""
        return _get_attr(self.device, "rx_hardwaregain_chan0", "hardwaregain_chan0")

    @idl_expose(kind="set")
    def set_rx_hardwaregain_chan0(self, value):
        """RX channel 0 hardware gain (dB)."""
        _set_attr(self.device, value, "rx_hardwaregain_chan0", "hardwaregain_chan0")

    # endregion

    # region FPGA filter (Pluto-only properties, absent on adi.ad9361)

    @idl_expose(kind="get")
    def get_rx_dec8_filter_en(self):
        """rx_dec8_filter_en: Enable decimate-by-8 filter in FPGA"""
        return bool(_fpga_filter_enabled(self.device, False))

    @idl_expose(kind="set")
    def set_rx_dec8_filter_en(self, value):
        """rx_dec8_filter_en: Enable decimate-by-8 filter in FPGA"""
        _set_fpga_filter(self.device, False, value)

    @idl_expose(kind="get")
    def get_tx_int8_filter_en(self):
        """tx_int8_filter_en: Enable interpolate-by-8 filter in FPGA"""
        return bool(_fpga_filter_enabled(self.device, True))

    @idl_expose(kind="set", tag="TX")
    def set_tx_int8_filter_en(self, value):
        """tx_int8_filter_en: Enable interpolate-by-8 filter in FPGA"""
        _set_fpga_filter(self.device, True, value)

    @idl_expose(kind="get")
    def get_rates(self):
        """Get decimation/interpolation rates from the FPGA filter block."""
        return _fpga_rates(self.device, False)

    @idl_expose(kind="get")
    def get_temperature(self):
        """AD9361 die temperature in degrees C."""
        return float(self.device._get_iio_attr("temp0", "input", False, self.device._ctrl)) / 1000

    # endregion
