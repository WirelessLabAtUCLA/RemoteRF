"""Focused regression tests for Job S host fixes.

Covers: R1-1, R1-2, R1-3 (binding), R1-5 (binding / C3), R1-7, R1-10 part 3 (C5),
R3-1, R4-1, R4-2 (binding / C3), R4-7 (C5), R5-2, R5-3, D1, D2, D3, C2.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from remoterf_device_core.drivers.adalm_pluto.pluto_schema import PlutoSchema, build_pluto_schema_v2
from remoterf_device_core.drivers.adalm_pluto.poe import PoePluto
from remoterf_device_core.hardware_access import AccessTable
from remoterf_device_core.idl.schema import DeviceSchema, idl_expose
from remoterf_device_core.integrations import IntegrationError, Manifest, Registry
from remoterf_device_core.integrations.controller import Controller
from remoterf_device_core.integrations.deployment import Configuration
from remoterf_device_core.integrations.ownership import Journal
from remoteRF_host.common.grpc import grpc_pb2
from remoteRF_host.common.utils import map_arg, unmap_arg
from remoteRF_host.server import device_manager as dm
from remoteRF_host.server import direct_host
from remoteRF_host.server import dynamic_v2 as v2
from remoteRF_host.server import rpc_manager as rpc_mod
from remoteRF_host.server import tunnel_agent


SERIAL = "104473b80a160019efff2c005a01be9b75"
IP = "192.168.4.114"


def _make_real_poe_pluto(*, powered=True, with_radio=True, fail_power_down=False):
    dev = object.__new__(PoePluto)
    radio = None
    if with_radio:
        radio = SimpleNamespace(
            dds_scales=[0.25, 0.25],
            dds_enabled=[True, True],
            tx_cyclic_buffer=True,
            loopback=1,
            tx_hardwaregain_chan0=-5.0,
            rx_dec8_filter_en=True,
            tx_int8_filter_en=True,
            disable_dds=Mock(),
            tx_destroy_buffer=Mock(),
        )

    def _release_context():
        vars(dev)["release_calls"] += 1
        vars(dev)["_pluto"] = None

    def _power_up():
        vars(dev)["power_up_calls"] += 1
        vars(dev)["_powered"] = True

    def _power_down():
        vars(dev)["power_down_calls"] += 1
        vars(dev)["_pluto"] = None
        if fail_power_down:
            vars(dev)["_power_off_failed"] = True
            raise OSError("switch unreachable")
        vars(dev)["_powered"] = False
        vars(dev)["_power_off_failed"] = False

    vars(dev).update({
        "_ip": IP,
        "_port": "ether2",
        "_serial": SERIAL,
        "_switch": {"switch": "192.168.88.1", "user": "admin", "password": "pw"},
        "_lock": None,
        "_powered": powered,
        "_power_off_failed": False,
        "fault": None,
        "_pluto": radio,
        "release_calls": 0,
        "power_up_calls": 0,
        "power_down_calls": 0,
        "release_context": _release_context,
        "power_up": _power_up,
        "power_down": _power_down,
        "close": _power_down,
    })
    return dev, radio


def _configured_host_rig(tmp_path, monkeypatch, *, dev=None, gid=101, granted_tags=("SIDECAR",)):
    if dev is None:
        dev, _ = _make_real_poe_pluto(powered=True, with_radio=True)
    init = {"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"}
    inv = PlutoSchema()
    inv.bind_inventory(init)
    inv.bind(dev)

    access = AccessTable()
    journal = Journal(tmp_path / "journal")
    access.configure({gid: f"adalm_pluto:serial:{SERIAL}"}, journal)

    definition = Manifest.from_dict({
        "id": "org.example.pluto_sidecar",
        "version": "1.0.0",
        "contract_version": "0.1",
        "factory": "unused:create",
        "device_types": ["adalm_pluto"],
        "profiles": ["rx"],
        "actions": ["ping"],
    })
    registry = Registry([definition], enabled={str(gid): [definition.integration_id]})
    config = Configuration(
        registry=registry,
        enabled=True,
        devices={gid: {"device_type": "adalm_pluto", "serial": SERIAL, "physical_id": f"adalm_pluto:serial:{SERIAL}"}},
    )
    controller = Controller(config, state_dir=tmp_path / "state", journal=journal)

    manager = v2.SessionManager()
    manager.integrations = controller
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "session_manager", manager)
    monkeypatch.setattr(v2, "resolve_gid_for_token", lambda token: gid)
    monkeypatch.setattr(v2, "token_matches_device", lambda *args: True)

    ctx = {
        "schema": inv,
        "dtype": "adalm_pluto",
        "epoch": 1,
        "reservation_tag": "holder-a",
        "blocked_tags": (),
        "granted_tags": tuple(granted_tags),
    }
    monkeypatch.setattr(v2, "get_local_device_context", lambda _gid: dict(ctx))
    return SimpleNamespace(
        gid=gid,
        dev=dev,
        inv=inv,
        access=access,
        journal=journal,
        controller=controller,
        manager=manager,
        ctx=ctx,
    )


# --- D1 / D2 / R1-1 / R1-2 / R1-7: opt-in GetSchema, ineligible refusal, idle close ---


def test_host_get_schema_requires_integrations_opt_in_and_idle_close_keeps_power(tmp_path, monkeypatch):
    rig = _configured_host_rig(tmp_path, monkeypatch)
    try:
        servicer = v2.DynamicControlV2Servicer()
        plain = servicer.GetSchema(
            grpc_pb2.GetSchemaRequest(token=dm.make_host_bridge_token(rig.gid), schema_versions=["2.0"]),
            None,
        )
        assert plain.error.code == "RemoteRFProtocolError"

        opted = servicer.GetSchema(
            grpc_pb2.GetSchemaRequest(
                token=dm.make_host_bridge_token(rig.gid),
                schema_versions=["2.0", v2.INTEGRATIONS_SCHEMA_OPT_IN],
            ),
            None,
        )
        assert not opted.error.code
        assert json.loads(opted.schema_json)["device_type"] == "adalm_pluto"

        # Idle open + close does not power down or detach inventory wrapper.
        session = rig.manager.open(dm.make_host_bridge_token(rig.gid))
        assert session.schema.device is rig.dev
        assert rig.inv.device is rig.dev
        rig.manager.close(session.session_id)
        assert rig.inv.device is rig.dev
        assert vars(rig.dev)["power_down_calls"] == 0
        assert vars(rig.dev)["_powered"] is True
    finally:
        rig.manager.close_all()
        rig.journal.close()


def test_host_tunnel_agent_publishes_pluto_v2_hash_only_when_eligible(tmp_path, monkeypatch):
    rig = _configured_host_rig(tmp_path, monkeypatch, gid=101)
    try:
        assert rig.manager._is_pluto_integration_eligible(
            101, rig.inv, {"schema": rig.inv, "dtype": "adalm_pluto"}
        ) is True

        # Unconfigured PoE Pluto is NOT eligible (even if controller had invalid_configuration).
        monkeypatch.setattr(v2, "hardware_access", AccessTable())
        rig.manager.integrations = Controller(
            Configuration(enabled=True, devices={999: {"device_type": "adalm_pluto", "serial": SERIAL}}),
            unavailable="invalid_configuration",
        )
        assert rig.manager._is_pluto_integration_eligible(
            101, rig.inv, {"schema": rig.inv, "dtype": "adalm_pluto"}
        ) is False

        # USB Pluto is NOT eligible.
        usb = PlutoSchema()
        usb.bind_inventory({"serial": SERIAL})
        usb.bind(SimpleNamespace(uri="usb:1.2.3"))
        assert rig.manager._is_pluto_integration_eligible(
            101, usb, {"schema": usb, "dtype": "adalm_pluto"}
        ) is False
    finally:
        rig.manager.close_all()
        rig.journal.close()


# --- R1-3 / R1-5 / R4-2 / C3 / R4-1 / R1-10 part 3 (C5) on host ---


def test_host_binding_preserves_fault_obeys_c3_and_rejects_bad_lockouts(tmp_path, monkeypatch):
    bad = SimpleNamespace(
        _inventory={"serial": SERIAL, "poe": True, "ip": IP, "tx_max_gain_db": "not-a-float"},
        _lockouts=None,
    )
    with pytest.raises(IntegrationError) as bad_exc:
        v2._pluto_binding_metadata(SimpleNamespace(schema=bad), {"schema": bad})
    assert bad_exc.value.code == "invalid_configuration"

    dev, _ = _make_real_poe_pluto(powered=False, with_radio=False)
    vars(dev)["_power_off_failed"] = True
    rig = _configured_host_rig(tmp_path, monkeypatch, dev=dev)
    try:
        session = rig.manager.open(dm.make_host_bridge_token(rig.gid))
        binding = rig.manager.integration_binding(
            session.session_id,
            work_dir=tmp_path,
            resources_released=lambda: True,
        )
        binding.release_native()
        assert binding.native_released() is True
        session.closed = True
        with pytest.raises(IntegrationError) as caught:
            binding.restore_native()
        assert caught.value.code == "expired"
        assert vars(dev)["power_down_calls"] == 1
        assert binding.native_released() is True
    finally:
        rig.manager.close_all()
        rig.journal.close()

    # Failing release_native_context aborts host OpenSession fail-closed (R4-1).
    rig2 = _configured_host_rig(tmp_path / "fail", monkeypatch, gid=102)
    monkeypatch.setattr(rig2.inv, "release_native_context", Mock(side_effect=RuntimeError("tx quiet failed")))
    create_spy = Mock(wraps=rig2.inv.create_session_schema)
    monkeypatch.setattr(rig2.inv, "create_session_schema", create_spy)
    try:
        with pytest.raises(RuntimeError, match="tx quiet failed"):
            rig2.manager.open(dm.make_host_bridge_token(102))
        create_spy.assert_not_called()
    finally:
        rig2.manager.close_all()
        rig2.journal.close()


# --- R3-1 / R5-3 / C2: old lab / malformed grants fail closed on tunnel & direct path ---


class _InvertedV1Radio(DeviceSchema):
    device_type = "inv_radio"
    driver_version = "1.0.0"

    def __init__(self):
        super().__init__()
        self.sidecar_calls = 0

    @idl_expose(kind="call", tag="+SIDECAR")
    def call_sidecar_op(self):
        self.sidecar_calls += 1
        return "sidecar-ok"

    @idl_expose(kind="call")
    def call_rx(self):
        return "rx-ok"


def test_old_lab_without_granted_tags_fails_closed_even_with_lockout_bypass(monkeypatch):
    gid = 6101
    radio = _InvertedV1Radio()
    radio.bind(object())
    st = dm._DeviceState(
        schema=radio,
        name="inv-radio",
        ident="id1",
        dtype="inv_radio",
        init={},
        epoch=1,
        reservation_tag="holder-a",
        granted_tags=("SIDECAR",),
    )
    saved = dm._devices.get(gid)
    with dm._state_lock:
        dm._devices[gid] = st
    try:
        # Old lab sends lockout_bypass=True with NO granted_tags -> MUST reset granted_tags to ()!
        dm.set_lockout_bypass(gid, bypass=True, tag="holder-b")
        assert st.granted_tags == ()

        # Malformed granted_tags also fails closed to ().
        dm.set_lockout_bypass(gid, bypass=True, tag="holder-c", granted_tags="SIDECAR")
        assert st.granted_tags == ()

        # Host v1 RPC dispatcher refuses +SIDECAR when granted_tags=() even though blocked_tags=().
        rpc = rpc_mod.RpcManager()
        blocked_res = rpc.run_rpc(
            function_name="inv_radio:sidecar_op:CALL0",
            args={
                "g": map_arg(gid),
                "__rrf_reservation_tag": map_arg(st.reservation_tag),
            },
            expected_epoch=st.epoch,
        )
        assert "Error" in blocked_res
        assert "+SIDECAR" in str(unmap_arg(blocked_res["Error"]))
        assert radio.sidecar_calls == 0

        # Granting SIDECAR explicitly unlocks +SIDECAR.
        dm.set_lockout_bypass(gid, bypass=False, tag="holder-d", granted_tags=("SIDECAR",))
        res = rpc.run_rpc(
            function_name="inv_radio:sidecar_op:CALL0",
            args={
                "g": map_arg(gid),
                "__rrf_reservation_tag": map_arg(st.reservation_tag),
            },
            expected_epoch=st.epoch,
        )
        assert unmap_arg(res["sidecar_op"]) == "sidecar-ok"
    finally:
        with dm._state_lock:
            if saved is None:
                dm._devices.pop(gid, None)
            else:
                dm._devices[gid] = saved


def test_direct_host_old_jwt_without_granted_tags_fails_closed_and_strips_spoofed_arg(tmp_path, monkeypatch):
    gid = 6102
    radio = _InvertedV1Radio()
    radio.bind(object())
    st = dm._DeviceState(
        schema=radio,
        name="inv-direct",
        ident="id2",
        dtype="inv_radio",
        init={},
        epoch=1,
        reservation_tag="holder-a",
        granted_tags=("*",),  # even if local state had '*', JWT without granted_tags must override to []!
    )
    saved = dm._devices.get(gid)
    with dm._state_lock:
        dm._devices[gid] = st

    captured_requests = []

    def fake_run_call(call_gid, req, expected_epoch=None):
        captured_requests.append(req)
        call_args = dict(req.args)
        call_args["g"] = map_arg(call_gid)
        return rpc_mod.RpcManager().run_rpc(
            function_name=req.function_name,
            args=call_args,
            expected_epoch=expected_epoch,
        )

    dh = direct_host.DirectHost(
        host_id="host-1",
        key_path=tmp_path / "direct.key",
        run_call=fake_run_call,
    )
    now = time.time()
    # Pretend an old lab issued a valid grant with NO granted_tags claim.
    dh._grants[gid] = {
        "rid": "rid-1",
        "exp": now + 60,
        "iat": now,
        "jti": "jti-1",
        "_reservation_tag": "holder-a",
        "_blocked_tags": (),
        "_granted_tags": (),
    }
    try:
        # Client tries to spoof __rrf_granted_tags=["*"] on direct path.
        req = grpc_pb2.GenericRPCRequest(
            function_name="inv_radio:sidecar_op:CALL0",
            args={"__rrf_granted_tags": map_arg('["*"]')},
        )
        res, _drop = asyncio.run(dh._serve_call(gid, "rid-1", req))
        assert "Error" in res
        assert "+SIDECAR" in str(unmap_arg(res["Error"]))
        assert radio.sidecar_calls == 0
        # DirectHost explicitly injected empty granted_tags list '[]' overriding st.granted_tags=('*',).
        assert unmap_arg(captured_requests[-1].args["__rrf_granted_tags"]) == "[]"

        # Now grant SIDECAR in the JWT claims -> succeeds!
        dh._grants[gid]["_granted_tags"] = ("SIDECAR",)
        res2, _drop2 = asyncio.run(dh._serve_call(gid, "rid-1", req))
        assert unmap_arg(res2["sidecar_op"]) == "sidecar-ok"
    finally:
        with dm._state_lock:
            if saved is None:
                dm._devices.pop(gid, None)
            else:
                dm._devices[gid] = saved


def test_tunnel_agent_reservation_start_parses_granted_tags_and_fails_closed(monkeypatch):
    calls = []
    monkeypatch.setattr(
        tunnel_agent,
        "prepare_reservation",
        lambda gid, **kw: calls.append((gid, kw)),
    )
    agent = object.__new__(tunnel_agent.HostTunnelAgent)
    agent._devices = {101: object()}

    # 1. Old lab omits granted_tags -> no granted_tags passed (host defaults to ()).
    agent._handle_control(SimpleNamespace(
        kind="reservation_start",
        device_id="101",
        payload=json.dumps({"lockout_bypass": True, "tag": "t1"}),
    ))
    assert calls[-1] == (101, {"bypass": True, "tag": "t1", "resync": False})

    # 2. Malformed granted_tags -> fails closed (omits granted_tags, defaults to ()).
    agent._handle_control(SimpleNamespace(
        kind="reservation_start",
        device_id="101",
        payload=json.dumps({"lockout_bypass": False, "tag": "t2", "granted_tags": "SIDECAR"}),
    ))
    assert calls[-1] == (101, {"bypass": False, "tag": "t2", "resync": False})

    # 3. Valid granted_tags list -> normalized and forwarded.
    agent._handle_control(SimpleNamespace(
        kind="reservation_start",
        device_id="101",
        payload=json.dumps({"lockout_bypass": False, "tag": "t3", "granted_tags": ["+SIDECAR"]}),
    ))
    assert calls[-1] == (101, {"bypass": False, "tag": "t3", "resync": False, "granted_tags": ("SIDECAR",)})


# --- R5-2: host SessionManager.open runs pending reset synchronously; prepare_for_holder skips when v2 busy ---


def test_host_open_runs_pending_reset_synchronously_and_reaper_skips_prepare_when_busy(tmp_path, monkeypatch):
    gid = 6103
    events = []
    dev, _ = _make_real_poe_pluto(powered=True, with_radio=True)
    init = {"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"}
    inv = PlutoSchema()
    inv.bind_inventory(init)
    inv.bind(dev)

    monkeypatch.setattr(inv, "reset_for_next_holder", lambda: events.append("reset"))
    monkeypatch.setattr(inv, "prepare_for_holder", lambda: events.append("prepare"))

    access = AccessTable()
    journal = Journal(tmp_path / "journal")
    access.configure({gid: f"adalm_pluto:serial:{SERIAL}"}, journal)
    config = Configuration(
        enabled=True,
        devices={gid: {"device_type": "adalm_pluto", "serial": SERIAL, "physical_id": f"adalm_pluto:serial:{SERIAL}"}},
    )
    controller = Controller(config, state_dir=tmp_path / "state", journal=journal)
    manager = v2.SessionManager()
    manager.integrations = controller

    st = dm._DeviceState(
        schema=inv,
        name="host-pluto-r52",
        ident=SERIAL,
        dtype="adalm_pluto",
        init=init,
        epoch=1,
        reservation_tag="holder-a",
        granted_tags=("SIDECAR",),
        reset_pending=True,
    )
    saved = dm._devices.get(gid)
    with dm._state_lock:
        dm._devices[gid] = st

    monkeypatch.setattr(dm, "hardware_access", access)
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "session_manager", manager)
    monkeypatch.setattr(v2, "resolve_gid_for_token", lambda token: gid)
    monkeypatch.setattr(v2, "token_matches_device", lambda *args: True)

    try:
        # 1. Host get_local_device_context exposes "prepare", and SessionManager.open executes pending reset BEFORE opening.
        ctx = dm.get_local_device_context(gid)
        assert callable(ctx["prepare"])
        session = manager.open(dm.make_host_bridge_token(gid))
        assert events == ["reset"]
        assert st.reset_pending is False
        assert manager.busy(gid) is True

        # 2. A queued prepare_for_holder hook MUST NOT run while v2 session is active/busy!
        fut = dm._run_hook(gid, "prepare_for_holder", "preparing")
        assert fut is not None
        fut.result(3.0)
        assert events == ["reset"]
    finally:
        dm._reservation_hooks.pop(gid, None)
        dm._reservation_hook_counts.pop(gid, None)
        manager.close_all()
        journal.close()
        with dm._state_lock:
            if saved is None:
                dm._devices.pop(gid, None)
            else:
                dm._devices[gid] = saved
