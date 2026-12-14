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

# src/remoteRF_server/server/device_manager.py

from __future__ import annotations

import importlib
import importlib.util
import inspect
import logging
import math
import os
import re
import secrets
import shutil
import sys
import hashlib
import time
import yaml
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Dict, Tuple, Optional, Any, List, Iterator
from contextlib import contextmanager

from remoterf_federation_core import is_device_handle

from ..common.utils import validate_token, get_remoterf_root, get_drivers_dir, device_name_key, handle_fold, handle_compact
from ..common.idl.schema import (OVERRIDE_PREFIX, get_driver_class, last_load_results, load_builtin_drivers,
                                 load_drivers, override_stale)
from ..host import host_tunnel_server as hts

logger = logging.getLogger(__name__)

from remoterf_device_core.hardware_access import AccessTable
from remoterf_device_core.idl.tags import GRANT_ALL_TAG, clean_blocked_tags, clean_granted_tags
hardware_access = AccessTable()

_state_lock = threading.RLock()
_reservation_end_callbacks: list = []
_host_reservation_lock = threading.RLock()
# token -> (gid, salt, hsh): see reservation_bridge_token()
_bridge_tokens: Dict[str, Tuple[int, str, str]] = {}

@dataclass(frozen=True)
class VirtualDevice:
    gid: int
    host_id: str
    device_id: str  
    label: str = ""
    serial: str = ""
    kind: str = ""
    reservation_tag: str = ""
    blocked_tags: Tuple[str, ...] = ()
    granted_tags: Tuple[str, ...] = ()
    is_master: bool = False

    def __repr__(self) -> str:
        return f"<VirtualDevice gid={self.gid} host={self.host_id} device_id={self.device_id}>"

def reservation_tag(salt: str, hsh: str) -> str:
    return hashlib.sha256(f"{salt}:{hsh}".encode()).hexdigest()[:16] if salt and hsh else ""


def resync_host_reservations(host_id: str) -> None:
    """Restore holder state on a new tunnel without preparing the radios again."""
    with _host_reservation_lock:
        with _state_lock:
            held = [
                (
                    st.dev,
                    reservation_tag(st.salt, st.hsh),
                    st.lockout_bypass,
                    st.blocked_tags,
                    st.granted_tags,
                )
                for st in _devices.values()
                if st.origin == "host"
                and isinstance(st.dev, VirtualDevice)
                and st.dev.host_id == host_id
                and st.salt
                and st.hsh
            ]
        for device, tag, bypass, blocked_tags, granted_tags in held:
            _start_host_reservation(
                device,
                bypass=bypass,
                blocked_tags=blocked_tags,
                granted_tags=granted_tags,
                tag=tag,
                resync=True,
            )


def is_virtual(dev: object) -> bool:
    return isinstance(dev, VirtualDevice)

@dataclass
class _DeviceState:
    dev: object | None
    origin: str            # "local" or "host"
    online: bool           # for host devices; for local can mirror (dev is not None)
    salt: str
    hsh: str
    name: str
    ident: str
    dtype: str
    io_lock: threading.RLock = field(default_factory=threading.RLock)
    # The last reservation ended; see _reset_locked().
    reset_pending: bool = False
    lockout_bypass: bool = False
    blocked_tags: Tuple[str, ...] = ()
    granted_tags: Tuple[str, ...] = ()
    # _name_handle(name); _handle_owners() decides who keeps a duplicate.
    handle: str = ""

# gid -> state
_devices: Dict[int, _DeviceState] = {}

def _name_handle(name: str) -> str:
    """A device's handle: its name as typed (device_name_key), or "" when that is not addressable."""
    key = device_name_key(name)
    return key if is_device_handle(key) else ""

def _is_connected(st: _DeviceState) -> bool:
    if st.origin == "local":
        # Drivers that survive an unplug (e.g. GPS reconnect loop) expose device.connected.
        # Read __dict__ directly: PoePluto's __getattr__ would power the board on.
        dev = getattr(st.dev, "device", None)
        return st.dev is not None and getattr(dev, "__dict__", {}).get("connected", True) is not False
    # host
    return bool(st.online)

def _poe_fault(st: _DeviceState):
    """Last boot failure of a local PoE Pluto (None otherwise; see drivers/adalm_pluto/poe.py)."""
    return getattr(getattr(st.dev, "device", None), "fault", None)

# Host device pulling/grabbing

def _get_host_registry():
    return hts.get_tunnel_registry()

_host_sync_lock = threading.RLock()
_host_sync_last_ms = 0
_HOST_SYNC_TTL_MS = 500  # tune later
_host_forget_gen = 0  # bumped by forget_host_devices so an in-flight sync cannot re-add them

def _sync_host_devices(*, force: bool = False) -> None:
    global _host_sync_last_ms

    now_ms = int(time.time() * 1000)
    with _host_sync_lock:
        if not force and (now_ms - _host_sync_last_ms) < _HOST_SYNC_TTL_MS:
            return
        _host_sync_last_ms = now_ms

    reg = _get_host_registry()
    if reg is None:
        return

    # Do registry calls without holding _state_lock
    gen = _host_forget_gen
    snap = reg.device_directory_cached(ttl_ms=0)  # device_id -> (host_id, info_obj, is_active)

    updates: Dict[int, Dict[str, object]] = {}
    for device_id, (host_id, info_obj, is_active) in snap.items():
        # You said device_id is assumed to be the GID
        try:
            gid = int(str(device_id))
        except Exception:
            continue

        label = str(getattr(info_obj, "label", "") or "").strip()
        serial = str(getattr(info_obj, "serial", "") or "").strip()
        kind = str(getattr(info_obj, "kind", "") or "").strip()

        updates[gid] = {
            "host_id": str(host_id),
            "device_id": str(device_id),
            "label": label,
            "serial": serial,
            "kind": kind,
            "online": bool(is_active),
        }

    with _state_lock:
        if gen != _host_forget_gen:  # snapshot may predate a forget; the next sync redoes it
            return
        # Upsert / refresh host entries
        for gid, u in updates.items():
            prev = _devices.get(int(gid))

            # Collision policy: do not overwrite local devices
            if prev is not None and prev.origin == "local":
                # collision shouldn't happen; keep local stable
                continue

            salt = prev.salt if prev else ""
            hsh = prev.hsh if prev else ""
            lock = prev.io_lock if prev else threading.RLock()

            label = str(u["label"] or "")
            serial = str(u["serial"] or "")
            kind = str(u["kind"] or "")
            host_id = str(u["host_id"] or "")
            device_id = str(u["device_id"] or "")

            name = label or (prev.name if prev else f"host-device-{gid}")
            dtype = (kind or (prev.dtype if prev else "")).strip().lower()
            ident = serial or (prev.ident if prev else device_id)

            _devices[int(gid)] = _DeviceState(
                dev=VirtualDevice(
                    gid=int(gid),
                    host_id=host_id,
                    device_id=device_id,
                    label=label,
                    serial=serial,
                    kind=kind,
                ),
                origin="host",
                online=bool(u["online"]),
                salt=salt,
                hsh=hsh,
                name=name,
                ident=ident,
                dtype=dtype,
                io_lock=lock,
                lockout_bypass=prev.lockout_bypass if prev else False,
                blocked_tags=prev.blocked_tags if prev else (),
                granted_tags=prev.granted_tags if prev else (),
                handle=_name_handle(name),
            )

            # Keep legacy maps coherent for host devices too (best-effort)
            devices_info[int(gid)] = name
            if ident:
                device_serialization[int(gid)] = ident

        # Mark host entries not present in current snap as offline (but keep proxy + auth);
        # a device no longer announced claims no handle.
        present = set(updates.keys())
        for gid, st in _devices.items():
            if st.origin == "host" and gid not in present:
                st.online = False
                st.handle = ""

def forget_host_devices(device_ids) -> None:
    """Drop a forgotten Host's devices; local radios with the same id are left alone."""
    global _host_forget_gen
    with _state_lock:
        _host_forget_gen += 1
        for gid in map(int, device_ids):
            st = _devices.get(gid)
            if st is not None and st.origin == "host":
                del _devices[gid]
                devices_info.pop(gid, None)
                device_serialization.pop(gid, None)

def _local_devices_str_snapshot(power_state: bool = True) -> Dict[int, str]:
    out: Dict[int, str] = {}
    with _state_lock:
        for gid, st in _devices.items():
            if st.origin != "local":
                continue

            name = (st.name or f"device-{gid}").strip()

            status = "online" if _is_connected(st) else "offline"
            fault = _poe_fault(st)
            power = getattr(getattr(st.dev, "device", None), "power_state", None)
            diag_note = _diag_note_locked(gid)
            if diag_note:
                status = f"offline: {diag_note}"
            elif fault:
                status = f"offline: {fault}"
            elif power and power_state:
                status = f"{status}, {power}"
            if st.salt or st.hsh:
                status = f"{status}, reserved"

            out[int(gid)] = f"{name} ({status})"
    return out

def _host_devices_str_snapshot() -> Dict[int, str]:
    _sync_host_devices()  # ensure host devices are up-to-date before snapshot
    reg = _get_host_registry()
    if reg is None:
        return {}

    snap = reg.device_directory_cached(ttl_ms=0)  # device_id -> (host_id, info_obj, is_active)

    try:
        status_map = reg.list_devices()  # device_id -> DeviceStatus
    except Exception:
        status_map = {}

    now_ms = int(time.time() * 1000)

    out: Dict[int, str] = {}
    for device_id, (host_id, info_obj, is_active) in snap.items():
        # Prefer numeric device_id (old world), otherwise fall back to local_id (compat/UI key).
        try:
            gid = int(str(device_id))
        except Exception:
            try:
                gid = int(getattr(info_obj, "local_id", 0) or 0)
            except Exception:
                continue
            if gid <= 0:
                continue

        local_id = int(getattr(info_obj, "local_id", 0) or 0)
        label = str(getattr(info_obj, "label", "") or "").strip()
        serial = str(getattr(info_obj, "serial", "") or "").strip()
        kind = str(getattr(info_obj, "kind", "") or "").strip()

        status = "online" if bool(is_active) else "offline"
        name = label or f"host-device-{gid}"

        last_seen = ""
        ds = status_map.get(str(device_id))
        if ds is not None:
            try:
                ls = int(getattr(ds, "last_seen_ms", 0) or 0)
                if ls > 0:
                    age_s = max(0, (now_ms - ls) // 1000)
                    last_seen = f", seen={age_s}s ago"
            except Exception:
                pass

        out[gid] = (
            f"{name} "
            f"({status})"
        )

    return out

# Config paths (server-side)

def _cfg_dir() -> Path:
    return Path(os.getenv("REMOTERF_CONFIG_DIR", get_remoterf_root()))

def _super_token_path() -> Path:
    path = _cfg_dir() / "super_token.txt"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)
    return path

def _get_master_token() -> str:
    """Read the configured super token; blank file means the override is disabled."""
    path = _super_token_path()
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError as e:
        print(f"Warning: could not read super token file {path}: {e}")
        return ""

def _devices_yaml_path() -> Path:
    cfg_dir = _cfg_dir()
    p1 = cfg_dir / "devices.yml"
    if p1.exists():
        return p1
    p2 = cfg_dir / "devices.yaml"
    if p2.exists():
        return p2
    try:
        cfg_dir.mkdir(parents=True, exist_ok=True)
        p1.touch(exist_ok=True)
    except OSError as e:
        print(f"Warning: could not create empty devices config {p1}: {e}")
    return p1

def _load_device_records() -> Dict[int, Dict[str, str]]:
    path = _devices_yaml_path()
    if not path.exists():
        return {}

    try:
        with path.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    except Exception as e:
        print(f"Error reading YAML config {path}: {e}")
        return {}

    devices = data.get("devices") or []
    if not isinstance(devices, list):
        print(f"Invalid YAML config {path}: 'devices' must be a list")
        return {}

    recs: Dict[int, Dict[str, str]] = {}

    for item in devices:
        if not isinstance(item, dict):
            continue

        try:
            gid = int(item["device_id"])
        except Exception:
            print(f"Skipping device entry with invalid/missing device_id: {item}")
            continue

        dtype = str(item.get("device_type") or "").strip().lower()
        if not dtype:
            print(f"Skipping device gid={gid}: missing device_type")
            continue

        name = str(item.get("name") or f"device-{gid}").strip()
        init = item.get("init") or {}
        if not isinstance(init, dict):
            init = {}

        serial = str(init.get("serial") or "").strip()
        address = str(init.get("addr") or "").strip()
        device_args = str(init.get("args") or "").strip()
        device_index = (
            str(init.get("device_index")).strip()
            if "device_index" in init
            else ""
        )

        recs[gid] = {
            "TYPE": dtype,
            "NAME": name,
            "IDENT": address or serial or device_args or device_index,
            "INIT": init,
        }

    return recs

def _connect_from_record(rec: Dict[str, Any], *, connect: bool = True):
    """Returns (schema_instance_or_None, ident, dtype); connect=False opens nothing."""
    dtype = (rec.get("TYPE") or "").strip().lower()
    # Older serverrf builds serialized the --pluto shorthand as "pluto",
    # while the packaged schema has always registered as "adalm_pluto".
    # Keep those inventories usable while all new writes use the canonical type.
    if dtype == "pluto":
        dtype = "adalm_pluto"
    # The built-in Wi-Fi driver's original public type was "wifi_dongle".
    # Keep existing inventories usable while all new schemas use "wifi".
    if dtype == "wifi_dongle":
        dtype = "wifi"
    ident = (rec.get("IDENT") or "").strip()
    init_kwargs = rec.get("INIT") or {}
    if not connect:
        return (None, ident, dtype)

    try:
        schema_cls = get_driver_class(dtype)
    except KeyError:
        print(f"No driver registered for device_type={dtype!r} — skipping")
        return (None, ident, dtype)

    pluto = any(cls.__name__ == "PlutoSchema" for cls in schema_cls.__mro__)
    freq_driver = (
        any(cls.__name__ in ("HackRFSchema", "UsrpSchema") for cls in schema_cls.__mro__)
        and not any(cls.__name__ == "UsrpPhaserSchema" for cls in schema_cls.__mro__)
        and bool(getattr(schema_cls, "supports_freq_limits", True))
    )
    cfg = None
    try:
        from remoterf_device_core.drivers.adalm_pluto.lockout_keys import LOCKOUT_KEYS
        from remoterf_device_core.freq_ranges import (
            FREQ_RANGE_KEYS,
            NON_PLUTO_LOCKOUT_KEYS,
            parse_freq_limits,
        )
        try:
            from remoterf_device_core.drivers.adalm_pluto.pluto_schema import parse_lockouts
        except Exception:  # no libiio: fine unless this device needs the parser
            if pluto:
                raise
            parse_lockouts = None
        pluto_only_keys = LOCKOUT_KEYS - NON_PLUTO_LOCKOUT_KEYS
        if not pluto:
            has_pluto_only = any(isinstance(key, str) and key.lower() in pluto_only_keys for key in init_kwargs)
            has_freq_keys = any(isinstance(key, str) and key.lower() in NON_PLUTO_LOCKOUT_KEYS for key in init_kwargs)
            if has_pluto_only:
                raise ValueError("lockout keys require a Pluto-derived driver")
            if has_freq_keys and not freq_driver:
                raise ValueError("frequency limit keys require a supported SDR driver (adalm_pluto, hackrf, usrp)")
        if pluto:
            cfg = parse_lockouts(init_kwargs)
            if cfg is not None:
                if (
                    getattr(getattr(schema_cls, "dispatch", None), "__qualname__", "") != "PlutoSchema.dispatch"
                    or not callable(getattr(schema_cls, "configure_lockouts", None))
                ):
                    raise ValueError("the serving driver has no lockout guard")
                if (
                    any(isinstance(key, str) and key.lower() in FREQ_RANGE_KEYS for key in init_kwargs)
                    and not callable(getattr(schema_cls, "_freq_limits_for", None))
                ):
                    raise ValueError("the serving driver does not support frequency allow/deny range lockouts")
        elif freq_driver:
            cfg = parse_freq_limits(init_kwargs)
            if cfg is not None and not callable(getattr(schema_cls, "configure_lockouts", None)):
                raise ValueError("the serving driver has no frequency-limit guard")
    except Exception as exc:
        try:
            serving_file = inspect.getfile(schema_cls)
        except TypeError:
            serving_file = schema_cls.__module__
        message = f"lockouts invalid on {rec.get('NAME') or dtype}: {exc}; device left offline (serving file: {serving_file})"
        logger.warning(message)
        return (None, ident, dtype)

    if bool(getattr(schema_cls, "session_scoped", False)):
        try:
            schema = schema_cls()
            schema.bind_inventory(init_kwargs)
            if cfg is not None or callable(getattr(schema, "configure_lockouts", None)):
                schema.configure_lockouts(cfg)
                if cfg is not None:
                    logger.info("lockouts active: %s", rec.get("NAME") or dtype)
            return (schema, ident, dtype)
        except Exception as e:
            print(f"inventory binding failed for {dtype}: {e}")
            return (None, ident, dtype)

    try:
        raw_dev = schema_cls.make_device(**init_kwargs)
    except Exception as e:
        print(f"make_device() failed for {dtype}: {e}")
        return (None, ident, dtype)

    if raw_dev is None:
        return (None, ident, dtype)

    schema = schema_cls()
    if pluto and callable(getattr(schema, "bind_inventory", None)):
        schema.bind_inventory(init_kwargs)
    schema.bind(raw_dev)
    if cfg is not None or (pluto and callable(getattr(schema, "configure_lockouts", None))):
        try:
            schema.configure_lockouts(cfg)
        except Exception as exc:
            try:
                serving_file = inspect.getfile(schema_cls)
            except TypeError:
                serving_file = schema_cls.__module__
            logger.warning("lockouts invalid on %s: %s; device left offline (serving file: %s)", rec.get("NAME") or dtype, exc, serving_file)
            return (None, ident, dtype)
        if cfg is not None:
            logger.info("lockouts active: %s", rec.get("NAME") or dtype)
    return (schema, ident, dtype)

# Thread-safe runtime state

# legacy maps (kept for your existing server calls/UI)
devices_info: Dict[int, str] = {}
device_serialization: Dict[int, str] = {}

def _init_from_env() -> None:
    """devices.yml records, every local device offline: importing this module
    must not open hardware another process (the server) may be using. The
    server opens them with reload_devices() at startup (start_server_runtime)."""
    records = _load_device_records()

    tmp_devices: Dict[int, _DeviceState] = {}
    tmp_info: Dict[int, str] = {}
    tmp_ser: Dict[int, str] = {}

    # Build + connect (do the expensive work without holding the global lock)
    for gid, rec in sorted(records.items()):
        name = (rec.get("NAME") or f"device-{gid}").strip()
        ident = (rec.get("IDENT") or "").strip()
        dtype = (rec.get("TYPE") or "").strip().lower()

        dev, ident2, dtype2 = _connect_from_record(rec, connect=False)

        tmp_info[int(gid)] = name
        if ident:
            tmp_ser[int(gid)] = ident

        tmp_devices[int(gid)] = _DeviceState(
            dev=dev,
            origin="local",
            online=(dev is not None),
            salt="",
            hsh="",
            name=name,
            ident=ident2,
            dtype=dtype2 or dtype,
            io_lock=threading.RLock(),
            handle=_name_handle(name),
        )

    # Swap atomically
    with _state_lock:
        _devices.clear()
        _devices.update(tmp_devices)

        devices_info.clear()
        devices_info.update(tmp_info)

        device_serialization.clear()
        device_serialization.update(tmp_ser)


# Load built-in drivers, then any user-supplied drivers from the config dir.
# Importing the module triggers @idl_register, which adds the class to the registry.
def _packaged_driver_schema_path(filename: str) -> Path:
    import remoterf_device_core.drivers as core_drivers

    drivers_root = Path(core_drivers.__file__).resolve().parent
    direct = drivers_root / filename
    if direct.exists():
        return direct
    for candidate in sorted(drivers_root.glob(f"*/{filename}")):
        if candidate.exists():
            return candidate
    server_drivers_root = Path(__file__).resolve().parents[1] / "drivers"
    direct = server_drivers_root / filename
    if direct.exists():
        return direct
    for candidate in sorted(server_drivers_root.glob(f"*/{filename}")):
        if candidate.exists():
            return candidate
    return drivers_root / "adalm_pluto" / filename

def _driver_registers_type(path: Path, device_type: str) -> bool:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    pattern = rf"(?:idl_register|register_driver)\(\s*['\"]{re.escape(device_type)}['\"]\s*\)"
    return re.search(pattern, text) is not None

def _driver_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _driver_normalized_sha256(path: Path) -> str:
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _managed_driver_marker(target: Path) -> Path:
    return target.with_name(f".{target.name}.remoterf-managed")


def _refresh_managed_driver(
    target: Path,
    source: Path,
    *,
    legacy_hashes: tuple[str, ...] = (),
) -> bool:
    """Refresh an unmodified RemoteRF-managed schema and preserve user edits."""
    marker = _managed_driver_marker(target)
    try:
        target_hash = _driver_sha256(target)
        marker_hash = marker.read_text(encoding="utf-8").strip() if marker.exists() else ""
    except OSError:
        return False

    try:
        normalized_hash = _driver_normalized_sha256(target)
    except OSError:
        normalized_hash = ""
    if (
        target_hash != marker_hash
        and normalized_hash != marker_hash
        and target_hash not in legacy_hashes
    ):
        return False

    try:
        source_hash = _driver_sha256(source)
        if target_hash != source_hash:
            shutil.copy2(source, target)
        marker.write_text(source_hash + "\n", encoding="utf-8")
    except OSError:
        return False
    return True


def _remove_managed_driver(target: Path) -> bool:
    """Remove a schema only when its managed marker still matches its contents."""
    marker = _managed_driver_marker(target)
    if not target.is_file() or not marker.is_file():
        return False
    try:
        marker_hash = marker.read_text(encoding="utf-8").strip()
        target_hash = _driver_sha256(target)
        normalized_hash = _driver_normalized_sha256(target)
    except OSError:
        return False
    if marker_hash not in (target_hash, normalized_hash):
        return False
    try:
        target.unlink()
        marker.unlink()
    except OSError:
        return False
    return True


def _seed_default_driver(
    filename: str,
    *device_types: str,
    legacy_hashes: tuple[str, ...] = (),
) -> None:
    drivers_dir = get_drivers_dir()
    target = drivers_dir / filename
    source = _packaged_driver_schema_path(filename)
    if target.exists() or target.is_symlink():
        if target.is_file() and source.exists():
            _refresh_managed_driver(
                target,
                source,
                legacy_hashes=legacy_hashes,
            )
        return

    try:
        drivers_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        print(f"Warning: could not create drivers directory {drivers_dir}: {e}")
        return

    for driver_file in drivers_dir.glob("*.py"):
        if driver_file.name.startswith("_"):
            continue
        if any(_driver_registers_type(driver_file, device_type) for device_type in device_types):
            return

    if not source.exists():
        print(f"Warning: default driver schema source is missing: {source}")
        return

    try:
        shutil.copy2(source, target)
        _managed_driver_marker(target).write_text(
            _driver_sha256(source) + "\n",
            encoding="utf-8",
        )
        # Routine first-run bookkeeping: present, but it should not compete
        # with the operator's own prompts on a first start.
        from ..common.utils.ansi_codes import Sty, printf

        printf(f"Created default driver config at {target}", Sty.GRAY)
    except OSError as e:
        print(f"Warning: could not create default driver config {target}: {e}")

_LEGACY_PLUTO_SCHEMA_HASHES = (
    # Built-in 0.0.1 schema shipped before managed-driver markers existed.
    # An exact hash match is safe to upgrade; locally edited copies differ.
    "a3697eeef55827e0db7705685f8fe64b615468dd26057211de8b5805b9ecf583",
)


def _seed_default_pluto_drivers() -> None:
    _seed_default_driver(
        "pluto_schema.py",
        "adalm_pluto",
        legacy_hashes=_LEGACY_PLUTO_SCHEMA_HASHES,
    )
    _seed_default_driver("pluto_mimo_schema.py", "adalm_pluto_mimo")

def _seed_default_usrp_driver() -> None:
    _seed_default_driver(
        "usrp_schema.py",
        "usrp",
        legacy_hashes=(
            # Previously shipped built-in copies. These are safe to refresh;
            # any edited/custom schema has a different digest and is preserved.
            "ec30aaadb1e8edec289de01e4f997aa3c8b59d3fd0a69c5ac94b37b05dac7a65",
            "baf29cd0f22e84891b546c30c963cddb02bc93db0efb50fe32cc743c8600c227",
            "01360d017359d6cb65761b78b5c2bb570b8f2f55e8ab280ba23d6813deddb233",
            "ca32b958759a5f7933e10426a320ca74e7546734524749ea510de83cf5084397",
            "0d185cd24571bae2d5f75d6c28164694918a86b20854b96fe9b77c475ca28ed1",
        ),
    )

def _seed_default_rtl_sdr_driver() -> None:
    _seed_default_driver("rtl_sdr_schema.py", "rtl_sdr")


def _seed_default_hackrf_driver() -> None:
    _seed_default_driver(
        "hackrf_schema.py",
        "hackrf",
        legacy_hashes=(
            # The original downloadable 0.0.3 website plugin. Exact matches
            # are safe to promote to the managed built-in schema.
            "65c4ef33f530fd43ed88aa445f7088e92a6c0eb662007a2a05bc7d2395fde64c",
        ),
    )


def _seed_default_ti_mmwave_driver() -> None:
    _seed_default_driver("ti_mmwave_schema.py", "ti_mmwave")

def _seed_default_usrp_phaser_driver() -> None:
    _seed_default_driver("usrp_phaser_schema.py", "usrp_phaser")


def _seed_default_wifi_driver() -> None:
    drivers_dir = get_drivers_dir()
    legacy = drivers_dir / "wifi_dongle_schema.py"
    if not _remove_managed_driver(legacy) and legacy.is_file():
        print(f"[drivers] Kept {legacy}: not a managed copy. Remove it, or two Wi-Fi drivers register.")
    # No wifi_schema.py copy any more: the built-in serves natively, and an existing copy (managed
    # or not) is left exactly as it is, so it keeps winning over the built-in.


# Only the C library from conda: pip already installed pyadi-iio, and conda's
# pulls a cryptography that breaks the pip-installed pyOpenSSL aioquic needs.
_LIBIIO_FIX = "conda install -c conda-forge libiio  (in the server's conda env; not pyadi-iio, pip already has it)"
_OPTIONAL_NATIVE_TYPES = frozenset({"bluetooth", "gps", "krakensdr", "rfbeam_kmd7", "ti_awr6843"})


def _load_all_drivers() -> None:
    _seed_default_pluto_drivers()
    _seed_default_usrp_driver()
    _seed_default_rtl_sdr_driver()
    _seed_default_hackrf_driver()
    _seed_default_ti_mmwave_driver()
    _seed_default_usrp_phaser_driver()
    _seed_default_wifi_driver()

    # The Pluto drivers need the native libiio behind pylibiio; without it
    # every one of them fails the same way, which is worth one line, not four.
    seen_libiio = False

    def _warn(line: str, error: str) -> None:
        nonlocal seen_libiio
        if "iio" in error:
            if not seen_libiio:
                seen_libiio = True
                print(f"Warning: libiio is not installed, so this server cannot host a Pluto of its own. "
                      f"Plutos shared by other deployments still work for your users. To host one here: {_LIBIIO_FIX}")
            return
        print(line)

    # Built-ins first, the drivers dir after: a file there of the same type registers last and wins.
    builtins = {importlib.util.resolve_name(module, __package__): label for label, module in (
        ("built-in pluto driver", "..common.idl.pluto_schema"),
        ("built-in pluto mimo driver", "..common.idl.pluto_mimo_schema"),
        ("built-in Pluto Phaser driver", "..drivers.pluto_phaser.pluto_phaser_schema"),
        ("built-in usrp driver", "..drivers.usrp.usrp_schema"),
        ("built-in rtl_sdr driver", "..drivers.rtl_sdr.rtl_sdr_schema"),
        ("built-in hackrf driver", "..drivers.hackrf.hackrf_schema"),
        ("built-in TI mmWave driver", "..drivers.ti_mmwave.ti_mmwave_schema"),
        ("built-in USRP Phaser driver", "..drivers.usrp_phaser.usrp_phaser_schema"),
        ("built-in Wi-Fi driver", "..drivers.wifi.wifi_schema"),
        ("built-in Bluetooth driver", "..drivers.bluetooth.bluetooth_schema"),
        ("built-in GPS driver", "..drivers.gps.gps_schema"),
        ("built-in KrakenSDR driver", "..drivers.krakensdr.krakensdr_schema"),
        ("built-in RFbeam K-MD7 driver", "..drivers.rfbeam_kmd7.rfbeam_kmd7_schema"),
        ("built-in TI AWR6843 driver", "..drivers.ti_awr6843.ti_awr6843_schema"),
    )}
    configured = None
    for module, status in load_builtin_drivers(builtins).items():
        if status == "ok":
            continue
        dtype = module.rsplit(".", 1)[1].removesuffix("_schema")
        if dtype in _OPTIONAL_NATIVE_TYPES:
            # Their libraries are optional extras: a line only when devices.yml has one (`schema served` lists all).
            if configured is None:
                configured = {(r.get("TYPE") or "").strip().lower() for r in _load_device_records().values()}
            if dtype not in configured:
                continue
        error = status.removeprefix("error: ")
        _warn(f"Warning: could not load {builtins[module]}: {error}", error)

    for fname, status in load_drivers().items():
        if status != "ok":
            _warn(f"Driver load {fname}: {status}", status)


_load_all_drivers()
_init_from_env()
_super_token_path()

# Legacy reservation helpers (master token parsing)

def parse_mastertoken(token: str, configured_token: Optional[str] = None):
    configured_token = _get_master_token() if configured_token is None else configured_token
    if not token or not configured_token:
        return None
    prefix = re.escape(configured_token)
    pattern = re.compile(rf"^{prefix}[_-](\d+)(?:_force)?$")
    m = pattern.match(token)
    if not m:
        return None
    device_id = int(m.group(1))
    force = token.endswith("_force")
    return (device_id, force)

# Transmitter stubs (legacy)

_transmitter = None

def start_transmitter():
    pass

def terminate_transmitter():
    pass

def get_transmitter_state() -> bool:
    return False

# Legacy API (state-safe)

def get_all_devices() -> Dict[int, Tuple[object, str, str]]:
    _sync_host_devices()

    with _state_lock:
        out: Dict[int, Tuple[object, str, str]] = {}
        for gid, st in _devices.items():
            if _is_connected(st):
                out[gid] = (st.dev, st.salt, st.hsh)  # dev may be VirtualDevice for host
        return out

def get_registered_devices() -> Dict[int, Tuple[object, str, str]]:
    """Devices known to this deployment's inventory (local devices.yml entries
    and host devices known to the tunnel directory), regardless of whether
    they are currently connected.

    This defines reservation ELIGIBILITY: a registered device may be reserved
    for a future interval even while it is offline right now, because live
    connectivity is operational state, not scheduling eligibility. Use
    get_all_devices() instead when live connected state is what matters, e.g.
    granting a client active I/O access to a device.
    """
    _sync_host_devices()

    with _state_lock:
        return {
            gid: (st.dev, st.salt, st.hsh) for gid, st in _devices.items()
        }

def describe_devices(ids) -> list[dict]:
    """Name, type and live state for the given ids (unknown ids are skipped)."""
    _sync_host_devices()
    out = []
    with _state_lock:
        owners = _handle_owners()
        for gid in ids:
            st = _devices.get(int(gid))
            if st is None:
                continue
            out.append({"id": int(gid), "name": (st.name or f"device-{gid}").strip(),
                        "type": st.dtype or "",
                        "online": _is_connected(st) and not _poe_fault(st) and not _diag_note_locked(gid)})
            if st.handle and owners.get(st.handle) == int(gid):
                out[-1]["handle"] = st.handle
    return out


def get_all_devices_str(power_state: bool = True) -> Dict[int, str]:
    """power_state=False: no PoE on/standby, for users' device lists."""
    _sync_host_devices()

    out = _local_devices_str_snapshot(power_state)
    host_out = _host_devices_str_snapshot()

    # merge with collision handling (shouldn't happen; keeps UI stable if it does)
    for gid, s in host_out.items():
        if gid in out:
            alt = -int(gid) - 1
            out[alt] = s + " [gid-collision]"
        else:
            out[gid] = s

    return dict(sorted(out.items(), key=lambda kv: int(kv[0])))

def _is_pluto_state(st: _DeviceState) -> bool:
    if st.origin == "local" and st.dev is not None:
        if callable(getattr(type(st.dev), "active_frequencies", None)):
            return True
        if any(cls.__name__ == "PlutoSchema" for cls in type(st.dev).__mro__):
            return True
    dtype = str(st.dtype or "").strip().lower()
    if "pluto" in dtype:
        return True
    if dtype:
        try:
            cls = get_driver_class(dtype)
        except KeyError:
            return False
        return (
            callable(getattr(cls, "active_frequencies", None))
            or any(base.__name__ == "PlutoSchema" for base in cls.__mro__)
        )
    return False


def _clean_freq_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    if isinstance(value, int) or number.is_integer():
        return int(number)
    return number


def _normalize_freq_report(raw: Any) -> Dict[str, Any]:
    data = raw if isinstance(raw, dict) else {}
    updated = data.get("updated_at")
    if isinstance(updated, bool) or not isinstance(updated, (int, float)) or not math.isfinite(float(updated)):
        updated = None
    else:
        updated = float(updated)
    tx_active = data.get("tx_active")
    return {
        "rx_hz": _clean_freq_number(data.get("rx_hz")),
        "tx_hz": _clean_freq_number(data.get("tx_hz")),
        "tx_active": tx_active if isinstance(tx_active, bool) else None,
        "sample_rate": _clean_freq_number(data.get("sample_rate")),
        "rx_rf_bandwidth": _clean_freq_number(data.get("rx_rf_bandwidth")),
        "tx_rf_bandwidth": _clean_freq_number(data.get("tx_rf_bandwidth")),
        "updated_at": updated,
    }


def active_frequencies_snapshot(reserved_ids, *, host_timeout: float = 2.0) -> List[Dict[str, Any]]:
    """Recorded frequencies for every currently reserved Pluto (local and host).

    Never touches hardware (a PoE Pluto may be powered off) and never includes
    usernames or reservation ids.
    """
    wanted = {int(gid) for gid in reserved_ids}
    if not wanted:
        return []

    _sync_host_devices()

    local_rows: Dict[int, Dict[str, Any]] = {}
    host_groups: Dict[str, List[Tuple[int, str]]] = {}
    entries: List[Tuple[int, str, str, Optional[str]]] = []

    with _state_lock:
        owners = _handle_owners()
        for gid in sorted(wanted):
            st = _devices.get(gid)
            if st is None or not _is_pluto_state(st):
                continue
            handle = st.handle if st.handle and owners.get(st.handle) == gid else None
            entries.append((gid, st.origin, st.name or f"device-{gid}", handle))
            if st.origin == "local":
                report = getattr(type(st.dev), "active_frequencies", None) if st.dev is not None else None
                raw = None
                if callable(report):
                    try:
                        raw = report(st.dev)
                    except Exception:
                        logger.warning("active_frequencies read failed for local gid=%s", gid, exc_info=True)
                local_rows[gid] = _normalize_freq_report(raw)
            elif st.origin == "host" and isinstance(st.dev, VirtualDevice):
                host_groups.setdefault(st.dev.host_id, []).append((gid, str(st.dev.device_id)))

    host_reports: Dict[int, Dict[str, Any]] = {}
    if host_groups:
        registry = _get_host_registry()
        if registry is not None:
            def _query_host(host_id: str, items: List[Tuple[int, str]]) -> Dict[int, Dict[str, Any]]:
                session_for_host = getattr(registry, "session_for_host", None)
                if callable(session_for_host):
                    sess = session_for_host(host_id)
                    if sess is None or not sess.alive or "active_frequencies" not in sess.capabilities:
                        return {}
                device_ids = [did for _, did in items]
                reply = registry.request_control(
                    host_id,
                    kind="active_frequencies",
                    device_id="",
                    payload={"device_ids": device_ids},
                    timeout=host_timeout,
                )
                if not isinstance(reply, dict):
                    return {}
                reported = reply.get("devices")
                if not isinstance(reported, dict):
                    return {}
                out: Dict[int, Dict[str, Any]] = {}
                for gid, did in items:
                    if did in reported:
                        out[gid] = _normalize_freq_report(reported[did])
                    elif str(gid) in reported:
                        out[gid] = _normalize_freq_report(reported[str(gid)])
                return out

            if len(host_groups) == 1:
                host_id, items = next(iter(host_groups.items()))
                try:
                    host_reports.update(_query_host(host_id, items))
                except Exception:
                    logger.warning("active_frequencies query failed for host=%s", host_id, exc_info=True)
            else:
                with ThreadPoolExecutor(max_workers=min(8, len(host_groups))) as pool:
                    futures = {
                        pool.submit(_query_host, host_id, items): host_id
                        for host_id, items in host_groups.items()
                    }
                    for fut, host_id in futures.items():
                        try:
                            host_reports.update(fut.result())
                        except Exception:
                            logger.warning("active_frequencies query failed for host=%s", host_id, exc_info=True)

    rows: List[Dict[str, Any]] = []
    for gid, origin, name, handle in entries:
        freq = local_rows.get(gid) if origin == "local" else host_reports.get(gid)
        if freq is None:
            freq = _normalize_freq_report(None)
        rows.append({
            "device_id": int(gid),
            "handle": handle,
            "name": name,
            **freq,
        })
    return rows


def _clean_blocked_tags(blocked_tags) -> Tuple[str, ...]:
    return clean_blocked_tags(blocked_tags)


def _clean_granted_tags(granted_tags) -> Tuple[str, ...]:
    return clean_granted_tags(granted_tags)


def set_device(
    device_id: int,
    salt: str,
    hash: str,
    bypass: bool = False,
    blocked_tags=(),
    granted_tags=None,
):
    with _host_reservation_lock:
        _set_device(device_id, salt, hash, bypass, blocked_tags, granted_tags)


def _set_device(
    device_id: int,
    salt: str,
    hash: str,
    bypass: bool,
    blocked_tags=(),
    granted_tags=None,
):
    # ensure host devices are upserted so reservations can apply to them too
    _sync_host_devices()

    with _state_lock:
        st = _devices.get(int(device_id))

    if not st:
        _sync_host_devices(force=True)
        with _state_lock:
            st = _devices.get(int(device_id))
        if not st:
            return

    notify_end = False
    holder_changed = False
    policy_changed = False
    host_start = None
    host_policy_dev = None
    origin = ""
    dtype = ""
    clean_tags = _clean_blocked_tags(blocked_tags)
    if granted_tags is None:
        clean_granted = (GRANT_ALL_TAG,) if bypass else ()
    else:
        clean_granted = _clean_granted_tags(granted_tags)
    with _state_lock:
        st = _devices.get(int(device_id))
        if not st:
            return
        previous = (st.salt, st.hsh)
        prev_bypass = bool(st.lockout_bypass)
        prev_blocked = st.blocked_tags
        prev_granted = st.granted_tags
        origin = st.origin
        dtype = st.dtype
        st.salt = str(salt or "")
        st.hsh = str(hash or "")
        held = (st.salt, st.hsh)
        st.lockout_bypass = bool(bypass and all(held))
        st.blocked_tags = clean_tags if all(held) else ()
        st.granted_tags = clean_granted if all(held) else ()
        holder_changed = previous != held
        if st.origin == "local" and hasattr(st.dev, "__dict__"):
            if holder_changed or not st.lockout_bypass:
                st.dev.lockout_bypass = False
        prepare = (
            all(held) and holder_changed and st.origin == "local"
            and callable(getattr(st.dev, "prepare_for_holder", None))
        )
        if all(held) and holder_changed and st.origin == "host" and isinstance(st.dev, VirtualDevice):
            host_start = st.dev
        if holder_changed and st.origin == "local" and st.dev is not None:
            clear = getattr(type(st.dev), "clear_active_frequencies", None)
            if callable(clear):
                clear(st.dev)
        # The holder changed: the reservation ended, or a back-to-back one
        # replaced it without the device ever being free.
        notify_end = any(previous) and holder_changed
        if notify_end:
            st.reset_pending = True
            for token in [t for t, bound in _bridge_tokens.items() if bound[0] == int(device_id)]:
                del _bridge_tokens[token]
        policy_changed = (
            all(held)
            and not holder_changed
            and (
                st.lockout_bypass != prev_bypass
                or st.blocked_tags != prev_blocked
                or st.granted_tags != prev_granted
            )
        )
        if policy_changed and st.origin == "host" and isinstance(st.dev, VirtualDevice):
            host_policy_dev = st.dev
        host_bypass = st.lockout_bypass
        host_blocked_tags = st.blocked_tags
        host_granted_tags = st.granted_tags

    if notify_end:
        for callback in tuple(_reservation_end_callbacks):
            try:
                callback(int(device_id))
            except Exception as exc:
                print(f"Warning: reservation cleanup callback failed for {device_id}: {exc}")
        # Now, not at the next call: a transmitter left running must stop
        # even when nobody reserves the device next.
        threading.Thread(target=_reset_if_pending, args=(int(device_id),), daemon=True).start()
    elif holder_changed:
        # A reservation started on a previously free device: close any open v2
        # session (e.g. a master-token sidecar) so the radio is parked before
        # the new holder gets it.
        if origin == "local":
            sm = getattr(sys.modules.get("remoteRF_server.server.dynamic_v2"), "session_manager", None)
            if sm is not None:
                try:
                    sm.close_gid(int(device_id), wait=False)
                except Exception as exc:
                    print(f"Warning: session cleanup on reservation start failed for {device_id}: {exc}")
        elif origin == "host":
            hsp = getattr(sys.modules.get("remoteRF_server.server.host_dynamic_v2"), "host_session_proxy", None)
            if hsp is not None:
                try:
                    hsp.close_gid_async(int(device_id))
                except Exception as exc:
                    print(f"Warning: host session cleanup on reservation start failed for {device_id}: {exc}")
    elif policy_changed:
        if origin == "local":
            sm = getattr(sys.modules.get("remoteRF_server.server.dynamic_v2"), "session_manager", None)
            if sm is not None:
                try:
                    sm.sync_device_policy(
                        int(device_id),
                        blocked_tags=host_blocked_tags,
                        granted_tags=host_granted_tags,
                    )
                except Exception as exc:
                    print(f"Warning: session policy sync failed for {device_id}: {exc}")
        elif host_policy_dev is not None:
            hsp = getattr(sys.modules.get("remoteRF_server.server.host_dynamic_v2"), "host_session_proxy", None)
            if hsp is not None:
                try:
                    hsp.sync_device_policy(
                        int(device_id),
                        blocked_tags=host_blocked_tags,
                        granted_tags=host_granted_tags,
                        dtype=dtype,
                    )
                except Exception as exc:
                    print(f"Warning: host session policy sync failed for {device_id}: {exc}")
            hd = sys.modules.get("remoteRF_server.server.host_direct")
            revoke_device = getattr(hd, "revoke_device", None)
            if callable(revoke_device):
                try:
                    revoke_device(host_policy_dev.host_id, int(device_id))
                except Exception as exc:
                    print(f"Warning: host direct grant revoke failed for {device_id}: {exc}")
            _start_host_reservation(
                host_policy_dev,
                bypass=bool(host_bypass),
                blocked_tags=host_blocked_tags,
                granted_tags=host_granted_tags,
                tag=reservation_tag(*held),
                resync=True,
            )
    if host_start is not None:
        _start_host_reservation(
            host_start,
            bypass=bool(bypass),
            blocked_tags=host_blocked_tags,
            granted_tags=host_granted_tags,
            tag=reservation_tag(*held),
        )
    if prepare:
        threading.Thread(target=_prepare_for_holder, args=(int(device_id), held), daemon=True).start()


def _start_host_reservation(
    device: VirtualDevice,
    bypass: bool = False,
    *,
    blocked_tags: Tuple[str, ...] = (),
    granted_tags: Tuple[str, ...] = (),
    tag: str = "",
    resync: bool = False,
) -> None:
    try:
        registry = hts.get_tunnel_registry(create=False)
        clean_tags = _clean_blocked_tags(blocked_tags)
        clean_granted = _clean_granted_tags(granted_tags)
        payload = {
            "at": time.time(),
            "lockout_bypass": bool(bypass),
            "tag": tag,
            "resync": resync,
        }
        if clean_tags:
            payload["blocked_tags"] = list(clean_tags)
        if clean_granted:
            payload["granted_tags"] = list(clean_granted)
        if registry is None or not registry.send_control(
            device.host_id, kind="reservation_start", device_id=device.device_id,
            payload=payload, drop_on_failure=True,
        ):
            logger.warning("host reservation start unavailable for %s", device.host_id)
    except Exception as exc:
        logger.warning("host reservation start unavailable for %s: %s", device.host_id, exc)


def _prepare_for_holder(device_id: int, held: Tuple[str, str]) -> None:
    """Prepare only after verified previous release and for the current holder."""
    from remoterf_device_core.integrations import IntegrationError
    from .dynamic_v2 import session_manager
    with _state_lock:
        st = _devices.get(int(device_id))
    if st is None:
        return
    retry = lambda: _prepare_for_holder(device_id, held)
    with st.io_lock:
        with _state_lock:
            if _devices.get(int(device_id)) is not st or (st.salt, st.hsh) != held:
                return
        if _native_cleanup_pending(device_id):
            _after_native_cleanup(device_id, "prepare", retry)
            return
        if session_manager.busy(device_id):
            return
        try:
            with hardware_access.native(device_id):
                _reset_locked(st)
                if session_manager.busy(device_id):
                    return
                failed = True
                try:
                    st.dev.prepare_for_holder()
                    failed = False
                finally:
                    after = getattr(st.dev, "lockout_after_hook", None)
                    if callable(after):
                        after("prepare", failed=failed)
        except IntegrationError as exc:
            if exc.code != "device_owned":
                raise
            _after_native_cleanup(device_id, "prepare", retry)
        except Exception as exc:
            print(f"Warning: preparing {st.name or st.ident} for its reservation failed: {exc}")


_deferred_native_hooks = {}


def _after_native_cleanup(gid, kind, action):
    from remoterf_device_core.native_lifetime import submit_cleanup
    key = (int(gid), kind)
    with _state_lock:
        already = key in _deferred_native_hooks
        _deferred_native_hooks[key] = action
    if already:
        return
    def run():
        with _state_lock:
            latest = _deferred_native_hooks.pop(key)
        latest()
    submit_cleanup(lambda: not _native_cleanup_pending(gid), run)


def _native_cleanup_pending(gid):
    # Import lazily: device inventory is loaded before the session runtime.
    from .dynamic_v2 import session_manager
    return session_manager.cleanup_pending(gid) or hardware_access.blocked(gid)


def _reset_locked(st: _DeviceState) -> None:
    """Under st.io_lock: drop what the last reservation left on the device
    (buffers, streamers, a running transmitter) before anyone else drives it."""
    if not st.reset_pending:
        return
    st.reset_pending = False
    reset = getattr(st.dev, "reset_for_next_holder", None)
    failed = False
    try:
        if callable(reset):
            reset()
    except Exception as exc:
        failed = True
        print(f"Warning: resetting {st.name or st.ident} for its next reservation failed: {exc}")
    finally:
        after = getattr(st.dev, "lockout_after_hook", None)
        if callable(after):
            try:
                after("reset", failed=failed)
            except Exception:
                logger.warning("Lockout cleanup failed for %s", st.name or st.ident, exc_info=True)


def _reset_if_pending(device_id: int) -> None:
    from remoterf_device_core.integrations import IntegrationError
    with _state_lock:
        st = _devices.get(int(device_id))
    if st is None:
        return
    retry = lambda: _reset_if_pending(device_id)
    with st.io_lock:
        with _state_lock:
            if _devices.get(int(device_id)) is not st:
                return
        if _native_cleanup_pending(device_id):
            _after_native_cleanup(device_id, "reset", retry)
            return
        try:
            with hardware_access.native(device_id):
                _reset_locked(st)
        except IntegrationError as exc:
            if exc.code != "device_owned":
                raise
            _after_native_cleanup(device_id, "reset", retry)


def reservation_bridge_token(device_id: int, expect=None) -> str:
    """A stand-in for the device's current reservation token.

    A federated caller is authorized per call by the federation plane and never
    holds this deployment's bearer token, but Dynamic v2 keys its sessions to a
    token. ACC:device_token also hands it to the reservation's own holder (who
    named the device by its handle). Either way it dies with the reservation:
    resolve_gid_for_token() and acquire_device() honour it only while the
    device still carries the reservation it was minted under, and it is gone
    on a change of holder (set_device) and on restart. With `expect`, the
    reservation must still be that (salt, hash) pair.
    """
    did = int(device_id)
    with _state_lock:
        st = _devices.get(did)
        if st is None or not (st.salt and st.hsh) or (expect is not None and (st.salt, st.hsh) != tuple(expect)):
            raise RuntimeError("the device has no active reservation")
        bound = (did, st.salt, st.hsh)
        for token, entry in _bridge_tokens.items():
            if entry == bound:
                return token
        token = f"bridge-{did}-{secrets.token_urlsafe(32)}"
        _bridge_tokens[token] = bound
        return token


def register_reservation_end_callback(callback) -> None:
    """Register an in-process local-device cleanup hook."""
    if not callable(callback):
        raise TypeError("reservation callback must be callable")
    with _state_lock:
        if callback not in _reservation_end_callbacks:
            _reservation_end_callbacks.append(callback)


def verify_device_reservation(
    device_id: int,
    expected_reservation: Tuple[str, str],
) -> None:
    """Require ``device_id`` to stay connected on ``expected_reservation`` under ``_state_lock``."""
    with _state_lock:
        st = _devices.get(int(device_id))
        if st is None or not _is_connected(st) or (st.salt, st.hsh) != tuple(expected_reservation):
            raise ReservationChangedError()


def get_device_blocked_tags(
    device_id: int,
    *,
    expected_reservation: Tuple[str, str] | None = None,
) -> Tuple[str, ...]:
    """Return the current reservation holder's blocked function tags for ``device_id``.

    When ``expected_reservation`` is given, require ``(st.salt, st.hsh)`` to
    match under ``_state_lock`` and raise ``ReservationChangedError`` otherwise,
    so callers cannot read another holder's tags.
    """
    with _state_lock:
        st = _devices.get(int(device_id))
        if expected_reservation is not None:
            if st is None or (st.salt, st.hsh) != tuple(expected_reservation):
                raise ReservationChangedError()
            return st.blocked_tags
        return st.blocked_tags if st is not None else ()


def get_device_granted_tags(
    device_id: int,
    *,
    expected_reservation: Tuple[str, str] | None = None,
) -> Tuple[str, ...]:
    """Return the current reservation holder's granted inverted-tag names for ``device_id``."""
    with _state_lock:
        st = _devices.get(int(device_id))
        if expected_reservation is not None:
            if st is None or (st.salt, st.hsh) != tuple(expected_reservation):
                raise ReservationChangedError()
            return st.granted_tags
        return st.granted_tags if st is not None else ()


def get_device_policy(
    device_id: int | str,
) -> Tuple[bool, Tuple[str, ...], Tuple[str, ...]] | None:
    """Return ``(lockout_bypass, blocked_tags, granted_tags)`` for ``device_id``, or None."""
    try:
        did = int(device_id)
    except (TypeError, ValueError):
        return None
    with _state_lock:
        st = _devices.get(did)
        if st is None:
            return None
        return (bool(st.lockout_bypass), st.blocked_tags, st.granted_tags)


def is_master_token(api_token: str) -> bool:
    """Return True when ``api_token`` is a server admin master token."""
    if not api_token:
        return False
    configured_token = _get_master_token()
    if configured_token and api_token == configured_token:
        return True
    return parse_mastertoken(api_token, configured_token=configured_token) is not None


def get_local_device_context(device_id: int) -> dict[str, Any] | None:
    """Return a read-only local inventory/session view for Dynamic v2."""
    with _state_lock:
        st = _devices.get(int(device_id))
        if st is None or st.origin != "local" or st.dev is None:
            return None
        return {
            "gid": int(device_id),
            "schema": st.dev,
            "dtype": st.dtype,
            "ident": st.ident,
            "name": st.name,
            "reserved": bool(st.salt or st.hsh),
            "reservation": (st.salt, st.hsh),
            "blocked_tags": st.blocked_tags,
            "granted_tags": st.granted_tags,
            "io_lock": st.io_lock,
            "lockout_bypass": bool(st.lockout_bypass),
            "prepare": lambda: _reset_if_pending(int(device_id)),
        }


# `diag` (server/diag.py): gid -> estimated end (epoch s) of a test holding that
# device; key None is `diag --force`, which holds every device.
_diag_until: Dict[Optional[int], float] = {}


def diag_hold(gid: Optional[int], until: float) -> None:
    with _state_lock:
        _diag_until[gid] = float(until)


def diag_release(gid: Optional[int]) -> None:
    with _state_lock:
        _diag_until.pop(gid, None)


def diag_blocks(gid, start: Optional[float] = None) -> bool:
    """A diagnostic holds the device: refuse its calls and sessions. With `start`
    (epoch s), only a reservation starting before the diagnostic should end."""
    with _state_lock:
        held = [u for k, u in _diag_until.items() if k is None or k == int(gid)]
    return bool(held) and (start is None or start < max(held))


def _diag_left_locked(gid) -> Optional[float]:
    """Seconds until a diagnostic holding `gid` should end (inf when unknown), or
    None when none holds it. The caller holds _state_lock."""
    held = [u for k, u in _diag_until.items() if k is None or k == int(gid)]
    return max(0.0, max(held) - time.time()) if held else None


def _diag_note_locked(gid) -> str:
    """'in diag, ~3m left' for a device a diagnostic holds, else ''."""
    left = _diag_left_locked(gid)
    if left is None:
        return ""
    return "in diag" if left == float("inf") else f"in diag, ~{max(1, round(left / 60))}m left"


def _refuse_if_diag(gid: int) -> None:
    if diag_blocks(gid):
        raise RuntimeError("the device is under diagnostics (serverrf diag); try again in a few minutes")


def token_matches_device(api_token: str, device_id: int) -> bool:
    return resolve_gid_for_token(api_token) == int(device_id)

def device_exists(device_id: int) -> bool:
    did = int(device_id)

    _sync_host_devices()

    # local: connected only (unchanged semantics)
    with _state_lock:
        st = _devices.get(did)
        if st and st.origin == "local" and st.dev is not None:
            return True

    # host: existence as known by registry (unchanged)
    reg = _get_host_registry()
    if reg is None:
        return False
    return bool(reg.is_host_device(str(did)))

def device_is_available(device_id: int) -> bool:
    _sync_host_devices()

    with _state_lock:
        st = _devices.get(int(device_id))
        if not st or not _is_connected(st):
            return False
        available = (st.salt == "") and (st.hsh == "")
    return available and not hardware_access.blocked(device_id) and not _native_cleanup_pending(device_id)

def get_device_by_id(device_id: int):
    _sync_host_devices()

    with _state_lock:
        st = _devices.get(int(device_id))
        if not st:
            return None
        return (st.dev, st.salt, st.hsh)

def get_device_schema(device_id: int):
    """
    Return a DeviceSchema instance for this device, or None if unavailable.

    For local devices: returns the live bound schema instance.
    For host devices: instantiates an unbound schema from the driver registry
    using the device's dtype — sufficient for IDL/hash purposes since the
    schema structure is defined by the class, not the live device.
    """
    with _state_lock:
        st = _devices.get(int(device_id))
        if st is None:
            return None

        if st.origin == "local" and st.dev is not None:
            return st.dev

        if st.dtype:
            try:
                return get_driver_class(st.dtype)()
            except KeyError:
                return None

    return None

def get_schema_by_token(api_token: str):
    """
    Resolve an API token to its DeviceSchema without acquiring the I/O lock.

    Returns the DeviceSchema for the device this token grants access to,
    or None if the token is invalid, the device is a host device, or the
    device has no schema loaded.
    """
    if not api_token:
        return None

    _sync_host_devices()
    gid: Optional[int] = None
    configured_token = _get_master_token()

    if configured_token and api_token == configured_token:
        with _state_lock:
            for k, st in _devices.items():
                if st.origin == "local" and _is_connected(st) and st.salt == "" and st.hsh == "":
                    gid = k
                    break
    else:
        parsed = parse_mastertoken(api_token, configured_token=configured_token)
        if parsed:
            cand, _ = parsed
            with _state_lock:
                st = _devices.get(int(cand))
                if st and _is_connected(st):
                    gid = int(cand)
        else:
            with _state_lock:
                snapshot = [
                    (k, st.salt, st.hsh)
                    for k, st in _devices.items()
                    if _is_connected(st)
                ]
            for k, salt, hsh in snapshot:
                if salt and hsh and validate_token(salt, hsh, api_token):
                    gid = k
                    break

    if gid is None:
        return None
    return get_device_schema(gid)

def resolve_gid_for_token(api_token: str) -> Optional[int]:
    """
    Resolve an API token to its device gid regardless of device origin
    (local or host/VirtualDevice).

    Unlike get_schema_by_token — which returns None for host devices because
    they have no salt/hash — this function also covers:
      • parsed master-tokens  ('{gid}:secret')  → any device by gid
      • raw master_token                         → first connected device
      • regular per-device tokens (salt/hsh)     → local devices

    Used by IDL queries that need a schema even for host devices.
    Does NOT acquire any device I/O lock.
    """
    if not api_token:
        return None

    _sync_host_devices()
    with _state_lock:
        bound = _bridge_tokens.get(api_token)
        if bound is not None:
            st = _devices.get(bound[0])
            live = st is not None and _is_connected(st) and (st.salt, st.hsh) == bound[1:]
            return bound[0] if live else None
    configured_token = _get_master_token()

    # Parsed master-token: resolves any device directly by gid (local or host).
    parsed = parse_mastertoken(api_token, configured_token=configured_token)
    if parsed:
        cand, _ = parsed
        with _state_lock:
            st = _devices.get(int(cand))
            if st and _is_connected(st):
                return int(cand)
        return None

    # Raw master token — prefer local, fall back to any connected device.
    if configured_token and api_token == configured_token:
        with _state_lock:
            # local first
            for k, st in _devices.items():
                if st.origin == "local" and _is_connected(st) and st.salt == "" and st.hsh == "":
                    return k
            # then host
            for k, st in _devices.items():
                if _is_connected(st) and st.salt == "" and st.hsh == "":
                    return k
        return None

    # Regular per-device token (salt/hsh).  Host devices have empty salt/hsh
    # so they won't match here — but this covers local devices correctly.
    with _state_lock:
        snapshot = [
            (k, st.salt, st.hsh)
            for k, st in _devices.items()
            if _is_connected(st)
        ]
    for k, salt, hsh in snapshot:
        if salt and hsh and validate_token(salt, hsh, api_token):
            return k

    return None


def find_device_id_by_name(name: str) -> Optional[int]:
    """Return the gid of the first device whose name matches (case-insensitive), or None."""
    name_lower = name.strip().lower()
    with _state_lock:
        for gid, st in _devices.items():
            if st.name.strip().lower() == name_lower:
                return gid
    return None

def _handle_owners() -> Dict[str, int]:
    """handle -> the device that keeps it: local devices first, then the lowest id."""
    owners: Dict[str, int] = {}
    with _state_lock:
        for gid, st in sorted(_devices.items(), key=lambda kv: (kv[1].origin != "local", kv[0])):
            if st.handle:
                owners.setdefault(st.handle, int(gid))
    return owners

def _match_handle(names: set[str], handle: str) -> Tuple[Optional[str], bool]:
    """Match `handle` against addressable `names`: (matched_key, ambiguous).

    Exact (device_name_key) first, then case and '-'/'_'/' ' folded (handle_fold),
    then with separators dropped (handle_compact). If a loose tier matches more
    than one name, refuse as ambiguous and do not guess."""
    key = device_name_key(str(handle))
    if not is_device_handle(key):
        return None, False
    if key in names:
        return key, False
    for fold in (handle_fold, handle_compact):
        folded = fold(key)
        if not folded:
            return None, False
        near = {h for h in names if fold(h) == folded}
        if len(near) == 1:
            return near.pop(), False
        if len(near) > 1:
            return None, True
    return None, False

def resolve_device_handle(handle: str) -> Tuple[Optional[int], bool]:
    """Resolve `handle` to ``(gid, ambiguous)``.

    Exact (device_name_key), then loose (handle_fold), then separator-stripped
    (handle_compact). Names of devices away right now count too: a loose spelling
    never lands on the neighbour of a device that is briefly unannounced."""
    _sync_host_devices()
    with _state_lock:
        names = {_name_handle(st.name) for st in _devices.values()} - {""}
        matched, ambiguous = _match_handle(names, handle)
        if not matched:
            return None, ambiguous
        return _handle_owners().get(matched), False

def find_device_id_by_handle(handle: str) -> Optional[int]:
    """The gid owning `handle` as typed (device_name_key), else the one device name
    equal to it loosely (handle_fold, then handle_compact), or None.
    Names of devices away right now count too: a loose spelling never lands on
    the neighbour of a device that is briefly unannounced."""
    return resolve_device_handle(handle)[0]

def is_passthrough_token(api_token: str) -> bool:
    """True when `api_token` is a bridge, super, or live device token that
    ACC:device_token should return unchanged for the device plane to judge."""
    if not isinstance(api_token, str) or not api_token:
        return False
    if api_token.startswith("bridge-"):
        return True
    _sync_host_devices()
    configured_token = _get_master_token()
    if configured_token and (
        api_token == configured_token
        or parse_mastertoken(api_token, configured_token=configured_token) is not None
    ):
        return True
    with _state_lock:
        if api_token in _bridge_tokens:
            return True
        snapshot = [(st.salt, st.hsh) for st in _devices.values() if st.salt and st.hsh]
    for salt, hsh in snapshot:
        try:
            if validate_token(salt, hsh, api_token):
                return True
        except ValueError:
            continue
    return False

def handle_report() -> Dict[int, str]:
    """gid -> its handle, or why it was ignored, for devices whose name is addressable."""
    with _state_lock:
        owners = _handle_owners()
        return {
            gid: st.handle if owners[st.handle] == gid else f"{st.handle} ignored (duplicate name)"
            for gid, st in _devices.items()
            if st.handle
        }

def get_device(*, api_token: str):
    if not api_token:
        return None

    _sync_host_devices()
    configured_token = _get_master_token()

    with _state_lock:
        snapshot: List[Tuple[int, object, str, str, str]] = [
            (gid, st.dev, st.salt, st.hsh, st.origin)
            for gid, st in _devices.items()
            if _is_connected(st)
        ]

    # Preserve "master prefers local" behavior
    if configured_token and api_token == configured_token:
        # local first
        for _, dev, salt, hsh, origin in snapshot:
            if origin == "local" and dev is not None and salt == "" and hsh == "":
                return dev
        # then host
        for _, dev, salt, hsh, origin in snapshot:
            if origin == "host" and dev is not None and salt == "" and hsh == "":
                return dev
        return None

    parsed = parse_mastertoken(api_token, configured_token=configured_token)
    if parsed:
        device_id, force = parsed
        with _state_lock:
            st = _devices.get(int(device_id))
            if not st or not _is_connected(st):
                return None
            if force:
                return st.dev
            return st.dev if (st.salt == "" and st.hsh == "") else None

    for _, dev, salt, hsh, _origin in snapshot:
        if dev is None:
            continue
        if salt and hsh and validate_token(salt, hsh, api_token):
            return dev

    return None

# Per-device I/O locking (true concurrency support)

class ReservationChangedError(RuntimeError):
    def __init__(self):
        super().__init__("The reservation on this device changed; call again.")


@contextmanager
def _acquire_device_locked(
    gid: int,
    expected_reservation: Tuple[str, str] | None = None,
    *,
    is_master: bool = False,
    include_policy: bool = False,
):
    did = int(gid)
    with _state_lock:
        st = _devices.get(did)
        if not st or not _is_connected(st) or st.dev is None:
            raise RuntimeError("device disappeared / not connected")
        lock = st.io_lock
        reservation = (st.salt, st.hsh)
        if expected_reservation is not None and reservation != expected_reservation:
            raise ReservationChangedError()

    lock.acquire()
    try:
        with _state_lock:
            cur = _devices.get(did)
            if cur is None or cur.io_lock is not lock or not _is_connected(cur) or (cur.salt, cur.hsh) != reservation:
                raise ReservationChangedError()
            st = cur
            dev = st.dev
            effective_blocked = () if is_master else st.blocked_tags
            effective_granted = (GRANT_ALL_TAG,) if is_master else st.granted_tags
            if isinstance(dev, VirtualDevice):
                dev = replace(
                    dev,
                    reservation_tag=reservation_tag(*reservation),
                    blocked_tags=effective_blocked,
                    granted_tags=effective_granted,
                    is_master=is_master,
                )
            if st.origin == "local" and hasattr(dev, "__dict__"):
                dev.lockout_bypass = st.lockout_bypass
        with hardware_access.native(did):
            if _native_cleanup_pending(did):
                raise RuntimeError("previous native cleanup is still in progress")
            _reset_locked(st)
            with _state_lock:
                cur = _devices.get(did)
                # A host sync may swap in a new state object that keeps the same lock and reservation.
                if cur is None or cur.io_lock is not lock or not _is_connected(cur) or (cur.salt, cur.hsh) != reservation:
                    raise ReservationChangedError()
                st = cur
                if st.origin == "local" and hasattr(dev, "__dict__"):
                    dev.lockout_bypass = st.lockout_bypass
            if include_policy:
                yield did, dev, effective_blocked, effective_granted, reservation
            else:
                yield did, dev
    finally:
        lock.release()


@contextmanager
def acquire_device(api_token: str, *, include_policy: bool = False):
    if not api_token:
        raise RuntimeError("missing api_token")

    _sync_host_devices()

    gid: Optional[int] = None
    authorized_reservation = None
    is_master = False
    configured_token = _get_master_token()

    with _state_lock:
        bound = _bridge_tokens.get(api_token)
        st = _devices.get(bound[0]) if bound is not None else None
        live = st is not None and _is_connected(st) and (st.salt, st.hsh) == bound[1:]

    if bound is not None:
        gid = bound[0] if live else None
        authorized_reservation = bound[1:]
    elif configured_token and api_token == configured_token:
        is_master = True
        with _state_lock:
            # prefer local first
            for k, st in _devices.items():
                if st.origin == "local" and _is_connected(st) and st.salt == "" and st.hsh == "":
                    gid = k
                    authorized_reservation = (st.salt, st.hsh)
                    break
            if gid is None:
                for k, st in _devices.items():
                    if st.origin == "host" and _is_connected(st) and st.salt == "" and st.hsh == "":
                        gid = k
                        authorized_reservation = (st.salt, st.hsh)
                        break
    else:
        parsed = parse_mastertoken(api_token, configured_token=configured_token)
        if parsed:
            is_master = True
            cand, force = parsed
            with _state_lock:
                st = _devices.get(int(cand))
                if st and _is_connected(st):
                    if force or (st.salt == "" and st.hsh == ""):
                        gid = int(cand)
                        authorized_reservation = (st.salt, st.hsh)
        else:
            with _state_lock:
                snapshot = [(k, st.dev, st.salt, st.hsh) for k, st in _devices.items() if _is_connected(st)]
            for k, dev, salt, hsh in snapshot:
                if salt and hsh and validate_token(salt, hsh, api_token):
                    gid = k
                    authorized_reservation = (salt, hsh)
                    break

    if gid is None:
        raise RuntimeError("no device available / invalid token")
    _refuse_if_diag(gid)

    with _acquire_device_locked(
        gid,
        authorized_reservation,
        is_master=is_master,
        include_policy=include_policy,
    ) as acquired:
        yield acquired

@contextmanager
def acquire_device_by_gid(
    gid: int,
    expected_reservation: Tuple[str, str] | None = None,
    *,
    include_policy: bool = False,
):
    """Acquire an already-authorized device by its local id.

    This performs NO authorization: the caller must already have established
    that the principal may drive this device (a verified federation grant plus
    a current reservation, for example). It exists so an authorized caller
    need not be handed the device's bearer API token just to take the same
    per-device I/O lock that acquire_device() takes.
    """

    _sync_host_devices()
    _refuse_if_diag(int(gid))

    with _acquire_device_locked(
        gid,
        expected_reservation,
        include_policy=include_policy,
    ) as acquired:
        yield acquired


def schema_served(device_type: str) -> Dict[str, Any]:
    """`schema served <type>`: the file whose class serves a type now, its v1 hash, and how each drivers file loaded."""
    out: Dict[str, Any] = {"type": device_type, "hash": None, "module": None, "override": False,
                           "source_sha256": None, "loads": last_load_results()}
    try:
        cls = get_driver_class(device_type)
        out["module"] = os.path.abspath(inspect.getfile(cls))
    except (KeyError, TypeError):
        return out
    out["override"] = Path(out["module"]).name.startswith(OVERRIDE_PREFIX)
    try:
        out["hash"] = cls().get_idl_hash()
    except Exception:
        pass
    try:
        out["source_sha256"] = _driver_sha256(Path(out["module"]))
    except OSError:
        pass
    return out


def driver_overrides() -> List[Dict[str, Any]]:
    """The @ops-rrf overrides in the drivers folder, stale ones included (they do not load)."""
    return [{"type": f.stem[len(OVERRIDE_PREFIX):], "file": f.name, "stale": override_stale(f)}
            for f in sorted(get_drivers_dir().glob(f"{OVERRIDE_PREFIX}*.py"))]


def device_inventory_snapshot() -> Dict[int, Dict[str, object]]:
    """Structured inventory for federated discovery.

    Unlike get_all_devices_str(), which returns one pre-formatted display
    string, this keeps name, type, and connectivity separate so a federation
    peer can present them itself. It reports registered devices (Policy B),
    marking current connectivity rather than hiding offline hardware.
    """

    _sync_host_devices()

    with _state_lock:
        owners = _handle_owners()
        return {
            gid: {
                "name": st.name or f"device {gid}",
                "device_type": st.dtype or None,
                "online": _is_connected(st) and not _poe_fault(st) and not _diag_note_locked(gid),
                "origin": st.origin,
                "handle": st.handle if st.handle and owners.get(st.handle) == gid else "",
            }
            for gid, st in _devices.items()
        }


# Optional: reload device definitions (atomic swap)

def reload_devices(on_device=None) -> None:
    """
    Open the local devices in devices.yml: once at server startup
    (start_server_runtime), and again after `devices add/remove/rename/wipe`.
    Preserves existing salt/hash for devices that remain (same gid),
    and preserves host virtual devices + their auth state.
    on_device(gid, name) is called as each local device starts opening.
    """
    # The console and the control socket can both reload; two at once would
    # each make every device and leave one set open.
    with _reload_lock:
        _reload_devices_locked(on_device)


_reload_lock = threading.Lock()


def _reload_devices_locked(on_device=None) -> None:
    from .dynamic_v2 import session_manager
    session_manager.integrations.validate_inventory(_load_device_records())
    with _state_lock:
        gids = [gid for gid, st in _devices.items() if st.origin == "local" and st.dev is not None]
    with hardware_access.maintenance(gids):
        for gid in gids:
            session_manager.close_gid(gid)
        if any(session_manager.cleanup_pending(gid) for gid in gids):
            raise RuntimeError("native cleanup is still in progress; retry reload after it finishes")
        _reload_devices_unfenced(on_device)


def _reload_devices_unfenced(on_device=None) -> None:
    # ponytail: reconnects every local device, not just the changed one;
    # diff against the current table if a reload mid-session ever hurts.
    records = _load_device_records()

    _sync_host_devices()  # ensure host entries exist before snapshot

    with _state_lock:
        prev_auth = {
            gid: (st.salt, st.hsh, st.lockout_bypass, st.blocked_tags, st.granted_tags)
            for gid, st in _devices.items()
        }
        prev_host = {gid: st for gid, st in _devices.items() if st.origin == "host"}
        prev_local = [st for st in _devices.values() if st.origin == "local" and st.dev is not None]

    # Let go of serial ports and USB handles before make_device opens them
    # again, each once its in-flight call is done. A call still running after
    # 30 s (a holder's wait_for_fix(timeout=1e9)) must not hang the console:
    # that device is reopened without a close, as before.
    for st in prev_local:
        if not st.io_lock.acquire(timeout=30):
            print(f"Warning: {st.name or st.ident} is busy; reopening it without closing it first")
            continue
        try:
            _close_schema(st.dev)
        finally:
            st.io_lock.release()

    tmp_local: Dict[int, _DeviceState] = {}
    tmp_info: Dict[int, str] = {}
    tmp_ser: Dict[int, str] = {}

    for gid, rec in sorted(records.items()):
        name = (rec.get("NAME") or f"device-{gid}").strip()
        ident = (rec.get("IDENT") or "").strip()

        if on_device is not None:
            on_device(int(gid), name)
        if hardware_access.gate(gid).snapshot()['owner'] is not None:
            dev, ident2, dtype2 = _connect_from_record(rec, connect=False)
        else:
            dev, ident2, dtype2 = _connect_from_record(rec)

        tmp_info[int(gid)] = name
        if ident:
            tmp_ser[int(gid)] = ident

        salt, hsh, bypass, blocked_tags, granted_tags = prev_auth.get(int(gid), ("", "", False, (), ()))
        tmp_local[int(gid)] = _DeviceState(
            dev=dev,
            origin="local",
            online=(dev is not None),
            salt=salt,
            hsh=hsh,
            lockout_bypass=bypass,
            blocked_tags=blocked_tags,
            granted_tags=granted_tags,
            name=name,
            ident=ident2,
            dtype=dtype2,
            io_lock=threading.RLock(),
            handle=_name_handle(name),
        )

    with _state_lock:
        _devices.clear()

        # restore host entries (but do not overwrite locals if collision)
        for gid, st in prev_host.items():
            if gid not in tmp_local:
                _devices[gid] = st

        # add locals
        _devices.update(tmp_local)

        devices_info.clear()
        devices_info.update(tmp_info)

        device_serialization.clear()
        device_serialization.update(tmp_ser)

    # refresh host online/offline status after reload (best-effort)
    _sync_host_devices(force=True)


def _close_schema(schema) -> bool:
    native = getattr(schema, "device", None)
    if native is None:
        return False
    close_native = getattr(schema, "close_native_device", None)
    try:
        if callable(close_native):
            close_native()
        else:
            close = getattr(native, "close", None)
            if callable(close):
                close()
            bind = getattr(schema, "bind", None)
            if callable(bind):
                bind(None)
        return True
    except Exception as exc:
        print(f"Warning: could not close local device cleanly: {exc}")
        return False


_POE_CLOSE_TIMEOUT_SEC = 10.0


def _is_poe_pluto_state(state: _DeviceState, schema) -> bool:
    native = getattr(schema, "device", None)
    if native is None:
        return False
    from remoterf_device_core.drivers.adalm_pluto.poe import PoePluto

    if isinstance(native, PoePluto):
        return True
    if str(getattr(state, "dtype", "") or "").strip().lower() == "adalm_pluto":
        return callable(getattr(native, "power_down", None)) and callable(
            getattr(native, "release_context", None)
        )
    return False


def close_local_devices(*, poe_timeout: float | None = None) -> int:
    """Request inventory cleanup, returning the number completed within the shutdown budget.

    A stuck driver must not prevent attempts for other devices or close a
    non-PoE inventory handle while a native call/application still owns the
    hardware. PoE Plutos are always powered down within a bounded grace even
    when their gate is still owned (without releasing the gate/journal owner).
    """
    from remoterf_device_core.native_lifetime import submit_cleanup
    from remoterf_device_core.integrations import IntegrationError
    from .dynamic_v2 import session_manager
    with _state_lock:
        states = [
            (gid, state)
            for gid, state in _devices.items()
            if state.origin == "local" and state.dev is not None
        ]
    completed = []
    completed_lock = threading.Lock()
    jobs = []
    poe_threads = []
    poe_budget = _POE_CLOSE_TIMEOUT_SEC if poe_timeout is None else max(0.0, float(poe_timeout))
    poe_deadline = time.monotonic() + poe_budget

    def record(ok: bool) -> None:
        with completed_lock:
            completed.append(bool(ok))

    def close(gid, state):
        try:
            with state.io_lock:
                if _native_cleanup_pending(gid):
                    _after_native_cleanup(gid, "shutdown", lambda: close(gid, state))
                    return
                with hardware_access.gate(gid).maintenance():
                    record(_close_schema(state.dev))
        except IntegrationError:
            # Admission changed between readiness and execution. Retain
            # this schema and retry only after the new owner has drained.
            _after_native_cleanup(gid, "shutdown", lambda: close(gid, state))

    def close_poe(gid, state):
        gate = hardware_access.gate(gid)
        # If no application owns the gate, wait briefly for in-flight native
        # work or session disposal; if the gate is owned, cut PoE immediately
        # without releasing the gate/journal owner.
        while time.monotonic() < poe_deadline:
            snap = gate.snapshot()
            if snap["owner"] is not None:
                break
            if (
                not session_manager.cleanup_pending(gid)
                and not snap["active_native"]
                and not snap["blocked"]
            ):
                break
            time.sleep(0.01)
        with state.io_lock:
            if gate.snapshot()["owner"] is not None:
                record(_close_schema(state.dev))
                return
            try:
                with gate.maintenance():
                    record(_close_schema(state.dev))
            except IntegrationError:
                if gate.snapshot()["owner"] is not None:
                    record(_close_schema(state.dev))
                else:
                    _after_native_cleanup(gid, "shutdown", lambda: close(gid, state))

    for gid, state in states:
        if getattr(state.dev, "device", None) is None:
            continue
        if _is_poe_pluto_state(state, state.dev):
            th = threading.Thread(
                target=close_poe,
                args=(gid, state),
                name=f"remoterf-poe-shutdown-{gid}",
                daemon=True,
            )
            th.start()
            poe_threads.append(th)
            continue
        def schedule(gid=gid, state=state):
            return submit_cleanup(lambda: not _native_cleanup_pending(gid)
                                  and not hardware_access.gate(gid).snapshot()["active_native"],
                                  lambda: close(gid, state))
        try:
            jobs.append(schedule())
        except Exception:
            logger.exception("could not schedule inventory cleanup for device %s", gid)
    deadline = time.monotonic() + 0.5
    for job in jobs:
        job.done.wait(max(0.0, deadline - time.monotonic()))
    for th in poe_threads:
        th.join(max(0.0, poe_deadline - time.monotonic()))
    return sum(completed)

def set_pluto(ip: str = "192.168.2.1"):
    # kept for compatibility (no-op)
    pass
