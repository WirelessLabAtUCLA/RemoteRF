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

import inspect
import json
import sys
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional

from ..common.idl import ensure_default_driver_files, get_driver_class, load_drivers
from ..common.idl.host_drivers import _packaged_schema_path, _seed_default_driver
from ..common.idl.schema import load_builtin_drivers
from ..common.utils import get_devices_config_path, get_drivers_dir, get_host_config_dir
from ..common.utils.host_logging import error, info, warn

from remoterf_device_core.hardware_access import AccessTable
from remoterf_device_core.idl.tags import clean_blocked_tags, clean_granted_tags
hardware_access = AccessTable()

_state_lock = threading.RLock()
_reservation_end_callbacks: list = []
_reservation_hooks: Dict[int, Future] = {}
_reservation_hook_counts: Dict[int, int] = {}
_HOST_BRIDGE_TOKEN_PREFIX = "__remoterf_host_v2_gid__:"


@dataclass
class _DeviceState:
    schema: object | None
    name: str
    ident: str
    dtype: str
    init: Dict[str, Any]
    io_lock: threading.RLock = field(default_factory=threading.RLock)
    reset_pending: bool = False
    epoch: int = 0
    reservation_tag: str = ""
    lockout_bypass: bool = False
    blocked_tags: tuple[str, ...] = ()
    granted_tags: tuple[str, ...] = ()


_devices: Dict[int, _DeviceState] = {}
_loaded_signature: tuple | None = None

device_serialization: Dict[int, str] = {}
devices_info: Dict[int, str] = {}


def _devices_yaml_path() -> Path:
    return get_devices_config_path(create=True)


def _path_signature(path: Path) -> tuple:
    try:
        st = path.stat()
        return (str(path.resolve()), st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        return (str(path.resolve()), None, None)


def _drivers_signature() -> tuple:
    ensure_default_driver_files()
    drivers_dir = get_drivers_dir()
    try:
        files = sorted(
            f for f in drivers_dir.glob("*.py")
            if not f.name.startswith("_")
        )
    except Exception:
        files = []

    return tuple(_path_signature(f) for f in files)


def _reload_signature() -> tuple:
    return (
        _path_signature(_devices_yaml_path()),
        _drivers_signature(),
    )


def _infer_ident(init: Dict[str, Any]) -> str:
    for key in (
        "serial",
        "addr",
        "address",
        "device_index",
        "args",
        "usb",
        "ip",
        "uri",
    ):
        if key not in init or init.get(key) is None:
            continue
        value = str(init.get(key)).strip()
        if value:
            return value
    return ""


def _load_device_records() -> Dict[int, Dict[str, Any]]:
    path = _devices_yaml_path()
    if not path.exists():
        return {}

    try:
        text = path.read_text(encoding="utf-8")
        try:
            data = json.loads(text) or {}
        except json.JSONDecodeError:
            try:
                import yaml  # type: ignore
            except ImportError:
                error(
                    f"Error reading device config {path}: install PyYAML or rewrite devices.yml as JSON.",
                    component="hostrf.device_manager",
                )
                return {}
            data = yaml.safe_load(text) or {}
    except Exception as e:
        error(f"Error reading device config {path}: {e}", component="hostrf.device_manager")
        return {}

    devices = data.get("devices") or []
    if not isinstance(devices, list):
        error(f"Invalid device config {path}: 'devices' must be a list", component="hostrf.device_manager")
        return {}

    recs: Dict[int, Dict[str, Any]] = {}
    for item in devices:
        if not isinstance(item, dict):
            continue

        try:
            gid = int(item["device_id"])
        except Exception:
            warn(f"Skipping device entry with invalid/missing device_id: {item}", component="hostrf.device_manager")
            continue

        dtype = str(item.get("device_type") or "").strip().lower()
        if not dtype:
            warn(f"Skipping device gid={gid}: missing device_type", component="hostrf.device_manager")
            continue

        name = str(item.get("name") or f"device-{gid}").strip()
        init = item.get("init") or {}
        if not isinstance(init, dict):
            init = {}

        recs[gid] = {
            "TYPE": dtype,
            "NAME": name,
            "IDENT": _infer_ident(init),
            "INIT": dict(init),
        }

    return recs


def _connect_from_record(rec: Dict[str, Any], *, connect: bool = True):
    dtype = (rec.get("TYPE") or "").strip().lower()
    ident = (rec.get("IDENT") or "").strip()
    init_kwargs = rec.get("INIT") or {}
    if not connect:
        return (None, ident, dtype)

    try:
        schema_cls = get_driver_class(dtype)
    except KeyError:
        warn(f"No driver registered for device_type={dtype!r} - skipping", component="hostrf.device_manager")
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
        warn(message, component="hostrf.device_manager")
        return (None, ident, dtype)

    if bool(getattr(schema_cls, "session_scoped", False)):
        try:
            schema = schema_cls()
            schema.bind_inventory(init_kwargs)
            if cfg is not None or callable(getattr(schema, "configure_lockouts", None)):
                schema.configure_lockouts(cfg)
                if cfg is not None:
                    info(f"lockouts active: {rec.get('NAME') or dtype}", component="hostrf.device_manager")
            return (schema, ident, dtype)
        except Exception as e:
            warn(f"inventory binding failed for {dtype}: {e}", component="hostrf.device_manager")
            return (None, ident, dtype)

    try:
        raw_dev = schema_cls.make_device(**init_kwargs)
    except Exception as e:
        warn(f"make_device() failed for {dtype}: {e}", component="hostrf.device_manager")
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
            warn(f"lockouts invalid on {rec.get('NAME') or dtype}: {exc}; device left offline (serving file: {serving_file})", component="hostrf.device_manager")
            return (None, ident, dtype)
        if cfg is not None:
            info(f"lockouts active: {rec.get('NAME') or dtype}", component="hostrf.device_manager")
    return (schema, ident, dtype)


def _seed_default_usrp_driver() -> None:
    _seed_default_driver(
        "usrp_schema.py",
        "usrp",
        _packaged_schema_path("usrp", "usrp_schema.py"),
    )


def _seed_default_rtl_sdr_driver() -> None:
    _seed_default_driver(
        "rtl_sdr_schema.py",
        "rtl_sdr",
        _packaged_schema_path("rtl_sdr", "rtl_sdr_schema.py"),
    )


def _seed_default_hackrf_driver() -> None:
    _seed_default_driver(
        "hackrf_schema.py",
        "hackrf",
        _packaged_schema_path("hackrf", "hackrf_schema.py"),
        legacy_hashes=(
            "65c4ef33f530fd43ed88aa445f7088e92a6c0eb662007a2a05bc7d2395fde64c",
        ),
    )


def _seed_default_ti_mmwave_driver() -> None:
    _seed_default_driver(
        "ti_mmwave_schema.py",
        "ti_mmwave",
        _packaged_schema_path("ti_mmwave", "ti_mmwave_schema.py"),
    )


def _seed_default_usrp_phaser_driver() -> None:
    _seed_default_driver(
        "usrp_phaser_schema.py",
        "usrp_phaser",
        _packaged_schema_path("usrp_phaser", "usrp_phaser_schema.py"),
    )


_NATIVE_TYPES = frozenset({"bluetooth", "gps", "krakensdr", "pluto_phaser", "rfbeam_kmd7", "ti_awr6843", "wifi"})


def _load_all_drivers(required_types: set[str]) -> None:
    if "usrp" in required_types:
        _seed_default_usrp_driver()
    if "usrp_phaser" in required_types:
        _seed_default_usrp_phaser_driver()
    if "rtl_sdr" in required_types:
        _seed_default_rtl_sdr_driver()
    if "hackrf" in required_types:
        _seed_default_hackrf_driver()
    if "ti_mmwave" in required_types:
        _seed_default_ti_mmwave_driver()

    if {"adalm_pluto", "pluto"} & required_types:
        try:
            from ..common.idl import pluto_schema as _  # noqa: F401
        except Exception as e:
            warn(f"Could not load built-in pluto driver: {e}", component="hostrf.device_manager")

    if {"adalm_pluto_mimo"} & required_types:
        try:
            from ..common.idl import pluto_mimo_schema as _  # noqa: F401
        except Exception as e:
            warn(f"Could not load built-in pluto mimo driver: {e}", component="hostrf.device_manager")

    if "usrp" in required_types:
        try:
            from ..drivers.usrp import usrp_schema as _  # noqa: F401
        except Exception as e:
            warn(f"Could not load built-in USRP driver: {e}", component="hostrf.device_manager")

    if "rtl_sdr" in required_types:
        try:
            from ..drivers.rtl_sdr import rtl_sdr_schema as _  # noqa: F401
        except Exception as e:
            warn(f"Could not load built-in RTL-SDR driver: {e}", component="hostrf.device_manager")

    if "hackrf" in required_types:
        try:
            from ..drivers.hackrf import hackrf_schema as _  # noqa: F401
        except Exception as e:
            warn(f"Could not load built-in HackRF driver: {e}", component="hostrf.device_manager")

    if "ti_mmwave" in required_types:
        try:
            from ..drivers.ti_mmwave import ti_mmwave_schema as _  # noqa: F401
        except Exception as e:
            warn(f"Could not load built-in TI mmWave driver: {e}", component="hostrf.device_manager")

    if "usrp_phaser" in required_types:
        try:
            from ..drivers.usrp_phaser import usrp_phaser_schema as _  # noqa: F401
        except Exception as e:
            warn(f"Could not load built-in USRP Phaser driver: {e}", component="hostrf.device_manager")

    # No drivers-dir copy for these: imported only when a device needs one, before the drivers dir
    # so a file there of the same type still wins. A missing library leaves just that type unserved.
    native = sorted(_NATIVE_TYPES & required_types)
    for module, status in load_builtin_drivers(f"remoteRF_host.drivers.{t}.{t}_schema" for t in native).items():
        if status != "ok":
            warn(f"Could not load built-in {module.rsplit('.', 2)[1]} driver: {status.removeprefix('error: ')}",
                 component="hostrf.device_manager")

    results = load_drivers()
    for fname, status in results.items():
        if status != "ok":
            warn(f"Driver load {fname}: {status}", component="hostrf.device_manager")


_reload_lock = threading.Lock()


def reload_devices(*, force: bool = False) -> bool:
    # MetaRequests each run on their own thread; two reloads at once would
    # each make every device and leave one set open.
    with _reload_lock:
        return _reload_devices_locked(force=force)


def _reload_devices_locked(*, force: bool) -> bool:
    with _state_lock:
        if not force and _loaded_signature == _reload_signature():
            return False
        gids = list(_devices)
    if not gids:  # first inventory load, before dynamic_v2 may be imported
        sm = getattr(sys.modules.get("remoteRF_host.server.dynamic_v2"), "session_manager", None)
        if sm is not None:
            sm.integrations.validate_inventory(_load_device_records())
        return _reload_devices_unfenced(force=force)
    from .dynamic_v2 import session_manager
    session_manager.integrations.validate_inventory(_load_device_records())
    with hardware_access.maintenance(gids):
        for gid in gids:
            session_manager.close_gid(gid)
        if any(session_manager.cleanup_pending(gid) for gid in gids):
            raise RuntimeError("native cleanup is still in progress; retry reload after it finishes")
        return _reload_devices_unfenced(force=force)


def _reload_devices_unfenced(*, force: bool) -> bool:
    global _loaded_signature

    sig = _reload_signature()
    with _state_lock:
        if not force and _loaded_signature == sig:
            return False

    records = _load_device_records()
    required_types = {str(rec.get("TYPE") or "").strip().lower() for rec in records.values()}
    _load_all_drivers(required_types)
    # Seeding a newly required packaged driver changes the driver-directory
    # signature. Cache the post-seed state so the tunnel agent does not
    # immediately reload and attempt to open the same USB radio twice.
    sig = _reload_signature()

    # Let go of serial ports and USB handles before make_device opens them again.
    with _state_lock:
        old_schemas = [st.schema for st in _devices.values() if st.schema is not None]
    for schema in old_schemas:
        native = getattr(schema, "device", None)
        if native is None:
            continue
        try:
            close_native = getattr(schema, "close_native_device", None)
            if callable(close_native):
                close_native()
            else:
                close = getattr(native, "close", None)
                if callable(close):
                    close()
                schema.bind(None)
        except Exception as e:
            warn(f"could not close a device before reloading: {e}", component="hostrf.device_manager")

    tmp_devices: Dict[int, _DeviceState] = {}
    tmp_info: Dict[int, str] = {}
    tmp_ser: Dict[int, str] = {}

    for gid, rec in sorted(records.items()):
        name = (rec.get("NAME") or f"device-{gid}").strip()
        ident = (rec.get("IDENT") or "").strip()
        dtype = (rec.get("TYPE") or "").strip().lower()

        if hardware_access.gate(gid).snapshot()["owner"] is not None:
            schema, ident2, dtype2 = _connect_from_record(rec, connect=False)
        else:
            schema, ident2, dtype2 = _connect_from_record(rec)

        tmp_devices[int(gid)] = _DeviceState(
            schema=schema,
            name=name,
            ident=ident2 or ident,
            dtype=dtype2 or dtype,
            init=dict(rec.get("INIT") or {}),
        )
        tmp_info[int(gid)] = name
        if ident:
            tmp_ser[int(gid)] = ident

    with _state_lock:
        for gid, st in tmp_devices.items():
            previous = _devices.get(gid)
            if previous is not None:
                st.io_lock = previous.io_lock
                st.reset_pending = previous.reset_pending
                st.epoch = previous.epoch
                st.reservation_tag = previous.reservation_tag
                st.lockout_bypass = previous.lockout_bypass
                st.blocked_tags = previous.blocked_tags
                st.granted_tags = previous.granted_tags
        _devices.clear()
        _devices.update(tmp_devices)

        devices_info.clear()
        devices_info.update(tmp_info)

        device_serialization.clear()
        device_serialization.update(tmp_ser)
        _loaded_signature = sig

    return True


_integrations_initialized = False


def _has_integration_state(root: Path | None = None) -> bool:
    base = Path(root) if root is not None else get_host_config_dir()
    return (base / "integrations.json").exists() or (base / "db" / "integrations").exists()


def initialize_integrations(root: Path | None = None):
    """Configure integration fencing and startup recovery before opening hardware."""
    global _integrations_initialized
    from remoterf_device_core.integrations.controller import initialize
    from .dynamic_v2 import session_manager

    base = Path(root) if root is not None else get_host_config_dir()
    session_manager.resume_admission()
    controller = initialize(session_manager, hardware_access, _load_device_records(), base)
    _integrations_initialized = True
    return controller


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
        warn(f"could not close local device cleanly: {exc}", component="hostrf.device_manager")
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

    PoE Plutos are always powered down within a bounded grace even when their
    gate is still owned (without releasing the gate/journal owner).
    """
    from remoterf_device_core.integrations import IntegrationError
    from remoterf_device_core.native_lifetime import submit_cleanup
    from .dynamic_v2 import session_manager

    with _state_lock:
        states = [
            (gid, state)
            for gid, state in _devices.items()
            if state.schema is not None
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
                if session_manager.cleanup_pending(gid):
                    return
                with hardware_access.gate(gid).maintenance():
                    record(_close_schema(state.schema))
        except IntegrationError:
            pass

    def close_poe(gid, state):
        gate = hardware_access.gate(gid)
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
                record(_close_schema(state.schema))
                return
            try:
                with gate.maintenance():
                    record(_close_schema(state.schema))
            except IntegrationError:
                if gate.snapshot()["owner"] is not None:
                    record(_close_schema(state.schema))

    for gid, state in states:
        if getattr(state.schema, "device", None) is None:
            continue
        if _is_poe_pluto_state(state, state.schema):
            th = threading.Thread(
                target=close_poe,
                args=(gid, state),
                name=f"hostrf-poe-shutdown-{gid}",
                daemon=True,
            )
            th.start()
            poe_threads.append(th)
            continue
        try:
            jobs.append(
                submit_cleanup(
                    lambda gid=gid: not session_manager.cleanup_pending(gid)
                    and not hardware_access.gate(gid).snapshot()["active_native"]
                    and not hardware_access.blocked(gid),
                    lambda gid=gid, state=state: close(gid, state),
                )
            )
        except Exception as exc:
            warn(f"could not schedule inventory cleanup for device {gid}: {exc}", component="hostrf.device_manager")
    deadline = time.monotonic() + 0.5
    for job in jobs:
        job.done.wait(max(0.0, deadline - time.monotonic()))
    for th in poe_threads:
        th.join(max(0.0, poe_deadline - time.monotonic()))
    return sum(completed)


if not _has_integration_state():
    reload_devices(force=True)


def get_all_devices() -> Dict[int, object]:
    with _state_lock:
        return {
            gid: st.schema
            for gid, st in _devices.items()
            if st.schema is not None
        }


def get_all_devices_str() -> Dict[int, str]:
    with _state_lock:
        return dict(devices_info)


def get_configured_devices() -> Dict[int, Dict[str, Any]]:
    with _state_lock:
        return {
            gid: {
                "device_id": int(gid),
                "type": st.dtype,
                "kind": st.dtype,
                "name": st.name,
                "label": st.name or f"Device {gid}",
                "serial": str(st.init.get("serial") or st.ident or ""),
                "ident": st.ident,
                "init": dict(st.init),
                "connected": st.schema is not None,
            }
            for gid, st in _devices.items()
        }


def device_exists(device_id: int | str) -> bool:
    try:
        did = int(device_id)
    except Exception:
        return False

    with _state_lock:
        st = _devices.get(did)
        return bool(st and st.schema is not None)


def get_device(*, id: int | str):
    try:
        did = int(id)
    except Exception:
        return None

    with _state_lock:
        st = _devices.get(did)
        if not st:
            return None
        return st.schema


def get_device_schema(device_id: int | str):
    try:
        did = int(device_id)
    except Exception:
        return None

    with _state_lock:
        st = _devices.get(did)
        if st is None:
            return None
        if st.schema is not None:
            return st.schema
        dtype = st.dtype

    if not dtype:
        return None

    try:
        return get_driver_class(dtype)()
    except KeyError:
        return None


def find_device_id_by_name(name: str):
    name_lower = str(name or "").strip().lower()
    if not name_lower:
        return None

    with _state_lock:
        for gid, st in _devices.items():
            if str(st.name or "").strip().lower() == name_lower:
                return int(gid)
    return None


def get_local_device_context(device_id: int) -> dict[str, Any] | None:
    """Return the local inventory context consumed by Dynamic v2 sessions."""
    try:
        did = int(device_id)
    except Exception:
        return None

    with _state_lock:
        st = _devices.get(did)
        if st is None or st.schema is None:
            return None
        return {
            "gid": did,
            "schema": st.schema,
            "dtype": st.dtype,
            "ident": st.ident,
            "name": st.name,
            "reserved": True,
            "io_lock": st.io_lock,
            "epoch": st.epoch,
            "reservation_tag": st.reservation_tag,
            "lockout_bypass": bool(st.lockout_bypass),
            "blocked_tags": st.blocked_tags,
            "granted_tags": st.granted_tags,
            "prepare": lambda: _reset_if_pending(did),
        }


def register_reservation_end_callback(callback) -> None:
    """Register cleanup invoked when the server closes a tunneled reservation."""
    if not callable(callback):
        raise TypeError("reservation callback must be callable")
    with _state_lock:
        if callback not in _reservation_end_callbacks:
            _reservation_end_callbacks.append(callback)


def _run_hook(gid: int, name: str, failed: str) -> Optional[Future]:
    """Bounded, ordered hooks; waiting for native cleanup consumes no worker."""
    from remoterf_device_core.native_lifetime import submit_cleanup
    from .dynamic_v2 import session_manager
    with _state_lock:
        st = _devices.get(gid)
        if st is None:
            return None
        hook = getattr(st.schema, name, None)
        if not callable(hook) and not callable(getattr(st.schema, "lockout_after_hook", None)):
            return None
        epoch = st.epoch
        if _reservation_hook_counts.get(gid, 0) >= 64:
            raise RuntimeError("device reservation hook queue is full")
        previous = _reservation_hooks.get(gid)
        future = Future()
        _reservation_hooks[gid] = future
        _reservation_hook_counts[gid] = _reservation_hook_counts.get(gid, 0) + 1

    def run():
        try:
            with _state_lock:
                current = _devices.get(gid) is st
            if current:
                with st.io_lock, hardware_access.native(gid):
                    with _state_lock:
                        if _devices.get(gid) is not st:
                            return
                    _reset_locked(st)
                    if (
                        name == "prepare_for_holder"
                        and st.epoch == epoch
                        and not session_manager.busy(gid)
                    ):
                        _invoke_hook(st, "prepare")
        except BaseException as exc:
            warn(f"{failed} gid={gid} failed: {exc}", component="hostrf.device_manager")
        finally:
            with _state_lock:
                count = _reservation_hook_counts[gid] - 1
                if count:
                    _reservation_hook_counts[gid] = count
                else:
                    _reservation_hook_counts.pop(gid, None)
            future.set_result(None)

    try:
        submit_cleanup(
            lambda: (previous is None or previous.done())
            and not session_manager.cleanup_pending(gid)
            and not hardware_access.blocked(gid),
            run,
        )
    except BaseException as exc:
        # Keep the failed tail observable and let later hooks advance. No native
        # action has run; callers see overload instead of a false success.
        with _state_lock:
            _reservation_hook_counts[gid] -= 1
        future.set_exception(exc)
        raise
    return future


def _clean_blocked_tags(blocked_tags) -> tuple[str, ...]:
    return clean_blocked_tags(blocked_tags)


def _clean_granted_tags(granted_tags) -> tuple[str, ...]:
    return clean_granted_tags(granted_tags)


def set_lockout_bypass(
    device_id: int | str,
    bypass: bool = False,
    tag: str = "",
    blocked_tags=(),
    granted_tags=(),
) -> None:
    clean_tags = _clean_blocked_tags(blocked_tags)
    clean_granted = _clean_granted_tags(granted_tags)
    with _state_lock:
        st = _devices.get(int(device_id))
        if st is not None:
            st.lockout_bypass = bool(bypass)
            st.blocked_tags = clean_tags
            st.granted_tags = clean_granted
            if st.schema is not None:
                # Only admission under io_lock may elevate an RPC's bypass.
                st.schema.lockout_bypass = False
            st.reservation_tag = tag
            st.epoch += 1


def _invoke_hook(st: _DeviceState, kind: str) -> None:
    hook = getattr(st.schema, "reset_for_next_holder" if kind == "reset" else "prepare_for_holder", None)
    failed = True
    try:
        if callable(hook):
            hook()
        failed = False
    finally:
        after = getattr(st.schema, "lockout_after_hook", None)
        if callable(after):
            after(kind, failed=failed)


def _reset_locked(st: _DeviceState) -> None:
    if not st.reset_pending:
        return
    st.reset_pending = False
    reset = getattr(st.schema, "reset_for_next_holder", None)
    failed = True
    try:
        if callable(reset):
            reset()
        failed = False
    except Exception as exc:
        warn(
            f"resetting {st.name or st.ident} for its next reservation failed: {exc}",
            component="hostrf.device_manager",
        )
    finally:
        after = getattr(st.schema, "lockout_after_hook", None)
        if callable(after):
            try:
                after("reset", failed=failed)
            except Exception as exc:
                warn(
                    f"lockout cleanup failed for {st.name or st.ident}: {exc}",
                    component="hostrf.device_manager",
                )


def _reset_if_pending(device_id: int) -> None:
    did = int(device_id)
    with _state_lock:
        st = _devices.get(did)
    if st is None:
        return
    with st.io_lock, hardware_access.native(did):
        with _state_lock:
            if _devices.get(did) is not st:
                return
        _reset_locked(st)


def verify_device_reservation(
    gid: int,
    epoch: int,
    schema: object,
    tag: str | None = None,
) -> None:
    """Require ``gid`` to still carry ``(epoch, schema, tag)`` under ``_state_lock``."""
    with _state_lock:
        st = _devices.get(gid)
        if st is None or st.epoch != epoch or st.schema is not schema or (tag is not None and tag != st.reservation_tag):
            raise RuntimeError("The reservation on this device changed; call again.")


def reset_before_rpc(
    gid: int,
    epoch: int,
    schema: object,
    tag: str | None = None,
    reset: bool = True,
    *,
    include_granted: bool = False,
):
    """Under io_lock: reject a queued call from an earlier holder, quiet TX (v2 leaves the reset to the queued hook), and return snapshotted tags."""
    with _state_lock:
        st = _devices.get(gid)
        if st is None or st.epoch != epoch or st.schema is not schema or (tag is not None and tag != st.reservation_tag):
            raise RuntimeError("The reservation on this device changed; call again.")
        blocked_tags = st.blocked_tags
        granted_tags = st.granted_tags
        schema.lockout_bypass = st.lockout_bypass
    if reset:
        _reset_locked(st)
        with _state_lock:
            cur = _devices.get(gid)
            if cur is not st or cur.epoch != epoch or cur.schema is not schema or (tag is not None and tag != cur.reservation_tag):
                raise RuntimeError("The reservation on this device changed; call again.")
            schema.lockout_bypass = cur.lockout_bypass
    if include_granted:
        return blocked_tags, granted_tags
    return blocked_tags


def prepare_reservation(
    device_id: int | str,
    bypass: bool = False,
    tag: str = "",
    resync: bool = False,
    blocked_tags=(),
    granted_tags=(),
) -> Optional[Future]:
    """The lab started a reservation on this device: ready it (a switched Pluto boots) for the holder."""
    gid = int(device_id)
    with _state_lock:
        previous_st = _devices.get(gid)
        previous_tag = previous_st.reservation_tag if previous_st is not None else ""
        previous_blocked = previous_st.blocked_tags if previous_st is not None else ()
        previous_granted = previous_st.granted_tags if previous_st is not None else ()
        set_lockout_bypass(
            gid,
            bypass,
            tag,
            blocked_tags=blocked_tags,
            granted_tags=granted_tags,
        )
        tag_changed = previous_tag != tag
        st = _devices.get(gid)
        new_blocked = st.blocked_tags if st is not None else ()
        new_granted = st.granted_tags if st is not None else ()
        new_epoch = st.epoch if st is not None else None
        policy_changed = (previous_blocked != new_blocked) or (previous_granted != new_granted)
        if resync and not tag_changed and not policy_changed:
            return None
        if not resync and st is not None and st.schema is not None:
            clear = getattr(type(st.schema), "clear_active_frequencies", None)
            if callable(clear):
                clear(st.schema)
    sm = getattr(sys.modules.get("remoteRF_host.server.dynamic_v2"), "session_manager", None)
    if sm is not None:
        try:
            if resync and not tag_changed:
                sm.sync_device_policy(
                    gid,
                    blocked_tags=new_blocked,
                    granted_tags=new_granted,
                    epoch=new_epoch,
                    reservation_tag=tag,
                )
            else:
                sm.close_gid(gid, wait=False)
        except Exception as exc:
            warn(f"session cleanup on reservation start failed for gid={gid}: {exc}", component="hostrf.device_manager")
    if resync:
        return None
    if bypass:
        info(f"lockout bypass on: device {device_id} (gid {gid})", component="hostrf.device_manager")
    return _run_hook(gid, "prepare_for_holder", "preparing")


def end_reservation(device_id: int | str) -> Optional[Future]:
    """The lab ended this device's reservation: close its sessions, then reset it for the next holder."""
    gid = int(device_id)
    with _state_lock:
        st = _devices.get(gid)
        if st is not None:
            if st.schema is not None:
                st.schema.lockout_bypass = False
                clear = getattr(type(st.schema), "clear_active_frequencies", None)
                if callable(clear):
                    clear(st.schema)
            st.lockout_bypass = False
            st.blocked_tags = ()
            st.granted_tags = ()
            st.reservation_tag = ""
            st.reset_pending = True
            st.epoch += 1
        callbacks = tuple(_reservation_end_callbacks)
    for callback in callbacks:
        try:
            callback(gid)
        except Exception as e:
            warn(f"reservation cleanup failed for gid={gid}: {e}", component="hostrf.device_manager")
    return _run_hook(gid, "reset_for_next_holder", "resetting")


def make_host_bridge_token(device_id: int | str) -> str:
    """Create a tunnel-internal token; it is accepted only inside the host agent."""
    return f"{_HOST_BRIDGE_TOKEN_PREFIX}{int(device_id)}"


def resolve_gid_for_token(token: str):
    value = str(token or "")
    if not value.startswith(_HOST_BRIDGE_TOKEN_PREFIX):
        return None
    try:
        gid = int(value[len(_HOST_BRIDGE_TOKEN_PREFIX):])
    except (TypeError, ValueError):
        return None
    return gid if device_exists(gid) else None


def token_matches_device(token: str, device_id: int) -> bool:
    return resolve_gid_for_token(token) == int(device_id)
