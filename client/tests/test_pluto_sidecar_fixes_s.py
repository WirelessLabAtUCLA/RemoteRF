"""Focused regression tests for Job S client fixes (D2 / R1-2, R5-4)."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from remoterf.common.grpc import grpc_pb2
from remoterf.common.utils import map_arg
from remoterf.core.dynamic_v2_transport import DynamicV2Transport, INTEGRATIONS_SCHEMA_OPT_IN
from remoterf.core.v2_errors import RemoteRFProtocolError, raise_for_envelope
from remoterf.drivers import dynamic_device
from remoterf.drivers.adalm_pluto import adalm_pluto_remote


V1_MAIN_HASH = "sha256:93097fbb33d6680473ccb681d1854d031702b216ebd9f35dfd03d58eea797ad5"


def test_adalm_pluto_remote_v1_version_and_hash_unchanged():
    assert adalm_pluto_remote._SCHEMA_HASH == V1_MAIN_HASH
    header = Path(adalm_pluto_remote.__file__).read_text(encoding="utf-8")
    assert "driver_version: 0.0.5" in header
    assert V1_MAIN_HASH in header


def test_dynamic_v2_transport_get_schema_opt_in_flag():
    captured = []

    class FakeControlStub:
        def Negotiate(self, req, timeout=None):
            return grpc_pb2.NegotiateResponse(
                schema_version="2.0",
                control_protocol_version="2.0",
                streaming_protocol_version="1.0",
            )

        def GetSchema(self, req, timeout=None):
            captured.append(list(req.schema_versions))
            return grpc_pb2.GetSchemaResponse(
                schema_version="2.0",
                schema_json=json.dumps({
                    "schema_version": "2.0",
                    "device_type": "adalm_pluto",
                    "schema_hash": "sha256:abc",
                }),
                schema_hash="sha256:abc",
            )

    transport = DynamicV2Transport(control_stub=FakeControlStub(), sample_stub=object())

    # Default get_schema does NOT send integrations opt-in.
    transport.get_schema("tok-1")
    assert captured[-1] == ["2.0"]

    # Integrations client opts in explicitly.
    transport.get_schema("tok-1", include_integrations=True)
    assert captured[-1] == ["2.0", INTEGRATIONS_SCHEMA_OPT_IN]


def test_write_v2_driver_files_rejects_non_uhd_schema(tmp_path, monkeypatch):
    import hashlib

    monkeypatch.setattr(dynamic_device, "_DRIVERS_DIR", tmp_path)
    pluto_v2 = {
        "schema_version": "2.0",
        "device_type": "adalm_pluto",
        "driver_version": "0.0.5",
        "client_class": "Pluto",
        "native_api": {"family": "pyadi-iio"},
        "hardware_profiles": [],
        "objects": [{"id": "adi.Pluto", "python_path": "adi.Pluto", "kind": "remote_handle", "ownership": {"root": True}}],
        "methods": [],
        "errors": [],
        "capability_fields": [],
        "coverage": {},
    }
    canonical = json.dumps(pluto_v2, sort_keys=True, separators=(",", ":"))
    pluto_v2["schema_hash"] = "sha256:" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    with pytest.raises(ValueError, match="integration-only"):
        dynamic_device._write_v2_driver_files(pluto_v2)


def test_is_v2_driver_detects_poisoned_pluto_file_and_v1_write_repairs_it(tmp_path, monkeypatch):
    monkeypatch.setattr(dynamic_device, "_DRIVERS_DIR", tmp_path)

    poisoned_schema = {
        "schema_version": "2.0",
        "device_type": "adalm_pluto",
        "native_api": {"family": "pyadi-iio"},
    }
    pkg_dir = tmp_path / "adalm_pluto"
    pkg_dir.mkdir()
    py_path = pkg_dir / "adalm_pluto_remote.py"
    pyi_path = pkg_dir / "adalm_pluto_remote.pyi"
    py_path.write_text(
        "# Auto-generated from Dynamic IDL schema v2 — do not edit.\n"
        "from ..dynamic_v2 import build_uhd_bindings\n"
        f"_SCHEMA = {poisoned_schema!r}\n",
        encoding="utf-8",
    )
    pyi_path.write_text("# stale poisoned stub\n", encoding="utf-8")

    # Poisoned non-UHD v2 file must NOT be treated as a real v2 driver.
    assert dynamic_device._is_v2_driver(py_path) is False

    # A real UHD v2 driver file IS still protected.
    uhd_dir = tmp_path / "usrp"
    uhd_dir.mkdir()
    uhd_path = uhd_dir / "usrp_remote.py"
    uhd_schema = {
        "schema_version": "2.0",
        "device_type": "usrp",
        "native_api": {"family": "uhd-python"},
    }
    uhd_path.write_text(
        "# Auto-generated from Dynamic IDL schema v2 — do not edit.\n"
        "from ..dynamic_v2 import build_uhd_bindings\n"
        f"_SCHEMA = {uhd_schema!r}\n",
        encoding="utf-8",
    )
    assert dynamic_device._is_v2_driver(uhd_path) is True

    # Writing v1 files repairs the poisoned Pluto driver and removes stale .pyi stub.
    v1_idl = {
        "schema_version": "1.0",
        "device_type": "adalm_pluto",
        "driver_version": "0.0.5",
        "schema_hash": V1_MAIN_HASH,
        "rpc_prefix": "Adalm_pluto",
        "client_class": "Pluto",
        "properties": {},
        "methods": {},
    }
    dynamic_device._write_v1_driver_files(v1_idl)
    assert not pyi_path.exists()
    content = py_path.read_text(encoding="utf-8")
    assert "build_uhd_bindings" not in content
    assert V1_MAIN_HASH in content


def test_fetch_idl_retries_v1_when_server_returns_integration_only_v2(monkeypatch):
    calls = []
    v1_payload = {
        "schema_version": "1.0",
        "device_type": "adalm_pluto",
        "driver_version": "0.0.5",
        "schema_hash": V1_MAIN_HASH,
    }
    pluto_v2_payload = {
        "schema_version": "2.0",
        "device_type": "adalm_pluto",
        "driver_version": "0.0.5",
        "schema_hash": "sha256:plutov2",
        "native_api": {"family": "pyadi-iio"},
    }

    def fake_rpc_client(*, function_name, args):
        assert function_name == "IDL:get_drivers"
        calls.append(dict(args))
        payload = pluto_v2_payload if "schema_versions" in args else v1_payload
        return SimpleNamespace(results={"schema": map_arg(json.dumps(payload))})

    import importlib
    monkeypatch.setattr(importlib.import_module("remoterf.core.grpc_client"), "rpc_client", fake_rpc_client)
    result = dynamic_device.fetch_idl(device_id=7, prefer_v2=True)
    assert len(calls) == 2
    assert "schema_versions" in calls[0]
    assert "schema_versions" not in calls[1]
    assert result["schema_version"] == "1.0"
    assert result["schema_hash"] == V1_MAIN_HASH


def test_raise_for_envelope_survives_deeply_nested_and_non_dict_details():
    depth = sys.getrecursionlimit() + 500
    deep_json = "[" * depth + "]" * depth
    env_deep = grpc_pb2.ErrorEnvelope(
        code="RemoteRFProtocolError",
        message="boom",
        details_json=deep_json,
    )
    with pytest.raises(RemoteRFProtocolError) as caught_deep:
        raise_for_envelope(env_deep)
    assert caught_deep.value.details == {"raw_details": deep_json}

    for non_dict in ("[1,2,3]", '"hello"', "42", "null"):
        env = grpc_pb2.ErrorEnvelope(
            code="RemoteRFProtocolError",
            message="non-dict",
            details_json=non_dict,
        )
        with pytest.raises(RemoteRFProtocolError) as caught:
            raise_for_envelope(env)
        assert caught.value.details == {"raw_details": non_dict}
