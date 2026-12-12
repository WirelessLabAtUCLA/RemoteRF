"""Focused regression tests for Job S2 host fixes (H-4, H-5, H-6)."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from remoterf_device_core.drivers.adalm_pluto.pluto_schema import PlutoSchema
from remoterf_device_core.drivers.adalm_pluto.poe import PoePluto
from remoterf_device_core.hardware_access import AccessTable
from remoterf_device_core.idl.tags import GRANT_ALL_TAG
from remoterf_device_core.integrations import Manifest, Registry
from remoterf_device_core.integrations.controller import Controller
from remoterf_device_core.integrations.deployment import Configuration
from remoterf_device_core.integrations.ownership import Journal
from remoteRF_host.server import device_manager as dm
from remoteRF_host.server import dynamic_v2 as v2
from remoteRF_host.server import tunnel_agent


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


def _start_host_sidecar_rig(
    tmp_path: Path,
    monkeypatch,
    *,
    gid: int,
    epoch: int = 0,
    reservation_tag: str = "",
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
        "factory": "test_host_adapter:create",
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

    st = dm._DeviceState(
        schema=inv,
        name=f"host-pluto-{gid}",
        ident=SERIAL,
        dtype="adalm_pluto",
        init=init,
        epoch=epoch,
        reservation_tag=reservation_tag,
        granted_tags=tuple(granted_tags),
    )
    monkeypatch.setitem(dm._devices, gid, st)
    monkeypatch.setattr(dm, "hardware_access", access)
    monkeypatch.setattr(v2, "hardware_access", access)
    monkeypatch.setattr(v2, "session_manager", manager)
    monkeypatch.setattr(dm, "_reservation_end_callbacks", [lambda g: manager.close_gid(g, wait=False)])

    return SimpleNamespace(
        gid=gid,
        dev=dev,
        inv=inv,
        st=st,
        access=access,
        journal=journal,
        controller=controller,
        manager=manager,
        definition=definition,
        stopped_ev=stopped_ev,
        prepare_calls=prepare_calls,
    )


# ---------------------------------------------------------------------------
# H-4 (host wiring half): synchronous integrations.close() BEFORE device close
# and process exit, bounded in-flight RPC grace, and gate-owned PoE Pluto close.
# ---------------------------------------------------------------------------


def test_h4_host_shutdown_drains_rpcs_and_closes_integrations_before_devices():
    order: list[tuple[str, int]] = []
    main_tid = threading.get_ident()
    rpc_finished = threading.Event()

    cfg = tunnel_agent.AgentConfig(
        server_host="127.0.0.1",
        server_port=50051,
        net_env_path="",
        host_env_path="",
        devices_yaml_path="",
    )
    agent = tunnel_agent.HostTunnelAgent(cfg)
    direct = Mock()
    agent._direct_host = direct

    # Simulate an in-flight RPC thread that finishes within the 1.0s grace.
    def in_flight_rpc():
        time.sleep(0.15)
        order.append(("rpc_finished", threading.get_ident()))
        rpc_finished.set()

    th = threading.Thread(target=in_flight_rpc, daemon=True)
    with agent._rpc_threads_lock:
        agent._rpc_threads.add(th)
    th.start()

    sm = SimpleNamespace(
        close_all=lambda stop_admission=False: (
            assert_true(stop_admission),
            order.append(("close_all", threading.get_ident())),
        ),
        integrations=SimpleNamespace(
            close=lambda: order.append(("integrations.close", threading.get_ident())),
        ),
    )
    dm_stub = SimpleNamespace(
        close_local_devices=lambda: order.append(("close_local_devices", threading.get_ident())),
    )

    tunnel_agent._shutdown_host(agent, grace_sec=1.0, session_manager=sm, device_manager=dm_stub)

    assert rpc_finished.is_set()
    direct.close_all.assert_called_once()
    names = [name for name, _ in order]
    assert names == ["close_all", "rpc_finished", "integrations.close", "close_local_devices"]
    assert order[0][1] == main_tid
    assert order[2][1] == main_tid
    assert order[3][1] == main_tid


def assert_true(value: bool) -> None:
    assert value is True


_HOST_SIGTERM_CHILD = r'''
import hashlib, json, signal, sys, threading, time
from pathlib import Path
from types import SimpleNamespace
from remoteRF_host.server import tunnel_agent
from remoteRF_host.server import dynamic_v2

tmp = Path(sys.argv[1])
cfg_dir = tmp / "cfg"
cfg_dir.mkdir(parents=True, exist_ok=True)
ca = cfg_dir / "ca.crt"
ca.write_bytes(b"fake-ca")
pin = hashlib.sha256(ca.read_bytes()).hexdigest()
(cfg_dir / "net.env").write_text(
    f"REMOTERF_ADDR=127.0.0.1:50051\nREMOTERF_CA_CERT={ca}\nREMOTERF_CA_SHA256={pin}\n"
)
(cfg_dir / "host.env").write_text("HOST_ID=h-sig\nHOST_TOKEN=tok\n")
(cfg_dir / "devices.yml").write_text("devices: []\n")

events = []
main_tid = threading.get_ident()

def close_all(*, stop_admission=False):
    assert stop_admission
    events.append(("close_all", threading.get_ident() == main_tid))
    # Repeated SIGTERM during cleanup must not interrupt integrations.close()!
    signal.raise_signal(signal.SIGTERM)

def close_integrations():
    time.sleep(0.75)  # exceeds old 0.5s budget
    events.append(("integrations.close", threading.get_ident() == main_tid))

def close_devices():
    events.append(("close_local_devices", threading.get_ident() == main_tid))

tunnel_agent._cfg_dir = lambda: cfg_dir
tunnel_agent._devices_yaml_path = lambda: cfg_dir / "devices.yml"
tunnel_agent._device_manager = SimpleNamespace(
    initialize_integrations=lambda: None,
    close_local_devices=close_devices,
)
dynamic_v2.session_manager = SimpleNamespace(
    close_all=close_all,
    integrations=SimpleNamespace(close=close_integrations),
)

def fake_run_forever(self):
    (tmp / "ready").write_text("ok")
    threading.Event().wait(30)

tunnel_agent.HostTunnelAgent.run_forever = fake_run_forever

previous = signal.getsignal(signal.SIGTERM)
tunnel_agent.main()
assert signal.getsignal(signal.SIGTERM) is previous
(tmp / "events.json").write_text(json.dumps(events))
'''


def test_h4_host_real_sigterm_waits_synchronously_for_slow_integrations_close(tmp_path):
    child = subprocess.Popen(
        [sys.executable, "-c", _HOST_SIGTERM_CHILD, str(tmp_path)],
        env=dict(os.environ),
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


def test_h4_host_close_local_devices_powers_down_gate_owned_poe_pluto_and_keeps_owner(tmp_path, monkeypatch):
    gid = 9401
    dev = _make_poe_pluto(powered=True, power_down_delay=0.7)
    inv = PlutoSchema()
    inv.bind_inventory({"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"})
    inv.bind(dev)

    access = AccessTable()
    journal = Journal(tmp_path / "journal")
    access.configure({gid: f"adalm_pluto:serial:{SERIAL}"}, journal)
    gate = access.gate(gid)
    lease = gate.claim(session="host-sess-owned", generation=1, integration="org.example.pluto_sidecar")
    assert lease and gate.snapshot()["owner"] is not None

    st = dm._DeviceState(
        schema=inv,
        name="host-owned-pluto",
        ident=SERIAL,
        dtype="adalm_pluto",
        init={"serial": SERIAL, "poe": True, "ip": IP, "poe_port": "ether2"},
    )
    monkeypatch.setattr(dm, "_devices", {gid: st})
    monkeypatch.setattr(dm, "hardware_access", access)
    monkeypatch.setattr(v2, "hardware_access", access)
    try:
        closed = dm.close_local_devices(poe_timeout=5.0)
        assert closed == 1
        assert vars(dev)["power_down_calls"] == 1
        assert vars(dev)["_powered"] is False
        assert gate.snapshot()["owner"] is not None
        assert f"adalm_pluto:serial:{SERIAL}" in journal.records()
    finally:
        journal.close()


# ---------------------------------------------------------------------------
# H-6 (host): master-token sidecar opened while device is free (empty tag)
# ends and safe-parks when a student reservation starts (resync False or True).
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("resync", [False, True])
def test_h6_host_free_device_master_sidecar_stopped_when_reservation_starts(tmp_path, monkeypatch, resync):
    gid = 9601 if not resync else 9602
    rig = _start_host_sidecar_rig(
        tmp_path,
        monkeypatch,
        gid=gid,
        epoch=0,
        reservation_tag="",
        granted_tags=(),
    )

    try:
        bypass_tok = v2.GRANT_MASTER_BYPASS.set(True)
        try:
            session = rig.manager.open(dm.make_host_bridge_token(gid))
            assert session.bypass_tag_blacklist is True
            listed = rig.manager.invoke(session.session_id, session.root_handle, "integration_list", {"request": {}})[0]
            started = rig.manager.invoke(
                session.session_id,
                session.root_handle,
                "integration_start",
                {"request": {
                    "integration_id": rig.definition.integration_id,
                    "profile": "rx",
                    "configuration": {},
                    "request_key": "host-master-1",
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
        finally:
            v2.GRANT_MASTER_BYPASS.reset(bypass_tok)

        assert rig.access.blocked(gid)
        assert vars(rig.dev)["power_down_calls"] == 0

        # Student reservation starts on the previously free host device!
        fut = dm.prepare_reservation(gid, bypass=False, tag="holder-student", resync=resync)

        assert rig.stopped_ev.wait(3.0), "host master-token sidecar must stop on reservation_start"
        until(lambda: not rig.access.blocked(gid))
        assert vars(rig.dev)["power_down_calls"] == 1
        assert vars(rig.dev)["_powered"] is False
        assert rig.journal.records() == {}
        if not resync:
            assert fut is not None
            fut.result(3.0)
            assert len(rig.prepare_calls) == 1
    finally:
        dm._reservation_hooks.pop(gid, None)
        dm._reservation_hook_counts.pop(gid, None)
        rig.controller.shutdown()
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        rig.controller.close()


# ---------------------------------------------------------------------------
# H-5 (host): policy resync revoking granted_tags closes Pluto v2 session and
# parks running sidecar; retaining the grant keeps the session alive.
# ---------------------------------------------------------------------------


def test_h5_host_resync_grant_revocation_closes_pluto_v2_session_and_parks_sidecar(tmp_path, monkeypatch):
    gid = 9501
    rig = _start_host_sidecar_rig(
        tmp_path,
        monkeypatch,
        gid=gid,
        epoch=1,
        reservation_tag="holder-a",
        granted_tags=(GRANT_ALL_TAG,),
    )

    try:
        session = rig.manager.open(dm.make_host_bridge_token(gid))
        listed = rig.manager.invoke(session.session_id, session.root_handle, "integration_list", {"request": {}})[0]
        started = rig.manager.invoke(
            session.session_id,
            session.root_handle,
            "integration_start",
            {"request": {
                "integration_id": rig.definition.integration_id,
                "profile": "rx",
                "configuration": {},
                "request_key": "host-h5-1",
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

        # Narrow grant from '*' to explicit 'SIDECAR': holder still has the grant, session stays alive.
        dm.prepare_reservation(gid, bypass=False, tag="holder-a", resync=True, granted_tags=("SIDECAR",))
        assert session.closed is False
        assert session.granted_tags == ("SIDECAR",)
        assert rig.manager.invoke(
            session.session_id,
            session.root_handle,
            "integration_status",
            {"request": {"operation_id": op_id}},
        )[0]["state"] == "RUNNING"

        # Now revoke SIDECAR grant via resync: Pluto v2 session closes and sidecar safe-parks!
        dm.prepare_reservation(gid, bypass=False, tag="holder-a", resync=True, granted_tags=())
        assert rig.st.granted_tags == ()
        assert session.closed is True
        assert rig.stopped_ev.wait(3.0), "host sidecar must stop when grant is revoked"
        until(lambda: not rig.access.blocked(gid))
        assert vars(rig.dev)["power_down_calls"] == 1
        assert rig.journal.records() == {}
    finally:
        dm._reservation_hooks.pop(gid, None)
        dm._reservation_hook_counts.pop(gid, None)
        rig.controller.shutdown()
        rig.manager.close_all()
        until(lambda: not rig.manager._closing_sessions)
        rig.controller.close()
