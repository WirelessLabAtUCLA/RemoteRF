"""Focused regression tests for Job P2 safety-hunt fixes (H-1, H-2, H-3, H-4, H-8, H-9)."""
from __future__ import annotations

import base64
import ctypes
import inspect
import json
from dataclasses import replace
from pathlib import Path
import signal
import sys
from threading import Event
import time
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pytest

from remoterf_device_core.adapters import pluto_fastslot
from remoterf_device_core.adapters.pluto_fastslot.validator import MIN_TX_GAIN_DB, serialize_device_limits, validate_configuration
from remoterf_device_core.adapters.pluto_fastslot.worker import (
    _WorkerTerminated,
    run_plan,
    run_worker_loop,
    write_json_atomic,
)
from remoterf_device_core.drivers.adalm_pluto import poe
from remoterf_device_core.hardware_access import AccessTable
from remoterf_device_core.integrations import IntegrationError, Manifest, Registry
from remoterf_device_core.integrations import _process_worker
from remoterf_device_core.integrations.controller import Controller, DeferredScope, initialize
from remoterf_device_core.integrations.deployment import Configuration
from remoterf_device_core.integrations.ownership import Gate, Journal
from remoterf_device_core.integrations.runtime import Binding, Runtime
from test_pluto_fastslot_worker import FakeClock, FakePluto

SERIAL_A = "104473b80a160019efff2c005a01be9b75"
SERIAL_B = "104473b80a160019efff2c005a01be9b76"
IP_A = "192.168.4.101"
IP_B = "192.168.4.102"


def _wait_for(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError("condition not met before timeout")


def _encode_iq(samples: np.ndarray) -> str:
    arr = np.asarray(samples, dtype=np.complex128)
    interleaved = np.empty(arr.size * 2, dtype="<i2")
    interleaved[0::2] = np.round(arr.real).astype("<i2")
    interleaved[1::2] = np.round(arr.imag).astype("<i2")
    return base64.b64encode(interleaved.tobytes()).decode("ascii")


def _valid_fastslot_config(**overrides) -> dict:
    cfg = {
        "sample_rate": 2_000_000,
        "slot_samples": 512,
        "slot_period_us": 500,
        "channels": [915_000_000],
        "tx_gain_db": -15.0,
        "rx_gain_db": 20.0,
        "waveforms": {"p0": _encode_iq(np.full(64, 2000 + 0j))},
        "schedule": "t0:p0 r0",
        "repeat": 1,
    }
    cfg.update(overrides)
    return cfg


def _make_worker_job(*, schedule="t0:p0", repeat=5, slot_period_us=500) -> dict:
    limits = serialize_device_limits({
        "tx_min_freq": 902_000_000,
        "tx_max_freq": 928_000_000,
        "tx_max_gain_db": -10.0,
        "tx_enabled": True,
    })
    cfg = validate_configuration(
        "slotted",
        _valid_fastslot_config(schedule=schedule, repeat=repeat, slot_period_us=slot_period_us),
        device_limits=limits,
    )
    return {
        "mode": "run",
        "job_id": "run-0001",
        "selector": {"serial": SERIAL_A, "uri": f"ip:{IP_A}"},
        "device_limits": limits,
        "profile": "slotted",
        "configuration": cfg,
        "action_timeout_s": 30.0,
        "artifact_name": "run-0001.csv",
    }


def _make_runtime_rig(tmp_path, monkeypatch, *, timeout=2.0, park_timeout=1.0):
    journal = Journal(tmp_path / "ownership")
    gate = Gate(f"adalm_pluto:serial:{SERIAL_A}", journal)
    state = dict(native=True, application=False, authorized=True, parked=0, restores=0)

    class Adapter:
        def validate(self, profile, configuration):
            return configuration

        def start(self, profile, configuration):
            state["application"] = True

        def status(self):
            return {"ready": state["application"]}

        def call(self, action, parameters):
            return {}

        def stop(self):
            state["application"] = False

    adapter = Adapter()
    definition = Manifest.from_dict(dict(
        id="org.example.pluto_test",
        version="1.0.0",
        contract_version="0.1",
        factory="test_pluto_adapter:create",
        device_types=["adalm_pluto"],
        profiles=["slotted"],
        actions=["run"],
    ))
    registry = Registry([definition], enabled={"101": [definition.integration_id]})
    monkeypatch.setattr(registry, "create", lambda *args: adapter)

    def park_native():
        state["parked"] += 1

    def restore_native():
        state["parked"] += 1
        state["native"] = True
        state["restores"] += 1

    binding = Binding(
        gate=gate,
        device_id="101",
        device_type="adalm_pluto",
        session_id="sess-1",
        generation=1,
        work_dir=tmp_path / "work",
        authority=lambda: state["authorized"],
        release_native=lambda: state.update(native=False),
        native_released=lambda: not state["native"],
        restore_native=restore_native,
        resources_released=lambda: not state["application"],
        park_native=park_native,
    )
    runtime = Runtime(registry, capacity=4, workers=2, timeout=timeout, park_timeout=park_timeout)
    return runtime, binding, state, adapter, definition, journal


# --- H-1: Runtime._stop / poll fail-safe bounded park_native while keeping gate held ---


@pytest.mark.parametrize("failure_kind", ["adapter_stop", "finalize", "resources_released", "journal_release"])
def test_h1_stop_failures_still_park_native_and_keep_gate_held(tmp_path, monkeypatch, failure_kind):
    runtime, binding, state, adapter, definition, journal = _make_runtime_rig(tmp_path, monkeypatch)
    try:
        if failure_kind == "adapter_stop":
            adapter.stop = Mock(side_effect=RuntimeError("adapter stop crashed"))
        elif failure_kind == "finalize":
            binding = replace(
                binding,
                finalize=Mock(side_effect=IntegrationError("recovery_required", "supervisor _broken")),
            )
        elif failure_kind == "resources_released":
            binding = replace(binding, resources_released=lambda: False)

        op = runtime.start(binding, definition.integration_id, "slotted", {}, request_key="k1")["operation_id"]
        _wait_for(lambda: runtime.status(binding, op)["state"] == "RUNNING")

        if failure_kind == "journal_release":
            monkeypatch.setattr(journal, "_write", Mock(side_effect=OSError("disk full")))
            # Replace restore_native with one that does not itself park, so park_native must run
            # via _stop's finally when gate.release fails on the ownership journal write.
            binding_restore_only = replace(binding, restore_native=lambda: state.update(native=True))
            runtime._operations[op]["binding"] = binding_restore_only

        runtime.stop(binding, op)
        _wait_for(lambda: not runtime._operations[op]["active"] and not runtime._operations[op]["cleanup"])

        snap = runtime.status(binding, op)
        assert state["parked"] >= 1, f"expected park_native to run on {failure_kind}"
        assert snap["released"] is False
        assert binding.gate.snapshot()["blocked"] is True
    finally:
        # Clean teardown of remaining blocked op.
        monkeypatch.undo()
        state["application"] = False
        state["native"] = False
        for op_id, row in list(runtime._operations.items()):
            if not row["released"]:
                runtime.recover(row["binding"], op_id, verify=lambda: True)
        runtime.close()
        journal.close()


@pytest.mark.parametrize("trigger", ["authority_loss_active", "deadline_active", "deadline_cleanup"])
def test_h1_poll_parks_native_when_hook_is_hung_without_releasing_gate(tmp_path, monkeypatch, trigger):
    runtime, binding, state, adapter, definition, journal = _make_runtime_rig(tmp_path, monkeypatch, timeout=0.05)
    entered, unblock = Event(), Event()
    try:
        if trigger in ("authority_loss_active", "deadline_active"):
            def hung_call(_action, _params):
                entered.set()
                unblock.wait(5.0)
                return {}

            adapter.call = hung_call
            if trigger == "authority_loss_active":
                runtime.timeout = 5.0
            op = runtime.start(binding, definition.integration_id, "slotted", {}, request_key="k1")["operation_id"]
            _wait_for(lambda: runtime.status(binding, op)["state"] == "RUNNING")
            runtime.call(binding, op, "run", {}, request_key="a1")
            assert entered.wait(2.0)
            if trigger == "authority_loss_active":
                state["authorized"] = False
                runtime.poll()
            _wait_for(lambda: state["parked"] >= 1)
            # Hook is still hung: PoE power MUST ALREADY BE CUT while gate stays held!
            assert runtime._operations[op]["active"] is True
            assert runtime.status(binding, op)["released"] is False
            assert binding.gate.snapshot()["blocked"] is True
        else:
            def hung_stop():
                entered.set()
                unblock.wait(5.0)
                state["application"] = False

            adapter.stop = hung_stop
            runtime.timeout = 5.0
            op = runtime.start(binding, definition.integration_id, "slotted", {}, request_key="k1")["operation_id"]
            _wait_for(lambda: runtime.status(binding, op)["state"] == "RUNNING")
            runtime.timeout = 0.03
            runtime.stop(binding, op)
            assert entered.wait(2.0)
            _wait_for(lambda: state["parked"] >= 1)
            assert runtime._operations[op]["cleanup"] is True
            assert runtime.status(binding, op)["released"] is False
            assert binding.gate.snapshot()["blocked"] is True
    finally:
        unblock.set()
        runtime.shutdown()
        _wait_for(lambda: all(not row["active"] and not row["cleanup"] for row in runtime._operations.values()))
        state["application"] = False
        state["native"] = False
        for op_id, row in list(runtime._operations.items()):
            if not row["released"]:
                runtime.recover(row["binding"], op_id, verify=lambda: True)
        runtime.close()
        journal.close()


def test_h1_failsafe_park_is_bounded_when_park_native_hangs(tmp_path, monkeypatch):
    runtime, binding, state, adapter, definition, journal = _make_runtime_rig(
        tmp_path, monkeypatch, timeout=2.0, park_timeout=0.05
    )
    park_entered, park_release = Event(), Event()
    try:
        def hung_park():
            state["parked"] += 1
            park_entered.set()
            park_release.wait(5.0)

        binding = replace(
            binding,
            park_native=hung_park,
            finalize=Mock(side_effect=IntegrationError("recovery_required", "supervisor broken")),
        )
        op = runtime.start(binding, definition.integration_id, "slotted", {}, request_key="k1")["operation_id"]
        _wait_for(lambda: runtime.status(binding, op)["state"] == "RUNNING")

        started = time.monotonic()
        runtime.stop(binding, op)
        assert park_entered.wait(2.0)
        _wait_for(lambda: not runtime._operations[op]["cleanup"])
        elapsed = time.monotonic() - started
        assert elapsed < 1.0
        assert state["parked"] == 1
        assert runtime.status(binding, op)["released"] is False
        assert binding.gate.snapshot()["blocked"] is True
    finally:
        park_release.set()
        state["application"] = False
        state["native"] = False
        runtime._operations[op]["binding"] = replace(binding, park_native=lambda: None)
        runtime.recover(runtime._operations[op]["binding"], op, verify=lambda: True)
        runtime.close()
        journal.close()


# --- H-2: PR_SET_PDEATHSIG(SIGTERM) in bootstrap + getppid change checks in worker ---


def test_h2_pdeathsig_uses_sigterm_on_linux_and_noop_elsewhere(monkeypatch):
    calls = []

    class FakePrctl:
        argtypes = None
        restype = None

        def __call__(self, *args):
            calls.append(args)
            return 0

    fake_libc = SimpleNamespace(prctl=FakePrctl())
    monkeypatch.setattr(ctypes, "CDLL", lambda name, use_errno=False: fake_libc)

    monkeypatch.setattr(_process_worker.sys, "platform", "darwin")
    _process_worker._set_pdeathsig()
    assert calls == []

    monkeypatch.setattr(_process_worker.sys, "platform", "linux")
    _process_worker._set_pdeathsig()
    assert calls == [(1, signal.SIGTERM, 0, 0, 0)]
    assert fake_libc.prctl.argtypes is not None
    assert fake_libc.prctl.restype is ctypes.c_int

    # Non-zero prctl return fails closed with OSError.
    fake_libc.prctl = lambda *args: -1
    with pytest.raises(OSError):
        _process_worker._set_pdeathsig()

    # worker.main also installs SIGTERM handler and sets PR_SET_PDEATHSIG(SIGTERM).
    from remoterf_device_core.adapters.pluto_fastslot import worker as worker_mod

    pdeath_sigs = []
    monkeypatch.setattr(worker_mod, "_install_sigterm_handler", lambda: None)
    monkeypatch.setattr(worker_mod, "_set_pdeathsig", lambda sig=signal.SIGTERM: pdeath_sigs.append(sig))
    monkeypatch.setattr(worker_mod, "run_worker_loop", lambda wd, **kw: 0)
    assert worker_mod.main(["--work-dir", "/tmp/unused"]) == 0
    assert pdeath_sigs == [signal.SIGTERM]


def test_h2_worker_parent_death_aborts_and_quiets_in_sleep_check_and_idle_loop(tmp_path):
    # 1. Parent death detected in _sleep_until aborts before TX and quiets radio.
    job = _make_worker_job(schedule="r0 t0:p0", repeat=1, slot_period_us=2_000_000)
    radio = FakePluto(serial=SERIAL_A, fastlock=True)
    clock = FakeClock(step_s=0.0001)
    ppid = [4242]
    sleeps = [0]

    def sleep_then_kill_parent(dt):
        sleeps[0] += 1
        clock.sleep(dt)
        if sleeps[0] >= 2:
            ppid[0] = 1  # parent died -> reparented

    with pytest.raises(_WorkerTerminated, match="parent"):
        run_plan(
            job,
            radio=radio,
            artifacts_dir=tmp_path / "art1",
            clock=clock,
            sleep=sleep_then_kill_parent,
            getppid=lambda: ppid[0],
        )
    # Only the muted zero-buffer setup prime ran; parent death aborted before any scheduled TX.
    assert len(radio.tx_calls) == 1
    assert radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and (radio.tx_calls[0]["samples"] == 0).all()
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert not list((tmp_path / "art1").iterdir())

    # 2. Parent death detected in _check_stop_and_deadline mid-schedule aborts and quiets radio.
    ppid2 = [5000]

    def kill_parent_after_first_tx(idx):
        if idx == 1:
            ppid2[0] = 1

    radio2 = FakePluto(serial=SERIAL_A, fastlock=True, on_tx=kill_parent_after_first_tx)
    job2 = _make_worker_job(schedule="t0:p0", repeat=10, slot_period_us=500)
    with pytest.raises(_WorkerTerminated, match="parent"):
        run_plan(
            job2,
            radio=radio2,
            artifacts_dir=tmp_path / "art2",
            clock=FakeClock(step_s=0.00005),
            sleep=lambda _: None,
            getppid=lambda: ppid2[0],
        )
    assert len(radio2.tx_calls) == 2  # muted setup prime + slot 0 TX
    assert radio2.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert not list((tmp_path / "art2").iterdir())

    # 3. Parent death detected in run_worker_loop idle loop aborts and quiets radio.
    work_dir = tmp_path / "idle_worker"
    work_dir.mkdir()
    write_json_atomic(work_dir / "worker.json", _make_worker_job(schedule="t0:p0", repeat=1))
    radio3 = FakePluto(serial=SERIAL_A, fastlock=True)
    ppid3 = [6000]
    idle_polls = [0]

    def idle_sleep(_dt):
        idle_polls[0] += 1
        if idle_polls[0] >= 2:
            ppid3[0] = 1

    with pytest.raises(_WorkerTerminated, match="parent"):
        run_worker_loop(
            work_dir,
            radio=radio3,
            poll_interval_s=0.001,
            sleep=idle_sleep,
            getppid=lambda: ppid3[0],
        )
    assert (work_dir / "ready.json").exists()
    assert radio3.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert radio3.disable_dds_calls >= 2


# --- H-3: Startup recovery lenient Pluto matching + power-off-all fallback ---


def test_h3_startup_recovery_lenient_match_and_corrupt_journal_or_inventory(tmp_path, monkeypatch):
    (tmp_path / "poe_switch_password").write_text("swpass\n")
    state = tmp_path / "db" / "integrations"
    poe_calls = []
    monkeypatch.setattr(poe, "set_poe", lambda **kw: poe_calls.append((kw["port"], kw["on"], kw["password"])))
    monkeypatch.setattr(poe.time, "sleep", lambda _: None)

    # Case 1: Unresolved Pluto owner in journal, devices.yml/records edited with extra init key
    # (tx_lo) AND bad lockout (tx_max_gain_db=5) so strict inventory_pluto() returns None.
    # Startup must STILL cut ether2 via lenient serial match before failing closed!
    journal = Journal(state / "ownership")
    journal.claim(f"adalm_pluto:serial:{SERIAL_A}", {
        "lease": "lease-a",
        "session": "sess-a",
        "generation": 1,
        "integration": "org.remoterf.pluto_fastslot",
        "resources": "owner-a",
    })
    journal.close()
    (tmp_path / "integrations.json").write_text(json.dumps({"version": 1, "enabled": True, "devices": {}}))

    edited_records = {
        101: {
            "TYPE": "adalm_pluto",
            "INIT": {
                "serial": SERIAL_A.upper(),
                "poe": True,
                "ip": IP_A,
                "poe_port": "ether2",
                "tx_lo": 2_400_000_000,  # outside _PLUTO_ALLOWED_INIT_KEYS
                "tx_max_gain_db": 5,     # invalid lockout
            },
        },
        102: {
            "TYPE": "adalm_pluto",
            "INIT": {"serial": SERIAL_B, "poe": True, "ip": IP_B, "poe_port": "ether3"},
        },
    }
    with pytest.raises(IntegrationError) as caught:
        initialize(SimpleNamespace(integrations=Controller()), AccessTable(), edited_records, tmp_path)
    assert caught.value.code == "recovery_required"
    assert poe_calls == [("ether2", False, "swpass")]

    # Case 2: Unresolved Pluto matched by IP (serial missing on PoE row, IP present).
    poe_calls.clear()
    ip_journal_dir = tmp_path / "case2" / "db" / "integrations"
    (tmp_path / "case2").mkdir()
    (tmp_path / "case2" / "poe_switch_password").write_text("swpass\n")
    j2 = Journal(ip_journal_dir / "ownership")
    j2.claim(f"adalm_pluto:ip:{IP_A}", {
        "lease": "lease-ip",
        "session": "sess-ip",
        "generation": 1,
        "integration": "org.remoterf.pluto_fastslot",
        "resources": "owner-ip",
    })
    j2.close()
    records_ip = {
        101: {"TYPE": "adalm_pluto", "INIT": {"poe": True, "ip": IP_A, "poe_port": "ether2"}},
        102: {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL_B, "poe": True, "ip": IP_B, "poe_port": "ether3"}},
    }
    with pytest.raises(IntegrationError) as caught2:
        initialize(SimpleNamespace(integrations=Controller()), AccessTable(), records_ip, tmp_path / "case2")
    assert caught2.value.code == "recovery_required"
    assert poe_calls == [("ether2", False, "swpass")]

    # Case 3: Corrupt ownership.json -> power off EVERY PoE Pluto with poe_port before raising recovery_required.
    poe_calls.clear()
    (state / "ownership" / "ownership.json").write_text("{corrupt json")
    all_records = {
        101: {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL_A, "poe": True, "ip": IP_A, "poe_port": "ether2"}},
        102: {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL_B, "poe": True, "ip": IP_B, "poe_port": "ether3", "tx_max_gain_db": 99}},
        103: {"TYPE": "adalm_pluto", "INIT": {"serial": "abcdef01"}},  # USB Pluto without poe_port
    }
    with pytest.raises(IntegrationError) as caught3:
        initialize(SimpleNamespace(integrations=Controller()), AccessTable(), all_records, tmp_path)
    assert caught3.value.code == "recovery_required"
    assert sorted(poe_calls) == [("ether2", False, "swpass"), ("ether3", False, "swpass")]

    # Case 4: Unreadable inventory (records=None) -> reads devices.yml from root and powers off every PoE Pluto.
    poe_calls.clear()
    root4 = tmp_path / "case4"
    (root4 / "db" / "integrations" / "ownership").mkdir(parents=True)
    (root4 / "poe_switch_password").write_text("swpass\n")
    (root4 / "db" / "integrations" / "ownership" / "ownership.json").write_text("{}")
    (root4 / "devices.yml").write_text(json.dumps({
        "devices": [
            {"device_id": 101, "device_type": "adalm_pluto", "init": {"serial": SERIAL_A, "poe": True, "ip": IP_A, "poe_port": "ether4"}},
            {"device_id": 102, "device_type": "adalm_pluto", "init": {"poe_port": "ether5", "tx_lo": 123}},
            {"device_id": 103, "device_type": "adalm_pluto", "init": {"serial": "usb123"}},
        ],
    }))
    with pytest.raises(IntegrationError) as caught4:
        initialize(SimpleNamespace(integrations=Controller()), AccessTable(), None, root4)
    assert caught4.value.code == "recovery_required"
    assert sorted(poe_calls) == [("ether4", False, "swpass"), ("ether5", False, "swpass")]

    # Case 5: journal_busy (another live server owns the lock) must NOT cut PoE power.
    poe_calls.clear()
    live_root = tmp_path / "case5"
    live_root.mkdir()
    (live_root / "poe_switch_password").write_text("swpass\n")
    live_journal = Journal(live_root / "db" / "integrations" / "ownership")
    try:
        with pytest.raises(IntegrationError) as caught5:
            initialize(SimpleNamespace(integrations=Controller()), AccessTable(), all_records, live_root)
        assert caught5.value.code == "journal_busy"
        assert poe_calls == []
    finally:
        live_journal.close()


# --- H-4 (core half): Controller.close() synchronous bounded PoE power-off ---


def test_h4_controller_close_synchronously_powers_off_owned_plutos_within_bound(tmp_path, monkeypatch):
    # Verify default power_off_timeout parameter is 10.0 s.
    sig = inspect.signature(Controller.close)
    assert "power_off_timeout" in sig.parameters
    assert sig.parameters["power_off_timeout"].default == 10.0

    (tmp_path / "poe_switch_password").write_text("swpass\n")
    state = tmp_path / "db" / "integrations"
    journal = Journal(state / "ownership")
    physical_id = f"adalm_pluto:serial:{SERIAL_A}"
    journal.claim(physical_id, {
        "lease": "live-lease",
        "session": "live-sess",
        "generation": 1,
        "integration": "org.remoterf.pluto_fastslot",
        "resources": "owner-live",
    })
    records = {
        101: {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL_A, "poe": True, "ip": IP_A, "poe_port": "ether2"}},
    }
    ctrl = Controller(
        state_dir=state,
        journal=journal,
        inventory_records=records,
        config_root=tmp_path,
    )
    # Simulate an active binding whose cleanup daemon never finishes (authority still True / hung).
    never_done = Event()
    ctrl._bindings[("live-sess", 1, "start")] = (SimpleNamespace(authority=lambda: True), Mock())
    ctrl._pending_closes[("live-sess", 1, "start")] = SimpleNamespace(done=never_done, error=None)

    poe_calls = []
    monkeypatch.setattr(
        poe,
        "set_poe",
        lambda **kw: poe_calls.append((kw["port"], kw["on"], kw["password"], kw.get("timeout"))),
    )
    monkeypatch.setattr(poe.time, "sleep", lambda _: None)

    try:
        with pytest.raises(IntegrationError) as caught:
            ctrl.close(power_off_timeout=2.0)
        assert caught.value.code == "recovery_required"
        # Synchronously powered off ether2 even though the pending cleanup job never finished!
        assert len(poe_calls) == 1
        port, on, password, timeout = poe_calls[0]
        assert (port, on, password) == ("ether2", False, "swpass")
        assert timeout is not None and 0 < timeout <= 2.0
        assert not never_done.is_set()
        # Journal owner stays intact (not cleared by close).
        assert physical_id in journal.records()
    finally:
        journal.close()

    # Slow/unreachable switch stays bounded by power_off_timeout (total across multiple Plutos).
    journal2 = Journal(tmp_path / "bounded" / "ownership")
    journal2.claim(f"adalm_pluto:serial:{SERIAL_A}", {
        "lease": "l1", "session": "s1", "generation": 1, "integration": "org.remoterf.pluto_fastslot",
    })
    journal2.claim(f"adalm_pluto:serial:{SERIAL_B}", {
        "lease": "l2", "session": "s2", "generation": 1, "integration": "org.remoterf.pluto_fastslot",
    })
    records2 = {
        101: {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL_A, "poe": True, "ip": IP_A, "poe_port": "ether2"}},
        102: {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL_B, "poe": True, "ip": IP_B, "poe_port": "ether3"}},
    }
    ctrl2 = Controller(
        state_dir=tmp_path / "bounded",
        journal=journal2,
        inventory_records=records2,
        config_root=tmp_path,
    )
    attempted_ports = []

    def slow_failing_set_poe(**kw):
        attempted_ports.append(kw["port"])
        time.sleep(min(0.08, kw.get("timeout", 0.08)))
        raise TimeoutError("switch unreachable")

    monkeypatch.setattr(poe, "set_poe", slow_failing_set_poe)
    monkeypatch.setattr(poe.time, "sleep", time.sleep)
    try:
        t0 = time.monotonic()
        with pytest.raises(IntegrationError) as caught_to:
            ctrl2.close(power_off_timeout=0.25)
        elapsed = time.monotonic() - t0
        assert caught_to.value.code == "recovery_required"
        assert elapsed < 1.2
        assert "ether2" in attempted_ports and "ether3" in attempted_ports
    finally:
        journal2.close()


# --- H-8: Invalid start config rejected BEFORE claim / release_native ---


def test_h8_invalid_start_config_never_claims_or_releases_radio(tmp_path):
    manifest = Manifest.from_file(Path(pluto_fastslot.__file__).with_name("integration.json"))
    registry = Registry([manifest], enabled={"101": [manifest.integration_id]})
    config = Configuration(
        registry=registry,
        enabled=True,
        devices={101: {"device_type": "adalm_pluto", "serial": SERIAL_A, "physical_id": f"adalm_pluto:serial:{SERIAL_A}"}},
    )
    journal = Journal(tmp_path / "ownership")
    gate = Gate(f"adalm_pluto:serial:{SERIAL_A}", journal)

    class FakeSupervisor:
        def __init__(self):
            self.created = []

        def create(self, owner, **limits):
            self.created.append(owner)
            return Mock()

        def close(self):
            pass

    supervisor = FakeSupervisor()
    calls = {"claim": 0, "release": 0, "park": 0, "restore": 0}

    def make_controller(device_limits):
        return Controller(
            config,
            state_dir=tmp_path / "state",
            journal=journal,
            supervisor=supervisor,
            device_contexts={
                101: {
                    "device_type": "adalm_pluto",
                    "selector": {"serial": SERIAL_A, "uri": f"ip:{IP_A}"},
                    "device_limits": MappingProxyType(device_limits),
                }
            },
        )

    from threading import RLock
    root_handle = SimpleNamespace(generation=1)
    session = SimpleNamespace(
        session_id="sess-1",
        gid=101,
        closed=False,
        root_handle="root",
        handles={"root": root_handle},
        lifecycle_lock=RLock(),
        schema_v2={"device_type": "adalm_pluto"},
        capabilities={},
    )

    class FakeManager:
        def get(self, sid):
            assert sid == session.session_id
            return session

        def integration_gate(self, gid):
            return gate

        def integration_binding(self, sid, *, work_dir, resources_released):
            return Binding(
                gate=gate,
                device_id="101",
                device_type="adalm_pluto",
                session_id=sid,
                generation=1,
                work_dir=work_dir,
                authority=lambda: True,
                release_native=lambda: calls.__setitem__("release", calls["release"] + 1),
                native_released=lambda: True,
                restore_native=lambda: calls.__setitem__("restore", calls["restore"] + 1),
                resources_released=resources_released,
                claim=lambda acq: (calls.__setitem__("claim", calls["claim"] + 1), acq())[1],
                park_native=lambda: calls.__setitem__("park", calls["park"] + 1),
            )

    manager = FakeManager()
    try:
        # 1. TX gain above tx_max_gain_db cap is rejected before claim/release_native.
        ctrl1 = make_controller({"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": -10.0})
        with pytest.raises(IntegrationError) as e1:
            ctrl1.dispatch(
                manager,
                session,
                "integration_start",
                {
                    "integration_id": manifest.integration_id,
                    "profile": "slotted",
                    "configuration": _valid_fastslot_config(tx_gain_db=-5.0),
                    "request_key": "bad-gain",
                    "generation": 1,
                },
            )
        assert e1.value.code == "invalid_configuration"
        assert calls == {"claim": 0, "release": 0, "park": 0, "restore": 0}
        assert journal.records() == {}
        assert supervisor.created == []
        assert ctrl1._bindings == {}
        assert ctrl1._runtime is None

        # 2. Partial device_limits (only tx_max_gain_db, no TX range) is rejected before claim/release_native.
        ctrl2 = make_controller({"tx_max_gain_db": -10.0})
        with pytest.raises(IntegrationError) as e2:
            ctrl2.dispatch(
                manager,
                session,
                "integration_start",
                {
                    "integration_id": manifest.integration_id,
                    "profile": "slotted",
                    "configuration": _valid_fastslot_config(tx_gain_db=-15.0),
                    "request_key": "partial-limits",
                    "generation": 1,
                },
            )
        assert e2.value.code == "invalid_configuration"
        assert calls == {"claim": 0, "release": 0, "park": 0, "restore": 0}
        assert journal.records() == {}
        assert supervisor.created == []

        # 3. Direct Runtime.start also runs adapter.validate BEFORE release_native.
        runtime = Runtime(registry, capacity=2, workers=1, timeout=5.0)
        try:
            direct_binding = Binding(
                gate=gate,
                device_id="101",
                device_type="adalm_pluto",
                session_id="sess-direct",
                generation=1,
                work_dir=tmp_path / "direct_work",
                authority=lambda: True,
                release_native=lambda: calls.__setitem__("release", calls["release"] + 1),
                native_released=lambda: True,
                restore_native=lambda: calls.__setitem__("restore", calls["restore"] + 1),
                resources_released=lambda: True,
                selector={"serial": SERIAL_A, "uri": f"ip:{IP_A}"},
                device_limits={"tx_min_freq": 902e6, "tx_max_freq": 928e6, "tx_max_gain_db": -10.0},
                park_native=lambda: calls.__setitem__("park", calls["park"] + 1),
            )
            op = runtime.start(
                direct_binding,
                manifest.integration_id,
                "slotted",
                _valid_fastslot_config(tx_gain_db=0.0),
                request_key="direct-bad",
            )["operation_id"]
            _wait_for(lambda: runtime.drained(direct_binding))
            assert runtime.status(direct_binding, op)["error"] == "validating_failed"
            assert calls["release"] == 0
            assert calls["park"] == 0
            assert calls["restore"] == 0
        finally:
            runtime.close()
    finally:
        journal.close()


# --- H-9: DeferredScope.close cleans known work files; startup sweeps stale work dirs ---


def test_h9_deferred_scope_close_and_startup_stale_work_dir_sweep(tmp_path):
    # 1. DeferredScope.close removes pluto_fastslot's known files & subdirs, then rmdirs work_dir.
    work_dir = tmp_path / "work" / "owner-clean"
    work_dir.mkdir(parents=True)
    (work_dir / "worker.json").write_text('{"mode":"worker"}')
    (work_dir / "ready.json").write_text('{"ok":true}')
    (work_dir / "stop").write_text("stop\n")
    (work_dir / ".worker.json.123.456.tmp").write_text("tmp")
    (work_dir / "jobs").mkdir()
    (work_dir / "jobs" / "run-0001.json").write_text("{}")
    (work_dir / "jobs" / ".run-0002.json.123.456.tmp").write_text("{}")
    (work_dir / "results").mkdir()
    (work_dir / "results" / "run-0001.json").write_text("{}")

    scope = DeferredScope(supervisor=None, owner_id="owner-clean", work_dir=work_dir)
    scope.close()
    assert not work_dir.exists()

    # 2. Unknown files left in work_dir are preserved by DeferredScope.close (no blind rmtree).
    work_unknown = tmp_path / "work" / "owner-unknown"
    work_unknown.mkdir(parents=True)
    (work_unknown / "worker.json").write_text("{}")
    (work_unknown / "operator_note.txt").write_text("keep me")
    DeferredScope(supervisor=None, owner_id="owner-unknown", work_dir=work_unknown).close()
    assert not (work_unknown / "worker.json").exists()
    assert (work_unknown / "operator_note.txt").exists()

    # 3. Startup sweeps stale state/work/<owner>/ dirs that have no journal owner,
    #    while preserving any dir belonging to an unresolved journal owner.
    root = tmp_path / "lab"
    root.mkdir()
    state = root / "db" / "integrations"
    (root / "integrations.json").write_text(json.dumps({
        "version": 1,
        "enabled": False,
        "devices": {"7": {"serial": "RADIO1", "integrations": []}},
    }))
    journal = Journal(state / "ownership")
    journal.claim("usrp:serial:RADIO1", {
        "lease": "lease-active",
        "session": "sess-active",
        "generation": 1,
        "integration": "org.example.app",
        "resources": "active-owner",
    })
    journal.close()

    active_dir = state / "work" / "active-owner"
    active_dir.mkdir(parents=True)
    (active_dir / "worker.json").write_text('{"active":true}')

    stale_dir = state / "work" / "stale-owner-01"
    (stale_dir / "jobs").mkdir(parents=True)
    (stale_dir / "results").mkdir(parents=True)
    (stale_dir / "worker.json").write_text('{"stale":true}')
    (stale_dir / "results" / "run-0001.json").write_text("{}")

    # Symlink outside state/work must never be followed or target deleted.
    outside = tmp_path / "outside_target"
    outside.mkdir()
    (outside / "precious.txt").write_text("do not delete")
    (state / "work" / "symlink-owner").symlink_to(outside)

    records = {7: {"TYPE": "usrp", "INIT": {"serial": "RADIO1"}}}
    ctrl = initialize(SimpleNamespace(integrations=Controller()), AccessTable(), records, root)
    try:
        assert not stale_dir.exists()
        assert active_dir.exists() and (active_dir / "worker.json").exists()
        assert (outside / "precious.txt").exists()
    finally:
        ctrl.journal.close()
