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

# ADI CN0566 Phaser (2x ADAR1000 + ADF4159 + AD7291) + PlutoSDR Rev.C (2x2 MIMO).
#
# Connects directly over LAN Ethernet to the Phaser Raspberry Pi's stock iiod
# bridges (port 30431 for CN0566 chips, port 50901 for the USB-attached Pluto),
# or works standalone if dropped into ~/.config/remoterf/drivers/.
#
# devices.yml example:
#
# devices:
#   - device_id: 50
#     device_type: pluto_phaser
#     name: CN0566_Phaser
#     init:
#       ip: "192.168.4.120"      # Pi static Ethernet IP -> ip:...:30431 & ip:...:50901
#       # Optional overrides:
#       # phaser_uri: "ip:192.168.4.120"
#       # sdr_uri: "ip:192.168.4.120:50901"
#       # pluto_port: 50901
#       # serial: "104473e6a60f0001fbff1c00252c175222"
#       # cal_dir: "/home/ucla/.config/remoterf/cal/cn0566"
#       # element_spacing: 0.014

from __future__ import annotations

import logging
import math
from pathlib import Path

import adi

from remoterf_device_core.drivers.adalm_pluto.pluto_mimo_schema import (
    PlutoMIMOSchema,
    _apply_initial_settings,
    _normalize_channels,
    connect_pluto_mimo,
)
from remoterf_device_core.idl import idl_expose, idl_register

try:
    from adi.cn0566 import CN0566
except Exception as exc:
    CN0566 = None
    _PHASER_IMPORT_ERROR = exc
else:
    _PHASER_IMPORT_ERROR = None


_log = logging.getLogger(__name__)
_C_M_S = 299_792_458.0
_DEFAULT_ELEMENT_SPACING_M = 0.014
_DEFAULT_PLUTO_IIOD_PORT = 50901
_VALID_RAMP_MODES = frozenset({
    "disabled",
    "continuous_sawtooth",
    "continuous_triangular",
    "single_sawtooth_burst",
    "single_ramp_burst",
})


def _require_phaser_module():
    if CN0566 is None:
        message = "Pluto+Phaser support requires pyadi-iio with adi.cn0566 on the RemoteRF host"
        if _PHASER_IMPORT_ERROR is not None:
            message += f": {_PHASER_IMPORT_ERROR}"
        raise RuntimeError(message) from _PHASER_IMPORT_ERROR
    return CN0566


def _normalize_ip_uri(value: str, port: int | None = None) -> str:
    raw = str(value).strip()
    if not raw:
        return ""
    if "://" in raw or raw.startswith(("ip:", "usb:", "local:", "serial:")):
        return raw
    host = raw
    if port is not None and not _has_port(host):
        if ":" in host and not host.startswith("["):
            return f"ip:[{host}]:{int(port)}"
        return f"ip:{host}:{int(port)}"
    return f"ip:{host}"


def _has_port(host: str) -> bool:
    if host.startswith("["):
        return "]:" in host
    return host.count(":") == 1


def _finite_float(value, label: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be a finite number")
    try:
        out = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label} must be a finite number") from None
    if not math.isfinite(out):
        raise ValueError(f"{label} must be a finite number")
    return out


def _int_value(value, label: str) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{label} must be an integer")
    try:
        out = int(value)
    except (TypeError, ValueError, OverflowError):
        raise ValueError(f"{label} must be an integer") from None
    if isinstance(value, float) and (not math.isfinite(value) or value != out):
        raise ValueError(f"{label} must be an integer")
    return out


def _park_phaser_safe(phaser, *, configure_rx: bool = False, zero_phase: bool = False) -> None:
    """Place the CN0566 into a non-transmitting RX-safe state."""
    errors = []

    def attempt(step):
        try:
            step()
        except Exception as exc:
            errors.append(exc)

    attempt(lambda: setattr(phaser, "ramp_mode", "disabled"))
    attempt(lambda: setattr(phaser, "tx_trig_en", 0))
    attempt(lambda: setattr(phaser, "enable", 0))

    gpios = getattr(phaser, "_gpios", None)
    if gpios is not None:
        attempt(lambda: setattr(gpios, "gpio_vctrl_1", 1))
        attempt(lambda: setattr(gpios, "gpio_vctrl_2", 0))
        attempt(lambda: setattr(gpios, "gpio_tx_sw", 0))

    if configure_rx:
        attempt(lambda: phaser.configure(device_mode="rx"))
        elements = getattr(phaser, "elements", None)
        if elements is not None:
            for ch in range(1, 9):
                elem = elements.get(ch)
                if elem is not None and hasattr(elem, "rx_attenuator"):
                    attempt(lambda e=elem: setattr(e, "rx_attenuator", False))
            attempt(lambda: phaser.latch_rx_settings())
    if zero_phase:
        attempt(lambda: phaser.set_beam_phase_diff(0.0))

    if errors:
        raise errors[0]


def _load_calibration(phaser, cal_dir: str | None) -> None:
    if not cal_dir:
        return
    base = Path(str(cal_dir)).expanduser()
    if not base.is_dir():
        _log.warning("CN0566 cal_dir does not exist: %s; using unity calibration", base)
        return
    for filename, loader in (
        ("gain_cal_val.pkl", "load_gain_cal"),
        ("phase_cal_val.pkl", "load_phase_cal"),
        ("channel_cal_val.pkl", "load_channel_cal"),
    ):
        path = base / filename
        fn = getattr(phaser, loader, None)
        if path.is_file() and callable(fn):
            fn(str(path))


def _reset_calibration(phaser, cal_dir: str | None) -> None:
    phaser.gcal = [1.0] * 8
    phaser.pcal = [0.0] * 8
    phaser.ccal = [0.0, 0.0]
    _load_calibration(phaser, cal_dir)


def _configure_pluto_for_phaser(dev) -> None:
    """Apply ADI CN0566 SDR defaults (FDD, single kernel buffer, manual RX gain, TX muted)."""
    ctrl = getattr(dev, "_ctrl", None)
    if ctrl is not None:
        debug_attrs = getattr(ctrl, "debug_attrs", None)
        if debug_attrs is not None:
            for attr, val in (
                ("adi,frequency-division-duplex-mode-enable", "1"),
                ("adi,ensm-enable-txnrx-control-enable", "0"),
                ("initialize", "1"),
            ):
                if attr in debug_attrs:
                    try:
                        debug_attrs[attr].value = val
                    except Exception:
                        pass
        find_channel = getattr(ctrl, "find_channel", None)
        if callable(find_channel):
            try:
                rx_ch = find_channel("voltage0")
                if rx_ch is not None and "quadrature_tracking_en" in rx_ch.attrs:
                    rx_ch.attrs["quadrature_tracking_en"].value = "1"
            except Exception:
                pass

    rxadc = getattr(dev, "_rxadc", None)
    set_kbuf = getattr(rxadc, "set_kernel_buffers_count", None)
    if callable(set_kbuf):
        try:
            set_kbuf(1)
        except Exception:
            pass

    for attr, val in (
        ("gain_control_mode_chan0", "manual"),
        ("gain_control_mode_chan1", "manual"),
        ("tx_cyclic_buffer", False),
        ("tx_hardwaregain_chan0", -89.75),
        ("tx_hardwaregain_chan1", -89.75),
    ):
        if hasattr(dev, attr):
            try:
                setattr(dev, attr, val)
            except Exception:
                pass

    for method in ("disable_dds", "tx_destroy_buffer"):
        fn = getattr(dev, method, None)
        if callable(fn):
            try:
                fn()
            except Exception:
                pass


def connect_pluto_phaser(
    *,
    ip: str = "",
    phaser_uri: str = "",
    sdr_uri: str = "",
    pluto_port: int = _DEFAULT_PLUTO_IIOD_PORT,
    serial: str = "",
    usb: str = "",
    usb_port: str = "",
    cal_dir: str = "",
    element_spacing: float = _DEFAULT_ELEMENT_SPACING_M,
    rx_enabled_channels=None,
    tx_enabled_channels=None,
    initial_settings=None,
):
    """Connect to the CN0566 Phaser and its paired 2x2 MIMO PlutoSDR Rev.C."""
    ip = str(ip or "").strip()
    serial = str(serial or "").strip()
    phaser_uri = _normalize_ip_uri(phaser_uri) if phaser_uri else ""
    sdr_uri = _normalize_ip_uri(sdr_uri) if sdr_uri else ""

    if not phaser_uri:
        phaser_uri = _normalize_ip_uri(ip) if ip else "ip:localhost"
    if not sdr_uri and ip:
        sdr_uri = _normalize_ip_uri(ip, port=int(pluto_port))

    spacing = _finite_float(element_spacing, "element_spacing")
    if spacing <= 0:
        raise ValueError("element_spacing must be positive")

    dev = None
    try:
        if sdr_uri:
            dev = adi.ad9361(sdr_uri)
            if serial:
                ctx = getattr(dev, "_ctx", None)
                attrs = getattr(ctx, "attrs", {}) if ctx is not None else {}
                found = str(attrs.get("hw_serial", "")).strip()
                if found.lower() != serial.lower():
                    print(f"{sdr_uri} is Pluto {found}, expected {serial}")
                    return None
            dev.rx_enabled_channels = _normalize_channels(rx_enabled_channels, [0, 1])
            dev.tx_enabled_channels = _normalize_channels(tx_enabled_channels, [0, 1])
            _configure_pluto_for_phaser(dev)
            _apply_initial_settings(dev, initial_settings or {})
        else:
            dev = connect_pluto_mimo(
                serial=serial,
                usb=usb,
                usb_port=usb_port,
                rx_enabled_channels=rx_enabled_channels,
                tx_enabled_channels=tx_enabled_channels,
                initial_settings=initial_settings,
            )
            if dev is None:
                return None
            _configure_pluto_for_phaser(dev)
            sdr_uri = str(getattr(dev, "uri", getattr(dev, "_uri_auto", "")))

        phaser_cls = _require_phaser_module()
        phaser = phaser_cls(uri=phaser_uri)
        phaser.sdr = dev
        _park_phaser_safe(phaser, configure_rx=True, zero_phase=False)
        _load_calibration(phaser, cal_dir)

        dev._rrf_phaser = {
            "phaser": phaser,
            "phaser_uri": phaser_uri,
            "sdr_uri": sdr_uri,
            "cal_dir": str(cal_dir or ""),
            "element_spacing": spacing,
        }
        try:
            from remoterf_device_core.utils.ansi_codes import Sty, printf
            printf(f"Connected to pluto_phaser sdr={sdr_uri} phaser={phaser_uri}", Sty.GRAY)
        except Exception:
            pass
        return dev
    except Exception as exc:
        print(f"Failed to connect to pluto_phaser (sdr={sdr_uri!r}, phaser={phaser_uri!r}): {exc}")
        return None


@idl_register("pluto_phaser")
class PlutoPhaserSchema(PlutoMIMOSchema):
    """RemoteRF schema for ADI CN0566 Phaser paired with a 2x2 MIMO PlutoSDR Rev.C."""

    device_type = "pluto_phaser"
    client_class = "PlutoPhaser"
    driver_version = "0.1.0"
    supports_freq_limits = False
    _EXTRA_LOCKOUT_RX_METHODS = frozenset({
        "call_phaser_init",
        "call_phaser_configure_rx",
        "call_phaser_set_lo_freq",
        "call_phaser_set_vco_freq",
        "call_phaser_set_gain",
        "call_phaser_set_gain_all",
        "call_phaser_set_gains",
        "call_phaser_set_phase",
        "call_phaser_set_phases",
        "call_phaser_set_beam_phase_diff",
        "call_phaser_set_rx_beam_angle",
        "call_phaser_latch_rx",
        "call_phaser_get_cal",
        "call_phaser_set_cal",
        "call_phaser_read_monitor",
        "call_phaser_disable_ramp",
        "call_phaser_get_state",
    })
    _EXTRA_LOCKOUT_TX_METHODS = frozenset({
        "call_phaser_set_tx_switch",
        "call_phaser_set_tx_path",
        "call_phaser_configure_ramp",
    })

    def __init__(self):
        super().__init__()
        self._phaser = None
        self._phaser_uri = "ip:localhost"
        self._sdr_uri = ""
        self._cal_dir = ""
        self._element_spacing = _DEFAULT_ELEMENT_SPACING_M

    @staticmethod
    def make_device(**kwargs):
        return connect_pluto_phaser(
            ip=kwargs.get("ip", ""),
            phaser_uri=kwargs.get("phaser_uri", ""),
            sdr_uri=kwargs.get("sdr_uri", ""),
            pluto_port=kwargs.get("pluto_port", _DEFAULT_PLUTO_IIOD_PORT),
            serial=kwargs.get("serial", ""),
            usb=kwargs.get("usb", ""),
            usb_port=kwargs.get("usb_port", ""),
            cal_dir=kwargs.get("cal_dir", ""),
            element_spacing=kwargs.get("element_spacing", _DEFAULT_ELEMENT_SPACING_M),
            rx_enabled_channels=kwargs.get("rx_enabled_channels"),
            tx_enabled_channels=kwargs.get("tx_enabled_channels"),
            initial_settings=kwargs,
        )

    def bind(self, device) -> None:
        super().bind(device)
        meta = getattr(device, "_rrf_phaser", None) if device is not None else None
        if isinstance(meta, dict):
            self._phaser = meta.get("phaser")
            self._phaser_uri = str(meta.get("phaser_uri", self._phaser_uri))
            self._sdr_uri = str(meta.get("sdr_uri", ""))
            self._cal_dir = str(meta.get("cal_dir", ""))
            self._element_spacing = float(meta.get("element_spacing", _DEFAULT_ELEMENT_SPACING_M))
            if self._phaser is not None:
                self._phaser.sdr = device

    def _get_phaser(self):
        if self._phaser is None:
            phaser_cls = _require_phaser_module()
            phaser = phaser_cls(uri=self._phaser_uri)
            phaser.sdr = self.device
            _park_phaser_safe(phaser, configure_rx=True, zero_phase=False)
            _load_calibration(phaser, self._cal_dir)
            self._phaser = phaser
        return self._phaser

    def reset_for_next_holder(self):
        errors = []

        def attempt(step):
            try:
                step()
            except Exception as exc:
                errors.append(exc)

        attempt(super().reset_for_next_holder)

        if self._phaser is not None:
            attempt(lambda: _reset_calibration(self._phaser, self._cal_dir))
            attempt(lambda: setattr(self._phaser, "SignalFreq", None))
            attempt(lambda: _park_phaser_safe(self._phaser, configure_rx=True, zero_phase=True))

        radio = self._lockout_handle() if self.device is not None else None
        if radio is not None:
            for attr, val in (
                ("tx_hardwaregain_chan0", -89.75),
                ("tx_hardwaregain_chan1", -89.75),
                ("gain_control_mode_chan0", "manual"),
                ("gain_control_mode_chan1", "manual"),
                ("rx_enabled_channels", [0, 1]),
            ):
                if hasattr(radio, attr):
                    attempt(lambda a=attr, v=val: setattr(radio, a, v))

        if errors:
            raise errors[0]

    def close(self) -> None:
        self._phaser = None
        super().close()

    # ------------------------------------------------------------------
    # CN0566 Phaser RX beamforming, PLL, calibration, and telemetry
    # ------------------------------------------------------------------

    @idl_expose(kind="call")
    def call_phaser_init(self, uri=None):
        """Open or re-open the CN0566 controller in a safe RX-parked state."""
        if uri is not None:
            self._phaser_uri = _normalize_ip_uri(str(uri))
        self._phaser = None
        self._get_phaser()
        return {
            "connected": True,
            "uri": self._phaser_uri,
            "sdr_uri": self._sdr_uri or str(getattr(self.device, "uri", "")),
        }

    @idl_expose(kind="call")
    def call_phaser_configure_rx(self):
        """Configure both ADAR1000 beamformers for RX mode."""
        phaser = self._get_phaser()
        phaser.configure(device_mode="rx")
        return True

    @idl_expose(kind="call")
    def call_phaser_set_lo_freq(self, signal_freq, if_freq=None, offset=0.0):
        """Configure the CN0566 ADF4159 PLL for signal_freq + if_freq - offset (defaults to Pluto rx_lo; negative if_freq for low-side LO)."""
        phaser = self._get_phaser()
        signal_freq = _finite_float(signal_freq, "signal_freq")
        if if_freq is None:
            if_freq = _finite_float(self.device.rx_lo, "rx_lo")
        else:
            if_freq = _finite_float(if_freq, "if_freq")
        offset = _finite_float(offset, "offset")

        vco_freq = signal_freq + if_freq - offset
        if vco_freq <= 0:
            raise ValueError("Computed VCO frequency (signal_freq + if_freq - offset) must be positive")

        phaser.SignalFreq = signal_freq
        programmed = int(round(vco_freq)) // 4
        phaser.frequency = programmed
        phaser.enable = 0
        return {
            "signal_freq": signal_freq,
            "if_freq": if_freq,
            "offset": offset,
            "vco_freq": float(programmed * 4),
            "phaser_frequency": programmed,
        }

    @idl_expose(kind="call")
    def call_phaser_set_vco_freq(self, vco_freq):
        """Directly program the CN0566 VCO frequency in Hz (accounts for /4 prescaler)."""
        phaser = self._get_phaser()
        vco_freq = _finite_float(vco_freq, "vco_freq")
        if vco_freq <= 0:
            raise ValueError("vco_freq must be positive")
        programmed = int(round(vco_freq)) // 4
        phaser.frequency = programmed
        phaser.enable = 0
        return {
            "vco_freq": float(programmed * 4),
            "phaser_frequency": programmed,
        }

    @staticmethod
    def _write_element_gain(phaser, channel: int, gain: int, apply_cal: bool) -> int:
        if apply_cal:
            gcal = getattr(phaser, "gcal", [1.0] * 8)
            hw_gain = max(0, min(127, int(round(gain * float(gcal[channel])))))
        else:
            hw_gain = gain
        elem = phaser.elements.get(channel + 1)
        elem.rx_gain = hw_gain
        elem.rx_attenuator = not bool(hw_gain)
        return hw_gain

    @idl_expose(kind="call")
    def call_phaser_set_gain(self, channel, gain, apply_cal=False):
        """Set RX gain (0..127) on one Phaser element (0..7) and latch RX."""
        channel = _int_value(channel, "channel")
        gain = _int_value(gain, "gain")
        if not 0 <= channel < 8:
            raise ValueError("Phaser channel must be in [0, 7]")
        if not 0 <= gain <= 127:
            raise ValueError("Phaser gain must be in [0, 127]")

        phaser = self._get_phaser()
        applied = self._write_element_gain(phaser, channel, gain, bool(apply_cal))
        phaser.latch_rx_settings()
        return applied

    @idl_expose(kind="call")
    def call_phaser_set_gain_all(self, gain, apply_cal=False):
        """Set RX gain (0..127) on all 8 Phaser elements and latch RX once."""
        gain = _int_value(gain, "gain")
        if not 0 <= gain <= 127:
            raise ValueError("Phaser gain must be in [0, 127]")

        phaser = self._get_phaser()
        use_cal = bool(apply_cal)
        for channel in range(8):
            self._write_element_gain(phaser, channel, gain, use_cal)
        phaser.latch_rx_settings()
        return gain

    @idl_expose(kind="call")
    def call_phaser_set_gains(self, gains, apply_cal=False):
        """Set individual RX gains (8 ints in 0..127) for tapering and latch RX once."""
        parsed = [_int_value(v, "gain") for v in gains]
        if len(parsed) != 8:
            raise ValueError("phaser_set_gains expects exactly 8 gain values")
        if any(not 0 <= v <= 127 for v in parsed):
            raise ValueError("All Phaser gains must be in [0, 127]")

        phaser = self._get_phaser()
        use_cal = bool(apply_cal)
        applied = [self._write_element_gain(phaser, ch, g, use_cal) for ch, g in enumerate(parsed)]
        phaser.latch_rx_settings()
        return applied

    @idl_expose(kind="call")
    def call_phaser_set_phase(self, channel, phase_deg, latch=True, apply_cal=False):
        """Set RX phase (degrees) of one Phaser element (0..7)."""
        channel = _int_value(channel, "channel")
        if not 0 <= channel < 8:
            raise ValueError("Phaser channel must be in [0, 7]")
        phase_deg = _finite_float(phase_deg, "phase_deg")

        phaser = self._get_phaser()
        if bool(apply_cal):
            pcal = getattr(phaser, "pcal", [0.0] * 8)
            phase_deg += float(pcal[channel])
        phase_deg = phase_deg % 360.0
        phaser.elements.get(channel + 1).rx_phase = phase_deg
        if bool(latch):
            phaser.latch_rx_settings()
        return phase_deg

    @idl_expose(kind="call")
    def call_phaser_set_phases(self, phases_deg, latch=True, apply_cal=False):
        """Set RX phases (8 floats in degrees) of all eight Phaser elements."""
        raw = [_finite_float(v, "phase_deg") for v in phases_deg]
        if len(raw) != 8:
            raise ValueError("phaser_set_phases expects exactly 8 phase values")

        phaser = self._get_phaser()
        use_cal = bool(apply_cal)
        pcal = getattr(phaser, "pcal", [0.0] * 8)
        applied = []
        for channel, phase_deg in enumerate(raw):
            val = (phase_deg + (float(pcal[channel]) if use_cal else 0.0)) % 360.0
            phaser.elements.get(channel + 1).rx_phase = val
            applied.append(val)
        if bool(latch):
            phaser.latch_rx_settings()
        return applied

    @idl_expose(kind="call")
    def call_phaser_set_beam_phase_diff(self, phase_diff_deg):
        """Set progressive inter-element phase shift (degrees) across the 8-element array."""
        phaser = self._get_phaser()
        phase_diff_deg = _finite_float(phase_diff_deg, "phase_diff_deg")
        phaser.set_beam_phase_diff(phase_diff_deg)
        return phase_diff_deg

    @idl_expose(kind="call")
    def call_phaser_set_rx_beam_angle(self, beam_angle_deg, signal_freq=None):
        """Steer the CN0566 RX array toward a physical azimuth angle in [-90, 90] deg."""
        phaser = self._get_phaser()
        beam_angle_deg = _finite_float(beam_angle_deg, "beam_angle_deg")
        if not -90.0 <= beam_angle_deg <= 90.0:
            raise ValueError("Phaser RX beam angle must be in [-90, 90] degrees")

        if signal_freq is None:
            signal_freq = getattr(phaser, "SignalFreq", None)
            if signal_freq is None:
                raise RuntimeError(
                    "Phaser SignalFreq is not set. Call phaser_set_lo_freq() "
                    "first or provide signal_freq explicitly."
                )
        signal_freq = _finite_float(signal_freq, "signal_freq")
        if signal_freq <= 0:
            raise ValueError("signal_freq must be positive")

        phase_diff_deg = (
            360.0
            * signal_freq
            * self._element_spacing
            / _C_M_S
            * math.sin(math.radians(beam_angle_deg))
        )
        phaser.set_beam_phase_diff(phase_diff_deg)
        return {
            "beam_angle_deg": beam_angle_deg,
            "signal_freq": signal_freq,
            "element_spacing": self._element_spacing,
            "phase_diff_deg": phase_diff_deg,
        }

    @idl_expose(kind="call")
    def call_phaser_latch_rx(self):
        """Latch pending RX gain/phase settings into both ADAR1000 chips."""
        self._get_phaser().latch_rx_settings()
        return True

    @idl_expose(kind="call")
    def call_phaser_get_cal(self):
        """Return active software gain/phase/channel calibration vectors."""
        phaser = self._get_phaser()
        return {
            "gain_cal": [float(v) for v in getattr(phaser, "gcal", [1.0] * 8)],
            "phase_cal": [float(v) for v in getattr(phaser, "pcal", [0.0] * 8)],
            "channel_cal": [float(v) for v in getattr(phaser, "ccal", [0.0, 0.0])],
        }

    @idl_expose(kind="call")
    def call_phaser_set_cal(self, gain_cal=None, phase_cal=None, channel_cal=None):
        """Update software gain/phase/channel calibration vectors in memory."""
        phaser = self._get_phaser()
        if gain_cal is not None:
            vals = [_finite_float(v, "gain_cal") for v in gain_cal]
            if len(vals) != 8:
                raise ValueError("gain_cal must contain exactly 8 values")
            phaser.gcal = vals
        if phase_cal is not None:
            vals = [_finite_float(v, "phase_cal") for v in phase_cal]
            if len(vals) != 8:
                raise ValueError("phase_cal must contain exactly 8 values")
            phaser.pcal = vals
        if channel_cal is not None:
            vals = [_finite_float(v, "channel_cal") for v in channel_cal]
            if len(vals) != 2:
                raise ValueError("channel_cal must contain exactly 2 values")
            phaser.ccal = vals
        return self.call_phaser_get_cal()

    @idl_expose(kind="call")
    def call_phaser_read_monitor(self):
        """Read CN0566 AD7291 board temperature (C) and voltage/current rails (V, A)."""
        vals = [float(v) for v in self._get_phaser().read_monitor(verbose=False)]
        keys = (
            "temp_c",
            "vdd_1v8_v",
            "vdd_3v0_v",
            "vdd_3v3_v",
            "vdd_4v5_v",
            "vdd_amp_v",
            "vinput_v",
            "imon_a",
            "vtune_v",
        )
        return dict(zip(keys, vals))

    @idl_expose(kind="call")
    def call_phaser_disable_ramp(self):
        """Disable the ADF4159 FMCW chirp generator safely."""
        phaser = self._get_phaser()
        phaser.ramp_mode = "disabled"
        phaser.tx_trig_en = 0
        phaser.enable = 0
        return {"ramp_mode": "disabled", "tx_trig_en": 0}

    @idl_expose(kind="call")
    def call_phaser_get_state(self):
        """Return software-visible and hardware readback state of the CN0566 Phaser."""
        phaser = self._get_phaser()
        gains = []
        phases = []
        for channel in range(8):
            elem = phaser.elements.get(channel + 1)
            gains.append(getattr(elem, "rx_gain", None))
            phases.append(getattr(elem, "rx_phase", None))

        gpios = getattr(phaser, "_gpios", None)
        freq = getattr(phaser, "frequency", None)
        return {
            "connected": True,
            "phaser_uri": self._phaser_uri,
            "sdr_uri": self._sdr_uri or str(getattr(self.device, "uri", "")),
            "signal_freq": getattr(phaser, "SignalFreq", None),
            "frequency": freq,
            "vco_freq": float(freq * 4) if freq is not None else None,
            "ramp_mode": getattr(phaser, "ramp_mode", None),
            "rx_gains": gains,
            "rx_phases": phases,
            "gpio_vctrl_1": getattr(gpios, "gpio_vctrl_1", None) if gpios is not None else None,
            "gpio_vctrl_2": getattr(gpios, "gpio_vctrl_2", None) if gpios is not None else None,
            "gpio_tx_sw": getattr(gpios, "gpio_tx_sw", None) if gpios is not None else None,
            "element_spacing": self._element_spacing,
        }

    # ------------------------------------------------------------------
    # CN0566 TX path & FMCW ramp controls (tagged TX for group lockouts)
    # ------------------------------------------------------------------

    @idl_expose(kind="call", tag="TX")
    def call_phaser_set_tx_switch(self, value):
        """Select CN0566 TX output port: 0 = TX_OUT_2, 1 = TX_OUT_1."""
        value = _int_value(value, "value")
        if value not in (0, 1):
            raise ValueError("Phaser TX switch must be 0 or 1")
        phaser = self._get_phaser()
        phaser._gpios.gpio_tx_sw = value
        return value

    @idl_expose(kind="call", tag="TX")
    def call_phaser_set_tx_path(self, enabled):
        """Route or disconnect the CN0566 onboard PLL LO to the TX upconverter."""
        if not isinstance(enabled, bool):
            enabled = bool(enabled)
        phaser = self._get_phaser()
        phaser._gpios.gpio_vctrl_1 = 1
        phaser._gpios.gpio_vctrl_2 = int(enabled)
        phaser.enable = 0
        return enabled

    @idl_expose(kind="call", tag="TX")
    def call_phaser_configure_ramp(
        self,
        bw_hz,
        ramp_time_us=1000,
        num_steps=1000,
        ramp_mode="continuous_triangular",
        delay_word=4095,
        tx_trig_en=False,
    ):
        """Configure the ADF4159 FMCW chirp generator (bw_hz is full RF sweep bandwidth)."""
        bw_hz = _finite_float(bw_hz, "bw_hz")
        ramp_time_us = _finite_float(ramp_time_us, "ramp_time_us")
        num_steps = _int_value(num_steps, "num_steps")
        delay_word = _int_value(delay_word, "delay_word")
        ramp_mode = str(ramp_mode).strip()

        if bw_hz <= 0:
            raise ValueError("bw_hz must be positive")
        if ramp_time_us <= 0:
            raise ValueError("ramp_time_us must be positive")
        if num_steps < 1:
            raise ValueError("num_steps must be >= 1")
        if not 0 <= delay_word <= 4095:
            raise ValueError("delay_word must be in [0, 4095]")
        if ramp_mode not in _VALID_RAMP_MODES:
            raise ValueError(f"ramp_mode must be one of {sorted(_VALID_RAMP_MODES)}")

        phaser = self._get_phaser()
        dev_range = int(round(bw_hz / 4.0))
        dev_step = max(1, int(round(dev_range / num_steps)))
        phaser.freq_dev_range = dev_range
        phaser.freq_dev_step = dev_step
        phaser.freq_dev_time = int(round(ramp_time_us))
        phaser.delay_word = delay_word
        phaser.delay_clk = "PFD"
        phaser.delay_start_en = 0
        phaser.ramp_delay_en = 0
        phaser.trig_delay_en = 0
        phaser.sing_ful_tri = 0
        phaser.tx_trig_en = int(bool(tx_trig_en))
        phaser.ramp_mode = ramp_mode
        phaser.enable = 0

        return {
            "bw_hz": bw_hz,
            "freq_dev_range": getattr(phaser, "freq_dev_range", dev_range),
            "freq_dev_step": getattr(phaser, "freq_dev_step", dev_step),
            "freq_dev_time_us": getattr(phaser, "freq_dev_time", int(round(ramp_time_us))),
            "ramp_mode": getattr(phaser, "ramp_mode", ramp_mode),
            "delay_word": delay_word,
            "tx_trig_en": bool(tx_trig_en),
        }
