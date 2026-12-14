"""Focused regression tests for Job S core fixes (D1, D2, D5, R1-1, R1-2, R1-7, R3-4, R3-6, R4-1, R4-4)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from remoterf_device_core.drivers.adalm_pluto import pluto_schema
from remoterf_device_core.drivers.adalm_pluto.pluto_schema import PlutoSchema, build_pluto_schema_v2
from remoterf_device_core.drivers.adalm_pluto.poe import PoePluto
from remoterf_device_core.idl import v2 as idl_v2
from remoterf_device_core.idl.schema import DeviceSchema, idl_expose
from remoterf_device_core.idl.tags import normalize_whitelisted_tags


V1_MAIN_HASH = "sha256:93097fbb33d6680473ccb681d1854d031702b216ebd9f35dfd03d58eea797ad5"


def _make_fake_poe_pluto(*, with_radio=True, fail_power_down=False):
    """Build a real PoePluto instance without touching network/hardware."""
    dev = object.__new__(PoePluto)
    radio = None
    if with_radio:
        radio = SimpleNamespace(
            dds_scales=[0.5, 0.5],
            dds_enabled=[True, True],
            tx_cyclic_buffer=True,
            loopback=1,
            tx_hardwaregain_chan0=-5.0,
            tx_hardwaregain_chan1=-5.0,
            rx_dec8_filter_en=True,
            tx_int8_filter_en=True,
            disable_dds=Mock(),
            tx_destroy_buffer=Mock(),
        )

    def _release_context():
        vars(dev)["release_calls"] += 1
        vars(dev)["_pluto"] = None

    def _power_down():
        vars(dev)["power_down_calls"] += 1
        vars(dev)["_pluto"] = None
        if fail_power_down:
            vars(dev)["_power_off_failed"] = True
        else:
            vars(dev)["_powered"] = False

    vars(dev).update({
        "_ip": "192.168.4.114",
        "_port": "ether2",
        "_serial": "104473b80a160019efff2c005a01be9b75",
        "_switch": {"switch": "192.168.88.1", "user": "admin", "password": "pw"},
        "_lock": None,
        "_powered": with_radio,
        "_power_off_failed": False,
        "fault": None,
        "_pluto": radio,
        "release_calls": 0,
        "power_down_calls": 0,
        "release_context": _release_context,
        "power_down": _power_down,
        "close": _power_down,
    })
    return dev, radio


# --- D5 / R3-4 / R3-6: reject '+*' as declared tag & '*' / '+*' in whitelisted tags ---


def test_idl_expose_rejects_inverted_wildcard_tag():
    with pytest.raises(ValueError, match="reserved"):
        class BadSchema(DeviceSchema):
            @idl_expose(kind="call", tag="+*")
            def call_bad(self):
                return None

    with pytest.raises(ValueError, match="reserved"):
        class BadSpacedSchema(DeviceSchema):
            @idl_expose(kind="call", tag="+ *")
            def call_bad_spaced(self):
                return None


def test_idl_v2_rejects_inverted_wildcard_in_method_and_inherited_tags():
    with pytest.raises(ValueError, match="reserved"):
        idl_v2.method("bad", owner="x.Y", overloads=[idl_v2.overload("default")], tag="+*")

    with pytest.raises(ValueError, match="reserved"):
        idl_v2.build_schema(
            device_type="dummy",
            driver_version="1.0.0",
            client_class="Dummy",
            native_api={"family": "dummy"},
            hardware_profiles=[],
            objects=[idl_v2.object_type("x.Y", kind="remote_handle", ownership={"root": True})],
            methods=[idl_v2.method("op", owner="x.Y", overloads=[idl_v2.overload("default")])],
            errors=[],
            capability_fields=[],
            coverage={},
            inherited_tags={("x.Y", "op"): ("+*",)},
        )


@pytest.mark.parametrize("bad", ["*", "+*", ["SIDECAR", "*"], ["+*"]])
def test_normalize_whitelisted_tags_rejects_wildcards(bad):
    with pytest.raises(ValueError):
        normalize_whitelisted_tags(bad)


# --- D2 / R1-2: v1 Pluto hash and driver_version byte-identical to origin/main ---


def test_pluto_v1_driver_version_and_hash_match_origin_main():
    assert PlutoSchema.driver_version == "0.0.5"
    schema = PlutoSchema()
    assert schema.get_idl_hash() == V1_MAIN_HASH
    v2_schema = build_pluto_schema_v2()
    assert v2_schema["driver_version"] == "0.0.5"

    schemas_path = Path(pluto_schema.__file__).resolve().parents[2] / "schemas.json"
    manifest = json.loads(schemas_path.read_text())
    row = next(d for d in manifest if d["device_type"] == "adalm_pluto")
    assert row["driver_version"] == "0.0.5"
    assert row["v1"] == V1_MAIN_HASH
    assert row["v2"] == v2_schema["schema_hash"]


# --- R4-4 / R3-5: pluto_schema imports and inspects schemas without adi / libiio ---


def test_pluto_schema_imports_without_adi_installed():
    code = (
        "import sys\n"
        "class _BlockAdi:\n"
        "    def find_spec(self, name, path, target=None):\n"
        "        if name == 'adi' or name.startswith('adi.'):\n"
        "            raise ModuleNotFoundError('No module named adi')\n"
        "        return None\n"
        "sys.meta_path.insert(0, _BlockAdi())\n"
        "sys.modules.pop('adi', None)\n"
        "from remoterf_device_core.drivers.adalm_pluto import pluto_schema\n"
        "s = pluto_schema.PlutoSchema()\n"
        f"assert s.get_idl_hash() == {V1_MAIN_HASH!r}\n"
        "assert s.get_idl_v2()['schema_version'] == '2.0'\n"
        "print('OK')\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
    )
    assert proc.stdout.strip() == "OK"


# --- D1 / R1-1 / R1-7: PoE-only v2 visibility & single-wrapper borrowing ---


def test_non_poe_bound_pluto_hides_v2_methods_and_refuses_release_native_context():
    usb_device = SimpleNamespace(uri="usb:1.2.3")
    usb = PlutoSchema()
    usb.bind_inventory({"serial": "abc"})
    usb.bind(usb_device)

    assert not hasattr(usb, "get_idl_v2")
    assert not hasattr(usb, "create_session_schema")
    assert not hasattr(usb, "build_session_metadata_v2")
    with pytest.raises(RuntimeError, match="PoE"):
        usb.release_native_context()
    assert usb.device is usb_device

    ip_device = SimpleNamespace(uri="ip:192.168.2.1")
    static_ip = PlutoSchema()
    static_ip.bind_inventory({"uri": "ip:192.168.2.1"})
    static_ip.bind(ip_device)
    assert not hasattr(static_ip, "get_idl_v2")
    assert not hasattr(static_ip, "create_session_schema")
    with pytest.raises(RuntimeError, match="PoE"):
        static_ip.release_native_context()
    assert static_ip.device is ip_device

    # Unbound PlutoSchema still exposes get_idl_v2() for manifest/lab_copy,
    # but hides create_session_schema / build_session_metadata_v2.
    unbound = PlutoSchema()
    assert unbound.get_idl_v2()["schema_version"] == "2.0"
    assert not hasattr(unbound, "create_session_schema")
    assert not hasattr(unbound, "build_session_metadata_v2")


def test_poe_pluto_borrows_single_wrapper_preserves_fault_and_close_does_not_power_down():
    dev, _radio = _make_fake_poe_pluto(with_radio=False)
    vars(dev)["_power_off_failed"] = True

    inv = PlutoSchema()
    inv.bind_inventory({"serial": vars(dev)["_serial"], "poe": True, "ip": vars(dev)["_ip"], "poe_port": "ether2"})
    inv.bind(dev)

    assert hasattr(inv, "get_idl_v2")
    clone = inv.create_session_schema()
    assert clone.device is dev
    assert inv.device is dev
    assert vars(clone.device)["_power_off_failed"] is True

    # Closing the borrowed session clone releases context only and never calls power_down.
    clone.close_native_device()
    assert clone.device is None
    assert inv.device is dev
    assert vars(dev)["release_calls"] == 1
    assert vars(dev)["power_down_calls"] == 0


# --- R4-1: release_native_context quiets active TX before dropping libiio context ---


def test_release_native_context_quiets_active_tx_and_keeps_poe_attached():
    dev, radio = _make_fake_poe_pluto(with_radio=True)
    inv = PlutoSchema()
    inv.bind_inventory({"serial": vars(dev)["_serial"], "poe": True, "ip": vars(dev)["_ip"], "poe_port": "ether2"})
    inv.bind(dev)

    inv.release_native_context()

    radio.disable_dds.assert_called_once()
    radio.tx_destroy_buffer.assert_called_once()
    assert radio.dds_scales == [0, 0]
    assert radio.dds_enabled == [False, False]
    assert radio.tx_cyclic_buffer is False
    assert radio.loopback == 0
    assert radio.tx_hardwaregain_chan0 == -89.75
    assert radio.tx_hardwaregain_chan1 == -89.75
    assert radio.rx_dec8_filter_en is False
    assert radio.tx_int8_filter_en is False
    assert vars(dev)["release_calls"] == 1
    assert vars(dev)["power_down_calls"] == 0
    assert inv.device is dev


def test_release_native_context_cuts_power_on_tx_teardown_error_and_fails_closed_if_power_off_fails():
    dev, radio = _make_fake_poe_pluto(with_radio=True, fail_power_down=False)
    radio.disable_dds.side_effect = OSError("iio link wedged")
    inv = PlutoSchema()
    inv.bind_inventory({"serial": vars(dev)["_serial"], "poe": True, "ip": vars(dev)["_ip"], "poe_port": "ether2"})
    inv.bind(dev)

    inv.release_native_context()
    assert vars(dev)["power_down_calls"] == 1
    assert vars(dev)["release_calls"] == 0
    assert inv.device is dev

    # When both TX teardown AND power_down fail (_power_off_failed=True), fail closed with RuntimeError.
    dev2, radio2 = _make_fake_poe_pluto(with_radio=True, fail_power_down=True)
    radio2.disable_dds.side_effect = OSError("iio link wedged")
    inv2 = PlutoSchema()
    inv2.bind_inventory({"serial": vars(dev2)["_serial"], "poe": True, "ip": vars(dev2)["_ip"], "poe_port": "ether2"})
    inv2.bind(dev2)

    with pytest.raises(RuntimeError, match="power-off failed"):
        inv2.release_native_context()
    assert vars(dev2)["power_down_calls"] == 1
