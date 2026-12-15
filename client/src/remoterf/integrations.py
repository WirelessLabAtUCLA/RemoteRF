"""Convenience wrapper for application integrations on an owning radio root.

Wraps an existing ``MultiUSRP`` or ``Pluto`` root (never a raw token) and the
seven ``integration_*`` methods::

    with OaiGnb(radio) as gnb:          # starts, waits for RUNNING, stops on exit
        print(gnb.health())

Before ``start`` set configuration as attributes (``app.band = 41``). Declared
actions are methods (``app.capture(n=4096)``). Every start/call request key is
generated once and reused when the RPC is retried after a lost reply.
"""
from __future__ import annotations

import base64
import gzip
import json
import os
from pathlib import Path
import time
import uuid
import weakref

import numpy as np

# Must not exceed remoterf_device_core.integrations.artifacts.MAX_FETCH_BYTES.
MAX_FETCH_BYTES = 384 * 1024
POLL_S = 0.2
# Longer than the server's largest per-integration action timeout (600 s).
CALL_WAIT_S = 660.0
_DONE = {"SUCCEEDED", "ERROR", "CANCELLED"}
_WASM_MAGIC_HEADER = b"\x00asm\x01\x00\x00\x00"
_MAX_WASM_RAW_BYTES = 256 * 1024
_MAX_WASM_B64_BYTES = 112 * 1024


class IntegrationError(RuntimeError):
    def __init__(self, code, message=None):
        super().__init__(f"{code}: {message}" if message else code)
        self.code = code


class _V2SessionRoot:
    """Dynamic v2 integration session wrapper for v1 client roots (e.g. adi.Pluto)."""

    def __init__(self, transport, session_id, handle):
        self._transport = transport
        self._session_id = session_id
        self._handle = handle
        self.closed = False
        self._finalizer = weakref.finalize(self, _V2SessionRoot._finalize, transport, session_id)

    @staticmethod
    def _finalize(transport, session_id):
        try:
            transport.close_session(session_id)
        except Exception:
            pass

    def invoke(self, method, request):
        result, _ = self._transport.invoke(
            self._session_id,
            self._handle,
            method,
            {"request": request},
            overload_id="request",
        )
        return result

    def close(self):
        if self.closed:
            return False
        self.closed = True
        self._finalizer.detach()
        return self._transport.close_session(self._session_id)


def _open_v2_session(token):
    from .core.dynamic_v2_transport import DynamicV2Transport
    from .drivers.dynamic_v2 import validate_schema_v2

    transport = DynamicV2Transport(token=token)
    schema = validate_schema_v2(transport.get_schema(token, include_integrations=True))
    opened = transport.open_session(token, schema["schema_hash"])
    return _V2SessionRoot(transport, opened["session_id"], opened["device_handle"])


class App:
    def __init__(self, radio, integration_id, profile, **config):
        self.__dict__.update(_radio=radio, _id=integration_id, _profile=profile,
                             _config=dict(config), _start=None, _op=None, _actions=None, _v2=None)

    def __setattr__(self, name, value):
        if name.startswith("_") or hasattr(type(self), name):
            raise AttributeError(f"{name} is reserved; pass it to the constructor instead")
        if self._start is not None:
            raise AttributeError("configuration is fixed once start was requested")
        self._config[name] = value

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._config:
            return self._config[name]
        if name in self.actions:
            return lambda **params: self.call(name, **params)
        raise AttributeError(name)

    @property
    def actions(self):
        if self._actions is None:
            described = self._rpc("integration_describe", {"integration_id": self._id})
            self.__dict__["_actions"] = tuple(described["integration"]["actions"])
        return self._actions

    @property
    def operation_id(self):
        return self._op

    def _ensure_v2(self):
        v2 = self._v2
        if v2 is not None and not v2.closed:
            return v2
        v2 = _open_v2_session(self._radio.token)
        self.__dict__["_v2"] = v2
        return v2

    def _rpc(self, method, request):
        """A server refusal carries details.integration_code; raise it as IntegrationError."""
        try:
            direct = getattr(self._radio, method, None)
            if callable(direct):
                return direct(request)
            if getattr(self._radio, "virtual", False):
                raise IntegrationError("unsupported_device", "application integrations require a real lab radio")
            token = getattr(self._radio, "token", None)
            if isinstance(token, str) and token:
                return self._ensure_v2().invoke(method, request)
            return getattr(self._radio, method)(request)
        except IntegrationError:
            raise
        except Exception as exc:
            details = getattr(exc, "details", None)
            code = details.get("integration_code") if isinstance(details, dict) else None
            if code:
                raise IntegrationError(code, str(exc)) from exc
            raise

    def _send(self, method, request):
        # Same request (and key) on retry: the server attaches to the recorded outcome.
        # Only transport failures are retried; a refusal would just be refused again.
        try:
            return self._rpc(method, request)
        except IntegrationError:
            raise
        except Exception:
            return self._rpc(method, request)

    def _poll(self, request, done, timeout_s):
        deadline = time.monotonic() + timeout_s
        while True:
            snapshot = self._rpc("integration_status", request)
            if done(snapshot):
                return snapshot
            if time.monotonic() >= deadline:
                raise TimeoutError(f"integration did not finish within {timeout_s} s")
            time.sleep(POLL_S)

    def start(self, timeout_s=120.0, wait=True):
        if self._start is None:
            generation = self._rpc("integration_list", {})["generation"]
            self.__dict__["_start"] = {"integration_id": self._id, "profile": self._profile,
                                       "configuration": dict(self._config),
                                       "request_key": uuid.uuid4().hex, "generation": generation}
        snapshot = self._send("integration_start", self._start)
        self.__dict__["_op"] = snapshot["operation_id"]
        if not wait:
            return snapshot
        snapshot = self._poll({"operation_id": self._op},
                              lambda s: s["state"] != "STARTING", timeout_s)
        if snapshot["state"] != "RUNNING":
            raise IntegrationError(snapshot.get("error") or snapshot["state"])
        return snapshot

    def status(self):
        return self._rpc("integration_status", {"operation_id": self._require()})

    def _require(self):
        if self._op is None:
            raise IntegrationError("not_started")
        return self._op

    def call(self, action, /, **params):
        operation_id = self._require()
        request = {"operation_id": operation_id, "action": action,
                   "parameters": params, "request_key": uuid.uuid4().hex}
        snapshot = self._send("integration_call", request)
        snapshot = self._poll({"operation_id": operation_id, "action_id": snapshot["action_id"]},
                              lambda s: s["state"] in _DONE, CALL_WAIT_S)
        if snapshot["state"] != "SUCCEEDED":
            raise IntegrationError(snapshot.get("error") or snapshot["state"])
        return self._decode(snapshot["result"])

    def _decode(self, result):
        """An "artifact" entry is fetched and decoded in place; alone, it is returned directly."""
        artifact = result.get("artifact") if isinstance(result, dict) else None
        if not isinstance(artifact, dict) or "name" not in artifact:
            return result
        data = self.fetch(artifact["name"])
        if "dtype" in artifact:
            value = np.frombuffer(data, dtype=artifact["dtype"]).reshape(artifact["shape"])
        elif artifact.get("format") == "json":
            value = json.loads(data)
        elif artifact.get("format") in {"bytes", "pcap"}:
            value = data
        else:
            return result
        return value if len(result) == 1 else {**result, "artifact": value}

    def fetch(self, name):
        operation_id, data = self._require(), bytearray()
        while True:
            chunk = self._rpc("integration_fetch", {"operation_id": operation_id, "artifact": name,
                                                   "offset": len(data), "limit": MAX_FETCH_BYTES})
            raw = base64.b64decode(chunk["data"])
            data += raw
            if chunk["eof"]:
                return bytes(data)
            if not raw:
                raise IntegrationError("fetch_stalled")

    def stop(self, timeout_s=120.0):
        if self._op is None:
            return None
        self._rpc("integration_stop", {"operation_id": self._op})
        return self._poll({"operation_id": self._op}, lambda s: s["released"], timeout_s)

    def close(self):
        v2 = self._v2
        if v2 is not None:
            self.__dict__["_v2"] = None
            v2.close()

    def __enter__(self):
        if self._op is None:
            self.start()
        return self

    def __exit__(self, *exc):
        try:
            self.stop()
        finally:
            self.close()


class OaiGnb(App):
    def __init__(self, radio, **config):
        super().__init__(radio, "org.remoterf.oai", "gnb", **config)

    start_cell = App.start
    stop_cell = App.stop


class OaiUe(App):
    def __init__(self, radio, **config):
        super().__init__(radio, "org.remoterf.oai", "ue", **config)

    attach = App.start
    detach = App.stop


def load_wasm_controller(path_or_bytes, *, compress=True):
    """Load, validate, and encode a ``.wasm`` controller module for ``pluto_fastslot``.

    Accepts raw WebAssembly binary bytes (or bytearray/memoryview) or a path to a
    ``.wasm`` file, verifies the WebAssembly v1 magic header and size bounds, and
    returns ``{"module_b64": ..., "encoding": "gzip" | "raw"}`` ready to pass as
    ``wasm=...`` to ``PlutoFastslot(radio, "closed_loop", wasm=...)``.
    """
    if type(compress) is not bool:
        raise ValueError("compress must be a bool")
    if isinstance(path_or_bytes, (bytes, bytearray, memoryview)):
        raw = bytes(path_or_bytes)
    elif isinstance(path_or_bytes, (str, os.PathLike)):
        path = Path(path_or_bytes)
        with path.open("rb") as fh:
            raw = fh.read(_MAX_WASM_RAW_BYTES + 1)
    else:
        raise TypeError("path_or_bytes must be a filesystem path or bytes-like object")

    if not raw or len(raw) > _MAX_WASM_RAW_BYTES:
        raise ValueError(
            f"Wasm module size {len(raw)} must be between 1 and {_MAX_WASM_RAW_BYTES} bytes"
        )
    if len(raw) < len(_WASM_MAGIC_HEADER) or raw[: len(_WASM_MAGIC_HEADER)] != _WASM_MAGIC_HEADER:
        raise ValueError("Wasm module must begin with WebAssembly v1 magic header (\\0asm\\x01\\x00\\x00\\x00)")

    if compress:
        payload_bytes = gzip.compress(raw, compresslevel=9, mtime=0)
        encoding = "gzip"
    else:
        payload_bytes = raw
        encoding = "raw"

    module_b64 = base64.b64encode(payload_bytes).decode("ascii")
    if len(module_b64) > _MAX_WASM_B64_BYTES:
        hint = "" if compress else " (try compress=True)"
        raise ValueError(
            f"encoded Wasm base64 ({len(module_b64)} bytes) exceeds maximum of "
            f"{_MAX_WASM_B64_BYTES} bytes{hint}"
        )
    return {"module_b64": module_b64, "encoding": encoding}


class PlutoFastslot(App):
    """Convenience wrapper for the bundled ``org.remoterf.pluto_fastslot`` sidecar."""

    def __init__(self, radio, profile="slotted", **config):
        if profile not in ("slotted", "closed_loop"):
            raise ValueError("profile must be 'slotted' or 'closed_loop'")
        super().__init__(radio, "org.remoterf.pluto_fastslot", profile, **config)

    def health(self):
        return self.call("health")

    def run(self, **params):
        result = self.call("run", **params)
        if isinstance(result, dict) and result.get("ok") is False:
            error = result.get("error")
            msg = error if isinstance(error, str) and error else None
            raise IntegrationError("run_failed", msg)
        return result

    def fetch_csv(self, result):
        """Fetch and UTF-8-decode the run CSV from a ``run()`` summary dict or artifact name."""
        if isinstance(result, str):
            name = result
        elif isinstance(result, dict):
            artifacts = result.get("artifacts")
            if not isinstance(artifacts, list) or not artifacts or not isinstance(artifacts[0], str):
                raise ValueError("result must contain a non-empty 'artifacts' list")
            name = artifacts[0]
        else:
            raise ValueError("result must be a run summary dict or artifact name string")
        return self.fetch(name).decode("utf-8")
