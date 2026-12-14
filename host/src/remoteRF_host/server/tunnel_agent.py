#!/usr/bin/env python3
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

# tunnel_agent.py
#
# Host-side agent:
#   Reads host config from:
#     ~/.config/remoterf/host/net.env        (REMOTERF_ADDR, REMOTERF_CA_CERT, optional mTLS)
#     ~/.config/remoterf/host/host.env       (HOST_ID, HOST_TOKEN, optional HOST_MASTER_TOKEN)
#     ~/.config/remoterf/host/devices.yml    (or devices.yaml)
#
# Connects to main server via HostTunnel bidi stream, announces devices, executes RPC locally.
#
# Canonical identity:
#   - gid is the ONLY global device identity.
#   - We announce DeviceInfo.device_id = "<gid>" (decimal string)
#   - We also set DeviceInfo.local_id = gid
#
# NO log levels / env config:
#   INFO/WARN/ERROR always print to stderr.

from __future__ import annotations

import os
import re
import hashlib
import json
import math
import signal
import time
import queue
import grpc
import random
import shutil
import subprocess
import threading
import traceback
import contextlib
import urllib.request

from pathlib import Path
from dataclasses import dataclass
from typing import Dict, Any, Optional, Iterable, List, Tuple, NoReturn

from remoterf_device_core.idl.tags import (
    BLOCK_ALL_TAG,
    HOST_FUNCTION_TAGS_CAPABILITY,
    clean_granted_tags,
)

from ..common.utils import device_name_key, get_devices_config_path, get_host_config_dir
from ..common.utils.host_logging import error, exception, info, status, warn
from ..common.grpc import grpc_host_pb2 as host_pb2
from ..common.grpc import grpc_host_pb2_grpc as host_pb2_grpc
from ..config.cert_fetcher import normalize_sha256, pin_ca, set_env_key

BANNER_CREDIT = "Created by the Wireless Lab at UCLA"
_RELAY_PUBLIC_KEY = re.compile(r"ssh-ed25519 [A-Za-z0-9+/]+={0,3}")
GLOBAL_DOMAIN = "global.remoterf.net"
_DEPLOYMENT_NAME = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
ROUTE_REFRESH_SECONDS = 300.0


def _deployment_from_name(name: str) -> str:
    """'ucla.global.remoterf.net' or 'host1--ucla.global.remoterf.net' -> 'ucla'; '' otherwise."""
    suffix = "." + GLOBAL_DOMAIN
    name = (name or "").strip().lower()
    if not name.endswith(suffix):
        return ""
    label = name[: -len(suffix)].rsplit("--", 1)[-1]
    return label if _DEPLOYMENT_NAME.fullmatch(label) else ""


def _fetch_routes(deployment: str, timeout: float = 5.0) -> List[Tuple[str, int]]:
    """The lab's advertised gRPC routes (LAN first, then relay), from its public discovery on Global.

    A route only decides where to dial: the lab's TLS is still checked against the pinned CA."""
    url = f"https://{deployment}.{GLOBAL_DOMAIN}/.well-known/remoterf-deployment"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        doc = json.loads(resp.read(256 * 1024))
    routes: List[Tuple[str, int]] = []
    for route in doc.get("routes", []) if isinstance(doc, dict) else []:
        if not isinstance(route, dict):
            continue
        host, port = route.get("host"), route.get("port")
        if isinstance(host, str) and re.fullmatch(r"[A-Za-z0-9.:-]{1,253}", host) \
                and type(port) is int and 0 < port < 65536:
            routes.append((host, port))
    return routes


# -------------------------
# Fatal config helpers
# -------------------------

def _die_config(net_env: Path, msg: str, *, code: int = 2) -> NoReturn:
    error(f"Config error: {msg}", component="hostrf.tunnel_agent")
    error(f"Config file: {net_env}", component="hostrf.tunnel_agent")
    error("Fix:", component="hostrf.tunnel_agent")
    error("  hostrf --config --addr <host:port>", component="hostrf.tunnel_agent")
    error("  hostrf --config --show", component="hostrf.tunnel_agent")
    raise SystemExit(code)


def _die_host_config(host_env: Path, msg: str, *, code: int = 2) -> NoReturn:
    error(f"Host config error: {msg}", component="hostrf.tunnel_agent")
    error(f"Config file: {host_env}", component="hostrf.tunnel_agent")
    error("Fix:", component="hostrf.tunnel_agent")
    error(f"  Edit {host_env} and set a unique HOST_ID, e.g.", component="hostrf.tunnel_agent")
    error("    HOST_ID=my-host-1", component="hostrf.tunnel_agent")
    error("    HOST_TOKEN=my-host-token", component="hostrf.tunnel_agent")
    error("  Ensure only one agent uses a given HOST_ID at a time.", component="hostrf.tunnel_agent")
    raise SystemExit(code)


def _die_devices_config(dev_yaml: Path, msg: str, *, code: int = 2) -> NoReturn:
    error(f"Devices config error: {msg}", component="hostrf.tunnel_agent")
    error(f"Config file: {dev_yaml}", component="hostrf.tunnel_agent")
    error("Fix:", component="hostrf.tunnel_agent")
    error("  Ensure devices.yml/devices.yaml contains a top-level 'devices:' list.", component="hostrf.tunnel_agent")
    error("  Ensure each device_id (gid) is unique across ALL hosts.", component="hostrf.tunnel_agent")
    error("  Example:", component="hostrf.tunnel_agent")
    error("    devices:", component="hostrf.tunnel_agent")
    error("      - device_id: 10", component="hostrf.tunnel_agent")
    error("        device_type: adalm_pluto", component="hostrf.tunnel_agent")
    error("        name: pluto-10", component="hostrf.tunnel_agent")
    error("        init:", component="hostrf.tunnel_agent")
    error("          serial: 104473b...", component="hostrf.tunnel_agent")
    raise SystemExit(code)


# -------------------------
# Generic Argument message import
# -------------------------

try:
    generic_pb2 = host_pb2.grpc__pb2
except Exception:
    from ..common.grpc import grpc_pb2 as generic_pb2


# -------------------------
# Project imports (host-side)
# -------------------------

from .rpc_manager import rpc_manager  # type: ignore

try:
    from . import device_manager as _device_manager  # type: ignore
    from .device_manager import (  # type: ignore
        end_reservation,
        get_configured_devices,
        get_device,
        get_device_schema,
        prepare_reservation,
        reload_devices,
    )
except Exception:
    _device_manager = None
    end_reservation = None
    get_configured_devices = None
    get_device = None
    get_device_schema = None
    prepare_reservation = None
    reload_devices = None


# -------------------------
# Misc helpers
# -------------------------

def _now_ms() -> int:
    return int(time.time() * 1000)


def _device_count_label(count: int) -> str:
    return f"{count} device" if count == 1 else f"{count} devices"


def _single_line(text: str, *, max_len: int = 120) -> str:
    flat = " ".join(str(text or "").split())
    if len(flat) <= max_len:
        return flat
    return flat[: max_len - 3] + "..."


def _grpc_reason(code: Optional[grpc.StatusCode], details: str) -> str:
    name = getattr(code, "name", None) or str(code or "UNKNOWN")
    detail = _single_line(details)
    if detail:
        return f"{name}: {detail}"
    return name


class RelaySupervisor:
    """Keeps the host's reverse SSH forwarding process alive."""

    def __init__(self, direct, cfg_dir: Path, command_runner=None) -> None:
        self.direct = direct
        self.key_path = cfg_dir / "relay_ed25519"
        self.known_hosts_path = cfg_dir / "relay_known_hosts"
        self.command_runner = command_runner or self._run_command
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._process = None
        self._thread = None
        self._info = None

    @staticmethod
    def _run_command(argv):
        return subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def start(self, payload: dict) -> None:
        fields = ("tunnel_host", "tunnel_port", "tunnel_user", "host_key", "port", "server_name", "endpoint")
        if not all(isinstance(payload.get(name), (str, int)) and str(payload[name]) for name in fields):
            raise ValueError("relay_info is missing tunnel details")
        info = {name: str(payload[name]) for name in fields}
        if any("\n" in value or "\r" in value for value in info.values()):
            raise ValueError("relay_info contains a newline")
        with self._lock:
            if info == self._info:
                return
        self.stop(close_listener=False)
        self.known_hosts_path.parent.mkdir(parents=True, exist_ok=True)
        self.known_hosts_path.write_text(
            f"[{info['tunnel_host']}]:{info['tunnel_port']} {info['host_key']}\n"
        )
        os.chmod(self.known_hosts_path, 0o600)
        listener_port = self.direct.start_relay()
        with self._lock:
            self._info = info
            self._listener_port = listener_port
            self._stop = threading.Event()
            self._thread = threading.Thread(
                target=self._supervise, args=(self._stop,), name="hostrf-relay", daemon=True,
            )
            self._thread.start()

    def is_up(self) -> bool:
        with self._lock:
            process = self._process
            return process is not None and process.poll() is None

    def stop(self, *, close_listener: bool = True) -> None:
        with self._lock:
            self._stop.set()
            process = self._process
            self._process = None
            self._info = None
        if process is not None and process.poll() is None:
            with contextlib.suppress(Exception):
                process.terminate()
        if close_listener:
            self.direct.stop_relay()

    def _argv(self) -> list[str]:
        with self._lock:
            info = dict(self._info or {})
            listener_port = self._listener_port
        return [
            "ssh", "-NT", "-o", "StrictHostKeyChecking=yes", "-o", f"UserKnownHostsFile={self.known_hosts_path}",
            "-o", "IdentitiesOnly=yes", "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=30",
            "-o", "ServerAliveCountMax=3", "-i", str(self.key_path), "-p", info["tunnel_port"], "-R",
            f"127.0.0.1:{info['port']}:127.0.0.1:{listener_port}", f"{info['tunnel_user']}@{info['tunnel_host']}",
        ]

    def _supervise(self, stop: threading.Event) -> None:
        delay = 5
        while not stop.is_set():
            process = None
            try:
                process = self.command_runner(self._argv())
                with self._lock:
                    if stop.is_set():
                        with contextlib.suppress(Exception):
                            process.terminate()
                        return
                    self._process = process
                process.wait()
            except Exception:
                warn("Relay SSH process failed to start.", component="hostrf.tunnel_agent")
            finally:
                with self._lock:
                    if process is not None and self._process is process:
                        self._process = None
            if stop.wait(delay):
                return
            delay = min(delay * 2, 300)


# -------------------------
# Host config paths
# -------------------------

def _cfg_dir() -> Path:
    return get_host_config_dir()


def _net_env_path() -> Path:
    return _cfg_dir() / "net.env"


def _host_env_path() -> Path:
    return _cfg_dir() / "host.env"


def _devices_yaml_path() -> Path:
    return get_devices_config_path(create=True)


def _resolve_path(base_env_path: Path, p: str) -> str:
    if not p:
        return ""
    pp = Path(p).expanduser()
    if pp.is_absolute():
        return str(pp)
    return str((base_env_path.parent / pp).resolve())


# -------------------------
# .env parsing (for net.env / host.env only)
# -------------------------

_ENV_LINE = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def _strip_quotes(v: str) -> str:
    v = v.strip()
    if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
        return v[1:-1]
    return v


def load_env_file(path: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    if not path or not os.path.exists(path):
        return out
    with open(path, "r", encoding="utf-8") as f:
        for raw in f.read().splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            m = _ENV_LINE.match(line)
            if not m:
                continue
            k = m.group(1).strip()
            v = _strip_quotes(m.group(2))
            out[k] = v
    return out


# -------------------------
# Argument helpers
# -------------------------

def _argument_bool(x: bool) -> Any:
    a = generic_pb2.Argument()
    a.bool_value = bool(x)
    return a


def _argument_string(s: str) -> Any:
    a = generic_pb2.Argument()
    a.string_value = str(s)
    return a


def _coerce_argument(v: Any) -> Any:
    if v is None:
        return _argument_string("None")

    if isinstance(v, generic_pb2.Argument):
        return v

    if hasattr(v, "SerializeToString"):
        try:
            a = generic_pb2.Argument()
            a.ParseFromString(v.SerializeToString())
            return a
        except Exception:
            pass

    if isinstance(v, bool):
        return _argument_bool(v)
    if isinstance(v, int):
        a = generic_pb2.Argument()
        a.int64_value = int(v)
        return a
    if isinstance(v, float):
        a = generic_pb2.Argument()
        a.float_value = float(v)
        if math.isfinite(v) and a.float_value != v:
            a.json_value = json.dumps(v, separators=(",", ":"))
        return a

    return _argument_string(str(v))


def _coerce_argument_map(m: Any) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    if m is None:
        return out
    try:
        for k in m:
            out[str(k)] = _coerce_argument(m[k])
    except Exception:
        for k, v in dict(m).items():
            out[str(k)] = _coerce_argument(v)
    return out


# -------------------------
# Agent config + agent
# -------------------------

@dataclass
class AgentConfig:
    server_host: str
    server_port: int

    net_env_path: str
    host_env_path: str
    devices_yaml_path: str

    ca_pem_path: Optional[str] = None
    ca_sha256: str = ""
    client_cert_pem_path: Optional[str] = None
    client_key_pem_path: Optional[str] = None

    heartbeat_interval_sec: float = 10.0
    reconnect_min_delay_sec: float = 1.0
    reconnect_max_delay_sec: float = 30.0
    outbound_max: int = 2048

    version: str = "host-agent/0.2"


class HostTunnelAgent:
    def __init__(self, cfg: AgentConfig, *, relay_command_runner=None) -> None:
        self.cfg = cfg
        self._stop = threading.Event()
        self._out_q: "queue.Queue[Optional[host_pb2.HostFrame]]" = queue.Queue(maxsize=cfg.outbound_max)

        self._cancel_flags: Dict[str, threading.Event] = {}
        self._cancel_lock = threading.Lock()

        self._host_id: str = ""
        self._master_token: str = "Master"

        self._devices: Dict[int, Dict[str, str]] = {}

        self._host_token: str = ""
        self._direct_host = None
        self._relay_supervisor = None
        self._relay_public_key = ""
        self._relay_command_runner = relay_command_runner
        self._rpc_threads_lock = threading.Lock()
        self._rpc_threads: set[threading.Thread] = set()

    def stop(self) -> None:
        info("Stop requested.")
        self._stop.set()
        relay = getattr(self, "_relay_supervisor", None)
        if relay is not None:
            relay.stop()
        direct = getattr(self, "_direct_host", None)
        if direct is not None:
            try:
                direct.close_all()
            except Exception:
                exception("Direct path shutdown failed.", component="hostrf.tunnel_agent")
        try:
            self._out_q.put_nowait(None)
        except Exception:
            exception("Failed to enqueue stop sentinel.", component="hostrf.tunnel_agent")

    def drain(self, *, grace_sec: float = 1.0) -> None:
        """Wait up to ``grace_sec`` for in-flight tunneled RPC threads to finish."""
        lock = getattr(self, "_rpc_threads_lock", None)
        threads = getattr(self, "_rpc_threads", None)
        if lock is None or threads is None:
            return
        deadline = time.monotonic() + max(0.0, float(grace_sec))
        current = threading.current_thread()
        while True:
            with lock:
                pending = [t for t in threads if t.is_alive() and t is not current]
            if not pending:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0.0:
                return
            pending[0].join(timeout=min(0.05, remaining))

    def _enqueue(self, frame: host_pb2.HostFrame, *, timeout: float = 2.0) -> bool:
        try:
            which = frame.WhichOneof("msg")
            self._out_q.put(frame, timeout=timeout)
            info(f"Enqueued outbound frame type={which}", component="hostrf.tunnel_agent")
            return True
        except queue.Full:
            which = frame.WhichOneof("msg")
            warn(
                f"Outbound queue full (max={self.cfg.outbound_max}). Dropping frame type={which}",
                component="hostrf.tunnel_agent",
            )
            return False
        except Exception:
            exception("Outbound enqueue failed.", component="hostrf.tunnel_agent")
            return False

    # -------------------------
    # Reconnect hygiene
    # -------------------------

    def _drain_outbound_queue(self) -> None:
        drained = 0
        while True:
            try:
                x = self._out_q.get_nowait()
                if x is None:
                    continue
                drained += 1
            except queue.Empty:
                break
            except Exception:
                exception("Failed draining outbound queue.", component="hostrf.tunnel_agent")
                break
        if drained:
            warn(
                f"Drained {drained} stale outbound frame(s) before starting a new stream.",
                component="hostrf.tunnel_agent",
            )

    def _register_cancel(self, req_id: str) -> threading.Event:
        ev = threading.Event()
        with self._cancel_lock:
            self._cancel_flags[req_id] = ev
        return ev

    def _consume_cancel(self, req_id: str) -> None:
        with self._cancel_lock:
            self._cancel_flags.pop(req_id, None)

    def _set_cancel(self, req_id: str) -> None:
        with self._cancel_lock:
            ev = self._cancel_flags.get(req_id)
        if ev is not None:
            ev.set()

    def _schema_for_gid(self, gid: int):
        if not callable(get_device_schema):
            return None
        try:
            return get_device_schema(gid)  # type: ignore[misc]
        except Exception:
            exception(f"get_device_schema({gid}) failed.", component="hostrf.tunnel_agent")
            return None

    # -------- inventory --------

    def _reload_from_env(self) -> None:
        host_env = load_env_file(self.cfg.host_env_path)

        host_id = host_env.get("HOST_ID", "").strip() or os.getenv("HOST_ID", "").strip()
        if not host_id:
            _die_host_config(Path(self.cfg.host_env_path), "HOST_ID is not set (server requires a stable, explicit host id).")
        self._host_id = host_id

        tok = host_env.get("HOST_TOKEN", "").strip() or os.getenv("HOST_TOKEN", "").strip()
        if not tok:
            _die_host_config(Path(self.cfg.host_env_path), "HOST_TOKEN is not set.")
        self._host_token = tok

        if self._direct_host is None:
            try:
                from .direct_host import DirectHost, available as direct_available

                if (
                    direct_available()
                    and hasattr(host_pb2, "Control")
                    and "capabilities" in host_pb2.HostHello.DESCRIPTOR.fields_by_name
                ):
                    self._direct_host = DirectHost(
                        host_id=self._host_id,
                        key_path=_cfg_dir() / "direct.key",
                        run_call=self._run_direct_call,
                    )
            except Exception:
                exception("Direct path setup failed; continuing without it.", component="hostrf.tunnel_agent")

        self._setup_relay()

        mt = (
            host_env.get("HOST_MASTER_TOKEN", "").strip()
            or host_env.get("MASTER_TOKEN", "").strip()
            or os.getenv("HOST_MASTER_TOKEN", "").strip()
            or os.getenv("MASTER_TOKEN", "").strip()
        )
        token_state = "default"
        if mt:
            self._master_token = mt
            token_state = "set"

        try:
            if (
                _device_manager is not None
                and not getattr(_device_manager, "_integrations_initialized", False)
                and _device_manager._has_integration_state()
            ):
                _device_manager.initialize_integrations()
            if callable(reload_devices):
                reload_devices()  # type: ignore[misc]
            if callable(get_configured_devices):
                self._devices = dict(get_configured_devices())  # type: ignore[misc]
            else:
                self._devices = {}
        except Exception as e:
            _die_devices_config(Path(self.cfg.devices_yaml_path), f"Failed to load schema-backed inventory: {e}")

        if not self._devices:
            info(
                f"No devices found in {self.cfg.devices_yaml_path}; announcing zero devices.",
                component="hostrf.tunnel_agent",
            )

        info(
            f"Inventory reloaded: host_id={self._host_id} devices={len(self._devices)} "
            f"master_token={token_state} host_env={self.cfg.host_env_path} devices_yaml={self.cfg.devices_yaml_path}",
            component="hostrf.tunnel_agent",
        )

    def _setup_relay(self) -> None:
        direct = getattr(self, "_direct_host", None)
        fields = host_pb2.HostHello.DESCRIPTOR.fields_by_name
        if os.getenv("HOSTRF_RELAY") == "0":
            relay = getattr(self, "_relay_supervisor", None)
            if relay is not None:
                relay.stop()
            self._relay_public_key = ""
            self._relay_supervisor = None
            return
        if (
            direct is None
            or "relay_ssh_public_key" not in fields
            or shutil.which("ssh") is None
            or shutil.which("ssh-keygen") is None
        ):
            return
        key_path = _cfg_dir() / "relay_ed25519"
        try:
            key_path.parent.mkdir(parents=True, exist_ok=True)
            public_path = key_path.with_name(key_path.name + ".pub")
            if not key_path.exists():
                subprocess.run(
                    ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key_path)],
                    check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                )
            os.chmod(key_path, 0o600)
            if public_path.exists():
                public_key = public_path.read_text().strip()
            else:
                public_key = subprocess.check_output(
                    ["ssh-keygen", "-y", "-f", str(key_path)], text=True,
                ).strip()
            parts = public_key.split()
            public_key = " ".join(parts[:2])
            if re.fullmatch(_RELAY_PUBLIC_KEY, public_key) is None:
                raise ValueError("relay key is not an ssh-ed25519 public key")
            self._relay_public_key = public_key
            if getattr(self, "_relay_supervisor", None) is None:
                self._relay_supervisor = RelaySupervisor(
                    direct, key_path.parent, getattr(self, "_relay_command_runner", None),
                )
        except Exception:
            self._relay_public_key = ""
            self._relay_supervisor = None
            exception("Relay setup failed; continuing without it.", component="hostrf.tunnel_agent")

    # -------- frames --------

    def _hello_frame(self) -> host_pb2.HostFrame:
        hello = host_pb2.HostHello(host_id=self._host_id, version=self.cfg.version)

        if hasattr(hello, "host_token"):
            hello.host_token = self._host_token

        if hasattr(hello, "capabilities"):
            hello.capabilities.append("reservation_tag")
            hello.capabilities.append("active_frequencies")
            hello.capabilities.append(HOST_FUNCTION_TAGS_CAPABILITY)

        direct = getattr(self, "_direct_host", None)
        if direct is not None and hasattr(hello, "capabilities") and hasattr(hello, "tls_public_key"):
            try:
                hello.capabilities.append("direct")
                hello.tls_public_key = direct.public_key_pem()
            except Exception:
                exception("Direct path identity failed; not advertising it.", component="hostrf.tunnel_agent")

        if (
            getattr(self, "_relay_public_key", "")
            and hasattr(hello, "relay_ssh_public_key")
            and hasattr(hello, "capabilities")
        ):
            hello.capabilities.append("relay")
            hello.relay_ssh_public_key = self._relay_public_key

        return host_pb2.HostFrame(hello=hello)

    def _heartbeat_frame(self) -> host_pb2.HostFrame:
        return host_pb2.HostFrame(
            heartbeat=host_pb2.Heartbeat(unix_ms=_now_ms())
        )

    def _device_announce_frame(self) -> host_pb2.HostFrame:
        infos: List[host_pb2.DeviceInfo] = []
        for gid in sorted(self._devices.keys()):
            d = self._devices[gid]
            label = (str(d.get("label", "")).strip() or f"Device {gid}")
            dtype = str(d.get("kind") or d.get("type") or "").lower()

            schema = self._schema_for_gid(gid)
            if schema is not None and hasattr(schema, "list_exposed"):
                exposed = schema.list_exposed()
                n_ops = (
                    len(exposed.get("getters", []))
                    + len(exposed.get("setters", []))
                    + len(exposed.get("calls", []))
                )
                info(
                    f"Device gid={gid} type={dtype!r}: "
                    f"schema exposes {n_ops} operation(s).",
                    component="hostrf.tunnel_agent",
                )

            infos.append(
                host_pb2.DeviceInfo(
                    local_id=int(gid),
                    label=str(label),
                    device_id=str(int(gid)),
                    serial=str(d.get("serial", "")),
                    kind=str(d.get("kind", "")),
                    # Server 1.2.0 resolves <handle>@lab from this; newer Servers key the label themselves.
                    handle=device_name_key(label),
                )
            )

        info(f"Prepared DeviceAnnounce with {len(infos)} device(s).", component="hostrf.tunnel_agent")
        return host_pb2.HostFrame(
            device_announce=host_pb2.DeviceAnnounce(
                devices=infos,
                unix_ms=_now_ms(),
                full_snapshot=True,
            )
        )

    # -------- meta --------

    def _new_meta_message(self):
        for name in ("HostMeta", "Meta", "MetaPayload"):
            cls = getattr(host_pb2, name, None)
            if cls is not None:
                try:
                    return cls()
                except Exception:
                    continue
        return None

    def _collect_meta(self, req: host_pb2.MetaRequest):
        meta = self._new_meta_message()
        if meta is None:
            warn(
                "MetaRequest received but no compatible meta message type found in host_pb2.",
                component="hostrf.tunnel_agent",
            )
            return None

        def _set(field: str, value: Any) -> None:
            try:
                setattr(meta, field, value)
            except Exception:
                pass

        def _set_kv(key: str, value: str) -> None:
            try:
                meta.kv[key] = value
            except Exception:
                pass

        _set("host_id", self._host_id)
        _set("unix_ms", _now_ms())
        _set("version", self.cfg.version)

        if self._devices:
            for gid in sorted(self._devices.keys()):
                d = self._devices[gid]
                dtype = str(d.get("kind") or d.get("type") or "").lower()
                if dtype:
                    _set_kv(f"device.{gid}.type", dtype)

                schema = self._schema_for_gid(gid)
                if schema is None or not hasattr(schema, "get_capabilities_string"):
                    continue

                caps = schema.get_capabilities_string()

                schema_type = str(getattr(schema, "device_type", "") or dtype)
                driver_version = str(getattr(schema, "driver_version", "") or "")
                schema_hash = ""
                if hasattr(schema, "get_idl_hash"):
                    try:
                        schema_hash = str(schema.get_idl_hash() or "")
                    except Exception:
                        exception(f"Failed computing schema hash for gid={gid}", component="hostrf.tunnel_agent")

                _set_kv(f"device.{gid}.type", schema_type)
                if caps:
                    _set_kv(f"device.{gid}.caps", caps)
                if driver_version:
                    _set_kv(f"device.{gid}.driver_version", driver_version)
                if schema_hash:
                    _set_kv(f"device.{gid}.schema_hash", schema_hash)
                if callable(getattr(schema, "get_idl_v2", None)):
                    try:
                        publish_v2 = True
                        if schema_type == "adalm_pluto":
                            from .dynamic_v2 import session_manager
                            publish_v2 = session_manager._is_pluto_integration_eligible(
                                gid, schema, {"schema": schema, "dtype": "adalm_pluto"}
                            )
                        if publish_v2:
                            _set_kv(f"device.{gid}.schema_hash_v2", str(schema.get_idl_v2()["schema_hash"]))
                    except Exception:
                        exception(f"Failed computing schema v2 hash for gid={gid}", component="hostrf.tunnel_agent")
                info(
                    f"IDL meta for gid={gid} type={dtype}: "
                    f"{len(caps.split(',')) if caps else 0} attribute(s)",
                    component="hostrf.tunnel_agent",
                )

        return meta

    def _handle_meta_request(self, req: host_pb2.MetaRequest) -> None:
        req_id = str(req.req_id)
        cancel_ev = self._register_cancel(req_id)
        try:
            info(f"MetaRequest req_id={req_id}", component="hostrf.tunnel_agent")

            if cancel_ev.is_set():
                warn(f"MetaRequest req_id={req_id} canceled before handling.", component="hostrf.tunnel_agent")
                return

            self._reload_from_env()
            meta = self._collect_meta(req)

            resp = host_pb2.MetaResponse(req_id=req_id, ok=True, error="")
            if meta is not None and hasattr(resp, "meta"):
                try:
                    resp.meta.CopyFrom(meta)
                except Exception:
                    exception(
                        "Failed to attach meta payload; sending ok response without meta.",
                        component="hostrf.tunnel_agent",
                    )

            frame = host_pb2.HostFrame(meta_response=resp)
            self._enqueue(frame)

        except Exception:
            exception(f"MetaRequest req_id={req_id} failed.", component="hostrf.tunnel_agent")
            frame = host_pb2.HostFrame(
                meta_response=host_pb2.MetaResponse(
                    req_id=req_id,
                    ok=False,
                    error="MetaRequest handler exception (see host logs).",
                )
            )
            self._enqueue(frame)
        finally:
            self._consume_cancel(req_id)

    # -------- routes --------

    def _deployment(self) -> str:
        net_kv = load_env_file(self.cfg.net_env_path)
        name = net_kv.get("REMOTERF_DEPLOYMENT", "").strip().lower()
        if _DEPLOYMENT_NAME.fullmatch(name):
            return name
        return _deployment_from_name(self.cfg.server_host)

    def _remember_deployment(self, name: str) -> None:
        """Keep the lab's Global name, so the host can find another route to it from any network."""
        if not name or load_env_file(self.cfg.net_env_path).get("REMOTERF_DEPLOYMENT", "").strip():
            return
        try:
            set_env_key(Path(self.cfg.net_env_path), "REMOTERF_DEPLOYMENT", name)
            info(f"Saved REMOTERF_DEPLOYMENT={name} for route fallback.", component="hostrf.tunnel_agent")
        except Exception:
            exception("Could not save REMOTERF_DEPLOYMENT.", component="hostrf.tunnel_agent")

    def _refresh_routes(self) -> None:
        """REMOTERF_ADDR first, then the lab's published routes, at most every ROUTE_REFRESH_SECONDS."""
        now = time.monotonic()
        if now - self._routes_fetched_at < ROUTE_REFRESH_SECONDS:
            return
        self._routes_fetched_at = now
        deployment = ""
        try:
            deployment = self._deployment()
            if not deployment:
                return
            published = _fetch_routes(deployment)
        except Exception as exc:
            warn(f"Could not fetch routes for {deployment}: {exc}", component="hostrf.tunnel_agent")
            return
        routes = [(self.cfg.server_host, int(self.cfg.server_port))]
        routes += [route for route in published if route not in routes]
        current = self._routes[self._route_index]
        self._routes = routes
        self._route_index = routes.index(current) if current in routes else 0

    def _next_route(self) -> bool:
        """Move to the next route; True when every route has been tried once."""
        self._refresh_routes()
        self._route_index = (self._route_index + 1) % len(self._routes)
        return self._route_index == 0

    # -------- channel --------

    def _make_channel(self, addr: str) -> grpc.Channel:

        options = [
            ("grpc.max_send_message_length", 100 * 1024 * 1024),
            ("grpc.max_receive_message_length", 100 * 1024 * 1024),
            ("grpc.keepalive_time_ms", 30_000),
            ("grpc.keepalive_timeout_ms", 10_000),
            ("grpc.http2.max_pings_without_data", 0),
            ("grpc.keepalive_permit_without_calls", 1),
        ]

        if not self.cfg.ca_pem_path:
            raise FileNotFoundError("No CA cert configured: the host only connects over TLS.")

        ca_path = Path(self.cfg.ca_pem_path).expanduser().resolve()
        if not ca_path.exists():
            raise FileNotFoundError(f"CA cert not found: {ca_path}")

        with ca_path.open("rb") as f:
            trusted_certs = f.read()
        if hashlib.sha256(trusted_certs).hexdigest() != self.cfg.ca_sha256:
            _die_config(Path(self.cfg.net_env_path), f"{ca_path} no longer matches the pinned REMOTERF_CA_SHA256.")

        mtls = False
        if self.cfg.client_cert_pem_path and self.cfg.client_key_pem_path:
            cert_path = Path(self.cfg.client_cert_pem_path).expanduser().resolve()
            key_path = Path(self.cfg.client_key_pem_path).expanduser().resolve()
            if not cert_path.exists():
                raise FileNotFoundError(f"Client cert not found: {cert_path}")
            if not key_path.exists():
                raise FileNotFoundError(f"Client key not found: {key_path}")

            with cert_path.open("rb") as f:
                client_cert = f.read()
            with key_path.open("rb") as f:
                client_key = f.read()

            credentials = grpc.ssl_channel_credentials(
                root_certificates=trusted_certs,
                private_key=client_key,
                certificate_chain=client_cert,
            )
            mtls = True
        else:
            credentials = grpc.ssl_channel_credentials(root_certificates=trusted_certs)

        info(
            f"Opening TLS channel to {addr} (CA={ca_path}, mTLS={'yes' if mtls else 'no'})",
            component="hostrf.tunnel_agent",
        )
        return grpc.secure_channel(addr, credentials, options=options)

    # -------- control --------

    def _handle_control(self, ctl) -> None:
        kind = str(getattr(ctl, "kind", "") or "")
        if kind == "lab_info":
            direct = getattr(self, "_direct_host", None)
            if direct is None:
                return
            try:
                payload = json.loads(str(ctl.payload))
                if not isinstance(payload, dict):
                    raise ValueError("payload is not an object")
                direct.configure(payload)
            except Exception as exc:
                warn(f"Invalid lab_info: {exc}", component="hostrf.tunnel_agent")
            return
        if kind == "relay_info":
            relay = getattr(self, "_relay_supervisor", None)
            if relay is None:
                return
            try:
                payload = json.loads(str(ctl.payload))
                if not isinstance(payload, dict):
                    raise ValueError("payload is not an object")
                relay.start(payload)
            except Exception as exc:
                warn(f"Invalid relay_info: {exc}", component="hostrf.tunnel_agent")
                return
            self._remember_deployment(_deployment_from_name(str(payload.get("server_name", ""))))
            return
        if kind == "direct_offer":
            threading.Thread(
                target=self._handle_direct_offer,
                args=(ctl,),
                daemon=True,
                name=f"direct_offer_{str(getattr(ctl, 'req_id', ''))[:16]}",
            ).start()
            return
        if kind == "active_frequencies":
            self._handle_active_frequencies(ctl)
            return
        if kind == "grant":
            direct = getattr(self, "_direct_host", None)
            if direct is None:
                return
            try:
                payload = json.loads(str(ctl.payload))
                direct.refresh(int(str(ctl.device_id)), str(payload["grant"]))
            except Exception as exc:
                warn(f"Invalid direct grant: {exc}", component="hostrf.tunnel_agent")
            return
        if kind not in ("reservation_start", "reservation_end", "revoke"):
            warn(f"Ignoring control frame kind={kind!r}", component="hostrf.tunnel_agent")
            return
        try:
            gid = int(str(ctl.device_id))
        except ValueError:
            warn(f"{kind} for a bad device_id={ctl.device_id!r}", component="hostrf.tunnel_agent")
            return
        if kind == "reservation_start":
            if gid not in self._devices or not callable(prepare_reservation):
                warn(f"reservation_start for unknown gid={gid}", component="hostrf.tunnel_agent")
                return
            try:
                payload = json.loads(str(ctl.payload)) if ctl.payload else {}
                if not isinstance(payload, dict):
                    raise ValueError("payload is not an object")
                bypass = payload.get("lockout_bypass", False) is True
                tag = payload.get("tag", "")
                if not isinstance(tag, str):
                    raise ValueError("tag is not a string")
                resync = payload.get("resync", False) is True
            except Exception as exc:
                warn(f"Invalid {kind} payload: {exc}", component="hostrf.tunnel_agent")
                bypass, tag, resync, blocked_tags, granted_tags = False, "", False, (BLOCK_ALL_TAG,), ()
            else:
                blocked_tags = ()
                granted_tags = ()
                if "blocked_tags" in payload:
                    raw_tags = payload["blocked_tags"]
                    if isinstance(raw_tags, list) and all(
                        isinstance(item, str) and item.strip() for item in raw_tags
                    ):
                        blocked_tags = tuple(item.strip() for item in raw_tags)
                    else:
                        warn(
                            f"Invalid {kind} blocked_tags: {raw_tags!r}",
                            component="hostrf.tunnel_agent",
                        )
                        blocked_tags = (BLOCK_ALL_TAG,)
                if "granted_tags" in payload:
                    raw_granted = payload["granted_tags"]
                    if isinstance(raw_granted, list) and all(
                        isinstance(item, str) and item.strip() for item in raw_granted
                    ):
                        granted_tags = clean_granted_tags(raw_granted)
                    else:
                        warn(
                            f"Invalid {kind} granted_tags: {raw_granted!r}",
                            component="hostrf.tunnel_agent",
                        )
                        granted_tags = ()
            if blocked_tags or granted_tags:
                prep_kwargs: Dict[str, Any] = {"bypass": bypass, "tag": tag, "resync": resync}
                if blocked_tags:
                    prep_kwargs["blocked_tags"] = blocked_tags
                if granted_tags:
                    prep_kwargs["granted_tags"] = granted_tags
                prepare_reservation(gid, **prep_kwargs)
            else:
                prepare_reservation(gid, bypass=bypass, tag=tag, resync=resync)  # queued: the boot runs off this loop
            info(f"Reservation started on device {gid}: preparing device.", component="hostrf")
            return
        try:
            payload = json.loads(str(ctl.payload)) if ctl.payload else {}
            if not isinstance(payload, dict):
                raise ValueError("payload is not an object")
            at = payload.get("at")
            if at is not None and (
                isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at)
            ):
                raise ValueError("at is not a number")
        except Exception as exc:
            warn(f"Invalid {kind} payload: {exc}", component="hostrf.tunnel_agent")
            payload = {}
            at = None
        direct = getattr(self, "_direct_host", None)
        if direct is not None:
            try:
                if kind == "revoke":
                    rid = payload.get("rid") if isinstance(payload, dict) else None
                    if not isinstance(rid, str):
                        raise ValueError("revoke has no rid")
                    direct.revoke(gid, rid, at)
                else:
                    direct.end(gid, at)
            except Exception:
                exception(f"Direct path cleanup failed for gid={gid}", component="hostrf.tunnel_agent")
        if kind == "revoke":
            return
        if gid not in self._devices or not callable(end_reservation):
            warn(f"reservation_end for unknown gid={gid}", component="hostrf.tunnel_agent")
            return
        end_reservation(gid)
        status(f"Reservation ended on device {gid}: sessions closed, device reset.", component="hostrf")

    def _handle_direct_offer(self, ctl) -> None:
        req_id = str(getattr(ctl, "req_id", "") or "")
        try:
            direct = getattr(self, "_direct_host", None)
            if direct is None:
                raise RuntimeError("direct paths are unavailable on this host")
            payload = json.loads(str(ctl.payload))
            if not isinstance(payload, dict):
                raise ValueError("payload is not an object")
            answer = direct.offer(int(str(ctl.device_id)), str(payload["ice"]), str(payload["grant"]))
            response = {"answer": answer}
            relay = getattr(self, "_relay_supervisor", None)
            if relay is not None and relay.is_up():
                answer["relay"] = {"session": direct.issue_relay_session(int(str(ctl.device_id)))}
        except Exception as exc:
            response = {"error": str(exc)}
        queued = self._enqueue(host_pb2.HostFrame(control=host_pb2.Control(
            kind="direct_answer", req_id=req_id, payload=json.dumps(response),
        )), timeout=0.1)
        if not queued:
            warn(f"Could not queue direct answer req_id={req_id}", component="hostrf.tunnel_agent")

    def _live_device_for_gid(self, gid: int):
        if not callable(get_device):
            return None
        return get_device(id=gid)

    def _handle_active_frequencies(self, ctl) -> None:
        req_id = str(getattr(ctl, "req_id", "") or "")
        if not req_id:
            return
        try:
            payload = json.loads(str(ctl.payload)) if ctl.payload else {}
            if not isinstance(payload, dict):
                raise ValueError("payload is not an object")
            raw_ids = payload.get("device_ids")
            if raw_ids is None:
                gids = sorted(self._devices)
            elif isinstance(raw_ids, list):
                gids = []
                for item in raw_ids:
                    if isinstance(item, bool):
                        continue
                    try:
                        gid = int(item)
                    except (TypeError, ValueError):
                        continue
                    if gid in self._devices:
                        gids.append(gid)
            else:
                raise ValueError("device_ids must be a list")
            devices: Dict[str, Any] = {}
            for gid in gids:
                schema = self._live_device_for_gid(gid)
                report = getattr(type(schema), "active_frequencies", None) if schema is not None else None
                if callable(report):
                    devices[str(gid)] = report(schema)
            response = {"devices": devices}
        except Exception as exc:
            response = {"error": str(exc)}
        queued = self._enqueue(host_pb2.HostFrame(control=host_pb2.Control(
            kind="active_frequencies", req_id=req_id, payload=json.dumps(response),
        )), timeout=0.1)
        if not queued:
            warn(f"Could not queue active_frequencies req_id={req_id}", component="hostrf.tunnel_agent")

    # -------- rpc execution --------

    def _override_token_for_gid(self, args_map: Any, gid_s: str) -> None:
        try:
            forced = f"{self._master_token}_{gid_s}_force"
            args_map["a"].CopyFrom(_argument_string(forced))
        except Exception:
            exception(f"Failed to override token for gid={gid_s!r}", component="hostrf.tunnel_agent")

    def _resolve_request_gid(self, req: host_pb2.RpcRequest) -> Tuple[str, int]:
        gid_s = (getattr(req, "device_id", "") or "").strip()
        if gid_s:
            if not gid_s.isdigit():
                raise ValueError(f"Invalid gid device_id={gid_s!r} (expected decimal string).")
            gid_i = int(gid_s)
            if str(gid_i) != gid_s:
                raise ValueError(f"Non-canonical gid string {gid_s!r} (expected {gid_i}).")
            if gid_i not in self._devices:
                raise ValueError(f"Unknown gid={gid_s!r} for this host.")
            return gid_s, gid_i

        gid_i = int(getattr(req, "local_device_id", 0))
        if gid_i not in self._devices:
            raise ValueError(f"Unknown local_device_id/gid={gid_i} for this host.")
        return str(gid_i), gid_i

    def _handle_rpc_request(self, req: host_pb2.RpcRequest, expected_epoch=None) -> None:
        req_id = str(req.req_id)
        _ = self._register_cancel(req_id)

        t0 = time.time()
        try:
            greq = req.request
            args_map = greq.args

            gid_s, gid_i = self._resolve_request_gid(req)

            info(
                f"RpcRequest req_id={req_id} gid={gid_i} fn={str(greq.function_name)}",
                component="hostrf.tunnel_agent",
            )

            # self._override_token_for_gid(args_map, gid_s)

            try:
                args_map.pop("__rrf_blocked_tags", None)
                args_map.pop("__rrf_granted_tags", None)
            except Exception:
                pass
            try:
                args_map["gid"].CopyFrom(_argument_string(gid_s))
            except Exception:
                pass
            try:
                args_map["device_id"].CopyFrom(_coerce_argument(gid_i))
            except Exception:
                pass

            results_any = rpc_manager.run_rpc(function_name=greq.function_name, args=args_map, expected_epoch=expected_epoch)

            gresp = generic_pb2.GenericRPCResponse()
            results = _coerce_argument_map(results_any)
            for k, v in results.items():
                gresp.results[str(k)].CopyFrom(v)

            out = host_pb2.HostFrame(
                rpc_response=host_pb2.RpcResponse(
                    req_id=req_id,
                    ok=True,
                    error="",
                    response=gresp,
                )
            )
            self._enqueue(out)

            dt_ms = int((time.time() - t0) * 1000.0)
            info(f"RpcResponse req_id={req_id} ok=true dt_ms={dt_ms}", component="hostrf.tunnel_agent")

        except Exception:
            exception(f"RpcRequest req_id={req_id} FAILED", component="hostrf.tunnel_agent")
            tb = traceback.format_exc(limit=20)

            gresp = generic_pb2.GenericRPCResponse()
            gresp.results["Ok"].CopyFrom(_argument_bool(False))
            gresp.results["Error"].CopyFrom(_argument_string(tb))

            out = host_pb2.HostFrame(
                rpc_response=host_pb2.RpcResponse(
                    req_id=req_id,
                    ok=False,
                    error="RpcRequest handler exception (see host logs).",
                    response=gresp,
                )
            )
            self._enqueue(out)

        finally:
            self._consume_cancel(req_id)

    def _run_direct_call(self, gid: int, greq, expected_epoch=None) -> Dict[str, Any]:
        excluded = {"a", "token", "device_name", "g", "gid", "device_id", "__rrf_master_bypass"}
        args_map = {
            str(key): value
            for key, value in greq.args.items()
            if str(key) not in excluded
        }
        gid_s = str(int(gid))
        args_map["g"] = _argument_string(gid_s)
        args_map["gid"] = _argument_string(gid_s)
        args_map["device_id"] = _coerce_argument(int(gid))
        results_any = rpc_manager.run_rpc(function_name=greq.function_name, args=args_map, expected_epoch=expected_epoch)
        return _coerce_argument_map(results_any)

    # -------- outbound stream --------

    def _outbound_generator(self, *, initial: List[host_pb2.HostFrame]) -> Iterable[host_pb2.HostFrame]:
        info("Outbound generator started.", component="hostrf.tunnel_agent")

        for f in initial:
            which = f.WhichOneof("msg")
            info(f"Outbound initial -> type={which}", component="hostrf.tunnel_agent")
            yield f

        while not self._stop.is_set():
            try:
                item = self._out_q.get(timeout=0.5)
            except queue.Empty:
                continue
            except Exception:
                exception("Outbound queue get failed.", component="hostrf.tunnel_agent")
                continue

            if item is None:
                info("Outbound generator got stop sentinel; exiting.", component="hostrf.tunnel_agent")
                return

            which = item.WhichOneof("msg")
            info(f"Outbound -> type={which}", component="hostrf.tunnel_agent")
            yield item

        info("Outbound generator exiting due to stop flag.", component="hostrf.tunnel_agent")

    # -------- main loop --------

    def run_forever(self) -> None:
        delay = self.cfg.reconnect_min_delay_sec
        attempt = 0
        status_started = False
        self._routes: List[Tuple[str, int]] = [(self.cfg.server_host, int(self.cfg.server_port))]
        self._route_index = 0
        self._routes_fetched_at = float("-inf")

        info(
            f"HostTunnelAgent starting: target={self.cfg.server_host}:{int(self.cfg.server_port)} version={self.cfg.version}",
            component="hostrf.tunnel_agent",
        )
        info(BANNER_CREDIT, component="hostrf.tunnel_agent")
        info("Press Ctrl+C to stop.", component="hostrf.tunnel_agent")

        try:
            while not self._stop.is_set():
                hb_stop: Optional[threading.Event] = None
                channel: Optional[grpc.Channel] = None
                route_host, route_port = self._routes[self._route_index]
                addr = f"{route_host}:{route_port}"
                retry_reason = ""
                stream_established = False
                connected = False
                attempt += 1

                try:
                    self._reload_from_env()
                    self._drain_outbound_queue()

                    tls = "yes" if self.cfg.ca_pem_path else "no"
                    info(f"Connect attempt #{attempt} to {addr} (tls={tls})", component="hostrf.tunnel_agent")

                    if attempt == 1:
                        status(
                            f"Starting host '{self._host_id}' -> {addr} ({_device_count_label(len(self._devices))}).",
                            component="hostrf",
                        )
                        status_started = True

                    channel = self._make_channel(addr)
                    stub = host_pb2_grpc.HostTunnelStub(channel)

                    initial = [self._hello_frame(), self._device_announce_frame()]

                    stream = stub.Connect(self._outbound_generator(initial=initial))
                    delay = self.cfg.reconnect_min_delay_sec
                    stream_established = True
                    info("HostTunnel stream opened. Waiting for server frames...", component="hostrf.tunnel_agent")

                    hb_stop = threading.Event()

                    # The event is bound per stream: hb_stop is rebound on every attempt.
                    def hb_loop(hb_stop: threading.Event) -> None:
                        try:
                            info(
                                f"Heartbeat loop started (interval={self.cfg.heartbeat_interval_sec:.1f}s).",
                                component="hostrf.tunnel_agent",
                            )
                            while not hb_stop.is_set() and not self._stop.is_set():
                                self._enqueue(self._heartbeat_frame())
                                time.sleep(self.cfg.heartbeat_interval_sec)
                        except Exception:
                            exception("Heartbeat loop crashed.", component="hostrf.tunnel_agent")
                        finally:
                            info("Heartbeat loop exiting.", component="hostrf.tunnel_agent")

                    threading.Thread(target=hb_loop, args=(hb_stop,), daemon=True, name="hb_loop").start()

                    for frame in stream:
                        if not connected:
                            # The lab answers only once it has registered this host.
                            connected = True
                            status(
                                f"Connected to {addr} as '{self._host_id}' ({_device_count_label(len(self._devices))}).",
                                component="hostrf",
                            )
                        which = frame.WhichOneof("msg")
                        if which == "rpc_request":
                            from .device_manager import get_local_device_context
                            try:
                                _, gid = self._resolve_request_gid(frame.rpc_request)
                                epoch = (get_local_device_context(gid) or {}).get("epoch")
                            except ValueError:
                                epoch = None

                            def _run_rpc(rpc_req=frame.rpc_request, req_epoch=epoch) -> None:
                                try:
                                    self._handle_rpc_request(rpc_req, req_epoch)
                                finally:
                                    lock = getattr(self, "_rpc_threads_lock", None)
                                    threads = getattr(self, "_rpc_threads", None)
                                    if lock is not None and threads is not None:
                                        with lock:
                                            threads.discard(threading.current_thread())

                            rpc_thread = threading.Thread(
                                target=_run_rpc,
                                daemon=True,
                                name=f"rpc_{frame.rpc_request.req_id}",
                            )
                            lock = getattr(self, "_rpc_threads_lock", None)
                            threads = getattr(self, "_rpc_threads", None)
                            if lock is not None and threads is not None:
                                with lock:
                                    threads.add(rpc_thread)
                            rpc_thread.start()
                        elif which == "meta_request":
                            threading.Thread(
                                target=self._handle_meta_request,
                                args=(frame.meta_request,),
                                daemon=True,
                                name=f"meta_{frame.meta_request.req_id}",
                            ).start()
                        elif which == "control":
                            # In order: the next holder's frames queue behind it.
                            self._handle_control(frame.control)
                        elif which == "cancel":
                            rid = str(frame.cancel.req_id)
                            warn(f"Cancel req_id={rid}", component="hostrf.tunnel_agent")
                            self._set_cancel(rid)
                        elif which == "heartbeat":
                            pass
                        else:
                            warn(f"Received unknown frame type={which}", component="hostrf.tunnel_agent")

                    retry_reason = "server closed the stream"

                except grpc.RpcError as e:
                    code = None
                    details = ""
                    try:
                        code = e.code()
                    except Exception:
                        code = None
                    try:
                        details = e.details() or ""
                    except Exception:
                        details = ""

                    if code in (grpc.StatusCode.ALREADY_EXISTS, grpc.StatusCode.INVALID_ARGUMENT):
                        dlow = (details or "").lower()
                        if "device" in dlow and "conflict" in dlow:
                            _die_devices_config(
                                Path(self.cfg.devices_yaml_path),
                                f"Server rejected device inventory: {details or code}",
                            )
                        _die_host_config(Path(self.cfg.host_env_path), f"Server rejected this host: {details or code}")

                    retry_reason = _grpc_reason(code, details)
                    if code not in (
                        grpc.StatusCode.UNAVAILABLE,
                        grpc.StatusCode.CANCELLED,
                        grpc.StatusCode.DEADLINE_EXCEEDED,
                    ):
                        warn(f"gRPC error: code={code} details={details}", component="hostrf.tunnel_agent")

                except Exception:
                    exception("Unexpected error in run loop.", component="hostrf.tunnel_agent")
                    retry_reason = "unexpected local error"

                finally:
                    if hb_stop is not None:
                        hb_stop.set()
                    if stream_established:
                        if self._direct_host is not None:
                            try:
                                self._direct_host.close_all()
                            except Exception:
                                exception("Direct path tunnel-loss cleanup failed.", component="hostrf.tunnel_agent")
                        if callable(end_reservation):
                            for gid in list(self._devices):
                                try:
                                    end_reservation(gid)
                                except Exception:
                                    exception(f"Reservation tunnel-loss cleanup failed for gid={gid}.", component="hostrf.tunnel_agent")
                        try:
                            from .dynamic_v2_bridge import close_all_bridge_sessions

                            closed = close_all_bridge_sessions()
                            if closed:
                                info(
                                    f"Closed {closed} Dynamic v2 host session(s) after tunnel loss.",
                                    component="hostrf.tunnel_agent",
                                )
                        except Exception:
                            exception(
                                "Dynamic v2 tunnel-loss cleanup failed.",
                                component="hostrf.tunnel_agent",
                            )
                    if channel is not None:
                        try:
                            channel.close()
                        except Exception:
                            warn("Channel close failed during reconnect cleanup.", component="hostrf.tunnel_agent")

                if self._stop.is_set():
                    break

                if connected:
                    # Back to the preferred route first: the host may have moved back onto the LAN.
                    self._route_index = 0
                    cycled = True
                else:
                    cycled = self._next_route()
                sleep_s = delay + random.uniform(0.0, min(0.5, delay * 0.2)) if cycled else 0.0
                if connected:
                    status(
                        f"Connection to {addr} lost ({retry_reason or 'disconnected'}). Retrying in {sleep_s:.1f}s.",
                        component="hostrf",
                    )
                else:
                    status(
                        f"Unable to connect to {addr} ({retry_reason or 'connection failed'}). Retrying in {sleep_s:.1f}s.",
                        component="hostrf",
                    )
                time.sleep(sleep_s)
                if cycled:
                    delay = min(delay * 1.7, self.cfg.reconnect_max_delay_sec)
        finally:
            info("HostTunnelAgent exiting.", component="hostrf.tunnel_agent")
            relay = getattr(self, "_relay_supervisor", None)
            if relay is not None:
                relay.stop()
            if status_started:
                status("Stopped.", component="hostrf")


# -------------------------
# Thread helper
# -------------------------

def start_host_tunnel_agent_thread(cfg: AgentConfig) -> Tuple[HostTunnelAgent, threading.Thread]:
    agent = HostTunnelAgent(cfg)
    th = threading.Thread(target=agent.run_forever, daemon=True, name="host_tunnel_agent")
    th.start()
    return agent, th


# -------------------------
# Config parsing
# -------------------------

def _parse_addr(addr: str) -> Tuple[str, int]:
    a = (addr or "").strip()
    if not a or ":" not in a:
        raise ValueError("REMOTERF_ADDR must be like 'host:port'")
    host, port_s = a.rsplit(":", 1)
    return host.strip(), int(port_s.strip())


class _TerminationRequested(BaseException):
    """Unwind host agent startup/run on SIGTERM without being swallowed."""


def _shutdown_host(
    agent: HostTunnelAgent | None,
    *,
    grace_sec: float = 1.0,
    session_manager=None,
    device_manager=None,
) -> None:
    """Synchronously fence admission, drain in-flight RPCs within a bounded
    grace, close application integrations, and close inventory devices before
    the host process exits."""
    def _cleanup(name: str, action) -> None:
        try:
            action()
        except BaseException:
            exception(f"Shutdown cleanup failed: {name}", component="hostrf.tunnel_agent")

    if session_manager is None:
        try:
            from .dynamic_v2 import session_manager as session_manager
        except Exception:
            session_manager = None
    if device_manager is None:
        device_manager = _device_manager

    # Fence admission first, matching ServerRuntime.stop(): in-flight native
    # calls retain their resources until the bounded grace expires.
    if session_manager is not None:
        _cleanup("native sessions", lambda: session_manager.close_all(stop_admission=True))
    if agent is not None:
        _cleanup("agent", agent.stop)
        drain = getattr(agent, "drain", None)
        if callable(drain):
            _cleanup("in-flight rpcs", lambda: drain(grace_sec=grace_sec))
    try:
        from .dynamic_v2_bridge import _SAMPLE_BRIDGE
    except Exception:
        _SAMPLE_BRIDGE = None
    if _SAMPLE_BRIDGE is not None:
        _cleanup("sample bridge", _SAMPLE_BRIDGE.close_all)
    # Run application runtime close synchronously BEFORE device close and
    # process exit so bounded PoE safe-park completes before exiting.
    if session_manager is not None:
        _cleanup("application runtime", session_manager.integrations.close)
    if device_manager is not None:
        _cleanup("inventory devices", device_manager.close_local_devices)


# -------------------------
# Main
# -------------------------

def main() -> None:
    info("tunnel_agent main() starting.", component="hostrf.tunnel_agent")

    net_env = _net_env_path()
    host_env = _host_env_path()
    devices_yaml = _devices_yaml_path()

    net_kv = load_env_file(str(net_env))
    addr = (net_kv.get("REMOTERF_ADDR", "").strip() or os.getenv("REMOTERF_ADDR", "").strip())
    if not addr:
        _die_config(net_env, "REMOTERF_ADDR is not set.")

    try:
        server_host, server_port = _parse_addr(addr)
    except Exception as e:
        _die_config(net_env, f"Invalid REMOTERF_ADDR={addr!r} ({e}).")

    ca_path = _resolve_path(net_env, net_kv.get("REMOTERF_CA_CERT", "").strip())
    if not ca_path or not Path(ca_path).is_file():
        _die_config(net_env, "No CA cert (REMOTERF_CA_CERT): the host only connects over TLS.")
    ca_pin = normalize_sha256(net_kv.get("REMOTERF_CA_SHA256", ""))
    ca_digest = hashlib.sha256(Path(ca_path).read_bytes()).hexdigest()
    if not ca_pin:
        # Hosts set up before 1.3: pin the CA they already trust.
        warn(f"Pinning the current CA (sha256 {ca_digest}); check it against `hosts token` on the lab.",
             component="hostrf.tunnel_agent")
        pin_ca(net_env, ca_digest)
        ca_pin = ca_digest
    if ca_digest != ca_pin:
        _die_config(net_env, f"{ca_path} does not match the pinned REMOTERF_CA_SHA256.")
    client_cert = _resolve_path(net_env, net_kv.get("REMOTERF_CLIENT_CERT", "").strip())
    client_key = _resolve_path(net_env, net_kv.get("REMOTERF_CLIENT_KEY", "").strip())

    cfg = AgentConfig(
        server_host=server_host,
        server_port=server_port,
        net_env_path=str(net_env),
        host_env_path=str(host_env),
        devices_yaml_path=str(devices_yaml),
        version=os.getenv("HOST_VERSION", "host-agent/dev"),
        ca_pem_path=ca_path,
        ca_sha256=ca_pin,
        client_cert_pem_path=client_cert or None,
        client_key_pem_path=client_key or None,
    )

    info(
        f"Config loaded: addr={cfg.server_host}:{int(cfg.server_port)} tls={'yes' if cfg.ca_pem_path else 'no'}",
        component="hostrf.tunnel_agent",
    )
    info(
        f"Paths: net_env={cfg.net_env_path} host_env={cfg.host_env_path} devices_yaml={cfg.devices_yaml_path}",
        component="hostrf.tunnel_agent",
    )

    previous_sigterm = None
    terminating = False
    stopping = False
    if threading.current_thread() is threading.main_thread() and hasattr(signal, "SIGTERM"):
        def _handle_sigterm(signum, frame):
            nonlocal terminating
            if terminating:
                return
            terminating = True
            if not stopping:
                raise _TerminationRequested()

        previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)

    agent = HostTunnelAgent(cfg)
    try:
        if _device_manager is not None:
            _device_manager.initialize_integrations()
        agent.run_forever()
    except (KeyboardInterrupt, _TerminationRequested):
        status("Stopping...", component="hostrf")
        agent.stop()
    except Exception:
        exception("Fatal error in main().", component="hostrf.tunnel_agent")
        raise
    finally:
        stopping = True
        try:
            _shutdown_host(agent)
        finally:
            if previous_sigterm is not None:
                signal.signal(signal.SIGTERM, previous_sigterm)


if __name__ == "__main__":
    main()
