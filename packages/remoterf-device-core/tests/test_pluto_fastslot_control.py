"""Unit and fuzz tests for the pluto_fastslot UDP control wire protocol (control.py)."""
from __future__ import annotations

import hashlib
import hmac
import math
import os
import random
import struct

import pytest

from remoterf_device_core.adapters.pluto_fastslot import control


KEY = bytes(range(32))
OTHER_KEY = bytes(reversed(range(32)))
NONCE = b"\x01\x02\x03\x04\x05\x06\x07\x08"
OTHER_NONCE = b"\x08\x07\x06\x05\x04\x03\x02\x01"


def test_roundtrip_all_message_types():
    hello = control.Hello(
        slot_period_us=10_000,
        channels=4,
        power_levels=3,
        max_payload=255,
        first_slot_unix_us=1_750_000_000_123_456,
    )
    pkt = control.encode_hello(KEY, NONCE, hello)
    assert len(pkt) <= control.MAX_DATAGRAM_BYTES
    mtype, nonce, decoded = control.decode_datagram(pkt, KEY, expected_nonce=NONCE)
    assert mtype == control.MSG_HELLO
    assert nonce == NONCE
    assert decoded == hello

    obs_no_rx = control.Obs(
        slot=42,
        slot_start_unix_us=1_750_000_000_500_000,
        action=control.ACT_LISTEN,
        reason=control.REASON_MISSED_DECISION,
        ch=2,
        energy_dbfs=-45.25,
        snr_db=float("nan"),
        rx_ok=False,
    )
    pkt_obs0 = control.encode_obs(KEY, NONCE, obs_no_rx)
    mtype, nonce, dec_obs0 = control.decode_datagram(pkt_obs0, KEY, expected_nonce=NONCE)
    assert mtype == control.MSG_OBS
    assert nonce == NONCE
    assert dec_obs0.slot == 42
    assert dec_obs0.slot_start_unix_us == 1_750_000_000_500_000
    assert dec_obs0.action == control.ACT_LISTEN
    assert dec_obs0.reason == control.REASON_MISSED_DECISION
    assert dec_obs0.ch == 2
    assert dec_obs0.energy_dbfs == pytest.approx(-45.25, abs=1e-4)
    assert math.isnan(dec_obs0.snr_db)
    assert dec_obs0.rx_ok is False
    assert dec_obs0.payload == b""

    payload = bytes(range(255))
    obs_rx = control.Obs(
        slot=43,
        slot_start_unix_us=1_750_000_000_510_000,
        action=control.ACT_LISTEN,
        reason=control.REASON_OK,
        ch=1,
        energy_dbfs=-18.5,
        snr_db=21.25,
        rx_ok=True,
        link_id=7,
        kind=9,
        seq=65535,
        mcs=2,
        payload=payload,
    )
    pkt_obs1 = control.encode_obs(KEY, NONCE, obs_rx)
    assert len(pkt_obs1) <= control.MAX_DATAGRAM_BYTES
    mtype, nonce, dec_obs1 = control.decode_datagram(pkt_obs1, KEY, expected_nonce=NONCE)
    assert mtype == control.MSG_OBS
    assert dec_obs1.rx_ok is True
    assert dec_obs1.link_id == 7
    assert dec_obs1.kind == 9
    assert dec_obs1.seq == 65535
    assert dec_obs1.mcs == 2
    assert dec_obs1.payload == payload
    assert dec_obs1.snr_db == pytest.approx(21.25, abs=1e-4)

    decision = control.Decision(
        for_slot=100,
        act=control.ACT_TX,
        ch=3,
        mcs=1,
        pwr_idx=2,
        link_id=12,
        kind=34,
        seq=5678,
        payload=b"hello-closed-loop",
        counter=42,
    )
    pkt_dec = control.encode_decision(KEY, NONCE, decision)
    mtype, nonce, dec_dec = control.decode_datagram(pkt_dec, KEY, expected_nonce=NONCE)
    assert mtype == control.MSG_DECISION
    assert dec_dec == decision
    assert dec_dec.counter == 42

    keepalive = control.Keepalive(counter=43)
    pkt_ka = control.encode_keepalive(KEY, NONCE, keepalive)
    assert control.encode_keepalive(KEY, NONCE, 43) == pkt_ka
    assert control.encode_keepalive(KEY, NONCE, counter=43) == pkt_ka
    mtype, nonce, dec_ka = control.decode_datagram(pkt_ka, KEY, expected_nonce=NONCE)
    assert mtype == control.MSG_KEEPALIVE
    assert dec_ka == keepalive
    assert dec_ka.counter == 43

    end = control.End(end_reason=control.END_CONTROLLER_LOST, slots=999, late_decisions=17)
    pkt_end = control.encode_end(KEY, NONCE, end)
    mtype, nonce, dec_end = control.decode_datagram(pkt_end, KEY, expected_nonce=NONCE)
    assert mtype == control.MSG_END
    assert dec_end == end
    assert dec_end.late_decisions == 17

    end_default = control.End(end_reason=control.END_COMPLETED, slots=12)
    assert end_default.late_decisions == 0
    pkt_end_default = control.encode_end(KEY, NONCE, end_default)
    mtype, nonce, dec_end_default = control.decode_datagram(pkt_end_default, KEY, expected_nonce=NONCE)
    assert mtype == control.MSG_END
    assert dec_end_default == end_default

    for bad_late in (-1, 1 << 32, True, 1.5):
        with pytest.raises(ValueError, match="late_decisions"):
            control.encode_end(
                KEY, NONCE, control.End(end_reason=control.END_COMPLETED, slots=1, late_decisions=bad_late)
            )

    # encode_message dispatches every message type identically.
    for msg, expected_pkt in (
        (hello, pkt),
        (obs_no_rx, pkt_obs0),
        (obs_rx, pkt_obs1),
        (decision, pkt_dec),
        (keepalive, pkt_ka),
        (end, pkt_end),
    ):
        assert control.encode_message(KEY, NONCE, msg) == expected_pkt
    assert control.REASON_NAMES[control.REASON_LATE_SKIP] == "late_skip"


def _sign_raw(key: bytes, prefix: bytes) -> bytes:
    return prefix + hmac.new(key, prefix, hashlib.sha256).digest()[: control.HMAC_BYTES]


def test_hmac_magic_version_nonce_type_size_and_source_rejection():
    pkt = control.encode_decision(
        KEY, NONCE, control.Decision(for_slot=5, act=control.ACT_TX, payload=b"abc")
    )

    # Flipping any single byte in the entire datagram invalidates HMAC/framing.
    for idx in range(len(pkt)):
        corrupted = bytearray(pkt)
        corrupted[idx] ^= 0x01
        assert control.decode_datagram(bytes(corrupted), KEY, expected_nonce=NONCE) is None

    # Wrong key and wrong nonce rejected.
    assert control.decode_datagram(pkt, OTHER_KEY, expected_nonce=NONCE) is None
    assert control.decode_datagram(pkt, KEY, expected_nonce=OTHER_NONCE) is None
    assert control.decode_datagram(pkt, b"short", expected_nonce=NONCE) is None

    # Type filter rejects mismatched type.
    assert control.decode_datagram(
        pkt, KEY, expected_nonce=NONCE, expected_types=(control.MSG_KEEPALIVE,)
    ) is None

    # Oversized (>600 B) and undersized (<30 B) datagrams rejected even with valid HMAC.
    oversized = _sign_raw(KEY, struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_KEEPALIVE, NONCE) + b"x" * 571)
    assert len(oversized) == 601
    assert control.decode_datagram(oversized, KEY, expected_nonce=NONCE) is None
    assert control.decode_datagram(b"RRFS" + b"\x00" * 25, KEY, expected_nonce=NONCE) is None

    # Valid HMAC with bad magic, bad version, unknown msg_type, trailing bytes, or bad rx_ok rejected.
    bad_magic = _sign_raw(KEY, struct.pack("<4sBB8s", b"XXXX", 1, control.MSG_KEEPALIVE, NONCE) + struct.pack("<Q", 1))
    bad_ver = _sign_raw(KEY, struct.pack("<4sBB8s", control.MAGIC, 2, control.MSG_KEEPALIVE, NONCE) + struct.pack("<Q", 1))
    bad_type = _sign_raw(KEY, struct.pack("<4sBB8s", control.MAGIC, 1, 99, NONCE))
    ka_empty_legacy = _sign_raw(KEY, struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_KEEPALIVE, NONCE))
    ka_extra = _sign_raw(
        KEY, struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_KEEPALIVE, NONCE) + struct.pack("<Q", 1) + b"\x00"
    )
    end_short = _sign_raw(KEY, struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_END, NONCE) + b"\x00\x01")
    end_legacy_5b = _sign_raw(
        KEY, struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_END, NONCE) + struct.pack("<BI", 0, 10)
    )
    end_extra = _sign_raw(
        KEY, struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_END, NONCE) + struct.pack("<BII", 0, 10, 1) + b"\x00"
    )
    obs_bad_rx = _sign_raw(
        KEY,
        struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_OBS, NONCE)
        + struct.pack("<IQBBBffB", 0, 0, 0, 0, 0, -50.0, 0.0, 2),
    )
    dec_mismatch_len = _sign_raw(
        KEY,
        struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_DECISION, NONCE)
        + struct.pack("<QIBBBBBBHB", 1, 1, 2, 0, 0, 0, 0, 0, 0, 5)
        + b"abc",
    )
    dec_legacy_no_ctr = _sign_raw(
        KEY,
        struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_DECISION, NONCE)
        + struct.pack("<IBBBBBBHB", 1, 2, 0, 0, 0, 0, 0, 0, 3)
        + b"abc",
    )
    for bad in (
        bad_magic, bad_ver, bad_type, ka_empty_legacy, ka_extra,
        end_short, end_legacy_5b, end_extra, obs_bad_rx, dec_mismatch_len, dec_legacy_no_ctr,
    ):
        assert control.decode_datagram(bad, KEY, expected_nonce=NONCE) is None

    # Source address verification (IPv4 + canonical IPv6 + rejections).
    assert control.source_matches(("127.0.0.1", 9000), "127.0.0.1", 9000) is True
    assert control.source_matches(("127.0.0.1", 9001), "127.0.0.1", 9000) is False
    assert control.source_matches(("127.0.0.2", 9000), "127.0.0.1", 9000) is False
    assert control.source_matches(("0:0:0:0:0:0:0:1", 9000, 0, 0), "::1", 9000) is True
    assert control.source_matches(("fe80::1%eth0", 9000, 0, 0), "fe80::1", 9000) is False
    assert control.source_matches("not-a-tuple", "127.0.0.1", 9000) is False
    assert control.source_matches((None, 9000), "127.0.0.1", 9000) is False


def test_fuzz_random_datagrams_never_raises():
    rng = random.Random(20261212)
    # 1. Pure random bytes of sizes 0..700.
    for _ in range(2500):
        size = rng.randint(0, 700)
        blob = rng.randbytes(size)
        assert control.decode_datagram(blob, KEY, expected_nonce=NONCE) is None

    # 2. Valid header + valid HMAC + arbitrary random body for every msg type (0..10).
    for _ in range(2500):
        mtype = rng.randint(0, 10)
        body_len = rng.randint(0, 570)
        body = rng.randbytes(body_len)
        pkt = _sign_raw(KEY, struct.pack("<4sBB8s", control.MAGIC, 1, mtype, NONCE) + body)
        res = control.decode_datagram(pkt, KEY, expected_nonce=NONCE)
        if res is not None:
            dec_type, dec_nonce, _msg = res
            assert dec_type in (1, 2, 3, 4, 5)
            assert dec_nonce == NONCE

    # 3. Non-bytes inputs never raise.
    for weird in (None, 123, "string", [], {}, object()):
        assert control.decode_datagram(weird, KEY, expected_nonce=NONCE) is None

    # generate_nonce returns fresh 8-byte nonces.
    n1, n2 = control.generate_nonce(), control.generate_nonce()
    assert len(n1) == control.NONCE_BYTES and len(n2) == control.NONCE_BYTES and n1 != n2


def test_obs_float32_overflow_raises_value_error_and_inf_decode_rejected():
    # Encode: values overflowing float32 or infinite must raise ValueError (not OverflowError/struct.error).
    for bad_val in (1e39, -1e39, 10**400, -(10**400), float("inf"), float("-inf")):
        with pytest.raises(ValueError) as exc_e:
            control.encode_obs(
                KEY,
                NONCE,
                control.Obs(
                    slot=1,
                    slot_start_unix_us=1000,
                    action=control.ACT_LISTEN,
                    reason=control.REASON_OK,
                    ch=0,
                    energy_dbfs=bad_val,
                    snr_db=10.0,
                    rx_ok=False,
                ),
            )
        assert type(exc_e.value) is ValueError

        with pytest.raises(ValueError) as exc_s:
            control.encode_obs(
                KEY,
                NONCE,
                control.Obs(
                    slot=1,
                    slot_start_unix_us=1000,
                    action=control.ACT_LISTEN,
                    reason=control.REASON_OK,
                    ch=0,
                    energy_dbfs=-30.0,
                    snr_db=bad_val,
                    rx_ok=False,
                ),
            )
        assert type(exc_s.value) is ValueError

    # Decode: signed MSG_OBS datagrams carrying +-inf in energy_dbfs or snr_db are rejected.
    for energy, snr in (
        (float("inf"), 10.0),
        (float("-inf"), 10.0),
        (-30.0, float("inf")),
        (-30.0, float("-inf")),
    ):
        pkt_rx0 = _sign_raw(
            KEY,
            struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_OBS, NONCE)
            + struct.pack("<IQBBBffB", 1, 1000, control.ACT_LISTEN, control.REASON_OK, 0, energy, snr, 0),
        )
        assert control.decode_datagram(pkt_rx0, KEY, expected_nonce=NONCE) is None

        pkt_rx1 = _sign_raw(
            KEY,
            struct.pack("<4sBB8s", control.MAGIC, 1, control.MSG_OBS, NONCE)
            + struct.pack("<IQBBBffB", 1, 1000, control.ACT_LISTEN, control.REASON_OK, 0, energy, snr, 1)
            + struct.pack("<BBHBB", 1, 2, 3, 0, 2)
            + b"hi",
        )
        assert control.decode_datagram(pkt_rx1, KEY, expected_nonce=NONCE) is None

    # NaN remains allowed for absent energy/snr and round-trips cleanly.
    nan_obs = control.Obs(
        slot=2,
        slot_start_unix_us=2000,
        action=control.ACT_IDLE,
        reason=control.REASON_OK,
        ch=0,
        energy_dbfs=float("nan"),
        snr_db=float("nan"),
        rx_ok=False,
    )
    decoded = control.decode_datagram(control.encode_obs(KEY, NONCE, nan_obs), KEY, expected_nonce=NONCE)
    assert decoded is not None
    assert math.isnan(decoded[2].energy_dbfs) and math.isnan(decoded[2].snr_db)


def test_h3_2_counter_u64_bounds_hmac_coverage_and_validation():
    # u64 boundary values 0 and 2^64-1 round-trip cleanly on both Decision and Keepalive.
    for ctr in (0, 1, (1 << 63) + 7, (1 << 64) - 1):
        dec = control.Decision(for_slot=3, act=control.ACT_TX, ch=1, payload=b"ctr", counter=ctr)
        pkt_d = control.encode_decision(KEY, NONCE, dec)
        assert len(pkt_d) <= control.MAX_DATAGRAM_BYTES
        res_d = control.decode_datagram(pkt_d, KEY, expected_nonce=NONCE)
        assert res_d == (control.MSG_DECISION, NONCE, dec)

        ka = control.Keepalive(counter=ctr)
        pkt_k = control.encode_keepalive(KEY, NONCE, ka)
        assert len(pkt_k) == 14 + 8 + 16
        res_k = control.decode_datagram(pkt_k, KEY, expected_nonce=NONCE)
        assert res_k == (control.MSG_KEEPALIVE, NONCE, ka)

        # Flipping any byte of the 8-byte counter invalidates the HMAC.
        for offset in range(14, 22):
            tampered_d = bytearray(pkt_d)
            tampered_d[offset] ^= 0x01
            assert control.decode_datagram(bytes(tampered_d), KEY, expected_nonce=NONCE) is None
            tampered_k = bytearray(pkt_k)
            tampered_k[offset] ^= 0x01
            assert control.decode_datagram(bytes(tampered_k), KEY, expected_nonce=NONCE) is None

    # Missing or invalid counters raise ValueError.
    with pytest.raises(ValueError, match="counter"):
        control.encode_keepalive(KEY, NONCE)
    with pytest.raises(ValueError, match="both"):
        control.encode_keepalive(KEY, NONCE, 1, counter=1)
    for bad_ctr in (-1, 1 << 64, True, False, 1.5, "1"):
        with pytest.raises(ValueError, match="counter"):
            control.encode_keepalive(KEY, NONCE, bad_ctr)
        with pytest.raises(ValueError, match="counter"):
            control.encode_decision(
                KEY, NONCE, control.Decision(for_slot=0, act=control.ACT_IDLE, counter=bad_ctr)
            )
