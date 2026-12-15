"""Unit tests for PlutoFastslot and load_wasm_controller client helpers."""
from __future__ import annotations

import base64
import gzip

import pytest

from remoterf import integrations
from remoterf.integrations import IntegrationError, PlutoFastslot, load_wasm_controller
from test_integrations_helper import FakeRadio


_MINIMAL_WASM = b"\x00asm\x01\x00\x00\x00" + b"\x00" * 32


@pytest.fixture(autouse=True)
def fast_poll(monkeypatch):
    monkeypatch.setattr(integrations, "POLL_S", 0)


def test_load_wasm_controller_bytes_and_file_paths(tmp_path):
    # Default compress=True produces deterministic gzip payload.
    enc_gz = load_wasm_controller(_MINIMAL_WASM)
    assert enc_gz["encoding"] == "gzip"
    raw_from_gz = gzip.decompress(base64.b64decode(enc_gz["module_b64"].encode("ascii"), validate=True))
    assert raw_from_gz == _MINIMAL_WASM
    assert load_wasm_controller(bytearray(_MINIMAL_WASM)) == enc_gz
    assert load_wasm_controller(memoryview(_MINIMAL_WASM)) == enc_gz

    # compress=False produces raw base64.
    enc_raw = load_wasm_controller(_MINIMAL_WASM, compress=False)
    assert enc_raw["encoding"] == "raw"
    assert base64.b64decode(enc_raw["module_b64"].encode("ascii"), validate=True) == _MINIMAL_WASM

    # Reads from both Path and str filesystem paths.
    wasm_path = tmp_path / "controller.wasm"
    wasm_path.write_bytes(_MINIMAL_WASM)
    assert load_wasm_controller(wasm_path) == enc_gz
    assert load_wasm_controller(str(wasm_path), compress=False) == enc_raw


def test_load_wasm_controller_rejects_invalid_inputs(tmp_path):
    with pytest.raises(ValueError, match="magic header"):
        load_wasm_controller(b"not-a-wasm-binary")
    with pytest.raises(ValueError, match="magic header"):
        load_wasm_controller(b"\x00asm\x02\x00\x00\x00")
    with pytest.raises(ValueError, match="size"):
        load_wasm_controller(b"")
    with pytest.raises(ValueError, match="size"):
        load_wasm_controller(b"\x00asm\x01\x00\x00\x00" + b"\x00" * (256 * 1024))

    # Incompressible 90 KiB raw exceeds 112 KiB base64 when compress=False.
    incompressible = b"\x00asm\x01\x00\x00\x00" + bytes((i * 73 + 19) & 0xFF for i in range(90 * 1024))
    with pytest.raises(ValueError, match="114688"):
        load_wasm_controller(incompressible, compress=False)

    oversized_file = tmp_path / "huge.wasm"
    oversized_file.write_bytes(b"\x00asm\x01\x00\x00\x00" + b"\x00" * (256 * 1024))
    with pytest.raises(ValueError, match="size"):
        load_wasm_controller(oversized_file)

    with pytest.raises(ValueError, match="compress"):
        load_wasm_controller(_MINIMAL_WASM, compress=1)
    with pytest.raises(TypeError):
        load_wasm_controller(12345)


def test_pluto_fastslot_helper_slotted_closed_loop_and_fetch_csv():
    radio = FakeRadio(actions=("health", "run"))

    def custom_result(action, params):
        if action == "health":
            return {"ready": True, "worker_alive": True, "fastlock": True}
        if action == "run":
            radio.artifacts["run-0001.csv"] = b"slot,action,wasm_us\n0,listen,14.200\n"
            return {"ok": True, "end_reason": "completed", "slots": 1, "artifacts": ["run-0001.csv"]}
        return {}

    radio.result = custom_result

    wasm = load_wasm_controller(_MINIMAL_WASM)
    with PlutoFastslot(
        radio,
        "closed_loop",
        channels=[915_000_000],
        max_slots=1,
        wasm=wasm,
    ) as app:
        start_req = next(req for method, req in radio.requests if method == "integration_start")
        assert start_req["integration_id"] == "org.remoterf.pluto_fastslot"
        assert start_req["profile"] == "closed_loop"
        assert start_req["configuration"]["wasm"] == wasm

        assert app.health()["fastlock"] is True
        summary = app.run(max_slots=1)
        assert summary["end_reason"] == "completed"
        csv_text = app.fetch_csv(summary)
        assert csv_text == "slot,action,wasm_us\n0,listen,14.200\n"
        assert app.fetch_csv("run-0001.csv") == csv_text

        with pytest.raises(ValueError, match="artifacts"):
            app.fetch_csv({"ok": True})
        with pytest.raises(ValueError, match="summary dict"):
            app.fetch_csv(123)
    assert radio.released is True

    # Default profile is "slotted"; unknown profile rejected.
    slotted = PlutoFastslot(FakeRadio(actions=("health", "run")), channels=[915_000_000], schedule="r0")
    assert slotted._profile == "slotted"
    with pytest.raises(ValueError, match="profile"):
        PlutoFastslot(FakeRadio(), "bogus")


def test_pluto_fastslot_run_raises_on_ok_false():
    radio = FakeRadio(actions=("health", "run"))
    responses = iter([
        {"ok": False, "error": "another run is already in progress"},
        {"ok": False},
    ])
    radio.result = lambda action, params: next(responses)

    with PlutoFastslot(radio, "closed_loop", channels=[915_000_000], max_slots=1) as app:
        with pytest.raises(IntegrationError, match="another run is already in progress") as err1:
            app.run()
        assert err1.value.code == "run_failed"

        with pytest.raises(IntegrationError, match="run_failed") as err2:
            app.run()
        assert err2.value.code == "run_failed"
