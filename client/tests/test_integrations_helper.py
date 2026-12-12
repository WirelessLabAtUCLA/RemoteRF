import base64
import json

import numpy as np
import pytest

from remoterf import integrations
from remoterf.integrations import App, IntegrationError, OaiGnb, OaiUe


class FakeRadio:
    """In-memory integration_* dict API; no network."""

    def __init__(self, actions=("health", "capture", "dump", "load_l1_plugin"), fail_once=()):
        self.actions = list(actions)
        self.fail_once = set(fail_once)
        self.requests = []
        self.starts = {}
        self.calls = {}
        self.artifacts = {}
        self.start_state = "RUNNING"
        self.released = False

    def _record(self, method, request):
        self.requests.append((method, request))
        if method in self.fail_once:
            self.fail_once.discard(method)
            raise ConnectionError("lost reply")

    def integration_list(self, request):
        self._record("integration_list", request)
        return {"generation": 3, "integrations": []}

    def integration_describe(self, request):
        self._record("integration_describe", request)
        return {"integration": {"id": request["integration_id"], "actions": self.actions}}

    def integration_start(self, request):
        self._record("integration_start", request)
        op = self.starts.setdefault(request["request_key"], f"op-{len(self.starts)}")
        return {"operation_id": op, "state": "STARTING"}

    def integration_status(self, request):
        self._record("integration_status", request)
        if "action_id" in request:
            action, params = self.calls[request["action_id"]]
            if action == "fail":
                return {"state": "ERROR", "error": "action_failed", "result": {}}
            return {"state": "SUCCEEDED", "error": None, "result": self.result(action, params)}
        return {"operation_id": request["operation_id"], "state": self.start_state,
                "error": "process_exited" if self.start_state == "ERROR" else None,
                "released": self.released}

    def result(self, action, params):
        if action == "capture":
            self.artifacts["iq.bin"] = np.arange(params["n"], dtype=np.complex64).tobytes()
            return {"artifact": {"name": "iq.bin", "dtype": "complex64", "shape": [params["n"]]}}
        if action == "dump":
            self.artifacts["x.json"] = json.dumps({"ok": 1}).encode()
            return {"returncode": 0, "artifact": {"name": "x.json", "format": "json"}}
        return {"action": action, "params": params}

    def integration_call(self, request):
        self._record("integration_call", request)
        action_id = f"a-{request['request_key']}"
        self.calls[action_id] = (request["action"], request["parameters"])
        return {"action_id": action_id, "state": "QUEUED"}

    def integration_fetch(self, request):
        self._record("integration_fetch", request)
        data = self.artifacts[request["artifact"]]
        chunk = data[request["offset"]:request["offset"] + min(request["limit"], 1000)]
        return {"data": base64.b64encode(chunk).decode(),
                "eof": request["offset"] + len(chunk) >= len(data)}

    def integration_stop(self, request):
        self._record("integration_stop", request)
        self.released = True
        return {"operation_id": request["operation_id"], "state": "STOPPING"}


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(integrations, "POLL_S", 0)


def test_lifecycle_config_actions_and_artifacts():
    radio = FakeRadio()
    app = App(radio, "org.example.app", "receive", rate=1)
    app.band = 41
    assert app.band == 41
    with pytest.raises(AttributeError):
        app.status = 1

    with app:
        start = next(r for m, r in radio.requests if m == "integration_start")
        assert start["configuration"] == {"rate": 1, "band": 41} and start["generation"] == 3
        with pytest.raises(AttributeError):
            app.band = 7
        assert app.health(x=1) == {"action": "health", "params": {"x": 1}}
        iq = app.capture(n=600)
        assert iq.dtype == np.complex64 and np.array_equal(iq, np.arange(600, dtype=np.complex64))
        assert app.dump() == {"returncode": 0, "artifact": {"ok": 1}}
        with pytest.raises(AttributeError):
            app.not_declared
        with pytest.raises(IntegrationError, match="action_failed"):
            app.call("fail")
    assert radio.released
    assert all(r["limit"] == integrations.MAX_FETCH_BYTES
               for m, r in radio.requests if m == "integration_fetch")


def test_request_keys_reused_on_retry():
    radio = FakeRadio(fail_once={"integration_start", "integration_call"})
    app = App(radio, "org.example.app", "receive")
    app.start()
    app.call("health")
    for method in ("integration_start", "integration_call"):
        keys = [r["request_key"] for m, r in radio.requests if m == method]
        assert len(keys) == 2 and keys[0] == keys[1]
    assert len(radio.starts) == 1


def test_start_failure_raises_error_code():
    radio = FakeRadio()
    radio.start_state = "ERROR"
    with pytest.raises(IntegrationError) as err:
        App(radio, "org.example.app", "receive").start()
    assert err.value.code == "process_exited"


def test_oai_subclasses_and_aliases():
    radio = FakeRadio()
    gnb = OaiGnb(radio)
    gnb.start_cell()
    assert radio.requests[-2][1]["profile"] == "gnb"
    assert gnb.load_l1_plugin(stage="pre_fft", c_code="int x;")["params"]["stage"] == "pre_fft"
    gnb.stop_cell()
    ue = OaiUe(FakeRadio())
    ue.attach(wait=False)
    assert ue._start["integration_id"] == "org.remoterf.oai" and ue._start["profile"] == "ue"
    ue.detach()


class Refused(Exception):
    """Shape of RemoteRFProtocolError for a server-side integration refusal."""

    def __init__(self, code):
        super().__init__("application integrations are disabled")
        self.details = {"integration_code": code}


def test_server_refusal_becomes_integration_error_without_retry():
    radio = FakeRadio()

    def refuse(request):
        radio._record("integration_start", request)
        raise Refused("integration_disabled")

    radio.integration_start = refuse
    with pytest.raises(IntegrationError) as caught:
        OaiGnb(radio).start_cell(timeout_s=1)
    assert caught.value.code == "integration_disabled"
    assert "application integrations are disabled" in str(caught.value)
    assert [m for m, _ in radio.requests].count("integration_start") == 1


def test_refusal_on_status_poll_is_mapped_too():
    radio = FakeRadio()
    app = App(radio, "org.example.fake", "test")
    app.start(timeout_s=1)

    def refuse(request):
        raise Refused("unknown_operation")

    radio.integration_status = refuse
    with pytest.raises(IntegrationError) as caught:
        app.status()
    assert caught.value.code == "unknown_operation"


class FakePlutoRoot:
    """Shape of v1 adi.Pluto(token): has token, no integration_* attributes."""

    def __init__(self, token="pluto-tok", *, virtual=False):
        self.token = token
        self.virtual = virtual


def test_app_works_on_v1_pluto_root_via_dynamic_v2_session(monkeypatch):
    fake_radio = FakeRadio()
    opened = []

    class FakeV2Transport:
        def __init__(self, *, token):
            self.token = token
            self.closed = []

        def get_schema(self, token, *, include_integrations=False):
            assert include_integrations is True
            body = {
                "schema_version": "2.0",
                "device_type": "adalm_pluto",
                "client_class": "Pluto",
                "driver_version": "0.0.5",
                "native_api": {"family": "pyadi-iio"},
                "objects": [{"python_path": "adi.Pluto", "kind": "remote_handle"}],
                "methods": [],
            }
            import hashlib

            canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
            return {**body, "schema_hash": "sha256:" + hashlib.sha256(canonical.encode()).hexdigest()}

        def open_session(self, token, schema_hash):
            opened.append((token, schema_hash))
            return {"session_id": "pluto-sess", "device_handle": "pluto-root"}

        def invoke(self, session_id, handle, method, args, *, overload_id):
            assert (session_id, handle, overload_id) == ("pluto-sess", "pluto-root", "request")
            return getattr(fake_radio, method)(args["request"]), {}

        def close_session(self, session_id):
            self.closed.append(session_id)
            return True

    transports = []

    def make_transport(*, token):
        t = FakeV2Transport(token=token)
        transports.append(t)
        return t

    import importlib

    monkeypatch.setattr(
        importlib.import_module("remoterf.core.dynamic_v2_transport"),
        "DynamicV2Transport",
        make_transport,
    )

    pluto = FakePlutoRoot("pluto-tok")
    app = App(pluto, "org.example.pluto_app", "rx", rate=2_000_000)
    with app:
        assert app.health(ping=1) == {"action": "health", "params": {"ping": 1}}
        iq = app.capture(n=32)
        assert iq.dtype == np.complex64 and len(iq) == 32
    assert len(opened) == 1 and opened[0][0] == "pluto-tok"
    assert fake_radio.released is True
    assert transports[0].closed == ["pluto-sess"]


def test_app_rejects_virtual_pluto_root():
    with pytest.raises(IntegrationError) as caught:
        App(FakePlutoRoot("virt", virtual=True), "org.example.pluto_app", "rx").start()
    assert caught.value.code == "unsupported_device"


def test_fetch_idl_keeps_v1_driver_for_pluto_integration_only_v2_schema(monkeypatch):
    import importlib
    from remoterf.common.grpc import grpc_pb2
    from remoterf.common.utils import map_arg
    from remoterf.drivers import dynamic_device

    monkeypatch.setattr(
        importlib.import_module("remoterf.drivers.dynamic_v2"),
        "fetch_schema_v2",
        lambda token: {
            "schema_version": "2.0",
            "device_type": "adalm_pluto",
            "client_class": "Pluto",
            "native_api": {"family": "pyadi-iio"},
            "schema_hash": "sha256:v2pluto",
        },
    )
    calls = []

    def fake_rpc(*, function_name, args, connection=None):
        calls.append(function_name)
        v1 = {"schema_version": "1.0", "device_type": "adalm_pluto", "schema_hash": "sha256:v1pluto"}
        return grpc_pb2.GenericRPCResponse(results={"schema": map_arg(json.dumps(v1))})

    monkeypatch.setattr(importlib.import_module("remoterf.core.grpc_client"), "rpc_client", fake_rpc)
    fetched = dynamic_device.fetch_idl(token="pluto-tok", prefer_v2=True)
    assert fetched["schema_version"] == "1.0"
    assert fetched["schema_hash"] == "sha256:v1pluto"
    assert calls == ["IDL:get_drivers"]
