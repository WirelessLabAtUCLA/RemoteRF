"""Server Pluto integration binding, safe-park handoff, gating, and startup recovery."""
from __future__ import annotations

import json
import sys
import types
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock

import pytest

sys.modules.setdefault("adi", types.ModuleType("adi"))

from remoterf_device_core.drivers.adalm_pluto import poe
from remoterf_device_core.drivers.adalm_pluto.pluto_schema import PlutoSchema, build_pluto_schema_v2
from remoterf_device_core.hardware_access import AccessTable
from remoterf_device_core.integrations import IntegrationError, Manifest, Registry
from remoterf_device_core.integrations.deployment import Configuration
from remoterf_device_core.integrations.ownership import Gate, Journal
from remoterf_device_core.integrations.runtime import Runtime
from remoteRF_server.server import dynamic_v2 as v2
from remoteRF_server.server import integration_controller as control
from test_integration_controller import Supervisor
from test_native_lifetime import until

SERIAL = "104473b80a160019efff2c005a01be9b75"
IP = "192.168.4.101"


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

    def __init__(self, init, *, events=None, fail_power_down=None, report_power_off_failed=False):
        self._inventory = dict(init)
        self._lockouts = PlutoSchema()._lockouts
        self._events = events if events is not None else []
        self._fail_power_down = fail_power_down
        self._report_power_off_failed = report_power_off_failed
        self.created_sessions = []

    def configure_lockouts(self, cfg):
        self._lockouts = dict(cfg) if cfg is not None else None

    def get_idl_v2(self):
        return build_pluto_schema_v2()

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
            # Rebuilt post-restore sessions start in standby (powered off).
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


def _make_pluto_rig(
    tmp_path,
    monkeypatch,
    *,
    lockouts=None,
    fail_power_down=None,
    report_power_off_failed=False,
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
    )
    if lockouts:
        from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts

        inventory.configure_lockouts(parse_lockouts(init))

    manager = v2.SessionManager()
    access = AccessTable()
    journal = Journal(tmp_path / "journal")
    access.configure({101: f"adalm_pluto:serial:{SERIAL}"}, journal)
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "resolve_gid_for_token", lambda token: 101)
    monkeypatch.setattr(v2, "token_matches_device", lambda *args: True)
    monkeypatch.setattr(
        v2,
        "get_local_device_context",
        lambda gid: {"schema": inventory, "dtype": "adalm_pluto", "granted_tags": tuple(granted_tags)},
    )
    session = manager.open("pluto-tok")
    return SimpleNamespace(
        manager=manager,
        session=session,
        inventory=inventory,
        access=access,
        journal=journal,
        events=events,
        init=init,
    )


def test_pluto_binding_release_keeps_power_on_and_restore_powers_off_first(tmp_path, monkeypatch):
    rig = _make_pluto_rig(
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

            # Release dropped libiio context & schema device WITHOUT cutting PoE power.
            assert original_dev.release_calls == 1
            assert original_dev.power_down_calls == 0
            assert original_dev.powered is True
            assert original_dev._pluto is None
            assert rig.session.schema.device is None
            assert rig.session.handles[rig.session.root_handle].value is None

            # Adapter Context carried trusted selector & frozen lockouts.
            assert len(seen_ctx) == 1
            assert seen_ctx[0].device_type == "adalm_pluto"
            assert seen_ctx[0].selector == {"serial": SERIAL, "uri": f"ip:{IP}"}
            assert isinstance(seen_ctx[0].device_limits, MappingProxyType)
            assert seen_ctx[0].device_limits["tx_max_gain_db"] == -12.0

            rig.events.clear()
            runtime.stop(binding, op)
            until(lambda: runtime.status(binding, op)["released"])

            # Restore cut PoE power FIRST, then rebuilt standby session schema with lockouts.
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
def test_pluto_restore_power_off_failure_leaves_owner_unresolved(tmp_path, monkeypatch, mode):
    rig = _make_pluto_rig(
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


def test_pluto_invoke_gating_controller_context_and_tx_tags(tmp_path, monkeypatch):
    rig = _make_pluto_rig(tmp_path, monkeypatch, lockouts={"tx_max_gain_db": -20, "tx_enabled": False})
    definition = Manifest.from_dict(dict(
        id="org.example.pluto_app",
        version="1.0.0",
        contract_version="0.1",
        factory="test_pluto_adapter:create",
        device_types=["adalm_pluto"],
        profiles=["rx"],
        actions=["stats"],
    ))
    registry = Registry([definition], enabled={"101": [definition.integration_id]})
    config = Configuration(
        registry=registry,
        enabled=True,
        devices={101: {"device_type": "adalm_pluto", "serial": SERIAL, "physical_id": f"adalm_pluto:serial:{SERIAL}"}},
    )
    records = {101: {"TYPE": "adalm_pluto", "INIT": rig.init}}
    supervisor = Supervisor()
    controller = control.Controller(
        config,
        state_dir=tmp_path,
        journal=rig.journal,
        supervisor=supervisor,
        device_contexts=config.device_contexts(records),
    )
    rig.manager.integrations = controller
    contexts = []
    adapter = Mock()
    adapter.validate.side_effect = lambda p, c: c
    adapter.status.return_value = {"ready": True}
    adapter.call.return_value = {"ok": True}
    monkeypatch.setattr(registry, "create", lambda iid, ctx: contexts.append(ctx) or adapter)

    try:
        # Root type id is adi.Pluto.
        assert rig.session.handles[rig.session.root_handle].type_id == "adi.Pluto"

        listing = rig.manager.invoke(rig.session.session_id, rig.session.root_handle, "integration_list", {"request": {}})[0]
        assert listing["enabled"] is True
        assert [row["id"] for row in listing["integrations"]] == [definition.integration_id]
        assert listing["integrations"][0]["compatible"] is True
        assert listing["integrations"][0]["enabled"] is True

        # Remote request cannot inject device_limits.
        with pytest.raises(v2.RemoteRFProtocolError) as bad:
            rig.manager.invoke(rig.session.session_id, rig.session.root_handle, "integration_start", {"request": {
                "integration_id": definition.integration_id,
                "profile": "rx",
                "configuration": {},
                "request_key": "bad",
                "generation": listing["generation"],
                "device_limits": {"tx_enabled": True},
            }})
        assert bad.value.details["integration_code"] == "invalid_request"

        # TX tag blocks integration_start on Pluto while allowing integration_list.
        rig.session.blocked_tags = ("TX",)
        with pytest.raises(v2.RemoteRFPolicyError):
            rig.manager.invoke(rig.session.session_id, rig.session.root_handle, "integration_start", {"request": {
                "integration_id": definition.integration_id,
                "profile": "rx",
                "configuration": {},
                "request_key": "blocked-tx",
                "generation": listing["generation"],
            }})
        rig.session.blocked_tags = ()

        started = rig.manager.invoke(rig.session.session_id, rig.session.root_handle, "integration_start", {"request": {
            "integration_id": definition.integration_id,
            "profile": "rx",
            "configuration": {},
            "request_key": "ok",
            "generation": listing["generation"],
        }})[0]
        until(lambda: rig.manager.invoke(
            rig.session.session_id, rig.session.root_handle, "integration_status",
            {"request": {"operation_id": started["operation_id"]}},
        )[0]["state"] == "RUNNING")
        assert contexts[0].device_type == "adalm_pluto"
        assert contexts[0].selector == {"serial": SERIAL, "uri": f"ip:{IP}"}
        assert contexts[0].device_limits["tx_enabled"] is False
        assert contexts[0].device_limits["tx_max_gain_db"] == -20.0

        rig.manager.invoke(
            rig.session.session_id, rig.session.root_handle, "integration_stop",
            {"request": {"operation_id": started["operation_id"]}},
        )
        until(lambda: rig.manager.invoke(
            rig.session.session_id, rig.session.root_handle, "integration_status",
            {"request": {"operation_id": started["operation_id"]}},
        )[0]["released"])
    finally:
        controller.shutdown()
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        controller.close()


def test_pluto_sidecar_blocked_tag_refuses_all_except_stop(tmp_path, monkeypatch):
    rig = _make_pluto_rig(tmp_path, monkeypatch)
    definition = Manifest.from_dict(dict(
        id="org.example.pluto_app",
        version="1.0.0",
        contract_version="0.1",
        factory="test_pluto_adapter:create",
        device_types=["adalm_pluto"],
        profiles=["rx"],
        actions=["stats"],
    ))
    registry = Registry([definition], enabled={"101": [definition.integration_id]})
    config = Configuration(
        registry=registry,
        enabled=True,
        devices={101: {"device_type": "adalm_pluto", "serial": SERIAL, "physical_id": f"adalm_pluto:serial:{SERIAL}"}},
    )
    records = {101: {"TYPE": "adalm_pluto", "INIT": rig.init}}
    supervisor = Supervisor()
    controller = control.Controller(
        config,
        state_dir=tmp_path,
        journal=rig.journal,
        supervisor=supervisor,
        device_contexts=config.device_contexts(records),
    )
    rig.manager.integrations = controller
    adapter = Mock()
    adapter.validate.side_effect = lambda p, c: c
    adapter.status.return_value = {"ready": True}
    adapter.call.return_value = {"ok": True}
    monkeypatch.setattr(registry, "create", lambda iid, ctx: adapter)

    try:
        listing = rig.manager.invoke(
            rig.session.session_id, rig.session.root_handle, "integration_list", {"request": {}},
        )[0]
        started = rig.manager.invoke(
            rig.session.session_id,
            rig.session.root_handle,
            "integration_start",
            {"request": {
                "integration_id": definition.integration_id,
                "profile": "rx",
                "configuration": {},
                "request_key": "run-1",
                "generation": listing["generation"],
            }},
        )[0]
        op_id = started["operation_id"]
        until(lambda: rig.manager.invoke(
            rig.session.session_id, rig.session.root_handle, "integration_status",
            {"request": {"operation_id": op_id}},
        )[0]["state"] == "RUNNING")

        blocked_calls = (
            ("integration_list", {}),
            ("integration_describe", {"integration_id": definition.integration_id}),
            ("integration_start", {
                "integration_id": definition.integration_id,
                "profile": "rx",
                "configuration": {},
                "request_key": "blocked-start",
                "generation": listing["generation"],
            }),
            ("integration_status", {"operation_id": op_id}),
            ("integration_call", {
                "operation_id": op_id,
                "action": "stats",
                "parameters": {},
                "request_key": "blocked-call",
            }),
            ("integration_fetch", {
                "operation_id": op_id,
                "artifact": "sample.bin",
                "offset": 0,
            }),
        )

        # Default-deny: removing granted_tags refuses all 6 methods even with empty blocked_tags.
        rig.session.granted_tags = ()
        rig.session.blocked_tags = ()
        for method_name, req in blocked_calls:
            with pytest.raises(v2.RemoteRFPolicyError) as caught:
                rig.manager.invoke(
                    rig.session.session_id,
                    rig.session.root_handle,
                    method_name,
                    {"request": req},
                )
            assert str(caught.value) == (
                f"{method_name} is blocked for your user groups on this device (tag +SIDECAR)"
            )
        adapter.call.assert_not_called()

        # integration_stop remains callable even when +SIDECAR is ungranted and TX is blocked.
        rig.session.blocked_tags = ("TX",)
        stopped = rig.manager.invoke(
            rig.session.session_id,
            rig.session.root_handle,
            "integration_stop",
            {"request": {"operation_id": op_id}},
        )[0]
        assert stopped["operation_id"] == op_id

        rig.session.blocked_tags = ()
        rig.session.granted_tags = ("SIDECAR",)
        until(lambda: rig.manager.invoke(
            rig.session.session_id, rig.session.root_handle, "integration_status",
            {"request": {"operation_id": op_id}},
        )[0]["released"])
    finally:
        controller.shutdown()
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        controller.close()


@pytest.mark.parametrize("dtype,init", [
    ("adalm_pluto", {"serial": SERIAL}),  # USB (non-PoE) Pluto
    ("adalm_pluto_mimo", {"serial": SERIAL, "poe": True, "ip": IP}),
    ("pluto_phaser", {"serial": SERIAL, "poe": True, "ip": IP}),
])
def test_invoke_and_binding_refuse_usb_mimo_and_phaser_plutos(tmp_path, monkeypatch, dtype, init):
    manager = v2.SessionManager()
    schema_v2 = build_pluto_schema_v2()
    fake_schema = SimpleNamespace(
        device=SimpleNamespace(uri="usb:1.2.3"),
        _inventory=dict(init),
        close_native_device=lambda: None,
    )
    session = v2.DeviceSession(
        session_id="sess-test",
        token="tok",
        gid=202,
        schema=fake_schema,
        schema_v2=schema_v2,
        root_handle="dev-root",
        capabilities={},
        granted_tags=("*",),
    )
    session.handles["dev-root"] = v2.HandleEntry(
        handle="dev-root",
        type_id="adi.Pluto",
        value=fake_schema.device,
        parent=None,
        generation=1,
    )
    manager._sessions[session.session_id] = session
    monkeypatch.setattr(v2, "token_matches_device", lambda *args: True)
    monkeypatch.setattr(v2, "get_local_device_context", lambda gid: {"schema": fake_schema, "dtype": dtype})

    with pytest.raises(v2.RemoteRFProtocolError) as caught:
        manager.invoke(session.session_id, session.root_handle, "integration_list", {"request": {}})
    assert caught.value.details["integration_code"] == "unsupported_device"

    journal = Journal(tmp_path / "journal")
    try:
        access = AccessTable()
        access.configure({202: "fake:202"}, journal)
        monkeypatch.setattr(v2, "hardware_access", access)
        with pytest.raises(IntegrationError) as bind_err:
            manager.integration_binding(session.session_id, work_dir=tmp_path, resources_released=lambda: True)
        assert bind_err.value.code in {"unsupported", "unsupported_device"}
    finally:
        journal.close()


def test_pluto_session_close_while_running_cuts_power_before_release(tmp_path, monkeypatch):
    rig = _make_pluto_rig(tmp_path, monkeypatch)
    try:
        original_dev = rig.session.schema.device
        alive = {"app": False}
        adapter = Mock()
        adapter.validate.side_effect = lambda p, c: c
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
            assert original_dev.powered is True and original_dev.power_down_calls == 0

            rig.manager.close(rig.session.session_id)
            runtime.poll()
            until(lambda: runtime.status(binding, op)["released"])
            assert original_dev.power_down_calls == 1
            assert original_dev.powered is False
            assert rig.journal.records() == {}
        finally:
            runtime.shutdown()
            until(lambda: all(r["released"] and not r["cleanup"] for r in runtime._operations.values()))
            runtime.close()
    finally:
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        rig.journal.close()


def test_startup_recovery_powers_off_unresolved_pluto_owner(tmp_path, monkeypatch):
    (tmp_path / "poe_switch_password").write_text("swpass\n")
    (tmp_path / "integrations.json").write_text(json.dumps({
        "version": 1,
        "enabled": True,
        "devices": {
            "101": {"device_type": "adalm_pluto", "serial": SERIAL, "integrations": []},
        },
    }))
    state = tmp_path / "db" / "integrations"
    journal = Journal(state / "ownership")
    journal.claim(f"adalm_pluto:serial:{SERIAL}", {
        "lease": "old-lease",
        "session": "old-session",
        "generation": 1,
        "integration": "org.example.pluto_app",
    })
    journal.close()

    records = {
        101: {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"}},
    }
    poe_calls = []
    monkeypatch.setattr(poe, "set_poe", lambda **kw: poe_calls.append((kw["port"], kw["on"], kw["password"])))
    monkeypatch.setattr(poe.time, "sleep", lambda _: None)

    manager = SimpleNamespace(integrations=control.Controller())
    access = AccessTable()
    controller = control.initialize(manager, access, records, tmp_path)
    try:
        assert poe_calls == [("ether2", False, "swpass")]
        # Unresolved owner remains fenced until verified operator recovery.
        assert access.blocked(101)
        assert f"adalm_pluto:serial:{SERIAL}" in controller.journal.records()
    finally:
        controller.journal.close()

    # If switch power-off fails at startup, initialization fails closed with recovery_required.
    monkeypatch.setattr(poe, "set_poe", Mock(side_effect=OSError("switch down")))
    manager2 = SimpleNamespace(integrations=control.Controller())
    with pytest.raises(IntegrationError) as caught:
        control.initialize(manager2, AccessTable(), records, tmp_path)
    assert caught.value.code == "recovery_required"
    reopened = Journal(state / "ownership")
    assert f"adalm_pluto:serial:{SERIAL}" in reopened.records()
    reopened.close()


def test_lab_adapter_options_plumbing_and_prevalidation(tmp_path, monkeypatch):
    import base64
    from pathlib import Path
    from remoterf_device_core.adapters import pluto_fastslot
    from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts
    from remoterf_device_core.integrations import supervision
    from remoteRF_server.common.grpc import grpc_pb2
    from remoteRF_server.common.grpc.v2_codec import decode_value
    from remoteRF_server.common.utils import map_arg, unmap_arg
    from remoteRF_server.server import host_dynamic_v2 as host_route
    from remoteRF_server.server.v2_errors import RemoteRFProtocolError, error_envelope

    seen_contexts = []

    class DummyAdapter:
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

    mod = types.ModuleType("lab_opts_dummy_adapter")
    mod.create_adapter = DummyAdapter
    monkeypatch.setitem(sys.modules, "lab_opts_dummy_adapter", mod)

    lab_root = tmp_path / "lab"
    lab_root.mkdir()
    manifest_path = lab_root / "dummy.json"
    manifest_path.write_text(json.dumps({
        "id": "org.example.dummy_opts",
        "version": "1.0.0",
        "contract_version": "0.1",
        "factory": "lab_opts_dummy_adapter:create_adapter",
        "device_types": ["adalm_pluto"],
        "profiles": ["p1"],
        "actions": ["health"],
    }))
    manifest_empty = lab_root / "dummy_empty.json"
    manifest_empty.write_text(json.dumps({
        "id": "org.example.dummy_empty",
        "version": "1.0.0",
        "contract_version": "0.1",
        "factory": "lab_opts_dummy_adapter:create_adapter",
        "device_types": ["adalm_pluto"],
        "profiles": ["p1"],
        "actions": ["health"],
    }))
    fastslot_manifest = str(Path(pluto_fastslot.__file__).with_name("integration.json"))
    (lab_root / "integrations.json").write_text(json.dumps({
        "version": 1,
        "enabled": True,
        "cgroup_root": str(tmp_path / "fake-cgroup"),
        "manifests": [str(manifest_path), str(manifest_empty), fastslot_manifest],
        "devices": {
            "101": {
                "device_type": "adalm_pluto",
                "serial": SERIAL,
                "integrations": ["org.example.dummy_opts", "org.example.dummy_empty", "org.remoterf.pluto_fastslot"],
            },
        },
        "adapter_options": {
            "org.example.dummy_opts": {"peers": ["127.0.0.0/8"], "limit": 42},
            "org.remoterf.pluto_fastslot": {"closed_loop_peers": ["10.50.0.0/16"]},
            "org.example.undeclared": {"ignored": True},
        },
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
    events = []
    inventory = FakePlutoInventory(init, events=events)
    inventory.configure_lockouts(parse_lockouts(init))

    class _FakeSupervisor(Supervisor):
        def describe(self):
            return {"owners": list(self.scopes)}

        def reopen(self, owner):
            return self.scopes[owner]

        def disconnect(self):
            pass

    manager = v2.SessionManager()
    access = AccessTable()
    sup = _FakeSupervisor()
    monkeypatch.setattr(supervision, "CgroupSupervisor", lambda root, state: sup)
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "session_manager", manager)
    monkeypatch.setattr(v2, "resolve_gid_for_token", lambda token: 101)
    monkeypatch.setattr(v2, "token_matches_device", lambda *args: True)
    monkeypatch.setattr(
        v2,
        "get_local_device_context",
        lambda gid: {"schema": inventory, "dtype": "adalm_pluto", "granted_tags": ("SIDECAR",)},
    )
    monkeypatch.setattr(v2.host_session_proxy, "is_remote_session", lambda _sid: False)

    records = {101: {"TYPE": "adalm_pluto", "INIT": dict(init)}}
    ctrl = control.initialize(manager, access, records, lab_root)
    assert manager.integrations is ctrl

    servicer = v2.DynamicControlV2Servicer()

    def invoke(sess, method, payload):
        req = grpc_pb2.InvokeRequest(
            session_id=sess.session_id,
            handle=sess.root_handle,
            method=method,
            overload_id="request",
            args=[grpc_pb2.NamedValue(
                name="request",
                value=grpc_pb2.DynamicValue(json_value=json.dumps(payload)),
            )],
        )
        return servicer.Invoke(req, None)

    session = manager.open("pluto-tok")
    gen = session.handles[session.root_handle].generation
    try:
        # 1. Real Dynamic v2 Invoke refuses closed_loop peer outside operator CIDR BEFORE release.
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
        denied_resp = invoke(
            session,
            "integration_start",
            {
                "integration_id": "org.remoterf.pluto_fastslot",
                "profile": "closed_loop",
                "configuration": cl_cfg,
                "request_key": "cl-denied",
                "generation": gen,
            },
        )
        assert denied_resp.error.code == "RemoteRFProtocolError"
        assert json.loads(denied_resp.error.details_json)["integration_code"] == "closed_loop_peer_denied"
        assert events == ["create_session_schema"]  # refused before native release

        # 2. Custom adapter receives frozen Context.adapter_options through initialize() + Invoke.
        start_resp = invoke(
            session,
            "integration_start",
            {
                "integration_id": "org.example.dummy_opts",
                "profile": "p1",
                "configuration": {},
                "request_key": "dummy-1",
                "generation": gen,
            },
        )
        assert not start_resp.error.code, start_resp.error
        op_id = decode_value(start_resp.result)["operation_id"]
        until(lambda: decode_value(invoke(session, "integration_status", {"operation_id": op_id}).result)["state"] == "RUNNING")
        assert len(seen_contexts) == 1
        opts = seen_contexts[0].adapter_options
        assert isinstance(opts, MappingProxyType)
        assert opts["limit"] == 42
        assert opts["peers"] == ("127.0.0.0/8",)
        with pytest.raises(TypeError):
            opts["limit"] = 99

        stop_resp = invoke(session, "integration_stop", {"operation_id": op_id})
        assert not stop_resp.error.code, stop_resp.error
        until(lambda: decode_value(invoke(session, "integration_status", {"operation_id": op_id}).result)["released"])

        # 3. Adapter absent from adapter_options gets read-only empty mapping {}.
        session.schema.device.powered = True
        session.schema.device._pluto = object()
        gen2 = session.handles[session.root_handle].generation
        start_resp2 = invoke(
            session,
            "integration_start",
            {
                "integration_id": "org.example.dummy_empty",
                "profile": "p1",
                "configuration": {},
                "request_key": "dummy-2",
                "generation": gen2,
            },
        )
        assert not start_resp2.error.code, start_resp2.error
        op_id2 = decode_value(start_resp2.result)["operation_id"]
        until(lambda: decode_value(invoke(session, "integration_status", {"operation_id": op_id2}).result)["state"] == "RUNNING")
        assert len(seen_contexts) == 2
        assert isinstance(seen_contexts[1].adapter_options, MappingProxyType)
        assert dict(seen_contexts[1].adapter_options) == {}
        stop_resp2 = invoke(session, "integration_stop", {"operation_id": op_id2})
        assert not stop_resp2.error.code, stop_resp2.error
        until(lambda: decode_value(invoke(session, "integration_status", {"operation_id": op_id2}).result)["released"])

        # 4. Proxied lab -> host DynamicControlV2Servicer.Invoke preserves closed_loop error codes.
        proxy = host_route.HostDynamicV2Proxy()
        proxy._sessions["host-cl-sess"] = host_route.HostSessionRoute(
            "host-cl-sess",
            101,
            "pluto-host",
            "101",
            granted_tags=("SIDECAR",),
            root_handle="host-root",
        )
        monkeypatch.setattr(v2, "host_session_proxy", proxy)
        monkeypatch.setattr(host_route.hts, "get_tunnel_registry", lambda *a, **kw: object())
        for expected_code in ("closed_loop_disabled", "closed_loop_peer_denied"):
            def _forward(registry, *, host_id, device_id, function_name, args, timeout_sec, _code=expected_code):
                assert (host_id, device_id, function_name) == ("pluto-host", "101", "DynamicV2:Invoke")
                wire_req = grpc_pb2.InvokeRequest.FromString(unmap_arg(args["wire"]))
                assert wire_req.method == "integration_start"
                err_resp = grpc_pb2.InvokeResponse(
                    error=error_envelope(
                        RemoteRFProtocolError(
                            f"refused: {_code}",
                            details={"integration_code": _code},
                            method="integration_start",
                        )
                    )
                )
                return {"wire": map_arg(err_resp.SerializeToString())}

            monkeypatch.setattr(host_route.hts, "handle_host_device", _forward)
            proxied_req = grpc_pb2.InvokeRequest(
                session_id="host-cl-sess",
                handle="host-root",
                method="integration_start",
                overload_id="request",
                args=[grpc_pb2.NamedValue(
                    name="request",
                    value=grpc_pb2.DynamicValue(json_value=json.dumps({
                        "integration_id": "org.remoterf.pluto_fastslot",
                        "profile": "closed_loop",
                        "configuration": cl_cfg,
                        "request_key": f"proxy-{expected_code}",
                        "generation": 1,
                    })),
                )],
            )
            proxied_resp = servicer.Invoke(proxied_req, None)
            assert proxied_resp.error.code == "RemoteRFProtocolError"
            assert json.loads(proxied_resp.error.details_json)["integration_code"] == expected_code
    finally:
        manager.close_all()
        until(lambda: not manager._closing_sessions)
        ctrl.shutdown()
        ctrl.close()
