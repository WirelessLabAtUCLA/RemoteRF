"""Focused regression tests for Job S2 server fixes (H-4, H-5, H-6)."""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from remoterf_device_core.drivers.adalm_pluto.pluto_schema import PlutoSchema, build_pluto_schema_v2
from remoterf_device_core.drivers.adalm_pluto.poe import PoePluto
from remoterf_device_core.hardware_access import AccessTable
from remoterf_device_core.idl.tags import GRANT_ALL_TAG
from remoterf_device_core.integrations import Manifest, Registry
from remoterf_device_core.integrations.controller import Controller
from remoterf_device_core.integrations.deployment import Configuration
from remoterf_device_core.integrations.ownership import Journal
from remoteRF_server.common.grpc import grpc_pb2
from remoteRF_server.server import device_manager as dm
from remoteRF_server.server import dynamic_v2 as v2
from remoteRF_server.server import grpc_server as server
from remoteRF_server.server import host_direct
from remoteRF_server.server import host_dynamic_v2 as hd
from remoteRF_server.server import reservation
from remoteRF_server.server.user_group_handler import UserGroupHandler
from remoteRF_server.server.v2_errors import RemoteRFPolicyError, RemoteRFSessionExpiredError


SERIAL = "104473b80a160019efff2c005a01be9b75"
IP = "192.168.4.114"


def until(predicate, timeout: float = 4.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError("condition did not hold before timeout")


class _FakeScope:
    def __init__(self, owner: str, closed: set[str]):
        self.owner = owner
        self._closed = closed
        self.released = True

    def resources_released(self) -> bool:
        return self.released

    def resource_failure(self):
        return None

    def stop(self, timeout: float = 5.0) -> bool:
        self.released = True
        return True

    def close(self) -> None:
        self.released = True
        self._closed.add(self.owner)

    def launch(self, *args, **kwargs):
        raise AssertionError("not expected in fake scope")

    def snapshot(self):
        return []

    def log_tail(self, *args, **kwargs):
        return ""


class _FakeSupervisor:
    def __init__(self):
        self.closed: set[str] = set()
        self.scopes: dict[str, _FakeScope] = {}

    def create(self, owner: str, **limits) -> _FakeScope:
        scope = _FakeScope(owner, self.closed)
        self.scopes[owner] = scope
        return scope

    def reopen(self, owner: str) -> _FakeScope:
        return self.scopes.setdefault(owner, _FakeScope(owner, self.closed))

    def describe(self) -> dict:
        return {"owners": [o for o in self.scopes if o not in self.closed]}

    def close(self) -> None:
        pass

    def disconnect(self) -> None:
        pass


def _make_poe_pluto(*, powered: bool = True, power_down_delay: float = 0.0):
    dev = object.__new__(PoePluto)
    radio = SimpleNamespace(
        dds_scales=[0.0, 0.0],
        dds_enabled=[False, False],
        tx_cyclic_buffer=False,
        loopback=0,
        tx_hardwaregain_chan0=-89.75,
        rx_dec8_filter_en=False,
        tx_int8_filter_en=False,
        disable_dds=Mock(),
        tx_destroy_buffer=Mock(),
    )

    def _release_context():
        vars(dev)["release_calls"] += 1
        vars(dev)["_pluto"] = None

    def _power_up():
        vars(dev)["power_up_calls"] += 1
        vars(dev)["_powered"] = True
        vars(dev)["_pluto"] = radio

    def _power_down():
        if power_down_delay > 0:
            time.sleep(power_down_delay)
        vars(dev)["power_down_calls"] += 1
        vars(dev)["_pluto"] = None
        vars(dev)["_powered"] = False
        vars(dev)["_power_off_failed"] = False

    vars(dev).update({
        "_ip": IP,
        "_port": "ether2",
        "_serial": SERIAL,
        "_switch": {"switch": "192.168.88.1", "user": "admin", "password": "pw"},
        "_lock": threading.RLock(),
        "_powered": powered,
        "_power_off_failed": False,
        "fault": None,
        "_pluto": radio if powered else None,
        "release_calls": 0,
        "power_up_calls": 0,
        "power_down_calls": 0,
        "release_context": _release_context,
        "power_up": _power_up,
        "power_down": _power_down,
        "close": _power_down,
    })
    return dev


def _start_sidecar_rig(
    tmp_path: Path,
    monkeypatch,
    *,
    gid: int,
    salt: str = "",
    hsh: str = "",
    bypass: bool = False,
    granted_tags: tuple[str, ...] = (),
):
    dev = _make_poe_pluto(powered=True)
    init = {"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"}
    inv = PlutoSchema()
    inv.bind_inventory(init)
    inv.bind(dev)

    prepare_calls: list[float] = []
    monkeypatch.setattr(inv, "prepare_for_holder", lambda: prepare_calls.append(time.monotonic()))
    monkeypatch.setattr(inv, "reset_for_next_holder", lambda: None)

    access = AccessTable()
    journal = Journal(tmp_path / "journal")
    access.configure({gid: f"adalm_pluto:serial:{SERIAL}"}, journal)

    definition = Manifest.from_dict({
        "id": "org.example.pluto_sidecar",
        "version": "1.0.0",
        "contract_version": "0.1",
        "factory": "test_adapter:create",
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
    supervisor = _FakeSupervisor()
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

    state = dm._DeviceState(
        dev=inv,
        origin="local",
        online=True,
        salt=salt,
        hsh=hsh,
        name=f"pluto-{gid}",
        ident=SERIAL,
        dtype="adalm_pluto",
        lockout_bypass=bypass,
        granted_tags=tuple(granted_tags),
    )
    monkeypatch.setitem(dm._devices, gid, state)
    monkeypatch.setattr(dm, "hardware_access", access)
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "session_manager", manager)
    monkeypatch.setattr(dm, "_sync_host_devices", lambda force=False: None)
    monkeypatch.setattr(dm, "_reservation_end_callbacks", [lambda g: manager.close_gid(g, wait=False)])

    return SimpleNamespace(
        gid=gid,
        dev=dev,
        inv=inv,
        state=state,
        access=access,
        journal=journal,
        controller=controller,
        manager=manager,
        definition=definition,
        stopped_ev=stopped_ev,
        prepare_calls=prepare_calls,
    )


# ---------------------------------------------------------------------------
# H-4 (server wiring half): integrations.close() synchronously BEFORE
# close_local_devices(), and close_local_devices() does not skip a gate-owned
# PoE Pluto (and keeps its gate/journal owner intact).
# ---------------------------------------------------------------------------


def test_h4_server_shutdown_runs_integrations_close_before_device_close(monkeypatch):
    order: list[tuple[str, int]] = []
    main_tid = threading.get_ident()

    def close_all(*, stop_admission=False):
        assert stop_admission is True
        order.append(("close_all", threading.get_ident()))

    def close_integrations():
        order.append(("integrations.close", threading.get_ident()))

    def close_devices():
        order.append(("close_local_devices", threading.get_ident()))

    monkeypatch.setattr(
        server,
        "session_manager",
        SimpleNamespace(
            close_all=close_all,
            integrations=SimpleNamespace(close=close_integrations),
        ),
    )
    monkeypatch.setattr(server, "close_local_devices", close_devices)
    monkeypatch.setattr(server, "host_session_proxy", Mock())
    monkeypatch.setattr(server, "direct_path", Mock())
    monkeypatch.setattr(server, "transport_counters", Mock())

    transport = Mock()
    transport.stop.return_value = Mock()
    runtime = server.ServerRuntime(transport, None, threading.Event(), None, "127.0.0.1", 0, 0)
    runtime.stop(grace_sec=0.0)

    names = [name for name, _ in order]
    assert names == ["close_all", "integrations.close", "close_local_devices"]
    assert all(tid == main_tid for _, tid in order)


def test_h4_server_startup_failure_runs_integrations_close_before_device_close(tmp_path, monkeypatch):
    order: list[str] = []

    cert_dir = tmp_path / "certs"
    cert_dir.mkdir()
    (cert_dir / "server.key").write_bytes(b"k")
    (cert_dir / "server.crt").write_bytes(b"c")

    fake_grpc_server = Mock()
    fake_grpc_server.add_secure_port.return_value = 50051

    monkeypatch.setattr(server.grpc, "server", lambda *a, **kw: fake_grpc_server)
    monkeypatch.setattr(server, "_load_server_credentials", lambda _d: object())
    monkeypatch.setattr(
        "remoteRF_server.server.federation.legacy_state.acquire_runtime_writer_lock",
        lambda _d: Mock(),
    )
    monkeypatch.setattr("remoteRF_server.server.federation.runtime.federation_enabled", lambda: False)
    monkeypatch.setattr("remoteRF_server.server.deployment.capabilities.register_capabilities", lambda _s: None)
    monkeypatch.setattr("remoteRF_server.server.federation.destination.register_grpc_federation", lambda _s, _e: None)
    monkeypatch.setattr(server.grpc_pb2_grpc, "add_GenericRPCServicer_to_server", lambda *a: None)
    monkeypatch.setattr(server.grpc_pb2_grpc, "add_DynamicControlV2Servicer_to_server", lambda *a: None)
    monkeypatch.setattr(server.grpc_pb2_grpc, "add_SampleDataV1Servicer_to_server", lambda *a: None)
    monkeypatch.setattr(
        server,
        "session_manager",
        SimpleNamespace(
            resume_admission=lambda: None,
            close_all=lambda stop_admission=False: order.append("close_all"),
            integrations=SimpleNamespace(close=lambda: order.append("integrations.close")),
        ),
    )
    monkeypatch.setattr(server, "host_session_proxy", Mock())
    monkeypatch.setattr(server, "direct_path", None)
    monkeypatch.setattr(server, "close_local_devices", lambda: order.append("close_local_devices"))
    monkeypatch.setattr(
        "remoteRF_server.server.integration_controller.initialize",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        server,
        "start_cert_provider",
        Mock(side_effect=RuntimeError("cert boom")),
    )

    with pytest.raises(RuntimeError, match="cert boom"):
        server.start_server_runtime(
            bind_host="127.0.0.1",
            grpc_port=50051,
            certificate_port=50052,
            cert_dir=cert_dir,
            include_host_tunnel=False,
            run_reservation_updates=False,
        )

    assert order == ["close_all", "integrations.close", "close_local_devices"]


_SIGTERM_CHILD = r'''
import json, signal, sys, threading, time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from remoteRF_server.server import grpc_server as server

out_dir = Path(sys.argv[1])
events = []
main_tid = threading.get_ident()

def close_all(*, stop_admission=False):
    assert stop_admission
    events.append(("close_all", threading.get_ident() == main_tid))

def close_integrations():
    time.sleep(0.75)  # longer than old 0.5s budget
    events.append(("integrations.close", threading.get_ident() == main_tid))

def close_devices():
    events.append(("close_local_devices", threading.get_ident() == main_tid))

server.session_manager = SimpleNamespace(
    close_all=close_all,
    integrations=SimpleNamespace(close=close_integrations),
)
server.close_local_devices = close_devices
server.host_session_proxy = Mock()
server.direct_path = Mock()
server.transport_counters = Mock()
transport = Mock()
transport.stop.return_value = Mock()
rt = server.ServerRuntime(transport, None, threading.Event(), None, "127.0.0.1", 0, 0)
rt.wait = lambda: ((out_dir / "ready").write_text("ok"), threading.Event().wait(30))
server.start_server_runtime = lambda: rt
server.start_agent = lambda: None
server.welcome = lambda: None

server.headless_main()
(out_dir / "events.json").write_text(json.dumps(events))
'''


def test_h4_server_real_sigterm_waits_synchronously_for_slow_integrations_close(tmp_path):
    env = {
        **os.environ,
        "GRPC_PORT": "50051",
        "CERT_PORT": "50052",
        "REMOTERF_BIND_HOST": "127.0.0.1",
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_DATA_HOME": str(tmp_path / "data"),
    }
    child = subprocess.Popen(
        [sys.executable, "-c", _SIGTERM_CHILD, str(tmp_path)],
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        until(lambda: (tmp_path / "ready").exists(), timeout=10.0)
        t0 = time.monotonic()
        child.send_signal(signal.SIGTERM)
        stdout, stderr = child.communicate(timeout=10.0)
        elapsed = time.monotonic() - t0
        assert child.returncode == 0, (stdout, stderr)
        assert elapsed >= 0.7
        events = json.loads((tmp_path / "events.json").read_text())
        assert events == [
            ["close_all", True],
            ["integrations.close", True],
            ["close_local_devices", True],
        ]
    finally:
        if child.poll() is None:
            child.kill()
            child.communicate(timeout=3)


def test_h4_server_close_local_devices_powers_down_gate_owned_poe_pluto_and_keeps_owner(tmp_path, monkeypatch):
    gid = 8401
    dev = _make_poe_pluto(powered=True, power_down_delay=0.7)
    inv = PlutoSchema()
    inv.bind_inventory({"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"})
    inv.bind(dev)

    access = AccessTable()
    journal = Journal(tmp_path / "journal")
    access.configure({gid: f"adalm_pluto:serial:{SERIAL}"}, journal)
    gate = access.gate(gid)
    lease = gate.claim(session="sess-owned", generation=1, integration="org.example.pluto_sidecar")
    assert lease and gate.snapshot()["owner"] is not None

    state = dm._DeviceState(
        dev=inv,
        origin="local",
        online=True,
        salt="",
        hsh="",
        name="owned-poe-pluto",
        ident=SERIAL,
        dtype="adalm_pluto",
    )
    monkeypatch.setattr(dm, "_devices", {gid: state})
    monkeypatch.setattr(dm, "hardware_access", access)
    monkeypatch.setattr(v2, "hardware_access", access)
    try:
        closed = dm.close_local_devices(poe_timeout=5.0)
        assert closed == 1
        assert vars(dev)["power_down_calls"] == 1
        assert vars(dev)["_powered"] is False
        # Ownership record MUST remain intact until verified recovery!
        assert gate.snapshot()["owner"] is not None
        assert f"adalm_pluto:serial:{SERIAL}" in journal.records()
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# H-6: master-token sidecar started on a free device ends & parks when a
# student's reservation starts (local server + host proxy).
# ---------------------------------------------------------------------------


def test_h6_server_master_token_sidecar_on_free_device_stopped_when_student_reserves(tmp_path, monkeypatch):
    gid = 8601
    master = "MasterSecretS2"
    monkeypatch.setattr(dm, "_get_master_token", lambda: master)
    rig = _start_sidecar_rig(tmp_path, monkeypatch, gid=gid, salt="", hsh="", bypass=False, granted_tags=())

    try:
        # Operator starts sidecar with parsed master token while the device is FREE.
        master_tok = f"{master}_{gid}"
        session = rig.manager.open(master_tok)
        assert session.reservation == ("", "")
        listed = rig.manager.invoke(session.session_id, session.root_handle, "integration_list", {"request": {}})[0]
        started = rig.manager.invoke(
            session.session_id,
            session.root_handle,
            "integration_start",
            {"request": {
                "integration_id": rig.definition.integration_id,
                "profile": "rx",
                "configuration": {},
                "request_key": "master-run-1",
                "generation": listed["generation"],
            }},
        )[0]
        op_id = started["operation_id"]
        until(
            lambda: rig.manager.invoke(
                session.session_id,
                session.root_handle,
                "integration_status",
                {"request": {"operation_id": op_id}},
            )[0]["state"] == "RUNNING"
        )
        assert rig.access.blocked(gid)
        assert vars(rig.dev)["power_down_calls"] == 0

        # A student's reservation now starts on this previously free device!
        dm.set_device(gid, "stu-salt", "stu-hash", bypass=False)

        assert rig.stopped_ev.wait(3.0), "master-token sidecar must stop when student reservation starts"
        until(lambda: not rig.access.blocked(gid))
        assert vars(rig.dev)["power_down_calls"] == 1
        assert vars(rig.dev)["_powered"] is False
        assert rig.journal.records() == {}
        until(lambda: len(rig.prepare_calls) == 1)

        # Student v1 access succeeds (no device_owned).
        with dm.hardware_access.native(gid):
            pass
    finally:
        rig.controller.shutdown()
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        rig.controller.close()


def test_h6_server_host_proxy_master_route_closed_when_reservation_starts_on_free_device(monkeypatch):
    gid = 8602
    vdev = dm.VirtualDevice(gid=gid, host_id="host-s2", device_id=str(gid), kind="adalm_pluto")
    st = dm._DeviceState(
        dev=vdev,
        origin="host",
        online=True,
        salt="",
        hsh="",
        name="host-pluto",
        ident=SERIAL,
        dtype="adalm_pluto",
    )
    monkeypatch.setitem(dm._devices, gid, st)
    monkeypatch.setattr(dm, "_sync_host_devices", lambda force=False: None)

    proxy = hd.HostDynamicV2Proxy()
    proxy._sessions["master-host-sess"] = hd.HostSessionRoute(
        session_id="master-host-sess",
        gid=gid,
        host_id="host-s2",
        device_id=str(gid),
        reservation_tag="",
        is_master=True,
        granted_tags=(GRANT_ALL_TAG,),
        schema_v2=build_pluto_schema_v2(),
    )
    forwarded_closes: list[str] = []
    close_done = threading.Event()

    def fake_close_session(req):
        forwarded_closes.append(req.session_id)
        with proxy._lock:
            proxy._sessions.pop(req.session_id, None)
        close_done.set()
        return grpc_pb2.CloseResponse(closed=True)

    monkeypatch.setattr(proxy, "close_session", fake_close_session)
    monkeypatch.setattr(hd, "host_session_proxy", proxy)

    sent_controls: list[tuple] = []

    class _Reg:
        def send_control(self, host_id, *, kind, device_id, payload, drop_on_failure=True):
            sent_controls.append((host_id, kind, device_id, dict(payload)))
            return True

    monkeypatch.setattr(dm.hts, "get_tunnel_registry", lambda create=False: _Reg())

    dm.set_device(gid, "stu-salt", "stu-hash", bypass=False)

    # Immediately refuses any further invoke on the stale master route.
    with pytest.raises(RemoteRFSessionExpiredError):
        proxy._route("master-host-sess")

    assert close_done.wait(2.0)
    assert forwarded_closes == ["master-host-sess"]
    assert len(sent_controls) == 1
    assert sent_controls[0][1] == "reservation_start"


# ---------------------------------------------------------------------------
# H-5: editing whitelisted_tags or admin-group membership re-evaluates active
# holders, recomputes granted_tags, and closes revoked Pluto v2 sessions.
# ---------------------------------------------------------------------------


def _make_res_and_groups(tmp_path: Path, monkeypatch, *, gid: int, username: str, uid: int, salt: str, hsh: str):
    from remoteRF_server.server import user_group_handler as ugh

    db_dir = tmp_path / "db"
    db_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(ugh, "get_db_dir", lambda: db_dir)
    groups = UserGroupHandler()

    res_db = db_dir / "reservations.db"
    now = datetime.now()
    with sqlite3.connect(res_db) as conn:
        conn.executescript(
            """
            CREATE TABLE Reservations (
                res_id INTEGER PRIMARY KEY, username TEXT, device_id INTEGER,
                start_time TEXT, end_time TEXT, salt TEXT, hash TEXT
            );
            CREATE TABLE RetiredTokens (
                salt TEXT NOT NULL, hash TEXT NOT NULL, retired_at INTEGER NOT NULL,
                PRIMARY KEY (salt, hash)
            );
            """
        )
        conn.execute(
            "INSERT INTO Reservations VALUES (1, ?, ?, ?, ?, ?, ?)",
            (
                username,
                gid,
                (now - timedelta(minutes=1)).isoformat(),
                (now + timedelta(minutes=10)).isoformat(),
                salt,
                hsh,
            ),
        )

    handler = reservation.ReservationHandler.__new__(reservation.ReservationHandler)
    handler.filepath = res_db
    handler.lock = threading.RLock()
    handler._clean_expired_reservations = Mock()
    handler._account_security_state_locked = Mock(return_value="native")
    handler.get_uid = Mock(return_value=uid)

    fake_perms = SimpleNamespace(get_perms=lambda _u: [["Normal User"]])
    monkeypatch.setattr(reservation, "user_group_handler", groups)
    monkeypatch.setattr(reservation, "reservation_handler", handler)
    monkeypatch.setattr(reservation, "perms", fake_perms)
    return groups, handler


def test_h5_edit_whitelisted_tags_revokes_live_grant_and_closes_pluto_v2_session(tmp_path, monkeypatch):
    gid = 8501
    token = "alice-res-token"
    salt = "alice-salt"
    hsh = "alice-hash"

    groups, handler = _make_res_and_groups(tmp_path, monkeypatch, gid=gid, username="alice", uid=11, salt=salt, hsh=hsh)
    g_sc = int(groups.create_user_group(
        group_name="sidecar-lab",
        devices_whitelist=[gid],
        max_reservation_time_sec=600,
        max_reservations=2,
        lifetime_sec=0,
        lan_only=False,
        blacklisted_tags=[],
        whitelisted_tags=["SIDECAR"],
    ))
    groups.create_enrollment_codes(code_names=["SC1"], group_id=g_sc, uses=5, duration_sec=0)
    assert groups.enroll_user_with_code(uid=11, code_name="SC1")

    rig = _start_sidecar_rig(tmp_path, monkeypatch, gid=gid, salt="", hsh="")
    monkeypatch.setattr(dm, "validate_token", lambda s, h, t: (s, h, t) == (salt, hsh, token))

    try:
        handler.update_devices()
        assert dm.get_device_granted_tags(gid) == ("SIDECAR",)

        session = rig.manager.open(token)
        listed = rig.manager.invoke(session.session_id, session.root_handle, "integration_list", {"request": {}})[0]
        started = rig.manager.invoke(
            session.session_id,
            session.root_handle,
            "integration_start",
            {"request": {
                "integration_id": rig.definition.integration_id,
                "profile": "rx",
                "configuration": {},
                "request_key": "alice-run-1",
                "generation": listed["generation"],
            }},
        )[0]
        op_id = started["operation_id"]
        until(
            lambda: rig.manager.invoke(
                session.session_id,
                session.root_handle,
                "integration_status",
                {"request": {"operation_id": op_id}},
            )[0]["state"] == "RUNNING"
        )
        assert rig.access.blocked(gid)

        # Edit the group's whitelisted_tags to remove SIDECAR mid-reservation!
        assert groups.edit_user_group(group_id=g_sc, whitelisted_tags=[]) is True

        assert dm.get_device_granted_tags(gid) == ()
        assert session.closed is True
        assert rig.stopped_ev.wait(3.0), "sidecar must stop when whitelisted_tags grant is removed"
        until(lambda: not rig.access.blocked(gid))
        assert vars(rig.dev)["power_down_calls"] == 1
        assert rig.journal.records() == {}

        # A freshly opened session can no longer invoke +SIDECAR methods.
        new_session = rig.manager.open(token)
        with pytest.raises(RemoteRFPolicyError, match=r"\+SIDECAR"):
            rig.manager.invoke(new_session.session_id, new_session.root_handle, "integration_list", {"request": {}})
    finally:
        rig.controller.shutdown()
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        rig.controller.close()


def test_h5_removing_user_from_admin_group_revokes_live_grant_on_local_and_host_pluto(tmp_path, monkeypatch):
    gid = 8502
    host_gid = 8503
    token = "boss-res-token"
    salt = "boss-salt"
    hsh = "boss-hash"

    groups, handler = _make_res_and_groups(tmp_path, monkeypatch, gid=gid, username="boss", uid=22, salt=salt, hsh=hsh)
    admin_row = next(g for g in groups.get_all_user_groups(include_users=False) if g["group_name"] == "admin")
    admin_id = int(admin_row["group_id"])
    g_global = int(groups.create_user_group(
        group_name="global",
        devices_whitelist=[gid, host_gid],
        max_reservation_time_sec=600,
        max_reservations=4,
        lifetime_sec=0,
        lan_only=False,
        blacklisted_tags=[],
        whitelisted_tags=[],
    ))
    groups.create_enrollment_codes(code_names=["ADM_H5"], group_id=admin_id, uses=5, duration_sec=0)
    groups.create_enrollment_codes(code_names=["GLB_H5"], group_id=g_global, uses=5, duration_sec=0)
    assert groups.enroll_user_with_code(uid=22, code_name="ADM_H5")
    assert groups.enroll_user_with_code(uid=22, code_name="GLB_H5")

    # Add a second active reservation for boss on a host-attached PoE Pluto.
    now = datetime.now()
    with sqlite3.connect(handler.filepath) as conn:
        conn.execute(
            "INSERT INTO Reservations VALUES (2, 'boss', ?, ?, ?, 'hsalt', 'hhash')",
            (host_gid, (now - timedelta(minutes=1)).isoformat(), (now + timedelta(minutes=10)).isoformat()),
        )

    rig = _start_sidecar_rig(tmp_path, monkeypatch, gid=gid, salt="", hsh="")
    monkeypatch.setattr(dm, "validate_token", lambda s, h, t: (s, h, t) == (salt, hsh, token))

    # Host Pluto state + host_session_proxy route + host_direct refresher.
    vdev = dm.VirtualDevice(gid=host_gid, host_id="host-h5", device_id=str(host_gid), kind="adalm_pluto")
    host_st = dm._DeviceState(
        dev=vdev,
        origin="host",
        online=True,
        salt="",
        hsh="",
        name="host-pluto-h5",
        ident=SERIAL,
        dtype="adalm_pluto",
    )
    monkeypatch.setitem(dm._devices, host_gid, host_st)

    proxy = hd.HostDynamicV2Proxy()
    proxy._sessions["boss-host-pluto"] = hd.HostSessionRoute(
        session_id="boss-host-pluto",
        gid=host_gid,
        host_id="host-h5",
        device_id=str(host_gid),
        reservation_tag=dm.reservation_tag("hsalt", "hhash"),
        granted_tags=(GRANT_ALL_TAG,),
        is_master=False,
        schema_v2=build_pluto_schema_v2(),
    )
    host_close_ev = threading.Event()
    monkeypatch.setattr(
        proxy,
        "close_session",
        lambda req: (proxy._sessions.pop(req.session_id, None), host_close_ev.set(), grpc_pb2.CloseResponse(closed=True))[2],
    )
    monkeypatch.setattr(hd, "host_session_proxy", proxy)

    sent_controls: list[tuple] = []

    class _Reg:
        def send_control(self, host_id, *, kind, device_id, payload, drop_on_failure=True):
            sent_controls.append((host_id, kind, device_id, dict(payload)))
            return True

    monkeypatch.setattr(dm.hts, "get_tunnel_registry", lambda create=False: _Reg())
    monkeypatch.setattr(host_direct.hts, "get_tunnel_registry", lambda create=False: _Reg())
    fake_timer = Mock()
    monkeypatch.setitem(host_direct._refreshers, ("host-h5", host_gid), (object(), object(), fake_timer, "rid-h5"))

    try:
        handler.update_devices()
        assert dm.get_device_policy(gid) == (True, (), (GRANT_ALL_TAG,))
        assert dm.get_device_policy(host_gid) == (True, (), (GRANT_ALL_TAG,))

        # Boss starts a sidecar on the local Pluto while in admin group.
        session = rig.manager.open(token)
        listed = rig.manager.invoke(session.session_id, session.root_handle, "integration_list", {"request": {}})[0]
        started = rig.manager.invoke(
            session.session_id,
            session.root_handle,
            "integration_start",
            {"request": {
                "integration_id": rig.definition.integration_id,
                "profile": "rx",
                "configuration": {},
                "request_key": "boss-run-1",
                "generation": listed["generation"],
            }},
        )[0]
        op_id = started["operation_id"]
        until(
            lambda: rig.manager.invoke(
                session.session_id,
                session.root_handle,
                "integration_status",
                {"request": {"operation_id": op_id}},
            )[0]["state"] == "RUNNING"
        )
        sent_controls.clear()

        # Remove boss from the built-in admin group directly in usergroups.db (as out-of-process/SQL edit).
        with sqlite3.connect(groups.filepath) as conn:
            conn.execute("DELETE FROM UsersLookup WHERE user_id = ? AND group_id = ?", (22, admin_id))
            conn.commit()

        # Next update_devices() tick notices usergroups.db changed and re-evaluates active holders!
        handler.update_devices()

        assert dm.get_device_policy(gid) == (False, (), ())
        assert dm.get_device_policy(host_gid) == (False, (), ())
        assert session.closed is True
        assert rig.stopped_ev.wait(3.0), "local sidecar must stop when holder is removed from admin"
        until(lambda: not rig.access.blocked(gid))
        assert vars(rig.dev)["power_down_calls"] == 1
        assert rig.journal.records() == {}

        # Host proxy Pluto session closed, direct-path grant revoked, and resync sent with empty granted_tags.
        assert host_close_ev.wait(2.0)
        fake_timer.cancel.assert_called_once()
        assert any(kind == "revoke" and payload.get("rid") == "rid-h5" for _, kind, _, payload in sent_controls)
        resyncs = [payload for _, kind, _, payload in sent_controls if kind == "reservation_start" and payload.get("resync")]
        assert len(resyncs) == 1
        assert resyncs[0]["lockout_bypass"] is False
        assert "granted_tags" not in resyncs[0]
    finally:
        host_direct._refreshers.pop(("host-h5", host_gid), None)
        rig.controller.shutdown()
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        rig.controller.close()
