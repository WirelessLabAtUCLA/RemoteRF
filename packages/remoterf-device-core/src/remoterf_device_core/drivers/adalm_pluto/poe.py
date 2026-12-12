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

"""PoE-powered ADALM-Pluto: power comes from a MikroTik RouterOS switch port.

A PoE Pluto stays off until something needs it. PoePluto stands in for the
adi.Pluto handle, so whatever a schema method touches powers the Pluto up and
connects first; power_down() cuts its switch port.
"""

import os
from pathlib import Path
import socket
import struct
import threading
import time

from remoterf_device_core.utils.config import get_remoterf_root
from remoterf_device_core.utils.ansi_codes import Sty, printf

IIOD_PORT = 30431
BOOT_TIMEOUT_S = 45
LINK_CHECK_S = 30  # no IIOD by then: ask the switch whether the port even has a link
OFF_S = 3  # long enough for the Pluto to lose power before it is switched back on
# Reservations starting together (the top of an hour) power every Pluto at
# once: keep the switch's API logins to a few at a time.
_SWITCH_SESSIONS = threading.BoundedSemaphore(4)
# Process-wide per-(switch, port) monotonic timestamp of the last confirmed
# power-off so every subsequent power-on honours OFF_S even across PoePluto
# instances (e.g. sidecar safe-park followed immediately by a new holder).
_LAST_POWER_OFF_LOCK = threading.Lock()
_LAST_POWER_OFF: dict[tuple[str, str], float] = {}


def _port_key(switch, port) -> tuple[str, str]:
    return (str(switch).strip(), str(port).strip())


def _record_power_off(switch, port) -> None:
    now = time.monotonic()
    with _LAST_POWER_OFF_LOCK:
        _LAST_POWER_OFF[_port_key(switch, port)] = now


def _wait_off_dwell(switch, port) -> None:
    key = _port_key(switch, port)
    while True:
        with _LAST_POWER_OFF_LOCK:
            off_at = _LAST_POWER_OFF.get(key)
        if off_at is None:
            return
        elapsed = time.monotonic() - off_at
        remaining = OFF_S if elapsed < 0 else (OFF_S - elapsed)
        if remaining > 0:
            time.sleep(remaining)
        with _LAST_POWER_OFF_LOCK:
            if _LAST_POWER_OFF.get(key) == off_at:
                _LAST_POWER_OFF.pop(key, None)
                return


class RouterOS:
    """Minimal RouterOS API client (TCP 8728, RouterOS >= 6.43 plaintext login)."""

    def __init__(self, host, user, password, timeout=5):
        self.sock = socket.create_connection((host, 8728), timeout=timeout)
        self.cmd("/login", f"=name={user}", f"=password={password}")

    def close(self):
        self.sock.close()

    def _recv(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.sock.recv(n - len(buf))
            if not chunk:
                raise ConnectionError("RouterOS API closed the connection")
            buf += chunk
        return buf

    def _read_len(self):
        b = self._recv(1)[0]
        if b < 0x80: return b
        if b < 0xC0: return ((b & 0x3F) << 8) | self._recv(1)[0]
        if b < 0xE0: return ((b & 0x1F) << 16) | struct.unpack(">H", self._recv(2))[0]
        return ((b & 0x0F) << 24) | struct.unpack(">I", b"\0" + self._recv(3))[0]

    @staticmethod
    def _word(word):
        data = word.encode()
        n = len(data)
        if n < 0x80: head = bytes([n])
        elif n < 0x4000: head = struct.pack(">H", n | 0x8000)
        elif n < 0x200000: head = struct.pack(">I", n | 0xC00000)[1:]
        else: head = struct.pack(">I", n | 0xE0000000)
        return head + data

    def cmd(self, *words):
        self.sock.sendall(b"".join(self._word(w) for w in words) + b"\0")
        replies = []
        while True:
            sentence = []
            while n := self._read_len():
                sentence.append(self._recv(n).decode())
            replies.append(sentence)
            if sentence and sentence[0] in ("!done", "!trap", "!fatal"):
                if sentence[0] != "!done":
                    raise RuntimeError(" ".join(sentence))
                return replies


def set_poe(*, switch, user, password, port, on, timeout=None):
    if on:
        _wait_off_dwell(switch, port)
    if timeout is None:
        _SWITCH_SESSIONS.acquire()
        ros_timeout = 5
    else:
        if not (timeout > 0) or not _SWITCH_SESSIONS.acquire(timeout=timeout):
            raise TimeoutError(f"timed out waiting for switch session for {port}")
        ros_timeout = timeout
    try:
        ros = RouterOS(switch, user, password, timeout=ros_timeout)
        try:
            ros.cmd("/interface/ethernet/poe/set", f"=.id={port}", f"=poe-out={'auto-on' if on else 'off'}")
        finally:
            ros.close()
    finally:
        _SWITCH_SESSIONS.release()
    if not on:
        _record_power_off(switch, port)


def port_running(*, switch, user, password, port):
    """Whether the switch port has an Ethernet link (RouterOS 'running')."""
    with _SWITCH_SESSIONS:
        ros = RouterOS(switch, user, password)
        try:
            replies = ros.cmd("/interface/ethernet/print", f"?name={port}", "=.proplist=name,running")
        finally:
            ros.close()
    for sentence in replies:
        if sentence[0] == "!re":
            return "=running=true" in sentence
    raise RuntimeError(f"switch has no interface {port}")


def _iiod_up(ip):
    try:
        socket.create_connection((ip, IIOD_PORT), timeout=1).close()
        return True
    except OSError:
        return False


class PoePluto:
    """Stands in for adi.Pluto on a PoE Pluto, powering it only while it is used."""

    def __init__(self, *, ip, port, serial="", switch="192.168.88.1", user="admin", password=""):
        # Bypass __setattr__, which forwards to the (powered) Pluto.
        vars(self).update(
            uri=f"ip:{ip}",
            _ip=ip,
            _port=port,
            _serial=str(serial or "").strip(),
            _switch={"switch": switch, "user": user, "password": password},
            _pluto=None,
            _powered=False,
            _power_off_failed=False,
            _power_epoch=0,
            fault=None,  # message of the last failed boot; None once a boot succeeds
            _lock=threading.RLock(),
        )

    def __repr__(self):
        on = self._pluto is not None or vars(self).get("_powered", False)
        return f"<PoE Pluto {self.uri} on {self._port}, {'on' if on else 'off'}>"

    def _poe(self, on, *, deadline=None):
        if on:
            _wait_off_dwell(self._switch["switch"], self._port)
        # The switch API occasionally times out; a lost power-off leaves the Pluto on.
        for attempt in range(3):
            kwargs = dict(port=self._port, on=on, **self._switch)
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    if not on:
                        vars(self)["_power_off_failed"] = True
                    raise TimeoutError(f"PoE {'on' if on else 'off'} timed out on {self._port}")
                kwargs["timeout"] = min(5.0, remaining)
            try:
                res = set_poe(**kwargs)
                vars(self)["_powered"] = bool(on)
                if not on:
                    _record_power_off(self._switch["switch"], self._port)
                    vars(self)["_power_epoch"] = vars(self).get("_power_epoch", 0) + 1
                return res
            except OSError:
                if attempt == 2:
                    if not on:
                        vars(self)["_power_off_failed"] = True
                    raise
                if deadline is not None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        if not on:
                            vars(self)["_power_off_failed"] = True
                        raise
                    time.sleep(min(2.0, remaining * 0.25))
                else:
                    time.sleep(2)
            except Exception:
                if not on:
                    vars(self)["_power_off_failed"] = True
                raise

    @property
    def power_state(self):
        if self.fault:
            return "fault"
        return "on" if (self._pluto is not None or vars(self).get("_powered", False)) else "standby"

    def power_up(self):
        with self._lock:
            if self._pluto is not None:
                return
            try:
                if vars(self).get("_power_off_failed"):
                    self._poe(False)
                    vars(self)["_power_off_failed"] = False
                self._boot()
            except Exception as e:
                vars(self)["fault"] = str(e)
                printf(f"{time.strftime('%H:%M:%S')} {e}", Sty.GRAY)
                raise
            vars(self)["fault"] = None

    def _boot(self):
        self._poe(True)
        pluto = None
        try:
            started = time.monotonic()
            link_checked = False
            while not _iiod_up(self._ip):
                waited = time.monotonic() - started
                if waited > BOOT_TIMEOUT_S:
                    raise RuntimeError(f"PoE Pluto {self.uri} did not boot within {BOOT_TIMEOUT_S} s on {self._port}")
                if waited > LINK_CHECK_S and not link_checked:
                    link_checked = True
                    try:
                        running = port_running(port=self._port, **self._switch)
                    except Exception:
                        running = True  # switch unreachable: keep waiting for IIOD
                    if not running:
                        raise RuntimeError(
                            f"Pluto {self.uri}: PoE on {self._port} but no Ethernet link after {LINK_CHECK_S} s (cable/port/board fault)"
                        )
                time.sleep(1)
            import adi

            pluto = adi.Pluto(self.uri)
            found = str(pluto._ctx.attrs.get("hw_serial", "")).strip()
            if self._serial and found.lower() != self._serial.lower():
                raise RuntimeError(f"{self.uri} on {self._port} is Pluto {found}, expected {self._serial}")
            vars(self)["_pluto"] = pluto
        except BaseException:
            # Drop any partially opened context and cut PoE so a failed boot
            # or adi.Pluto() error never leaks a powered radio.
            pluto = None
            try:
                self._poe(False)
            except Exception as off_err:
                vars(self)["_power_off_failed"] = True
                vars(self)["fault"] = f"PoE power-off failed on {self._port}: {off_err}"
            raise

    def release_context(self):
        """Drop the lab's libiio context without cutting PoE power.

        Leaves PoE power bookkeeping intact so the sidecar can take over the
        powered radio and a subsequent power_down() still cuts the switch port.
        """
        with self._lock:
            pluto = vars(self).get("_pluto")
            if pluto is not None:
                vars(self)["_powered"] = True
                vars(self)["_pluto"] = None
                del pluto

    def power_down(self, *, deadline=None):
        """Cut power. The Pluto boots with default settings: sample rate, LOs,
        gains and rx_buffer_size are all reset by the next power_up()."""
        with self._lock:
            # Drop the handle while the Pluto can still answer its buffer teardown.
            vars(self)["_pluto"] = None
            try:
                self._poe(False, deadline=deadline)
            except Exception as e:
                # The port may still be powered: report a fault, not standby.
                vars(self)["_power_off_failed"] = True
                vars(self)["fault"] = f"PoE power-off failed on {self._port}: {e}"
                raise
            if vars(self).get("_power_off_failed"):
                vars(self)["_power_off_failed"] = False
                vars(self)["fault"] = None

    def power_cycle(self):
        with self._lock:
            self.power_down()
            self.power_up()

    # The server closes device handles on shutdown: leave the Pluto off.
    close = power_down

    def __getattr__(self, name):
        if name.startswith("__") or "_lock" not in vars(self):
            raise AttributeError(name)
        self.power_up()
        return getattr(self._pluto, name)

    def __setattr__(self, name, value):
        self.power_up()
        setattr(self._pluto, name, value)


def is_poe(init):
    return str(init.get("poe", init.get("POE", ""))).strip().lower() in ("true", "yes", "1")


def _poe_password_roots(root: Path) -> tuple[Path, Path]:
    """Return (base_root, host_root) in one consistent lookup order (base before host)."""
    if root.name == "host":
        return (root.parent, root)
    return (root, root / "host")


def _read_poe_password(config_root=None):
    candidates = []
    if config_root is not None:
        base, host_dir = _poe_password_roots(Path(config_root))
        candidates.extend((base / "poe_switch_password", host_dir / "poe_switch_password"))
    else:
        override = os.environ.get("REMOTERF_CONFIG_DIR")
        if override:
            base, host_dir = _poe_password_roots(Path(override).expanduser())
            candidates.extend((base / "poe_switch_password", host_dir / "poe_switch_password"))
        remoterf_root = get_remoterf_root()
        candidates.append(remoterf_root / "poe_switch_password")
        candidates.append(remoterf_root / "host" / "poe_switch_password")
    seen = set()
    for pw_file in candidates:
        if pw_file in seen:
            continue
        seen.add(pw_file)
        if pw_file.is_file():
            return pw_file.read_text().strip()
    return ""


def make_poe_pluto(init, *, config_root=None):
    """Construct a PoePluto from an init mapping without touching the switch."""
    ip = str(init.get("ip") or "").strip()
    port = str(init.get("poe_port") or "").strip()
    if not ip or not port:
        raise ValueError("a PoE Pluto needs init.ip and init.poe_port")
    return PoePluto(
        ip=ip,
        port=port,
        serial=init.get("serial", ""),
        switch=str(init.get("poe_switch") or "192.168.88.1"),
        user=str(init.get("poe_user") or "admin"),
        password=_read_poe_password(config_root),
    )


def power_down_pluto_init(init, *, config_root=None, timeout=None):
    """Cut PoE power for a Pluto init block, raising on any power-off failure."""
    port = str(init.get("poe_port") or "").strip()
    if not port:
        raise ValueError("a PoE Pluto needs init.poe_port")
    ip = str(init.get("ip") or "").strip()
    pluto = PoePluto(
        ip=ip,
        port=port,
        serial=init.get("serial", ""),
        switch=str(init.get("poe_switch") or "192.168.88.1"),
        user=str(init.get("poe_user") or "admin"),
        password=_read_poe_password(config_root),
    )
    deadline = (time.monotonic() + timeout) if timeout is not None else None
    pluto.power_down(deadline=deadline)
    if vars(pluto).get("_power_off_failed"):
        raise RuntimeError(f"PoE power-off failed on {pluto._port}")
    return pluto


def poe_pluto_from_init(init):
    """A PoE Pluto from a devices.yml ``init:`` block, switched off (its default state).

    init: serial, poe: true, ip (the Pluto's static ipaddr_eth), poe_port (switch
    port, e.g. ether5), optional poe_switch (192.168.88.1) and poe_user (admin).
    The switch password is read from <config root>/poe_switch_password.
    """
    pluto = make_poe_pluto(init)
    try:
        pluto.power_down()
    except Exception as e:
        print(f"Warning: could not switch PoE Pluto {pluto.uri} off on {pluto._port}: {e}")
    return pluto
