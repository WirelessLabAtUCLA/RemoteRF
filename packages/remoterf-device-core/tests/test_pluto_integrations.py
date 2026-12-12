"""PoE ADALM-Pluto integration identity, Context limits, v2 schema, and recovery."""
from __future__ import annotations

import json
import sys
import types
from threading import Event
from types import MappingProxyType
from unittest.mock import Mock

import pytest

from remoterf_device_core.drivers.adalm_pluto import poe
from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts
from remoterf_device_core.idl.v2 import get_method_tags
from remoterf_device_core.integrations import CONTRACT_VERSION, Context, IntegrationError, Manifest, Registry
from remoterf_device_core.integrations import operator as admin
from remoterf_device_core.integrations.deployment import Configuration, inventory_pluto
from remoterf_device_core.integrations.ownership import Journal
from remoterf_device_core.integrations.wire import INTEGRATION_METHODS

SERIAL_UPPER = "104473B80A160019EFFF2C005A01BE9B75"
SERIAL = SERIAL_UPPER.lower()
OTHER_SERIAL = "104473b80a160019efff2c005a01be9b76"


def _poe_record(*, serial=SERIAL, ip="192.168.4.101", poe_port="ether2", **extra):
    init = {"serial": serial, "poe": True, "ip": ip, **({"poe_port": poe_port} if poe_port is not None else {}), **extra}
    return {"TYPE": "adalm_pluto", "INIT": init}


def _pluto_config(tmp_path, *, gid="101", serial=SERIAL_UPPER, enabled=True, with_usrp=False):
    manifest = {
        "id": "org.example.pluto_app",
        "version": "1.0.0",
        "contract_version": "0.1",
        "factory": "missing_pluto_app:create",
        "device_types": ["adalm_pluto", "usrp"],
        "profiles": ["rx"],
        "actions": ["stats"],
    }
    (tmp_path / "pluto.json").write_text(json.dumps(manifest))
    devices = {
        gid: {"device_type": "adalm_pluto", "serial": serial, "integrations": ["org.example.pluto_app"]},
    }
    if with_usrp:
        devices["7"] = {"serial": "RADIO_ONE", "integrations": ["org.example.pluto_app"]}
    (tmp_path / "integrations.json").write_text(json.dumps({
        "version": 1,
        "enabled": enabled,
        "manifests": ["pluto.json"],
        "devices": devices,
    }))
    return Configuration.load(tmp_path / "integrations.json")


def _assert_code(code, fn):
    with pytest.raises(IntegrationError) as caught:
        fn()
    assert caught.value.code == code


def test_pluto_identity_accepts_poe_with_lockouts_and_normalizes_serial(tmp_path):
    rec = _poe_record(
        serial=SERIAL_UPPER,
        ip="192.168.4.101",
        poe_port="ether2",
        poe_switch="192.168.88.1",
        poe_user="admin",
        tx_min_freq=2.4e9,
        tx_max_freq=2.48e9,
        tx_max_gain_db=-10,
        tx_enabled=True,
        max_sample_rate=5e6,
        tx_allowed_channels=[0],
    )
    info = inventory_pluto(rec)
    assert info is not None
    assert info["physical_id"] == f"adalm_pluto:serial:{SERIAL}"
    assert info["selector"] == {"serial": SERIAL, "uri": "ip:192.168.4.101"}
    assert isinstance(info["device_limits"], MappingProxyType)
    assert info["device_limits"]["tx_max_gain_db"] == -10.0
    assert info["device_limits"]["tx_allowed_channels"] == (0,)

    config = _pluto_config(tmp_path, with_usrp=True)
    assert config.devices[101] == {
        "device_type": "adalm_pluto",
        "serial": SERIAL,
        "physical_id": f"adalm_pluto:serial:{SERIAL}",
    }
    assert config.devices[7] == {
        "device_type": "usrp",
        "serial": "RADIO_ONE",
        "physical_id": "usrp:serial:RADIO_ONE",
    }
    records = {101: rec, 7: {"TYPE": "usrp", "INIT": {"serial": "RADIO_ONE"}}}
    assert config.physical_mapping(records) == {
        101: f"adalm_pluto:serial:{SERIAL}",
        7: "usrp:serial:RADIO_ONE",
    }
    contexts = config.device_contexts(records)
    assert contexts[101]["selector"] == {"serial": SERIAL, "uri": "ip:192.168.4.101"}
    assert contexts[101]["device_limits"]["max_sample_rate"] == 5e6
    assert contexts[7]["selector"] == {"serial": "RADIO_ONE"}
    assert contexts[7]["device_limits"] is None


@pytest.mark.parametrize("record", [
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL}},  # USB (non-PoE)
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": False, "ip": "192.168.4.101"}},
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": "true", "ip": "192.168.4.101"}},
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": 1, "ip": "192.168.4.101"}},
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": True}},  # missing ip
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": True, "ip": "::1"}},  # IPv6
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": True, "ip": "192.168.4.101:30431"}},
    {"TYPE": "adalm_pluto", "INIT": {"serial": "NOT_HEX", "poe": True, "ip": "192.168.4.101"}},
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": True, "ip": "192.168.4.101", "unknown_key": 1}},
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": True, "ip": "192.168.4.101", "usb": "1.2"}},
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": True, "ip": "192.168.4.101", "POE": True}},
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL, "poe": True, "ip": "192.168.4.101", "tx_max_gain_db": 5}},
    {"TYPE": "adalm_pluto_mimo", "INIT": {"serial": SERIAL, "poe": True, "ip": "192.168.4.101"}},
    {"TYPE": "pluto_phaser", "INIT": {"serial": SERIAL, "poe": True, "ip": "192.168.4.101"}},
    {"TYPE": "usrp", "INIT": {"serial": SERIAL, "poe": True, "ip": "192.168.4.101"}},
])
def test_pluto_identity_rejects_non_poe_subtypes_and_bad_init(tmp_path, record):
    assert inventory_pluto(record) is None
    config = _pluto_config(tmp_path)
    _assert_code("inventory_changed", lambda: config.physical_mapping({101: record}))


@pytest.mark.parametrize("conflicting", [
    _poe_record(serial=SERIAL_UPPER, ip="192.168.4.102"),  # duplicate serial (case-insensitive)
    {"TYPE": "adalm_pluto", "INIT": {"serial": SERIAL}},  # USB row sharing serial
    {"TYPE": "adalm_pluto_mimo", "INIT": {"serial": SERIAL}},  # MIMO row sharing serial
    _poe_record(serial=OTHER_SERIAL, ip="192.168.4.101"),  # duplicate IP
    {"TYPE": "pluto_phaser", "INIT": {"serial": OTHER_SERIAL, "ip": "192.168.4.101"}},  # phaser sharing IP
])
def test_pluto_mapping_rejects_duplicate_serial_or_ip(tmp_path, conflicting):
    config = _pluto_config(tmp_path)
    records = {101: _poe_record(), 102: conflicting}
    _assert_code("ambiguous_hardware", lambda: config.physical_mapping(records))
    config.enabled = False
    assert config.physical_mapping(records) == {}
    _assert_code(
        "ambiguous_hardware",
        lambda: config.physical_mapping(records, unresolved=[f"adalm_pluto:serial:{SERIAL}"]),
    )


def test_context_contract_version_selector_and_frozen_device_limits(tmp_path):
    assert CONTRACT_VERSION == "0.1"
    usrp_ctx = Context("7", "usrp", 1, tmp_path, Event(), selector={"serial": "RADIO_ONE"})
    assert usrp_ctx.device_limits is None

    raw_limits = parse_lockouts({
        "tx_min_freq": 2.4e9,
        "tx_max_freq": 2.45e9,
        "tx_max_gain_db": -15,
        "tx_allowed_channels": [0],
    })
    assert raw_limits is not None
    pluto_ctx = Context(
        "101",
        "adalm_pluto",
        1,
        tmp_path,
        Event(),
        selector={"serial": SERIAL, "uri": "ip:192.168.4.101"},
        device_limits=raw_limits,
    )
    raw_limits["tx_enabled"] = False
    raw_limits["tx_allowed_channels"].append(1)

    assert pluto_ctx.selector == {"serial": SERIAL, "uri": "ip:192.168.4.101"}
    assert isinstance(pluto_ctx.device_limits, MappingProxyType)
    assert pluto_ctx.device_limits["tx_enabled"] is True
    assert pluto_ctx.device_limits["tx_allowed_channels"] == (0,)
    assert pluto_ctx.device_limits["tx_max_gain_db"] == -15.0
    with pytest.raises(TypeError):
        pluto_ctx.device_limits["tx_enabled"] = False


def test_pluto_schema_v2_declares_integration_methods_with_tx_and_sidecar_tags():
    from remoterf_device_core import manifest
    from remoterf_device_core.manifest import stub_missing_libraries

    stub_missing_libraries()
    from remoterf_device_core.drivers.adalm_pluto.pluto_mimo_schema import PlutoMIMOSchema
    from remoterf_device_core.drivers.adalm_pluto.pluto_schema import PlutoSchema
    from remoterf_device_core.drivers.pluto_phaser.pluto_phaser_schema import PlutoPhaserSchema
    from remoterf_device_core.drivers.usrp.usrp_schema import UsrpSchema
    from remoterf_device_core.drivers.usrp_phaser.usrp_phaser_schema import UsrpPhaserSchema
    from remoterf_device_core.idl.tags import find_blocked_tag

    pluto = PlutoSchema()
    assert pluto.driver_version == "0.0.6"
    schema_v2 = pluto.get_idl_v2()
    assert schema_v2["device_type"] == "adalm_pluto"
    assert schema_v2["client_class"] == "Pluto"
    methods = {(m["owner"], m["name"]): m for m in schema_v2["methods"]}
    assert set(methods) == {("adi.Pluto", name) for name in INTEGRATION_METHODS}
    assert get_method_tags(schema_v2, "adi.Pluto", "integration_start") == ("TX", "+SIDECAR")
    assert get_method_tags(schema_v2, "adi.Pluto", "integration_call") == ("TX", "+SIDECAR")
    for sidecar_only in ("integration_list", "integration_describe", "integration_status", "integration_fetch"):
        assert get_method_tags(schema_v2, "adi.Pluto", sidecar_only) == ("+SIDECAR",), sidecar_only
    assert get_method_tags(schema_v2, "adi.Pluto", "integration_stop") == ()

    for name in INTEGRATION_METHODS:
        tags = get_method_tags(schema_v2, "adi.Pluto", name)
        if name == "integration_stop":
            assert find_blocked_tag(tags, ("+SIDECAR",)) is None
            assert find_blocked_tag(tags, ("+sidecar",)) is None
        else:
            assert find_blocked_tag(tags, ("+SIDECAR",)) == "+SIDECAR", name
            assert find_blocked_tag(tags, ("+sidecar",)) == "+SIDECAR", name

    # USRP and USRP Phaser manifests and integration tags stay unchanged (no +SIDECAR).
    pinned = {row["device_type"]: row for row in manifest.load()}
    for dtype, cls in (("usrp", UsrpSchema), ("usrp_phaser", UsrpPhaserSchema)):
        drv = cls()
        drv_v2 = drv.get_idl_v2()
        assert drv.get_idl_hash() == pinned[dtype]["v1"]
        assert drv_v2["schema_hash"] == pinned[dtype]["v2"]
        assert get_method_tags(drv_v2, "uhd.usrp.MultiUSRP", "integration_start") == ("TX",)
        assert get_method_tags(drv_v2, "uhd.usrp.MultiUSRP", "integration_call") == ("TX",)
        for non_tx in ("integration_list", "integration_describe", "integration_status",
                       "integration_stop", "integration_fetch"):
            assert get_method_tags(drv_v2, "uhd.usrp.MultiUSRP", non_tx) == (), (dtype, non_tx)

    for sub in (PlutoMIMOSchema(), PlutoPhaserSchema()):
        assert getattr(sub, "get_idl_v2", None) is None
        assert getattr(sub, "create_session_schema", None) is None
        assert getattr(sub, "build_session_metadata_v2", None) is None


def test_poe_pluto_release_context_keeps_power_on_until_power_down(monkeypatch):
    calls = []
    monkeypatch.setattr(poe, "set_poe", lambda **kw: calls.append((kw["port"], kw["on"])))
    monkeypatch.setattr(poe, "_iiod_up", lambda ip: True)
    monkeypatch.setattr(poe.time, "sleep", lambda _: None)
    fake_adi = types.ModuleType("adi")
    fake_adi.Pluto = lambda uri: types.SimpleNamespace(uri=uri, _ctx=types.SimpleNamespace(attrs={"hw_serial": SERIAL}))
    monkeypatch.setitem(sys.modules, "adi", fake_adi)

    dev = poe.PoePluto(ip="192.168.4.101", port="ether2", serial=SERIAL)
    dev.power_up()
    assert dev.power_state == "on"
    assert vars(dev)["_pluto"] is not None
    epoch_before = vars(dev)["_power_epoch"]

    dev.release_context()
    assert vars(dev)["_pluto"] is None
    assert dev.power_state == "on"
    assert vars(dev)["_power_epoch"] == epoch_before
    assert calls == [("ether2", True)]

    dev.power_down()
    assert dev.power_state == "standby"
    assert vars(dev)["_power_epoch"] == epoch_before + 1
    assert calls == [("ether2", True), ("ether2", False)]


def test_operator_recover_powers_off_pluto_before_clearing_owner(tmp_path, monkeypatch):
    state = tmp_path / "db" / "integrations"
    cgroup = tmp_path / "cgroup"
    cgroup.mkdir()
    physical_id = f"adalm_pluto:serial:{SERIAL}"
    journal = Journal(state / "ownership")
    journal.claim(physical_id, {
        "lease": "lease-1",
        "session": "sess-1",
        "generation": 1,
        "integration": "org.example.pluto_app",
        "resources": "owner01",
    })
    journal.close()

    events = []

    class FakeScope:
        def stop(self, timeout=5):
            events.append("scope_stop")
            return True

        def resources_released(self):
            return True

        def close(self):
            events.append("scope_close")

    class FakeSupervisor:
        def reopen(self, owner):
            assert owner == "owner01"
            return FakeScope()

        def disconnect(self):
            pass

    monkeypatch.setattr(admin, "_supervisor", lambda root, sdir: FakeSupervisor())
    poe_fail = {"fail": True}

    def fake_set_poe(**kw):
        events.append(("poe", kw["port"], kw["on"]))
        if poe_fail["fail"]:
            raise OSError("switch unreachable")

    monkeypatch.setattr(poe, "set_poe", fake_set_poe)
    monkeypatch.setattr(poe.time, "sleep", lambda _: None)
    records = {101: _poe_record()}

    with pytest.raises(admin.RecoveryError) as caught:
        admin.recover(state, cgroup, physical_id=physical_id, lease="lease-1", config_root=tmp_path, records=records)
    assert caught.value.physical_released is False
    check_journal = Journal(state / "ownership")
    assert physical_id in check_journal.records()
    check_journal.close()

    events.clear()
    poe_fail["fail"] = False
    result = admin.recover(state, cgroup, physical_id=physical_id, lease="lease-1", config_root=tmp_path, records=records)
    assert result["recovered"] is True
    assert events == ["scope_stop", ("poe", "ether2", False), "scope_close"]
    check_journal = Journal(state / "ownership")
    assert check_journal.records() == {}
    check_journal.close()



def test_validate_response_enforces_fetch_and_envelope_bounds():
    from types import SimpleNamespace
    from remoterf_device_core.integrations import IntegrationError
    from remoterf_device_core.integrations.artifacts import MAX_FETCH_BYTES
    from remoterf_device_core.integrations.wire import validate_response
    import base64

    def _resp(json_value=None, *, oneof="json_value", has_result=True, mutations=()):
        result = SimpleNamespace(
            json_value=json_value,
            WhichOneof=lambda field: oneof,
        )
        return SimpleNamespace(
            mutations=list(mutations),
            HasField=lambda name: has_result if name == "result" else False,
            result=result,
        )

    b64_384k = base64.b64encode(b"\x5a" * MAX_FETCH_BYTES).decode("ascii")
    ok = validate_response(
        _resp(json.dumps({"operation_id": "op-1", "artifact": "a.bin", "offset": 0, "size": MAX_FETCH_BYTES, "eof": True, "data": b64_384k})),
        "integration_fetch",
    )
    assert len(ok["data"]) == 524288

    with pytest.raises(IntegrationError) as e_limit:
        validate_response(_resp(json.dumps({"data": "A" * (541 * 1024)})), "integration_fetch")
    assert e_limit.value.code == "payload_limit"

    with pytest.raises(IntegrationError) as e_nonfetch:
        validate_response(_resp(json.dumps({"blob": "B" * (65 * 1024)})), "integration_status")
    assert e_nonfetch.value.code == "payload_limit"

    with pytest.raises(IntegrationError) as e_mut:
        validate_response(_resp("{}", mutations=[object()]), "integration_status")
    assert e_mut.value.code == "invalid_payload"

    with pytest.raises(IntegrationError) as e_dup:
        validate_response(_resp('{"a":1,"a":2}'), "integration_status")
    assert e_dup.value.code == "invalid_payload"

    with pytest.raises(IntegrationError) as e_reserved:
        validate_response(_resp('{"__uhd_type__":"TimeSpec"}'), "integration_status")
    assert e_reserved.value.code == "invalid_payload"

    with pytest.raises(IntegrationError) as e_nonjson:
        validate_response(_resp(oneof="bytes_value"), "integration_status")
    assert e_nonjson.value.code == "invalid_payload"


def test_poe_read_password_prefers_host_root_and_falls_back_to_parent(tmp_path, monkeypatch):
    from remoterf_device_core.drivers.adalm_pluto import poe

    parent = tmp_path / "remoterf"
    host = parent / "host"
    host.mkdir(parents=True)
    (parent / "poe_switch_password").write_text("parent-pw\n")
    assert poe._read_poe_password(host) == "parent-pw"

    (host / "poe_switch_password").write_text("host-pw\n")
    assert poe._read_poe_password(host) == "host-pw"

    monkeypatch.setenv("REMOTERF_CONFIG_DIR", str(host))
    assert poe._read_poe_password() == "host-pw"
