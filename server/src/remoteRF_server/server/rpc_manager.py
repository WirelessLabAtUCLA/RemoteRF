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

# from ..drivers.adalm_pluto.pluto_remote_server import PlutoServer
# from .reservation import reservation_handler
# import numpy as np

from ..common.utils import *
# from .device_manager import acquire_device, VirtualDevice
# from ..host import host_tunnel_server as hts  

# import sys

# class RpcManager:
#     def __init__(self):
#         self.debug = False
    
#     def run_rpc(self, *, function_name, args) -> map:
            
#         function_name_args = function_name.split(':')
        
#         # print(f"RPC: {function_name}, ARGS: {args}")
#         # try:
#         if function_name_args[0] == "Pluto":
#             if 'a' not in args:
#                 return {'a': map_arg('No token provided')}

#             api_token = unmap_arg(args['a'])

#             # Resolve once + serialize per-device I/O (local OR host)
#             with acquire_device(api_token) as (gid, dev):
#                 # Build payload for the *next stage* (local driver OR host agent)
#                 fwd_args = dict(args)
#                 fwd_args.pop('a', None)                 # remove external API token
#                 fwd_args['g'] = map_arg(int(gid))       # or map_arg(str(gid)) if your map_arg expects str

#                 if isinstance(dev, VirtualDevice):
#                     # Host pipeline
#                     return hts.forward_request(
#                         host_id=dev.host_id,
#                         device_id=dev.device_id,
#                         function_name=function_name,
#                         args=fwd_args,
#                     )
                 
#                 return {'a': map_arg('No token provided')}
#         elif function_name_args[0] == "HackRF":
#             pass
#         elif function_name_args[0] == "ACC":
#             return reservation_handler.handle_call(function_name=function_name_args[1], args=args)
        
#         if function_name == "echo":
#             return args        
    
#     def toggle_debug(self):
#         self.debug = not self.debug

import json

import numpy as np

from remoterf_device_core.idl.tags import (
    OLD_HOST_TAGS_ERROR,
    blocked_tag_message,
    find_blocked_tag,
    v1_function_label,
    v1_method_name,
)
from remoterf_device_core.v2_errors import RemoteRFPolicyError

from .reservation import reservation_handler
from ..common.utils import *
from ..common.grpc import grpc_pb2 as generic_pb2
from .device_manager import (
    VirtualDevice,
    acquire_device,
    acquire_device_by_gid,
    find_device_id_by_name,
    get_device_by_id,
    get_device_schema,
    resolve_gid_for_token,
    verify_device_reservation,
)
from ..host import host_tunnel_server as hts


# <Prefix>:batch:CALLN runs op0..op{n-1} in order under one io_lock hold.
_BATCH_MAX_OPS = 64
_BATCH_VERBS = {"GET", "SET", "CALL0", "CALL1", "CALLN"}
_BATCH_ROUTING_KEYS = {
    "a", "g", "gid", "token", "device_id", "device_name",
    "__rrf_reservation_tag", "__rrf_blocked_tags", "__rrf_granted_tags", "__rrf_master_bypass",
}
# <Prefix>:rx_n:CALL1 returns up to arg1 rx() buffers stacked on a new axis.
_RX_N_MAX_BUFFERS = 64
_RX_N_MAX_SAMPLES = 1 << 20


def _check_v1_blocked_tags(
    schema: object,
    prop: str,
    verb: str,
    blocked_tags,
    granted_tags=(),
) -> None:
    if schema is None:
        return
    get_tags = getattr(schema, "get_method_tags", None)
    if not callable(get_tags):
        return
    method_name = v1_method_name(prop, verb)
    if method_name is None:
        return
    matched = find_blocked_tag(get_tags(method_name), blocked_tags, granted_tags)
    if matched is not None:
        raise RemoteRFPolicyError(
            blocked_tag_message(v1_function_label(prop, verb), matched),
            method=method_name,
        )


def _normalize_device_rpc_type(value: str) -> str:
    return "".join(ch for ch in str(value or "").lower() if ch.isalnum())


def _wire(result, args: dict):
    """map_arg, in the sample encoding the caller asked for (Gate I slice 3).

    ``wire`` is opt-in per call: ``c64`` halves complex128 samples, ``i16``
    quarters them when they are integer-valued IQ (a 12-bit ADC's are) and
    otherwise sends them unchanged (lossless or nothing). A multi-channel
    result (list of per-channel arrays) is stacked first, as map_arg would.
    Anything else, or no flag, is as before.
    """
    from ..common.utils.process_arg import fits_iq16, map_iq16

    wire = unmap_arg(args["wire"]) if "wire" in args else None
    if wire not in ("c64", "i16"):
        return map_arg(result)
    if isinstance(result, (list, tuple)):
        try:
            result = np.asarray(result)
        except Exception:
            pass
    if isinstance(result, np.ndarray) and np.iscomplexobj(result):
        if wire == "c64":
            return map_arg(result.astype(np.complex64))
        if fits_iq16(result):
            return map_iq16(result)
    return map_arg(result)


class RpcManager:
    def __init__(self):
        self.debug = False

    def run_rpc(self, *, function_name, args) -> map:
        fn_type = function_name.split(':', 1)[0]

        if fn_type == "IDL":
            return self._handle_idl(function_name.split(':', 1)[1], args)

        if fn_type == "ACC":
            return reservation_handler.handle_call(function_name=function_name.split(':', 1)[1], args=args)

        if function_name == "echo":
            return args

        if self._looks_like_device_rpc(function_name):
            return self._handle_device_rpc(function_name=function_name, args=args)

        return {'a': map_arg(f'Unknown RPC: {function_name}')}

    # ── IDL control-plane ────────────────────────────────────────────

    def _looks_like_device_rpc(self, function_name: str) -> bool:
        parts = function_name.split(':', 2)
        return len(parts) == 3 and all(parts)

    def _handle_device_rpc(self, *, function_name: str, args: dict) -> dict:
        if 'a' not in args:
            return {'a': map_arg('No token provided')}

        api_token = unmap_arg(args['a'])

        federated = self._federated_route(token=api_token)
        if federated is not None:
            return self._federated_rpc(federated, function_name=function_name, args=args)

        try:
            with acquire_device(api_token, include_policy=True) as (
                gid,
                dev,
                blocked_tags,
                granted_tags,
                reservation,
            ):
                return self._dispatch_acquired(
                    function_name=function_name,
                    args=args,
                    gid=gid,
                    dev=dev,
                    blocked_tags=blocked_tags,
                    granted_tags=granted_tags,
                    reservation=reservation,
                )

        except Exception as e:
            return {'a': map_arg(str(e))}

    # ── HOME device plane: a partner's device behind a HOME-minted token ──

    def _federated_route(self, *, token=None, device_id=None):
        """(local_account_id, alias row) when the call targets a partner device."""
        plane = getattr(reservation_handler, "federation_devices", None)
        if plane is None:
            return None
        if token is not None:
            route = plane.resolve_token(token)
            if route is not None:
                return int(route["local_account_id"]), route
        if device_id is not None:
            alias = plane.alias(device_id)
            if alias is not None:
                # No account on a by-id schema lookup: borrow the HOME account
                # that last reserved this alias; the owner still gates it on
                # that proxy's visibility.
                account = plane.account_for_alias(alias["alias_id"])
                if account is not None:
                    return account, alias
        return None

    def _federated_rpc(self, federated, *, function_name: str, args: dict) -> dict:
        local_account_id, alias = federated
        try:
            results = reservation_handler.federation_devices.rpc(
                local_account_id=local_account_id, alias=alias,
                function_name=function_name, args=args,
            )
            if function_name.startswith("IDL:"):
                # The Client learns here that this token drives a partner's
                # device, and opens its direct path to that lab (Gate I).
                results["federated"] = map_arg(alias["owner_deployment_id"])
            return results
        except Exception as e:
            key = 'error' if function_name.startswith("IDL:") else 'a'
            return {key: map_arg(str(e))}

    def run_device_rpc_for_gid(self, *, gid: int, function_name: str, args: dict, expected_reservation: tuple[str, str] | None = None) -> dict:
        """Run an ordinary device RPC against an already-authorized device.

        The federated device path uses this: the destination has already
        verified a one-time grant and a current reservation for this exact
        principal and device, so there is no bearer token to resolve. The
        driver dispatch below is the same one a native token-bearing call
        takes, so hardware behaviour and locking are identical.
        """

        if function_name.startswith("DynamicV2:"):
            # Dynamic v2 keeps its own session locking, as it does natively.
            from .dynamic_v2_bridge import run_bridge

            return run_bridge(operation=function_name.split(":")[1], args=args, gid=int(gid), expect=expected_reservation)
        if not self._looks_like_device_rpc(function_name):
            raise ValueError(f"not a device RPC: {function_name!r}")
        from remoterf_device_core.v2_errors import RemoteRFPolicyError
        from .device_manager import ReservationChangedError
        try:
            with acquire_device_by_gid(
                int(gid), expected_reservation=expected_reservation, include_policy=True
            ) as (resolved, dev, blocked_tags, granted_tags, reservation):
                return self._dispatch_acquired(
                    function_name=function_name,
                    args=args,
                    gid=resolved,
                    dev=dev,
                    blocked_tags=blocked_tags,
                    granted_tags=granted_tags,
                    reservation=reservation,
                )
        except (RemoteRFPolicyError, ReservationChangedError) as exc:
            return {"a": map_arg(str(exc))}

    def _dispatch_acquired(
        self,
        *,
        function_name: str,
        args: dict,
        gid: int,
        dev: object,
        blocked_tags: tuple[str, ...] | None = None,
        granted_tags: tuple[str, ...] | None = None,
        reservation: tuple[str, str] | None = None,
    ) -> dict:
        if reservation is not None:
            verify_device_reservation(gid, reservation)

        effective_blocked = (
            tuple(getattr(dev, "blocked_tags", ()) or ())
            if blocked_tags is None
            else tuple(blocked_tags)
        )
        effective_granted = (
            tuple(getattr(dev, "granted_tags", ()) or ())
            if granted_tags is None
            else tuple(granted_tags)
        )

        self._validate_device_rpc_type(function_name=function_name, gid=gid, dev=dev)

        if isinstance(dev, VirtualDevice) and effective_blocked:
            if not hts.host_supports_function_tags(dev.host_id):
                raise RemoteRFPolicyError(OLD_HOST_TAGS_ERROR)

        # Both live in the RPC layer, not in schemas, so no schema hash moves.
        # An old server sends either to dispatch("call_batch"/"call_rx_n"),
        # which refuses before running anything: the client's probe is safe.
        # A driver's own call_batch/call_rx_n keeps its meaning.
        _, prop, verb = function_name.split(':', 2)
        calls = (
            dev.list_exposed().get("calls", [])
            if prop in ("batch", "rx_n") and hasattr(dev, "list_exposed") else []
        )
        if prop == "batch" and verb == "CALLN" and "call_batch" not in calls:
            return self._run_batch(
                function_name=function_name,
                args=args,
                gid=gid,
                dev=dev,
                blocked_tags=effective_blocked,
                granted_tags=effective_granted,
                reservation=reservation,
            )
        if prop == "rx_n" and verb == "CALL1" and "call_rx_n" not in calls and (
            isinstance(dev, VirtualDevice) or "call_rx" in calls
        ):
            return self._run_rx_n(
                function_name=function_name,
                args=args,
                gid=gid,
                dev=dev,
                blocked_tags=effective_blocked,
                granted_tags=effective_granted,
                reservation=reservation,
            )

        if self._should_use_builtin_ip_fallback(function_name=function_name, gid=gid, dev=dev):
            return {"ip": map_arg(self._builtin_ip_fallback(gid=gid, dev=dev))}

        if isinstance(dev, VirtualDevice):
            if not getattr(dev, "is_master", False):
                from .host_dynamic_v2 import lab_copy
                local = lab_copy(gid, dev)
                if local is not None:
                    _check_v1_blocked_tags(
                        local, prop, verb, effective_blocked, effective_granted
                    )
            fwd_args = dict(args)
            fwd_args.pop('a', None)
            fwd_args.pop('__rrf_blocked_tags', None)
            fwd_args.pop('__rrf_granted_tags', None)
            fwd_args.pop('__rrf_master_bypass', None)
            fwd_args['g'] = map_arg(int(gid))
            fwd_args['__rrf_reservation_tag'] = map_arg(dev.reservation_tag)
            if getattr(dev, "is_master", False):
                fwd_args['__rrf_master_bypass'] = map_arg(True)
            results = hts.handle_host_device(
                hts.get_tunnel_registry(create=False),
                host_id=dev.host_id,
                device_id=dev.device_id,
                function_name=function_name,
                args=fwd_args,
                timeout_sec=25.0,
            )
            failed = "Error" in results
            if "Ok" in results:
                failed = failed or not bool(unmap_arg(results["Ok"]))
            if failed:
                error = str(unmap_arg(results["Error"]) or "") if "Error" in results else ""
                return {"a": map_arg(
                    error or "The device did not answer in time; it may still be powering on. Try again."
                )}
            return results

        return self._dispatch_local_schema(
            function_name=function_name,
            args=args,
            gid=gid,
            dev=dev,
            blocked_tags=effective_blocked,
            granted_tags=effective_granted,
            reservation=reservation,
        )

    def _run_batch(
        self,
        *,
        function_name: str,
        args: dict,
        gid: int,
        dev: object,
        blocked_tags: tuple[str, ...] | None = None,
        granted_tags: tuple[str, ...] | None = None,
        reservation: tuple[str, str] | None = None,
    ) -> dict:
        """Every op is checked before any runs; the first failing op (raised,
        or answered with ``a``/``Error``) stops the batch. Success returns the
        last op's results plus ``batch_done``; failure at op i returns
        ``batch_done = batch_failed = i`` and ``batch_error``."""
        prefix = function_name.split(':', 1)[0]
        names = {str(key) for key in args if str(key).startswith("op")}
        count = len(names)
        if not 1 <= count <= _BATCH_MAX_OPS or names != {f"op{i}" for i in range(count)}:
            raise ValueError(f"batch needs op0..op{{n-1}}, 1 <= n <= {_BATCH_MAX_OPS}")
        ops = []
        for i in range(count):
            arg = args[f"op{i}"]
            if arg.WhichOneof("value") != "bytes_value":
                raise ValueError(f"batch op{i} is not a request")
            op = generic_pb2.GenericRPCRequest()
            try:
                op.ParseFromString(arg.bytes_value)
            except Exception:
                raise ValueError(f"batch op{i} is not a request") from None
            parts = op.function_name.split(':', 2)
            if (
                len(parts) != 3
                or parts[0] != prefix
                or parts[1] in ("", "batch")
                or parts[2] not in _BATCH_VERBS
                or _BATCH_ROUTING_KEYS & set(op.args)
            ):
                raise ValueError(f"batch op{i} is not allowed: {op.function_name!r}")
            ops.append(op)

        results = {}
        for i, op in enumerate(ops):
            try:
                results = self._dispatch_acquired(
                    function_name=op.function_name,
                    args=dict(op.args),
                    gid=gid,
                    dev=dev,
                    blocked_tags=blocked_tags,
                    granted_tags=granted_tags,
                    reservation=reservation,
                )
                failure = results.get('a', results.get('Error'))
                error = None if failure is None else str(unmap_arg(failure))
            except Exception as exc:
                error = str(exc)
            if error is not None:
                return {
                    "batch_done": map_arg(i),
                    "batch_failed": map_arg(i),
                    "batch_error": map_arg(error),
                }
        return {**results, "batch_done": map_arg(count)}

    def _run_rx_n(
        self,
        *,
        function_name: str,
        args: dict,
        gid: int,
        dev: object,
        blocked_tags: tuple[str, ...] | None = None,
        granted_tags: tuple[str, ...] | None = None,
        reservation: tuple[str, str] | None = None,
    ) -> dict:
        """``arg1`` rx() calls back to back under the held io_lock, each exactly
        as a plain rx would run (so a Host device expands here too), stacked to
        shape (m, ...) and sent in the caller's ``wire`` encoding. A failure on
        the first buffer is the plain rx failure; a later one returns the
        buffers already captured, and the next call surfaces it."""
        if 'arg1' not in args:
            raise ValueError("CALL1 requires 'arg1' in args")
        want = max(1, min(int(unmap_arg(args['arg1'])), _RX_N_MAX_BUFFERS))
        rx_name = function_name.split(':', 1)[0] + ":rx:CALL0"
        rx_args = {key: value for key, value in args.items() if key != 'arg1'}
        buffers = []
        while len(buffers) < want:
            try:
                results = self._dispatch_acquired(
                    function_name=rx_name,
                    args=rx_args,
                    gid=gid,
                    dev=dev,
                    blocked_tags=blocked_tags,
                    granted_tags=granted_tags,
                    reservation=reservation,
                )
                buffer = None if 'Error' in results or 'rx' not in results else unmap_arg(results['rx'])
            except Exception:
                if not buffers:
                    raise
                break
            if not isinstance(buffer, np.ndarray):
                if not buffers:
                    return results
                break
            buffers.append(buffer)
            want = min(want, max(1, _RX_N_MAX_SAMPLES // max(1, buffer.size)))
        return {"rx_n": _wire(np.stack(buffers), args)}

    def _validate_device_rpc_type(self, *, function_name: str, gid: int, dev: object) -> None:
        requested_type = function_name.split(':', 1)[0]
        actual_type = self._resolve_device_type(gid=gid, dev=dev)

        if not actual_type:
            return

        if _normalize_device_rpc_type(requested_type) != _normalize_device_rpc_type(actual_type):
            raise ValueError(
                f"RPC device type {requested_type!r} does not match reserved device type {actual_type!r}"
            )

    def _should_use_builtin_ip_fallback(self, *, function_name: str, gid: int, dev: object) -> bool:
        _, prop, verb = function_name.split(':', 2)
        if prop != "ip" or verb != "CALL0":
            return False

        schema = dev if hasattr(dev, "list_exposed") else get_device_schema(gid)
        if schema is None or not hasattr(schema, "list_exposed"):
            return True

        calls = schema.list_exposed().get("calls", [])
        return "call_ip" not in calls

    def _builtin_ip_fallback(self, *, gid: int, dev: object) -> str:
        actual_type = self._resolve_device_type(gid=gid, dev=dev) or "device"
        return f"{actual_type}:{int(gid)}"

    def _resolve_device_type(self, *, gid: int, dev: object) -> str:
        for candidate in (getattr(dev, "device_type", None), getattr(dev, "kind", None)):
            if candidate:
                return str(candidate)

        schema = get_device_schema(gid)
        if schema is None:
            return ""
        return str(getattr(schema, "device_type", "") or "")

    def _dispatch_local_schema(
        self,
        *,
        function_name: str,
        args: dict,
        dev: object,
        gid: int | None = None,
        blocked_tags: tuple[str, ...] | None = None,
        granted_tags: tuple[str, ...] | None = None,
        reservation: tuple[str, str] | None = None,
    ) -> dict:
        from contextlib import nullcontext
        from .device_manager import hardware_access
        with hardware_access.native(gid) if gid is not None else nullcontext():
            return self._dispatch_native_schema(
                function_name=function_name,
                args=args,
                dev=dev,
                gid=gid,
                blocked_tags=blocked_tags,
                granted_tags=granted_tags,
                reservation=reservation,
            )

    def _dispatch_native_schema(
        self,
        *,
        function_name: str,
        args: dict,
        dev: object,
        gid: int | None = None,
        blocked_tags: tuple[str, ...] | None = None,
        granted_tags: tuple[str, ...] | None = None,
        reservation: tuple[str, str] | None = None,
    ) -> dict:
        _, prop, verb = function_name.split(':', 2)
        if gid is not None and reservation is not None:
            verify_device_reservation(gid, reservation)
        effective_blocked = (
            getattr(dev, "blocked_tags", ())
            if blocked_tags is None
            else blocked_tags
        )
        effective_granted = (
            getattr(dev, "granted_tags", ())
            if granted_tags is None
            else granted_tags
        )
        _check_v1_blocked_tags(dev, prop, verb, effective_blocked, effective_granted)

        if gid is not None and (
            getattr(dev, "session_scoped", False)
            or callable(getattr(dev, "open_native_device", None))
        ):
            from .dynamic_v2 import session_manager

            if getattr(dev, "device", None) is None or session_manager.busy(gid):
                # The legacy path is about to use the hardware; a Dynamic
                # v2 session left behind by an earlier run must not block it.
                session_manager.close_gid(gid)
                if session_manager.cleanup_pending(gid):
                    raise RuntimeError("previous native cleanup is still in progress")
                if reservation is not None:
                    verify_device_reservation(gid, reservation)

        if verb == "GET":
            result = dev.dispatch(f"get_{prop}", {})
            return {prop: map_arg(result)}

        if verb == "SET":
            value = unmap_arg(args[prop])
            dev.dispatch(f"set_{prop}", {"value": value})
            return {}

        if verb == "CALL0":
            result = dev.dispatch(f"call_{prop}", {})
            return {prop: _wire(result, args)} if result is not None else {prop: map_arg('None')}

        if verb == "CALL1":
            if 'arg1' not in args:
                raise ValueError("CALL1 requires 'arg1' in args")
            value = unmap_arg(args['arg1'])
            result = dev.dispatch(f"call_{prop}", {"value": value})
            return {prop: map_arg(result)} if result is not None else {prop: map_arg('None')}

        if verb == "CALLN":
            reserved = {
                "a", "g", "token", "device_id", "device_name", "wire",
                "__rrf_reservation_tag", "__rrf_blocked_tags", "__rrf_granted_tags", "__rrf_master_bypass",
            }
            call_args = {
                str(key): unmap_arg(value)
                for key, value in dict(args).items()
                if str(key) not in reserved
            }
            result = dev.dispatch(f"call_{prop}", call_args)
            return {prop: map_arg(result)} if result is not None else {prop: map_arg('None')}

        raise ValueError(f"Unknown verb {verb!r} in {function_name!r}")

    def _resolve_idl_target(self, args: dict) -> tuple[int | None, str | None]:
        if 'token' in args:
            api_token = str(unmap_arg(args['token']))
            gid = resolve_gid_for_token(api_token)
            if gid is None:
                return None, 'No schema available for this token (invalid token or device offline)'
            return gid, None

        if 'device_id' in args:
            try:
                return int(unmap_arg(args['device_id'])), None
            except (ValueError, TypeError):
                return None, 'device_id must be an integer'

        if 'device_name' in args:
            name = str(unmap_arg(args['device_name']))
            gid = find_device_id_by_name(name)
            if gid is None:
                return None, f'No device found with name {name!r}'
            return gid, None

        return None, 'IDL:get_drivers requires token, device_id, or device_name'

    def _fetch_host_idl(self, *, gid: int, dev: VirtualDevice, args: dict) -> dict:
        registry = hts.get_tunnel_registry(create=False)
        if registry is None:
            return {'error': map_arg('Host tunnel registry unavailable')}

        req = generic_pb2.GenericRPCRequest(function_name="IDL:get_drivers")
        for key, value in dict(args).items():
            if str(key) == "token":
                continue
            req.args[str(key)].CopyFrom(value)
        req.args["device_id"].CopyFrom(map_arg(int(gid)))
        req.args["g"].CopyFrom(map_arg(int(gid)))

        try:
            resp = hts.handle_host_device_request(
                registry,
                host_id=dev.host_id,
                device_id=dev.device_id,
                request=req,
                timeout_sec=10.0,
            )
        except Exception as e:
            return {'error': map_arg(str(e))}

        results = dict(resp.results)
        if 'error' in results:
            return results

        err = results.get('Error')
        if err is not None:
            return {'error': map_arg(str(unmap_arg(err)))}

        ok = results.get('Ok')
        if ok is not None:
            try:
                if not bool(unmap_arg(ok)):
                    return {'error': map_arg('Host schema fetch failed')}
            except Exception:
                return {'error': map_arg('Host schema fetch failed')}

        return results

    def _handle_idl(self, sub: str, args: dict) -> dict:
        """
        IDL:get_drivers  →  schema + driver metadata for a device.

        Args (one required):
            device_id   int     gid of the device
            device_name str     human-readable name (case-insensitive match)

        Returns:
            schema          str   full IDL as compact JSON  (parse with json.loads)
            driver_version  str   e.g. "0.0.1"
            schema_hash     str   e.g. "sha256:abcdef..."
            device_type     str   e.g. "pluto"
        """
        if sub == "get_drivers":
            federated = self._federated_route(
                token=unmap_arg(args['token']) if 'token' in args else None,
                device_id=unmap_arg(args['device_id']) if 'device_id' in args else None,
            )
            if federated is not None:
                return self._federated_rpc(federated, function_name="IDL:get_drivers", args=args)
            gid, err = self._resolve_idl_target(args)
            if err is not None or gid is None:
                return {'error': map_arg(err or 'Unable to resolve device')}

            resolved = get_device_by_id(gid)
            dev = resolved[0] if resolved is not None else None

            if isinstance(dev, VirtualDevice):
                from .host_dynamic_v2 import lab_copy

                local = lab_copy(gid, dev)
                wants_v2 = "schema_versions" in args and "2.0" in list(unmap_arg(args["schema_versions"]) or [])
                if local is not None and wants_v2 and callable(getattr(local, "get_idl_v2", None)):
                    v2_family = (local.get_idl_v2().get("native_api") or {}).get("family")
                    if not v2_family or v2_family == "uhd-python":
                        local = lab_copy(gid, dev, version="v2")
                if local is None:
                    return self._fetch_host_idl(gid=gid, dev=dev, args=args)

            schema = get_device_schema(gid)
            if schema is None:
                return {'error': map_arg(f'No schema available for device {gid} (offline)')}

            requested_versions = []
            if "schema_versions" in args:
                try:
                    requested_versions = list(unmap_arg(args["schema_versions"]) or [])
                except Exception:
                    requested_versions = []
            get_v2 = getattr(schema, "get_idl_v2", None)
            if "2.0" in requested_versions and callable(get_v2):
                schema_v2 = get_v2()
                family = (schema_v2.get("native_api") or {}).get("family")
                if not family or family == "uhd-python":
                    return {
                        'schema': map_arg(json.dumps(
                            schema_v2, sort_keys=True, separators=(",", ":")
                        )),
                        'schema_version': map_arg("2.0"),
                        'driver_version': map_arg(schema.driver_version),
                        'schema_hash': map_arg(schema_v2["schema_hash"]),
                        'device_type': map_arg(schema.device_type),
                        'control_protocol_version': map_arg("2.0"),
                        'streaming_protocol_version': map_arg("1.0"),
                    }

            return {
                'schema':         map_arg(schema.get_idl_json()),
                'driver_version': map_arg(schema.driver_version),
                'schema_hash':    map_arg(schema.get_idl_hash()),
                'device_type':    map_arg(schema.device_type),
            }

        return {'error': map_arg(f'Unknown IDL call: {sub!r}')}

rpc_manager = RpcManager()
