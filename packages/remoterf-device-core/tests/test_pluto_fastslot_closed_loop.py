"""Closed-loop UDP sidecar tests with a real 127.0.0.1 controller thread (fake and real PHY)."""
from __future__ import annotations

import base64
import csv
from dataclasses import dataclass
import json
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
from remoterf_device_core.adapters.pluto_fastslot import control, phy, worker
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
    rx_samples: int | None = None,
    tx_offset_us: int | float | None = None,
    sps: int = 4,
    channels: list[int] | None = None,
    power_levels_db: list[float] | None = None,
    heartbeat_ms: int = 250,
    heartbeat_max_ms: int = 1000,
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
        "closed_loop_heartbeat_max_ms": heartbeat_max_ms,
    })
    raw_cfg = {
        "sample_rate": 2_000_000,
        "slot_samples": slot_samples,
        "slot_period_us": slot_period_us,
        "channels": [915_000_000, 920_000_000] if channels is None else channels,
        "tx_gain_db": -15.0,
        "rx_gain_db": 25.0,
        "sps": sps,
        "power_levels_db": [0.0, -6.0] if power_levels_db is None else power_levels_db,
        "max_slots": max_slots,
        "controller": {"host": host, "port": port, "key_b64": key_b64},
        "heartbeat_ms": heartbeat_ms,
        "default_action": default_action,
    }
    if rx_samples is not None:
        raw_cfg["rx_samples"] = rx_samples
    if tx_offset_us is not None:
        raw_cfg["tx_offset_us"] = tx_offset_us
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
        self._ctr = 0
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)

    def next_ctr(self) -> int:
        self._ctr += 1
        return self._ctr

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
        while True:
            try:
                data, addr = self.sock.recvfrom(1024)
            except socket.timeout:
                if self._stop.is_set():
                    break  # stop only once the socket is drained: the worker's END can still be queued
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
        # Send slot 0 twice so the later valid DECISION (higher counter) overwrites the earlier one.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=ctrl.next_ctr())))
        ctrl.send(
            control.encode_decision(
                key,
                nonce,
                control.Decision(
                    for_slot=0, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_BPSK, pwr_idx=0,
                    link_id=1, kind=2, seq=10, payload=b"slot0-pwr0", counter=ctrl.next_ctr(),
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
                    link_id=1, kind=2, seq=11, payload=b"slot1-pwr1", counter=ctrl.next_ctr(),
                ),
            )
        )
        # Slot 2: LISTEN on channel 0 -> demodulates rx_frame.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=2, act=control.ACT_LISTEN, ch=0, counter=ctrl.next_ctr())))
        # Slot 3: intentionally omitted -> missed_decision -> default_action ("listen").
        # Slot 4: invalid channel (ch=5 >= 2) -> idle / invalid_decision.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=4, act=control.ACT_TX, ch=5, counter=ctrl.next_ctr())))
        # Slot 5: invalid MCS (mcs=9) -> idle / invalid_decision.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=5, act=control.ACT_TX, ch=0, mcs=9, counter=ctrl.next_ctr())))
        # Slot 6: invalid pwr_idx (pwr_idx=3 >= 2) -> idle / invalid_decision.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=6, act=control.ACT_TX, ch=0, pwr_idx=3, counter=ctrl.next_ctr())))
        # Slot 7: explicit IDLE -> idle / ok.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=7, act=control.ACT_IDLE, counter=ctrl.next_ctr())))
        # Decision too far ahead (>1024 slots) -> dropped without error.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=2000, act=control.ACT_TX, ch=0, counter=ctrl.next_ctr())))
        # Inject untrusted/bad datagrams: bad HMAC, wrong nonce, oversized (>600 B), rogue source port.
        ctrl.send(b"RRFS" + b"\x01\x04" + nonce + b"\x00" * 24)
        ctrl.send(control.encode_keepalive(key, b"\x99" * 8, 999))
        ctrl.send(b"X" * 601)
        rogue_sock.sendto(control.encode_keepalive(key, nonce, 999), ctrl.worker_addr)

    def on_obs(ctrl: RealUdpController, nonce: bytes, obs: control.Obs):
        ctrl.send(control.encode_keepalive(key, nonce, ctrl.next_ctr()))

    ctrl = RealUdpController(key, on_hello=on_hello, on_obs=on_obs)
    ctrl.start()
    try:
        radio = FakePluto(
            fastlock=True,
            # Leading zero buffer is consumed by setup RX-buffer priming; next two are slots 2 and 3.
            rx_queue=[np.zeros(4096, dtype=np.complex128), rx_sig, np.zeros(4096, dtype=np.complex128)],
        )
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

    # Verify TX waveforms: first call is muted zero-buffer setup prime; next 2 are padded to 4096,
    # peak <= 16384 * 10^(p/20), and -6 dB is half of 0 dB.
    assert len(radio.tx_calls) == 3
    assert radio.tx_calls[0]["len"] == 4096 and radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB
    assert np.all(radio.tx_calls[0]["samples"] == 0)
    sched_tx = radio.tx_calls[1:]
    assert all(c["len"] == 4096 and c["tx_gain"] == -15.0 for c in sched_tx)
    peak0 = float(np.max(np.abs(sched_tx[0]["samples"])))
    peak1 = float(np.max(np.abs(sched_tx[1]["samples"])))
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
            "rx_us", "demod_us", "obs_sent_us", "call_us", "frame_at_us", "cfo_hz",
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
                    control.Decision(
                        for_slot=s, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM,
                        payload=b"ok", counter=ctrl.next_ctr(),
                    ),
                )
            )
        # Slot 4: BPSK 255-byte payload needs >2048 samples > slot_samples=512 -> invalid_decision!
        ctrl.send(
            control.encode_decision(
                key, nonce,
                control.Decision(
                    for_slot=4, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_BPSK,
                    payload=b"x" * 255, counter=ctrl.next_ctr(),
                ),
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
            slot_period_us=20_000,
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
    assert len(radio.tx_calls) == 3  # muted setup prime + 2 scheduled TX
    assert sum(c["tx_gain"] > MIN_TX_GAIN_DB for c in radio.tx_calls) == 2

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
    assert len(radio.tx_calls) == 1
    assert radio.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio.tx_calls[0]["samples"] == 0)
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
                        control.Decision(
                            for_slot=s, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_QPSK,
                            payload=b"go", counter=ctrl.next_ctr(),
                        ),
                    )
                )
            last_ctrl_send_s.append(time.monotonic())
            # Go completely silent after sending initial decisions!

    mute_times: list[float] = []
    tx_times: list[float] = []

    class TimedDeadmanPluto(FakePluto):
        def tx(self, samples):
            if self._tx_gain > MIN_TX_GAIN_DB:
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
        ctrl.send(control.encode_keepalive(key, nonce, ctrl.next_ctr()))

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

    assert len(radio2.tx_calls) == 1
    assert radio2.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio2.tx_calls[0]["samples"] == 0)
    assert all(val == MIN_TX_GAIN_DB for name, val in radio2.events if name == "tx_gain")
    assert not list((tmp_path / "artifacts2").iterdir())


def test_closed_loop_runtime_end_to_end_ownership_and_peer_refusals(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    manifest_path = Path(pluto_fastslot.__file__).with_name("integration.json")
    manifest = Manifest.from_file(manifest_path)
    registry = Registry([manifest], enabled={"7": [manifest.integration_id]})

    def on_hello(ctrl: RealUdpController, nonce: bytes, _hello: control.Hello):
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=ctrl.next_ctr())))
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_IDLE, counter=ctrl.next_ctr())))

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
        assert act["result"]["late_decisions"] == 0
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
            ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_TX, ch=0, counter=ctrl.next_ctr())))
            ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_LISTEN, ch=0, counter=ctrl.next_ctr())))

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
                ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=s, act=control.ACT_TX, ch=0, payload=b"a", counter=ctrl.next_ctr())))

        ctrl_e = RealUdpController(key, on_hello=on_hello_tx)
        ctrl_e.start()
        try:
            stop_now = [False]
            ppid_now = [100]
            tx_mark = [0]

            def on_tx(idx):
                if idx == 0:
                    return  # muted setup prime
                tx_mark[0] = len(radio_e.events)
                if mode == "stop_check":
                    stop_now[0] = True
                elif mode == "parent_dead":
                    ppid_now[0] = 1

            radio_e = FakePluto(
                fastlock=True,
                fail_on_tx_call=2 if mode == "tx_error" else None,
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


class ChannelLoopbackPluto(FakePluto):
    """FakePluto whose rx() loops back the last TX burst through a noisy, CFO-shifted, delayed channel."""

    def __init__(
        self,
        *,
        sps: int = 4,
        snr_occ_db: float = 24.0,
        seed: int = 20261212,
        cfo_range_hz: tuple[float, float] = (2500.0, 5500.0),
        scale_range: tuple[float, float] = (0.05, 0.12),
        **kwargs,
    ):
        super().__init__(**kwargs)
        self._sps = sps
        self._snr_occ_db = snr_occ_db
        self._rng = np.random.default_rng(seed)
        self._cfo_range_hz = cfo_range_hz
        self._scale_range = scale_range
        self._last_tx: np.ndarray | None = None
        self.channel_records: list[dict] = []

    def tx(self, samples):
        super().tx(samples)
        if self._tx_gain > MIN_TX_GAIN_DB:
            self._last_tx = np.asarray(samples, dtype=np.complex128).ravel().copy()

    def rx(self):
        n_rx = int(self._rx_buffer_size)
        if self._last_tx is None:
            noise = (self._rng.standard_normal(n_rx) + 1j * self._rng.standard_normal(n_rx)) * 2.0
            self.rx_calls.append({"len": n_rx})
            self.events.append(("rx", n_rx))
            return noise

        burst = self._last_tx
        nz_idx = np.flatnonzero(np.abs(burst) > 0.0)
        active_len = int(nz_idx[-1]) + 1 if nz_idx.size else burst.size
        active = burst[:active_len]

        max_delay = max(0, n_rx - active_len)
        delay = int(self._rng.integers(0, max_delay + 1)) if max_delay > 0 else 0
        scale = float(self._rng.uniform(*self._scale_range))
        sign = -1.0 if len(self.channel_records) % 2 else 1.0
        cfo_hz = sign * float(self._rng.uniform(*self._cfo_range_hz))
        phase = float(self._rng.uniform(0.0, 2.0 * math.pi))

        buf = np.zeros(n_rx, dtype=np.complex128)
        end = min(n_rx, delay + active_len)
        buf[delay:end] = active[: end - delay]

        t = np.arange(n_rx, dtype=np.float64) / float(self._sample_rate)
        rx_sig = buf * scale * np.exp(1j * (2.0 * math.pi * cfo_hz * t + phase))

        p_sig = float(np.mean(active.real * active.real + active.imag * active.imag)) if active.size else 1.0
        snr_lin = 10.0 ** (self._snr_occ_db / 10.0)
        sigma2 = p_sig * self._sps / ((1.0 + phy.RRC_BETA) * snr_lin)
        noise_std = scale * math.sqrt(sigma2 * 0.5)
        rx_sig += (self._rng.standard_normal(n_rx) + 1j * self._rng.standard_normal(n_rx)) * noise_std

        self.channel_records.append({
            "delay": delay,
            "active_len": active_len,
            "rx_len": n_rx,
            "scale": scale,
            "cfo_hz": cfo_hz,
        })
        self.rx_calls.append({"len": n_rx})
        self.events.append(("rx", n_rx))
        return rx_sig


def test_closed_loop_real_phy_end_to_end_all_mcs_with_channel_impairments(tmp_path):
    """End-to-end closed_loop test using the REAL phy.py over real 127.0.0.1 UDP for every MCS."""
    key, key_b64 = _key_pair()
    sps = 4
    slot_samples = 2048
    rx_samples = 4096
    tx_offset_us = 1000

    frames = [
        (phy.MCS_BPSK, 0, 11, 1, 1001, b"bpsk-real-phy-frame-\x00\xff-0123456789"),
        (phy.MCS_QPSK, 1, 22, 2, 2002, b"qpsk-real-phy-payload-" + bytes(range(32))),
        (phy.MCS_16QAM, 0, 33, 3, 65500, b"qam16-real-phy-" + bytes(range(96))),
    ]
    for mcs, _pwr, _lid, _kind, _seq, payload in frames:
        assert phy.frame_samples(len(payload), mcs, sps) <= slot_samples

    sent = [False]

    def on_hello(ctrl: RealUdpController, nonce: bytes, hello: control.Hello):
        if sent[0]:
            return
        sent[0] = True
        # For slot_samples=2048, sps=4: 16-QAM fits up to 195 bytes (frame_samples(195, 2, 4) == 2048).
        assert hello.max_payload == 195
        for idx, (mcs, pwr_idx, link_id, kind, seq, payload) in enumerate(frames):
            tx_slot = idx * 2
            rx_slot = idx * 2 + 1
            ch = idx % 2
            ctrl.send(
                control.encode_decision(
                    key,
                    nonce,
                    control.Decision(
                        for_slot=tx_slot,
                        act=control.ACT_TX,
                        ch=ch,
                        mcs=mcs,
                        pwr_idx=pwr_idx,
                        link_id=link_id,
                        kind=kind,
                        seq=seq,
                        payload=payload,
                        counter=ctrl.next_ctr(),
                    ),
                )
            )
            ctrl.send(
                control.encode_decision(
                    key,
                    nonce,
                    control.Decision(for_slot=rx_slot, act=control.ACT_LISTEN, ch=ch, counter=ctrl.next_ctr()),
                )
            )

    def on_obs(ctrl: RealUdpController, nonce: bytes, _obs: control.Obs):
        ctrl.send(control.encode_keepalive(key, nonce, ctrl.next_ctr()))

    ctrl = RealUdpController(key, on_hello=on_hello, on_obs=on_obs)
    ctrl.start()
    try:
        radio = ChannelLoopbackPluto(fastlock=True, sps=sps, snr_occ_db=24.0, seed=20261212)
        job = _cl_job(
            port=ctrl.port,
            key_b64=key_b64,
            max_slots=len(frames) * 2,
            slot_samples=slot_samples,
            rx_samples=rx_samples,
            tx_offset_us=tx_offset_us,
            slot_period_us=25_000,
            sps=sps,
            heartbeat_ms=500,
            operator_duty=100,
        )
        summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts")
    finally:
        ctrl.stop()

    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    assert summary["slots"] == len(frames) * 2
    assert summary["invalid_decisions"] == 0
    assert summary["decision_missed"] == 0
    assert summary["late_decisions"] == 0
    assert radio.rx_buffer_size == rx_samples
    assert all(c["len"] == slot_samples for c in radio.tx_calls)
    assert all(c["len"] == rx_samples for c in radio.rx_calls)

    obs_by_slot = {o.slot: o for o in ctrl.obs}
    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == len(frames) * 2
    late_skipped_tx = sum(
        1
        for idx in range(len(frames))
        if rows[idx * 2]["action"] == "idle" and rows[idx * 2]["reason"] == "late_skip"
    )
    assert summary["tx"] + late_skipped_tx == len(frames)
    assert summary["tx"] >= 1
    assert len(radio.tx_calls) == 1 + summary["tx"]
    assert len(radio.channel_records) == summary["rx_ok"]
    assert all(abs(r["cfo_hz"]) >= 2500.0 and r["delay"] > 0 for r in radio.channel_records)

    for idx, (mcs, _pwr, link_id, kind, seq, payload) in enumerate(frames):
        tx_row = rows[idx * 2]
        rx_row = rows[idx * 2 + 1]
        if tx_row["action"] == "tx" and rx_row["action"] == "listen":
            obs = obs_by_slot[idx * 2 + 1]
            assert obs.action == control.ACT_LISTEN
            assert obs.reason == control.REASON_OK
            assert obs.rx_ok is True
            assert obs.link_id == link_id
            assert obs.kind == kind
            assert obs.seq == seq
            assert obs.mcs == mcs
            assert obs.payload == payload
            assert math.isfinite(obs.snr_db) and obs.snr_db > 10.0

    assert ctrl.ends and ctrl.ends[0].end_reason == control.END_COMPLETED
    assert ctrl.ends[0].slots == len(frames) * 2
    assert ctrl.ends[0].late_decisions == 0


def test_closed_loop_real_phy_oversized_frame_refused_as_invalid_decision(tmp_path):
    """Real phy.py frame_samples boundary: frames that do not fit slot_samples are refused."""
    key, key_b64 = _key_pair()
    sps = 4
    slot_samples = 1024
    rx_samples = 2048

    # Exact boundaries for slot_samples=1024, sps=4:
    # BPSK max_fit=15 (1016 <= 1024, 16 -> 1048 > 1024)
    # QPSK max_fit=32 (1016 <= 1024, 33 -> 1032 > 1024)
    # 16QAM max_fit=67 (1024 == 1024, 68 -> 1032 > 1024)
    oversized = [
        (phy.MCS_BPSK, 16),
        (phy.MCS_QPSK, 33),
        (phy.MCS_16QAM, 68),
    ]
    for mcs, plen in oversized:
        assert phy.frame_samples(plen - 1, mcs, sps) <= slot_samples
        assert phy.frame_samples(plen, mcs, sps) > slot_samples

    exact_fit_payload = bytes(range(67))
    assert phy.frame_samples(len(exact_fit_payload), phy.MCS_16QAM, sps) == slot_samples

    sent = [False]

    def on_hello(ctrl: RealUdpController, nonce: bytes, hello: control.Hello):
        if sent[0]:
            return
        sent[0] = True
        assert hello.max_payload == 67
        # Slots 0..2: oversized for each MCS -> refused as invalid_decision.
        for s, (mcs, plen) in enumerate(oversized):
            ctrl.send(
                control.encode_decision(
                    key,
                    nonce,
                    control.Decision(
                        for_slot=s,
                        act=control.ACT_TX,
                        ch=0,
                        mcs=mcs,
                        pwr_idx=0,
                        link_id=9,
                        kind=1,
                        seq=s,
                        payload=b"Z" * plen,
                        counter=ctrl.next_ctr(),
                    ),
                )
            )
        # Slot 3: exact-fit 16-QAM (67 B == 1024 samples) -> accepted and transmitted.
        ctrl.send(
            control.encode_decision(
                key,
                nonce,
                control.Decision(
                    for_slot=3,
                    act=control.ACT_TX,
                    ch=0,
                    mcs=phy.MCS_16QAM,
                    pwr_idx=0,
                    link_id=9,
                    kind=4,
                    seq=99,
                    payload=exact_fit_payload,
                    counter=ctrl.next_ctr(),
                ),
            )
        )
        # Slot 4: LISTEN -> demodulates the exact-fit 16-QAM frame.
        ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=4, act=control.ACT_LISTEN, ch=0, counter=ctrl.next_ctr())))

    def on_obs(ctrl: RealUdpController, nonce: bytes, _obs: control.Obs):
        ctrl.send(control.encode_keepalive(key, nonce, ctrl.next_ctr()))

    ctrl = RealUdpController(key, on_hello=on_hello, on_obs=on_obs)
    ctrl.start()
    try:
        radio = ChannelLoopbackPluto(fastlock=True, sps=sps, snr_occ_db=25.0, seed=20261213)
        job = _cl_job(
            port=ctrl.port,
            key_b64=key_b64,
            max_slots=5,
            slot_samples=slot_samples,
            rx_samples=rx_samples,
            slot_period_us=25_000,
            sps=sps,
            heartbeat_ms=500,
            operator_duty=100,
        )
        summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts")
    finally:
        ctrl.stop()

    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    with (tmp_path / "artifacts" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 5
    late_skipped_invalid = sum(1 for r in rows[:3] if r["reason"] == "late_skip")
    late_skipped_tx = 1 if rows[3]["action"] == "idle" and rows[3]["reason"] == "late_skip" else 0
    assert summary["invalid_decisions"] + late_skipped_invalid == 3
    assert summary["tx"] + late_skipped_tx == 1
    assert len(radio.tx_calls) == 1 + summary["tx"]  # muted setup prime + scheduled TX
    assert sum(c["tx_gain"] > MIN_TX_GAIN_DB for c in radio.tx_calls) == summary["tx"]

    obs_by_slot = {o.slot: o for o in ctrl.obs}
    for s in range(3):
        assert rows[s]["action"] == "idle"
        assert rows[s]["reason"] in ("invalid_decision", "late_skip")
        if rows[s]["reason"] == "invalid_decision":
            assert obs_by_slot[s].action == control.ACT_IDLE
            assert obs_by_slot[s].reason == control.REASON_INVALID_DECISION
    if summary["tx"] == 1 and rows[4]["action"] == "listen":
        assert obs_by_slot[3].action == control.ACT_TX and obs_by_slot[3].reason == control.REASON_OK
        assert obs_by_slot[4].rx_ok is True
        assert obs_by_slot[4].link_id == 9 and obs_by_slot[4].kind == 4 and obs_by_slot[4].seq == 99
        assert obs_by_slot[4].payload == exact_fit_payload


def test_closed_loop_late_decisions_summary_end_and_1024_window(tmp_path):
    """Late decisions (already-started slots within last 1024 slots) counted in summary and END."""
    key, key_b64 = _key_pair()

    # 1. Real-clock run: slots 0 and 1 start without decisions (missed_decision), then late
    # valid decisions arrive for slots 0 and 1 -> counted in late_decisions (summary and END),
    # NOT bad_datagrams, and refresh heartbeat.
    hello_done = [False]
    late_sent = [0]

    def on_hello(ctrl: RealUdpController, nonce: bytes, _hello: control.Hello):
        if not hello_done[0]:
            hello_done[0] = True
            # Send decision only for slots 2..4; intentionally omit slots 0 and 1.
            for s in (2, 3, 4):
                ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=s, act=control.ACT_IDLE, counter=ctrl.next_ctr())))

    def on_obs(ctrl: RealUdpController, nonce: bytes, obs: control.Obs):
        if obs.slot == 0 and late_sent[0] == 0:
            late_sent[0] += 1
            # Slot 0 already started -> late decision #1 (also refreshes heartbeat).
            ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=ctrl.next_ctr())))
        elif obs.slot == 1 and late_sent[0] == 1:
            late_sent[0] += 1
            # Slots 0 and 1 both already started -> late decisions #2 and #3.
            ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=ctrl.next_ctr())))
            ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_IDLE, counter=ctrl.next_ctr())))
        else:
            ctrl.send(control.encode_keepalive(key, nonce, ctrl.next_ctr()))

    ctrl = RealUdpController(key, on_hello=on_hello, on_obs=on_obs)
    ctrl.start()
    try:
        radio = FakePluto(fastlock=True)
        job = _cl_job(
            port=ctrl.port,
            key_b64=key_b64,
            max_slots=5,
            slot_period_us=10_000,
            heartbeat_ms=400,
            default_action="idle",
        )
        summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "artifacts1")
    finally:
        ctrl.stop()

    assert summary["end_reason"] == "completed"
    assert summary["decision_missed"] == 2
    assert summary["late_decisions"] == 3
    assert summary["bad_datagrams"] == 0
    assert ctrl.ends and ctrl.ends[0].end_reason == control.END_COMPLETED
    assert ctrl.ends[0].slots == 5
    assert ctrl.ends[0].late_decisions == 3

    # 2. Exact 1024-slot lookback boundary using FakeClock: at min_slot=1025,
    # for_slot=1024 (1 late) and for_slot=1 (1024 late) count, while for_slot=0 (1025 late) does not.
    clock = FakeClock(step_s=1e-6)
    boundary_sent = threading.Event()
    hello_replied = [False]

    class StartFlagPluto(FakePluto):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.slot_loop_started = False

        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                self.slot_loop_started = True

    def on_hello_win(ctrl2: RealUdpController, nonce: bytes, _hello: control.Hello):
        if not hello_replied[0]:
            hello_replied[0] = True
            ctrl2.send(control.encode_keepalive(key, nonce, ctrl2.next_ctr()))

    def on_obs_win(ctrl2: RealUdpController, nonce: bytes, obs: control.Obs):
        if obs.slot == 1024 and not boundary_sent.is_set():
            ctrl2.send(control.encode_decision(key, nonce, control.Decision(for_slot=1024, act=control.ACT_IDLE, counter=ctrl2.next_ctr())))
            ctrl2.send(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_IDLE, counter=ctrl2.next_ctr())))
            ctrl2.send(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=ctrl2.next_ctr())))
            boundary_sent.set()

    ctrl2 = RealUdpController(key, on_hello=on_hello_win, on_obs=on_obs_win)
    try:
        ctrl2.sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 524288)
    except OSError:
        pass
    ctrl2.start()
    radio2 = StartFlagPluto(fastlock=True)
    slot_sleeps = [0]

    def synced_sleep(dt: float) -> None:
        if not radio2.slot_loop_started:
            time.sleep(0.002)
            return
        slot_sleeps[0] += 1
        if slot_sleeps[0] % 100 == 0:
            time.sleep(0.002)
        if slot_sleeps[0] == 1025:
            boundary_sent.wait(timeout=2.0)
            time.sleep(0.005)
        clock.sleep(dt)

    try:
        job2 = _cl_job(
            port=ctrl2.port,
            key_b64=key_b64,
            max_slots=1026,
            slot_samples=1024,
            slot_period_us=2500,
            heartbeat_ms=4000,
            heartbeat_max_ms=5000,
            default_action="idle",
        )
        summary2 = worker.run_plan(
            job2,
            radio=radio2,
            artifacts_dir=tmp_path / "artifacts2",
            clock=clock,
            sleep=synced_sleep,
        )
    finally:
        ctrl2.stop()

    assert summary2["end_reason"] == "completed"
    assert summary2["slots"] == 1026
    assert summary2["late_decisions"] == 2
    assert summary2["bad_datagrams"] == 0
    assert ctrl2.ends and ctrl2.ends[0].late_decisions == 2


def test_closed_loop_rx_samples_and_tx_offset_us_wait_stop_and_heartbeat(tmp_path):
    """Verify rx_samples LISTEN size, tx_offset_us TX delay, and stop/heartbeat checks during that wait."""
    key, key_b64 = _key_pair()

    # 1. Worker uses rx_samples for LISTEN capture and waits tx_offset_us into the slot before TX push.
    tx_push_times: list[float] = []
    gain_raise_time: list[float] = []

    class TimedOffsetPluto(FakePluto):
        def tx(self, samples):
            if self._tx_gain > MIN_TX_GAIN_DB:
                tx_push_times.append(time.monotonic())
            super().tx(samples)

        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB and not gain_raise_time:
                gain_raise_time.append(time.monotonic())

    sent1 = [False]

    def on_hello_1(ctrl: RealUdpController, nonce: bytes, _hello: control.Hello):
        if not sent1[0]:
            sent1[0] = True
            ctrl.send(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=0, act=control.ACT_TX, ch=0, mcs=phy.MCS_16QAM, payload=b"off", counter=ctrl.next_ctr()),
                )
            )
            ctrl.send(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_LISTEN, ch=0, counter=ctrl.next_ctr())))

    ctrl1 = RealUdpController(key, on_hello=on_hello_1)
    ctrl1.start()
    try:
        radio1 = TimedOffsetPluto(fastlock=True)
        job1 = _cl_job(
            port=ctrl1.port,
            key_b64=key_b64,
            max_slots=2,
            slot_samples=1024,
            rx_samples=3072,
            tx_offset_us=15_000,
            slot_period_us=25_000,
            heartbeat_ms=500,
            operator_duty=100,
        )
        summary1 = worker.run_plan(job1, radio=radio1, artifacts_dir=tmp_path / "off_ok")
    finally:
        ctrl1.stop()

    assert summary1["end_reason"] == "completed"
    assert summary1["tx"] == 1 and summary1["listen"] == 1
    assert radio1.rx_buffer_size == 3072
    assert len(radio1.rx_calls) == 2 and all(c["len"] == 3072 for c in radio1.rx_calls)  # setup prime + 1 LISTEN
    assert len(radio1.tx_calls) == 2 and all(c["len"] == 1024 for c in radio1.tx_calls)
    assert radio1.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio1.tx_calls[0]["samples"] == 0)
    assert gain_raise_time and tx_push_times
    assert (tx_push_times[0] - gain_raise_time[0]) >= 0.013

    # 2. Stop requested DURING a long tx_offset_us wait aborts promptly with zero TX and gain-first quiet.
    stop_flag = threading.Event()
    stop_set_time: list[float] = []
    sent2 = [False]
    stop_timer: list[threading.Timer] = []

    def _trigger_stop():
        stop_set_time.append(time.monotonic())
        stop_flag.set()

    class StopWaitPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB and not stop_timer:
                t = threading.Timer(0.03, _trigger_stop)
                stop_timer.append(t)
                t.start()

    def on_hello_2(ctrl: RealUdpController, nonce: bytes, _hello: control.Hello):
        if not sent2[0]:
            sent2[0] = True
            ctrl.send(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=0, act=control.ACT_TX, ch=0, mcs=phy.MCS_16QAM, payload=b"stop", counter=ctrl.next_ctr()),
                )
            )

    ctrl2 = RealUdpController(key, on_hello=on_hello_2)
    ctrl2.start()
    try:
        radio2 = StopWaitPluto(fastlock=True)
        job2 = _cl_job(
            port=ctrl2.port,
            key_b64=key_b64,
            max_slots=2,
            slot_samples=1024,
            rx_samples=2048,
            tx_offset_us=200_000,
            slot_period_us=300_000,
            heartbeat_ms=500,
            operator_duty=100,
        )
        try:
            with pytest.raises(worker._WorkerStopped):
                worker.run_plan(
                    job2,
                    radio=radio2,
                    artifacts_dir=tmp_path / "off_stop",
                    stop_check=stop_flag.is_set,
                )
            stop_done_s = time.monotonic()
        finally:
            for t in stop_timer:
                t.cancel()
    finally:
        ctrl2.stop()

    assert len(radio2.tx_calls) == 1
    assert radio2.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio2.tx_calls[0]["samples"] == 0)
    assert radio2.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert stop_set_time and (stop_done_s - stop_set_time[0]) < 0.12
    # Gain -89.75 was written before disable_dds during teardown.
    last_raise = max(i for i, ev in enumerate(radio2.events) if ev[0] == "tx_gain" and ev[1] > MIN_TX_GAIN_DB)
    tail_names = [ev[0] for ev in radio2.events[last_raise + 1 :]]
    assert ("tx_gain", MIN_TX_GAIN_DB) in radio2.events[last_raise + 1 :]
    assert radio2.events[last_raise + 1 :].index(("tx_gain", MIN_TX_GAIN_DB)) < tail_names.index("disable_dds")
    assert ctrl2.ends and ctrl2.ends[0].end_reason == control.END_STOPPED

    # 3. Heartbeat expiry DURING a long tx_offset_us wait mutes immediately and skips TX.
    sent3 = [False]
    last_ctrl_s: list[float] = []
    mute_during_wait_s: list[float] = []

    class WaitMutePluto(FakePluto):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._raised = False

        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                self._raised = True
            elif self._raised and float(value) == MIN_TX_GAIN_DB:
                mute_during_wait_s.append(time.monotonic())

    def on_hello_3(ctrl: RealUdpController, nonce: bytes, _hello: control.Hello):
        if not sent3[0]:
            sent3[0] = True
            ctrl.send(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=0, act=control.ACT_TX, ch=0, mcs=phy.MCS_16QAM, payload=b"hb", counter=ctrl.next_ctr()),
                )
            )
            last_ctrl_s.append(time.monotonic())
            # Go silent so heartbeat expires mid-tx_offset_us wait!

    ctrl3 = RealUdpController(key, on_hello=on_hello_3)
    ctrl3.start()
    try:
        radio3 = WaitMutePluto(fastlock=True)
        job3 = _cl_job(
            port=ctrl3.port,
            key_b64=key_b64,
            max_slots=2,
            slot_samples=1024,
            rx_samples=2048,
            tx_offset_us=200_000,
            slot_period_us=300_000,
            heartbeat_ms=60,
            operator_duty=100,
        )
        summary3 = worker.run_plan(job3, radio=radio3, artifacts_dir=tmp_path / "off_hb")
    finally:
        ctrl3.stop()

    assert summary3["end_reason"] == "controller_lost"
    assert summary3["tx"] == 0
    assert len(radio3.tx_calls) == 1
    assert radio3.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio3.tx_calls[0]["samples"] == 0)
    assert radio3.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert last_ctrl_s and mute_during_wait_s
    # Muted well before the 200 ms tx_offset_us would have elapsed!
    assert (mute_during_wait_s[0] - last_ctrl_s[0]) < 0.14
    assert ctrl3.obs and ctrl3.obs[0].action == control.ACT_IDLE
    assert ctrl3.obs[0].reason == control.REASON_HEARTBEAT_STALE
    assert ctrl3.ends and ctrl3.ends[0].end_reason == control.END_CONTROLLER_LOST


class _InMemoryUdpSocket:
    """In-memory non-blocking UDP socket stand-in so closed_loop regression tests run in sandboxes."""

    def __init__(self, key: bytes, peer_addr: tuple[str, int], *, on_hello=None, on_obs=None, on_send=None):
        self.key = key
        self.peer_addr = peer_addr
        self._on_hello = on_hello
        self._on_obs = on_obs
        self._on_send = on_send
        self.rx_queue: list[tuple[bytes, tuple[str, int]]] = []
        self.hellos: list[control.Hello] = []
        self.obs: list[control.Obs] = []
        self.ends: list[control.End] = []
        self.closed = False
        self._ctr = 0

    def next_ctr(self) -> int:
        self._ctr += 1
        return self._ctr

    def bind(self, _addr) -> None:
        pass

    def setblocking(self, _flag: bool) -> None:
        pass

    def inject(self, pkt: bytes, addr: tuple[str, int] | None = None) -> None:
        self.rx_queue.append((pkt, self.peer_addr if addr is None else addr))

    def sendto(self, pkt: bytes, addr) -> int:
        if self._on_send is not None:
            self._on_send(pkt, addr)
        decoded = control.decode_datagram(pkt, self.key)
        if decoded is not None:
            mtype, nonce, msg = decoded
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
        return len(pkt)

    def recvfrom(self, bufsize: int):
        if not self.rx_queue:
            raise BlockingIOError
        pkt, addr = self.rx_queue.pop(0)
        return pkt[:bufsize], addr

    def close(self) -> None:
        self.closed = True


def test_closed_loop_final_slot_playout_enforces_heartbeat_and_mutes_controller_lost(tmp_path, monkeypatch):
    """R3A-1 regression: final-slot playout wait keeps dead-man heartbeat active and mutes on staleness."""
    key, key_b64 = _key_pair()
    clock = FakeClock(step_s=0.0001)

    # 1. Controller sends TX decision for slot 0 (max_slots=1, period=200 ms, heartbeat=50 ms) then goes silent.
    # Worker MUST mute at ~50 ms and end controller_lost rather than holding TX gain for the full 200 ms.
    sent_once = [False]
    last_rx_s: list[float] = []
    mute_times: list[float] = []

    class FinalSlotPluto(FakePluto):
        def __init__(self, **kw):
            super().__init__(**kw)
            self._raised = False

        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                self._raised = True
            elif self._raised and float(value) == MIN_TX_GAIN_DB:
                mute_times.append(clock.now)

    def on_hello_silent(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent_once[0]:
            sent_once[0] = True
            sock.inject(
                control.encode_decision(
                    key,
                    nonce,
                    control.Decision(
                        for_slot=0, act=control.ACT_TX, ch=0, mcs=phy.MCS_16QAM,
                        payload=b"r3a1", counter=sock.next_ctr(),
                    ),
                )
            )
            last_rx_s.append(clock.now)

    sock_silent = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_silent)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock_silent)

    radio = FinalSlotPluto(fastlock=True)
    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=1,
        slot_samples=4096,
        slot_period_us=200_000,
        heartbeat_ms=50,
        operator_duty=100,
    )
    summary = worker.run_plan(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "r3a1_lost",
        clock=clock,
        sleep=clock.sleep,
    )
    assert summary["ok"] is True
    assert summary["end_reason"] == "controller_lost"
    assert summary["slots"] == 1
    assert summary["tx"] == 1
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert last_rx_s and mute_times
    assert (mute_times[0] - last_rx_s[0]) <= 0.065  # muted right after 50 ms, NOT 200 ms!
    assert summary["duration_s"] < 0.12
    assert sock_silent.ends and sock_silent.ends[0].end_reason == control.END_CONTROLLER_LOST

    # 2. Control case: keepalives during the 200 ms final playout wait let the run complete normally.
    clock2 = FakeClock(step_s=0.0001)
    sent_once2 = [False]
    nonce_box: list[bytes] = []

    def on_hello_alive(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent_once2[0]:
            sent_once2[0] = True
            nonce_box.append(nonce)
            sock.inject(
                control.encode_decision(
                    key,
                    nonce,
                    control.Decision(
                        for_slot=0, act=control.ACT_TX, ch=0, mcs=phy.MCS_16QAM,
                        payload=b"ok", counter=sock.next_ctr(),
                    ),
                )
            )

    sock_alive = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_alive)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock_alive)

    def keepalive_sleep(dt: float) -> None:
        clock2.sleep(dt)
        if nonce_box:
            sock_alive.inject(control.encode_keepalive(key, nonce_box[0], sock_alive.next_ctr()))

    radio2 = FakePluto(fastlock=True)
    summary2 = worker.run_plan(
        job,
        radio=radio2,
        artifacts_dir=tmp_path / "r3a1_ok",
        clock=clock2,
        sleep=keepalive_sleep,
    )
    assert summary2["ok"] is True
    assert summary2["end_reason"] == "completed"
    assert summary2["duration_s"] >= 0.195
    assert sock_alive.ends and sock_alive.ends[0].end_reason == control.END_COMPLETED


def test_closed_loop_obs_sent_before_csv_and_drain_right_before_decision_lookup(tmp_path, monkeypatch):
    """HW-1 regression: OBS fires before CSV/bookkeeping, CSV defers on overruns, lead-1 drain catches arrivals."""
    key, key_b64 = _key_pair()
    clock = FakeClock(step_s=0.00001)
    timeline: list[tuple[str, int]] = []

    # Wrap _AtomicCsvStream.writerow so we observe exact ordering relative to radio ops and OBS sends.
    orig_writerow = worker._AtomicCsvStream.writerow

    def spy_writerow(self, row):
        if row and type(row[0]) is int:
            timeline.append(("csv", int(row[0])))
        return orig_writerow(self, row)

    monkeypatch.setattr(worker._AtomicCsvStream, "writerow", spy_writerow)

    # Lead-1 controller: replies to HELLO with slot 0, and replies to OBS(s) with DECISION(s+1).
    hello_seen = [False]

    def on_hello(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not hello_seen[0]:
            hello_seen[0] = True
            sock.inject(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=0, act=control.ACT_TX, ch=0, mcs=phy.MCS_16QAM, payload=b"s0", counter=sock.next_ctr()),
                )
            )

    def on_obs(sock: _InMemoryUdpSocket, nonce: bytes, obs: control.Obs):
        timeline.append(("obs", obs.slot))
        next_s = obs.slot + 1
        if next_s < 4:
            act = control.ACT_LISTEN if next_s % 2 == 1 else control.ACT_TX
            sock.inject(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=next_s, act=act, ch=next_s % 2, mcs=phy.MCS_16QAM, payload=b"nx", counter=sock.next_ctr()),
                )
            )

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello, on_obs=on_obs)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

    # Make each TX/RX take 10.5 ms inside a 10 ms slot so every slot overruns:
    # CSV writing must be deferred off the critical path (NOT run between OBS(s) and slot s+1 radio op),
    # and lead-1 decisions injected on OBS(s) must still be picked up by the pre-lookup drain with 0 missed!
    slot_op_idx = [0]

    class OverrunPluto(FakePluto):
        def tx(self, samples):
            if self._tx_gain > MIN_TX_GAIN_DB:
                timeline.append(("radio", slot_op_idx[0]))
                slot_op_idx[0] += 1
                clock.sleep(0.0105)
            super().tx(samples)

        def rx(self):
            if self._tx_gain > MIN_TX_GAIN_DB:
                timeline.append(("radio", slot_op_idx[0]))
                slot_op_idx[0] += 1
                clock.sleep(0.0105)
            return super().rx()

    radio = OverrunPluto(fastlock=True)
    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=4,
        slot_samples=4096,
        slot_period_us=10_000,
        heartbeat_ms=500,
        operator_duty=100,
    )
    summary = worker.run_plan(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "hw1_art",
        clock=clock,
        sleep=clock.sleep,
    )
    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    assert summary["slots"] == 4
    assert summary["decision_missed"] == 0
    assert summary["late_decisions"] == 0
    assert summary["tx"] == 2 and summary["listen"] == 2

    # Every slot's OBS is sent strictly after its radio op and strictly before its CSV row is written.
    for s in range(4):
        assert timeline.index(("radio", s)) < timeline.index(("obs", s)) < timeline.index(("csv", s))
    # Because slots overran (no inter-slot slack), CSV formatting/writing was deferred off the
    # critical path until after the last slot's radio op rather than delaying slot s+1!
    assert timeline.index(("obs", 0)) < timeline.index(("radio", 1)) < timeline.index(("csv", 0))
    assert timeline.index(("obs", 1)) < timeline.index(("radio", 2)) < timeline.index(("csv", 1))
    assert timeline.index(("obs", 2)) < timeline.index(("radio", 3)) < timeline.index(("csv", 2))

    # Published CSV still contains all 4 rows cleanly.
    with (tmp_path / "hw1_art" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 4
    assert [r["action"] for r in rows] == ["tx", "listen", "tx", "listen"]
    assert all(r["reason"] == "ok" for r in rows)


def test_closed_loop_start_alignment_sub_500us_and_quiet_while_waiting(tmp_path, monkeypatch):
    """HW-3 regression on closed_loop: real wall-clock alignment < 500 us with radio quiet until target."""
    key, key_b64 = _key_pair()

    def on_hello(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        sock.inject(control.encode_keepalive(key, nonce, sock.next_ctr()))
        sock.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=sock.next_ctr())))

    errors_us: list[float] = []
    for idx in range(3):
        sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
        monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)
        target_ms = int((time.time() + 0.035) * 1000)
        gain_wall: list[float] = []

        class TimedGainPluto(FakePluto):
            @FakePluto.tx_hardwaregain_chan0.setter
            def tx_hardwaregain_chan0(self, value):
                FakePluto.tx_hardwaregain_chan0.fset(self, value)
                if float(value) > MIN_TX_GAIN_DB:
                    gain_wall.append(time.time())

        radio = TimedGainPluto(fastlock=True)
        job = _cl_job(
            port=9999,
            key_b64=key_b64,
            max_slots=1,
            slot_samples=4096,
            slot_period_us=10_000,
            heartbeat_ms=500,
            default_action="idle",
            start_at_unix_ms=target_ms,
        )
        summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / f"cl_hw3_{idx}")
        assert summary["ok"] is True
        assert summary["end_reason"] == "completed"
        assert gain_wall and gain_wall[0] >= (target_ms / 1000.0) - 0.0001
        assert summary["start_error_us"] is not None
        errors_us.append(abs(summary["start_error_us"]))

    assert float(np.median(errors_us)) < 500.0, f"closed_loop median start error {errors_us} >= 500 us"


def test_p1_closed_loop_per_direction_fastlock_recalls_and_tx_order(tmp_path, monkeypatch):
    """P1 regression (closed_loop): LISTEN recalls RX only, TX recalls TX only before tx()."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()
    clock = FakeClock(step_s=0.00005)
    channels = [910_000_000, 914_000_000, 918_000_000, 922_000_000]

    op_log: list[tuple[str, object]] = []
    cur_tx_profile = [None]

    class OrderedFastLockPluto(FakePluto):
        def __init__(self, **kw):
            super().__init__(**kw)
            rx_ch = self._ctrl.find_channel("altvoltage0", True)
            tx_ch = self._ctrl.find_channel("altvoltage1", True)
            orig_rx = rx_ch.attrs["fastlock_recall"]
            orig_tx = tx_ch.attrs["fastlock_recall"]

            class LoggingRecall:
                def __init__(self, orig, label, is_tx):
                    self._orig = orig
                    self._label = label
                    self._is_tx = is_tx

                @property
                def value(self):
                    return self._orig.value

                @value.setter
                def value(self, val):
                    self._orig.value = val
                    if self._is_tx:
                        cur_tx_profile[0] = str(val)
                    op_log.append((self._label, str(val)))

            rx_ch.attrs["fastlock_recall"] = LoggingRecall(orig_rx, "rx_recall", False)
            tx_ch.attrs["fastlock_recall"] = LoggingRecall(orig_tx, "tx_recall", True)

        def rx(self):
            op_log.append(("rx", None))
            return super().rx()

        def tx(self, samples):
            op_log.append(("tx", cur_tx_profile[0]))
            super().tx(samples)

    hello_done = [False]

    def on_hello(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if hello_done[0]:
            return
        hello_done[0] = True
        plan = [
            control.Decision(for_slot=0, act=control.ACT_LISTEN, ch=1, counter=sock.next_ctr()),
            control.Decision(for_slot=1, act=control.ACT_TX, ch=2, mcs=FakePhy.MCS_16QAM, payload=b"t1", counter=sock.next_ctr()),
            control.Decision(for_slot=2, act=control.ACT_LISTEN, ch=1, counter=sock.next_ctr()),
            control.Decision(for_slot=3, act=control.ACT_TX, ch=2, mcs=FakePhy.MCS_16QAM, payload=b"t3", counter=sock.next_ctr()),
            control.Decision(for_slot=4, act=control.ACT_LISTEN, ch=3, counter=sock.next_ctr()),
            control.Decision(for_slot=5, act=control.ACT_TX, ch=3, mcs=FakePhy.MCS_16QAM, payload=b"t5", counter=sock.next_ctr()),
            # Slot 6 intentionally omitted -> missed_decision -> default_action="listen" on current RX ch 3 (0 recalls)
        ]
        for dec in plan:
            sock.inject(control.encode_decision(key, nonce, dec))

    def on_obs(sock: _InMemoryUdpSocket, nonce: bytes, _obs: control.Obs):
        sock.inject(control.encode_keepalive(key, nonce, sock.next_ctr()))

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello, on_obs=on_obs)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

    radio = OrderedFastLockPluto(fastlock=True)
    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        channels=channels,
        max_slots=7,
        slot_period_us=10_000,
        heartbeat_ms=500,
        default_action="listen",
        operator_duty=100,
    )
    summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "p1_art", clock=clock, sleep=clock.sleep)

    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    assert summary["tx"] == 3 and summary["listen"] == 4 and summary["decision_missed"] == 1
    assert summary["retune_us_p50"] > 0.0

    # Init tunes both RX and TX to validated channel 0 and primes TX (muted) and RX buffers before raising TX gain.
    # Slot 0 (LISTEN ch 1): ONLY rx_recall("1") -> rx (TX stays on validated ch 0).
    # Slot 1 (TX ch 2): ONLY tx_recall("2") -> tx on "2" (RX stays on ch 1).
    # Slot 2 (LISTEN ch 1): RX already on 1 -> 0 recalls -> rx.
    # Slot 3 (TX ch 2): TX already on 2 -> 0 recalls -> tx on "2".
    # Slot 4 (LISTEN ch 3): ONLY rx_recall("3") -> rx.
    # Slot 5 (TX ch 3): ONLY tx_recall("3") -> tx on "3".
    # Slot 6 (missed -> default listen on current RX ch 3): 0 recalls -> rx.
    assert op_log == [
        ("rx_recall", "0"),
        ("tx_recall", "0"),
        ("tx", "0"),
        ("rx", None),
        ("rx_recall", "1"),
        ("rx", None),
        ("tx_recall", "2"),
        ("tx", "2"),
        ("rx", None),
        ("tx", "2"),
        ("rx_recall", "3"),
        ("rx", None),
        ("tx_recall", "3"),
        ("tx", "3"),
        ("rx", None),
    ]

    with (tmp_path / "p1_art" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [float(r["retune_us"]) > 0.0 for r in rows] == [True, True, False, False, True, True, False]
    assert rows[6]["reason"] == "missed_decision" and rows[6]["ch"] == "3"


def test_p2_closed_loop_gc_disabled_in_slot_loop_and_restored_on_all_exits(tmp_path, monkeypatch):
    """P2 regression (closed_loop): GC off in slot loop, restored on normal/error/stop/already-off exits."""
    import gc

    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()
    was_enabled = gc.isenabled()
    gc.enable()
    try:
        def _run_case(name: str, radio_cls, *, stop_check=None, fail_on_rx=None):
            clock = FakeClock(step_s=0.00005)
            hello_done = [False]

            def on_hello(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
                if not hello_done[0]:
                    hello_done[0] = True
                    sock.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_LISTEN, ch=0, counter=sock.next_ctr())))
                    sock.inject(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_TX, ch=0, payload=b"a", counter=sock.next_ctr())))

            sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
            monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)
            radio = radio_cls(fastlock=True, fail_on_rx_call=fail_on_rx)
            job = _cl_job(
                port=9999,
                key_b64=key_b64,
                max_slots=2,
                slot_period_us=10_000,
                heartbeat_ms=500,
                operator_duty=100,
            )
            return worker.run_plan(
                job,
                radio=radio,
                artifacts_dir=tmp_path / name,
                clock=clock,
                sleep=clock.sleep,
                stop_check=stop_check,
            )

        # 1. Normal completion: GC disabled inside slot loop, re-enabled after return.
        seen_normal: list[bool] = []

        class NormalGcPluto(FakePluto):
            def rx(self):
                if self._tx_gain > MIN_TX_GAIN_DB:
                    seen_normal.append(gc.isenabled())
                return super().rx()

            def tx(self, samples):
                if self._tx_gain > MIN_TX_GAIN_DB:
                    seen_normal.append(gc.isenabled())
                super().tx(samples)

        summary = _run_case("normal", NormalGcPluto)
        assert summary["end_reason"] == "completed"
        assert seen_normal == [False, False]
        assert gc.isenabled() is True

        # 2. Hardware error inside slot loop: GC disabled at fault, restored on exception exit.
        seen_err: list[bool] = []

        class ErrGcPluto(FakePluto):
            def rx(self):
                if self._tx_gain > MIN_TX_GAIN_DB:
                    seen_err.append(gc.isenabled())
                return super().rx()

        with pytest.raises(OSError, match="injected RX hardware fault"):
            _run_case("rx_err", ErrGcPluto, fail_on_rx=1)  # call 0 is setup RX prime; call 1 is slot 0
        assert seen_err == [False]
        assert gc.isenabled() is True

        # 3. Stop request mid-loop: GC restored on _WorkerStopped exit.
        stop_flag = [False]
        seen_stop: list[bool] = []

        class StopGcPluto(FakePluto):
            def rx(self):
                if self._tx_gain > MIN_TX_GAIN_DB:
                    seen_stop.append(gc.isenabled())
                    stop_flag[0] = True
                return super().rx()

        with pytest.raises(worker._WorkerStopped):
            _run_case("stop", StopGcPluto, stop_check=lambda: stop_flag[0])
        assert seen_stop == [False]
        assert gc.isenabled() is True

        # 4. Caller already had GC disabled: previous disabled state preserved after return.
        gc.disable()
        summary_off = _run_case("already_off", FakePluto)
        assert summary_off["end_reason"] == "completed"
        assert gc.isenabled() is False
    finally:
        if was_enabled:
            gc.enable()
        else:
            gc.disable()


def test_p3_closed_loop_csv_and_summary_timing_columns(tmp_path, monkeypatch):
    """P3 regression: closed_loop CSV adds rx_us/demod_us/obs_sent_us and summary adds p50/p99."""
    key, key_b64 = _key_pair()
    clock = FakeClock(step_s=0.00001)

    class TimedPhy(FakePhy):
        @classmethod
        def demodulate(cls, iq, sps: int, sample_rate: float):
            clock.sleep(0.0004)  # 400 us demod
            return super().demodulate(iq, sps, sample_rate)

    monkeypatch.setattr(worker, "_phy", lambda: TimedPhy)

    class TimedRxPluto(FakePluto):
        def rx(self):
            clock.sleep(0.0012)  # 1200 us capture
            return super().rx()

    hello_done = [False]

    def on_hello(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not hello_done[0]:
            hello_done[0] = True
            for dec in (
                control.Decision(for_slot=0, act=control.ACT_TX, ch=1, mcs=FakePhy.MCS_16QAM, payload=b"tx", counter=sock.next_ctr()),
                control.Decision(for_slot=1, act=control.ACT_LISTEN, ch=1, counter=sock.next_ctr()),
                control.Decision(for_slot=2, act=control.ACT_IDLE, counter=sock.next_ctr()),
                control.Decision(for_slot=3, act=control.ACT_LISTEN, ch=0, counter=sock.next_ctr()),
            ):
                sock.inject(control.encode_decision(key, nonce, dec))

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=4,
        slot_period_us=10_000,
        heartbeat_ms=500,
        operator_duty=100,
    )
    summary = worker.run_plan(
        job,
        radio=TimedRxPluto(fastlock=True),
        artifacts_dir=tmp_path / "p3_art",
        clock=clock,
        sleep=clock.sleep,
    )

    assert summary["ok"] is True
    for key_name in (
        "rx_us_p50", "rx_us_p99",
        "demod_us_p50", "demod_us_p99",
        "obs_sent_us_p50", "obs_sent_us_p99",
    ):
        assert key_name in summary
        assert isinstance(summary[key_name], float) and math.isfinite(summary[key_name]) and summary[key_name] >= 0.0
    assert 1150.0 <= summary["rx_us_p50"] <= summary["rx_us_p99"]
    assert 380.0 <= summary["demod_us_p50"] <= summary["demod_us_p99"]
    assert summary["obs_sent_us_p50"] <= summary["obs_sent_us_p99"]
    assert summary["obs_sent_us_p99"] >= 1600.0

    with (tmp_path / "p3_art" / "run-0001.csv").open(encoding="utf-8") as fh:
        reader = csv.DictReader(fh)
        assert reader.fieldnames == [
            "slot", "start_us", "action", "reason", "ch", "mcs", "pwr_idx",
            "payload_len", "energy_dbfs", "rx_ok", "snr_db", "decision_lead_us",
            "duty_in_window", "retune_us", "overrun",
            "rx_us", "demod_us", "obs_sent_us", "call_us", "frame_at_us", "cfo_hz",
        ]
        rows = list(reader)
    assert len(rows) == 4
    # TX (slot 0) and IDLE (slot 2): rx_us and demod_us empty; obs_sent_us present and >= retune_us.
    for idx in (0, 2):
        assert rows[idx]["rx_us"] == ""
        assert rows[idx]["demod_us"] == ""
        assert float(rows[idx]["obs_sent_us"]) >= float(rows[idx]["retune_us"])
    # LISTEN (slots 1, 3): rx_us ~ 1200 us, demod_us ~ 400 us, obs_sent_us >= retune + rx + demod.
    for idx in (1, 3):
        rx_v = float(rows[idx]["rx_us"])
        demod_v = float(rows[idx]["demod_us"])
        obs_v = float(rows[idx]["obs_sent_us"])
        ret_v = float(rows[idx]["retune_us"])
        assert rx_v >= 1150.0
        assert demod_v >= 380.0
        assert obs_v >= ret_v + rx_v + demod_v
        # The capture call sits after the slot start (and any retune).
        assert 0.0 <= float(rows[idx]["call_us"]) < obs_v
    assert float(rows[0]["call_us"]) >= 0.0  # TX: when tx() was called, relative to the slot start
    assert rows[2]["call_us"] == ""  # IDLE
    for idx in (0, 2):
        assert rows[idx]["frame_at_us"] == "" and rows[idx]["cfo_hz"] == ""

    # Zero-LISTEN run produces 0.0 for rx_us_p50/p99 and demod_us_p50/p99 without error.
    clock2 = FakeClock(step_s=0.00001)
    hello_done2 = [False]

    def on_hello_idle(s2: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not hello_done2[0]:
            hello_done2[0] = True
            s2.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=s2.next_ctr())))

    sock2 = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_idle)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock2)
    job2 = _cl_job(port=9999, key_b64=key_b64, max_slots=1, slot_period_us=10_000, heartbeat_ms=500)
    summary2 = worker.run_plan(
        job2, radio=FakePluto(fastlock=True), artifacts_dir=tmp_path / "p3_idle", clock=clock2, sleep=clock2.sleep
    )
    assert summary2["rx_us_p50"] == 0.0 and summary2["rx_us_p99"] == 0.0
    assert summary2["demod_us_p50"] == 0.0 and summary2["demod_us_p99"] == 0.0
    assert summary2["obs_sent_us_p50"] >= 0.0


def test_p4_listen_critical_path_no_redundant_copy_or_extra_drain(tmp_path, monkeypatch):
    """P4 regression: C-contiguous complex128 RX passes zero-copy to demodulate; no duplicate slot-start drain."""
    key, key_b64 = _key_pair()
    clock = FakeClock(step_s=0.00001)

    rx_bufs = [np.zeros(4096, dtype=np.complex128) for _ in range(3)]
    received_objs: list[object] = []

    class IdentityCheckPhy(FakePhy):
        @classmethod
        def demodulate(cls, iq, sps: int, sample_rate: float):
            received_objs.append(iq)
            return super().demodulate(iq, sps, sample_rate)

    monkeypatch.setattr(worker, "_phy", lambda: IdentityCheckPhy)

    empty_recv_per_slot: list[int] = []
    empty_recvs = [0]

    class CountingSocket(_InMemoryUdpSocket):
        def recvfrom(self, bufsize: int):
            if not self.rx_queue:
                empty_recvs[0] += 1
                raise BlockingIOError
            return super().recvfrom(bufsize)

    hello_done = [False]

    def on_hello(s: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not hello_done[0]:
            hello_done[0] = True
            for slot in range(3):
                s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=slot, act=control.ACT_LISTEN, ch=0, counter=s.next_ctr())))

    def on_obs(s: _InMemoryUdpSocket, nonce: bytes, _obs: control.Obs):
        empty_recv_per_slot.append(empty_recvs[0])
        empty_recvs[0] = 0
        s.inject(control.encode_keepalive(key, nonce, s.next_ctr()))

    sock = CountingSocket(key, ("127.0.0.1", 9999), on_hello=on_hello, on_obs=on_obs)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

    radio = FakePluto(
        fastlock=True,
        # Leading zero buffer is consumed by setup RX-buffer priming; slots 0..2 receive rx_bufs zero-copy.
        rx_queue=[np.zeros(4096, dtype=np.complex128), *rx_bufs],
    )
    job = _cl_job(port=9999, key_b64=key_b64, max_slots=3, slot_period_us=10_000, heartbeat_ms=500)
    summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "p4_art", clock=clock, sleep=clock.sleep)

    assert summary["ok"] is True
    assert summary["listen"] == 3
    # Zero-copy / no redundant view or conversion before demodulate for C-contiguous complex128 RX.
    assert len(received_objs) == 3
    for sent_buf, got_buf in zip(rx_bufs, received_objs):
        assert got_buf is sent_buf
    # rx_buffer_size written only once during setup, never inside the slot loop.
    assert sum(1 for name, _ in radio.events if name == "rx_buffer_size") == 1
    # On slots 1 and 2 (each with one inter-slot wait step), no duplicate slot-start drain after wait returns:
    # 1 empty recv before sleeping + 1 empty recv right after waking = 2 (would be 3 with duplicate drain).
    assert empty_recv_per_slot[1] <= 2 and empty_recv_per_slot[2] <= 2


class _TimestampingUdpSocket(_InMemoryUdpSocket):
    """In-memory UDP socket implementing setsockopt(SO_TIMESTAMPNS) and recvmsg cmsg timestamps."""

    def __init__(self, key: bytes, peer_addr: tuple[str, int], *, wall_clock, scm_type: int = 35, **kwargs):
        super().__init__(key, peer_addr, **kwargs)
        self._wall_clock = wall_clock
        self._scm_type = scm_type
        self.rx_ts_queue: list[tuple[bytes, tuple[str, int], float]] = []
        self.sockopts: list[tuple[int, int, int]] = []
        self.ts_enabled = False

    def setsockopt(self, level: int, optname: int, value: int) -> None:
        self.sockopts.append((level, optname, value))
        if level == socket.SOL_SOCKET and optname == self._scm_type and value:
            self.ts_enabled = True

    def inject(self, pkt: bytes, addr: tuple[str, int] | None = None, *, rx_wall_s: float | None = None) -> None:
        ts = float(self._wall_clock()) if rx_wall_s is None else float(rx_wall_s)
        self.rx_ts_queue.append((pkt, self.peer_addr if addr is None else addr, ts))

    def recvmsg(self, bufsize: int, ancbufsize: int = 0):
        if not self.rx_ts_queue:
            raise BlockingIOError
        pkt, addr, ts = self.rx_ts_queue.pop(0)
        ancdata = []
        if self.ts_enabled:
            sec = int(ts)
            nsec = int(round((ts - sec) * 1_000_000_000))
            if nsec >= 1_000_000_000:
                sec += 1
                nsec -= 1_000_000_000
            ancdata.append((socket.SOL_SOCKET, self._scm_type, struct.pack("@ll", sec, nsec)))
        flags = 0
        return pkt[:bufsize], ancdata, flags, addr


def test_h3_1_closed_loop_persistent_duty_cap_across_back_to_back_runs(tmp_path, monkeypatch):
    """H3-1 regression (closed_loop): back-to-back runs share persistent time-based duty cap."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()
    clock = FakeClock(step_s=0.00001)

    def make_sock(*_a, **_kw):
        sent = [False]

        def on_hello(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
            if not sent[0]:
                sent[0] = True
                for s in range(3):
                    sock.inject(
                        control.encode_decision(
                            key,
                            nonce,
                            control.Decision(
                                for_slot=s, act=control.ACT_TX, ch=0,
                                mcs=FakePhy.MCS_16QAM, payload=b"tx", counter=sock.next_ctr(),
                            ),
                        )
                    )

        return _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)

    monkeypatch.setattr(worker.socket, "socket", make_sock)

    startup = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=3,
        slot_period_us=10_000,
        heartbeat_ms=500,
        operator_duty=3,
    )
    worker.write_json_atomic(tmp_path / "worker.json", startup)
    for idx in (1, 2):
        stem = f"run-{idx:04d}"
        j = _cl_job(
            port=9999,
            key_b64=key_b64,
            max_slots=3,
            slot_period_us=10_000,
            heartbeat_ms=500,
            operator_duty=3,
        )
        j["job_id"] = stem
        j["artifact_name"] = f"{stem}.csv"
        worker.write_json_atomic(tmp_path / "jobs" / f"{stem}.json", j)

    phase = [0]

    def controlled_sleep(dt: float) -> None:
        clock.sleep(dt)
        if phase[0] == 0 and (tmp_path / "results" / "run-0002.json").exists():
            phase[0] = 1
            clock.sleep(1.1)  # > 100 * 10 ms = 1.0 s idle gap
            j3 = _cl_job(
                port=9999,
                key_b64=key_b64,
                max_slots=3,
                slot_period_us=10_000,
                heartbeat_ms=500,
                operator_duty=3,
            )
            j3["job_id"] = "run-0003"
            j3["artifact_name"] = "run-0003.csv"
            worker.write_json_atomic(tmp_path / "jobs" / "run-0003.json", j3)
        elif phase[0] == 1 and (tmp_path / "results" / "run-0003.json").exists():
            phase[0] = 2
            (tmp_path / "stop").write_text("stop\n", encoding="utf-8")

    radio = FakePluto(fastlock=True)
    rc = worker.run_worker_loop(
        tmp_path, radio=radio, poll_interval_s=0.002, clock=clock, sleep=controlled_sleep
    )
    assert rc == 0

    r1 = json.loads((tmp_path / "results" / "run-0001.json").read_text(encoding="utf-8"))
    r2 = json.loads((tmp_path / "results" / "run-0002.json").read_text(encoding="utf-8"))
    r3 = json.loads((tmp_path / "results" / "run-0003.json").read_text(encoding="utf-8"))
    assert r1["ok"] is True and r1["tx"] == 3 and r1["duty_blocked"] == 0
    assert r2["ok"] is True and r2["tx"] == 0 and r2["duty_blocked"] == 3
    assert r3["ok"] is True and r3["tx"] == 3 and r3["duty_blocked"] == 0
    assert len(radio.tx_calls) == 9  # 3 muted setup primes + 6 scheduled TX
    assert sum(c["tx_gain"] > MIN_TX_GAIN_DB for c in radio.tx_calls) == 6


def test_h3_2_replayed_datagram_cannot_refresh_heartbeat(tmp_path, monkeypatch):
    """H3-2 regression: replaying a captured valid KEEPALIVE/DECISION cannot hold off controller_lost."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()
    clock = FakeClock(step_s=0.00005)
    captured_ka: list[bytes] = []
    captured_dec: list[bytes] = []
    sent_hello = [False]

    def on_hello(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent_hello[0]:
            sent_hello[0] = True
            for s in range(25):
                pkt = control.encode_decision(
                    key,
                    nonce,
                    control.Decision(
                        for_slot=s, act=control.ACT_TX, ch=0,
                        mcs=FakePhy.MCS_16QAM, payload=b"tx", counter=sock.next_ctr(),
                    ),
                )
                if s == 0:
                    captured_dec.append(pkt)
                sock.inject(pkt)
            ka = control.encode_keepalive(key, nonce, sock.next_ctr())
            captured_ka.append(ka)
            sock.inject(ka)

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

    def replay_sleep(dt: float) -> None:
        clock.sleep(dt)
        # Attacker continuously replays the captured valid KEEPALIVE and DECISION.
        if captured_ka:
            sock.inject(captured_ka[0])
            sock.inject(captured_dec[0])

    radio = FakePluto(fastlock=True)
    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=25,
        slot_period_us=10_000,
        heartbeat_ms=50,
        operator_duty=100,
    )
    summary = worker.run_plan(
        job, radio=radio, artifacts_dir=tmp_path / "replay", clock=clock, sleep=replay_sleep
    )
    assert summary["ok"] is True
    assert summary["end_reason"] == "controller_lost"
    assert 1 <= summary["slots"] < 10
    assert summary["bad_datagrams"] >= 2
    assert radio.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert sock.ends and sock.ends[0].end_reason == control.END_CONTROLLER_LOST


def test_h3_2_reordered_older_decision_cannot_replace_newer_decision(tmp_path, monkeypatch):
    """H3-2 regression: out-of-order older DECISION cannot overwrite a newer one; higher counter can."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    # 1. Newer IDLE (counter=5) arrives BEFORE older TX (counter=4) for slot 1 -> TX must be dropped!
    clock1 = FakeClock(step_s=0.00005)
    sent1 = [False]

    def on_hello_reorder(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent1[0]:
            sent1[0] = True
            sock.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=1)))
            sock.inject(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_IDLE, counter=5)))
            sock.inject(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=1, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"old", counter=4),
                )
            )
            # Duplicate counter=5 also dropped.
            sock.inject(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=1, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"dup", counter=5),
                )
            )

    sock1 = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_reorder)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock1)
    radio1 = FakePluto(fastlock=True)
    job = _cl_job(port=9999, key_b64=key_b64, max_slots=2, slot_period_us=10_000, heartbeat_ms=500, operator_duty=100)
    res1 = worker.run_plan(job, radio=radio1, artifacts_dir=tmp_path / "reorder", clock=clock1, sleep=clock1.sleep)
    assert res1["end_reason"] == "completed"
    assert res1["tx"] == 0 and res1["idle"] == 2
    assert res1["bad_datagrams"] == 2
    assert len(radio1.tx_calls) == 1
    assert radio1.tx_calls[0]["tx_gain"] == MIN_TX_GAIN_DB and np.all(radio1.tx_calls[0]["samples"] == 0)

    # 2. Positive case: newer TX (counter=5) arriving after older IDLE (counter=4) replaces slot 1.
    clock2 = FakeClock(step_s=0.00005)
    sent2 = [False]

    def on_hello_replace(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent2[0]:
            sent2[0] = True
            sock.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=1)))
            sock.inject(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_IDLE, counter=4)))
            sock.inject(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=1, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"new", counter=5),
                )
            )

    sock2 = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_replace)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock2)
    radio2 = FakePluto(fastlock=True)
    res2 = worker.run_plan(job, radio=radio2, artifacts_dir=tmp_path / "replace", clock=clock2, sleep=clock2.sleep)
    assert res2["end_reason"] == "completed"
    assert res2["tx"] == 1 and res2["idle"] == 1 and res2["bad_datagrams"] == 0
    assert len(radio2.tx_calls) == 2  # muted setup prime + 1 scheduled TX
    assert sum(c["tx_gain"] > MIN_TX_GAIN_DB for c in radio2.tx_calls) == 1


def test_h3_2_stale_kernel_timestamp_datagram_dropped_and_cannot_refresh_heartbeat(tmp_path, monkeypatch):
    """H3-2 regression: SO_TIMESTAMPNS stale datagrams (> heartbeat_ms old on drain) are dropped."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    monkeypatch.setattr(worker.socket, "SO_TIMESTAMPNS", 35, raising=False)
    monkeypatch.setattr(worker.socket, "SCM_TIMESTAMPNS", 35, raising=False)
    key, key_b64 = _key_pair()
    base_wall = 1_750_000_000.0

    # 1. Stale queued KEEPALIVE (arrived at kernel 70 ms before drain > heartbeat_ms=60) is dropped
    # and cannot refresh heartbeat -> worker mutes and ends controller_lost before slot 1 TX!
    clock1 = FakeClock(step_s=0.00001)
    start1 = clock1.now
    wall1 = lambda: base_wall + (clock1.now - start1)
    nonce1: list[bytes] = []

    def on_hello_stale(sock: _TimestampingUdpSocket, nonce: bytes, _hello: control.Hello):
        if not nonce1:
            nonce1.append(nonce)
            sock.inject(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=0, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"s0", counter=1),
                )
            )
            sock.inject(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=1, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"s1", counter=2),
                )
            )

    sock1 = _TimestampingUdpSocket(key, ("127.0.0.1", 9999), wall_clock=wall1, scm_type=35, on_hello=on_hello_stale)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock1)

    def stall_and_queue_stale_ka(idx: int) -> None:
        if idx == 1:
            # Controller sent a keepalive 10 ms into the stall, then died; worker stalls 80 ms total.
            arrival_wall = wall1() + 0.010
            clock1.sleep(0.080)
            sock1.inject(control.encode_keepalive(key, nonce1[0], 3), rx_wall_s=arrival_wall)

    radio1 = FakePluto(fastlock=True, on_tx=stall_and_queue_stale_ka)
    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=3,
        slot_period_us=100_000,
        heartbeat_ms=60,
        operator_duty=100,
    )
    res1 = worker.run_plan(
        job, radio=radio1, artifacts_dir=tmp_path / "stale_ts",
        clock=clock1, wall_clock=wall1, sleep=clock1.sleep,
    )
    assert sock1.ts_enabled is True
    assert (socket.SOL_SOCKET, 35, 1) in sock1.sockopts
    assert res1["end_reason"] == "controller_lost"
    assert res1["tx"] == 1
    assert res1["bad_datagrams"] >= 1
    assert len(radio1.tx_calls) == 2  # muted setup prime + slot 0 TX; slot 1 NEVER transmitted!
    assert sum(c["tx_gain"] > MIN_TX_GAIN_DB for c in radio1.tx_calls) == 1

    # 2. Fresh queued KEEPALIVE (arrived 10 ms before drain <= 60 ms) IS accepted, refreshes heartbeat
    # anchored to kernel arrival time (now - 10 ms), so slot 1 runs and heartbeat expires ~50 ms later.
    clock2 = FakeClock(step_s=0.00001)
    start2 = clock2.now
    wall2 = lambda: base_wall + (clock2.now - start2)
    nonce2: list[bytes] = []

    def on_hello_fresh(sock: _TimestampingUdpSocket, nonce: bytes, _hello: control.Hello):
        if not nonce2:
            nonce2.append(nonce)
            for s in range(3):
                sock.inject(
                    control.encode_decision(
                        key, nonce,
                        control.Decision(
                            for_slot=s, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"ok", counter=s + 1
                        ),
                    )
                )

    sock2 = _TimestampingUdpSocket(key, ("127.0.0.1", 9999), wall_clock=wall2, scm_type=35, on_hello=on_hello_fresh)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock2)

    def stall_and_queue_fresh_ka(idx: int) -> None:
        if idx == 1:
            # Stall 80 ms, but keepalive arrived only 10 ms ago (fresh!).
            clock2.sleep(0.080)
            sock2.inject(control.encode_keepalive(key, nonce2[0], 10), rx_wall_s=wall2() - 0.010)

    radio2 = FakePluto(fastlock=True, on_tx=stall_and_queue_fresh_ka)
    res2 = worker.run_plan(
        job, radio=radio2, artifacts_dir=tmp_path / "fresh_ts",
        clock=clock2, wall_clock=wall2, sleep=clock2.sleep,
    )
    assert sock2.ts_enabled is True
    assert res2["tx"] == 2  # slot 0 AND slot 1 ran because keepalive was fresh!
    assert res2["bad_datagrams"] == 0
    assert res2["end_reason"] == "controller_lost"  # then expired before slot 2 (100 ms later)


def test_h3_3_closed_loop_stalled_loop_skips_late_slots_and_drops_skipped_decisions(tmp_path, monkeypatch):
    """H3-3 regression (closed_loop): stall >1 period skips to current slot, logs late_skip, drops skipped decisions."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()
    clock = FakeClock(step_s=0.00001)
    sent = [False]

    def on_hello(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent[0]:
            sent[0] = True
            for s in range(8):
                sock.inject(
                    control.encode_decision(
                        key,
                        nonce,
                        control.Decision(
                            for_slot=s,
                            act=control.ACT_TX,
                            ch=0,
                            mcs=FakePhy.MCS_16QAM,
                            seq=100 + s,
                            payload=f"slot-{s}".encode("ascii"),
                            counter=sock.next_ctr(),
                        ),
                    )
                )

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

    tx_seqs: list[int] = []

    def stall_first_tx(idx: int) -> None:
        if idx == 0:
            return  # muted setup prime
        frame, _ = FakePhy.demodulate(radio.tx_calls[idx]["samples"], 4, 2_000_000.0)
        assert frame is not None
        tx_seqs.append(frame.seq)
        if idx == 1:
            # Stall 35 ms in a 10 ms slot loop -> slots 1 and 2 are >1 full period late,
            # while slot 3 starts ~5.1 ms in (5.1 + 2.048 ms <= 8.5 ms 85% TX guard).
            clock.sleep(0.035)

    radio = FakePluto(fastlock=True, on_tx=stall_first_tx)
    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=8,
        slot_period_us=10_000,
        heartbeat_ms=500,
        operator_duty=100,
    )
    summary = worker.run_plan(
        job, radio=radio, artifacts_dir=tmp_path / "cl_skip", clock=clock, sleep=clock.sleep
    )
    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    assert summary["slots"] == 8
    assert summary["late_skipped"] == 2
    assert summary["tx"] == 6
    assert summary["idle"] == 2
    # Decisions for skipped slots 1 and 2 (seq 101, 102) were dropped; slots 0 and 3..7 transmitted.
    assert tx_seqs == [100, 103, 104, 105, 106, 107]

    with (tmp_path / "cl_skip" / "run-0001.csv").open(encoding="utf-8") as fh:
        raw_rows = list(csv.reader(fh))
    assert len(raw_rows) == 9
    expected_cols = len(raw_rows[0])
    assert expected_cols == 21
    assert all(len(r) == expected_cols for r in raw_rows[1:])

    with (tmp_path / "cl_skip" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 8
    assert [int(r["slot"]) for r in rows] == list(range(8))
    assert [r["action"] for r in rows] == ["tx", "idle", "idle", "tx", "tx", "tx", "tx", "tx"]
    assert [r["reason"] for r in rows] == ["ok", "late_skip", "late_skip", "ok", "ok", "ok", "ok", "ok"]
    for idx in (1, 2):
        assert rows[idx]["rx_us"] == ""
        assert rows[idx]["demod_us"] == ""
        assert rows[idx]["obs_sent_us"] == ""
    for idx in (0, 3, 4, 5, 6, 7):
        assert rows[idx]["rx_us"] == ""
        assert rows[idx]["demod_us"] == ""
        assert float(rows[idx]["obs_sent_us"]) >= 0.0


def test_h3_5_closed_loop_serial_mismatch_aborts_before_quiet_or_udp(tmp_path, monkeypatch):
    """H3-5 regression: closed_loop verifies hw_serial before opening UDP or entering quiet_radio scope."""
    key, key_b64 = _key_pair()
    quiet_calls: list[object] = []
    socket_calls: list[tuple] = []
    orig_quiet = worker.quiet_radio

    def spy_quiet(radio):
        quiet_calls.append(radio)
        return orig_quiet(radio)

    def fail_socket(*args, **kwargs):
        socket_calls.append((args, kwargs))
        raise AssertionError("UDP socket must not be created before serial verification")

    monkeypatch.setattr(worker, "quiet_radio", spy_quiet)
    monkeypatch.setattr(worker.socket, "socket", fail_socket)

    radio = FakePluto(serial="deadbeef0000", fastlock=True)
    job = _cl_job(port=9999, key_b64=key_b64, max_slots=4, slot_period_us=10_000)
    with pytest.raises(RuntimeError, match="hw_serial"):
        worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "h3_5")
    assert quiet_calls == []
    assert socket_calls == []
    assert radio.events == []
    assert radio.tx_calls == []
    assert radio.disable_dds_calls == 0
    assert not (tmp_path / "h3_5").exists() or not list((tmp_path / "h3_5").iterdir())


def test_new3_closed_loop_socket_failure_closes_owned_radio(tmp_path, monkeypatch):
    """NEW-3 regression: if the UDP socket cannot be created, the worker-owned radio is closed."""
    _key, key_b64 = _key_pair()
    radio = FakePluto(fastlock=True)
    closed: list[object] = []

    def no_socket(*_args, **_kwargs):
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(worker, "_connect_pluto", lambda _uri: radio)
    monkeypatch.setattr(worker, "_close_radio", closed.append)
    monkeypatch.setattr(worker.socket, "socket", no_socket)

    job = _cl_job(port=9999, key_b64=key_b64, max_slots=4, slot_period_us=10_000)
    with pytest.raises(OSError, match="Too many open files"):
        worker.run_plan(job, artifacts_dir=tmp_path / "new3")
    assert closed == [radio]
    assert radio.tx_calls == []

def test_new1_closed_loop_start_at_anchors_after_gain_raise_and_skips_redundant_rx_mute(tmp_path, monkeypatch):
    """NEW-1 regression (closed_loop): start_error_us & t_run_start follow gain write; RX-only skips redundant mute."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()
    base_wall = 1_750_000_000.0

    # 1. Slow 1.5 ms gain write: start_error_us includes the gain write, slot 0 does not falsely overrun.
    clock1 = FakeClock(step_s=0.00001)
    start1 = clock1.now
    wall1 = lambda: base_wall + (clock1.now - start1)
    target_ms1 = int((base_wall + 0.030) * 1000)
    sent1 = [False]

    def on_hello1(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent1[0]:
            sent1[0] = True
            sock.inject(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=0, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"ok", counter=1),
                )
            )
            sock.inject(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_IDLE, counter=2)))

    sock1 = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello1)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock1)

    class SlowGainClPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            if float(value) > MIN_TX_GAIN_DB:
                clock1.sleep(0.0015)
            FakePluto.tx_hardwaregain_chan0.fset(self, value)

    radio1 = SlowGainClPluto(fastlock=True)
    job1 = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=2,
        slot_samples=1024,
        slot_period_us=2500,
        heartbeat_ms=500,
        start_at_unix_ms=target_ms1,
        wall_clock=wall1,
    )
    res1 = worker.run_plan(
        job1, radio=radio1, artifacts_dir=tmp_path / "cl_new1_tx",
        clock=clock1, wall_clock=wall1, sleep=clock1.sleep,
    )
    assert res1["ok"] is True and res1["end_reason"] == "completed"
    assert res1["start_error_us"] is not None
    assert res1["start_error_us"] >= 1400.0
    assert res1["overruns"] == 0

    # 2. RX-only closed_loop (tx_enabled=False): no redundant MIN_TX_GAIN_DB write after start_at wait.
    clock2 = FakeClock(step_s=0.00001)
    start2 = clock2.now
    wall2 = lambda: base_wall + (clock2.now - start2)
    target_ms2 = int((base_wall + 0.025) * 1000)
    sent2 = [False]

    def on_hello2(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent2[0]:
            sent2[0] = True
            sock.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_LISTEN, ch=0, counter=1)))

    sock2 = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello2)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock2)

    radio2 = FakePluto(fastlock=True)
    events_at_target: list[int] = []

    def spy_sleep2(dt: float) -> None:
        clock2.sleep(dt)
        if wall2() >= target_ms2 / 1000.0 and not events_at_target:
            events_at_target.append(len(radio2.events))

    job2 = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=1,
        slot_samples=1024,
        slot_period_us=2500,
        heartbeat_ms=500,
        limits_override={"tx_enabled": False},
        start_at_unix_ms=target_ms2,
        wall_clock=wall2,
    )
    res2 = worker.run_plan(
        job2, radio=radio2, artifacts_dir=tmp_path / "cl_new1_rx",
        clock=clock2, wall_clock=wall2, sleep=spy_sleep2,
    )
    assert res2["ok"] is True and res2["end_reason"] == "completed"
    assert events_at_target
    slot_rx_idx = next(
        i for i, ev in enumerate(radio2.events) if i >= events_at_target[0] and ev[0] == "rx"
    )
    post_wait_before_rx = radio2.events[events_at_target[0] : slot_rx_idx]
    assert not any(ev[0] == "tx_gain" for ev in post_wait_before_rx), (
        f"unexpected redundant tx_gain write after start_at wait: {post_wait_before_rx}"
    )


def test_new2_final_wait_rechecks_heartbeat_and_stop_after_slow_csv_flush(tmp_path, monkeypatch):
    """NEW-2 regression: slow _flush_csv_rows crossing target_s still re-checks heartbeat and stop."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()
    orig_writerow = worker._AtomicCsvStream.writerow

    # 1. Slow CSV flush during final playout wait crosses BOTH target_s (40 ms) AND heartbeat_ms (50 ms)
    # -> must report controller_lost, NOT completed.
    clock1 = FakeClock(step_s=0.00001)
    sent1 = [False]

    def on_hello1(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent1[0]:
            sent1[0] = True
            sock.inject(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=0, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"n2", counter=1),
                )
            )

    sock1 = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello1)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock1)

    def slow_flush_hb(self, row):
        res = orig_writerow(self, row)
        if row and type(row[0]) is int:
            clock1.sleep(0.060)  # crosses 40 ms playout target AND 50 ms heartbeat
        return res

    monkeypatch.setattr(worker._AtomicCsvStream, "writerow", slow_flush_hb)
    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=1,
        slot_samples=4096,
        slot_period_us=40_000,
        heartbeat_ms=50,
        operator_duty=100,
    )
    res1 = worker.run_plan(
        job, radio=FakePluto(fastlock=True), artifacts_dir=tmp_path / "new2_hb",
        clock=clock1, sleep=clock1.sleep,
    )
    assert res1["ok"] is True
    assert res1["end_reason"] == "controller_lost"
    assert sock1.ends and sock1.ends[0].end_reason == control.END_CONTROLLER_LOST

    # 2. Stop triggered during slow CSV flush that crosses target_s (45 ms > 40 ms, < 50 ms heartbeat)
    # -> must raise _WorkerStopped instead of returning completed.
    clock2 = FakeClock(step_s=0.00001)
    sent2 = [False]
    stop_flag = [False]

    def on_hello2(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent2[0]:
            sent2[0] = True
            sock.inject(
                control.encode_decision(
                    key, nonce,
                    control.Decision(for_slot=0, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"n2", counter=1),
                )
            )

    sock2 = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello2)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock2)

    def slow_flush_stop(self, row):
        res = orig_writerow(self, row)
        if row and type(row[0]) is int:
            clock2.sleep(0.045)  # crosses 40 ms target, still inside 50 ms heartbeat
            stop_flag[0] = True
        return res

    monkeypatch.setattr(worker._AtomicCsvStream, "writerow", slow_flush_stop)
    radio2 = FakePluto(fastlock=True)
    with pytest.raises(worker._WorkerStopped):
        worker.run_plan(
            job,
            radio=radio2,
            artifacts_dir=tmp_path / "new2_stop",
            clock=clock2,
            sleep=clock2.sleep,
            stop_check=lambda: stop_flag[0],
        )
    assert radio2.tx_hardwaregain_chan0 == MIN_TX_GAIN_DB
    assert sock2.ends and sock2.ends[0].end_reason == control.END_STOPPED


def test_closed_loop_listen_reports_frame_position_and_cfo(tmp_path, monkeypatch):
    """A received frame's preamble position (relative to the scheduled slot start) and signed CFO
    land in the CSV (including on CRC failure), so operators can place tx_offset_us from data."""
    import csv as _csv

    from remoterf_device_core.adapters.pluto_fastslot import phy

    key = bytes(range(32))
    key_b64 = base64.b64encode(key).decode()
    lead = 3000
    sr = 2_000_000.0
    injected_cfo_hz = 5000.0
    frame = phy.Frame(link_id=1, kind=1, seq=7, mcs=phy.MCS_QPSK, payload=b"hello sidecar")
    iq = phy.modulate(frame, 4)
    iq_cfo = iq * np.exp(1j * 2.0 * np.pi * injected_cfo_hz * np.arange(iq.size) / sr)
    capture = np.zeros(8000, dtype=np.complex128)
    capture[lead: lead + iq.size] = 0.5 * iq_cfo / np.max(np.abs(iq_cfo))
    capture += 1e-3 * (np.random.default_rng(1).standard_normal(8000) + 1j * np.random.default_rng(2).standard_normal(8000))

    # Second capture with negative CFO (-3500 Hz) and corrupted payload tail (CRC fail, preamble intact).
    neg_cfo_hz = -3500.0
    iq_bad = iq.copy()
    iq_bad[-64:] *= -1.0
    iq_bad_cfo = iq_bad * np.exp(1j * 2.0 * np.pi * neg_cfo_hz * np.arange(iq_bad.size) / sr)
    capture_bad = np.zeros(8000, dtype=np.complex128)
    capture_bad[lead: lead + iq_bad.size] = 0.5 * iq_bad_cfo / np.max(np.abs(iq_bad_cfo))
    capture_bad += 1e-3 * (np.random.default_rng(3).standard_normal(8000) + 1j * np.random.default_rng(4).standard_normal(8000))

    sent = [False]

    def on_hello(s: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent[0]:
            sent[0] = True
            s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_LISTEN, ch=0, counter=s.next_ctr())))
            s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_LISTEN, ch=0, counter=s.next_ctr())))

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)
    clock = FakeClock(step_s=0.00001)
    job = _cl_job(port=9999, key_b64=key_b64, max_slots=2, slot_period_us=20_000, heartbeat_ms=500)
    summary = worker.run_plan(
        job,
        # Leading zero buffer is consumed by setup RX-buffer priming.
        radio=FakePluto(fastlock=True, rx_queue=[np.zeros(4096, dtype=np.complex128), capture, capture_bad]),
        artifacts_dir=tmp_path / "a",
        clock=clock,
        sleep=clock.sleep,
    )
    assert summary["ok"] is True
    with open(next((tmp_path / "a").glob("*.csv")), newline="") as fh:
        rows = list(_csv.DictReader(fh))
    assert len(rows) == 2

    row0 = rows[0]
    assert row0["rx_ok"] == "1"
    rx_call0 = float(row0["call_us"])
    assert abs(float(row0["frame_at_us"]) - (rx_call0 + lead * 1e6 / sr)) < 2 * 1e6 / sr
    assert float(row0["cfo_hz"]) == pytest.approx(injected_cfo_hz, abs=100.0)

    row1 = rows[1]
    assert row1["rx_ok"] == "0"
    rx_call1 = float(row1["call_us"])
    assert abs(float(row1["frame_at_us"]) - (rx_call1 + lead * 1e6 / sr)) < 2 * 1e6 / sr
    assert float(row1["cfo_hz"]) == pytest.approx(neg_cfo_hz, abs=100.0)


def test_f1_closed_loop_tx_buffer_prime_order_and_rx_only_no_tx(tmp_path, monkeypatch):
    """F1 (closed_loop): TX-capable runs push one muted zero buffer during setup; RX-only never calls tx()."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    # 1. TX-capable closed_loop run: muted zero prime happens after FastLock setup and before gain raise & TX.
    call_log: list[tuple] = []

    class OrderClPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            call_log.append(("tx_gain", float(value)))

        def tx(self, samples):
            call_log.append((
                "tx",
                len(samples),
                samples.dtype,
                bool(np.all(samples == 0)),
                self._tx_gain,
            ))
            super().tx(samples)

    sent = [False]

    def on_hello_tx(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent[0]:
            sent[0] = True
            sock.inject(
                control.encode_decision(
                    key,
                    nonce,
                    control.Decision(for_slot=0, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"ok", counter=1),
                )
            )

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_tx)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)
    clock = FakeClock(step_s=0.00001)
    radio = OrderClPluto(fastlock=True)
    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=1,
        slot_samples=1024,
        slot_period_us=10_000,
        heartbeat_ms=500,
        operator_duty=100,
    )
    res = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "f1_cl_tx", clock=clock, sleep=clock.sleep)
    assert res["ok"] is True and res["tx"] == 1
    assert len(radio.tx_calls) == 2

    prime_ev = ("tx", 1024, np.dtype(np.complex64), True, MIN_TX_GAIN_DB)
    gain_raise_ev = ("tx_gain", -15.0)
    sched_tx_ev = ("tx", 1024, np.dtype(np.complex64), False, -15.0)
    assert call_log.index(prime_ev) < call_log.index(gain_raise_ev) < call_log.index(sched_tx_ev)
    last_fl_lo_idx = max(i for i, ev in enumerate(radio.events) if ev[0] == "tx_lo")
    first_tx_idx = next(i for i, ev in enumerate(radio.events) if ev[0] == "tx")
    first_gain_raise_idx = radio.events.index(("tx_gain", -15.0))
    assert last_fl_lo_idx < first_tx_idx < first_gain_raise_idx

    # 2. Stop triggered during setup prime aborts before raising TX gain or sending HELLO.
    stop_flag = [False]
    sock_stop = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_tx)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock_stop)
    radio_stop = FakePluto(fastlock=True, on_tx=lambda _idx: stop_flag.__setitem__(0, True))
    with pytest.raises(worker._WorkerStopped):
        worker.run_plan(
            job,
            radio=radio_stop,
            artifacts_dir=tmp_path / "f1_cl_stop",
            clock=FakeClock(step_s=0.00001),
            sleep=lambda _: None,
            stop_check=lambda: stop_flag[0],
        )
    assert len(radio_stop.tx_calls) == 1
    assert sock_stop.hellos == []
    assert all(val == MIN_TX_GAIN_DB for name, val in radio_stop.events if name == "tx_gain")

    # 3. RX-only closed_loop (tx_enabled=False) makes NO tx() call.
    sent_rx = [False]

    def on_hello_rx(s: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent_rx[0]:
            sent_rx[0] = True
            s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_LISTEN, ch=0, counter=1)))

    sock_rx = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_rx)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock_rx)
    radio_rx = FakePluto(fastlock=True)
    job_rx = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=1,
        slot_samples=1024,
        slot_period_us=10_000,
        heartbeat_ms=500,
        limits_override={"tx_enabled": False},
    )
    res_rx = worker.run_plan(
        job_rx,
        radio=radio_rx,
        artifacts_dir=tmp_path / "f1_cl_rx",
        clock=FakeClock(step_s=0.00001),
        sleep=lambda _: None,
    )
    assert res_rx["ok"] is True and res_rx["listen"] == 1
    assert radio_rx.tx_calls == []


def test_r7_closed_loop_start_at_anchors_slot_grid_and_obs_timestamps_despite_slow_gain_write(tmp_path, monkeypatch):
    """R7(a): slow TX gain write must not shift the closed_loop slot grid or double-shift OBS slot_start_unix_us."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()
    base_wall = 1_750_000_000.0
    clock = FakeClock(step_s=0.00001)
    start_clock = clock.now
    wall = lambda: base_wall + (clock.now - start_clock)
    target_ms = int((base_wall + 0.15) * 1000)

    sent = [False]

    def on_hello(sock: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent[0]:
            sent[0] = True
            for s in range(3):
                sock.inject(
                    control.encode_decision(
                        key,
                        nonce,
                        control.Decision(
                            for_slot=s,
                            act=control.ACT_TX,
                            ch=0,
                            mcs=FakePhy.MCS_16QAM,
                            payload=b"ok",
                            counter=s + 1,
                        ),
                    )
                )

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

    tx_wall_times: list[float] = []

    class SlowGainGridClPluto(FakePluto):
        @FakePluto.tx_hardwaregain_chan0.setter
        def tx_hardwaregain_chan0(self, value):
            FakePluto.tx_hardwaregain_chan0.fset(self, value)
            if float(value) > MIN_TX_GAIN_DB:
                clock.now += 0.003  # 3 ms TX gain write

        def tx(self, samples):
            if self._tx_gain > MIN_TX_GAIN_DB:
                tx_wall_times.append(wall())
            super().tx(samples)

    radio = SlowGainGridClPluto(fastlock=True)
    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=3,
        slot_samples=1024,
        slot_period_us=10_000,
        heartbeat_ms=500,
        operator_duty=100,
        start_at_unix_ms=target_ms,
        wall_clock=wall,
    )
    summary = worker.run_plan(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "r7_cl_anchor",
        clock=clock,
        wall_clock=wall,
        sleep=clock.sleep,
    )
    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    assert summary["start_error_us"] >= 3000.0

    start_s = target_ms / 1000.0
    # Slots 1 and 2 transmit on the shared grid (+10 ms, +20 ms), NOT shifted by the 3 ms gain write.
    assert len(tx_wall_times) == 3
    assert [(t - start_s) * 1000.0 for t in tx_wall_times[1:]] == pytest.approx([10.0, 20.0], abs=0.2)

    # CSV start_us reflects real slot-0 lateness (~3000 us) and on-grid slots 1 and 2.
    with (tmp_path / "r7_cl_anchor" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 3
    assert float(rows[0]["start_us"]) >= 2900.0
    assert float(rows[1]["start_us"]) == pytest.approx(10_000.0, abs=200.0)
    assert float(rows[2]["start_us"]) == pytest.approx(20_000.0, abs=200.0)

    # OBS slot_start_unix_us is anchored to start_at_unix_ms (t_run_wall_s = start_s), not double-shifted.
    obs_by_slot = {o.slot: o for o in sock.obs}
    start_unix_us = target_ms * 1000
    assert obs_by_slot[0].slot_start_unix_us == pytest.approx(start_unix_us + summary["start_error_us"], abs=200)
    assert obs_by_slot[1].slot_start_unix_us == pytest.approx(start_unix_us + 10_000, abs=200)
    assert obs_by_slot[2].slot_start_unix_us == pytest.approx(start_unix_us + 20_000, abs=200)


def test_c2_closed_loop_tx_disabled_parks_at_park_tx_lo_and_skips_tx_setup(tmp_path, monkeypatch):
    """C2 (closed_loop): TX-disabled device at 1090 MHz parks tx_lo at park_tx_lo (915 MHz),
    never writes 1090 MHz to tx_lo, writes no tx_rf_bandwidth, stores no TX FastLock, no TX prime."""
    from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts

    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    class BwTrackClPluto(FakePluto):
        def __init__(self, **kw):
            super().__init__(**kw)
            self._rx_bw = 18_000_000
            self._tx_bw = 18_000_000
            self.cal_writes: list[tuple[str, int, int]] = []

        @FakePluto.sample_rate.setter
        def sample_rate(self, value):
            FakePluto.sample_rate.fset(self, value)
            self.cal_writes.append(("sample_rate", value, self._tx_lo))

        @property
        def rx_rf_bandwidth(self):
            return self._rx_bw

        @rx_rf_bandwidth.setter
        def rx_rf_bandwidth(self, value):
            assert type(value) is int
            self._rx_bw = value
            self.cal_writes.append(("rx_rf_bandwidth", value, self._tx_lo))

        @property
        def tx_rf_bandwidth(self):
            return self._tx_bw

        @tx_rf_bandwidth.setter
        def tx_rf_bandwidth(self, value):
            assert type(value) is int
            self._tx_bw = value
            self.cal_writes.append(("tx_rf_bandwidth", value, self._tx_lo))

    sent = [False]

    def on_hello(s: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent[0]:
            sent[0] = True
            s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_LISTEN, ch=0, counter=1)))
            s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=1, act=control.ACT_TX, ch=0, mcs=FakePhy.MCS_16QAM, payload=b"no", counter=2)))

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

    rx_lockouts = parse_lockouts({"tx_enabled": False, "rx_allow": [[1_089_000_000, 1_091_000_000]]})
    ser_limits = serialize_device_limits(rx_lockouts)
    opts = serialize_adapter_options({"closed_loop_peers": ["127.0.0.0/8"]})
    cfg = validate_configuration(
        CLOSED_LOOP_PROFILE,
        {
            "sample_rate": 2_000_000,
            "slot_samples": 1024,
            "slot_period_us": 10_000,
            "channels": [1_090_000_000],
            "tx_gain_db": MIN_TX_GAIN_DB,
            "rx_gain_db": 25.0,
            "sps": 4,
            "power_levels_db": [0.0],
            "max_slots": 2,
            "controller": {"host": "127.0.0.1", "port": 9999, "key_b64": key_b64},
            "heartbeat_ms": 500,
            "default_action": "listen",
        },
        device_limits=ser_limits,
        adapter_options=opts,
    )
    job = {
        "mode": "run",
        "job_id": "run-0001",
        "selector": {"serial": "10447392da11", "uri": "ip:192.168.4.101"},
        "device_limits": ser_limits,
        "adapter_options": opts,
        "profile": CLOSED_LOOP_PROFILE,
        "configuration": cfg,
        "action_timeout_s": 30.0,
        "artifact_name": "run-0001.csv",
    }
    radio = BwTrackClPluto(fastlock=True)
    radio._sample_rate = 30_720_000
    radio._tx_lo = 2_450_000_000
    clock = FakeClock(step_s=0.00001)
    summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "c2_cl", clock=clock, sleep=clock.sleep)
    assert summary["ok"] is True
    assert summary["listen"] == 1
    assert summary["invalid_decisions"] == 1
    assert radio.cal_writes == [
        ("sample_rate", 2_000_000, 915_000_000),
        ("rx_rf_bandwidth", 2_000_000, 915_000_000),
    ]
    assert not any(lo == 1_090_000_000 for kind, lo in radio.lo_writes if kind == "tx")
    assert radio._tx_bw == 18_000_000
    assert not any(op.startswith("tx_") for op, _ in radio.fastlock_ops)
    assert radio.tx_calls == []


def test_c4_closed_loop_late_start_at_accepts_current_grid_decisions(tmp_path, monkeypatch):
    """C4: when setup finishes >MAX_DECISION_LEAD_SLOTS (~1500 slots) past start_at_unix_ms,
    pre-slot socket drains use the current grid slot floor so DECISION(for_slot=1505) is accepted."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()
    base_wall = 1_750_000_000.0
    clock = FakeClock(step_s=0.00001)
    start_clock = clock.now
    wall = lambda: base_wall + (clock.now - start_clock)
    target_ms = int((base_wall + 0.5) * 1000)

    class SlowCalClPluto(FakePluto):
        @FakePluto.sample_rate.setter
        def sample_rate(self, value):
            FakePluto.sample_rate.fset(self, value)
            clock.now += 2.0  # setup finishes ~1.5 s (1500 slots at 1 ms) past start_at_unix_ms

    sent = [False]

    def on_hello(s: _InMemoryUdpSocket, nonce: bytes, hello: control.Hello):
        if not sent[0]:
            sent[0] = True
            now_us = int(wall() * 1_000_000)
            cur_slot = (now_us - hello.first_slot_unix_us) // hello.slot_period_us
            assert cur_slot >= 1495
            s.inject(
                control.encode_decision(
                    key,
                    nonce,
                    control.Decision(for_slot=1505, act=control.ACT_IDLE, counter=s.next_ctr()),
                )
            )
            s.inject(
                control.encode_decision(
                    key,
                    nonce,
                    control.Decision(
                        for_slot=1506,
                        act=control.ACT_TX,
                        ch=0,
                        mcs=FakePhy.MCS_16QAM,
                        payload=b"ok",
                        counter=s.next_ctr(),
                    ),
                )
            )

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=1510,
        slot_samples=512,
        rx_samples=512,
        sps=4,
        slot_period_us=1000,
        heartbeat_ms=500,
        start_at_unix_ms=target_ms,
        wall_clock=wall,
        default_action="listen",
    )
    radio = SlowCalClPluto(fastlock=True)
    radio._sample_rate = 30_720_000
    summary = worker.run_plan(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "c4_late",
        clock=clock,
        wall_clock=wall,
        sleep=clock.sleep,
    )
    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    assert summary["late_skipped"] >= 1499
    assert summary["tx"] == 1
    with (tmp_path / "c4_late" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = {int(r["slot"]): r for r in csv.DictReader(fh)}
    assert rows[1505]["action"] == "idle"
    assert rows[1505]["reason"] == "ok"
    assert rows[1506]["action"] == "tx"
    assert rows[1506]["reason"] == "ok"


def test_f2_closed_loop_rx_buffer_prime_before_handshake_and_slot0(tmp_path, monkeypatch):
    """F2 (closed_loop): setup always primes the RX buffer after TX prime and before HELLO / slot 0."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    # 1. TX-capable run with start_at_unix_ms and rx_samples != slot_samples: priming rx() uses rx_samples,
    # runs after muted TX prime while TX is still muted, and precedes HELLO, start_at wait, gain raise, and slot 0.
    base_wall = 1_750_000_000.0
    clock = FakeClock(step_s=0.00001)
    start_clock = clock.now
    wall = lambda: base_wall + (clock.now - start_clock)
    target_ms = int((base_wall + 0.040) * 1000)
    target_s = target_ms / 1000.0

    timeline: list[tuple[str, float]] = []
    rx_tx_gains: list[float] = []

    class OrderRxClPluto(FakePluto):
        def tx(self, samples):
            timeline.append(("tx", wall()))
            super().tx(samples)

        def rx(self):
            timeline.append(("rx", wall()))
            rx_tx_gains.append(self._tx_gain)
            return super().rx()

    sent = [False]

    def on_hello(s: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        timeline.append(("hello", wall()))
        if not sent[0]:
            sent[0] = True
            s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_LISTEN, ch=0, counter=1)))

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)
    radio = OrderRxClPluto(fastlock=True)
    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=1,
        slot_samples=1024,
        rx_samples=2048,
        slot_period_us=10_000,
        heartbeat_ms=500,
        start_at_unix_ms=target_ms,
        wall_clock=wall,
    )
    res = worker.run_plan(
        job,
        radio=radio,
        artifacts_dir=tmp_path / "f2_cl_listen",
        clock=clock,
        wall_clock=wall,
        sleep=clock.sleep,
    )
    assert res["ok"] is True and res["listen"] == 1
    assert len(radio.rx_calls) == 2  # 1 setup prime + 1 scheduled LISTEN
    assert all(c["len"] == 2048 for c in radio.rx_calls)
    assert rx_tx_gains == [MIN_TX_GAIN_DB, -15.0]
    assert [kind for kind, _ in timeline] == ["tx", "rx", "hello", "rx"]
    assert timeline[1][1] < target_s <= timeline[3][1]
    kbuf_idx = radio.events.index(("kernel_buffers", 1))
    first_tx_idx = next(i for i, ev in enumerate(radio.events) if ev[0] == "tx")
    rx_indices = [i for i, ev in enumerate(radio.events) if ev[0] == "rx"]
    gain_raise_idx = radio.events.index(("tx_gain", -15.0))
    assert kbuf_idx < first_tx_idx < rx_indices[0] < gain_raise_idx < rx_indices[1]

    # 2. Idle-only closed_loop run still performs the one setup priming rx() (decisions arrive dynamically).
    sent_idle = [False]

    def on_hello_idle(s: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent_idle[0]:
            sent_idle[0] = True
            s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=1)))

    sock_idle = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_idle)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock_idle)
    radio_idle = FakePluto(fastlock=True)
    job_idle = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=1,
        slot_samples=1024,
        rx_samples=2048,
        slot_period_us=10_000,
        heartbeat_ms=500,
    )
    res_idle = worker.run_plan(
        job_idle,
        radio=radio_idle,
        artifacts_dir=tmp_path / "f2_cl_idle",
        clock=FakeClock(step_s=0.00001),
        sleep=lambda _: None,
    )
    assert res_idle["ok"] is True and res_idle["listen"] == 0 and res_idle["idle"] == 1
    assert len(radio_idle.rx_calls) == 1 and radio_idle.rx_calls[0]["len"] == 2048

    # 3. RX-only closed_loop (tx_enabled=False) still primes RX before HELLO/slot 0 without any TX call.
    rx_only_timeline: list[str] = []

    class RxOnlyClPluto(FakePluto):
        def rx(self):
            rx_only_timeline.append("rx")
            return super().rx()

    sent_ro = [False]

    def on_hello_ro(s: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        rx_only_timeline.append("hello")
        if not sent_ro[0]:
            sent_ro[0] = True
            s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_LISTEN, ch=0, counter=1)))

    sock_ro = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_ro)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock_ro)
    radio_ro = RxOnlyClPluto(fastlock=True)
    job_ro = _cl_job(
        port=9999,
        key_b64=key_b64,
        max_slots=1,
        slot_samples=1024,
        rx_samples=2048,
        slot_period_us=10_000,
        heartbeat_ms=500,
        limits_override={"tx_enabled": False},
    )
    res_ro = worker.run_plan(
        job_ro,
        radio=radio_ro,
        artifacts_dir=tmp_path / "f2_cl_ro",
        clock=FakeClock(step_s=0.00001),
        sleep=lambda _: None,
    )
    assert res_ro["ok"] is True and res_ro["listen"] == 1
    assert radio_ro.tx_calls == []
    assert len(radio_ro.rx_calls) == 2
    assert rx_only_timeline == ["rx", "hello", "rx"]

    # 4. Stop triggered during setup RX prime aborts before HELLO or raising TX gain.
    stop_flag = [False]
    sock_stop = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello_idle)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock_stop)
    radio_stop = FakePluto(fastlock=True, on_rx=lambda _idx: stop_flag.__setitem__(0, True))
    with pytest.raises(worker._WorkerStopped):
        worker.run_plan(
            job_idle,
            radio=radio_stop,
            artifacts_dir=tmp_path / "f2_cl_stop",
            clock=FakeClock(step_s=0.00001),
            sleep=lambda _: None,
            stop_check=lambda: stop_flag[0],
        )
    assert len(radio_stop.rx_calls) == 1
    assert sock_stop.hellos == []
    assert all(val == MIN_TX_GAIN_DB for name, val in radio_stop.events if name == "tx_gain")


def test_n1_closed_loop_non_default_park_tx_lo_plumbed_to_setup(tmp_path, monkeypatch):
    """N1 (closed_loop): non-default limits.park_tx_lo (mid-TX-range or explicit) is plumbed
    into _setup_radio_and_fastlock and holds tx_lo across every sample_rate/rf_bandwidth write."""
    from remoterf_device_core.drivers.adalm_pluto.lockout_keys import parse_lockouts

    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    class BwTrackClPluto(FakePluto):
        def __init__(self, **kw):
            super().__init__(**kw)
            self._rx_bw = 18_000_000
            self._tx_bw = 18_000_000
            self.cal_writes: list[tuple[str, int, int]] = []

        @FakePluto.sample_rate.setter
        def sample_rate(self, value):
            FakePluto.sample_rate.fset(self, value)
            self.cal_writes.append(("sample_rate", value, self._tx_lo))

        @property
        def rx_rf_bandwidth(self):
            return self._rx_bw

        @rx_rf_bandwidth.setter
        def rx_rf_bandwidth(self, value):
            assert type(value) is int
            self._rx_bw = value
            self.cal_writes.append(("rx_rf_bandwidth", value, self._tx_lo))

        @property
        def tx_rf_bandwidth(self):
            return self._tx_bw

        @tx_rf_bandwidth.setter
        def tx_rf_bandwidth(self, value):
            assert type(value) is int
            self._tx_bw = value
            self.cal_writes.append(("tx_rf_bandwidth", value, self._tx_lo))

    def _run_case(name: str, ser_limits: dict, channels: list[int], expected_park_hz: int):
        sent = [False]

        def on_hello(s: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
            if not sent[0]:
                sent[0] = True
                s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_LISTEN, ch=0, counter=1)))

        sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
        monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

        opts = serialize_adapter_options({"closed_loop_peers": ["127.0.0.0/8"]})
        cfg = validate_configuration(
            CLOSED_LOOP_PROFILE,
            {
                "sample_rate": 2_000_000,
                "slot_samples": 1024,
                "slot_period_us": 10_000,
                "channels": channels,
                "tx_gain_db": MIN_TX_GAIN_DB,
                "rx_gain_db": 25.0,
                "sps": 4,
                "power_levels_db": [0.0],
                "max_slots": 1,
                "controller": {"host": "127.0.0.1", "port": 9999, "key_b64": key_b64},
                "heartbeat_ms": 500,
                "default_action": "listen",
            },
            device_limits=ser_limits,
            adapter_options=opts,
        )
        job = {
            "mode": "run",
            "job_id": "run-0001",
            "selector": {"serial": "10447392da11", "uri": "ip:192.168.4.101"},
            "device_limits": ser_limits,
            "adapter_options": opts,
            "profile": CLOSED_LOOP_PROFILE,
            "configuration": cfg,
            "action_timeout_s": 30.0,
            "artifact_name": "run-0001.csv",
        }
        radio = BwTrackClPluto(fastlock=True)
        radio._sample_rate = 30_720_000
        radio._tx_lo = 1_500_000_000
        clock = FakeClock(step_s=0.00001)
        summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / name, clock=clock, sleep=clock.sleep)
        assert summary["ok"] is True
        assert summary["listen"] == 1
        assert summary["tx"] == 0
        assert radio.cal_writes == [
            ("sample_rate", 2_000_000, expected_park_hz),
            ("rx_rf_bandwidth", 2_000_000, expected_park_hz),
        ]
        assert not any(lo in (915_000_000, *channels) for kind, lo in radio.lo_writes if kind == "tx")
        assert radio._tx_bw == 18_000_000
        assert not any(op.startswith("tx_") for op, _ in radio.fastlock_ops)
        assert radio.tx_calls == []

    # 1. TX-disabled 2.4..2.4835 GHz device -> computed midpoint park 2441.75 MHz.
    lockouts_24 = parse_lockouts({
        "tx_min_freq": 2_400_000_000,
        "tx_max_freq": 2_483_500_000,
        "tx_max_gain_db": -10.0,
        "tx_enabled": False,
    })
    ser_24 = serialize_device_limits(lockouts_24)
    assert ser_24["park_tx_lo"] == 2_441_750_000.0
    _run_case("n1_cl_24", ser_24, [2_412_000_000], 2_441_750_000)

    # 2. Explicit park_tx_lo=905 MHz on a TX-disabled 902..928 MHz device.
    ser_905 = _cl_limits(tx_enabled=False, park_tx_lo=905_000_000)
    assert ser_905["park_tx_lo"] == 905_000_000.0
    _run_case("n1_cl_905", ser_905, [920_000_000], 905_000_000)


def test_n2_closed_loop_tx_allowed_channels_without_ch0_disables_tx_and_parks(tmp_path, monkeypatch):
    """N2 (closed_loop): tx_allowed_channels=[1] (channel 0 not allowed) disables TX even when
    tx_enabled=True: no tx() calls, no tx_lo write to channels, park_tx_lo used, invalid_decision reported."""
    monkeypatch.setattr(worker, "_phy", lambda: FakePhy)
    key, key_b64 = _key_pair()

    class BwTrackClPluto(FakePluto):
        def __init__(self, **kw):
            super().__init__(**kw)
            self._rx_bw = 18_000_000
            self._tx_bw = 18_000_000
            self.cal_writes: list[tuple[str, int, int]] = []

        @FakePluto.sample_rate.setter
        def sample_rate(self, value):
            FakePluto.sample_rate.fset(self, value)
            self.cal_writes.append(("sample_rate", value, self._tx_lo))

        @property
        def rx_rf_bandwidth(self):
            return self._rx_bw

        @rx_rf_bandwidth.setter
        def rx_rf_bandwidth(self, value):
            assert type(value) is int
            self._rx_bw = value
            self.cal_writes.append(("rx_rf_bandwidth", value, self._tx_lo))

        @property
        def tx_rf_bandwidth(self):
            return self._tx_bw

        @tx_rf_bandwidth.setter
        def tx_rf_bandwidth(self, value):
            assert type(value) is int
            self._tx_bw = value
            self.cal_writes.append(("tx_rf_bandwidth", value, self._tx_lo))

    sent = [False]

    def on_hello(s: _InMemoryUdpSocket, nonce: bytes, _hello: control.Hello):
        if not sent[0]:
            sent[0] = True
            s.inject(control.encode_decision(key, nonce, control.Decision(for_slot=0, act=control.ACT_LISTEN, ch=0, counter=1)))
            s.inject(
                control.encode_decision(
                    key,
                    nonce,
                    control.Decision(
                        for_slot=1,
                        act=control.ACT_TX,
                        ch=0,
                        mcs=FakePhy.MCS_16QAM,
                        pwr_idx=0,
                        payload=b"blocked",
                        counter=2,
                    ),
                )
            )

    sock = _InMemoryUdpSocket(key, ("127.0.0.1", 9999), on_hello=on_hello)
    monkeypatch.setattr(worker.socket, "socket", lambda *a, **kw: sock)

    job = _cl_job(
        port=9999,
        key_b64=key_b64,
        channels=[920_000_000, 922_000_000],
        max_slots=2,
        slot_samples=1024,
        slot_period_us=10_000,
        heartbeat_ms=500,
        default_action="listen",
        limits_override={"tx_enabled": True, "tx_allowed_channels": [1], "park_tx_lo": 905_000_000},
    )
    radio = BwTrackClPluto(fastlock=True)
    radio._sample_rate = 30_720_000
    radio._tx_lo = 2_450_000_000
    clock = FakeClock(step_s=0.00001)
    summary = worker.run_plan(job, radio=radio, artifacts_dir=tmp_path / "n2_cl", clock=clock, sleep=clock.sleep)

    assert summary["ok"] is True
    assert summary["end_reason"] == "completed"
    assert summary["listen"] == 1
    assert summary["tx"] == 0
    assert summary["idle"] == 1
    assert summary["invalid_decisions"] == 1
    assert radio.tx_calls == []
    assert radio.cal_writes == [
        ("sample_rate", 2_000_000, 905_000_000),
        ("rx_rf_bandwidth", 2_000_000, 905_000_000),
    ]
    assert [lo for kind, lo in radio.lo_writes if kind == "tx"] == [905_000_000]
    assert not any(lo in (920_000_000, 922_000_000) for kind, lo in radio.lo_writes if kind == "tx")
    assert radio._tx_bw == 18_000_000
    assert not any(op.startswith("tx_") for op, _ in radio.fastlock_ops)
    assert all(val == MIN_TX_GAIN_DB for name, val in radio.events if name == "tx_gain")
    obs_by_slot = {o.slot: o for o in sock.obs}
    assert obs_by_slot[1].action == control.ACT_IDLE
    assert obs_by_slot[1].reason == control.REASON_INVALID_DECISION
    with (tmp_path / "n2_cl" / "run-0001.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert rows[1]["action"] == "idle"
    assert rows[1]["reason"] == "invalid_decision"
