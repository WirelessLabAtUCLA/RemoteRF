"""Closed-loop UDP sidecar tests with a real 127.0.0.1 controller thread and fake PHY/Pluto."""
from __future__ import annotations

import base64
import csv
from dataclasses import dataclass
import math
from pathlib import Path
import socket
import struct
import sys
import threading
import time
from types import MappingProxyType

import numpy as np
import pytest

from remoterf_device_core.adapters import pluto_fastslot
from remoterf_device_core.adapters.pluto_fastslot import control, worker
from remoterf_device_core.adapters.pluto_fastslot.validator import (
    CLOSED_LOOP_PROFILE,
    MAX_IQ_AMPLITUDE,
    MIN_TX_GAIN_DB,
    serialize_adapter_options,
    serialize_device_limits,
    validate_configuration,
)
from remoterf_device_core.integrations import IntegrationError, Manifest, Registry
from remoterf_device_core.integrations.ownership import Gate, Journal
from remoterf_device_core.integrations.runtime import Binding, Runtime
from test_pluto_fastslot_adapter import ThreadedWorkerProcesses, _wait_until
from test_pluto_fastslot_worker import FakeClock, FakePluto


# Deterministic fake PHY matching the exact R3-5 API (phy.py is implemented by another job).
class FakePhy:
    MCS_BPSK = 0
    MCS_QPSK = 1
    MCS_16QAM = 2
    MAX_PAYLOAD = 255

    _PREAMBLE = b"FPHY"
    _BITS_PER_SYM = {0: 1, 1: 2, 2: 4}

    @dataclass(frozen=True)
    class Frame:
        link_id: int
        kind: int
        seq: int
        mcs: int
        payload: bytes

    @classmethod
    def _crc16(cls, data: bytes) -> int:
        crc = 0xFFFF
        for b in data:
            crc ^= b << 8
            for _ in range(8):
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF if (crc & 0x8000) else ((crc << 1) & 0xFFFF)
        return crc

    @classmethod
    def frame_samples(cls, payload_len: int, mcs: int, sps: int) -> int:
        # Preamble (32 BPSK sym) + 6-byte header (48 BPSK sym) + (payload + 2B CRC) in MCS + 8 tail sym.
        bps = cls._BITS_PER_SYM[mcs]
        payload_syms = ((payload_len + 2) * 8 + bps - 1) // bps
        return (32 + 48 + payload_syms + 8) * sps

    @classmethod
    def modulate(cls, frame: Frame, sps: int) -> np.ndarray:
        hdr = struct.pack("<BBHBB", frame.link_id, frame.kind, frame.seq, frame.mcs, len(frame.payload))
        crc = struct.pack("<H", cls._crc16(hdr + frame.payload))
        wire = cls._PREAMBLE + hdr + frame.payload + crc
        n_samp = cls.frame_samples(len(frame.payload), frame.mcs, sps)
        # Encode preamble + bytes deterministically into unit-amplitude complex samples.
        # Real part carries BPSK-style bit stream for preamble/header/payload/crc across sps-spaced samples.
        bits = np.unpackbits(np.frombuffer(wire, dtype=np.uint8))
        out = np.zeros(n_samp, dtype=np.complex128)
        # Store bit values in complex phase (1+0j for 1, -1+0j for 0) with scale 0.9 <= 1.0.
        # Use 1 sample per bit at start so even 16-QAM payloads fit inside frame_samples cleanly.
        assert bits.size <= n_samp
        out[: bits.size] = np.where(bits == 1, 0.9 + 0j, -0.9 + 0j)
        if bits.size < n_samp:
            out[bits.size :] = 0.25 + 0.25j
        return out

    @classmethod
    def demodulate(cls, iq, sps: int, sample_rate: float) -> tuple[Frame | None, dict]:
        arr = np.asarray(iq, dtype=np.complex128).ravel()
        mean_p = float(np.mean(arr.real * arr.real + arr.imag * arr.imag)) if arr.size else 0.0
        energy_dbfs = 10.0 * math.log10(mean_p) if mean_p > 1e-12 else -120.0
        if arr.size < 96 or mean_p < 1e-10:
            return None, {"energy_dbfs": energy_dbfs}
        # Scale-invariant decoding of the deterministic BPSK-coded header/payload/crc.
        bits = (arr.real >= 0.0).astype(np.uint8)
        pre_bits = np.unpackbits(np.frombuffer(cls._PREAMBLE, dtype=np.uint8))
        if not np.array_equal(bits[: pre_bits.size], pre_bits):
            return None, {"energy_dbfs": energy_dbfs}
        hdr_start = pre_bits.size
        hdr_bytes = np.packbits(bits[hdr_start : hdr_start + 48]).tobytes()
        link_id, kind, seq, mcs, plen = struct.unpack("<BBHBB", hdr_bytes)
        if mcs not in cls._BITS_PER_SYM or plen > cls.MAX_PAYLOAD:
            return None, {"energy_dbfs": energy_dbfs, "snr_db": 20.0, "cfo_hz": 0.0, "start_index": 0}
        body_bits_len = (plen + 2) * 8
        if hdr_start + 48 + body_bits_len > bits.size:
            return None, {"energy_dbfs": energy_dbfs, "snr_db": 20.0, "cfo_hz": 0.0, "start_index": 0}
        body = np.packbits(bits[hdr_start + 48 : hdr_start + 48 + body_bits_len]).tobytes()
        payload, crc_bytes = body[:plen], body[plen : plen + 2]
        if struct.unpack("<H", crc_bytes)[0] != cls._crc16(hdr_bytes + payload):
            return None, {"energy_dbfs": energy_dbfs, "snr_db": 20.0, "cfo_hz": 0.0, "start_index": 0}
        return (
            cls.Frame(link_id=link_id, kind=kind, seq=seq, mcs=mcs, payload=payload),
            {"energy_dbfs": energy_dbfs, "snr_db": 24.5, "cfo_hz": 0.0, "start_index": 0},
        )


def _key_pair() -> tuple[bytes, str]:
    key = bytes(range(10, 42))
    return key, base64.b64encode(key).decode("ascii")


def _cl_limits(**overrides) -> dict:
    base = {
        "tx_min_freq": 902_000_000,
        "tx_max_freq": 928_000_000,
        "tx_max_gain_db": -10.0,
        "tx_enabled": True,
    }
    base.update(overrides)
    return serialize_device_limits(base)


def _cl_job(
    *,
    port: int,
    key_b64: str,
    host: str = "127.0.0.1",
    max_slots: int = 12,
    slot_period_us: int = 10_000,
    slot_samples: int = 4096,
    channels: list[int] | None = None,
    power_levels_db: list[float] | None = None,
    heartbeat_ms: int = 250,
    default_action: str = "listen",
    tx_duty_max_per_100: int | None = None,
    operator_duty: int = 50,
    peers: list[str] | None = None,
    limits_override: dict | None = None,
    start_at_unix_ms: int | None = None,
    wall_clock=time.time,
) -> dict:
    limits = _cl_limits(**(limits_override or {}))
    opts = serialize_adapter_options({
        "tx_duty_max_per_100": operator_duty,
        "closed_loop_peers": ["127.0.0.0/8"] if peers is None else peers,
        "closed_loop_heartbeat_max_ms": 1000,
    })
    raw_cfg = {
        "sample_rate": 2_000_000,
        "slot_samples": slot_samples,
        "slot_period_us": slot_period_us,
        "channels": [915_000_000, 920_000_000] if channels is None else channels,
        "tx_gain_db": -15.0,
        "rx_gain_db": 25.0,
        "sps": 4,
        "power_levels_db": [0.0, -6.0] if power_levels_db is None else power_levels_db,
        "max_slots": max_slots,
        "controller": {"host": host, "port": port, "key_b64": key_b64},
        "heartbeat_ms": heartbeat_ms,
        "default_action": default_action,
    }
    if tx_duty_max_per_100 is not None:
        raw_cfg["tx_duty_max_per_100"] = tx_duty_max_per_100
    if start_at_unix_ms is not None:
        raw_cfg["start_at_unix_ms"] = start_at_unix_ms
    cfg = validate_configuration(
        CLOSED_LOOP_PROFILE,
        raw_cfg,
        device_limits=limits,
        adapter_options=opts,
        wall_clock=wall_clock,
    )
    return {
        "mode": "run",
        "job_id": "run-0001",
        "selector": {"serial": "10447392da11", "uri": "ip:192.168.4.101"},
        "device_limits": limits,
        "adapter_options": opts,
        "profile": CLOSED_LOOP_PROFILE,
        "configuration": cfg,
        "action_timeout_s": 30.0,
        "artifact_name": "run-0001.csv",
    }


class RealUdpController:
    """Real UDP controller thread bound on 127.0.0.1 for end-to-end closed_loop tests."""

    def __init__(self, key: bytes, *, on_hello=None, on_obs=None):
        self.key = key
        self._on_hello = on_hello
        self._on_obs = on_obs
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.02)
        self.port = self.sock.getsockname()[1]
        self.hellos: list[control.Hello] = []
        self.obs: list[control.Obs] = []
        self.ends: list[control.End] = []
        self.worker_addr: tuple[str, int] | None = None
        self.run_nonce: bytes | None = None
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def send(self, pkt: bytes) -> None:
        assert self.worker_addr is not None
        self.sock.sendto(pkt, self.worker_addr)

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=2.0)
        self.sock.close()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                data, addr = self.sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            decoded = control.decode_datagram(data, self.key)
            if decoded is None:
                continue
            mtype, nonce, msg = decoded
            if self.worker_addr is None:
                self.worker_addr = addr
                self.run_nonce = nonce
            if mtype == control.MSG_HELLO:
                self.hellos.append(msg)
                if self._on_hello is not None:
                    self._on_hello(self, nonce, msg)
            elif mtype == control.MSG_OBS:
                self.obs.append(msg)
                if self._on_obs is not None:
                    self._on_obs(self, nonce, msg)
            elif mtype == control.MSG_END:
                self.ends.append(msg)


def test_closed_loop_real_udp_decisions_rx_power_invalid_missed_and_bad_datagrams(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    # Prepare one RX buffer containing a valid FakePhy frame for slot 2 (listen).
    rx_frame = FakePhy.Frame(link_id=7, kind=3, seq=42, mcs=FakePhy.MCS_QPSK, payload=b"rx-hello")
    rx_sig = np.zeros(4096, dtype=np.complex128)
    mod_rx = FakePhy.modulate(rx_frame, 4) * 512.0  # pyadi-scaled amplitude
    rx_sig[: mod_rx.size] = mod_rx

    hello_handled = [False]
    rogue_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rogue_sock.bind(("127.0.0.1", 0))

    def on_hello(ctrl: RealUdpController, nonce: bytes, hello: control.Hello):
        if hello_handled[0]:
            return
        hello_handled[0] = True
        assert hello.slot_period_us == 8000
        assert hello.channels == 2
        assert hello.power_levels == 2
        assert hello.max_payload == 255
        # Send slot 0 twice so the later valid DECISION overwrites the earlier one.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE)))
        ctrl.send(
            control.encode_decision(
                key,
                nonce,
                control.Decision(
                    for_slot=0, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_BPSK, pwr_idx=0,
                    link_id=1, kind=2, seq=10, payload=b"slot0-pwr0",
                ),
            )
        )
        # Slot 1: TX at power level -6 dB (pwr_idx=1) on channel 1.
        ctrl.send(
            control.encode_decision(
                key,
                nonce,
                control.Decision(
                    for_slot=1, act=control.ACT_TX, ch=1, mcs=FakePhy.MCS_16QAM, pwr_idx=1,
                    link_id=1, kind=2, seq=11, payload=b"slot1-pwr1",
                ),
            )
        )
        # Slot 2: LISTEN on channel 0 -> demodulates rx_frame.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=2, act=control.ACT_LISTEN, ch=0)))
        # Slot 3: intentionally omitted -> missed_decision -> default_action ("listen").
        # Slot 4: invalid channel (ch=5 >= 2) -> idle / invalid_decision.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=4, act=control.ACT_TX, ch=5)))
        # Slot 5: invalid MCS (mcs=9) -> idle / invalid_decision.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=5, act=control.ACT_TX, ch=0, mcs=9)))
        # Slot 6: invalid pwr_idx (pwr_idx=3 >= 2) -> idle / invalid_decision.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=6, act=control.ACT_TX, ch=0, pwr_idx=3)))
        # Slot 7: explicit IDLE -> idle / ok.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=7, act=control.ACT_IDLE)))
        # Decision too far ahead (>1024 slots) -> dropped without error.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=2000, act=control.ACT_TX, ch=0)))
        # Inject untrusted/bad datagrams: bad HMAC, wrong nonce, oversized (>600 B), rogue source port.
        ctrl.send(b"RRFS" + b"\x01\x04" + nonce + b"\x00" * 16)
        ctrl.send(control.encode_keepalive(key, b"\x99" * 8))
        ctrl.send(b"X" * 601)
        rogue_sock.sendto(control.encode_keepalive(key, nonce), ctrl.worker_addr)

    def on_obs(ctrl: RealUdpController, nonce: bytes, obs: control.Obs):
        ctrl.send(control.encode_keepalive(key, nonce))

    ctrl = RealUdpController(key, on_hello=on_hello, on_obs=on_obs)
    ctrl.start()
    try:
        radio = FakePluto(fastlock=True, rx_queue=[rx_sig, np.zeros(4096, dtype=np.complex128)])
        job = _cl_job(
            port=ctrl.port,
            key_b64=key_b64,
            max_slots=8,
            slot_period_us=8000,
            heartbeat_ms=400,
            default_action="listen",
        )
        summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts")
    finally:
        ctrl.stop()
        rogue_sock.close()

    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    assert summary["slots"] == 8
    assert summary["tx"] == 2
    assert summary["listen"] == 2  # slot 2 + slot 3 (default_action=listen)
    assert summary["idle"] == 4  # slots 4, 5, 6 (invalid) + slot 7 (idle)
    assert summary["decision_missed"] == 1
    assert summary["invalid_decisions"] == 3
    assert summary["duty_blocked"] == 0
    assert summary["rx_ok"] == 1
    assert summary["bad_datagrams"] >= 4
    assert summary["start_error_us"] is None
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB

    # Verify TX waveforms: padded to 4096, peak <= 16384 * 10^(p/20), and -6 dB is half of 0 dB.
    assert len(radio.tx_calls) == 2
    assert all(c["len"] == 4096 and c["tx_gain"] == -15.0 for c in radio.tx_calls)
    peak0 = float(np.max(np.abs(radio.tx_calls[0]["samples"])))
    peak1 = float(np.max(np.abs(radio.tx_calls[1]["samples"])))
    assert peak0 <= MAX_IQ_AMPLITUDE + 1.0
    assert peak1 <= MAX_IQ_AMPLITUDE * (10.0 ** (-6.0 / 20.0)) + 1.0
    assert peak1 == pytest.approx(peak0 * (10.0 ** (-6.0 / 20.0)), rel=0.05)

    # Verify OBS messages received by controller include demodulated frame on slot 2 and END at close.
    obs_by_slot = {o.slot: o for o in ctrl.obs}
    assert len(obs_by_slot) == 8
    assert obs_by_slot[0].action == control.ACT_TX and obs_by_slot[0].reason == control.REASON_OK
    assert obs_by_slot[2].rx_ok is True
    assert obs_by_slot[2].link_id == 7 and obs_by_slot[2].seq == 42 and obs_by_slot[2].payload == b"rx-hello"
    assert obs_by_slot[3].action == control.ACT_LISTEN and obs_by_slot[3].reason == control.REASON_MISSED_DECISION
    assert obs_by_slot[4].action == control.ACT_IDLE and obs_by_slot[4].reason == control.REASON_INVALID_DECISION
    assert ctrl.ends and ctrl.ends[0].end_reason == control.END_COMPLETED and ctrl.ends[0].slots == 8

    # Verify exact CSV columns and content.
    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == [
            "slot", "start_us", "action", "reason", "ch", "mcs", "pwr_idx",
            "payload_len", "energy_dbfs", "rx_ok", "snr_db", "decision_lead_us",
            "duty_in_window", "retune_us", "overrun",
        ]
        rows = list(reader)
    assert len(rows) == 8
    assert [r["action"] for r in rows] == ["tx", "tx", "listen", "listen", "idle", "idle", "idle", "idle"]
    assert [r["reason"] for r in rows] == [
        "ok", "ok", "ok", "missed_decision",
        "invalid_decision", "invalid_decision", "invalid_decision", "ok",
    ]
    assert rows[2]["rx_ok"] == "1" and float(rows[2]["snr_db"]) == pytest.approx(24.5, abs=0.01)
    assert rows[3]["decision_lead_us"] == ""
    assert float(rows[0]["decision_lead_us"]) >= 0.0
    assert [int(r["duty_in_window"]) for r in rows] == [1, 2, 2, 2, 2, 2, 2, 2]


def test_closed_loop_duty_blocking_and_default_idle_and_oversized_frame(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    sent = [False]

    def on_hello(ctrl: RealUdpController, nonce: bytes, _hello: control.Hello):
        if sent[0]:
            return
        sent[0] = True
        # Request TX on slots 0..3 with duty cap=2 -> slots 0,1 TX; slots 2,3 duty_blocked!
        for s in range(4):
            ctrl.send(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=s, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"ok"),
                )
            )
        # Slot 4: BPSK 255-byte payload needs >2048 samples > slot_samples=512 -> invalid_decision!
        ctrl.send(
            control.encode_decision(
                key, nonce,
                control.Decision(for_slot=4, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_BPSK, payload=b"x" * 255),
            )
        )
        # Slot 5: omitted -> missed_decision with default_action="idle".

    ctrl = RealUdpController(key, on_hello=on_hello)
    ctrl.start()
    try:
        radio = FakePluto(fastlock=True)
        job = _cl_job(
            port=ctrl.port,
            key_b64=key_b64,
            max_slots=6,
            slot_samples=512,
            slot_period_us=5000,
            heartbeat_ms=500,
            default_action="idle",
            operator_duty=2,
        )
        summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts")
    finally:
        ctrl.stop()

    assert summary["end_reason"] == "completed"
    assert summary["tx"] == 2
    assert summary["duty_blocked"] == 2
    assert summary["invalid_decisions"] == 1
    assert summary["decision_missed"] == 1
    assert summary["listen"] == 0
    assert summary["idle"] == 4
    assert len(radio.tx_calls) == 2

    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["reason"] for r in rows] == [
        "ok", "ok", "duty_blocked", "duty_blocked", "invalid_decision", "missed_decision",
    ]
    assert [r["action"] for r in rows] == ["tx", "tx", "idle", "idle", "idle", "idle"]


def test_closed_loop_controller_silent_at_start_ends_unreachable_with_no_tx(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    # Bind a silent UDP socket on 127.0.0.1 that receives HELLO packets and never replies.
    silent_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    silent_sock.bind(("127.0.0.1", 0))
    silent_sock.setblocking(False)
    port = silent_sock.getsockname()[1]

    # Use FakeClock so we verify the exact 5.0 s HELLO timeout without sleeping 5 real seconds.
    clock = FakeClock(step_s=0.001)
    radio = FakePluto(fastlock=True)
    try:
        job = _cl_job(port=port, key_b64=key_b64, max_slots=10, slot_period_us=10_000)
        t0 = clock.now
        summary = worker.run_plan(
            job,
            radio=radio,
            artifacts_dir=tmp_path / "artifacts",
            clock=clock,
            sleep=clock.sleep,
        )
        elapsed_sim = clock.now - t0
    finally:
        # Drain received packets to confirm HELLO & END were sent.
        pkts = []
        while True:
            try:
                data, _ = silent_sock.recvfrom(1024)
                pkts.append(data)
            except BlockingIOError:
                break
        silent_sock.close()

    assert summary["ok"] is True
    assert summary["end_reason"] == "controller_unreachable"
    assert summary["slots"] == 0
    assert summary["tx"] == 0
    assert elapsed_sim >= 5.0
    assert radio.tx_calls == []
    # TX gain was NEVER raised above MIN_TX_GAIN_DB!
    assert all(val == MIN_TX_GAIN_DB for name, val in radio.events if name == "tx_gain")
    assert (tmp_path / "artifacts" / "run-0001.csv").is_file()
    decoded_types = [control.decode_datagram(p, key)[0] for p in pkts if control.decode_datagram(p, key)]
    assert decoded_types.count(control.MSG_HELLO) >= 10
    assert control.MSG_END in decoded_types


def test_closed_loop_controller_stops_mid_run_mutes_within_heartbeat_plus_slot(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    heartbeat_ms = 60
    slot_period_us = 10_000  # 10 ms
    last_ctrl_send_s: list[float] = []
    sent_count = [0]

    def on_hello(ctrl: RealUdpController, nonce: bytes, _hello: control.Hello):
        if sent_count[0] == 0:
            sent_count[0] += 1
            for s in range(20):
                ctrl.send(
                    control.encode_decision(
                        key, nonce,
                        control.Decision(for_slot=s, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_QPSK, payload=b"go"),
                    )
                )
            last_ctrl_send_s.append(time.monotonic())
            # Go completely silent after sending initial decisions!

    mute_times: list[float] = []
    tx_times: list[float] = []

    class TimedDeadmanPluto(FakePluto):
        def tx(self, samples):
            tx_times.append(time.monotonic())
            super().tx(samples)

        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) == MIN_TX_GAIN_DB and tx_times:
                mute_times.append(time.monotonic())

    ctrl = RealUdpController(key, on_hello=on_hello)
    ctrl.start()
    try:
        radio = TimedDeadmanPluto(fastlock=True)
        job = _cl_job(
            port=ctrl.port,
            key_b64=key_b64,
            max_slots=50,
            slot_period_us=slot_period_us,
            heartbeat_ms=heartbeat_ms,
            operator_duty=100,
        )
        summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts")
    finally:
        ctrl.stop()

    assert summary["ok"] is True
    assert summary["end_reason"] == "controller_lost"
    assert 1 <= summary["slots"] < 50
    assert summary["tx"] >= 1
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert (tmp_path / "artifacts" / "run-0001.csv").is_file()
    assert mute_times and last_ctrl_send_s

    # Gain -89.75 must be written within heartbeat_ms + one slot (+ small scheduling margin),
    # and NO TX may happen after the mute timestamp.
    mute_delay_s = mute_times[0] - last_ctrl_send_s[0]
    assert mute_delay_s <= (heartbeat_ms / 1000.0) + (slot_period_us / 1_000_000.0) + 0.04
    assert all(t_tx < mute_times[0] for t_tx in tx_times)
    assert ctrl.ends and ctrl.ends[0].end_reason == control.END_CONTROLLER_LOST


def test_closed_loop_start_at_unix_ms_and_stop_while_waiting(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    seen_first_slot_us: list[int] = []

    def on_hello(ctrl: RealUdpController, nonce: bytes, hello: control.Hello):
        seen_first_slot_us.append(hello.first_slot_unix_us)
        ctrl.send(control.encode_keepalive(key, nonce))

    # 1. Future start_at_unix_ms: HELLO advertises target, radio stays muted until target, start_error_us reported.
    target_ms = int((time.time() + 0.15) * 1000)
    gain_raise_wall: list[float] = []

    class WallPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                gain_raise_wall.append(time.time())

    ctrl = RealUdpController(key, on_hello=on_hello)
    ctrl.start()
    try:
        radio = WallPluto(fastlock=True)
        job = _cl_job(
            port=ctrl.port,
            key_b64=key_b64,
            max_slots=2,
            slot_period_us=5000,
            heartbeat_ms=500,
            default_action="idle",
            start_at_unix_ms=target_ms,
        )
        summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts")
    finally:
        ctrl.stop()

    assert summary["end_reason"] == "completed"
    assert seen_first_slot_us and seen_first_slot_us[0] == target_ms * 1000
    assert gain_raise_wall and gain_raise_wall[0] >= (target_ms / 1000.0) - 0.005
    assert summary["start_error_us"] is not None
    assert abs(summary["start_error_us"]) < 50_000.0

    # 2. Stop while waiting for future start_at_unix_ms keeps radio completely quiet.
    stop_flag = threading.Event()
    ctrl2 = RealUdpController(key, on_hello=on_hello)
    ctrl2.start()
    try:
        radio2 = FakePluto(fastlock=True)
        job2 = _cl_job(
            port=ctrl2.port,
            key_b64=key_b64,
            max_slots=2,
            slot_period_us=5000,
            heartbeat_ms=500,
            start_at_unix_ms=int((time.time() + 5.0) * 1000),
        )
        timer = threading.Timer(0.08, stop_flag.set)
        timer.start()
        try:
            with pytest.raises(worker._WorkerStopped):
                worker.run_plan(
                    job2,
                    radio=radio2,
                    artifacts_dir=tmp_path / "artifacts2",
                    stop_check=stop_flag.is_set,
                )
        finally:
            timer.cancel()
    finally:
        ctrl2.stop()

    assert radio2.tx_calls == []
    assert all(val == MIN_TX_GAIN_DB for name, val in radio2.events if name == "tx_gain")
    assert not list((tmp_path / "artifacts2").iterdir())


def test_closed_loop_runtime_end_to_end_ownership_and_peer_refusals(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    manifest_path = Path(pluto_fastslot.__file__).with_name("integration.json")
    manifest = Manifest.from_file(manifest_path)
    registry = Registry([manifest], enabled={"7": [manifest.integration_id]})

    def on_hello(ctrl: RealUdpController, nonce: bytes, _hello: control.Hello):
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE)))
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_IDLE)))

    ctrl = RealUdpController(key, on_hello=on_hello)
    ctrl.start()

    journal = Journal(tmp_path / "ownership")
    gate = Gate("adalm_pluto:serial:10447392da11", journal)
    work_dir = tmp_path / "work"
    (work_dir / "artifacts").mkdir(parents=True)
    radio = FakePluto(serial="10447392da11", fastlock=True)
    procs = ThreadedWorkerProcesses(radio)
    lifecycle_events: list[str] = []
    native = {"held": True}

    def release_native():
        lifecycle_events.append("release_native")
        native["held"] = False

    def restore_native():
        lifecycle_events.append("restore_native")
        native["held"] = True

    def park_native():
        lifecycle_events.append("park_native")

    binding = Binding(
        gate=gate,
        device_id="7",
        device_type="adalm_pluto",
        session_id="sess-cl",
        generation=1,
        work_dir=work_dir,
        authority=lambda: True,
        release_native=release_native,
        native_released=lambda: not native["held"],
        restore_native=restore_native,
        resources_released=lambda: all(r["returncode"] is not None for r in procs.snapshot()["processes"]),
        selector={"serial": "10447392da11", "uri": "ip:192.168.4.101"},
        device_limits=_cl_limits(),
        processes=procs,
        finalize=lambda: procs.stop(timeout=2.0),
        park_native=park_native,
    )

    cfg = {
        "sample_rate": 2_000_000,
        "slot_samples": 4096,
        "slot_period_us": 5000,
        "channels": [915_000_000],
        "tx_gain_db": -20.0,
        "rx_gain_db": 25.0,
        "max_slots": 2,
        "controller": {"host": "127.0.0.1", "port": ctrl.port, "key_b64": key_b64},
        "heartbeat_ms": 500,
        "default_action": "idle",
    }

    # 1. Runtime with NO peers configured refuses closed_loop with closed_loop_disabled.
    rt_disabled = Runtime(registry, capacity=2, workers=1, timeout=30.0, adapter_options={})
    try:
        op_bad = rt_disabled.start(binding, manifest.integration_id, CLOSED_LOOP_PROFILE, cfg, request_key="dis-1")["operation_id"]
        _wait_until(lambda: rt_disabled.drained(binding))
        st_bad = rt_disabled.status(binding, op_bad)
        assert st_bad["state"] == "ERROR"
        assert st_bad["error"] == "closed_loop_disabled"
        assert lifecycle_events == []  # failed before native release!
    finally:
        rt_disabled.shutdown()
        _wait_until(lambda: rt_disabled.drained(binding))
        rt_disabled.close()

    # 2. Runtime with non-matching peer CIDR refuses with closed_loop_peer_denied.
    rt_denied = Runtime(
        registry, capacity=2, workers=1, timeout=30.0,
        adapter_options={manifest.integration_id: {"closed_loop_peers": ["10.99.0.0/16"]}},
    )
    try:
        op_den = rt_denied.start(binding, manifest.integration_id, CLOSED_LOOP_PROFILE, cfg, request_key="den-1")["operation_id"]
        _wait_until(lambda: rt_denied.drained(binding))
        st_den = rt_denied.status(binding, op_den)
        assert st_den["state"] == "ERROR"
        assert st_den["error"] == "closed_loop_peer_denied"
        assert lifecycle_events == []
    finally:
        rt_denied.shutdown()
        _wait_until(lambda: rt_denied.drained(binding))
        rt_denied.close()

    # 3. Runtime with 127.0.0.0/8 runs closed_loop end-to-end, fetches CSV, stops cleanly & restores native.
    rt_ok = Runtime(
        registry, capacity=2, workers=2, timeout=30.0,
        adapter_options={manifest.integration_id: {"closed_loop_peers": ["127.0.0.0/8"]}},
    )
    try:
        op_id = rt_ok.start(binding, manifest.integration_id, CLOSED_LOOP_PROFILE, cfg, request_key="ok-1")["operation_id"]
        _wait_until(lambda: rt_ok.status(binding, op_id)["state"] == "RUNNING")
        act_id = rt_ok.call(binding, op_id, "run", {}, request_key="run-1")["action_id"]
        _wait_until(lambda: rt_ok.action_status(binding, op_id, act_id)["state"] == "SUCCEEDED")
        act = rt_ok.action_status(binding, op_id, act_id)
        assert act["result"]["ok"] is True
        assert act["result"]["end_reason"] == "completed"
        assert act["result"]["slots"] == 2
        assert act["result"]["artifacts"] == ["run-0001.csv"]

        chunk = rt_ok.fetch(binding, op_id, "run-0001.csv", 0)
        assert chunk["eof"] is True
        csv_text = base64.b64decode(chunk["data"]).decode("utf-8")
        assert csv_text.startswith("slot,start_us,action,reason,")

        rt_ok.stop(binding, op_id)
        _wait_until(lambda: rt_ok.drained(binding))
        assert rt_ok.status(binding, op_id)["released"] is True
        assert lifecycle_events == ["release_native", "restore_native"]
        assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    finally:
        ctrl.stop()
        rt_ok.shutdown()
        _wait_until(lambda: rt_ok.drained(binding))
        rt_ok.close()
        journal.close()


def test_closed_loop_rx_only_radio_and_all_exit_paths_quiet_gain_first(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    # 1. Receive-only radio (tx_enabled=False): TX decisions rejected as invalid_decision, gain stays -89.75.
    sent = [False]

    def on_hello_rx_only(ctrl: RealUdpController, nonce: bytes, _hello: control.Hello):
        if not sent[0]:
            sent[0] = True
            ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_TX, ch=0)))
            ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_LISTEN, ch=0)))

    ctrl_ro = RealUdpController(key, on_hello=on_hello_rx_only)
    ctrl_ro.start()
    try:
        radio_ro = FakePluto(fastlock=True)
        job_ro = _cl_job(
            port=ctrl_ro.port,
            key_b64=key_b64,
            max_slots=2,
            slot_period_us=5000,
            heartbeat_ms=500,
            limits_override={"tx_enabled": False},
        )
        res_ro = worker.run_plan(job_ro, radio=radio_ro, artifacts_dir=tmp_path / "ro")
    finally:
        ctrl_ro.stop()
    assert res_ro["end_reason"] == "completed"
    assert res_ro["tx"] == 0 and res_ro["invalid_decisions"] == 1 and res_ro["listen"] == 1
    assert radio_ro.tx_calls == []
    assert all(val == MIN_TX_GAIN_DB for name, val in radio_ro.events if name == "tx_gain")

    # 2. Abnormal exit paths (stop_check, parent_dead, TX error) write tx_gain -89.75 FIRST in teardown.
    for mode in ("stop_check", "parent_dead", "tx_error"):
        def on_hello_tx(ctrl: RealUdpController, nonce: bytes, _hello: control.Hello):
            for s in range(20):
                ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=s, act=control.ACT_TX, ch=0, payload=b"a")))

        ctrl_e = RealUdpController(key, on_hello=on_hello_tx)
        ctrl_e.start()
        try:
            stop_now = [False]
            ppid_now = [100]
            tx_mark = [0]

            def on_tx(_idx):
                tx_mark[0] = len(radio_e.events)
                if mode == "stop_check":
                    stop_now[0] = True
                elif mode == "parent_dead":
                    ppid_now[0] = 1

            radio_e = FakePluto(
                fastlock=True,
                fail_on_tx_call=1 if mode == "tx_error" else None,
                on_tx=on_tx,
            )
            job_e = _cl_job(
                port=ctrl_e.port,
                key_b64=key_b64,
                max_slots=20,
                slot_period_us=5000,
                heartbeat_ms=500,
                operator_duty=100,
            )
            expected_exc = (
                worker._WorkerStopped
                if mode == "stop_check"
                else (worker._WorkerTerminated if mode == "parent_dead" else OSError)
            )
            with pytest.raises(expected_exc):
                worker.run_plan(
                    job_e,
                    radio=radio_e,
                    artifacts_dir=tmp_path / f"err_{mode}",
                    stop_check=lambda: stop_now[0],
                    getppid=lambda: ppid_now[0],
                    parent_pid=100,
                )
            tail = radio_e.events[tx_mark[0] :]
            gain_idx = tail.index(("tx_gain", MIN_TX_GAIN_DB))
            tail_names = [ev[0] for ev in tail]
            assert gain_idx < tail_names.index("disable_dds")
            assert tail_names.index("disable_dds") < tail_names.index("tx_cyclic_buffer")
            assert tail_names.index("tx_cyclic_buffer") < tail_names.index("tx_destroy_buffer")
            assert radio_e.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
            assert not list((tmp_path / f"err_{mode}").iterdir())
        finally:
            ctrl_e.stop()
