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

"""Dynamic v2 local-device control, sessions, handles, and sample streaming."""
from __future__ import annotations

import json
import math
import numbers
import queue
import re
import secrets
import threading
import time
import uuid
from collections.abc import Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from remoterf_device_core.idl.tags import (
    GRANT_ALL_TAG,
    blocked_tag_message,
    find_blocked_tag,
)
from remoterf_device_core.native_lifetime import Activity, submit_cleanup
from remoterf_device_core.integrations import IntegrationError
from remoterf_device_core.integrations.contract import freeze_device_limits
from remoterf_device_core.integrations.wire import INTEGRATION_METHODS, decode_request, validate_arguments, validate_result
from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts
from remoterf_device_core.drivers.adalm_pluto.poe import PoePluto, is_poe
from dataclasses import dataclass, field
from itertools import chain
from typing import Any

import numpy as np

from ..common.grpc import grpc_pb2, grpc_pb2_grpc
from ..common.grpc.v2_codec import decode_value, encode_value
from ..common.idl.v2 import (
    CONTROL_PROTOCOL_VERSION,
    SCHEMA_VERSION,
    STREAMING_PROTOCOL_VERSION,
    get_method_tags,
)
# Retained as a module attribute for integrations that patched the former
# policy loader. Runtime access is no longer gated by it.
from ..drivers.usrp.policy import USRPPolicy
from ..drivers.usrp.uhd_manifest import (
    HANDLE_METHOD_RETURN_TYPES,
    HANDLE_RETURN_METHODS,
)
from .device_manager import (
    ReservationChangedError,
    hardware_access,
    diag_blocks,
    get_local_device_context,
    is_master_token,
    register_reservation_end_callback,
    resolve_gid_for_token,
    token_matches_device,
    verify_device_reservation,
)
from .v2_errors import (
    RemoteRFNativeUHDError,
    RemoteRFOverloadError,
    RemoteRFPolicyError,
    RemoteRFProtocolError,
    RemoteRFReservationError,
    RemoteRFServerOverloadedError,
    RemoteRFSessionExpiredError,
    RemoteRFStaleHandleError,
    error_envelope,
)
from .host_dynamic_v2 import host_session_proxy

_HANDLE_PREFIX_BYTES = 32
_MAX_ASYNC_EVENTS = 256
INTEGRATIONS_SCHEMA_OPT_IN = "2.0+integrations"
_ALLOW_DURING_DIAG: ContextVar[bool] = ContextVar("_allow_during_diag", default=False)
_INTEGRATION_ROOT_TYPES = {
    "usrp": "uhd.usrp.MultiUSRP",
    "adalm_pluto": "adi.Pluto",
}


def _root_type_id(schema_v2: Mapping[str, Any] | None) -> str:
    if isinstance(schema_v2, Mapping):
        for item in schema_v2.get("objects") or ():
            if (
                isinstance(item, Mapping)
                and item.get("kind") == "remote_handle"
                and (item.get("ownership") or {}).get("root")
                and item.get("python_path")
            ):
                return str(item["python_path"])
        if schema_v2.get("device_type") == "adalm_pluto":
            return "adi.Pluto"
    return "uhd.usrp.MultiUSRP"


def _poe_attr(dev: Any, name: str, default: Any = None) -> Any:
    if dev is None:
        return default
    if isinstance(dev, PoePluto):
        return vars(dev).get(name, default)
    return getattr(dev, name, default)


def _is_poe_device(dev: Any) -> bool:
    if dev is None:
        return False
    if isinstance(dev, PoePluto):
        return True
    return callable(getattr(dev, "release_context", None)) and callable(getattr(dev, "power_down", None))


def _is_poe_pluto_session(session: "DeviceSession", context: Mapping[str, Any] | None) -> bool:
    if _is_poe_device(getattr(session.schema, "device", None)):
        return True
    inv_schema = context.get("schema") if isinstance(context, Mapping) else None
    if _is_poe_device(getattr(inv_schema, "device", None)):
        return True
    for schema in (session.schema, inv_schema):
        init = getattr(schema, "_inventory", None)
        if isinstance(init, Mapping) and is_poe(init):
            return True
    gate = hardware_access.gate(session.gid)
    return gate.journal is not None and gate.physical_id.startswith("adalm_pluto:serial:")


def _pluto_session_lost_grant(
    schema_v2: Mapping[str, Any] | None,
    blocked_tags: tuple[str, ...],
    granted_tags: tuple[str, ...],
) -> bool:
    if not isinstance(schema_v2, Mapping) or schema_v2.get("device_type") != "adalm_pluto":
        return False
    root_type = _root_type_id(schema_v2)
    tags = get_method_tags(schema_v2, root_type, "integration_start") or ("TX", "+SIDECAR")
    return find_blocked_tag(tags, blocked_tags, granted_tags) is not None


def _pluto_binding_metadata(session: "DeviceSession", inventory: Mapping[str, Any]) -> tuple[dict[str, str] | None, Mapping[str, Any] | None]:
    inv_schema = inventory.get("schema")
    init: Mapping[str, Any] | None = None
    for schema in (inv_schema, session.schema):
        candidate = getattr(schema, "_inventory", None)
        if isinstance(candidate, Mapping) and candidate:
            init = candidate
            break
    dev = getattr(session.schema, "device", None) or getattr(inv_schema, "device", None)
    serial = str((init.get("serial") if init else None) or _poe_attr(dev, "_serial", "") or "").strip().lower()
    ip = str((init.get("ip") if init else None) or _poe_attr(dev, "_ip", "") or "").strip()
    selector = {"serial": serial, "uri": f"ip:{ip}"} if serial and ip else None
    lockouts = getattr(inv_schema, "_lockouts", None)
    if lockouts is None:
        lockouts = getattr(session.schema, "_lockouts", None)
    if lockouts is not None and not isinstance(lockouts, Mapping):
        raise IntegrationError(
            "invalid_configuration",
            "Pluto lockout configuration must be a mapping",
        )
    if lockouts is None and init is not None:
        try:
            lockouts = parse_lockouts(init)
        except (TypeError, ValueError) as exc:
            raise IntegrationError(
                "invalid_configuration",
                f"invalid Pluto lockout configuration: {exc}",
            ) from None
    try:
        frozen = freeze_device_limits(lockouts) if lockouts is not None else None
    except IntegrationError:
        raise
    except (TypeError, ValueError) as exc:
        raise IntegrationError(
            "invalid_configuration",
            f"invalid Pluto device limits: {exc}",
        ) from None
    return selector, frozen
_MAX_SAMPLE_PAYLOAD_BYTES = 4 * 1024 * 1024
_MAX_SESSIONS = 64
_MAX_HANDLES_PER_SESSION = 64
_MAX_CREDITS = 64
_RX_PREFETCH_BATCH_SAMPS = 64 * 1024
_MAX_RX_PREFETCH_BATCHES = 16
SC16_DTYPE = np.dtype([("re", "<i2"), ("im", "<i2")])
_SC16_WIRE_DTYPE = "sc16"
_CPU_FORMAT_DTYPES = {
    "fc32": np.dtype(np.complex64),
    "fc64": np.dtype(np.complex128),
    "sc16": SC16_DTYPE,
    "f32": np.dtype(np.float32),
    "f64": np.dtype(np.float64),
}
_SAMPLE_DTYPES = {
    "<c8": np.dtype("<c8"),
    "<c16": np.dtype("<c16"),
    _SC16_WIRE_DTYPE: SC16_DTYPE,
    "<i2": np.dtype("<i2"),
    "<f4": np.dtype("<f4"),
    "<f8": np.dtype("<f8"),
}


def _opaque_id(prefix: str) -> str:
    return f"{prefix}_{secrets.token_urlsafe(_HANDLE_PREFIX_BYTES)}"


def _uhd_type_name(value: Any) -> str:
    cls = type(value)
    return f"{cls.__module__}.{cls.__name__}"


def _call_value(value: Any, name: str, default=None):
    target = getattr(value, name, None)
    if callable(target):
        try:
            return target()
        except Exception:
            return default
    return target if target is not None else default


def _sample_dtype(value: str) -> np.dtype:
    """Accept only the canonical wire sample dtype tags."""
    dtype = _SAMPLE_DTYPES.get(str(value))
    if dtype is None:
        raise RemoteRFProtocolError(
            f"unsupported or non-canonical sample dtype: {value!r}"
        )
    return dtype


def _sample_dtype_tag(dtype: np.dtype) -> str:
    """Return the canonical wire tag for a validated sample dtype."""
    if dtype == SC16_DTYPE:
        return _SC16_WIRE_DTYPE
    return dtype.str


def _native_uhd_buffer(array: np.ndarray) -> np.ndarray:
    """Return the zero-copy NumPy view passed to UHD's Python RX/TX streamer.

    fc32/fc64/f32/f64 pass through unchanged. For sc16, UHD's Python pybind11
    streamer binding expects a 4-byte scalar buffer whose trailing axis is the
    sample count (np.int32) rather than a structured void dtype; viewing
    SC16_DTYPE as np.int32 shares the backing memory without copying. Needs real
    USRP hardware to confirm UHD 4.10's sc16 buffer handling on RX and TX.
    """
    if array.dtype == SC16_DTYPE:
        return array.view(np.int32)
    return array


_RX_WAIT_SLICE_SEC = 0.1
_STOP_STREAM_MODES = frozenset({"stop_cont", "stop_continuous"})


def _sample_timeout(value: float) -> float:
    timeout = float(value)
    if not math.isfinite(timeout) or timeout < 0:
        raise RemoteRFProtocolError(
            "sample timeout must be finite and non-negative"
        )
    return timeout


def _stream_cmd_mode(command: Any) -> str:
    if isinstance(command, Mapping):
        if "__remoterf_handle_arg__" in command:
            return ""
        raw_mode = command.get("stream_mode", command.get("mode", ""))
    else:
        raw_mode = getattr(command, "stream_mode", getattr(command, "mode", ""))
    return str("" if raw_mode is None else raw_mode).rsplit(".", 1)[-1].lower()


def _is_stop_stream_cmd(
    args: Mapping[str, Any] | None,
    positional_args: list[Any] | None,
) -> bool:
    if positional_args:
        cmd = positional_args[0]
    elif isinstance(args, Mapping):
        cmd = args.get("stream_cmd")
        if cmd is None:
            cmd = args.get("rate")
    else:
        cmd = None
    return _stream_cmd_mode(cmd) in _STOP_STREAM_MODES


def _matches_wire_type(value: Any, wire_type: str) -> bool:
    if value is None:
        return "None" in str(wire_type).split("|") or wire_type == "any"
    for choice in (part.strip() for part in str(wire_type or "any").split("|")):
        if choice == "any":
            return True
        if choice == "bool" and isinstance(value, (bool, np.bool_)):
            return True
        if (
            choice == "int"
            and isinstance(value, (numbers.Integral, np.integer))
            and not isinstance(value, bool)
        ):
            return True
        if (
            choice == "float"
            and isinstance(value, (numbers.Real, np.integer, np.floating))
            and not isinstance(value, bool)
        ):
            return True
        if choice == "str" and isinstance(value, str):
            return True
        if choice == "bytes" and isinstance(value, bytes):
            return True
        if (
            choice == "complex"
            and isinstance(value, (numbers.Complex, np.number))
            and not isinstance(value, bool)
        ):
            return True
        if choice.startswith("list") and isinstance(value, (list, tuple, np.ndarray)):
            if "[" not in choice:
                return True
            item_type = choice.partition("[")[2].rpartition("]")[0]
            return all(_matches_wire_type(item, item_type) for item in value)
        if choice.startswith("dict") and isinstance(value, dict):
            return True
        if choice == "ndarray" and isinstance(value, np.ndarray):
            return True
        if choice.startswith("uhd.") and isinstance(value, dict):
            return True
    return False


def _accepts(parameter: dict, value: Any) -> bool:
    if value is None and not parameter.get("required", True):
        return True
    return _matches_wire_type(value, str(parameter.get("type") or "any"))


def _validate_overload(
    descriptor: dict,
    overload_id: str,
    args: dict[str, Any],
    positional_args: list[Any],
) -> str:
    candidates = list(descriptor.get("overloads") or ())
    if not overload_id:
        if len(candidates) != 1:
            raise RemoteRFOverloadError(
                f"{descriptor['name']} requires an explicit overload id"
            )
        selected = candidates[0]
    else:
        selected = next(
            (candidate for candidate in candidates if candidate.get("id") == overload_id),
            None,
        )
        if selected is None:
            raise RemoteRFOverloadError(
                f"unknown overload {overload_id!r} for {descriptor['name']}"
            )

    allowed: set[str] = set()
    accepts_positional = False
    accepts_keywords = False
    positional_index = 0
    for parameter in selected.get("parameters", ()):
        kind = parameter.get("kind", "positional_or_keyword")
        name = str(parameter["name"])
        if kind == "positional_only":
            accepts_positional = True
            if positional_index < len(positional_args):
                value = positional_args[positional_index]
                positional_index += 1
                if not _accepts(parameter, value):
                    raise RemoteRFOverloadError(
                        f"argument {name!r} does not match "
                        f"{parameter.get('type', 'any')}"
                    )
            elif parameter.get("required", True):
                raise RemoteRFOverloadError(
                    f"missing required argument {name!r} for "
                    f"{descriptor['name']}"
                )
            continue
        if kind == "var_positional":
            accepts_positional = True
            positional_index = len(positional_args)
            continue
        if kind == "var_keyword":
            accepts_keywords = True
            continue
        allowed.add(name)
        if parameter.get("required", True) and name not in args:
            raise RemoteRFOverloadError(
                f"missing required argument {name!r} for {descriptor['name']}"
            )
        if name in args and not _accepts(parameter, args[name]):
            raise RemoteRFOverloadError(
                f"argument {name!r} does not match {parameter.get('type', 'any')}"
            )

    unexpected = set(args) - allowed
    if unexpected and not accepts_keywords:
        raise RemoteRFOverloadError(
            f"unexpected arguments for {descriptor['name']}: {sorted(unexpected)}"
        )
    if len(positional_args) > positional_index:
        raise RemoteRFOverloadError(
            f"unexpected positional arguments for {descriptor['name']}"
        )
    if positional_args and not accepts_positional:
        raise RemoteRFOverloadError(
            f"unexpected positional arguments for {descriptor['name']}"
        )
    return str(selected.get("id") or "")


def snapshot_native(value: Any):
    """Convert UHD/pybind values into portable tagged value snapshots."""
    if value is None or isinstance(value, (str, bool, int, float, bytes, np.ndarray)):
        return value
    class_name = type(value).__name__.lower()
    if isinstance(value, np.generic):
        return value.item()
    if isinstance(value, complex):
        return value
    if isinstance(value, Mapping) and "device_addr" not in class_name:
        return {str(key): snapshot_native(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [snapshot_native(item) for item in value]

    if "device_addr" in class_name:
        items = {}
        try:
            for key in value.keys():
                items[str(key)] = str(value[key])
        except Exception:
            raw = _call_value(value, "to_string", str(value))
            for item in str(raw or "").split(","):
                if "=" in item:
                    key, raw_value = item.split("=", 1)
                    items[key.strip()] = raw_value.strip()
        return {"__uhd_type__": "DeviceAddr", "items": items}

    if "time_spec" in class_name or (
        hasattr(value, "get_real_secs") and hasattr(value, "get_full_secs")
    ):
        return {
            "__uhd_type__": "TimeSpec",
            "secs": float(value.get_real_secs()),
        }

    if "meta_range" in class_name:
        ranges = []
        try:
            ranges = [snapshot_native(item) for item in value]
        except TypeError:
            pass
        start = snapshot_native(_call_value(value, "start"))
        stop = snapshot_native(_call_value(value, "stop"))
        step = snapshot_native(_call_value(value, "step"))
        if not ranges and start is not None and stop is not None:
            # UHD 4.10's Python MetaRange exposes aggregate methods but is not
            # iterable on every build. Preserve that interval as one Range so
            # clients do not decode a valid hardware range as an empty list.
            ranges = [
                {
                    "__uhd_type__": "Range",
                    "start": start,
                    "stop": stop,
                    "step": step,
                }
            ]
        return {
            "__uhd_type__": "MetaRange",
            "ranges": ranges,
            "start": start,
            "stop": stop,
            "step": step,
        }

    if class_name == "range" or class_name.endswith("_range"):
        return {
            "__uhd_type__": "Range",
            "start": snapshot_native(_call_value(value, "start")),
            "stop": snapshot_native(_call_value(value, "stop")),
            "step": snapshot_native(_call_value(value, "step")),
        }

    if "tune_result" in class_name:
        fields = (
            "clipped_rf_freq", "target_rf_freq", "actual_rf_freq",
            "target_dsp_freq", "actual_dsp_freq",
        )
        return {
            "__uhd_type__": "TuneResult",
            **{name: snapshot_native(getattr(value, name, None)) for name in fields},
        }

    if "tune_request" in class_name:
        fields = (
            "target_freq", "lo_offset", "rf_freq", "dsp_freq",
            "rf_freq_policy", "dsp_freq_policy", "args",
        )
        return {
            "__uhd_type__": "TuneRequest",
            **{name: snapshot_native(getattr(value, name, None)) for name in fields},
        }

    if "sensor_value" in class_name:
        fields = ("name", "value", "unit", "type")
        return {
            "__uhd_type__": "SensorValue",
            **{name: snapshot_native(getattr(value, name, None)) for name in fields},
            "pretty": str(value),
        }

    if "rx_metadata" in class_name:
        error = getattr(value, "error_code", None)
        return {
            "__uhd_type__": "RXMetadata",
            "error_code": str(error).split(".")[-1] if error is not None else "none",
            "error_code_repr": str(error) if error is not None else "none",
            "has_time_spec": getattr(value, "has_time_spec", None),
            "time_spec": snapshot_native(getattr(value, "time_spec", None)),
            "more_fragments": getattr(value, "more_fragments", None),
            "fragment_offset": getattr(value, "fragment_offset", None),
            "out_of_sequence": getattr(value, "out_of_sequence", None),
        }

    if "async_metadata" in class_name:
        event = getattr(value, "event_code", None)
        return {
            "__uhd_type__": "TXAsyncMetadata",
            "event_code": str(event).split(".")[-1] if event is not None else "",
            "event_code_repr": str(event) if event is not None else "",
            "has_time_spec": getattr(value, "has_time_spec", None),
            "time_spec": snapshot_native(getattr(value, "time_spec", None)),
            "channel": getattr(value, "channel", None),
            "user_payload": snapshot_native(getattr(value, "user_payload", None)),
        }

    if "subdev_spec_pair" in class_name:
        return {
            "__uhd_type__": "SubdevSpecPair",
            "db_name": str(getattr(value, "db_name", "")),
            "sd_name": str(getattr(value, "sd_name", "")),
        }

    if "subdev_spec" in class_name:
        return {"__uhd_type__": "SubdevSpec", "spec": str(value)}

    if "stream_args" in class_name:
        return {
            "__uhd_type__": "StreamArgs",
            "cpu_format": str(getattr(value, "cpu_format", "")),
            "otw_format": str(getattr(value, "otw_format", "")),
            "args": snapshot_native(getattr(value, "args", None)),
            "channels": snapshot_native(getattr(value, "channels", [])),
        }

    if "stream_cmd" in class_name:
        mode = getattr(value, "stream_mode", getattr(value, "mode", ""))
        return {
            "__uhd_type__": "StreamCMD",
            "mode": str(mode).split(".")[-1],
            "num_samps": getattr(value, "num_samps", 0),
            "stream_now": getattr(value, "stream_now", True),
            "time_spec": snapshot_native(getattr(value, "time_spec", None)),
        }

    if "tx_metadata" in class_name:
        return {
            "__uhd_type__": "TXMetadata",
            "has_time_spec": getattr(value, "has_time_spec", False),
            "time_spec": snapshot_native(getattr(value, "time_spec", None)),
            "start_of_burst": getattr(value, "start_of_burst", False),
            "end_of_burst": getattr(value, "end_of_burst", False),
        }

    if hasattr(value, "get_type") and hasattr(value, "is_bypassed"):
        pretty = str(value)

        def pretty_int(label, default=0):
            match = re.search(
                rf"^\s*{re.escape(label)}:\s*(\d+)\s*$",
                pretty,
                flags=re.MULTILINE,
            )
            return int(match.group(1)) if match else default

        fields = {
            "__uhd_type__": "FilterInfoBase",
            "native_class": class_name,
            "filter_type": str(value.get_type()).split(".")[-1],
            "bypassed": bool(value.is_bypassed()),
            "position": pretty_int("position index"),
            "pretty": pretty,
        }
        method_fields = {
            "get_analog_type": "analog_type",
            "get_cutoff": "cutoff",
            "get_rolloff": "rolloff",
            "get_output_rate": "output_rate",
            "get_input_rate": "input_rate",
            "get_interpolation": "interpolation",
            "get_decimation": "decimation",
            "get_tap_full_scale": "tap_full_scale",
            "get_taps": "taps",
        }
        for getter, field_name in method_fields.items():
            target = getattr(value, getter, None)
            if callable(target):
                fields[field_name] = snapshot_native(target())
        if "taps" in fields:
            fields["max_num_taps"] = pretty_int(
                "max num taps",
                len(fields["taps"]),
            )
        return fields

    enum_name = getattr(value, "name", None)
    if isinstance(enum_name, str):
        return enum_name

    public_fields = {}
    for name in dir(value):
        if name.startswith("_"):
            continue
        try:
            item = getattr(value, name)
        except Exception:
            continue
        if callable(item):
            continue
        if isinstance(item, (str, bool, int, float, complex, type(None))):
            public_fields[name] = snapshot_native(item)
    if public_fields:
        return {
            "__uhd_type__": type(value).__name__,
            "__native_path__": _uhd_type_name(value),
            **public_fields,
        }
    return str(value)


@dataclass
class HandleEntry:
    handle: str
    type_id: str
    value: Any
    parent: str | None
    generation: int
    lock: threading.RLock = field(default_factory=threading.RLock)
    closed: bool = False
    sequence: int = -1
    active_operation: str = ""
    async_events: queue.Queue = field(
        default_factory=lambda: queue.Queue(maxsize=_MAX_ASYNC_EVENTS)
    )
    stop_event: threading.Event = field(default_factory=threading.Event)
    worker: threading.Thread | None = None
    async_overflowed: bool = False
    stream_channels: list[int] = field(default_factory=list)
    cpu_format: str = ""
    rx_prefetch: queue.Queue = field(
        default_factory=lambda: queue.Queue(maxsize=_MAX_RX_PREFETCH_BATCHES)
    )
    rx_prefetch_stop: threading.Event = field(default_factory=threading.Event)
    rx_worker: threading.Thread | None = None
    # Only native recv calls: a prefetch worker outliving its 0.5 s stop join
    # must never recv on the streamer alongside its successor or a direct recv.
    rx_recv_lock: threading.Lock = field(default_factory=threading.Lock)
    rx_prefetch_overflowed: bool = False
    rx_pending: tuple[np.ndarray, dict, int] | None = None
    rx_stop_generation: int = 0


@dataclass
class DeviceSession:
    # Lock order across this module:
    #   session.control_lock -> entry.lock -> entry.rx_recv_lock
    #   -> short bookkeeping (session_manager._lock / session.lifecycle_lock / hardware_access.native).
    # Never acquire session.control_lock while holding entry.lock, entry.rx_recv_lock,
    # or session.lifecycle_lock; never hold bookkeeping locks across native calls or waits.
    session_id: str
    token: str
    gid: int
    schema: Any
    schema_v2: dict
    root_handle: str
    capabilities: dict
    handles: dict[str, HandleEntry] = field(default_factory=dict)
    control_lock: threading.RLock = field(default_factory=threading.RLock)
    lifecycle_lock: threading.RLock = field(default_factory=threading.RLock)
    closed: bool = False
    activity: Activity = field(default_factory=Activity)
    closing_handles: dict = field(default_factory=dict)
    cleanup: Any = None
    cleanup_error: bool = False
    retired_handles: list = field(default_factory=list)
    created_monotonic: float = field(default_factory=time.monotonic)
    rx_stop_generation: int = 0
    bypass_tag_blacklist: bool = False
    blocked_tags: tuple[str, ...] = ()
    granted_tags: tuple[str, ...] = ()
    reservation: tuple[str, str] | None = None


def _refuse_partner_token(token: str) -> None:
    """A HOME-minted token for a partner lab's device has no v2 session here:
    the Client carries Dynamic v2 to the owner over the device plane
    (``DynamicV2:<Operation>:WIRE``), which the HOME does federate. Say so as a
    protocol error naming the owner, not as a dead reservation."""
    from .reservation import reservation_handler

    plane = getattr(reservation_handler, "federation_devices", None)
    route = plane.resolve_token(token) if plane is not None else None
    if route is not None:
        raise RemoteRFProtocolError(
            "partner devices take Dynamic v2 over the device plane",
            details={"federated": str(route["owner_deployment_id"])},
        )


class SessionManager:
    def __init__(self):
        self._lock = threading.RLock()
        self._sessions: dict[str, DeviceSession] = {}
        self._session_by_gid: dict[int, str] = {}
        self._opening_gids: set[int] = set()
        self._generation = 0
        self._closing_sessions = {}
        self._epochs = {}
        self._stopping = False
        self._cleanup_failures = 0
        from .integration_controller import Controller
        self.integrations = Controller()

    def _next_generation(self) -> int:
        with self._lock:
            self._generation += 1
            return self._generation

    def busy(self, gid: int) -> bool:
        """A live or opening session holds this device."""
        with self._lock:
            return (hardware_access.blocked(gid) or gid in self._opening_gids or self._session_by_gid.get(gid) in self._sessions
                    or any(s.gid == gid for s in self._closing_sessions.values()))

    def cleanup_pending(self, gid):
        with self._lock:
            return int(gid) in self._opening_gids or any(s.gid == int(gid) for s in self._closing_sessions.values())

    @staticmethod
    def integration_gate(gid):
        return hardware_access.gate(gid)

    def integration_binding(self, session_id, *, work_dir, resources_released):
        """Internal binding for configured, durably fenced lab-local USRPs and PoE Plutos.

        The deployment must install a canonical physical gate shared by every
        alias before this can succeed. Resource verification comes from trusted
        supervision, never the client.
        """
        from remoterf_device_core.integrations import IntegrationError
        from remoterf_device_core.integrations.runtime import Binding

        session = self.get(session_id)
        inventory = get_local_device_context(session.gid)
        gate = hardware_access.gate(session.gid)
        dtype = inventory["dtype"] if inventory else None
        if not inventory or dtype not in _INTEGRATION_ROOT_TYPES or gate.journal is None:
            raise IntegrationError("unsupported", "physical ownership has not been configured")
        is_pluto = dtype == "adalm_pluto"
        if is_pluto and not _is_poe_pluto_session(session, inventory):
            raise IntegrationError("unsupported_device", "integrations require a configured PoE ADALM-Pluto")
        root = self.get_handle(session, session.root_handle)
        generation = root.generation
        handoff_device: list[Any] = [None]
        needs_safe_park = [False]
        park_or_restore_started = [False]
        pluto_selector, pluto_limits = (
            _pluto_binding_metadata(session, inventory) if is_pluto else (None, None)
        )

        def authority():
            if session.closed or not token_matches_device(session.token, session.gid):
                return False
            if session.reservation is not None:
                try:
                    verify_device_reservation(session.gid, session.reservation)
                except ReservationChangedError:
                    return False
            return True

        def claim(acquire):
            aliases = set(hardware_access.aliases(gate))
            alias_schemas = [
                (alias_gid, context["schema"])
                for alias_gid in aliases
                if (context := get_local_device_context(alias_gid)) is not None
            ]
            # Never wait behind a long root call on the startup/RPC thread.
            if not session.control_lock.acquire(blocking=False):
                raise IntegrationError("device_busy", "native control is active")
            try:
                with session.lifecycle_lock:
                    if not authority():
                        raise IntegrationError("expired", "reservation authority ended")
                    if root.generation != generation:
                        raise IntegrationError("stale_owner", "native ownership generation has changed")
                    if session.cleanup_error:
                        raise IntegrationError("recovery_required", "a native resource failed cleanup")
                    if (session.closing_handles or len(session.handles) != 1
                            or not session.activity.idle() or root.value is None):
                        raise IntegrationError("device_busy", "close all native child handles before handoff")
                    with self._lock, gate.transition():
                        others = list(self._sessions.values()) + list(self._closing_sessions.values())
                        session_dev = getattr(session.schema, "device", None)
                        other_alias_holds_device = any(
                            (alias_dev := getattr(schema, "device", None)) is not None
                            and not (
                                is_pluto
                                and alias_gid == session.gid
                                and alias_dev is session_dev
                            )
                            for alias_gid, schema in alias_schemas
                        )
                        if (any(other is not session and other.gid in aliases for other in others)
                                or self._opening_gids.intersection(aliases)
                                or other_alias_holds_device):
                            raise IntegrationError("device_busy", "another physical alias still owns native resources")
                        return acquire()
            finally:
                session.control_lock.release()

        def release_native():
            with session.control_lock:
                dev = session.schema.device
                root.value = None  # a root handle must not pin the old native radio
                if is_pluto:
                    if dev is not None:
                        handoff_device[0] = dev
                    elif handoff_device[0] is not None:
                        dev = handoff_device[0]
                    try:
                        power_off_failed = bool(_poe_attr(dev, "_power_off_failed", False))
                        fault = _poe_attr(dev, "fault", None)
                        powered = bool(
                            _poe_attr(dev, "_powered", False)
                            or (not isinstance(dev, PoePluto) and getattr(dev, "powered", False))
                        )
                        pluto_handle = _poe_attr(dev, "_pluto", None)
                        was_standby = (
                            dev is not None
                            and getattr(dev, "power_state", None) == "standby"
                            and not power_off_failed
                            and not powered
                            and fault is None
                            and pluto_handle is None
                        )
                        if not (was_standby and not authority()):
                            needs_safe_park[0] = True
                        if dev is not None:
                            if was_standby and authority():
                                dev.power_up()
                                was_standby = False
                            radio = _poe_attr(dev, "_pluto", None)
                            quiet = getattr(session.schema, "_quiet_pluto_tx_for_handoff", None)
                            if (
                                isinstance(dev, PoePluto)
                                and radio is not None
                                and callable(quiet)
                                and hasattr(radio, "disable_dds")
                            ):
                                try:
                                    quiet(radio)
                                except Exception:
                                    dev.power_down()
                                    raise
                            release_ctx = getattr(dev, "release_context", None)
                            if callable(release_ctx):
                                release_ctx()
                            else:
                                session.schema.close_native_device()
                    finally:
                        session.schema.device = None
                        clear_freq = getattr(session.schema, "clear_active_frequencies", None)
                        if callable(clear_freq):
                            clear_freq()
                else:
                    session.schema.close_native_device()

        def native_released():
            if root.value is not None or session.schema.device is not None:
                return False
            if is_pluto and handoff_device[0] is not None:
                if _poe_attr(handoff_device[0], "_pluto", None) is not None:
                    return False
                if park_or_restore_started[0] and (
                    needs_safe_park[0]
                    or bool(_poe_attr(handoff_device[0], "_power_off_failed", False))
                ):
                    return False
            elif is_pluto and park_or_restore_started[0] and needs_safe_park[0]:
                return False
            return True

        def _safe_park_pluto():
            if not is_pluto:
                return
            park_or_restore_started[0] = True
            dev = handoff_device[0]
            if not needs_safe_park[0] and not bool(_poe_attr(dev, "_power_off_failed", False)):
                return
            if dev is None:
                raise IntegrationError("recovery_required", "PoE Pluto handle is unavailable for power-off safe-park")
            try:
                dev.power_down()
            except Exception as exc:
                raise IntegrationError("recovery_required", "PoE Pluto power-off failed; radio TX state is unknown") from exc
            if bool(_poe_attr(dev, "_power_off_failed", False)):
                raise IntegrationError("recovery_required", "PoE Pluto reported power-off failure; radio TX state is unknown")
            needs_safe_park[0] = False

        def restore_native():
            with session.control_lock:
                if is_pluto:
                    park_or_restore_started[0] = True
                    _safe_park_pluto()
                    if not authority():
                        raise IntegrationError("expired", "reservation ended during native reacquisition")
                live_ctx = get_local_device_context(session.gid)
                inv_schema = (live_ctx or inventory).get("schema", inventory["schema"])
                live = inv_schema.create_session_schema()
                try:
                    self._inherit_freq_limits(inv_schema, live, live_ctx)
                    metadata = live.build_session_metadata_v2()
                    with session.lifecycle_lock:
                        if not authority():
                            raise IntegrationError("expired", "reservation ended during native reacquisition")
                        metadata["remote_resource_limits"] = session.capabilities.get("remote_resource_limits", {})
                        metadata["application_integrations"] = self.integrations.capabilities()
                        session.schema = live
                        session.capabilities = metadata
                        root.value = live.device
                        root.generation = self._next_generation()
                except BaseException:
                    live.close_native_device()
                    raise

        return Binding(gate, str(session.gid), dtype, session.session_id, generation,
                       work_dir, authority, release_native, native_released, restore_native,
                       resources_released, claim, selector=pluto_selector,
                       device_limits=pluto_limits,
                       park_native=_safe_park_pluto if is_pluto else None)

    def metrics(self) -> dict[str, int]:
        """Return bounded-resource counters for server status/monitoring hooks."""
        with self._lock:
            sessions = list(self._sessions.values())
            opening = len(self._opening_gids)
            closing = len(self._closing_sessions)
        handles = []
        for session in sessions:
            with session.lifecycle_lock:
                handles.extend(session.handles.values())
        return {
            "sessions": len(sessions),
            "opening_sessions": opening,
            "closing_sessions": closing,
            "failed_native_cleanups": self._cleanup_failures,
            "closing_handles": sum(len(s.closing_handles) for s in sessions),
            "handles": len(handles),
            "async_queue_depth": sum(entry.async_events.qsize() for entry in handles),
            "async_queue_overflows": sum(
                1 for entry in handles if entry.async_overflowed
            ),
            "rx_prefetch_queue_depth": sum(
                entry.rx_prefetch.qsize() for entry in handles
            ),
            "rx_prefetch_queue_overflows": sum(
                1 for entry in handles if entry.rx_prefetch_overflowed
            ),
        }

    def _is_configured_pluto(self, gid: int) -> bool:
        gate = hardware_access.gate(int(gid))
        if gate.journal is not None and gate.physical_id.startswith("adalm_pluto:serial:"):
            return True
        cfg = getattr(self.integrations, "config", None)
        devices = getattr(cfg, "devices", None)
        return isinstance(devices, Mapping) and int(gid) in devices

    def _is_pluto_integration_eligible(self, gid: int, schema: Any, context: Mapping[str, Any] | None) -> bool:
        if not self._is_configured_pluto(gid):
            return False
        if _is_poe_device(getattr(schema, "device", None)):
            return True
        init = getattr(schema, "_inventory", None)
        return isinstance(init, Mapping) and is_poe(init)

    def schema_for_token(self, token: str, *, include_integrations_only: bool = False) -> dict:
        _refuse_partner_token(token)
        gid = resolve_gid_for_token(token)
        if gid is None:
            raise RemoteRFReservationError("invalid token or inactive reservation")
        context = get_local_device_context(gid)
        if context is None:
            raise RemoteRFReservationError(
                "Dynamic v2 currently supports local devices only"
            )
        schema = context["schema"]
        if context.get("dtype") == "adalm_pluto" and not self._is_pluto_integration_eligible(gid, schema, context):
            raise RemoteRFProtocolError(
                f"device type {context['dtype']!r} does not publish schema v2"
            )
        factory = getattr(schema, "get_idl_v2", None)
        if not callable(factory):
            raise RemoteRFProtocolError(
                f"device type {context['dtype']!r} does not publish schema v2"
            )
        schema_v2 = factory()
        family = (schema_v2.get("native_api") or {}).get("family")
        if not include_integrations_only and family and family != "uhd-python":
            raise RemoteRFProtocolError(
                f"device type {context['dtype']!r} does not publish schema v2"
            )
        return schema_v2

    def open(self, token: str, requested_schema_hash: str = "") -> DeviceSession:
        _refuse_partner_token(token)
        gid = resolve_gid_for_token(token)
        if gid is None:
            raise RemoteRFReservationError("invalid token or inactive reservation")
        context = get_local_device_context(gid) or {}
        with hardware_access.native(gid), context.get("io_lock", nullcontext()):
            prepare = context.get("prepare")
            if prepare is not None:
                prepare()
            return self._open_admitted(token, requested_schema_hash, admitted_gid=gid,
                                       admitted_schema=context.get("schema"))

    def _open_admitted(self, token: str, requested_schema_hash: str = "", *,
                       admitted_gid: int, admitted_schema) -> DeviceSession:
        _refuse_partner_token(token)
        gid = resolve_gid_for_token(token)
        if gid is None:
            raise RemoteRFReservationError("invalid token or inactive reservation")
        if gid != admitted_gid:
            raise RemoteRFReservationError("device authority changed; retry open")
        if diag_blocks(gid):
            raise RemoteRFReservationError("the device is under diagnostics; try again in a few minutes")
        context = get_local_device_context(gid)
        if context is None:
            raise RemoteRFReservationError(
                "Dynamic v2 currently supports local devices only"
            )
        inventory_schema = context["schema"]
        if inventory_schema is not admitted_schema:
            raise RemoteRFReservationError("device inventory changed; retry open")
        is_master = is_master_token(token)
        reservation = context.get("reservation")
        session_blocked_tags = () if is_master else tuple(context.get("blocked_tags", ()) or ())
        session_granted_tags = (
            (GRANT_ALL_TAG,)
            if is_master
            else tuple(context.get("granted_tags", ()) or ())
        )
        schema_v2 = self.schema_for_token(token, include_integrations_only=True)
        if requested_schema_hash and requested_schema_hash != schema_v2["schema_hash"]:
            raise RemoteRFProtocolError(
                "client schema hash is stale",
                details={
                    "requested": requested_schema_hash,
                    "current": schema_v2["schema_hash"],
                },
            )

        with self._lock:
            # Under the lock diag's busy() takes after its hold: one of the two sees the other.
            if diag_blocks(gid):
                raise RemoteRFReservationError("the device is under diagnostics; try again in a few minutes")
            if self._stopping:
                raise RemoteRFReservationError("device runtime is stopping")
            if any(s.gid == gid for s in self._closing_sessions.values()):
                raise RemoteRFReservationError("previous native cleanup is still in progress")
            epoch = self._epochs.get(gid, 0)
            if gid in self._opening_gids:
                raise RemoteRFReservationError(
                    "the reserved USRP is already being opened by another Dynamic v2 session"
                )
            existing = self._session_by_gid.get(gid)
            if existing not in self._sessions:
                existing = None
            live = len(self._sessions) - (1 if existing else 0)
            if live + len(self._opening_gids) + len(self._closing_sessions) >= _MAX_SESSIONS:
                raise RemoteRFServerOverloadedError(
                    "the Dynamic v2 session limit has been reached",
                    details={"maximum_sessions": _MAX_SESSIONS},
                )
            self._opening_gids.add(gid)

        create = getattr(inventory_schema, "create_session_schema", None)
        if not callable(create):
            with self._lock:
                self._opening_gids.discard(gid)
            raise RemoteRFProtocolError("device driver is not session-scoped")
        try:
            # Only the reservation holder can resolve this token, so a leftover
            # v2 session or lazily opened v1 device is theirs: a crashed or
            # unclosed previous run. Release it instead of locking them out;
            # a handle that fails to close is already unusable, and the fresh
            # open below decides whether the hardware is actually free.
            if existing:
                try:
                    self.close(existing)
                except Exception:
                    pass
            with self._lock:
                if any(s.gid == gid for s in self._closing_sessions.values()):
                    raise RemoteRFReservationError("previous native cleanup is still in progress")
            if getattr(inventory_schema, "device", None) is not None:
                release_ctx = getattr(inventory_schema, "release_native_context", None)
                if callable(release_ctx):
                    release_ctx()
                else:
                    try:
                        inventory_schema.close_native_device()
                    except Exception:
                        pass
            live_schema = create()
            self._inherit_freq_limits(inventory_schema, live_schema, context)
            capabilities = live_schema.build_session_metadata_v2()
            capabilities["remote_resource_limits"] = {
                "maximum_sessions": _MAX_SESSIONS,
                "maximum_handles_per_session": _MAX_HANDLES_PER_SESSION,
                "maximum_async_events_per_streamer": _MAX_ASYNC_EVENTS,
                "maximum_sample_payload_bytes": _MAX_SAMPLE_PAYLOAD_BYTES,
                "maximum_stream_credits": _MAX_CREDITS,
            }
        except Exception:
            try:
                if "live_schema" in locals():
                    failed_id = _opaque_id("failed")
                    failed = DeviceSession(failed_id, token, gid, live_schema, schema_v2, "", {})
                    with self._lock:
                        self._sessions[failed_id] = failed
                        self._session_by_gid[gid] = failed_id
                    self.close(failed_id, wait=False)
            except Exception:
                pass  # preserve the open error and historical raw reopen policy
            finally:
                with self._lock:
                    self._opening_gids.discard(gid)
            raise

        capabilities["application_integrations"] = self.integrations.capabilities()
        session_id = _opaque_id("sess")
        root_handle = _opaque_id("dev")
        session = DeviceSession(
            session_id=session_id,
            token=token,
            gid=gid,
            schema=live_schema,
            schema_v2=schema_v2,
            root_handle=root_handle,
            capabilities=capabilities,
            bypass_tag_blacklist=is_master,
            blocked_tags=session_blocked_tags,
            granted_tags=session_granted_tags,
            reservation=reservation,
        )
        session.handles[root_handle] = HandleEntry(
            handle=root_handle,
            type_id=_root_type_id(schema_v2),
            value=live_schema.device,
            parent=None,
            generation=self._next_generation(),
        )
        # Recheck after the potentially slow open. Host reservation-end
        # callbacks advance the epoch even though bridge tokens are long-lived.
        try:
            valid = resolve_gid_for_token(token) == gid
            if valid and reservation is not None:
                try:
                    verify_device_reservation(gid, reservation)
                except ReservationChangedError:
                    valid = False
        except Exception:
            valid = False
        with self._lock:
            stale = not valid or self._epochs.get(gid, 0) != epoch or self._stopping
            self._sessions[session_id] = session
            self._session_by_gid[gid] = session_id
            if not stale:
                self._opening_gids.discard(gid)
        if stale:
            try:
                self.close(session_id, wait=False)
            finally:
                with self._lock:
                    self._opening_gids.discard(gid)
            raise RemoteRFSessionExpiredError("reservation changed while opening the device")
        return session

    def get(
        self,
        session_id: str,
        *,
        validate_reservation: bool = True,
        allow_during_diag: bool = False,
    ) -> DeviceSession:
        with self._lock:
            session = self._sessions.get(session_id)
        if session is None or session.closed:
            raise RemoteRFSessionExpiredError("unknown or closed device session")
        if validate_reservation:
            still_valid = token_matches_device(session.token, session.gid)
            if still_valid and session.reservation is not None:
                try:
                    verify_device_reservation(session.gid, session.reservation)
                except ReservationChangedError:
                    still_valid = False
            if not still_valid:
                self.close(session_id)
                raise RemoteRFSessionExpiredError(
                    "reservation ended; the device session and all handles are stale"
                )
            if diag_blocks(session.gid) and not (allow_during_diag or _ALLOW_DURING_DIAG.get()):
                raise RemoteRFReservationError("the device is under diagnostics; try again in a few minutes")
        return session

    def get_handle(
        self,
        session: DeviceSession,
        handle: str,
        *,
        expected_type: str | None = None,
        generation: int | None = None,
    ) -> HandleEntry:
        with session.lifecycle_lock:
            entry = session.handles.get(handle)
            if entry is None or entry.closed:
                raise RemoteRFStaleHandleError("unknown or closed remote handle")
            if expected_type and entry.type_id != expected_type:
                raise RemoteRFStaleHandleError(
                    f"handle type mismatch: expected {expected_type}, got {entry.type_id}"
                )
            if generation is not None and int(generation) != entry.generation:
                raise RemoteRFStaleHandleError("stream generation does not match the handle")
            return entry

    def _resolve_handle_argument(self, session: DeviceSession, value: Any):
        if isinstance(value, Mapping):
            handle = value.get("__remoterf_handle_arg__")
            if handle is not None:
                entry = self.get_handle(
                    session,
                    str(handle),
                    expected_type=str(value.get("type_id") or "") or None,
                    generation=int(value.get("generation", 0)),
                )
                return entry.value
            if value.get("__uhd_type__") or value.get(
                "__remoterf_uhd_helper__"
            ):
                from ..drivers.usrp.usrp_schema import _construct
                return _construct(dict(value))
            return {
                str(key): self._resolve_handle_argument(session, item)
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                self._resolve_handle_argument(session, item)
                for item in value
            ]
        return value

    def register_handle(
        self,
        session: DeviceSession,
        value: Any,
        type_id: str,
        *,
        parent: str,
    ) -> HandleEntry:
        with session.lifecycle_lock:
            if session.closed:
                raise RemoteRFSessionExpiredError(
                    "cannot create a handle for a closed session"
                )
            if len(session.handles) + len(session.closing_handles) >= _MAX_HANDLES_PER_SESSION:
                raise RemoteRFServerOverloadedError(
                    "the remote handle limit for this session has been reached",
                    details={"maximum_handles": _MAX_HANDLES_PER_SESSION},
                )
            prefix = "rx" if type_id.endswith("RXStreamer") else "tx" if type_id.endswith("TXStreamer") else "obj"
            handle = _opaque_id(prefix)
            entry = HandleEntry(
                handle=handle,
                type_id=type_id,
                value=value,
                parent=parent,
                generation=self._next_generation(),
            )
            session.handles[handle] = entry
        if type_id.endswith("TXStreamer"):
            mark_tx = getattr(session.schema, "mark_tx_in_flight", None)
            if callable(mark_tx):
                mark_tx()
            self._start_async_worker(session, entry)
        return entry

    def _publish_handle(self, session, value, type_id, *, parent):
        try:
            self.get(session.session_id)
            return self.register_handle(session, value, type_id, parent=parent)
        except BaseException:
            # A native return can arrive after CloseSession or hit the handle
            # limit. Retain it until admitted calls finish; don't lose the only
            # reference or leave it pinned in an exception traceback.
            with session.lifecycle_lock:
                existing = next((entry for entry in session.handles.values()
                                 if entry.value is value and entry.handle != session.root_handle), None)
                if existing is not None:
                    session.handles.pop(existing.handle)
                entry = existing or HandleEntry(_opaque_id("unpublished"), type_id, value, parent, 0)
                entry.closed = True
                entry.stop_event.set()
                entry.rx_prefetch_stop.set()
                session.closing_handles[entry.handle] = entry
            value = None

            def dispose():
                try:
                    self._dispose_entry(entry)
                except BaseException:
                    session.cleanup_error = True
                    with self._lock:
                        self._cleanup_failures += 1
                    raise
                finally:
                    with session.lifecycle_lock:
                        session.closing_handles.pop(entry.handle, None)
            submit_cleanup(lambda: session.activity.idle() and self._workers_done(entry), dispose)
            raise

    def _start_async_worker(self, session: DeviceSession, entry: HandleEntry) -> None:
        native_method = getattr(entry.value, "recv_async_msg", None)
        metadata_type = getattr(getattr(__import__("uhd"), "types", None), "TXAsyncMetadata", None)
        if not callable(native_method) or metadata_type is None:
            return

        def run():
            while not entry.stop_event.is_set() and not session.closed:
                metadata = metadata_type()
                try:
                    with self.admitted(session, entry, worker=True):
                        found = bool(native_method(metadata, 0.1))
                except Exception:
                    break
                if entry.stop_event.is_set() or session.closed:
                    break
                if not found:
                    continue
                event = snapshot_native(metadata)
                try:
                    entry.async_events.put_nowait(event)
                except queue.Full:
                    entry.async_overflowed = True

        entry.worker = threading.Thread(
            target=run,
            name=f"remoterf-{entry.handle[:16]}-async",
            daemon=True,
        )
        entry.worker.start()

    @staticmethod
    def _clear_rx_prefetch(entry: HandleEntry) -> None:
        while True:
            try:
                entry.rx_prefetch.get_nowait()
            except queue.Empty:
                break
        entry.rx_pending = None
        entry.rx_prefetch_overflowed = False

    def _start_rx_prefetch(self, session: DeviceSession, entry: HandleEntry) -> None:
        if not entry.type_id.endswith("RXStreamer"):
            return
        self._stop_rx_prefetch(entry)
        if entry.rx_worker is not None and entry.rx_worker.is_alive():
            return
        self._clear_rx_prefetch(entry)
        stop = threading.Event()
        entry.rx_prefetch_stop = stop

        try:
            import uhd
            metadata_type = uhd.types.RXMetadata
        except Exception:
            return

        dtype = _CPU_FORMAT_DTYPES.get(
            entry.cpu_format.lower(),
            np.dtype(np.complex64),
        )
        channels = max(1, len(entry.stream_channels))
        batch_samps = max(
            1,
            min(
                _RX_PREFETCH_BATCH_SAMPS,
                _MAX_SAMPLE_PAYLOAD_BYTES // (dtype.itemsize * channels),
            ),
        )

        def run():
            buffer = np.empty((channels, batch_samps), dtype=dtype)
            native_buffer = _native_uhd_buffer(buffer)
            while (
                not stop.is_set()
                and not entry.stop_event.is_set()
                and not session.closed
            ):
                metadata = metadata_type()
                try:
                    # Not under entry.lock: a recv blocks for a whole batch, and
                    # every sample frame's bookkeeping takes that lock. UHD
                    # streamers accept control calls while another thread recvs,
                    # and issue_stream_cmd stops this worker before it runs.
                    with entry.rx_recv_lock, self.admitted(session, entry, worker=True):
                        received = int(entry.value.recv(native_buffer, metadata, 0.1))
                except Exception:
                    break
                if stop.is_set() or entry.stop_event.is_set() or session.closed:
                    break
                snapshot = snapshot_native(metadata)
                error_code = str(snapshot.get("error_code", "none")).rsplit(
                    ".", 1
                )[-1].lower()
                has_error = error_code not in {"none", "error_code_none", "timeout"}
                if received <= 0 and not has_error:
                    continue
                received = max(0, min(received, batch_samps))
                chunk = (buffer[:, :received].copy(), snapshot)
                try:
                    entry.rx_prefetch.put_nowait(chunk)
                except queue.Full:
                    try:
                        entry.rx_prefetch.get_nowait()
                    except queue.Empty:
                        pass
                    entry.rx_prefetch_overflowed = True
                    try:
                        entry.rx_prefetch.put_nowait(chunk)
                    except queue.Full:
                        pass

        entry.rx_worker = threading.Thread(
            target=run,
            name=f"remoterf-{entry.handle[:16]}-rx-prefetch",
            daemon=True,
        )
        entry.rx_worker.start()

    @staticmethod
    def _inherit_freq_limits(
        inventory_schema: Any,
        live_schema: Any,
        context: Mapping[str, Any] | None = None,
    ) -> None:
        inv_limits = getattr(inventory_schema, "_freq_limits", None)
        if inv_limits is not None:
            configure = getattr(live_schema, "configure_lockouts", None)
            if not callable(configure):
                raise RemoteRFPolicyError(
                    "live device schema cannot enforce configured frequency limits"
                )
            configure(inv_limits)
            if getattr(live_schema, "_freq_limits", None) != inv_limits:
                raise RemoteRFPolicyError(
                    "live device schema did not retain configured frequency limits"
                )
        inv_lockouts = getattr(inventory_schema, "_lockouts", None)
        if inv_lockouts is not None:
            configure = getattr(live_schema, "configure_lockouts", None)
            if not callable(configure):
                raise RemoteRFPolicyError(
                    "live device schema cannot enforce configured device lockouts"
                )
            configure(dict(inv_lockouts))
            if getattr(live_schema, "_lockouts", None) != inv_lockouts:
                raise RemoteRFPolicyError(
                    "live device schema did not retain configured device lockouts"
                )
        if hasattr(live_schema, "lockout_bypass"):
            live_schema.lockout_bypass = bool(
                context.get("lockout_bypass", False) if context is not None else False
            )

    @staticmethod
    def _sync_lockout_bypass(session: DeviceSession) -> None:
        if hasattr(session.schema, "lockout_bypass"):
            ctx = get_local_device_context(session.gid) or {}
            session.schema.lockout_bypass = bool(ctx.get("lockout_bypass", False))

    @staticmethod
    def _signal_rx_stop(session: DeviceSession) -> None:
        session.rx_stop_generation += 1
        with session.lifecycle_lock:
            rx_handles = [
                h
                for h in session.handles.values()
                if h.type_id.endswith("RXStreamer") and not h.closed
            ]
        for rx_entry in rx_handles:
            rx_entry.rx_stop_generation += 1
            rx_entry.rx_prefetch_stop.set()

    def _reset_rx_prefetch(self, session: DeviceSession) -> None:
        with session.lifecycle_lock:
            rx_handles = [
                h
                for h in session.handles.values()
                if h.type_id.endswith("RXStreamer") and not h.closed
            ]
        check_rx = getattr(session.schema, "check_rx_channels", None)
        for rx_entry in rx_handles:
            was_running = bool(rx_entry.rx_worker and rx_entry.rx_worker.is_alive())
            self._stop_rx_prefetch(rx_entry)
            if was_running:
                if callable(check_rx):
                    try:
                        check_rx(rx_entry.stream_channels)
                    except RemoteRFPolicyError:
                        continue
                self._start_rx_prefetch(session, rx_entry)

    def _stop_rx_prefetch(self, entry: HandleEntry) -> None:
        entry.rx_prefetch_stop.set()
        worker = entry.rx_worker
        if worker and worker.is_alive() and worker is not threading.current_thread():
            worker.join(timeout=0.5)
        if worker is None or not worker.is_alive():
            entry.rx_worker = None
        self._clear_rx_prefetch(entry)

    @staticmethod
    def _stop_streamer(entry: HandleEntry) -> None:
        if not entry.type_id.endswith(("RXStreamer", "TXStreamer")):
            return
        acquired = entry.lock.acquire(timeout=0.01)
        if not acquired:
            return
        try:
            import uhd

            if entry.type_id.endswith("RXStreamer"):
                command = uhd.types.StreamCMD(uhd.types.StreamMode.stop_cont)
                entry.value.issue_stream_cmd(command)
                return
            metadata = uhd.types.TXMetadata()
            metadata.start_of_burst = False
            metadata.end_of_burst = True
            dtype = _CPU_FORMAT_DTYPES.get(
                entry.cpu_format.lower(),
                np.dtype(np.complex64),
            )
            flush_shape = (
                (len(entry.stream_channels), 0)
                if len(entry.stream_channels) > 1
                else 0
            )
            flush = np.empty(flush_shape, dtype=dtype)
            entry.value.send(_native_uhd_buffer(flush), metadata, 0.1)
        except Exception:
            pass
        finally:
            entry.lock.release()

    @contextmanager
    def admitted(self, session, entry, lock=None, *, worker=False):
        # Lock order: session.control_lock -> entry.lock -> entry.rx_recv_lock
        # -> short bookkeeping (self._lock, session.lifecycle_lock, hardware_access.native).
        # No manager/lifecycle lock is held across a native call or cleanup wait.
        with lock if lock is not None else nullcontext(), hardware_access.native(session.gid):
            if not worker:
                self.get(session.session_id)
            with session.lifecycle_lock:
                if session.closed or entry.closed:
                    raise RemoteRFStaleHandleError("native admission is closed")
                ticket = nullcontext() if worker else session.activity.use()
                ticket.__enter__()
            try:
                yield
            finally:
                ticket.__exit__(None, None, None)

    @staticmethod
    def _workers_done(entry):
        return all(worker is None or not worker.is_alive()
                   for worker in (entry.worker, entry.rx_worker))

    def _dispose_entry(self, entry):
        self._stop_streamer(entry)
        close = getattr(entry.value, "close", None)
        try:
            if callable(close):
                close()
        finally:
            entry.value = None
            self._clear_rx_prefetch(entry)

    def close_handle(self, session_id: str, handle: str) -> bool:
        session = self.get(session_id, validate_reservation=False)
        if handle == session.root_handle:
            return self.close(session_id)
        with session.lifecycle_lock:
            pending = session.closing_handles.get(handle)
            if pending:
                return True  # attach to existing cleanup, never claim release
            entry = session.handles.get(handle)
            if entry is None or entry.closed:
                return False
            entry.closed = True
            entry.stop_event.set()
            entry.rx_prefetch_stop.set()
            session.handles.pop(handle)
            session.closing_handles[handle] = entry

        def dispose():
            try:
                self._dispose_entry(entry)
            except BaseException:
                session.cleanup_error = True
                with self._lock:
                    self._cleanup_failures += 1
                raise
            finally:
                with session.lifecycle_lock:
                    session.closing_handles.pop(handle, None)

        job = submit_cleanup(lambda: session.activity.idle() and self._workers_done(entry), dispose)
        job.done.wait(0.5)
        return True

    def close(self, session_id: str, *, wait=True) -> bool:
        with self._lock:
            session = self._sessions.pop(session_id, None)
            if session is None:
                pending = self._closing_sessions.get(session_id)
                return pending is not None
            self._closing_sessions[session_id] = session
        with session.lifecycle_lock:
            session.closed = True
            entries = list(session.handles.values())
            session.retired_handles = entries
            session.handles.clear()
            for entry in entries:
                entry.closed = True
                entry.stop_event.set()
                entry.rx_prefetch_stop.set()

        try:
            self.integrations.session_closed(session_id)
        except Exception:
            # The independent runtime authority watcher still cancels closed
            # sessions; a notification failure cannot skip native cleanup.
            session.cleanup_error = True

        def ready():
            with session.lifecycle_lock:
                return (session.activity.idle() and not session.closing_handles
                        and all(self._workers_done(entry) for entry in entries))

        def dispose():
            errors = []
            try:
                for entry in entries:
                    if entry.handle != session.root_handle:
                        try:
                            self._dispose_entry(entry)
                        except BaseException as exc:
                            errors.append(exc)
                try:
                    session.schema.close_native_device()
                except BaseException as exc:
                    errors.append(exc)
                for entry in entries:
                    entry.value = None
                session.retired_handles.clear()
            finally:
                # Raw-only close errors retain historical reopen behavior.
                # Application leases use the stricter journal/verification gate.
                with self._lock:
                    self._closing_sessions.pop(session_id, None)
                    if self._session_by_gid.get(session.gid) == session_id:
                        self._session_by_gid.pop(session.gid, None)
            if errors:
                with self._lock:
                    self._cleanup_failures += len(errors)
                raise errors[0]

        def dispose_locked():
            with session.control_lock:
                return dispose()

        session.cleanup = submit_cleanup(ready, dispose_locked)
        if wait and session.cleanup.done.wait(0.5) and session.cleanup.error:
            raise session.cleanup.error
        return True

    def close_gid(self, gid: int, *, wait=True) -> None:
        with self._lock:
            gid = int(gid)
            self._epochs[gid] = self._epochs.get(gid, 0) + 1
            session_id = self._session_by_gid.get(gid)
        if session_id:
            self.close(session_id, wait=wait)

    def sync_device_policy(
        self,
        gid: int,
        *,
        blocked_tags: tuple[str, ...] = (),
        granted_tags: tuple[str, ...] = (),
    ) -> bool:
        """Re-apply tag policy to an active non-master v2 session and close a
        Pluto v2 session whose holder no longer has the sidecar grant."""
        gid = int(gid)
        clean_blocked = tuple(blocked_tags or ())
        clean_granted = tuple(granted_tags or ())
        close_session_id: str | None = None
        with self._lock:
            if gid in self._opening_gids:
                # Any in-flight OpenSession snapshotted the old policy; force retry.
                self._epochs[gid] = self._epochs.get(gid, 0) + 1
            session_id = self._session_by_gid.get(gid)
            session = self._sessions.get(session_id) if session_id else None
            if session is not None and not session.bypass_tag_blacklist:
                with session.lifecycle_lock:
                    session.blocked_tags = clean_blocked
                    session.granted_tags = clean_granted
                if _pluto_session_lost_grant(session.schema_v2, clean_blocked, clean_granted):
                    self._epochs[gid] = self._epochs.get(gid, 0) + 1
                    close_session_id = session.session_id
        if close_session_id is not None:
            self.close(close_session_id, wait=False)
            return True
        return False

    def resume_admission(self):
        """Allow an in-process service restart only after old native work drains."""
        with self._lock:
            if not self._stopping:
                return
            if self._sessions or self._closing_sessions or self._opening_gids:
                raise RemoteRFReservationError("previous runtime still owns native resources")
            self._stopping = False

    def close_all(self, *, stop_admission=False) -> int:
        """Stop admission first; one failed cleanup cannot skip other radios."""
        with self._lock:
            self._stopping = self._stopping or stop_admission
            session_ids = list(self._sessions)
        if stop_admission:
            self.integrations.shutdown()
        for session_id in session_ids:
            try:
                self.close(session_id, wait=False)
            except Exception:
                # Scheduler overload or a bookkeeping failure must not skip
                # other devices. The closing record retains native references.
                with self._lock:
                    self._cleanup_failures += 1
        deadline = time.monotonic() + 0.5
        with self._lock:
            jobs = [s.cleanup for s in self._closing_sessions.values() if s.cleanup is not None]
        for job in jobs:
            job.done.wait(max(0.0, deadline - time.monotonic()))
        return len(session_ids)

    @staticmethod
    def _check_blocked_tags(
        session: DeviceSession,
        owner: str,
        method_name: str,
    ) -> None:
        if session.reservation is not None:
            try:
                verify_device_reservation(session.gid, session.reservation)
            except ReservationChangedError:
                raise RemoteRFSessionExpiredError(
                    "reservation ended; the device session and all handles are stale"
                ) from None
        if session.bypass_tag_blacklist:
            return
        matched = find_blocked_tag(
            get_method_tags(session.schema_v2, owner, method_name),
            session.blocked_tags,
            session.granted_tags,
        )
        if matched is not None:
            raise RemoteRFPolicyError(
                blocked_tag_message(method_name, matched),
                method=method_name,
            )

    def invoke(self, session_id, handle, method_name, args, *, positional_args=None, overload_id=""):
        if method_name in INTEGRATION_METHODS:
            try:
                request = validate_arguments(args, positional_args, overload_id=overload_id)
                allow_diag = method_name == "integration_stop"
                session = self.get(session_id, allow_during_diag=allow_diag)
                entry = self.get_handle(session, handle)
                if handle != session.root_handle or entry.type_id not in _INTEGRATION_ROOT_TYPES.values():
                    raise IntegrationError("unsupported_device", "integration methods require an owning radio root")
                if not any(item['owner'] == entry.type_id and item['name'] == method_name
                           for item in session.schema_v2['methods']):
                    raise IntegrationError("unsupported", "generic integration API is not declared by this driver")
                self._check_blocked_tags(session, entry.type_id, method_name)
                context = get_local_device_context(session.gid)
                dtype = context.get('dtype') if context else None
                if not context or dtype not in _INTEGRATION_ROOT_TYPES or _INTEGRATION_ROOT_TYPES[dtype] != entry.type_id:
                    raise IntegrationError("unsupported_device", "integrations require a configured USRP or PoE Pluto")
                if dtype == 'adalm_pluto' and not _is_poe_pluto_session(session, context):
                    raise IntegrationError("unsupported_device", "integrations require a configured PoE ADALM-Pluto")
                # Application control must remain reachable while the native
                # gate is owned. Never interpret these arguments/results as native helpers.
                diag_token = _ALLOW_DURING_DIAG.set(True) if allow_diag else None
                try:
                    raw_result = self.integrations.dispatch(self, session, method_name, request)
                finally:
                    if diag_token is not None:
                        _ALLOW_DURING_DIAG.reset(diag_token)
                return validate_result(raw_result, method_name), []
            except IntegrationError as exc:
                raise RemoteRFProtocolError(str(exc), details={"integration_code": exc.code}, method=method_name) from None
        session = self.get(session_id)
        entry = self.get_handle(session, handle)
        if entry.type_id == "uhd.usrp.MultiUSRP":
            is_stop_cmd = method_name == "issue_stream_cmd" and _is_stop_stream_cmd(
                args, positional_args
            )
            if is_stop_cmd:
                self._signal_rx_stop(session)
            lock = None if is_stop_cmd else session.control_lock
            with self.admitted(session, entry, lock):
                return self._invoke_admitted(session_id, handle, method_name, args,
                                             positional_args=positional_args, overload_id=overload_id)
        is_rx_stop_cmd = (
            entry.type_id.endswith("RXStreamer")
            and method_name == "issue_stream_cmd"
            and _is_stop_stream_cmd(args, positional_args)
        )
        if is_rx_stop_cmd:
            entry.rx_stop_generation += 1
            entry.rx_prefetch_stop.set()
        needs_control_lock = (
            (
                entry.type_id.endswith("RXStreamer")
                and method_name == "issue_stream_cmd"
                and not is_rx_stop_cmd
            )
            or (entry.type_id.startswith("uhd.property.") and method_name in {"set", "set_coerced"})
        )
        control_lock = session.control_lock if needs_control_lock else nullcontext()
        with control_lock, self.admitted(session, entry, entry.lock):
            return self._invoke_admitted(session_id, handle, method_name, args,
                                         positional_args=positional_args, overload_id=overload_id)

    def _invoke_admitted(
        self,
        session_id: str,
        handle: str,
        method_name: str,
        args: dict[str, Any],
        *,
        positional_args: list[Any] | None = None,
        overload_id: str = "",
    ) -> tuple[Any, list[tuple[str, Any]]]:
        session = self.get(session_id)
        entry = self.get_handle(session, handle)
        mutations: list[tuple[str, Any]] = []
        positional_args = list(positional_args or ())

        if entry.type_id == "uhd.usrp.MultiUSRP":
            descriptor = next(
                (
                    item for item in session.schema_v2["methods"]
                    if item["owner"] == entry.type_id and item["name"] == method_name
                ),
                None,
            )
            if descriptor is None:
                raise RemoteRFProtocolError(f"method is not declared by schema v2: {method_name}")
            self._check_blocked_tags(session, entry.type_id, method_name)
            _validate_overload(
                descriptor,
                overload_id,
                args,
                positional_args,
            )
            native_args = {
                key: self._resolve_handle_argument(session, value)
                for key, value in args.items()
            }
            native_positional = [
                self._resolve_handle_argument(session, value)
                for value in positional_args
            ]
            native_stop_cmd = (
                method_name == "issue_stream_cmd"
                and _is_stop_stream_cmd(native_args, native_positional)
            )
            if native_stop_cmd:
                self._signal_rx_stop(session)
            with nullcontext() if native_stop_cmd else session.control_lock:
                try:
                    if not native_stop_cmd:
                        self._sync_lockout_bypass(session)
                    if method_name == "set_tx_rate":
                        check_rate = getattr(session.schema, "check_tx_rate_change", None)
                        if callable(check_rate):
                            with session.lifecycle_lock:
                                tx_handles = [
                                    h
                                    for h in session.handles.values()
                                    if h.type_id.endswith("TXStreamer")
                                ]
                            if tx_handles:
                                rate_val = native_args.get(
                                    "rate",
                                    native_positional[0] if native_positional else None,
                                )
                                chan_val = native_args.get(
                                    "chan",
                                    native_positional[1] if len(native_positional) > 1 else None,
                                )
                                active_tx_channels = (
                                    ()
                                    if any(not h.stream_channels for h in tx_handles)
                                    else sorted(
                                        {
                                            ch
                                            for h in tx_handles
                                            for ch in h.stream_channels
                                        }
                                    )
                                )
                                check_rate(rate_val, chan_val, active_tx_channels)
                    result = session.schema.invoke_native(
                        method_name,
                        native_args,
                        positional_args=native_positional,
                    )
                except (RemoteRFProtocolError, RemoteRFPolicyError):
                    raise
                except Exception as exc:
                    raise RemoteRFNativeUHDError(
                        str(exc),
                        native_exception=_uhd_type_name(exc),
                        uhd_version=session.capabilities.get("uhd_version", ""),
                        method=method_name,
                    ) from exc
                if method_name in {"set_rx_freq", "set_rx_lo_freq", "recv_num_samps"}:
                    limits = getattr(session.schema, "_freq_limits", None)
                    if limits is not None and limits.rx.is_active:
                        self._reset_rx_prefetch(session)
            type_id = HANDLE_RETURN_METHODS.get(method_name)
            if type_id and result is not None:
                try:
                    child = self._publish_handle(session, result, type_id, parent=session.root_handle)
                finally:
                    result = None
                stream_args = args.get("stream_args")
                if stream_args is None and positional_args:
                    stream_args = positional_args[0]
                if type_id.endswith(("RXStreamer", "TXStreamer")):
                    from remoterf_device_core.drivers.usrp.usrp_schema import _extract_stream_channels
                    source = (
                        native_args.get(
                            "stream_args",
                            native_positional[0] if native_positional else None,
                        )
                        if isinstance(stream_args, Mapping)
                        and "__remoterf_handle_arg__" in stream_args
                        else stream_args
                    )
                    child.stream_channels = _extract_stream_channels(source)
                    unwrapped = stream_args
                    while (
                        isinstance(unwrapped, Mapping)
                        and unwrapped.get("__remoterf_uhd_helper__") == "stream"
                    ):
                        unwrapped = unwrapped.get("stream_args")
                    if isinstance(unwrapped, Mapping):
                        child.cpu_format = str(unwrapped.get("cpu_format") or "")
                    elif hasattr(source, "cpu_format"):
                        child.cpu_format = str(getattr(source, "cpu_format") or "")
                elif isinstance(stream_args, dict):
                    child.stream_channels = [
                        int(item) for item in stream_args.get("channels", ())
                    ]
                    child.cpu_format = str(stream_args.get("cpu_format") or "")
                return {
                    "__remoterf_handle__": child.handle,
                    "__remoterf_type__": child.type_id,
                    "generation": child.generation,
                }, mutations
            self.get(session_id)
            return snapshot_native(result), mutations

        descriptor = next(
            (
                item
                for item in session.schema_v2["methods"]
                if item["owner"] == entry.type_id and item["name"] == method_name
            ),
            None,
        )
        if descriptor is None:
            raise RemoteRFProtocolError(
                f"method is not declared by schema v2: "
                f"{entry.type_id}.{method_name}"
            )
        self._check_blocked_tags(session, entry.type_id, method_name)
        _validate_overload(
            descriptor,
            overload_id,
            args,
            positional_args,
        )

        if method_name in {"recv", "send"}:
            raise RemoteRFProtocolError(
                f"{method_name} must use the SampleDataV1.SampleStream RPC"
            )
        if entry.type_id.endswith("TXStreamer") and method_name == "recv_async_msg":
            timeout = float(args.get("timeout", 0.1))
            mutate_metadata = "async_metadata" in args
            try:
                event = entry.async_events.get(timeout=max(0.0, timeout))
                if entry.async_overflowed:
                    event["remoterf_queue_overflow"] = True
                    entry.async_overflowed = False
                if mutate_metadata:
                    mutations.append(("async_metadata", event))
                    return True, mutations
                return event, mutations
            except queue.Empty:
                return (False if mutate_metadata else None), mutations

        target = getattr(entry.value, method_name, None)
        if not callable(target):
            raise RemoteRFProtocolError(
                f"{entry.type_id} does not expose method {method_name!r}"
            )
        native_args = {
            key: self._resolve_handle_argument(session, value)
            for key, value in args.items()
        }
        native_positional = [
            self._resolve_handle_argument(session, value)
            for value in positional_args
        ]
        if entry.type_id.startswith("uhd.property.") and method_name in {"set", "set_coerced"}:
            limits = getattr(session.schema, "_freq_limits", None)
            if limits is not None and limits.is_active:
                self._sync_lockout_bypass(session)
                refuse = getattr(session.schema, "_freq_refuse", None)
                message = (
                    "Every UHD property-tree write is refused while frequency limits are active; "
                    "normal MultiUSRP setters still work."
                )
                if callable(refuse):
                    refuse(message)
                else:
                    raise RemoteRFPolicyError(message)
        rx_stream_command = (
            entry.type_id.endswith("RXStreamer")
            and method_name == "issue_stream_cmd"
        )
        stream_mode = ""
        if rx_stream_command:
            command = (
                native_positional[0]
                if native_positional
                else native_args.get("stream_cmd")
            )
            stream_mode = _stream_cmd_mode(command)
            self._stop_rx_prefetch(entry)
            if stream_mode in _STOP_STREAM_MODES:
                entry.rx_stop_generation += 1
            else:
                self._sync_lockout_bypass(session)
                check_rx = getattr(session.schema, "check_rx_channels", None)
                if callable(check_rx):
                    check_rx(entry.stream_channels)
        with entry.lock:
            try:
                result = target(*native_positional, **native_args)
            except Exception as exc:
                raise RemoteRFNativeUHDError(
                    str(exc),
                    native_exception=_uhd_type_name(exc),
                    uhd_version=session.capabilities.get("uhd_version", ""),
                    method=method_name,
                ) from exc
        if rx_stream_command and stream_mode in {"start_cont", "start_continuous"}:
            self._start_rx_prefetch(session, entry)
        snapshot = snapshot_native(result)
        return_type = HANDLE_METHOD_RETURN_TYPES.get(
            (entry.type_id, method_name)
        )
        if return_type and result is not None:
            try:
                child = self._publish_handle(session, result, return_type, parent=entry.handle)
            finally:
                result = None
            return {
                "__remoterf_handle__": child.handle,
                "__remoterf_type__": child.type_id,
                "generation": child.generation,
            }, mutations
        if (
            result is not None
            and not isinstance(result, (str, bool, int, float, complex, bytes, dict, list, tuple, np.ndarray, np.generic))
            and isinstance(snapshot, str)
        ):
            try:
                child = self._publish_handle(session, result, f"{entry.type_id}.{method_name}", parent=entry.handle)
            finally:
                result = None
            return {
                "__remoterf_handle__": child.handle,
                "__remoterf_type__": child.type_id,
                "generation": child.generation,
            }, mutations
        self.get(session_id)
        return snapshot, mutations


session_manager = SessionManager()
register_reservation_end_callback(lambda gid: session_manager.close_gid(gid, wait=False))


class DynamicControlV2Servicer(grpc_pb2_grpc.DynamicControlV2Servicer):
    def Negotiate(self, request, context):
        schema = SCHEMA_VERSION if SCHEMA_VERSION in request.schema_versions else ""
        control = (
            CONTROL_PROTOCOL_VERSION
            if CONTROL_PROTOCOL_VERSION in request.control_protocol_versions
            else ""
        )
        streaming = (
            STREAMING_PROTOCOL_VERSION
            if STREAMING_PROTOCOL_VERSION in request.streaming_protocol_versions
            else ""
        )
        if not schema or not control or not streaming:
            exc = RemoteRFProtocolError("no mutually supported Dynamic protocol version")
            return grpc_pb2.NegotiateResponse(error=error_envelope(exc))
        return grpc_pb2.NegotiateResponse(
            schema_version=schema,
            control_protocol_version=control,
            streaming_protocol_version=streaming,
        )

    def GetSchema(self, request, context):
        try:
            if SCHEMA_VERSION not in request.schema_versions:
                raise RemoteRFProtocolError("client did not advertise schema v2")
            if host_session_proxy.route_for_token(request.token) is not None:
                return host_session_proxy.get_schema(request)
            include_integrations = INTEGRATIONS_SCHEMA_OPT_IN in request.schema_versions
            schema = session_manager.schema_for_token(
                request.token,
                include_integrations_only=include_integrations,
            )
            return grpc_pb2.GetSchemaResponse(
                schema_version=SCHEMA_VERSION,
                schema_json=json.dumps(schema, sort_keys=True, separators=(",", ":")),
                schema_hash=schema["schema_hash"],
            )
        except Exception as exc:
            return grpc_pb2.GetSchemaResponse(error=error_envelope(exc))

    def OpenSession(self, request, context):
        try:
            if request.control_protocol_version != CONTROL_PROTOCOL_VERSION:
                raise RemoteRFProtocolError("unsupported control protocol version")
            if request.streaming_protocol_version != STREAMING_PROTOCOL_VERSION:
                raise RemoteRFProtocolError("unsupported streaming protocol version")
            if host_session_proxy.route_for_token(request.token) is not None:
                return host_session_proxy.open(request)
            session = session_manager.open(
                request.token,
                requested_schema_hash=request.requested_schema_hash,
            )
            return grpc_pb2.OpenSessionResponse(
                session_id=session.session_id,
                device_handle=session.root_handle,
                schema_json=json.dumps(
                    session.schema_v2, sort_keys=True, separators=(",", ":")
                ),
                schema_hash=session.schema_v2["schema_hash"],
                capabilities_json=json.dumps(
                    snapshot_native(session.capabilities),
                    sort_keys=True,
                    separators=(",", ":"),
                ),
                uhd_version=str(session.capabilities.get("uhd_version") or ""),
                uhd_abi=str(session.capabilities.get("uhd_abi") or ""),
                hardware_profile=str(
                    session.capabilities.get("hardware_profile") or "generic_usrp"
                ),
            )
        except Exception as exc:
            return grpc_pb2.OpenSessionResponse(error=error_envelope(exc))

    def Invoke(self, request, context):
        try:
            if request.method in INTEGRATION_METHODS:
                try:
                    application_request = decode_request(request)
                except IntegrationError as exc:
                    raise RemoteRFProtocolError(str(exc), details={"integration_code": exc.code}, method=request.method) from None
                if host_session_proxy.is_remote_session(request.session_id):
                    return host_session_proxy.invoke(request)
                result, _ = session_manager.invoke(request.session_id, request.handle, request.method,
                                                   {"request": application_request}, overload_id=request.overload_id)
                return grpc_pb2.InvokeResponse(result=encode_value(result))
            if host_session_proxy.is_remote_session(request.session_id):
                return host_session_proxy.invoke(request)
            args = {}
            for item in request.args:
                if not item.name or item.name in args:
                    raise RemoteRFProtocolError(
                        "invoke arguments must have unique, non-empty names"
                    )
                args[item.name] = decode_value(item.value)
            positional = args.pop("__args__", [])
            extra_kwargs = args.pop("__kwargs__", {})
            if not isinstance(positional, (list, tuple)):
                raise RemoteRFProtocolError("__args__ must be a list")
            if not isinstance(extra_kwargs, dict):
                raise RemoteRFProtocolError("__kwargs__ must be a mapping")
            if extra_kwargs:
                overlap = set(args) & set(extra_kwargs)
                if overlap:
                    raise RemoteRFProtocolError(
                        f"duplicate invoke keywords: {sorted(overlap)}"
                    )
                args.update(extra_kwargs)

            result, mutations = session_manager.invoke(
                request.session_id,
                request.handle,
                request.method,
                args,
                positional_args=positional,
                overload_id=request.overload_id,
            )
            response = grpc_pb2.InvokeResponse(result=encode_value(result))
            for target, value in mutations:
                response.mutations.add(target=target, value=encode_value(value))
            return response
        except Exception as exc:
            return grpc_pb2.InvokeResponse(
                error=error_envelope(exc, method=request.method)
            )

    def CloseHandle(self, request, context):
        try:
            if host_session_proxy.is_remote_session(request.session_id):
                return host_session_proxy.close_handle(request)
            return grpc_pb2.CloseResponse(
                closed=session_manager.close_handle(request.session_id, request.handle)
            )
        except Exception as exc:
            return grpc_pb2.CloseResponse(error=error_envelope(exc))

    def CloseSession(self, request, context):
        try:
            if host_session_proxy.is_remote_session(request.session_id):
                return host_session_proxy.close_session(request)
            return grpc_pb2.CloseResponse(
                closed=session_manager.close(request.session_id)
            )
        except Exception as exc:
            return grpc_pb2.CloseResponse(error=error_envelope(exc))


class SampleDataV1Servicer(grpc_pb2_grpc.SampleDataV1Servicer):
    def _error_frame(self, request, exc):
        return grpc_pb2.SampleFrame(
            session_id=request.session_id,
            handle=request.handle,
            generation=request.generation,
            operation_id=request.operation_id,
            sequence=request.sequence,
            direction=request.direction,
            kind=grpc_pb2.SAMPLE_FRAME_ERROR,
            error=error_envelope(exc),
            end_of_stream=True,
        )

    @staticmethod
    def _metadata_object(schema, tag: str, payload: str):
        try:
            value = json.loads(payload or "{}")
        except json.JSONDecodeError as exc:
            raise RemoteRFProtocolError("invalid sample metadata JSON") from exc
        value.setdefault("__uhd_type__", tag)
        # UsrpSchema's input codec owns construction against the installed UHD.
        from ..drivers.usrp.usrp_schema import _construct
        return _construct(value)

    @staticmethod
    def _finish_operation(entry: HandleEntry, operation_id: str) -> None:
        with entry.lock:
            if entry.active_operation == operation_id:
                entry.active_operation = ""

    @staticmethod
    def _recv_prefetched(
        entry: HandleEntry,
        buffer: np.ndarray,
        timeout: float,
        *,
        session: DeviceSession | None = None,
    ):
        prefetch_stop = entry.rx_prefetch_stop
        stop_gen = (
            entry.rx_stop_generation,
            session.rx_stop_generation if session is not None else 0,
        )

        def _stopped(*, waiting: bool = False) -> bool:
            if (session is not None and session.closed) or entry.closed:
                return True
            if session is not None and (
                entry.rx_stop_generation,
                session.rx_stop_generation,
            ) != stop_gen:
                return True
            if session is not None or waiting:
                return bool(
                    prefetch_stop.is_set() or entry.rx_prefetch_stop.is_set()
                )
            return False

        deadline = time.monotonic() + timeout
        count = 0
        metadata_snapshot = {"error_code": "none"}
        while count < buffer.shape[-1]:
            if _stopped():
                break
            pending = entry.rx_pending
            if pending is None:
                while True:
                    if _stopped():
                        pending = None
                        break
                    remaining = max(0.0, deadline - time.monotonic())
                    if count and remaining <= 0.0:
                        pending = None
                        break
                    wait = (
                        min(remaining, _RX_WAIT_SLICE_SEC)
                        if remaining > 0.0
                        else 0.0
                    )
                    try:
                        samples, snapshot = entry.rx_prefetch.get(timeout=wait)
                    except queue.Empty:
                        if _stopped(waiting=True):
                            pending = None
                            break
                        if remaining <= 0.0 or time.monotonic() >= deadline:
                            if count == 0:
                                metadata_snapshot = {"error_code": "timeout"}
                            pending = None
                            break
                        continue
                    pending = (samples, snapshot, 0)
                    break
                if pending is None:
                    break

            samples, snapshot, offset = pending
            available = samples.shape[-1] - offset
            take = min(buffer.shape[-1] - count, available)
            if take:
                if buffer.ndim == 1:
                    buffer[count : count + take] = samples[0, offset : offset + take]
                else:
                    buffer[:, count : count + take] = samples[:, offset : offset + take]
                count += take
                offset += take

            error_code = str(snapshot.get("error_code", "none")).rsplit(
                ".", 1
            )[-1].lower()
            has_error = error_code not in {"none", "error_code_none", "timeout"}
            if count == take or has_error:
                metadata_snapshot = dict(snapshot)
            if not _stopped():
                entry.rx_pending = (
                    (samples, snapshot, offset)
                    if offset < samples.shape[-1]
                    else None
                )
                if available <= 0:
                    entry.rx_pending = None
            if has_error:
                break

        if entry.rx_prefetch_overflowed:
            metadata_snapshot = dict(metadata_snapshot)
            metadata_snapshot["error_code"] = "overflow"
            metadata_snapshot["error_code_repr"] = (
                "RemoteRF RX prefetch queue overflow"
            )
            entry.rx_prefetch_overflowed = False
        return count, metadata_snapshot

    def SampleStream(self, request_iterator, context):
        opened: tuple[DeviceSession, HandleEntry, str, int] | None = None
        iterator = iter(request_iterator)
        try:
            first_request = next(iterator)
        except StopIteration:
            return

        if host_session_proxy.is_remote_session(first_request.session_id):
            for request in chain((first_request,), iterator):
                try:
                    yield host_session_proxy.sample_frame(request)
                except Exception as exc:
                    yield self._error_frame(request, exc)
                    return
            return

        request_iterator = chain((first_request,), iterator)
        try:
            for request in request_iterator:
                try:
                    session = session_manager.get(request.session_id)
                    entry = session_manager.get_handle(
                        session,
                        request.handle,
                        generation=request.generation,
                    )
                    if request.kind == grpc_pb2.SAMPLE_FRAME_OPEN:
                        if not request.operation_id:
                            raise RemoteRFProtocolError(
                                "sample OPEN requires an operation id"
                            )
                        if not (
                            entry.type_id.endswith("RXStreamer")
                            or entry.type_id.endswith("TXStreamer")
                        ):
                            raise RemoteRFProtocolError("sample handle is not a streamer")
                        if request.direction not in {
                            grpc_pb2.SAMPLE_DIRECTION_RX,
                            grpc_pb2.SAMPLE_DIRECTION_TX,
                        }:
                            raise RemoteRFProtocolError(
                                "sample direction must be RX or TX"
                            )
                        if (
                            request.direction == grpc_pb2.SAMPLE_DIRECTION_RX
                            and not entry.type_id.endswith("RXStreamer")
                        ) or (
                            request.direction == grpc_pb2.SAMPLE_DIRECTION_TX
                            and not entry.type_id.endswith("TXStreamer")
                        ):
                            raise RemoteRFProtocolError(
                                "sample direction does not match the streamer type"
                            )
                        session_manager._check_blocked_tags(
                            session,
                            entry.type_id,
                            "send"
                            if request.direction == grpc_pb2.SAMPLE_DIRECTION_TX
                            else "recv",
                        )
                        with entry.lock:
                            if entry.active_operation:
                                raise RemoteRFServerOverloadedError(
                                    "the streamer already has an active operation"
                                )
                            if int(request.sequence) <= entry.sequence:
                                raise RemoteRFProtocolError(
                                    "sample frame sequence is not monotonic"
                                )
                            entry.sequence = int(request.sequence)
                            entry.active_operation = request.operation_id
                        opened = (
                            session,
                            entry,
                            request.operation_id,
                            int(request.direction),
                        )
                        yield grpc_pb2.SampleFrame(
                            session_id=session.session_id,
                            handle=entry.handle,
                            generation=entry.generation,
                            operation_id=request.operation_id,
                            sequence=request.sequence,
                            direction=request.direction,
                            kind=grpc_pb2.SAMPLE_FRAME_RESULT,
                            credits=min(
                                _MAX_CREDITS,
                                max(1, int(request.credits or 1)),
                            ),
                        )
                        continue

                    if opened is None or opened[1].handle != entry.handle:
                        raise RemoteRFProtocolError("sample stream must begin with OPEN")
                    if opened[0].session_id != session.session_id:
                        raise RemoteRFProtocolError(
                            "sample session changed after OPEN"
                        )
                    if (
                        request.operation_id != opened[2]
                        or int(request.direction) != opened[3]
                    ):
                        raise RemoteRFProtocolError(
                            "sample operation id or direction changed after OPEN"
                        )
                    if int(request.sequence) <= entry.sequence:
                        raise RemoteRFProtocolError("sample frame sequence is not monotonic")
                    entry.sequence = int(request.sequence)

                    if request.kind == grpc_pb2.SAMPLE_FRAME_CANCEL:
                        self._finish_operation(entry, request.operation_id)
                        yield grpc_pb2.SampleFrame(
                            session_id=session.session_id,
                            handle=entry.handle,
                            generation=entry.generation,
                            operation_id=request.operation_id,
                            sequence=request.sequence,
                            direction=request.direction,
                            kind=grpc_pb2.SAMPLE_FRAME_RESULT,
                            cancelled=True,
                            end_of_stream=True,
                        )
                        continue

                    if request.kind == grpc_pb2.SAMPLE_FRAME_CLOSE:
                        self._finish_operation(entry, request.operation_id)
                        session_manager.close_handle(session.session_id, entry.handle)
                        yield grpc_pb2.SampleFrame(
                            session_id=session.session_id,
                            handle=entry.handle,
                            generation=request.generation,
                            operation_id=request.operation_id,
                            sequence=request.sequence,
                            direction=request.direction,
                            kind=grpc_pb2.SAMPLE_FRAME_RESULT,
                            end_of_stream=True,
                        )
                        return

                    dtype = _sample_dtype(request.dtype)
                    try:
                        shape = tuple(int(item) for item in request.shape)
                    except (TypeError, ValueError, OverflowError) as exc:
                        raise RemoteRFProtocolError(
                            "sample shape contains a non-integer dimension"
                        ) from exc
                    if len(shape) not in {1, 2} or any(item < 0 for item in shape):
                        raise RemoteRFProtocolError(
                            "sample shape must be one- or two-dimensional"
                        )
                    byte_count = math.prod(shape) * dtype.itemsize
                    if byte_count > _MAX_SAMPLE_PAYLOAD_BYTES:
                        raise RemoteRFProtocolError(
                            f"sample operation exceeds {_MAX_SAMPLE_PAYLOAD_BYTES} bytes"
                        )
                    if int(request.sample_count) != int(shape[-1]):
                        raise RemoteRFProtocolError(
                            "sample_count must match the final shape dimension"
                        )
                    if (
                        entry.stream_channels
                        and (list(request.channels) or [0]) != entry.stream_channels
                    ):
                        raise RemoteRFProtocolError(
                            "sample channels do not match the stream handle"
                        )
                    if (
                        len(shape) == 2
                        and request.channels
                        and shape[0] != len(request.channels)
                    ):
                        raise RemoteRFProtocolError(
                            "sample channel dimension does not match channel metadata"
                        )
                    if (
                        len(shape) == 1
                        and len(request.channels) > 1
                    ):
                        raise RemoteRFProtocolError(
                            "multi-channel samples require a channel-major array"
                        )
                    expected_dtype = _CPU_FORMAT_DTYPES.get(entry.cpu_format.lower())
                    if expected_dtype is not None and dtype != expected_dtype:
                        raise RemoteRFProtocolError(
                            f"sample dtype {dtype} does not match CPU format "
                            f"{entry.cpu_format}"
                        )

                    if (
                        request.direction == grpc_pb2.SAMPLE_DIRECTION_RX
                        and request.kind == grpc_pb2.SAMPLE_FRAME_REQUEST
                    ):
                        if not entry.type_id.endswith("RXStreamer"):
                            raise RemoteRFStaleHandleError("RX request used a non-RX handle")
                        session_manager._check_blocked_tags(session, entry.type_id, "recv")
                        if request.one_packet:
                            raise RemoteRFProtocolError(
                                "one_packet is not exposed by the pinned "
                                "UHD 4.10 Python RXStreamer.recv binding"
                            )
                        buffer = np.empty(shape, dtype=dtype)
                        metadata = self._metadata_object(
                            session.schema, "RXMetadata", request.metadata_json
                        )
                        timeout = _sample_timeout(request.timeout_sec)
                        count = 0
                        metadata_snapshot = snapshot_native(metadata)
                        limits = getattr(session.schema, "_freq_limits", None)
                        rx_limited = bool(limits is not None and limits.rx.is_active)
                        if not rx_limited:
                            with session.control_lock:
                                session_manager._sync_lockout_bypass(session)
                        # Lock order: session.control_lock (if rx_limited) -> admitted()
                        # -> per-slice entry.lock -> entry.rx_recv_lock. Keeping admitted()
                        # active across both branches prevents _Reaper from blocking on
                        # control_lock, while bounded slices let CloseSession / stop_cont finish promptly.
                        with session.control_lock if rx_limited else nullcontext():
                            if rx_limited:
                                session_manager._sync_lockout_bypass(session)
                            check_rx = getattr(session.schema, "check_rx_channels", None)
                            if callable(check_rx):
                                check_rx(entry.stream_channels)
                            if entry.rx_worker and entry.rx_worker.is_alive():
                                with session_manager.admitted(session, entry):
                                    count, metadata_snapshot = self._recv_prefetched(
                                        entry,
                                        buffer,
                                        timeout,
                                        session=session,
                                    )
                            else:
                                with session_manager.admitted(session, entry):
                                    stop_gen = (
                                        entry.rx_stop_generation,
                                        session.rx_stop_generation,
                                    )
                                    deadline = time.monotonic() + timeout
                                    remaining_budget = timeout
                                    while count < int(request.sample_count):
                                        if (
                                            session.closed
                                            or entry.closed
                                            or (
                                                entry.rx_stop_generation,
                                                session.rx_stop_generation,
                                            )
                                            != stop_gen
                                        ):
                                            break
                                        remaining = min(
                                            remaining_budget,
                                            max(0.0, deadline - time.monotonic()),
                                        )
                                        if count and remaining <= 0.0:
                                            break
                                        sliced = remaining > _RX_WAIT_SLICE_SEC
                                        slice_timeout = (
                                            min(remaining, _RX_WAIT_SLICE_SEC)
                                            if remaining > 0.0
                                            else 0.0
                                        )
                                        current_metadata = (
                                            metadata
                                            if count == 0
                                            else self._metadata_object(
                                                session.schema,
                                                "RXMetadata",
                                                request.metadata_json,
                                            )
                                        )
                                        target = buffer[..., count:]
                                        slice_start = time.monotonic()
                                        with entry.lock, entry.rx_recv_lock:
                                            if (
                                                session.closed
                                                or entry.closed
                                                or (
                                                    entry.rx_stop_generation,
                                                    session.rx_stop_generation,
                                                )
                                                != stop_gen
                                            ):
                                                break
                                            received = int(
                                                entry.value.recv(
                                                    _native_uhd_buffer(target),
                                                    current_metadata,
                                                    slice_timeout,
                                                )
                                            )
                                        elapsed = max(0.0, time.monotonic() - slice_start)
                                        if received < 0 or received > target.shape[-1]:
                                            raise RemoteRFProtocolError(
                                                "native RX returned an invalid sample count"
                                            )
                                        current_snapshot = snapshot_native(current_metadata)
                                        error_code = str(
                                            current_snapshot.get("error_code", "none")
                                        ).rsplit(".", 1)[-1].lower()
                                        is_timeout = error_code in {
                                            "timeout",
                                            "error_code_timeout",
                                        }
                                        has_error = error_code not in {
                                            "none",
                                            "error_code_none",
                                        }
                                        if count == 0 or (has_error and not is_timeout):
                                            metadata = current_metadata
                                            metadata_snapshot = current_snapshot
                                        count += received
                                        if is_timeout:
                                            remaining_budget -= max(elapsed, slice_timeout)
                                            if (
                                                not sliced
                                                or remaining_budget <= 0.0
                                                or time.monotonic() >= deadline
                                                or session.closed
                                                or entry.closed
                                                or (
                                                    entry.rx_stop_generation,
                                                    session.rx_stop_generation,
                                                )
                                                != stop_gen
                                            ):
                                                if count == 0:
                                                    metadata = current_metadata
                                                    metadata_snapshot = current_snapshot
                                                break
                                            continue
                                        remaining_budget -= elapsed
                                        if received == 0 or has_error:
                                            break
                        session_manager.get(session.session_id)
                        session_manager.get_handle(
                            session,
                            entry.handle,
                            generation=entry.generation,
                        )
                        if count < 0 or count > int(request.sample_count):
                            raise RemoteRFProtocolError(
                                "native RX returned an invalid sample count"
                            )
                        sliced = buffer[..., :count] if buffer.ndim > 1 else buffer[:count]
                        payload = np.ascontiguousarray(sliced).tobytes(order="C")
                        time_spec = metadata_snapshot.get("time_spec")
                        if isinstance(time_spec, Mapping):
                            device_time = float(time_spec.get("secs", 0.0) or 0.0)
                        else:
                            device_time = _call_value(
                                getattr(metadata, "time_spec", None),
                                "get_real_secs",
                                0.0,
                            )
                        self._finish_operation(entry, request.operation_id)
                        yield grpc_pb2.SampleFrame(
                            session_id=session.session_id,
                            handle=entry.handle,
                            generation=entry.generation,
                            operation_id=request.operation_id,
                            sequence=request.sequence,
                            direction=request.direction,
                            kind=grpc_pb2.SAMPLE_FRAME_DATA,
                            dtype=_sample_dtype_tag(dtype),
                            shape=list(sliced.shape),
                            channels=list(request.channels),
                            sample_count=count,
                            payload=payload,
                            metadata_json=json.dumps(
                                metadata_snapshot,
                                sort_keys=True,
                                separators=(",", ":"),
                            ),
                            device_time_secs=float(device_time or 0.0),
                            credits=1,
                        )
                        continue

                    if (
                        request.direction == grpc_pb2.SAMPLE_DIRECTION_TX
                        and request.kind == grpc_pb2.SAMPLE_FRAME_DATA
                    ):
                        if not entry.type_id.endswith("TXStreamer"):
                            raise RemoteRFStaleHandleError("TX data used a non-TX handle")
                        session_manager._check_blocked_tags(session, entry.type_id, "send")
                        if len(request.payload) != byte_count:
                            raise RemoteRFProtocolError(
                                "TX payload byte length does not match dtype/shape"
                            )
                        samples = np.frombuffer(request.payload, dtype=dtype).reshape(shape)
                        metadata = self._metadata_object(
                            session.schema, "TXMetadata", request.metadata_json
                        )
                        timeout = _sample_timeout(request.timeout_sec)
                        limits = getattr(session.schema, "_freq_limits", None)
                        tx_limited = bool(limits is not None and limits.tx.is_active)
                        if not tx_limited:
                            with session.control_lock:
                                session_manager._sync_lockout_bypass(session)
                        with (
                            session.control_lock if tx_limited else nullcontext()
                        ), entry.lock, session_manager.admitted(session, entry):
                            if tx_limited:
                                session_manager._sync_lockout_bypass(session)
                            check_tx = getattr(session.schema, "check_tx_channels", None)
                            if callable(check_tx):
                                check_tx(entry.stream_channels)
                            check_tx_md = getattr(session.schema, "check_tx_metadata", None)
                            if callable(check_tx_md):
                                check_tx_md(metadata)
                            mark_tx = getattr(session.schema, "mark_tx_in_flight", None)
                            if callable(mark_tx):
                                mark_tx()
                            count = int(
                                entry.value.send(
                                    _native_uhd_buffer(samples),
                                    metadata,
                                    timeout,
                                )
                            )
                        session_manager.get(session.session_id)
                        if count < 0 or count > int(request.sample_count):
                            raise RemoteRFProtocolError(
                                "native TX returned an invalid sample count"
                            )
                        self._finish_operation(entry, request.operation_id)
                        yield grpc_pb2.SampleFrame(
                            session_id=session.session_id,
                            handle=entry.handle,
                            generation=entry.generation,
                            operation_id=request.operation_id,
                            sequence=request.sequence,
                            direction=request.direction,
                            kind=grpc_pb2.SAMPLE_FRAME_RESULT,
                            sample_count=count,
                            credits=1,
                        )
                        continue

                    raise RemoteRFProtocolError("unsupported sample frame transition")
                except Exception as exc:
                    if opened is not None:
                        self._finish_operation(opened[1], opened[2])
                    yield self._error_frame(request, exc)
                    return
        finally:
            if opened is not None:
                self._finish_operation(opened[1], opened[2])
