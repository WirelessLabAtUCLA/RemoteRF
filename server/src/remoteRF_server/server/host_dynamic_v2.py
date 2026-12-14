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

"""Proxy Dynamic v2 protobuf operations to devices owned by a HostRF agent."""
from __future__ import annotations

import json
import threading
import time
from dataclasses import dataclass, field

from remoterf_device_core.idl.tags import (
    GRANT_ALL_TAG,
    OLD_HOST_TAGS_ERROR,
    blocked_tag_message,
    find_blocked_tag,
)
from remoterf_device_core.manifest import builtin_hashes
from remoterf_device_core.integrations import IntegrationError
from remoterf_device_core.integrations.payload import (
    MAX_ENVELOPE_BYTES,
    MAX_FETCH_REPLY_BYTES,
    object_data,
)
from remoterf_device_core.integrations.wire import (
    INTEGRATION_METHODS,
    decode_request,
    validate_response,
)

from ..common.grpc import grpc_pb2
from ..common.idl.v2 import SCHEMA_VERSION, get_method_tags, get_schema_tags
from ..common.utils import map_arg, unmap_arg
from ..host import host_tunnel_server as hts
from .device_manager import (
    ReservationChangedError,
    VirtualDevice,
    acquire_device,
    get_device_by_id,
    get_device_schema,
    parse_mastertoken,
    register_reservation_end_callback,
    resolve_gid_for_token,
)
from .v2_errors import (
    RemoteRFPolicyError,
    RemoteRFProtocolError,
    RemoteRFReservationError,
    RemoteRFSessionExpiredError,
    RemoteRFTransportError,
)


INTEGRATIONS_SCHEMA_OPT_IN = "2.0+integrations"
_MAX_INTEGRATION_WIRE_OVERHEAD = 16 * 1024
_MAX_ERROR_CODE_BYTES = 128
_MAX_ERROR_MESSAGE_BYTES = 4096
_MAX_ERROR_FIELD_BYTES = 256


def _sanitize_integration_error(response, method: str):
    if len(response.mutations) or response.HasField("result"):
        raise IntegrationError(
            "invalid_payload",
            "integration error reply cannot carry result or mutations",
        )
    err = response.error
    code = str(err.code or "")
    if not code or len(code) > _MAX_ERROR_CODE_BYTES or len(code.encode("utf-8")) > _MAX_ERROR_CODE_BYTES:
        raise IntegrationError("invalid_payload", "integration error code is invalid")
    message = str(err.message or "")
    if len(message.encode("utf-8")) > _MAX_ERROR_MESSAGE_BYTES:
        raise IntegrationError("payload_limit", "integration error message exceeds its budget")
    method_field = str(err.method or "")
    if len(method_field.encode("utf-8")) > _MAX_ERROR_CODE_BYTES:
        raise IntegrationError("invalid_payload", "integration error method is invalid")
    native_exception = str(err.native_exception or "")
    if len(native_exception.encode("utf-8")) > _MAX_ERROR_FIELD_BYTES:
        raise IntegrationError("invalid_payload", "integration error native_exception is invalid")
    uhd_version = str(err.uhd_version or "")
    if len(uhd_version.encode("utf-8")) > _MAX_ERROR_CODE_BYTES:
        raise IntegrationError("invalid_payload", "integration error uhd_version is invalid")
    details_raw = str(err.details_json or "")
    if details_raw:
        if len(details_raw) > MAX_ENVELOPE_BYTES or len(details_raw.encode("utf-8")) > MAX_ENVELOPE_BYTES:
            raise IntegrationError("payload_limit", "integration error details exceed budget")
        try:
            parsed_details = json.loads(details_raw)
        except (ValueError, UnicodeError, RecursionError) as exc:
            raise IntegrationError("invalid_payload", "invalid integration error details JSON") from exc
        sanitized_details = object_data(parsed_details, max_bytes=MAX_ENVELOPE_BYTES)
        details_json = json.dumps(sanitized_details, sort_keys=True, separators=(",", ":"))
    else:
        details_json = ""
    return grpc_pb2.InvokeResponse(
        error=grpc_pb2.ErrorEnvelope(
            code=code,
            message=message,
            details_json=details_json,
            method=method_field,
            native_exception=native_exception,
            uhd_version=uhd_version,
            retryable=bool(err.retryable),
            fatal_to_session=bool(err.fatal_to_session),
        )
    )


def _sanitize_integration_response(response, method: str):
    limit = (
        MAX_FETCH_REPLY_BYTES
        if method == "integration_fetch"
        else MAX_ENVELOPE_BYTES
    ) + _MAX_INTEGRATION_WIRE_OVERHEAD
    if response.ByteSize() > limit:
        raise IntegrationError("payload_limit", "integration reply exceeds wire budget")
    if response.error.code:
        return _sanitize_integration_error(response, method)
    if response.HasField("error"):
        raise IntegrationError(
            "invalid_payload",
            "successful integration reply cannot carry an error envelope",
        )
    sanitized = validate_response(response, method)
    return grpc_pb2.InvokeResponse(
        result=grpc_pb2.DynamicValue(
            json_value=json.dumps(sanitized, sort_keys=True, separators=(",", ":"))
        )
    )


def _root_type_id(schema_v2: dict | None) -> str:
    if isinstance(schema_v2, dict):
        for item in schema_v2.get("objects") or ():
            if (
                isinstance(item, dict)
                and item.get("kind") == "remote_handle"
                and (item.get("ownership") or {}).get("root")
                and item.get("python_path")
            ):
                return str(item["python_path"])
        if schema_v2.get("device_type") == "adalm_pluto":
            return "adi.Pluto"
    return "uhd.usrp.MultiUSRP"


def lab_copy(gid: int, device: VirtualDevice, *, version: str = "v1"):
    """The lab's own schema for a host device whose driver is a built-in (its
    host reported, this session, the manifest hash this lab's class also has
    for that schema version), else None: ask the host, which may run a custom driver."""
    try:
        registry = hts.get_tunnel_registry(create=False)
        if registry is None:
            return None
        reported = registry.get_host_device_schema_hash(device.host_id, device.device_id, version=version)
        if not reported or reported not in builtin_hashes():
            return None
        schema = get_device_schema(int(gid))
        if schema is None:
            return None
        ours = schema.get_idl_hash() if version == "v1" else schema.get_idl_v2()["schema_hash"]
        return schema if ours == reported else None
    except Exception:  # noqa: BLE001 - when in doubt, the host describes its own device
        return None


@dataclass
class HostSessionRoute:
    session_id: str
    gid: int
    host_id: str
    device_id: str
    reservation_tag: str = ""
    blocked_tags: tuple[str, ...] = ()
    granted_tags: tuple[str, ...] = ()
    is_master: bool = False
    schema_v2: dict | None = None
    root_handle: str = ""
    handles: dict[str, str] = field(default_factory=dict)
    closed: bool = False


class HostDynamicV2Proxy:
    def __init__(self):
        self._lock = threading.RLock()
        self._sessions: dict[str, HostSessionRoute] = {}

    @staticmethod
    def _virtual_for_gid(gid: int) -> VirtualDevice | None:
        resolved = get_device_by_id(int(gid))
        if resolved is None:
            return None
        device = resolved[0]
        return device if isinstance(device, VirtualDevice) else None

    def route_for_token(self, token: str) -> tuple[int, VirtualDevice] | None:
        try:
            gid = resolve_gid_for_token(token)
            if gid is None or self._virtual_for_gid(gid) is None:
                return None
            # Schema/session routing has always allowed master tokens on held
            # devices; admission must bind them to the current holder's tag.
            parsed = parse_mastertoken(token)
            if parsed and not parsed[1]:
                token = f"{token}_force"
            with acquire_device(token) as (gid, device):
                return (int(gid), device) if isinstance(device, VirtualDevice) else None
        except ReservationChangedError as exc:
            raise RemoteRFReservationError(str(exc)) from exc
        except (RuntimeError, IntegrationError):
            return None

    def is_remote_session(self, session_id: str) -> bool:
        with self._lock:
            return str(session_id) in self._sessions

    def _route(self, session_id: str, *, allow_closed: bool = False) -> HostSessionRoute:
        with self._lock:
            route = self._sessions.get(str(session_id))
        if route is None or (route.closed and not allow_closed):
            raise RemoteRFSessionExpiredError("unknown or closed Dynamic v2 host session")
        return route

    @staticmethod
    def _require_host_tag_support(host_id: str, blocked_tags: tuple[str, ...]) -> None:
        if blocked_tags and not hts.host_supports_function_tags(host_id):
            raise RemoteRFPolicyError(OLD_HOST_TAGS_ERROR)

    def _ensure_lab_schema_v2(self, route: HostSessionRoute) -> dict | None:
        if route.schema_v2 is not None or route.is_master:
            return route.schema_v2
        local = lab_copy(route.gid, route, version="v2")
        if local is None:
            return None
        schema_v2 = local.get_idl_v2()
        with self._lock:
            route.schema_v2 = schema_v2
        return schema_v2

    def _check_lab_v2_blocked_tags(
        self,
        route: HostSessionRoute,
        owner: str | None,
        method_name: str,
    ) -> None:
        if route.is_master:
            return
        schema_v2 = self._ensure_lab_schema_v2(route)
        if schema_v2 is None:
            return
        matched = None
        if owner:
            matched = find_blocked_tag(
                get_method_tags(schema_v2, owner, method_name),
                route.blocked_tags,
                route.granted_tags,
            )
        else:
            for (_owner_type, name), method_tags in get_schema_tags(schema_v2).items():
                if name == method_name:
                    matched = find_blocked_tag(
                        method_tags,
                        route.blocked_tags,
                        route.granted_tags,
                    )
                    if matched is not None:
                        break
        if matched is not None:
            raise RemoteRFPolicyError(
                blocked_tag_message(method_name, matched),
                method=method_name,
            )

    @staticmethod
    def _forward(
        route: HostSessionRoute | VirtualDevice,
        operation: str,
        request,
        response_type,
        *,
        timeout_sec: float = 30.0,
    ):
        registry = hts.get_tunnel_registry()
        if registry is None:
            raise RemoteRFTransportError("host tunnel registry is unavailable")

        host_id = route.host_id
        device_id = route.device_id
        if "token" in request.DESCRIPTOR.fields_by_name:
            # The lab already checked the reservation; the host swaps in its own
            # bridge token, so the client's never leaves this process.
            stripped = type(request)()
            stripped.CopyFrom(request)
            stripped.ClearField("token")
            request = stripped
        fwd_args = {
            "wire": map_arg(request.SerializeToString()),
            "__rrf_reservation_tag": map_arg(route.reservation_tag),
        }
        if getattr(route, "is_master", False):
            fwd_args["__rrf_master_bypass"] = map_arg(True)
        results = hts.handle_host_device(
            registry,
            host_id=host_id,
            device_id=device_id,
            function_name=f"DynamicV2:{operation}",
            args=fwd_args,
            timeout_sec=float(timeout_sec),
        )

        for key in ("Error", "error"):
            if key in results:
                try:
                    message = str(unmap_arg(results[key]))
                except Exception:
                    message = "host Dynamic v2 request failed"
                raise RemoteRFTransportError(
                    message,
                    details={
                        "host_id": host_id,
                        "device_id": device_id,
                        "operation": operation,
                    },
                )

        argument = results.get("wire")
        if argument is None:
            raise RemoteRFTransportError(
                "host Dynamic v2 response is missing wire data",
                details={"operation": operation},
            )
        wire = unmap_arg(argument)
        if not isinstance(wire, bytes):
            raise RemoteRFTransportError(
                "host Dynamic v2 wire response is not bytes",
                details={"operation": operation},
            )
        try:
            return response_type.FromString(wire)
        except Exception as exc:
            raise RemoteRFTransportError(
                "host Dynamic v2 response could not be decoded",
                details={"operation": operation},
            ) from exc

    def get_schema(self, request):
        target = self.route_for_token(request.token)
        if target is None:
            raise RemoteRFReservationError("invalid token or inactive host reservation")
        gid, device = target
        blocked_tags = () if getattr(device, "is_master", False) else tuple(getattr(device, "blocked_tags", ()) or ())
        self._require_host_tag_support(device.host_id, blocked_tags)
        include_integrations = INTEGRATIONS_SCHEMA_OPT_IN in request.schema_versions
        local = lab_copy(gid, device, version="v2")
        if local is not None:
            schema = local.get_idl_v2()
            family = (schema.get("native_api") or {}).get("family")
            if not include_integrations and family and family != "uhd-python":
                raise RemoteRFProtocolError(
                    f"device type {schema.get('device_type')!r} does not publish schema v2"
                )
            return grpc_pb2.GetSchemaResponse(
                schema_version=SCHEMA_VERSION,
                schema_json=json.dumps(schema, sort_keys=True, separators=(",", ":")),
                schema_hash=schema["schema_hash"],
            )
        response = self._forward(
            device,
            "GetSchema",
            request,
            grpc_pb2.GetSchemaResponse,
        )
        if not include_integrations and not response.error.code and response.schema_json:
            try:
                parsed = json.loads(response.schema_json)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                family = (parsed.get("native_api") or {}).get("family")
                if family and family != "uhd-python":
                    raise RemoteRFProtocolError(
                        f"device type {parsed.get('device_type')!r} does not publish schema v2"
                    )
        return response

    def open(self, request):
        target = self.route_for_token(request.token)
        if target is None:
            raise RemoteRFReservationError("invalid token or inactive host reservation")
        gid, device = target
        is_master = bool(getattr(device, "is_master", False))
        blocked_tags = () if is_master else tuple(getattr(device, "blocked_tags", ()) or ())
        granted_tags = (
            (GRANT_ALL_TAG,)
            if is_master
            else tuple(getattr(device, "granted_tags", ()) or ())
        )
        self._require_host_tag_support(device.host_id, blocked_tags)
        local = lab_copy(gid, device, version="v2") if not is_master else None
        schema_v2 = local.get_idl_v2() if local is not None else None
        response = self._forward(
            device,
            "OpenSession",
            request,
            grpc_pb2.OpenSessionResponse,
        )
        if response.session_id and not response.error.code:
            resp_schema = schema_v2
            if resp_schema is None and response.schema_json:
                try:
                    resp_schema = json.loads(response.schema_json)
                except Exception:
                    resp_schema = None
            root_type = _root_type_id(resp_schema)
            handles = {response.device_handle: root_type} if response.device_handle else {}
            route = HostSessionRoute(
                session_id=response.session_id,
                gid=gid,
                host_id=device.host_id,
                device_id=device.device_id,
                reservation_tag=device.reservation_tag,
                blocked_tags=blocked_tags,
                granted_tags=granted_tags,
                is_master=is_master,
                schema_v2=schema_v2,
                root_handle=response.device_handle,
                handles=handles,
            )
            with self._lock:
                if response.session_id in self._sessions:
                    raise RemoteRFTransportError("host returned a duplicate session id")
                self._sessions[response.session_id] = route
        return response

    def session_gid(self, session_id: str) -> int:
        return self._route(session_id).gid

    def invoke(self, request):
        route = self._route(request.session_id)
        is_integration = request.method in INTEGRATION_METHODS
        self._require_host_tag_support(route.host_id, route.blocked_tags)
        if not route.is_master:
            with self._lock:
                owner = route.handles.get(request.handle)
            if owner is None and request.handle == route.root_handle:
                owner = _root_type_id(route.schema_v2)
            self._check_lab_v2_blocked_tags(route, owner, request.method)
        if is_integration:
            try:
                decode_request(request)
            except IntegrationError as exc:
                raise RemoteRFProtocolError(
                    str(exc),
                    details={"integration_code": exc.code},
                    method=request.method,
                ) from None
        response = self._forward(
            route,
            "Invoke",
            request,
            grpc_pb2.InvokeResponse,
        )
        if is_integration:
            try:
                return _sanitize_integration_response(response, request.method)
            except IntegrationError as exc:
                raise RemoteRFProtocolError(
                    str(exc),
                    details={"integration_code": exc.code},
                    method=request.method,
                ) from None
        if (
            not response.error.code
            and response.HasField("result")
            and response.result.WhichOneof("value") == "json_value"
            and "__remoterf_handle__" in response.result.json_value
        ):
            try:
                parsed = json.loads(response.result.json_value)
            except Exception:
                parsed = None
            if isinstance(parsed, dict):
                child_handle = parsed.get("__remoterf_handle__")
                child_type = parsed.get("__remoterf_type__")
                if isinstance(child_handle, str) and child_handle and isinstance(child_type, str) and child_type:
                    with self._lock:
                        route.handles[child_handle] = child_type
        return response

    def close_handle(self, request):
        route = self._route(request.session_id)
        try:
            return self._forward(
                route,
                "CloseHandle",
                request,
                grpc_pb2.CloseResponse,
            )
        finally:
            with self._lock:
                route.handles.pop(request.handle, None)

    def close_session(self, request):
        route = self._route(request.session_id, allow_closed=True)
        try:
            return self._forward(
                route,
                "CloseSession",
                request,
                grpc_pb2.CloseResponse,
            )
        finally:
            with self._lock:
                self._sessions.pop(request.session_id, None)

    def sample_frame(self, request):
        route = self._route(request.session_id)
        self._require_host_tag_support(route.host_id, route.blocked_tags)
        if not route.is_master:
            if request.direction == grpc_pb2.SAMPLE_DIRECTION_TX and request.kind in {
                grpc_pb2.SAMPLE_FRAME_OPEN,
                grpc_pb2.SAMPLE_FRAME_DATA,
            }:
                with self._lock:
                    owner = route.handles.get(request.handle) or "uhd.usrp.TXStreamer"
                self._check_lab_v2_blocked_tags(route, owner, "send")
            elif request.direction == grpc_pb2.SAMPLE_DIRECTION_RX and request.kind in {
                grpc_pb2.SAMPLE_FRAME_OPEN,
                grpc_pb2.SAMPLE_FRAME_REQUEST,
            }:
                with self._lock:
                    owner = route.handles.get(request.handle) or "uhd.usrp.RXStreamer"
                self._check_lab_v2_blocked_tags(route, owner, "recv")
        timeout = max(30.0, float(request.timeout_sec or 0.0) + 5.0)
        return self._forward(
            route,
            "SampleFrame",
            request,
            grpc_pb2.SampleFrame,
            timeout_sec=timeout,
        )

    def gid_sessions(self, gid: int) -> list[str]:
        with self._lock:
            return [
                session_id
                for session_id, route in self._sessions.items()
                if route.gid == int(gid)
            ]

    def close_gid(self, gid: int, session_ids: list[str] | None = None) -> None:
        if session_ids is None:
            session_ids = self.gid_sessions(gid)
        for session_id in session_ids:
            try:
                self.close_session(
                    grpc_pb2.CloseSessionRequest(session_id=session_id)
                )
            except Exception:
                with self._lock:
                    self._sessions.pop(session_id, None)

    def close_gid_async(self, gid: int) -> list[str]:
        with self._lock:
            session_ids = []
            for session_id, route in self._sessions.items():
                if route.gid == int(gid):
                    route.closed = True
                    session_ids.append(session_id)
        if session_ids:
            threading.Thread(
                target=self.close_gid, args=(int(gid), session_ids), daemon=True
            ).start()
        return session_ids

    def sync_device_policy(
        self,
        gid: int,
        *,
        blocked_tags: tuple[str, ...] = (),
        granted_tags: tuple[str, ...] = (),
        dtype: str = "",
    ) -> list[str]:
        """Update non-master host proxy routes and close Pluto v2 sessions that
        no longer carry the sidecar grant."""
        gid = int(gid)
        clean_blocked = tuple(blocked_tags or ())
        clean_granted = tuple(granted_tags or ())
        is_pluto_dtype = str(dtype or "").strip().lower() == "adalm_pluto"
        to_close: list[str] = []
        with self._lock:
            for session_id, route in list(self._sessions.items()):
                if route.gid != gid or route.is_master:
                    continue
                route.blocked_tags = clean_blocked
                route.granted_tags = clean_granted
                schema_v2 = route.schema_v2
                is_pluto = is_pluto_dtype or (
                    isinstance(schema_v2, dict) and schema_v2.get("device_type") == "adalm_pluto"
                )
                if is_pluto:
                    root_type = _root_type_id(schema_v2)
                    tags = (
                        get_method_tags(schema_v2, root_type, "integration_start")
                        if isinstance(schema_v2, dict)
                        else ()
                    ) or ("TX", "+SIDECAR")
                    if find_blocked_tag(tags, clean_blocked, clean_granted) is not None:
                        route.closed = True
                        to_close.append(session_id)
        if to_close:
            threading.Thread(
                target=self.close_gid, args=(gid, to_close), daemon=True
            ).start()
        return to_close

    def close_all(self) -> int:
        with self._lock:
            session_ids = list(self._sessions)
        for session_id in session_ids:
            try:
                self.close_session(
                    grpc_pb2.CloseSessionRequest(session_id=session_id)
                )
            except Exception:
                with self._lock:
                    self._sessions.pop(session_id, None)
        return len(session_ids)

    def metrics(self) -> dict[str, int]:
        with self._lock:
            return {"host_sessions": len(self._sessions)}


host_session_proxy = HostDynamicV2Proxy()


def _end_host_reservation(gid: int) -> None:
    """Tell the device's host to close its sessions and reset it, then drop the routes here.

    The frame goes first: the next holder is already set, and the host handles
    it before any of that holder's frames queued behind it.
    """
    device = HostDynamicV2Proxy._virtual_for_gid(gid)
    registry = hts.get_tunnel_registry(create=False)
    if device is not None and registry is not None:
        registry.send_control(
            device.host_id, kind="reservation_end", device_id=device.device_id,
            payload={"at": time.time()}, drop_on_failure=True,
        )
    # CloseSession waits for a tunnel reply; Connect's inbound thread also
    # needs the reservation lock to resync, so never wait here under that lock.
    # Pick the sessions now: the next holder may open its own before the thread runs.
    sessions = host_session_proxy.gid_sessions(gid)
    threading.Thread(target=host_session_proxy.close_gid, args=(gid, sessions), daemon=True).start()


register_reservation_end_callback(_end_host_reservation)
