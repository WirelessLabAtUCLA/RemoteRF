"""Host-attached PoE Pluto integration binding, gating, authority, fetch bounds, and startup recovery."""
from __future__ import annotations

import base64
import json
import sys
import threading
import types
from pathlib import Path
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock

import pytest

sys.modules.setdefault("adi", types.ModuleType("adi"))

from remoterf_device_core.drivers.adalm_pluto import poe
from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts
from remoterf_device_core.drivers.adalm_pluto.pluto_schema import PlutoSchema, build_pluto_schema_v2
from remoterf_device_core.hardware_access import AccessTable
from remoterf_device_core.integrations import IntegrationError, Manifest, Registry
from remoterf_device_core.integrations.artifacts import MAX_FETCH_BYTES
from remoterf_device_core.integrations.controller import Controller, initialize
from remoterf_device_core.integrations.deployment import Configuration
from remoterf_device_core.integrations.ownership import Journal
from remoterf_device_core.integrations.runtime import Runtime
from remoterf_device_core.integrations.wire import INTEGRATION_METHODS
from remoteRF_host.common.grpc import grpc_pb2
from remoteRF_host.common.utils import map_arg, unmap_arg
from remoteRF_host.server import device_manager as dm
from remoteRF_host.server import dynamic_v2 as v2
from remoteRF_host.server import dynamic_v2_bridge as bridge
from test_native_lifetime import until

SERIAL = "104473b80a160019efff2c005a01be9b75"
IP = "192.168.4.114"


class FakeScope:
    def __init__(self, owner):
        self.owner = owner
        self.released = True
        self.closed = False

    def resources_released(self):
        return self.released

    def resource_failure(self):
        return None

    def stop(self, timeout=5.0):
        self.released = True
        return True

    def close(self):
        self.closed = True

    def launch(self, *args, **kwargs):
        raise AssertionError("not expected in fake scope")

    def snapshot(self):
        return []

    def log_tail(self, *args, **kwargs):
        return ""


class FakeSupervisor:
    def __init__(self):
        self.scopes = {}
        self.closed = False

    def create(self, owner, **limits):
        scope = FakeScope(owner)
        self.scopes[owner] = scope
        return scope

    def describe(self):
        return {"owners": list(self.scopes)}

    def reopen(self, owner):
        return self.scopes[owner]

    def close(self):
        self.closed = True

    def disconnect(self):
        pass


class FakePoePluto:
    """Fake PoePluto tracking context release vs PoE power-down ordering."""

    def __init__(self, *, serial=SERIAL, ip=IP, events=None, fail_power_down=None, report_power_off_failed=False):
        self._serial = serial
        self._ip = ip
        self.uri = f"ip:{ip}"
        self._pluto = object()
        self.powered = True
        self._power_off_failed = False
        self.events = events if events is not None else []
        self._fail_power_down = fail_power_down
        self._report_power_off_failed = report_power_off_failed
        self.release_calls = 0
        self.power_down_calls = 0

    @property
    def power_state(self):
        return "on" if self.powered else "standby"

    def release_context(self):
        self.release_calls += 1
        self._pluto = None
        self.events.append("release_context")

    def power_down(self):
        self.power_down_calls += 1
        self.events.append("power_down")
        self._pluto = None
        if self._fail_power_down is not None:
            self._power_off_failed = True
            raise self._fail_power_down
        if self._report_power_off_failed:
            self._power_off_failed = True
            return
        self.powered = False

    close = power_down


class FakePlutoInventory:
    """Inventory schema returning standby fake PoePluto sessions with lockouts."""

    device = None
    lockout_bypass = False

    def __init__(
        self,
        init,
        *,
        events=None,
        fail_power_down=None,
        report_power_off_failed=False,
        schema_v2=None,
    ):
        self._inventory = dict(init)
        self._lockouts = PlutoSchema()._lockouts
        self._freq_limits = None
        self._events = events if events is not None else []
        self._fail_power_down = fail_power_down
        self._report_power_off_failed = report_power_off_failed
        self._schema_v2 = schema_v2
        self.created_sessions = []
        self.reset_calls = 0
        self.prepare_calls = 0

    def configure_lockouts(self, cfg):
        self._lockouts = dict(cfg) if cfg is not None else None

    def get_idl_v2(self):
        return self._schema_v2 if self._schema_v2 is not None else build_pluto_schema_v2()

    def reset_for_next_holder(self):
        self.reset_calls += 1
        self._events.append("reset_for_next_holder")

    def prepare_for_holder(self):
        self.prepare_calls += 1
        self._events.append("prepare_for_holder")

    def create_session_schema(self):
        self._events.append("create_session_schema")
        live = Mock()
        dev = FakePoePluto(
            serial=self._inventory["serial"],
            ip=self._inventory["ip"],
            events=self._events,
            fail_power_down=self._fail_power_down,
            report_power_off_failed=self._report_power_off_failed,
        )
        if self.created_sessions:
            dev.powered = False
            dev._pluto = None
        live.device = dev
        live._inventory = dict(self._inventory)
        live._lockouts = None

        def configure(cfg):
            live._lockouts = dict(cfg) if cfg is not None else None

        live.configure_lockouts.side_effect = configure
        live.build_session_metadata_v2.return_value = {
            "device_type": "adalm_pluto",
            "driver_version": "0.0.5",
            "hardware_profile": "adalm_pluto",
        }
        live.clear_active_frequencies.side_effect = lambda: None

        def close():
            if live.device is not None:
                live.device.close()
                live.device = None

        live.close_native_device.side_effect = close
        self.created_sessions.append(live)
        return live


def _make_host_pluto_rig(
    tmp_path,
    monkeypatch,
    *,
    gid=101,
    lockouts=None,
    fail_power_down=None,
    report_power_off_failed=False,
    schema_v2=None,
    with_controller=False,
    adapter_factory=None,
    granted_tags=("SIDECAR",),
):
    init = {
        "serial": SERIAL,
        "poe": True,
        "ip": IP,
        "poe_port": "ether2",
        **(lockouts or {}),
    }
    events = []
    inventory = FakePlutoInventory(
        init,
        events=events,
        fail_power_down=fail_power_down,
        report_power_off_failed=report_power_off_failed,
        schema_v2=schema_v2,
    )
    if lockouts:
        inventory.configure_lockouts(parse_lockouts(init))

    manager = v2.SessionManager()
    access = AccessTable()
    journal = Journal(tmp_path / "journal")
    access.configure({gid: f"adalm_pluto:serial:{SERIAL}"}, journal)
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "resolve_gid_for_token", lambda token: gid)
    monkeypatch.setattr(v2, "token_matches_device", lambda *args: True)

    ctx_state = {
        "schema": inventory,
        "dtype": "adalm_pluto",
        "epoch": 1,
        "reservation_tag": "holder-a",
        "blocked_tags": (),
        "granted_tags": tuple(granted_tags),
    }
    monkeypatch.setattr(v2, "get_local_device_context", lambda _gid: dict(ctx_state))

    supervisor = None
    controller = None
    definition = None
    registry = None
    if with_controller:
        definition = Manifest.from_dict(dict(
            id="org.example.pluto_sidecar",
            version="1.0.0",
            contract_version="0.1",
            factory="test_host_pluto_adapter:create",
            device_types=["adalm_pluto"],
            profiles=["rx"],
            actions=["produce"],
        ))
        registry = Registry([definition], enabled={str(gid): [definition.integration_id]})
        config = Configuration(
            registry=registry,
            enabled=True,
            devices={gid: {"device_type": "adalm_pluto", "serial": SERIAL, "physical_id": f"adalm_pluto:serial:{SERIAL}"}},
        )
        records = {gid: {"TYPE": "adalm_pluto", "INIT": init}}
        supervisor = FakeSupervisor()
        controller = Controller(
            config,
            state_dir=tmp_path / "state",
            journal=journal,
            supervisor=supervisor,
            device_contexts=config.device_contexts(records),
        )
        if adapter_factory is not None:
            monkeypatch.setattr(registry, "create", adapter_factory)
        manager.integrations = controller

    session = manager.open(dm.make_host_bridge_token(gid))
    return SimpleNamespace(
        gid=gid,
        manager=manager,
        session=session,
        inventory=inventory,
        access=access,
        journal=journal,
        supervisor=supervisor,
        controller=controller,
        definition=definition,
        registry=registry,
        events=events,
        init=init,
        ctx_state=ctx_state,
    )


def _request_for(session, method, payload=None):
    return grpc_pb2.InvokeRequest(
        session_id=session.session_id,
        handle=session.root_handle,
        method=method,
        overload_id="request",
        args=[grpc_pb2.NamedValue(
            name="request",
            value=grpc_pb2.DynamicValue(json_value=json.dumps(payload if payload is not None else {})),
        )],
    )


def test_host_pluto_binding_release_keeps_power_and_restore_powers_off_first(tmp_path, monkeypatch):
    rig = _make_host_pluto_rig(
        tmp_path,
        monkeypatch,
        lockouts={"tx_min_freq": 2.4e9, "tx_max_freq": 2.45e9, "tx_max_gain_db": -12},
    )
    try:
        original_dev = rig.session.schema.device
        original_gen = rig.session.handles[rig.session.root_handle].generation
        alive = {"app": False}
        seen_ctx = []
        adapter = Mock()
        adapter.validate.side_effect = lambda profile, cfg: cfg
        adapter.start.side_effect = lambda *args: alive.update(app=True)
        adapter.stop.side_effect = lambda: alive.update(app=False)
        adapter.status.side_effect = lambda: {"ready": alive["app"]}
        registry = Mock()
        registry.validate_start.side_effect = lambda *args, **kwargs: kwargs["configuration"]
        registry.create.side_effect = lambda iid, ctx: seen_ctx.append(ctx) or adapter

        runtime = Runtime(registry, workers=1, capacity=4)
        binding = rig.manager.integration_binding(
            rig.session.session_id,
            work_dir=tmp_path,
            resources_released=lambda: not alive["app"],
        )
        try:
            op = runtime.start(binding, "org.example.pluto", "rx", {}, request_key="k1")["operation_id"]
            until(lambda: runtime.status(binding, op)["state"] == "RUNNING")

            assert original_dev.release_calls == 1
            assert original_dev.power_down_calls == 0
            assert original_dev.powered is True
            assert original_dev._pluto is None
            assert rig.session.schema.device is None
            assert rig.session.handles[rig.session.root_handle].value is None

            assert len(seen_ctx) == 1
            assert seen_ctx[0].device_type == "adalm_pluto"
            assert seen_ctx[0].selector == {"serial": SERIAL, "uri": f"ip:{IP}"}
            assert isinstance(seen_ctx[0].device_limits, MappingProxyType)
            assert seen_ctx[0].device_limits["tx_max_gain_db"] == -12.0

            rig.events.clear()
            runtime.stop(binding, op)
            until(lambda: runtime.status(binding, op)["released"])

            assert original_dev.power_down_calls == 1
            assert original_dev.powered is False
            assert rig.events == ["power_down", "create_session_schema"]
            assert rig.session.schema.device is not original_dev
            assert rig.session.schema.device.power_state == "standby"
            assert rig.session.schema._lockouts == rig.inventory._lockouts
            assert rig.session.handles[rig.session.root_handle].generation > original_gen
            assert rig.journal.records() == {}
        finally:
            runtime.shutdown()
            until(lambda: all(r["released"] and not r["cleanup"] for r in runtime._operations.values()))
            runtime.close()
    finally:
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        rig.journal.close()


@pytest.mark.parametrize("mode", ["raises", "flag"])
def test_host_pluto_restore_power_off_failure_leaves_owner_unresolved(tmp_path, monkeypatch, mode):
    rig = _make_host_pluto_rig(
        tmp_path,
        monkeypatch,
        fail_power_down=OSError("switch down") if mode == "raises" else None,
        report_power_off_failed=(mode == "flag"),
    )
    try:
        alive = {"app": False}
        adapter = Mock()
        adapter.validate.side_effect = lambda profile, cfg: cfg
        adapter.start.side_effect = lambda *args: alive.update(app=True)
        adapter.stop.side_effect = lambda: alive.update(app=False)
        adapter.status.side_effect = lambda: {"ready": alive["app"]}
        registry = Mock()
        registry.validate_start.side_effect = lambda *args, **kwargs: kwargs["configuration"]
        registry.create.return_value = adapter

        runtime = Runtime(registry, workers=1, capacity=4)
        binding = rig.manager.integration_binding(
            rig.session.session_id,
            work_dir=tmp_path,
            resources_released=lambda: not alive["app"],
        )
        try:
            op = runtime.start(binding, "org.example.pluto", "rx", {}, request_key="k1")["operation_id"]
            until(lambda: runtime.status(binding, op)["state"] == "RUNNING")
            rig.events.clear()
            runtime.stop(binding, op)
            until(lambda: not runtime._operations[op]["cleanup"])

            snap = runtime.status(binding, op)
            assert snap["released"] is False
            assert snap["error"] == "recovery_required"
            assert rig.events and set(rig.events) == {"power_down"}  # only power-off retries, never rebuilt native schema
            assert f"adalm_pluto:serial:{SERIAL}" in rig.journal.records()
        finally:
            runtime.shutdown()
            until(lambda: all(not r["cleanup"] for r in runtime._operations.values()))
            with pytest.raises(IntegrationError) as caught:
                runtime.close()
            assert caught.value.code == "recovery_required"
    finally:
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        rig.journal.close()


def test_host_configured_poe_pluto_round_trip_and_fetch_bounds(tmp_path, monkeypatch):
    payload_bytes = bytes((i * 37) % 256 for i in range(MAX_FETCH_BYTES))
    contexts = []

    class ArtifactAdapter:
        def __init__(self, ctx):
            self.ctx = ctx
            contexts.append(ctx)

        def validate(self, profile, cfg):
            return cfg

        def start(self, profile, cfg):
            return None

        def status(self):
            return {"ready": True}

        def call(self, action, params):
            target = self.ctx.work_dir / "artifacts" / "slot.bin"
            target.write_bytes(payload_bytes)
            return {"artifact": {"name": "slot.bin", "format": "bytes"}}

        def stop(self):
            return None

    rig = _make_host_pluto_rig(
        tmp_path,
        monkeypatch,
        lockouts={"tx_max_gain_db": -15},
        with_controller=True,
        adapter_factory=lambda iid, ctx: ArtifactAdapter(ctx),
    )
    monkeypatch.setattr(v2, "session_manager", rig.manager)
    monkeypatch.setattr(bridge, "session_manager", rig.manager)

    def send_bridge(method, payload=None):
        req = _request_for(rig.session, method, payload)
        res = bridge.run_bridge(
            operation="Invoke",
            gid=rig.gid,
            args={"wire": map_arg(req.SerializeToString())},
        )
        return grpc_pb2.InvokeResponse.FromString(unmap_arg(res["wire"]))

    try:
        assert rig.session.capabilities["application_integrations"] == {
            "contract_version": "0.1",
            "enabled": True,
            "reason": None,
        }

        listed = json.loads(send_bridge("integration_list", {}).result.json_value)
        assert listed["enabled"] is True
        assert [row["id"] for row in listed["integrations"]] == [rig.definition.integration_id]

        described = json.loads(send_bridge("integration_describe", {
            "integration_id": rig.definition.integration_id,
        }).result.json_value)
        assert described["availability"]["enabled"] is True
        assert described["integration"]["id"] == rig.definition.integration_id

        started = json.loads(send_bridge("integration_start", {
            "integration_id": rig.definition.integration_id,
            "profile": "rx",
            "configuration": {},
            "request_key": "start-1",
            "generation": listed["generation"],
        }).result.json_value)
        op_id = started["operation_id"]

        until(lambda: json.loads(send_bridge("integration_status", {"operation_id": op_id}).result.json_value)["state"] == "RUNNING")
        assert contexts[0].selector == {"serial": SERIAL, "uri": f"ip:{IP}"}
        assert contexts[0].device_limits["tx_max_gain_db"] == -15.0

        called = json.loads(send_bridge("integration_call", {
            "operation_id": op_id,
            "action": "produce",
            "parameters": {},
            "request_key": "act-1",
        }).result.json_value)
        until(lambda: json.loads(send_bridge("integration_status", {
            "operation_id": op_id,
            "action_id": called["action_id"],
        }).result.json_value)["state"] == "SUCCEEDED")

        # Max fetch size (384 KiB raw -> 524,288 base64 chars) succeeds in one call.
        fetched_resp = send_bridge("integration_fetch", {
            "operation_id": op_id,
            "artifact": "slot.bin",
            "offset": 0,
            "limit": MAX_FETCH_BYTES,
        })
        assert not fetched_resp.error.code
        fetched = json.loads(fetched_resp.result.json_value)
        assert fetched["eof"] is True
        assert fetched["size"] == MAX_FETCH_BYTES
        assert len(fetched["data"]) == 524288
        assert base64.b64decode(fetched["data"]) == payload_bytes

        # Exceeding MAX_FETCH_BYTES fails cleanly with invalid_request.
        too_big = send_bridge("integration_fetch", {
            "operation_id": op_id,
            "artifact": "slot.bin",
            "offset": 0,
            "limit": MAX_FETCH_BYTES + 1,
        })
        assert too_big.error.code == "RemoteRFProtocolError"
        assert json.loads(too_big.error.details_json)["integration_code"] == "invalid_request"

        send_bridge("integration_stop", {"operation_id": op_id})
        until(lambda: json.loads(send_bridge("integration_status", {"operation_id": op_id}).result.json_value)["released"])
    finally:
        rig.controller.shutdown()
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        rig.controller.close()


@pytest.mark.parametrize("case,dtype,root_type,init,configured_gid,expected_code", [
    ("usrp", "usrp", "uhd.usrp.MultiUSRP", {"serial": "31A2B3C"}, 101, "unsupported_host"),
    ("usrp_phaser", "usrp_phaser", "uhd.usrp.MultiUSRP", {"serial": "31A2B3C"}, 101, "unsupported_host"),
    ("adalm_pluto_mimo", "adalm_pluto_mimo", "adi.Pluto", {"serial": SERIAL, "poe": True, "ip": IP}, 101, "unsupported_host"),
    ("pluto_phaser", "pluto_phaser", "adi.Pluto", {"serial": SERIAL, "poe": True, "ip": IP}, 101, "unsupported_host"),
    ("usb_pluto", "adalm_pluto", "adi.Pluto", {"serial": SERIAL}, 101, "unsupported_host"),
    ("unconfigured_poe_pluto", "adalm_pluto", "adi.Pluto", {"serial": SERIAL, "poe": True, "ip": IP}, 999, "unsupported_host"),
])
def test_host_invoke_gating_refuses_non_configured_and_unsupported_devices(
    tmp_path, monkeypatch, case, dtype, root_type, init, configured_gid, expected_code
):
    schema_v2 = build_pluto_schema_v2()
    if root_type != "adi.Pluto":
        schema_v2["device_type"] = dtype
        schema_v2["objects"][0]["python_path"] = root_type
        for item in schema_v2["methods"]:
            item["owner"] = root_type

    journal = Journal(tmp_path / "journal")
    supervisor = FakeSupervisor()
    config = Configuration(
        enabled=True,
        devices={configured_gid: {"device_type": "adalm_pluto", "serial": SERIAL, "physical_id": f"adalm_pluto:serial:{SERIAL}"}},
    )
    manager = v2.SessionManager()
    manager.integrations = Controller(config, state_dir=tmp_path / "state", journal=journal, supervisor=supervisor)

    live = Mock()
    live.device = FakePoePluto() if init.get("poe") else SimpleNamespace(uri="usb:1.2.3")
    live._inventory = dict(init)
    live._lockouts = None
    live.build_session_metadata_v2.return_value = {"device_type": dtype, "driver_version": "0.0.5"}
    live.close_native_device.side_effect = lambda: None
    inv = Mock()
    inv.device = None
    inv._inventory = dict(init)
    inv._lockouts = None
    inv._freq_limits = None
    inv.get_idl_v2.return_value = schema_v2
    inv.create_session_schema.return_value = live

    gid = 101
    access = AccessTable()
    if case != "unconfigured_poe_pluto" and init.get("poe") and dtype == "adalm_pluto":
        access.configure({gid: f"adalm_pluto:serial:{SERIAL}"}, journal)
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "resolve_gid_for_token", lambda token: gid)
    monkeypatch.setattr(v2, "token_matches_device", lambda *args: True)
    monkeypatch.setattr(
        v2,
        "get_local_device_context",
        lambda _gid: {"schema": inv, "dtype": dtype, "granted_tags": ("*",)},
    )

    try:
        if dtype == "adalm_pluto":
            with pytest.raises(v2.RemoteRFProtocolError, match="does not publish schema v2"):
                manager.open(dm.make_host_bridge_token(gid))
            inv.create_session_schema.assert_not_called()
            return

        session = manager.open(dm.make_host_bridge_token(gid))
        assert session.capabilities["application_integrations"] == {
            "contract_version": "0.1",
            "enabled": False,
            "reason": "unsupported_host",
        }
        for method in INTEGRATION_METHODS:
            with pytest.raises(v2.RemoteRFProtocolError) as caught:
                manager.invoke(session.session_id, session.root_handle, method, {"request": {}})
            assert caught.value.details["integration_code"] == expected_code, (case, method)
    finally:
        manager.close_all()
        until(lambda: not manager._closing_sessions)
        manager.integrations.close()


def test_host_blocked_sidecar_tag_refused_before_dispatch(tmp_path, monkeypatch):
    # Use a test-only _TaggedSchema copy with +SIDECAR policy tag (do not alter pluto_schema.py).
    from remoterf_device_core.idl.v2 import _TaggedSchema, get_schema_tags

    base_schema = build_pluto_schema_v2()
    base_tags = get_schema_tags(base_schema)
    sidecar_tags = {
        ("adi.Pluto", name): tuple(dict.fromkeys((*base_tags.get(("adi.Pluto", name), ()), "+SIDECAR")))
        for name in INTEGRATION_METHODS
    }
    schema_with_sidecar = _TaggedSchema(dict(base_schema), sidecar_tags)

    rig = _make_host_pluto_rig(
        tmp_path,
        monkeypatch,
        schema_v2=schema_with_sidecar,
        with_controller=True,
    )
    monkeypatch.setattr(v2, "session_manager", rig.manager)
    monkeypatch.setattr(bridge, "session_manager", rig.manager)
    dispatch_spy = Mock(wraps=rig.controller.dispatch)
    monkeypatch.setattr(rig.controller, "dispatch", dispatch_spy)

    try:
        # Default-deny: ungranted +SIDECAR refuses before dispatch even with empty blocked_tags.
        rig.session.blocked_tags = ()
        rig.session.granted_tags = ()
        req = _request_for(rig.session, "integration_list", {})
        resp = grpc_pb2.InvokeResponse.FromString(unmap_arg(bridge.run_bridge(
            operation="Invoke",
            gid=rig.gid,
            args={"wire": map_arg(req.SerializeToString())},
        )["wire"]))
        assert resp.error.code == "RemoteRFPolicyError"
        assert "+SIDECAR" in resp.error.message
        dispatch_spy.assert_not_called()

        # Master bypass overrides default-deny.
        resp_bypass = grpc_pb2.InvokeResponse.FromString(unmap_arg(bridge.run_bridge(
            operation="Invoke",
            gid=rig.gid,
            args={"wire": map_arg(req.SerializeToString())},
            master_bypass=True,
        )["wire"]))
        assert not resp_bypass.error.code
        assert dispatch_spy.call_count == 1

        # Grant-level empty granted_tags (passed via bridge) refuses even if session had grant.
        rig.session.granted_tags = ("SIDECAR",)
        dispatch_spy.reset_mock()
        resp_grant = grpc_pb2.InvokeResponse.FromString(unmap_arg(bridge.run_bridge(
            operation="Invoke",
            gid=rig.gid,
            args={"wire": map_arg(req.SerializeToString())},
            granted_tags=(),
        )["wire"]))
        assert resp_grant.error.code == "RemoteRFPolicyError"
        dispatch_spy.assert_not_called()

        # Stock TX tag blocks integration_start while still allowing integration_list when SIDECAR is granted.
        rig.session.blocked_tags = ("TX",)
        rig.session.granted_tags = ("SIDECAR",)
        resp_list = grpc_pb2.InvokeResponse.FromString(unmap_arg(bridge.run_bridge(
            operation="Invoke",
            gid=rig.gid,
            args={"wire": map_arg(req.SerializeToString())},
        )["wire"]))
        assert not resp_list.error.code
        start_req = _request_for(rig.session, "integration_start", {
            "integration_id": rig.definition.integration_id,
            "profile": "rx",
            "configuration": {},
            "request_key": "blocked-tx",
            "generation": 1,
        })
        resp_start = grpc_pb2.InvokeResponse.FromString(unmap_arg(bridge.run_bridge(
            operation="Invoke",
            gid=rig.gid,
            args={"wire": map_arg(start_req.SerializeToString())},
        )["wire"]))
        assert resp_start.error.code == "RemoteRFPolicyError"
        assert "TX" in resp_start.error.message
    finally:
        rig.controller.shutdown()
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        rig.controller.close()


@pytest.mark.parametrize("trigger", ["end_reservation", "holder_change"])
def test_host_reservation_end_and_holder_change_stop_sidecar(tmp_path, monkeypatch, trigger):
    gid = 7301
    init = {"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"}
    events = []
    inventory = FakePlutoInventory(init, events=events)

    access = AccessTable()
    journal = Journal(tmp_path / "journal")
    access.configure({gid: f"adalm_pluto:serial:{SERIAL}"}, journal)

    definition = Manifest.from_dict(dict(
        id="org.example.pluto_sidecar",
        version="1.0.0",
        contract_version="0.1",
        factory="test_host_pluto_adapter:create",
        device_types=["adalm_pluto"],
        profiles=["rx"],
        actions=["health"],
    ))
    registry = Registry([definition], enabled={str(gid): [definition.integration_id]})
    config = Configuration(
        registry=registry,
        enabled=True,
        devices={gid: {"device_type": "adalm_pluto", "serial": SERIAL, "physical_id": f"adalm_pluto:serial:{SERIAL}"}},
    )
    supervisor = FakeSupervisor()
    controller = Controller(
        config,
        state_dir=tmp_path / "state",
        journal=journal,
        supervisor=supervisor,
        device_contexts=config.device_contexts({gid: {"TYPE": "adalm_pluto", "INIT": init}}),
    )

    stopped_ev = threading.Event()
    adapter = Mock()
    adapter.validate.side_effect = lambda p, c: c
    adapter.status.return_value = {"ready": True}
    adapter.stop.side_effect = lambda: stopped_ev.set()
    monkeypatch.setattr(registry, "create", lambda iid, ctx: adapter)

    manager = v2.SessionManager()
    manager.integrations = controller

    monkeypatch.setattr(dm, "hardware_access", access)
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "session_manager", manager)

    # Wire real device_manager state & reservation-end callback for this isolated gid.
    st = dm._DeviceState(
        schema=inventory,
        name="host-pluto",
        ident=SERIAL,
        dtype="adalm_pluto",
        init=init,
        epoch=1,
        reservation_tag="holder-a",
        granted_tags=("SIDECAR",),
    )
    monkeypatch.setitem(dm._devices, gid, st)
    cb = lambda ended_gid: manager.close_gid(ended_gid, wait=False)
    monkeypatch.setattr(dm, "_reservation_end_callbacks", [cb])

    session = manager.open(dm.make_host_bridge_token(gid))
    original_dev = session.schema.device
    try:
        listed = manager.invoke(session.session_id, session.root_handle, "integration_list", {"request": {}})[0]
        started = manager.invoke(session.session_id, session.root_handle, "integration_start", {"request": {
            "integration_id": definition.integration_id,
            "profile": "rx",
            "configuration": {},
            "request_key": "run-1",
            "generation": listed["generation"],
        }})[0]
        op_id = started["operation_id"]
        until(lambda: manager.invoke(
            session.session_id, session.root_handle, "integration_status", {"request": {"operation_id": op_id}},
        )[0]["state"] == "RUNNING")
        assert access.blocked(gid)
        assert original_dev.powered is True and original_dev.power_down_calls == 0

        if trigger == "end_reservation":
            fut = dm.end_reservation(gid)
        else:
            fut = dm.prepare_reservation(gid, tag="holder-b")

        assert stopped_ev.wait(3.0), "sidecar stop() must run when reservation authority ends"
        until(lambda: not access.blocked(gid))
        assert original_dev.power_down_calls == 1
        assert original_dev.powered is False
        assert journal.records() == {}
        assert fut is not None
        fut.result(3.0)
        if trigger == "end_reservation":
            assert inventory.reset_calls == 1
        else:
            assert inventory.prepare_calls == 1
    finally:
        dm._reservation_hooks.pop(gid, None)
        dm._reservation_hook_counts.pop(gid, None)
        controller.shutdown()
        manager.close_all()
        until(lambda: not manager._closing_sessions)
        controller.close()


@pytest.mark.parametrize("pw_location", ["host_root", "parent_root"])
def test_host_startup_recovery_powers_off_unresolved_pluto_and_fails_closed(tmp_path, monkeypatch, pw_location):
    remoterf_root = tmp_path / "remoterf"
    host_root = remoterf_root / "host"
    host_root.mkdir(parents=True)

    pw_file = (host_root if pw_location == "host_root" else remoterf_root) / "poe_switch_password"
    pw_file.write_text("mikrotik-secret\n")

    (host_root / "devices.yml").write_text(json.dumps({
        "devices": [{
            "device_id": 101,
            "device_type": "adalm_pluto",
            "name": "pluto-101",
            "init": {"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"},
        }],
    }))
    (host_root / "integrations.json").write_text(json.dumps({
        "version": 1,
        "enabled": True,
        "devices": {
            "101": {"device_type": "adalm_pluto", "serial": SERIAL, "integrations": []},
        },
    }))
    state = host_root / "db" / "integrations"
    journal = Journal(state / "ownership")
    journal.claim(f"adalm_pluto:serial:{SERIAL}", {
        "lease": "old-lease",
        "session": "old-session",
        "generation": 1,
        "integration": "org.example.pluto_sidecar",
    })
    journal.close()

    poe_calls = []
    monkeypatch.setattr(poe, "set_poe", lambda **kw: poe_calls.append((kw["port"], kw["on"], kw["password"])))
    monkeypatch.setattr(poe.time, "sleep", lambda _: None)

    records = {
        101: {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"}},
    }
    manager = SimpleNamespace(integrations=Controller())
    access = AccessTable()
    controller = initialize(manager, access, records, host_root)
    try:
        assert poe_calls == [("ether2", False, "mikrotik-secret")]
        assert access.blocked(101)
        assert f"adalm_pluto:serial:{SERIAL}" in controller.journal.records()
    finally:
        controller.journal.close()

    # If PoE power-off fails, startup fails closed with recovery_required.
    monkeypatch.setattr(poe, "set_poe", Mock(side_effect=OSError("switch unreachable")))
    manager2 = SimpleNamespace(integrations=Controller())
    with pytest.raises(IntegrationError) as caught:
        initialize(manager2, AccessTable(), records, host_root)
    assert caught.value.code == "recovery_required"
    reopened = Journal(state / "ownership")
    assert f"adalm_pluto:serial:{SERIAL}" in reopened.records()
    reopened.close()


def test_host_absent_config_stays_disabled_without_journal_or_supervisor(tmp_path):
    manager = SimpleNamespace(integrations=Controller())
    access = AccessTable()
    controller = initialize(manager, access, {}, tmp_path)
    assert controller.config.enabled is False
    assert controller.journal is None
    assert controller.supervisor is None
    assert not (tmp_path / "db" / "integrations").exists()


def test_host_device_manager_initialize_and_reload_leaves_fenced_pluto_unopened(tmp_path, monkeypatch):
    host_root = tmp_path / "host"
    host_root.mkdir(parents=True)
    (host_root / "poe_switch_password").write_text("sw-pass\n")
    devices_path = host_root / "devices.yml"
    devices_path.write_text(json.dumps({
        "devices": [{
            "device_id": 101,
            "device_type": "adalm_pluto",
            "name": "pluto-101",
            "init": {"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"},
        }],
    }))
    (host_root / "integrations.json").write_text(json.dumps({
        "version": 1,
        "enabled": True,
        "devices": {
            "101": {"device_type": "adalm_pluto", "serial": SERIAL, "integrations": []},
        },
    }))
    state = host_root / "db" / "integrations"
    journal = Journal(state / "ownership")
    journal.claim(f"adalm_pluto:serial:{SERIAL}", {
        "lease": "old-lease",
        "session": "old-session",
        "generation": 1,
        "integration": "org.example.pluto_sidecar",
    })
    journal.close()

    poe_calls = []
    monkeypatch.setattr(poe, "set_poe", lambda **kw: poe_calls.append((kw["port"], kw["on"], kw["password"])))
    monkeypatch.setattr(poe.time, "sleep", lambda _: None)

    access = AccessTable()
    manager = v2.SessionManager()
    monkeypatch.setattr(dm, "hardware_access", access)
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "session_manager", manager)
    monkeypatch.setattr(dm, "get_host_config_dir", lambda: host_root)
    monkeypatch.setattr(dm, "_devices_yaml_path", lambda: devices_path)
    monkeypatch.setattr(dm, "_drivers_signature", lambda: ())
    monkeypatch.setattr(dm, "_load_all_drivers", lambda required: None)
    connect_calls = []
    real_connect = dm._connect_from_record

    def spy_connect(rec, *, connect=True):
        connect_calls.append(connect)
        return real_connect(rec, connect=connect)

    monkeypatch.setattr(dm, "_connect_from_record", spy_connect)
    saved_devices = dict(dm._devices)
    saved_info = dict(dm.devices_info)
    saved_ser = dict(dm.device_serialization)
    saved_sig = dm._loaded_signature
    saved_init = dm._integrations_initialized
    dm._devices.clear()
    try:
        controller = dm.initialize_integrations(host_root)
        assert poe_calls == [("ether2", False, "sw-pass")]
        assert access.blocked(101)
        assert dm.reload_devices(force=True) is True
        assert connect_calls == [False]
        assert dm.get_device(id=101) is None
        assert dm.get_configured_devices()[101]["connected"] is False
    finally:
        if manager.integrations.journal is not None:
            manager.integrations.journal.close()
        dm._devices.clear()
        dm._devices.update(saved_devices)
        dm.devices_info.clear()
        dm.devices_info.update(saved_info)
        dm.device_serialization.clear()
        dm.device_serialization.update(saved_ser)
        dm._loaded_signature = saved_sig
        dm._integrations_initialized = saved_init


def test_host_adapter_options_plumbing_and_prevalidation(tmp_path, monkeypatch):
    from remoterf_device_core.adapters import pluto_fastslot
    from remoterf_device_core.integrations import supervision
    from remoteRF_host.common.grpc.v2_codec import decode_value

    seen_contexts = []

    class DummyHostAdapter:
        def __init__(self, ctx):
            seen_contexts.append(ctx)

        def validate(self, profile, cfg):
            return cfg

        def start(self, profile, cfg):
            pass

        def status(self):
            return {"ready": True}

        def call(self, action, params):
            return {"ok": True}

        def stop(self):
            pass

    mod = types.ModuleType("host_opts_dummy_adapter")
    mod.create_adapter = DummyHostAdapter
    monkeypatch.setitem(sys.modules, "host_opts_dummy_adapter", mod)

    host_root = tmp_path / "host"
    host_root.mkdir(parents=True)
    manifest_path = host_root / "dummy.json"
    manifest_path.write_text(json.dumps({
        "id": "org.example.host_opts",
        "version": "1.0.0",
        "contract_version": "0.1",
        "factory": "host_opts_dummy_adapter:create_adapter",
        "device_types": ["adalm_pluto"],
        "profiles": ["p1"],
        "actions": ["health"],
    }))
    manifest_empty = host_root / "dummy_empty.json"
    manifest_empty.write_text(json.dumps({
        "id": "org.example.host_empty",
        "version": "1.0.0",
        "contract_version": "0.1",
        "factory": "host_opts_dummy_adapter:create_adapter",
        "device_types": ["adalm_pluto"],
        "profiles": ["p1"],
        "actions": ["health"],
    }))
    init = {
        "serial": SERIAL,
        "poe": True,
        "ip": IP,
        "poe_port": "ether2",
        "tx_min_freq": 902e6,
        "tx_max_freq": 928e6,
        "tx_max_gain_db": -10.0,
    }
    devices_path = host_root / "devices.yml"
    devices_path.write_text(json.dumps({
        "devices": [{
            "device_id": 101,
            "device_type": "adalm_pluto",
            "name": "pluto-101",
            "init": dict(init),
        }],
    }))
    fastslot_manifest = str(Path(pluto_fastslot.__file__).with_name("integration.json"))
    (host_root / "integrations.json").write_text(json.dumps({
        "version": 1,
        "enabled": True,
        "cgroup_root": str(tmp_path / "fake-cgroup"),
        "manifests": [str(manifest_path), str(manifest_empty), fastslot_manifest],
        "devices": {
            "101": {
                "device_type": "adalm_pluto",
                "serial": SERIAL,
                "integrations": ["org.example.host_opts", "org.example.host_empty", "org.remoterf.pluto_fastslot"],
            },
        },
        "adapter_options": {
            "org.example.host_opts": {"peers": ["127.0.0.0/8"], "mode": "host"},
            "org.example.undeclared": {"ignored": 1},
        },
    }))

    events = []
    inventory = FakePlutoInventory(init, events=events)
    inventory.configure_lockouts(parse_lockouts(init))

    manager = v2.SessionManager()
    access = AccessTable()
    sup = FakeSupervisor()
    monkeypatch.setattr(supervision, "CgroupSupervisor", lambda root, state: sup)
    monkeypatch.setattr(dm, "hardware_access", access)
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "session_manager", manager)
    monkeypatch.setattr(bridge, "session_manager", manager)
    monkeypatch.setattr(dm, "get_host_config_dir", lambda: host_root)
    monkeypatch.setattr(dm, "_devices_yaml_path", lambda: devices_path)
    monkeypatch.setattr(v2, "resolve_gid_for_token", lambda token: 101)
    monkeypatch.setattr(v2, "token_matches_device", lambda *args: True)
    monkeypatch.setattr(
        v2,
        "get_local_device_context",
        lambda gid: {
            "schema": inventory,
            "dtype": "adalm_pluto",
            "epoch": 1,
            "reservation_tag": "res-1",
            "granted_tags": ("SIDECAR",),
        },
    )

    saved_init = dm._integrations_initialized
    ctrl = dm.initialize_integrations(host_root)
    assert manager.integrations is ctrl

    def invoke_bridge(sess, method, payload):
        req = _request_for(sess, method, payload)
        wire_resp = bridge.run_bridge(
            operation="Invoke",
            gid=101,
            args={"wire": map_arg(req.SerializeToString())},
            granted_tags=("SIDECAR",),
        )["wire"]
        return grpc_pb2.InvokeResponse.FromString(unmap_arg(wire_resp))

    session = manager.open(dm.make_host_bridge_token(101))
    gen = session.handles[session.root_handle].generation
    try:
        # 1. Real host initialize_integrations + Dynamic v2 bridge refuses closed_loop without peers BEFORE release.
        key_b64 = base64.b64encode(bytes(32)).decode("ascii")
        cl_cfg = {
            "sample_rate": 2_000_000,
            "slot_samples": 4096,
            "slot_period_us": 10_000,
            "channels": [915_000_000],
            "tx_gain_db": -20.0,
            "rx_gain_db": 20.0,
            "max_slots": 5,
            "controller": {"host": "127.0.0.1", "port": 9999, "key_b64": key_b64},
        }
        disabled_resp = invoke_bridge(
            session,
            "integration_start",
            {
                "integration_id": "org.remoterf.pluto_fastslot",
                "profile": "closed_loop",
                "configuration": cl_cfg,
                "request_key": "cl-disabled",
                "generation": gen,
            },
        )
        assert disabled_resp.error.code == "RemoteRFProtocolError"
        assert json.loads(disabled_resp.error.details_json)["integration_code"] == "closed_loop_disabled"
        assert events == ["create_session_schema"]  # refused before native release

        # 2. Host custom adapter receives frozen Context.adapter_options through initialize_integrations + bridge Invoke.
        start_resp = invoke_bridge(
            session,
            "integration_start",
            {
                "integration_id": "org.example.host_opts",
                "profile": "p1",
                "configuration": {},
                "request_key": "host-dummy-1",
                "generation": gen,
            },
        )
        assert not start_resp.error.code, start_resp.error
        op_id = decode_value(start_resp.result)["operation_id"]
        until(lambda: decode_value(invoke_bridge(session, "integration_status", {"operation_id": op_id}).result)["state"] == "RUNNING")
        assert len(seen_contexts) == 1
        opts = seen_contexts[0].adapter_options
        assert isinstance(opts, MappingProxyType)
        assert opts["mode"] == "host"
        assert opts["peers"] == ("127.0.0.0/8",)
        with pytest.raises(TypeError):
            opts["mode"] = "mutated"

        stop_resp = invoke_bridge(session, "integration_stop", {"operation_id": op_id})
        assert not stop_resp.error.code, stop_resp.error
        until(lambda: decode_value(invoke_bridge(session, "integration_status", {"operation_id": op_id}).result)["released"])

        # 3. Adapter absent from adapter_options gets read-only empty mapping {}.
        session.schema.device.powered = True
        session.schema.device._pluto = object()
        gen2 = session.handles[session.root_handle].generation
        start_resp2 = invoke_bridge(
            session,
            "integration_start",
            {
                "integration_id": "org.example.host_empty",
                "profile": "p1",
                "configuration": {},
                "request_key": "host-dummy-2",
                "generation": gen2,
            },
        )
        assert not start_resp2.error.code, start_resp2.error
        op_id2 = decode_value(start_resp2.result)["operation_id"]
        until(lambda: decode_value(invoke_bridge(session, "integration_status", {"operation_id": op_id2}).result)["state"] == "RUNNING")
        assert len(seen_contexts) == 2
        assert isinstance(seen_contexts[1].adapter_options, MappingProxyType)
        assert dict(seen_contexts[1].adapter_options) == {}
        stop_resp2 = invoke_bridge(session, "integration_stop", {"operation_id": op_id2})
        assert not stop_resp2.error.code, stop_resp2.error
        until(lambda: decode_value(invoke_bridge(session, "integration_status", {"operation_id": op_id2}).result)["released"])
    finally:
        manager.close_all()
        until(lambda: not manager._closing_sessions)
        ctrl.shutdown()
        ctrl.close()
        dm._integrations_initialized = saved_init
