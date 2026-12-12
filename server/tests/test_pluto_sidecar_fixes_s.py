"""Focused regression tests for Job S server fixes.

Covers: R1-1, R1-2, R1-3 (binding), R1-5 (binding / C3), R1-7, R1-8, R1-9,
R1-10 part 3 (C5), R3-1..R3-7 (D3/D4/D5/C1/C2), R4-1, R4-2 (binding / C3),
R4-7 (C5), R5-4, and R5-7.
"""
from __future__ import annotations

import json
import sys
import time
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from remoterf_device_core.drivers.adalm_pluto.pluto_schema import PlutoSchema, build_pluto_schema_v2
from remoterf_device_core.drivers.adalm_pluto.poe import PoePluto
from remoterf_device_core.hardware_access import AccessTable
from remoterf_device_core.idl.schema import DeviceSchema, idl_expose
from remoterf_device_core.idl.tags import BLOCK_ALL_TAG, GRANT_ALL_TAG, OLD_HOST_TAGS_ERROR
from remoterf_device_core.integrations import IntegrationError, Manifest, Registry
from remoterf_device_core.integrations.controller import Controller
from remoterf_device_core.integrations.deployment import Configuration
from remoterf_device_core.integrations.ownership import Journal
from remoterf_device_core.integrations.payload import MAX_ENVELOPE_BYTES
from remoteRF_server.common.grpc import grpc_pb2
from remoteRF_server.common.utils import map_arg, unmap_arg
from remoteRF_server.server import device_manager as dm
from remoteRF_server.server import dynamic_v2 as v2
from remoteRF_server.server import dynamic_v2_bridge as bridge
from remoteRF_server.server import host_direct
from remoteRF_server.server import host_dynamic_v2 as hd
from remoteRF_server.server import integration_controller
from remoteRF_server.server import reservation
from remoteRF_server.server.rpc_manager import RpcManager
from remoteRF_server.server.user_group_handler import UserGroupHandler
from remoteRF_server.server.v2_errors import (
    RemoteRFPolicyError,
    RemoteRFProtocolError,
    RemoteRFReservationError,
    error_envelope,
)


SERIAL = "104473b80a160019efff2c005a01be9b75"
IP = "192.168.4.114"


def _make_real_poe_pluto(*, powered=True, with_radio=True, fail_power_down=False, report_power_off_failed=False):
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
        if report_power_off_failed:
            vars(dev)["_power_off_failed"] = True
            return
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


def _configured_server_rig(tmp_path, monkeypatch, *, dev=None, gid=31, granted_tags=("SIDECAR",)):
    if dev is None:
        dev, _radio = _make_real_poe_pluto(powered=True, with_radio=True)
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
    monkeypatch.setattr(bridge, "session_manager", manager)
    monkeypatch.setattr(v2, "resolve_gid_for_token", lambda token: gid)
    monkeypatch.setattr(v2, "token_matches_device", lambda *args: True)

    ctx = {
        "schema": inv,
        "dtype": "adalm_pluto",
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


# --- D1 / R1-1 / R1-7: non-PoE / unconfigured Pluto untouched; idle v2 close does not power-down ---


@pytest.mark.parametrize("kind", ["usb", "static_ip", "unconfigured_poe"])
def test_open_session_and_get_schema_refuse_ineligible_pluto_before_touching_hardware(tmp_path, monkeypatch, kind):
    gid = 41
    inv = PlutoSchema()
    if kind == "usb":
        native = SimpleNamespace(uri="usb:1.2.3", close=Mock())
        inv.bind_inventory({"serial": SERIAL})
        inv.bind(native)
    elif kind == "static_ip":
        native = SimpleNamespace(uri="ip:192.168.2.1", close=Mock())
        inv.bind_inventory({"uri": "ip:192.168.2.1"})
        inv.bind(native)
    else:
        native, _ = _make_real_poe_pluto(powered=True, with_radio=True)
        inv.bind_inventory({"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"})
        inv.bind(native)

    manager = v2.SessionManager()
    manager.integrations = Controller()  # unconfigured / disabled
    monkeypatch.setattr(v2, "session_manager", manager)
    monkeypatch.setattr(v2, "resolve_gid_for_token", lambda token: gid)
    monkeypatch.setattr(v2, "token_matches_device", lambda *args: True)
    monkeypatch.setattr(
        v2,
        "get_local_device_context",
        lambda _gid: {"schema": inv, "dtype": "adalm_pluto", "granted_tags": ("*",)},
    )

    with pytest.raises(RemoteRFProtocolError, match="does not publish schema v2"):
        manager.schema_for_token("tok", include_integrations_only=True)
    with pytest.raises(RemoteRFProtocolError, match="does not publish schema v2"):
        manager.open("tok")

    assert inv.device is native
    if kind == "unconfigured_poe":
        assert vars(native)["release_calls"] == 0
        assert vars(native)["power_down_calls"] == 0
    else:
        native.close.assert_not_called()


def test_configured_poe_pluto_open_and_close_without_worker_keeps_wrapper_and_no_power_down(tmp_path, monkeypatch):
    rig = _configured_server_rig(tmp_path, monkeypatch)
    try:
        session = rig.manager.open("tok-idle")
        assert session.schema.device is rig.dev
        assert rig.inv.device is rig.dev
        assert vars(rig.dev)["release_calls"] == 1
        assert vars(rig.dev)["power_down_calls"] == 0

        rig.manager.close(session.session_id)
        assert rig.inv.device is rig.dev
        assert vars(rig.dev)["power_down_calls"] == 0
        assert vars(rig.dev)["_powered"] is True
    finally:
        rig.manager.close_all()
        rig.journal.close()


# --- D2 / R1-2: GetSchema requires '2.0+integrations' opt-in on local and host proxy ---


def test_local_and_host_proxy_get_schema_require_integrations_opt_in_for_pluto(tmp_path, monkeypatch):
    rig = _configured_server_rig(tmp_path, monkeypatch)
    try:
        servicer = v2.DynamicControlV2Servicer()
        monkeypatch.setattr(v2.host_session_proxy, "route_for_token", lambda _t: None)

        # Without opt-in, local GetSchema refuses Pluto v2 so plain clients fall back to v1.
        resp_plain = servicer.GetSchema(
            grpc_pb2.GetSchemaRequest(token="tok", schema_versions=["2.0"]),
            None,
        )
        assert resp_plain.error.code == "RemoteRFProtocolError"

        # With explicit opt-in, local GetSchema returns Pluto v2.
        resp_opt = servicer.GetSchema(
            grpc_pb2.GetSchemaRequest(token="tok", schema_versions=["2.0", v2.INTEGRATIONS_SCHEMA_OPT_IN]),
            None,
        )
        assert not resp_opt.error.code
        assert json.loads(resp_opt.schema_json)["device_type"] == "adalm_pluto"
    finally:
        rig.manager.close_all()
        rig.journal.close()

    # HostDynamicV2Proxy: both lab_copy and forwarded paths require opt-in.
    proxy = hd.HostDynamicV2Proxy()
    vdev = dm.VirtualDevice(gid=55, host_id="h1", device_id="55", kind="adalm_pluto")
    monkeypatch.setattr(proxy, "route_for_token", lambda _t: (55, vdev))
    monkeypatch.setattr(hd.hts, "host_supports_function_tags", lambda _h: True)

    pluto_v2 = build_pluto_schema_v2()
    fake_local = SimpleNamespace(get_idl_v2=lambda: pluto_v2)

    # Path A: lab_copy
    monkeypatch.setattr(hd, "lab_copy", lambda *a, **kw: fake_local)
    with pytest.raises(RemoteRFProtocolError, match="does not publish schema v2"):
        proxy.get_schema(grpc_pb2.GetSchemaRequest(token="t", schema_versions=["2.0"]))
    ok_local = proxy.get_schema(
        grpc_pb2.GetSchemaRequest(token="t", schema_versions=["2.0", hd.INTEGRATIONS_SCHEMA_OPT_IN])
    )
    assert ok_local.schema_hash == pluto_v2["schema_hash"]

    # Path B: forwarded from host
    monkeypatch.setattr(hd, "lab_copy", lambda *a, **kw: None)
    fwd_resp = grpc_pb2.GetSchemaResponse(
        schema_version="2.0",
        schema_json=json.dumps(pluto_v2),
        schema_hash=pluto_v2["schema_hash"],
    )
    monkeypatch.setattr(proxy, "_forward", lambda *a, **kw: fwd_resp)
    with pytest.raises(RemoteRFProtocolError, match="does not publish schema v2"):
        proxy.get_schema(grpc_pb2.GetSchemaRequest(token="t", schema_versions=["2.0"]))
    ok_fwd = proxy.get_schema(
        grpc_pb2.GetSchemaRequest(token="t", schema_versions=["2.0", hd.INTEGRATIONS_SCHEMA_OPT_IN])
    )
    assert ok_fwd.schema_hash == pluto_v2["schema_hash"]


# --- R4-1 (server _open_admitted): fail closed if release_native_context raises ---


def test_open_admitted_fails_closed_when_release_native_context_raises(tmp_path, monkeypatch):
    rig = _configured_server_rig(tmp_path, monkeypatch)
    monkeypatch.setattr(rig.inv, "release_native_context", Mock(side_effect=RuntimeError("tx quiet failed")))
    create_spy = Mock(wraps=rig.inv.create_session_schema)
    monkeypatch.setattr(rig.inv, "create_session_schema", create_spy)
    try:
        with pytest.raises(RuntimeError, match="tx quiet failed"):
            rig.manager.open("tok-fail-release")
        create_spy.assert_not_called()
    finally:
        rig.manager.close_all()
        rig.journal.close()


# --- R1-3 / R1-5 / R4-2 / D6 / C3: server binding fault preservation & native_released semantics ---


def test_server_binding_preserves_power_off_failed_and_obeys_c3_native_released(tmp_path, monkeypatch):
    dev, _ = _make_real_poe_pluto(powered=False, with_radio=False)
    vars(dev)["_power_off_failed"] = True  # prior power-off failed even though _powered is False!
    rig = _configured_server_rig(tmp_path, monkeypatch, dev=dev)
    try:
        session = rig.manager.open("tok-c3")
        binding = rig.manager.integration_binding(
            session.session_id,
            work_dir=tmp_path,
            resources_released=lambda: True,
        )
        # Release native: _power_off_failed forces needs_safe_park=True; native_released is True before park/restore.
        binding.release_native()
        assert binding.native_released() is True
        assert vars(dev)["power_down_calls"] == 0

        # Simulate authority lost right before restore_native -> _safe_park_pluto runs power_down,
        # succeeds, then restore_native raises IntegrationError('expired'), and native_released() MUST be True (C3)!
        session.closed = True
        with pytest.raises(IntegrationError) as caught:
            binding.restore_native()
        assert caught.value.code == "expired"
        assert vars(dev)["power_down_calls"] == 1
        assert binding.native_released() is True
    finally:
        rig.manager.close_all()
        rig.journal.close()

    # Now verify failed safe-park leaves native_released() == False (C3 fail-closed).
    dev2, _ = _make_real_poe_pluto(powered=True, with_radio=True, fail_power_down=True)
    rig2 = _configured_server_rig(tmp_path / "fail", monkeypatch, dev=dev2, gid=32)
    try:
        session2 = rig2.manager.open("tok-c3-fail")
        binding2 = rig2.manager.integration_binding(
            session2.session_id,
            work_dir=tmp_path / "fail",
            resources_released=lambda: True,
        )
        binding2.release_native()
        assert binding2.native_released() is True
        with pytest.raises(IntegrationError) as caught2:
            binding2.restore_native()
        assert caught2.value.code == "recovery_required"
        assert binding2.native_released() is False
    finally:
        rig2.manager.close_all()
        rig2.journal.close()


# --- R1-8 / D7: integration_stop stays reachable during diagnostics hold ---


@pytest.mark.parametrize("hold_gid", [None, 31])
def test_integration_stop_exempt_from_diagnostics_hold_on_grpc_and_bridge(tmp_path, monkeypatch, hold_gid):
    rig = _configured_server_rig(tmp_path, monkeypatch, gid=31)
    monkeypatch.setattr(v2.host_session_proxy, "is_remote_session", lambda _sid: False)
    try:
        session = rig.manager.open("tok-diag")
        servicer = v2.DynamicControlV2Servicer()

        def make_req(method, payload):
            return grpc_pb2.InvokeRequest(
                session_id=session.session_id,
                handle=session.root_handle,
                method=method,
                overload_id="request",
                args=[grpc_pb2.NamedValue(
                    name="request",
                    value=grpc_pb2.DynamicValue(json_value=json.dumps(payload)),
                )],
            )

        dm.diag_hold(hold_gid, time.monotonic() + 60.0)
        try:
            # integration_list is refused by diag_hold.
            resp_list = servicer.Invoke(make_req("integration_list", {}), None)
            assert resp_list.error.code == "RemoteRFReservationError"
            assert "diagnostics" in resp_list.error.message.lower()

            # integration_stop bypasses diag_hold on gRPC and reaches controller (invalid_request for missing op id).
            resp_stop = servicer.Invoke(make_req("integration_stop", {}), None)
            assert resp_stop.error.code == "RemoteRFProtocolError"
            assert json.loads(resp_stop.error.details_json)["integration_code"] == "invalid_request"

            # integration_stop also bypasses diag_hold through dynamic_v2_bridge.run_bridge.
            br = bridge.run_bridge(
                operation="Invoke",
                gid=rig.gid,
                args={"wire": map_arg(make_req("integration_stop", {}).SerializeToString())},
            )
            br_resp = grpc_pb2.InvokeResponse.FromString(unmap_arg(br["wire"]))
            assert br_resp.error.code == "RemoteRFProtocolError"
            assert json.loads(br_resp.error.details_json)["integration_code"] == "invalid_request"
        finally:
            dm.diag_release(hold_gid)
    finally:
        rig.manager.close_all()
        rig.journal.close()


# --- R1-10 part 3 / R4-7 / C5: _pluto_binding_metadata fails closed on invalid lockouts ---


def test_pluto_binding_metadata_fails_closed_on_invalid_lockouts():
    bad_init_schema = SimpleNamespace(
        _inventory={"serial": SERIAL, "poe": True, "ip": IP, "tx_min_freq": "not-a-number"},
        _lockouts=None,
    )
    with pytest.raises(IntegrationError) as caught1:
        v2._pluto_binding_metadata(SimpleNamespace(schema=bad_init_schema), {"schema": bad_init_schema})
    assert caught1.value.code == "invalid_configuration"

    bad_type_schema = SimpleNamespace(
        _inventory={"serial": SERIAL, "poe": True, "ip": IP},
        _lockouts="corrupt-non-mapping",
    )
    with pytest.raises(IntegrationError) as caught2:
        v2._pluto_binding_metadata(SimpleNamespace(schema=bad_type_schema), {"schema": bad_type_schema})
    assert caught2.value.code == "invalid_configuration"


# --- R1-9 / R3-3: legacy pre-function_tags host serves Pluto v1 student calls without OLD_HOST_TAGS_ERROR ---


def test_legacy_host_serves_student_v1_pluto_calls_while_blocking_plain_blacklists(monkeypatch):
    rpc = RpcManager()
    vdev = dm.VirtualDevice(gid=77, host_id="legacy-host", device_id="77", kind="adalm_pluto")
    forwarded = []

    monkeypatch.setattr("remoteRF_server.server.rpc_manager.hts.host_supports_function_tags", lambda _h: False)
    monkeypatch.setattr("remoteRF_server.server.rpc_manager.hts.get_tunnel_registry", lambda create=True: object())

    def fake_forward(_reg, *, host_id, device_id, function_name, args, timeout_sec=None):
        forwarded.append((function_name, dict(args)))
        return {"rx": map_arg([1, 2])}

    monkeypatch.setattr("remoteRF_server.server.rpc_manager.hts.handle_host_device", fake_forward)

    # Normal student holder: blocked_tags=(), granted_tags=() -> succeeds on legacy host!
    res = rpc._dispatch_acquired(
        gid=77,
        dev=vdev,
        function_name="adalm_pluto:rx:CALL0",
        args={},
        blocked_tags=(),
        granted_tags=(),
    )
    assert list(unmap_arg(res["rx"])) == [1, 2]
    assert "__rrf_granted_tags" not in forwarded[-1][1]

    # Plain-blacklisted holder (blocked_tags=('TX',)): MUST still be refused with OLD_HOST_TAGS_ERROR!
    with pytest.raises(RemoteRFPolicyError, match=OLD_HOST_TAGS_ERROR):
        rpc._dispatch_acquired(
            gid=77,
            dev=vdev,
            function_name="adalm_pluto:rx:CALL0",
            args={},
            blocked_tags=("TX",),
            granted_tags=(),
        )


# --- R3-2 / D4 / R3-5 / R3-6 / R3-7 / C2: groups, admin protection, CLI, offline schema, wire grants ---


def _make_groups(tmp_path, monkeypatch):
    from remoteRF_server.server import user_group_handler as ugh

    db_dir = tmp_path / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ugh, "get_db_dir", lambda: db_dir)
    return UserGroupHandler()


def test_admin_lan_only_refused_and_lan_only_whitelisted_tags_ignored(tmp_path, monkeypatch):
    groups = _make_groups(tmp_path, monkeypatch)
    admin_row = next(g for g in groups.get_all_user_groups(include_users=False) if g["group_name"] == "admin")
    admin_id = int(admin_row["group_id"])

    assert groups.edit_user_group(group_id=admin_id, lan_only=True) is False
    refreshed = next(g for g in groups.get_all_user_groups(include_users=False) if g["group_name"] == "admin")
    assert not refreshed["lan_only"]

    g_lan = int(groups.create_user_group(
        group_name="lan-sc",
        devices_whitelist=[9],
        max_reservation_time_sec=600,
        max_reservations=1,
        lifetime_sec=0,
        lan_only=True,
        blacklisted_tags=[],
        whitelisted_tags=["SIDECAR"],
    ))
    groups.create_enrollment_codes(code_names=["LANSC1"], group_id=g_lan, uses=5, duration_sec=0)
    assert groups.enroll_user_with_code(uid=42, code_name="LANSC1")
    assert groups.get_users_whitelisted_tags(uid=42, device_id=9) == (True, False, [])


def test_cli_rejects_wildcard_whitelisted_tags_and_admin_lan_only(tmp_path, monkeypatch):
    from remoteRF_server import serverrf_cli
    from remoteRF_server.server import user_group_cli

    groups = _make_groups(tmp_path, monkeypatch)
    monkeypatch.setattr(user_group_cli, "user_group_handler", groups)

    assert serverrf_cli.cmd_groups_create([
        "bad-star", "--devices", "3", "--whitelist-tags", "*", "--yes", "--json"
    ]) != 0
    assert serverrf_cli.cmd_groups_create([
        "bad-plus-star", "--devices", "3", "--whitelist-tags", "+*", "--yes", "--json"
    ]) != 0
    assert serverrf_cli.cmd_groups_edit(["admin", "--lan-only", "--yes", "--json"]) != 0


def test_offline_local_device_schema_fallback_and_admin_group_never_blocked(tmp_path, monkeypatch):
    class _StubRadio(DeviceSchema):
        device_type = "stub_radio"
        driver_version = "1.0.0"

        @idl_expose(kind="call", tag="+SIDECAR")
        def call_sidecar(self):
            return "ok"

    gid = 812
    st = dm._DeviceState(
        dev=None, origin="local", online=False, salt="", hsh="", name="offline-radio", ident="s1", dtype="stub_radio"
    )
    saved = dm._devices.get(gid)
    with dm._state_lock:
        dm._devices[gid] = st
    try:
        monkeypatch.setattr(
            dm,
            "get_driver_class",
            lambda dt: _StubRadio if dt == "stub_radio" else (_ for _ in ()).throw(KeyError(dt)),
        )
        schema = dm.get_device_schema(gid)
        assert isinstance(schema, _StubRadio)
    finally:
        with dm._state_lock:
            if saved is None:
                dm._devices.pop(gid, None)
            else:
                dm._devices[gid] = saved

    # Admin group check grants ('*',) even when no device schema exists at all.
    groups = _make_groups(tmp_path / "adm", monkeypatch)
    admin_row = next(g for g in groups.get_all_user_groups(include_users=False) if g["group_name"] == "admin")
    groups.create_enrollment_codes(code_names=["ADM1"], group_id=int(admin_row["group_id"]), uses=5, duration_sec=0)
    assert groups.enroll_user_with_code(uid=7, code_name="ADM1")

    handler = reservation.ReservationHandler.__new__(reservation.ReservationHandler)
    handler.get_uid = lambda _u: 7
    fake_perms = SimpleNamespace(get_perms=lambda _u: [["Normal User"]])
    monkeypatch.setattr(reservation, "perms", fake_perms)
    monkeypatch.setattr(reservation, "user_group_handler", groups)

    assert handler._blocked_tags_for_holder_locked("boss", 99999) == ()
    assert handler._granted_tags_for_holder_locked("boss", 99999) == (GRANT_ALL_TAG,)


def test_host_direct_issue_grant_includes_granted_tags_claim(tmp_path, monkeypatch):
    import jwt
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key()
    monkeypatch.setattr(
        host_direct,
        "_identity",
        lambda: (tmp_path, SimpleNamespace(deployment_id="dep-test"), "lab.local"),
    )
    monkeypatch.setattr(host_direct, "load_private_key", lambda _d: priv)

    token = host_direct.issue_grant(
        "host-1",
        101,
        "rid-1",
        reservation_end=10**10,
        tag="holder-a",
        blocked_tags=("TX",),
        granted_tags=("SIDECAR",),
    )
    claims = jwt.decode(token, pub, algorithms=["EdDSA"], audience="host-1")
    assert claims["blocked_tags"] == ["TX"]
    assert claims["granted_tags"] == ["SIDECAR"]


def test_start_host_reservation_payload_carries_granted_tags(monkeypatch):
    sent = []

    class FakeRegistry:
        def send_control(self, host_id, *, kind, device_id, payload, drop_on_failure=True):
            sent.append((host_id, kind, device_id, dict(payload)))
            return True

    monkeypatch.setattr("remoteRF_server.server.device_manager.hts.get_tunnel_registry", lambda create=False: FakeRegistry())
    vdev = dm.VirtualDevice(gid=101, host_id="h1", device_id="101", kind="adalm_pluto")
    dm._start_host_reservation(
        vdev,
        bypass=True,
        blocked_tags=("TX",),
        granted_tags=("*",),
        tag="holder-admin",
    )
    assert len(sent) == 1
    assert sent[0][1] == "reservation_start"
    assert sent[0][3]["blocked_tags"] == ["TX"]
    assert sent[0][3]["granted_tags"] == ["*"]


# --- R5-4: HostDynamicV2Proxy sanitizes integration responses and error replies ---


def test_host_proxy_sanitizes_malformed_and_oversized_integration_replies(monkeypatch):
    proxy = hd.HostDynamicV2Proxy()
    proxy._sessions["hs-1"] = hd.HostSessionRoute(
        session_id="hs-1",
        gid=91,
        host_id="h1",
        device_id="91",
        is_master=True,
    )
    req = grpc_pb2.InvokeRequest(
        session_id="hs-1",
        handle="root",
        method="integration_list",
        overload_id="request",
        args=[grpc_pb2.NamedValue(name="request", value=grpc_pb2.DynamicValue(json_value="{}"))],
    )

    # 1. Success reply that also sets error submessage (empty code) -> rejected.
    bad_empty_err = grpc_pb2.InvokeResponse(
        result=grpc_pb2.DynamicValue(json_value='{"enabled":false,"integrations":[]}'),
        error=grpc_pb2.ErrorEnvelope(message="smuggled"),
    )
    monkeypatch.setattr(proxy, "_forward", lambda *a, **kw: bad_empty_err)
    with pytest.raises(RemoteRFProtocolError) as c1:
        proxy.invoke(req)
    assert c1.value.details["integration_code"] == "invalid_payload"

    # 2. Error reply carrying result or mutations -> rejected.
    bad_err_with_result = grpc_pb2.InvokeResponse(
        result=grpc_pb2.DynamicValue(json_value='{"smuggled":true}'),
        error=grpc_pb2.ErrorEnvelope(code="RemoteRFProtocolError", message="err"),
    )
    monkeypatch.setattr(proxy, "_forward", lambda *a, **kw: bad_err_with_result)
    with pytest.raises(RemoteRFProtocolError) as c2:
        proxy.invoke(req)
    assert c2.value.details["integration_code"] == "invalid_payload"

    # 3. Error reply with deeply nested details_json -> rejected cleanly (no RecursionError crash).
    depth = sys.getrecursionlimit() + 500
    bad_deep = grpc_pb2.InvokeResponse(
        error=grpc_pb2.ErrorEnvelope(
            code="RemoteRFProtocolError",
            message="deep",
            details_json="[" * depth + "]" * depth,
        ),
    )
    monkeypatch.setattr(proxy, "_forward", lambda *a, **kw: bad_deep)
    with pytest.raises(RemoteRFProtocolError) as c3:
        proxy.invoke(req)
    assert c3.value.details["integration_code"] == "invalid_payload"

    # 4. Oversized error message -> rejected with payload_limit.
    bad_big_msg = grpc_pb2.InvokeResponse(
        error=grpc_pb2.ErrorEnvelope(
            code="RemoteRFProtocolError",
            message="x" * 10_000,
        ),
    )
    monkeypatch.setattr(proxy, "_forward", lambda *a, **kw: bad_big_msg)
    with pytest.raises(RemoteRFProtocolError) as c4:
        proxy.invoke(req)
    assert c4.value.details["integration_code"] == "payload_limit"

    # 5. Oversized protobuf reply (ByteSize) -> rejected with payload_limit.
    bad_big_wire = grpc_pb2.InvokeResponse(
        result=grpc_pb2.DynamicValue(json_value='{"x":"' + ("a" * (MAX_ENVELOPE_BYTES + 20_000)) + '"}'),
    )
    monkeypatch.setattr(proxy, "_forward", lambda *a, **kw: bad_big_wire)
    with pytest.raises(RemoteRFProtocolError) as c5:
        proxy.invoke(req)
    assert c5.value.details["integration_code"] == "payload_limit"

    # 6. Clean error reply returns a fresh sanitized InvokeResponse preserving code/details.
    valid_err = grpc_pb2.InvokeResponse(
        error=error_envelope(RemoteRFProtocolError("clean", details={"integration_code": "unsupported_host"})),
    )
    monkeypatch.setattr(proxy, "_forward", lambda *a, **kw: valid_err)
    sanitized = proxy.invoke(req)
    assert sanitized is not valid_err
    assert sanitized.error.code == "RemoteRFProtocolError"
    assert json.loads(sanitized.error.details_json) == {"integration_code": "unsupported_host"}


# --- R5-7: integration_controller.__file__ stays in server package while delegating cleanly ---


def test_integration_controller_preserves_server_file_path_and_supports_patching():
    from remoterf_device_core.integrations import controller as core_controller

    ic_path = Path(integration_controller.__file__).resolve()
    assert ic_path.name == "integration_controller.py"
    assert (ic_path.parent / "dynamic_v2.py").is_file()
    assert (ic_path.parent / "device_manager.py").is_file()
    assert (ic_path.parent / "grpc_server.py").is_file()

    original = core_controller.initialize
    sentinel = object()
    with patch.object(integration_controller, "initialize", sentinel):
        assert integration_controller.initialize is sentinel
        assert core_controller.initialize is sentinel
    assert core_controller.initialize is original
    assert integration_controller.initialize is original
