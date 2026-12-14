"""Authenticated UDP control protocol for the pluto_fastslot closed_loop profile.

Stdlib only (struct, hmac, hashlib, os, ipaddress, dataclasses, math) so remote
controllers and clients can import this module directly with no extra packages.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import hmac
import ipaddress
import math
import os
import struct


MAGIC = b"RRFS"
VERSION = 1
MAX_DATAGRAM_BYTES = 600
KEY_BYTES = 32
NONCE_BYTES = 8
HMAC_BYTES = 16
MAX_PAYLOAD = 255

MSG_HELLO = 1
MSG_OBS = 2
MSG_DECISION = 3
MSG_KEEPALIVE = 4
MSG_END = 5

ACT_IDLE = 0
ACT_LISTEN = 1
ACT_TX = 2
ACTION_NAMES = {
    ACT_IDLE: "idle",
    ACT_LISTEN: "listen",
    ACT_TX: "tx",
}

REASON_OK = 0
REASON_MISSED_DECISION = 1
REASON_DUTY_BLOCKED = 2
REASON_INVALID_DECISION = 3
REASON_HEARTBEAT_STALE = 4
REASON_LATE_SKIP = 5
REASON_NAMES = {
    REASON_OK: "ok",
    REASON_MISSED_DECISION: "missed_decision",
    REASON_DUTY_BLOCKED: "duty_blocked",
    REASON_INVALID_DECISION: "invalid_decision",
    REASON_HEARTBEAT_STALE: "heartbeat_stale",
    REASON_LATE_SKIP: "late_skip",
}

END_COMPLETED = 0
END_STOPPED = 1
END_CONTROLLER_UNREACHABLE = 2
END_CONTROLLER_LOST = 3
END_DEADLINE = 4
END_ERROR = 5
END_REASON_NAMES = {
    END_COMPLETED: "completed",
    END_STOPPED: "stopped",
    END_CONTROLLER_UNREACHABLE: "controller_unreachable",
    END_CONTROLLER_LOST: "controller_lost",
    END_DEADLINE: "deadline",
    END_ERROR: "error",
}
END_REASON_CODES = {name: code for code, name in END_REASON_NAMES.items()}

_HEADER_STRUCT = struct.Struct("<4sBB8s")
_HELLO_STRUCT = struct.Struct("<IBBBQ")
_OBS_BASE_STRUCT = struct.Struct("<IQBBBffB")
_OBS_RX_STRUCT = struct.Struct("<BBHBB")
_DECISION_STRUCT = struct.Struct("<QIBBBBBBHB")
_KEEPALIVE_STRUCT = struct.Struct("<Q")
_END_STRUCT = struct.Struct("<BII")
_MIN_DATAGRAM_BYTES = _HEADER_STRUCT.size + HMAC_BYTES


@dataclass(frozen=True)
class Hello:
    slot_period_us: int
    channels: int
    power_levels: int
    max_payload: int
    first_slot_unix_us: int = 0


@dataclass(frozen=True)
class Obs:
    slot: int
    slot_start_unix_us: int
    action: int
    reason: int
    ch: int
    energy_dbfs: float
    snr_db: float
    rx_ok: bool
    link_id: int = 0
    kind: int = 0
    seq: int = 0
    mcs: int = 0
    payload: bytes = b""


@dataclass(frozen=True)
class Decision:
    for_slot: int
    act: int
    ch: int = 0
    mcs: int = 0
    pwr_idx: int = 0
    link_id: int = 0
    kind: int = 0
    seq: int = 0
    payload: bytes = b""
    counter: int = 0


@dataclass(frozen=True)
class Keepalive:
    counter: int = 0


@dataclass(frozen=True)
class End:
    end_reason: int
    slots: int
    late_decisions: int = 0


def generate_nonce() -> bytes:
    """Return a fresh 8-byte random run nonce."""
    return os.urandom(NONCE_BYTES)


def _check_key_and_nonce(key: bytes, run_nonce: bytes) -> tuple[bytes, bytes]:
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
        raise ValueError(f"key must be exactly {KEY_BYTES} bytes")
    if not isinstance(run_nonce, (bytes, bytearray)) or len(run_nonce) != NONCE_BYTES:
        raise ValueError(f"run_nonce must be exactly {NONCE_BYTES} bytes")
    return bytes(key), bytes(run_nonce)


def _check_uint(value: int, bits: int, label: str) -> int:
    if type(value) is not int or not 0 <= value < (1 << bits):
        raise ValueError(f"{label} must be an unsigned {bits}-bit integer")
    return value


def _check_payload(payload: bytes) -> bytes:
    if not isinstance(payload, (bytes, bytearray)):
        raise ValueError("payload must be bytes")
    if len(payload) > MAX_PAYLOAD:
        raise ValueError(f"payload length {len(payload)} exceeds {MAX_PAYLOAD}")
    return bytes(payload)


def _check_float32(value: float, label: str) -> float:
    if type(value) not in (int, float):
        raise ValueError(f"{label} must be a float")
    try:
        return float(value)
    except OverflowError:
        raise ValueError(f"{label} overflows float32") from None


def _frame(key: bytes, run_nonce: bytes, msg_type: int, body: bytes) -> bytes:
    key_b, nonce_b = _check_key_and_nonce(key, run_nonce)
    header = _HEADER_STRUCT.pack(MAGIC, VERSION, msg_type, nonce_b)
    prefix = header + body
    if len(prefix) + HMAC_BYTES > MAX_DATAGRAM_BYTES:
        raise ValueError(f"datagram exceeds maximum size of {MAX_DATAGRAM_BYTES} bytes")
    tag = hmac.new(key_b, prefix, hashlib.sha256).digest()[:HMAC_BYTES]
    return prefix + tag


def encode_hello(key: bytes, run_nonce: bytes, msg: Hello) -> bytes:
    body = _HELLO_STRUCT.pack(
        _check_uint(msg.slot_period_us, 32, "slot_period_us"),
        _check_uint(msg.channels, 8, "channels"),
        _check_uint(msg.power_levels, 8, "power_levels"),
        _check_uint(msg.max_payload, 8, "max_payload"),
        _check_uint(msg.first_slot_unix_us, 64, "first_slot_unix_us"),
    )
    return _frame(key, run_nonce, MSG_HELLO, body)


def encode_obs(key: bytes, run_nonce: bytes, msg: Obs) -> bytes:
    rx_ok_int = 1 if msg.rx_ok else 0
    if type(msg.rx_ok) is not bool and msg.rx_ok not in (0, 1):
        raise ValueError("rx_ok must be a bool or 0/1")
    energy = _check_float32(msg.energy_dbfs, "energy_dbfs")
    snr = _check_float32(msg.snr_db, "snr_db")
    if math.isinf(energy) or math.isinf(snr):
        raise ValueError("energy_dbfs and snr_db cannot be infinite")
    try:
        base = _OBS_BASE_STRUCT.pack(
            _check_uint(msg.slot, 32, "slot"),
            _check_uint(msg.slot_start_unix_us, 64, "slot_start_unix_us"),
            _check_uint(msg.action, 8, "action"),
            _check_uint(msg.reason, 8, "reason"),
            _check_uint(msg.ch, 8, "ch"),
            energy,
            snr,
            rx_ok_int,
        )
    except (struct.error, OverflowError) as exc:
        raise ValueError(f"Obs field overflows wire format: {exc}") from None
    if rx_ok_int:
        payload = _check_payload(msg.payload)
        rx_hdr = _OBS_RX_STRUCT.pack(
            _check_uint(msg.link_id, 8, "link_id"),
            _check_uint(msg.kind, 8, "kind"),
            _check_uint(msg.seq, 16, "seq"),
            _check_uint(msg.mcs, 8, "mcs"),
            len(payload),
        )
        body = base + rx_hdr + payload
    else:
        body = base
    return _frame(key, run_nonce, MSG_OBS, body)


def encode_decision(key: bytes, run_nonce: bytes, msg: Decision) -> bytes:
    payload = _check_payload(msg.payload)
    hdr = _DECISION_STRUCT.pack(
        _check_uint(msg.counter, 64, "counter"),
        _check_uint(msg.for_slot, 32, "for_slot"),
        _check_uint(msg.act, 8, "act"),
        _check_uint(msg.ch, 8, "ch"),
        _check_uint(msg.mcs, 8, "mcs"),
        _check_uint(msg.pwr_idx, 8, "pwr_idx"),
        _check_uint(msg.link_id, 8, "link_id"),
        _check_uint(msg.kind, 8, "kind"),
        _check_uint(msg.seq, 16, "seq"),
        len(payload),
    )
    return _frame(key, run_nonce, MSG_DECISION, hdr + payload)


def encode_keepalive(
    key: bytes,
    run_nonce: bytes,
    msg: Keepalive | int | None = None,
    *,
    counter: int | None = None,
) -> bytes:
    if msg is not None and counter is not None:
        raise ValueError("specify either msg or counter, not both")
    if isinstance(msg, Keepalive):
        ctr = msg.counter
    elif msg is not None:
        ctr = msg
    elif counter is not None:
        ctr = counter
    else:
        raise ValueError("keepalive requires a counter")
    body = _KEEPALIVE_STRUCT.pack(_check_uint(ctr, 64, "counter"))
    return _frame(key, run_nonce, MSG_KEEPALIVE, body)


def encode_end(key: bytes, run_nonce: bytes, msg: End) -> bytes:
    body = _END_STRUCT.pack(
        _check_uint(msg.end_reason, 8, "end_reason"),
        _check_uint(msg.slots, 32, "slots"),
        _check_uint(msg.late_decisions, 32, "late_decisions"),
    )
    return _frame(key, run_nonce, MSG_END, body)


def encode_message(
    key: bytes,
    run_nonce: bytes,
    msg: Hello | Obs | Decision | Keepalive | End,
) -> bytes:
    if isinstance(msg, Hello):
        return encode_hello(key, run_nonce, msg)
    if isinstance(msg, Obs):
        return encode_obs(key, run_nonce, msg)
    if isinstance(msg, Decision):
        return encode_decision(key, run_nonce, msg)
    if isinstance(msg, Keepalive):
        return encode_keepalive(key, run_nonce, msg)
    if isinstance(msg, End):
        return encode_end(key, run_nonce, msg)
    raise ValueError(f"unsupported control message type: {type(msg).__name__}")


def decode_datagram(
    data: bytes,
    key: bytes,
    expected_nonce: bytes | None = None,
    *,
    expected_types: tuple[int, ...] | set[int] | frozenset[int] | None = None,
) -> tuple[int, bytes, Hello | Obs | Decision | Keepalive | End] | None:
    """Verify framing, HMAC, and optional nonce/type, then decode body.

    Never raises on untrusted or malformed datagrams; returns None on any failure.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return None
    if not isinstance(key, (bytes, bytearray)) or len(key) != KEY_BYTES:
        return None
    try:
        raw = bytes(data)
    except Exception:
        return None
    length = len(raw)
    if length < _MIN_DATAGRAM_BYTES or length > MAX_DATAGRAM_BYTES:
        return None

    prefix = raw[:-HMAC_BYTES]
    recv_tag = raw[-HMAC_BYTES:]
    expected_tag = hmac.new(key, prefix, hashlib.sha256).digest()[:HMAC_BYTES]
    if not hmac.compare_digest(expected_tag, recv_tag):
        return None

    magic, version, msg_type, run_nonce = _HEADER_STRUCT.unpack_from(prefix, 0)
    if magic != MAGIC or version != VERSION:
        return None
    if expected_nonce is not None:
        if not isinstance(expected_nonce, (bytes, bytearray)) or len(expected_nonce) != NONCE_BYTES:
            return None
        if not hmac.compare_digest(run_nonce, expected_nonce):
            return None
    if expected_types is not None and msg_type not in expected_types:
        return None

    body = prefix[_HEADER_STRUCT.size :]
    body_len = len(body)

    try:
        if msg_type == MSG_HELLO:
            if body_len != _HELLO_STRUCT.size:
                return None
            slot_period_us, channels, power_levels, max_payload, first_slot_unix_us = _HELLO_STRUCT.unpack(body)
            return msg_type, run_nonce, Hello(
                slot_period_us=slot_period_us,
                channels=channels,
                power_levels=power_levels,
                max_payload=max_payload,
                first_slot_unix_us=first_slot_unix_us,
            )

        if msg_type == MSG_OBS:
            if body_len < _OBS_BASE_STRUCT.size:
                return None
            slot, slot_start_unix_us, action, reason, ch, energy_dbfs, snr_db, rx_ok_raw = _OBS_BASE_STRUCT.unpack_from(body, 0)
            if math.isinf(energy_dbfs) or math.isinf(snr_db):
                return None
            if rx_ok_raw == 0:
                if body_len != _OBS_BASE_STRUCT.size:
                    return None
                return msg_type, run_nonce, Obs(
                    slot=slot,
                    slot_start_unix_us=slot_start_unix_us,
                    action=action,
                    reason=reason,
                    ch=ch,
                    energy_dbfs=energy_dbfs,
                    snr_db=snr_db,
                    rx_ok=False,
                )
            if rx_ok_raw == 1:
                if body_len < _OBS_BASE_STRUCT.size + _OBS_RX_STRUCT.size:
                    return None
                link_id, kind, seq, mcs, plen = _OBS_RX_STRUCT.unpack_from(body, _OBS_BASE_STRUCT.size)
                payload_offset = _OBS_BASE_STRUCT.size + _OBS_RX_STRUCT.size
                if body_len != payload_offset + plen:
                    return None
                return msg_type, run_nonce, Obs(
                    slot=slot,
                    slot_start_unix_us=slot_start_unix_us,
                    action=action,
                    reason=reason,
                    ch=ch,
                    energy_dbfs=energy_dbfs,
                    snr_db=snr_db,
                    rx_ok=True,
                    link_id=link_id,
                    kind=kind,
                    seq=seq,
                    mcs=mcs,
                    payload=body[payload_offset:],
                )
            return None

        if msg_type == MSG_DECISION:
            if body_len < _DECISION_STRUCT.size:
                return None
            counter, for_slot, act, ch, mcs, pwr_idx, link_id, kind, seq, plen = _DECISION_STRUCT.unpack_from(body, 0)
            if body_len != _DECISION_STRUCT.size + plen:
                return None
            return msg_type, run_nonce, Decision(
                for_slot=for_slot,
                act=act,
                ch=ch,
                mcs=mcs,
                pwr_idx=pwr_idx,
                link_id=link_id,
                kind=kind,
                seq=seq,
                payload=body[_DECISION_STRUCT.size :],
                counter=counter,
            )

        if msg_type == MSG_KEEPALIVE:
            if body_len != _KEEPALIVE_STRUCT.size:
                return None
            (counter,) = _KEEPALIVE_STRUCT.unpack(body)
            return msg_type, run_nonce, Keepalive(counter=counter)

        if msg_type == MSG_END:
            if body_len != _END_STRUCT.size:
                return None
            end_reason, slots, late_decisions = _END_STRUCT.unpack(body)
            return msg_type, run_nonce, End(
                end_reason=end_reason,
                slots=slots,
                late_decisions=late_decisions,
            )
    except struct.error:
        return None

    return None


def source_matches(addr, expected_host: str, expected_port: int) -> bool:
    """Return True iff UDP peer tuple addr matches canonical IP literal and port."""
    try:
        if not isinstance(addr, tuple) or len(addr) < 2:
            return False
        host, port = addr[0], addr[1]
        if type(port) is not int or port != expected_port:
            return False
        if type(host) is not str or "%" in host:
            return False
        return ipaddress.ip_address(host) == ipaddress.ip_address(expected_host)
    except Exception:
        return False


__all__ = [
    "ACTION_NAMES",
    "ACT_IDLE",
    "ACT_LISTEN",
    "ACT_TX",
    "Decision",
    "END_COMPLETED",
    "END_CONTROLLER_LOST",
    "END_CONTROLLER_UNREACHABLE",
    "END_DEADLINE",
    "END_ERROR",
    "END_REASON_CODES",
    "END_REASON_NAMES",
    "END_STOPPED",
    "End",
    "HMAC_BYTES",
    "Hello",
    "KEY_BYTES",
    "Keepalive",
    "MAGIC",
    "MAX_DATAGRAM_BYTES",
    "MAX_PAYLOAD",
    "MSG_DECISION",
    "MSG_END",
    "MSG_HELLO",
    "MSG_KEEPALIVE",
    "MSG_OBS",
    "NONCE_BYTES",
    "Obs",
    "REASON_DUTY_BLOCKED",
    "REASON_HEARTBEAT_STALE",
    "REASON_INVALID_DECISION",
    "REASON_LATE_SKIP",
    "REASON_MISSED_DECISION",
    "REASON_NAMES",
    "REASON_OK",
    "VERSION",
    "decode_datagram",
    "encode_decision",
    "encode_end",
    "encode_hello",
    "encode_keepalive",
    "encode_message",
    "encode_obs",
    "generate_nonce",
    "source_matches",
]
