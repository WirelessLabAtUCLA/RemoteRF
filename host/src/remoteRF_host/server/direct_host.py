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

"""A client's punched path straight to this host, for one device.

The lab signals it down the tunnel: a direct_offer carrying the client's ICE
offer and a grant (an EdDSA JWT the lab signed for this host and device). The
host checks the grant offline, answers the offer, and serves that device's
calls over QUIC (the lab's Gate I framing) until the grant expires, the lab
revokes it, or the tunnel drops. Schema (IDL) calls stay on the lab's path.
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
from functools import partial
import json
import math
import os
import secrets
import ssl
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from remoterf_device_core.idl.tags import clean_granted_tags

from ..common.grpc import grpc_pb2
from ..common.utils.process_arg import map_arg

CONNECT_SECONDS = 30
OFFER_SECONDS = 18
IDLE_SECONDS = 600
MAX_PATHS_PER_DEVICE = 4  # one holder's processes; the oldest makes room
MAX_STREAMS_PER_PATH = 8
MAX_REQUEST_BYTES = 16 * 1024 * 1024
MAX_RELAY_HELLO_BYTES = 64 * 1024
RELAY_SESSION_SECONDS = 60
RELAY_HELLO_SECONDS = 5
RELAY_IDLE_SECONDS = 300
MAX_UNAUTHENTICATED_RELAY_CONNECTIONS = 16
GRANT_ENDED = "the reservation's grant has ended"


def available() -> bool:
    try:
        import aioice  # noqa: F401
        import aioquic  # noqa: F401
        from remoterf_device_core import direct  # noqa: F401
        from remoterf_federation_core.federation import verify_eddsa_jwt  # noqa: F401
    except Exception:
        return False
    return True


class DirectHost:
    def __init__(
        self, *, host_id: str, key_path: Path, run_call: Callable,
        clock: Callable[[], float] = time.time,
        relay_hello_seconds: float = RELAY_HELLO_SECONDS,
        relay_idle_seconds: float = RELAY_IDLE_SECONDS,
    ):
        self.host_id = host_id
        self.key_path = Path(key_path)
        self.cert_path = self.key_path.with_suffix(".crt")
        self.run_call = run_call  # (gid, GenericRPCRequest, expected_epoch=...) -> {name: Argument}
        self._clock = clock
        self._relay_hello_seconds = relay_hello_seconds
        self._relay_idle_seconds = relay_idle_seconds
        self._lock = threading.Lock()
        self._lab: dict = {}  # deployment_id, server_name, ca_pem, key (Ed25519PublicKey)
        self._grants: dict[int, dict] = {}  # gid -> claims of its newest grant
        self._revoked: set[str] = set()
        self._ended: dict[int, float] = {}
        self._accepted_iat: dict[int, float] = {}
        self._paths: dict[int, list] = {}
        self._call_locks: dict[int, asyncio.Lock] = {}
        self._relay_sessions: dict[str, tuple[int, str, float]] = {}
        self._relay_server = None
        self._relay_port: Optional[int] = None
        self._relay_cert_mtime_ns: Optional[int] = None
        self._relay_unauthenticated = 0
        self._loop: Optional[asyncio.AbstractEventLoop] = None

    # -- identity --------------------------------------------------------

    def public_key_pem(self) -> str:
        """This host's TLS key (made once, kept 0600); the lab's CA certifies it."""
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec

        if not self.key_path.exists():
            key = ec.generate_private_key(ec.SECP256R1())
            self.key_path.parent.mkdir(parents=True, exist_ok=True)
            pem = key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
            try:
                fd = os.open(self.key_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, "wb") as key_file:
                    key_file.write(pem)
        os.chmod(self.key_path, 0o600)
        key = serialization.load_pem_private_key(self.key_path.read_bytes(), None)
        return key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo).decode()

    def configure(self, info: dict) -> None:
        """lab_info: who signs grants, and the certificate clients will see."""
        from cryptography.hazmat.primitives import serialization

        key = serialization.load_pem_public_key(str(info["grant_key"]).encode())
        self.cert_path.parent.mkdir(parents=True, exist_ok=True)
        self.cert_path.write_text(str(info["cert_pem"]))
        self._relay_cert_mtime_ns = None
        with self._lock:
            self._lab = {
                "deployment_id": str(info["deployment_id"]),
                "server_name": str(info["server_name"]),
                "ca_pem": str(info["ca_pem"]),
                "key": key,
            }
        if self._loop is not None:
            coroutine = self._refresh_relay_context()
            try:
                future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
            except Exception:
                coroutine.close()
            else:
                future.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)

    # -- grants ----------------------------------------------------------

    def verify(self, token: str, gid: int) -> dict:
        from remoterf_federation_core.federation import FederationError, verify_eddsa_jwt

        with self._lock:
            lab = dict(self._lab)
        if not lab:
            raise PermissionError("this host has no lab grant key yet")
        try:
            claims = verify_eddsa_jwt(token, lab["key"], code="invalid_grant")
        except FederationError:
            raise PermissionError("invalid grant") from None
        try:
            header = json.loads(base64.urlsafe_b64decode(token.split(".", 1)[0] + "=="))
        except (AttributeError, ValueError, UnicodeDecodeError):
            raise PermissionError("invalid grant") from None
        iat = claims.get("iat")
        now = time.time()
        with self._lock:
            ended = self._ended.get(int(gid), float("-inf"))
            revoked = set(self._revoked)
        blocked_tags = claims.get("blocked_tags")
        if (
            header.get("typ") != "remoterf-host-grant"
            or type(claims.get("iss")) is not str
            or claims["iss"] != lab["deployment_id"]
            or type(claims.get("aud")) is not str
            or claims["aud"] != self.host_id
            or type(claims.get("gid")) is not int
            or claims["gid"] != int(gid)
            or type(claims.get("rid")) is not str
            or type(claims.get("jti")) is not str
            or not claims["jti"]
            or type(claims.get("exp")) is not int
            or claims["exp"] <= now
            or type(iat) not in (int, float)
            or isinstance(iat, bool)
            or iat <= ended
            or claims["jti"] in revoked
            or (
                "blocked_tags" in claims
                and (
                    not isinstance(blocked_tags, list)
                    or any(type(item) is not str or not item.strip() for item in blocked_tags)
                )
            )
        ):
            raise PermissionError("grant is not for this device now")
        return claims

    def refresh(self, gid: int, token: str) -> None:
        claims = self.verify(token, gid)
        from .device_manager import get_local_device_context
        tag = (get_local_device_context(gid) or {}).get("reservation_tag", "")
        with self._lock:
            previous = self._grants.get(int(gid))
            bound = previous.get("_reservation_tag", tag) if previous and previous["rid"] == claims["rid"] else tag
            claims["_reservation_tag"] = claims.get("reservation_tag", bound)
            prev_tags = previous.get("_blocked_tags", ()) if previous and previous["rid"] == claims["rid"] else ()
            if "blocked_tags" in claims:
                claims["_blocked_tags"] = tuple(item.strip() for item in claims["blocked_tags"])
            else:
                claims["_blocked_tags"] = prev_tags
            if "granted_tags" in claims:
                raw_granted = claims["granted_tags"]
                if isinstance(raw_granted, list) and all(
                    type(item) is str and item.strip() for item in raw_granted
                ):
                    claims["_granted_tags"] = clean_granted_tags(raw_granted)
                else:
                    claims["_granted_tags"] = ()
            else:
                claims["_granted_tags"] = ()
            if claims["iat"] <= self._ended.get(int(gid), float("-inf")) or claims["jti"] in self._revoked:
                raise PermissionError("grant is not for this device now")
            self._grants[int(gid)] = claims
            self._accepted_iat[int(gid)] = max(
                float(claims["iat"]), self._accepted_iat.get(int(gid), float("-inf")),
            )

    def _refusal(self, gid: int, rid: str, function_name: str) -> Optional[str]:
        parts = function_name.split(":", 2)
        if len(parts) != 3 or not all(parts) or parts[0] in ("IDL", "ACC"):
            return f"{function_name} is not available on the direct path"
        with self._lock:
            claims = self._grants.get(int(gid))
            if (
                claims is None
                or claims["rid"] != rid
                or claims["exp"] <= time.time()
                or claims["jti"] in self._revoked
                or not self._tag_matches(gid, claims)
            ):
                return GRANT_ENDED
        return None

    # -- paths -----------------------------------------------------------

    def offer(self, gid: int, ice: str, grant: str) -> dict:
        """direct_offer: answer the client's ICE offer for this device."""
        self.refresh(gid, grant)
        with self._lock:
            pin = {"server_name": self._lab["server_name"], "ca_pem": self._lab["ca_pem"]}
            rid = self._grants[int(gid)]["rid"]
        remote = json.loads(ice)
        future = asyncio.run_coroutine_threadsafe(self._offer(int(gid), rid, remote), self._get_loop())
        try:
            answer = future.result(OFFER_SECONDS)
        except TimeoutError:
            future.cancel()
            raise TimeoutError("direct offer timed out") from None
        return {**answer, **pin}

    def _record_end(self, gid: int, at: Optional[float]) -> None:
        fallback = self._accepted_iat.get(gid, float("-inf"))
        ended = fallback if at is None or not math.isfinite(float(at)) else float(at)
        self._ended[gid] = max(ended, self._ended.get(gid, float("-inf")))

    def end(self, gid: int, at: Optional[float] = None) -> None:
        """The reservation ended (or the lab revoked it): drop its grant and paths."""
        with self._lock:
            claims = self._grants.pop(int(gid), None)
            self._record_end(int(gid), at)
            if claims is not None:
                self._revoked.add(claims["jti"])
        self._close(lambda path: path.gid == int(gid))

    def revoke(self, gid: int, rid: str, at: Optional[float] = None) -> None:
        """Drop paths for one reservation without resetting the device."""
        with self._lock:
            self._record_end(int(gid), at)
            claims = self._grants.get(int(gid))
            if claims is not None and claims["rid"] == rid:
                self._grants.pop(int(gid), None)
                self._revoked.add(claims["jti"])
        self._close(lambda path: path.gid == int(gid) and path.rid == rid)

    def close_all(self) -> None:
        """The tunnel dropped: no lab, no grants."""
        with self._lock:
            for claims in self._grants.values():
                self._revoked.add(claims["jti"])
            self._grants.clear()
            self._lab.clear()
            self._relay_sessions.clear()
        self._close(lambda path: True)

    # -- relay -----------------------------------------------------------

    def start_relay(self) -> int:
        """Start the loopback TLS endpoint used by the SSH relay."""
        future = asyncio.run_coroutine_threadsafe(self._start_relay(), self._get_loop())
        return int(future.result(CONNECT_SECONDS))

    def stop_relay(self) -> None:
        if self._loop is None:
            return
        coroutine = self._stop_relay()
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        except Exception:
            coroutine.close()
            return
        future.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)

    def issue_relay_session(self, gid: int) -> str:
        """Make a one-use, short-lived relay secret for this device's grant."""
        with self._lock:
            now = self._clock()
            for token, entry in list(self._relay_sessions.items()):
                if entry[2] <= now:
                    self._relay_sessions.pop(token, None)
            claims = self._grants.get(int(gid))
            if (
                claims is None
                or claims["exp"] <= now
                or claims["jti"] in self._revoked
            ):
                raise PermissionError(GRANT_ENDED)
            session = secrets.token_urlsafe(24)
            self._relay_sessions[session] = (int(gid), claims["rid"], now + RELAY_SESSION_SECONDS)
            return session

    async def _start_relay(self) -> int:
        if self._relay_server is not None:
            if self._relay_cert_changed():
                await self._refresh_relay_context()
            return int(self._relay_port)
        if not self.cert_path.exists() or not self.key_path.exists():
            raise RuntimeError("the host TLS certificate is not configured")
        await self._listen_relay(0)
        return int(self._relay_port)

    def _relay_cert_changed(self) -> bool:
        try:
            return self._relay_cert_mtime_ns != self.cert_path.stat().st_mtime_ns
        except OSError:
            return False

    async def _listen_relay(self, port: int) -> None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(self.cert_path, self.key_path)
        context.set_alpn_protocols(["remoterf-direct/1"])
        self._relay_server = await asyncio.start_server(
            self._relay_connection, "127.0.0.1", port, ssl=context,
        )
        self._relay_port = int(self._relay_server.sockets[0].getsockname()[1])
        self._relay_cert_mtime_ns = self.cert_path.stat().st_mtime_ns

    async def _refresh_relay_context(self) -> None:
        if self._relay_server is None or not self._relay_cert_changed():
            return
        port = int(self._relay_port)
        self._relay_server.close()
        await self._relay_server.wait_closed()
        self._relay_server = None
        await self._listen_relay(port)

    async def _stop_relay(self) -> None:
        server, self._relay_server = self._relay_server, None
        self._relay_port = None
        if server is not None:
            server.close()
            await server.wait_closed()

    async def _relay_connection(self, reader, writer) -> None:
        path = None
        unauthenticated = False
        if self._relay_unauthenticated >= MAX_UNAUTHENTICATED_RELAY_CONNECTIONS:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()
            return
        self._relay_unauthenticated += 1
        unauthenticated = True
        try:
            hello = json.loads((await asyncio.wait_for(
                self._read_frame(reader, MAX_RELAY_HELLO_BYTES), self._relay_hello_seconds,
            )).decode())
            if not isinstance(hello, dict) or not isinstance(hello.get("session"), str):
                raise ValueError("invalid relay session")
            with self._lock:
                session = self._relay_sessions.pop(hello["session"], None)
            if session is None or session[2] <= self._clock() or not self._grant_is_current(session[0], session[1]):
                raise ValueError("invalid relay session")
            self._relay_unauthenticated -= 1
            unauthenticated = False
            path = _RelayPath(self, session[0], session[1], writer)
            self._paths.setdefault(path.gid, []).append(path)
            writer.write(self._frame(json.dumps({"ok": True}).encode()))
            await writer.drain()
            while True:
                raw = await asyncio.wait_for(
                    self._read_frame(reader, MAX_REQUEST_BYTES), self._relay_idle_seconds,
                )
                request = grpc_pb2.GenericRPCRequest.FromString(raw)
                results, drop = await self._serve_call(path.gid, path.rid, request)
                writer.write(self._frame(grpc_pb2.GenericRPCResponse(results=results).SerializeToString()))
                await writer.drain()
                if drop:
                    break
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.TimeoutError):
            pass
        except Exception as exc:  # invalid hello has a small, useful response; bad RPC framing closes
            if path is None:
                with contextlib.suppress(Exception):
                    writer.write(self._frame(json.dumps({"a": str(exc)}).encode()))
                    await writer.drain()
        finally:
            if unauthenticated:
                self._relay_unauthenticated -= 1
            if path is not None:
                await path.close()
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    @staticmethod
    def _frame(payload: bytes) -> bytes:
        return len(payload).to_bytes(4, "big") + payload

    @staticmethod
    async def _read_frame(reader, limit: int) -> bytes:
        size = int.from_bytes(await reader.readexactly(4), "big")
        if size > limit:
            raise ValueError("direct request frame is too large")
        return await reader.readexactly(size)

    def _close(self, which) -> None:
        if self._loop is None:
            return

        async def close() -> None:
            for paths in list(self._paths.values()):
                for path in [p for p in paths if which(p)]:
                    await path.close()

        coroutine = close()
        try:
            future = asyncio.run_coroutine_threadsafe(coroutine, self._loop)
        except Exception:
            coroutine.close()
            return
        future.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)

    def _get_loop(self) -> asyncio.AbstractEventLoop:
        from remoterf_device_core import direct as core

        with self._lock:
            if self._loop is None:
                self._loop = asyncio.new_event_loop()
                core.quiet_aioice_errors(self._loop)
                threading.Thread(target=self._loop.run_forever, name="hostrf-direct", daemon=True).start()
            return self._loop

    @staticmethod
    def _tag_matches(gid: int, claims: dict) -> bool:
        from .device_manager import get_local_device_context
        current = (get_local_device_context(gid) or {}).get("reservation_tag", "")
        return claims.get("_reservation_tag", current) == current

    def _grant_is_current(self, gid: int, rid: str) -> bool:
        with self._lock:
            claims = self._grants.get(gid)
            return bool(
                claims is not None
                and claims["rid"] == rid
                and claims["exp"] > time.time()
                and claims["jti"] not in self._revoked
                and self._tag_matches(gid, claims)
            )

    def _require_current_grant(self, gid: int, rid: str) -> None:
        if not self._grant_is_current(gid, rid):
            raise PermissionError(GRANT_ENDED)

    async def _serve_call(self, gid: int, rid: str, request) -> tuple[dict, bool]:
        from .device_manager import get_local_device_context
        epoch = (get_local_device_context(gid) or {}).get("epoch")
        refused = self._refusal(gid, rid, request.function_name)
        drop = refused == GRANT_ENDED
        if refused is not None:
            return {"a": map_arg(refused)}, drop
        lock = self._call_locks.setdefault(gid, asyncio.Lock())
        async with lock:
            refused = self._refusal(gid, rid, request.function_name)
            if refused is None:
                with self._lock:
                    claims = self._grants.get(gid)
                    if claims is not None and claims["rid"] != rid:
                        refused = GRANT_ENDED
                    elif claims is None and (gid in self._ended or self._revoked):
                        refused = GRANT_ENDED
                    else:
                        tag = claims.get("_reservation_tag") if claims else None
                        blocked_tags = claims.get("_blocked_tags", ()) if claims else ()
                        granted_tags = claims.get("_granted_tags", ()) if claims else ()
            if refused is None:
                try:
                    from ..common.grpc import grpc_pb2
                    tagged = grpc_pb2.GenericRPCRequest()
                    tagged.CopyFrom(request)
                    tagged.args.pop("__rrf_reservation_tag", None)
                    tagged.args.pop("__rrf_blocked_tags", None)
                    tagged.args.pop("__rrf_granted_tags", None)
                    tagged.args.pop("__rrf_master_bypass", None)
                    if tag is not None:
                        tagged.args["__rrf_reservation_tag"].CopyFrom(map_arg(tag))
                    if blocked_tags:
                        tagged.args["__rrf_blocked_tags"].CopyFrom(map_arg(json.dumps(list(blocked_tags))))
                    tagged.args["__rrf_granted_tags"].CopyFrom(map_arg(json.dumps(list(granted_tags))))
                    call = partial(self.run_call, gid, tagged, expected_epoch=epoch)
                    results = await asyncio.get_running_loop().run_in_executor(None, call)
                except Exception as exc:  # device exceptions are normal RPC results
                    results = {"a": map_arg(str(exc))}
                refused = self._refusal(gid, rid, request.function_name)
            if refused is not None:
                return {"a": map_arg(refused)}, refused == GRANT_ENDED
            return results, False

    async def _offer(self, gid: int, rid: str, remote: dict) -> dict:
        from aioice import Candidate

        from remoterf_device_core import direct as core

        self._require_current_grant(gid, rid)
        paths = self._paths.setdefault(gid, [])
        ice = None
        try:
            for old in paths[: max(0, len(paths) - MAX_PATHS_PER_DEVICE + 1)]:
                await old.close()
                self._require_current_grant(gid, rid)
            ice = core.Ice(ice_controlling=False, stun_server=core.stun_server(core.default_route_address()))
            await ice.gather_candidates()
            self._require_current_grant(gid, rid)
            ice.remote_username = str(remote["ufrag"])
            ice.remote_password = str(remote["pwd"])
            for sdp in remote["candidates"]:
                await ice.add_remote_candidate(Candidate.from_sdp(str(sdp)))
                self._require_current_grant(gid, rid)
            await ice.add_remote_candidate(None)
            self._require_current_grant(gid, rid)
        except Exception:
            if ice is not None:
                await core.close_ice(ice)
            raise
        path = _HostPath(self, gid, rid, ice)
        paths.append(path)
        path.task = asyncio.ensure_future(path.run())
        return {
            "ufrag": ice.local_username,
            "pwd": ice.local_password,
            "candidates": [candidate.to_sdp() for candidate in ice.local_candidates],
        }

    def _configuration(self):
        from aioquic.quic.configuration import QuicConfiguration

        from remoterf_device_core import direct as core

        configuration = QuicConfiguration(is_client=False, alpn_protocols=[core.ALPN], idle_timeout=IDLE_SECONDS)
        configuration.load_cert_chain(self.cert_path, self.key_path)
        return configuration


class _HostPath:
    """One punched pair and its QUIC connection, for one device."""

    def __init__(self, owner: DirectHost, gid: int, rid: str, ice):
        self.owner, self.gid, self.rid, self.ice = owner, gid, rid, ice
        self.peer = None
        self.task: Optional[asyncio.Task] = None
        self.transport = None
        self.streams: set = set()
        self.closed = False

    async def run(self) -> None:
        from remoterf_device_core import direct as core

        protocol = None
        try:
            await asyncio.wait_for(self.ice.connect(), CONNECT_SECONDS)
            self.peer = core.peer_address(self.ice)
            protocol = await asyncio.wait_for(self._accept(), CONNECT_SECONDS)
            pump = asyncio.ensure_future(self._pump(protocol))
            closed = asyncio.ensure_future(protocol.wait_closed())
            try:
                await asyncio.wait_for(protocol.wait_connected(), CONNECT_SECONDS)
                await asyncio.wait({pump, closed}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                await core.cancel_tasks((pump, closed))
        except Exception:  # noqa: BLE001 - a failed punch is expected on some networks; the client keeps the relay
            pass
        finally:
            if protocol is not None:
                protocol.close()
                await asyncio.sleep(0)
            if self.transport is not None:
                self.transport.close()
            await self.close()

    async def _accept(self):
        from aioquic.buffer import Buffer
        from aioquic.quic.connection import QuicConnection
        from aioquic.quic.packet import QuicPacketType, pull_quic_header

        from remoterf_device_core import direct as core

        transport = self.transport = core.IceTransport(self.ice)
        while True:
            data, _ = await self.ice.recvfrom()
            try:
                header = pull_quic_header(Buffer(data=data), host_cid_length=8)
            except ValueError:
                continue
            if header.packet_type != QuicPacketType.INITIAL:
                continue
            quic = QuicConnection(
                configuration=self.owner._configuration(),
                original_destination_connection_id=header.destination_cid,
            )
            protocol = core.Protocol(quic, stream_handler=self._stream)
            protocol.connection_made(transport)
            protocol.datagram_received(data, self.peer)
            return protocol

    async def _pump(self, protocol) -> None:
        with contextlib.suppress(ConnectionError):
            while True:
                data, _ = await self.ice.recvfrom()
                protocol.datagram_received(data, self.peer)

    def _stream(self, reader, writer) -> None:
        serve = self._serve if len(self.streams) < MAX_STREAMS_PER_PATH else self._busy
        task = asyncio.ensure_future(serve(reader, writer))
        self.streams.add(task)
        task.add_done_callback(self.streams.discard)

    async def _busy(self, reader, writer) -> None:
        from remoterf_device_core import direct as core

        writer.write(core.frame(grpc_pb2.GenericRPCResponse(results={"a": map_arg("busy")}).SerializeToString()))
        writer.write_eof()
        writer.close()

    async def _serve(self, reader, writer) -> None:
        from remoterf_device_core import direct as core

        drop = False
        try:
            try:
                size = int.from_bytes(await reader.readexactly(4), "big")
                if size > MAX_REQUEST_BYTES:
                    raise ValueError("direct request frame is too large")
                request = grpc_pb2.GenericRPCRequest.FromString(await reader.readexactly(size))
            except asyncio.IncompleteReadError:
                return
            results, drop = await self.owner._serve_call(self.gid, self.rid, request)
            writer.write(core.frame(grpc_pb2.GenericRPCResponse(results=results).SerializeToString()))
            writer.write_eof()
        except Exception:  # noqa: BLE001 - not our framing: answer nothing more on this path
            drop = True
        finally:
            writer.close()
        if drop:
            await self.close()

    async def close(self) -> None:
        from remoterf_device_core import direct as core

        if self.closed:
            return
        self.closed = True
        paths = self.owner._paths.get(self.gid, [])
        if self in paths:
            paths.remove(self)
        task, current = self.task, asyncio.current_task()
        if task is not None and task is not current:
            task.cancel()
            await asyncio.wait({task})
        await core.cancel_tasks(list(self.streams))
        await core.close_ice(self.ice)


class _RelayPath:
    """A TCP relay connection, closed by the same grant cleanup as QUIC paths."""

    def __init__(self, owner: DirectHost, gid: int, rid: str, writer) -> None:
        self.owner, self.gid, self.rid, self.writer = owner, gid, rid, writer
        self.closed = False

    async def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        paths = self.owner._paths.get(self.gid, [])
        if self in paths:
            paths.remove(self)
        self.writer.close()
