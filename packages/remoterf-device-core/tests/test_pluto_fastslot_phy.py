"""Tests for the built-in pluto_fastslot burst PHY (R3-5)."""
from __future__ import annotations

from dataclasses import FrozenInstanceError
import math
import time

import numpy as np
import pytest

from remoterf_device_core.adapters.pluto_fastslot.phy import (
    MAX_PAYLOAD,
    MCS_16QAM,
    MCS_BPSK,
    MCS_QPSK,
    MIN_ENERGY_DBFS,
    RRC_BETA,
    Frame,
    crc16_ccitt,
    demodulate,
    frame_samples,
    modulate,
)

SAMPLE_RATE_HZ = 2_000_000.0
SLOT_SAMPLES = 4096


def _apply_channel(
    tx: np.ndarray,
    *,
    buf_len: int,
    sps: int,
    sample_rate: float,
    snr_occ_db: float | None,
    cfo_hz: float,
    offset_int: int,
    frac_delay: float,
    phase_rad: float,
    scale: float,
    rng: np.random.Generator,
) -> np.ndarray:
    """Pass TX burst through fractional timing, CFO, phase, scaling, and AWGN.

    Occupied-band per-sample SNR definition:
        For RRC pulse shaping with rolloff beta = 0.35 and oversampling `sps`,
        the occupied RF bandwidth is B_occ = (1 + beta) * Rs = (1 + beta) * fs / sps.
        With full-band complex AWGN sample variance sigma^2 (spread over fs),
        the noise power inside the occupied band is:
            P_noise_occ = sigma^2 * (1 + beta) / sps.
        Taking per-sample active burst power P_sig = mean(|tx|^2), we define:
            SNR_occ = P_sig / P_noise_occ = (P_sig * sps) / (sigma^2 * (1 + beta)).
        (Equivalently, matched-filter symbol SNR Es/N0 = (1 + beta) * SNR_occ,
        which is +1.303 dB above SNR_occ for beta = 0.35.)
    """
    sig = tx.copy()
    if abs(frac_delay) > 1e-12:
        nfft = 1 << (sig.size + 32).bit_length()
        spectrum = np.fft.fft(sig, n=nfft)
        freqs = np.fft.fftfreq(nfft)
        spectrum *= np.exp(-2j * math.pi * freqs * frac_delay)
        sig = np.fft.ifft(spectrum)[: sig.size]

    buf = np.zeros(buf_len, dtype=np.complex128)
    end = min(buf_len, offset_int + sig.size)
    if end > offset_int:
        buf[offset_int:end] = sig[: end - offset_int]

    t = np.arange(buf_len, dtype=np.float64) / sample_rate
    buf *= scale * np.exp(1j * (2.0 * math.pi * cfo_hz * t + phase_rad))

    if snr_occ_db is not None:
        p_sig = float(np.mean(sig.real * sig.real + sig.imag * sig.imag))
        snr_lin = 10.0 ** (snr_occ_db / 10.0)
        sigma2 = p_sig * sps / ((1.0 + RRC_BETA) * snr_lin)
        noise_std = scale * math.sqrt(sigma2 * 0.5)
        noise = (rng.standard_normal(buf_len) + 1j * rng.standard_normal(buf_len)) * noise_std
        buf = buf + noise

    return buf


def _max_payload_fitting(mcs: int, sps: int, buf_len: int) -> int:
    best = -1
    for plen in range(MAX_PAYLOAD + 1):
        if frame_samples(plen, mcs, sps) <= buf_len:
            best = plen
        else:
            break
    return best


def test_crc16_ccitt_known_answer() -> None:
    assert crc16_ccitt(b"123456789") == 0x29B1
    assert crc16_ccitt(b"") == 0xFFFF
    base = crc16_ccitt(b"RemoteRF-Pluto-PHY")
    for bit in range(8):
        flipped = bytes([ord("R") ^ (1 << bit)]) + b"emoteRF-Pluto-PHY"
        assert crc16_ccitt(flipped) != base


def test_api_constants_and_frame_immutability() -> None:
    assert (MCS_BPSK, MCS_QPSK, MCS_16QAM) == (0, 1, 2)
    assert MAX_PAYLOAD == 255
    frame = Frame(link_id=1, kind=2, seq=3, mcs=MCS_QPSK, payload=b"hi")
    with pytest.raises(FrozenInstanceError):
        frame.seq = 4  # type: ignore[misc]


def test_modulate_and_frame_samples_validation() -> None:
    valid = Frame(link_id=1, kind=2, seq=3, mcs=MCS_BPSK, payload=b"abc")
    tx = modulate(valid, 4)
    assert tx.dtype == np.complex128
    assert tx.ndim == 1
    assert tx.size == frame_samples(len(valid.payload), valid.mcs, 4)
    assert float(np.max(np.abs(tx))) <= 1.0
    # Deterministic output
    assert np.array_equal(tx, modulate(valid, 4))

    bad_frames = [
        Frame(link_id=-1, kind=0, seq=0, mcs=MCS_BPSK, payload=b""),
        Frame(link_id=256, kind=0, seq=0, mcs=MCS_BPSK, payload=b""),
        Frame(link_id=True, kind=0, seq=0, mcs=MCS_BPSK, payload=b""),  # type: ignore[arg-type]
        Frame(link_id=0, kind=-1, seq=0, mcs=MCS_BPSK, payload=b""),
        Frame(link_id=0, kind=256, seq=0, mcs=MCS_BPSK, payload=b""),
        Frame(link_id=0, kind=0, seq=-1, mcs=MCS_BPSK, payload=b""),
        Frame(link_id=0, kind=0, seq=65536, mcs=MCS_BPSK, payload=b""),
        Frame(link_id=0, kind=0, seq=0, mcs=-1, payload=b""),
        Frame(link_id=0, kind=0, seq=0, mcs=3, payload=b""),
        Frame(link_id=0, kind=0, seq=0, mcs=MCS_BPSK, payload=b"x" * (MAX_PAYLOAD + 1)),
        Frame(link_id=0, kind=0, seq=0, mcs=MCS_BPSK, payload="not-bytes"),  # type: ignore[arg-type]
    ]
    for bad in bad_frames:
        with pytest.raises(ValueError):
            modulate(bad, 4)

    with pytest.raises(ValueError):
        modulate("not-a-frame", 4)  # type: ignore[arg-type]

    for bad_sps in (0, 1, -4, 17, True, 4.0):
        with pytest.raises(ValueError):
            modulate(valid, bad_sps)  # type: ignore[arg-type]
        with pytest.raises(ValueError):
            frame_samples(10, MCS_BPSK, bad_sps)  # type: ignore[arg-type]

    for bad_plen in (-1, MAX_PAYLOAD + 1, True, 1.5):
        with pytest.raises(ValueError):
            frame_samples(bad_plen, MCS_BPSK, 4)  # type: ignore[arg-type]

    for bad_mcs in (-1, 3, True, "0"):
        with pytest.raises(ValueError):
            frame_samples(10, bad_mcs, 4)  # type: ignore[arg-type]


def test_round_trip_all_mcs_and_sps_random_payloads() -> None:
    rng = np.random.default_rng(202601)
    for sps in (2, 4, 8):
        for mcs in (MCS_BPSK, MCS_QPSK, MCS_16QAM):
            max_fit = _max_payload_fitting(mcs, sps, SLOT_SAMPLES)
            assert max_fit >= 0
            # Test empty, small, random lengths that fit in 4096, plus exact max_fit and full MAX_PAYLOAD
            lengths = [0, 1, max_fit]
            lengths.extend(int(x) for x in rng.integers(0, max_fit + 1, size=8))
            for idx, plen in enumerate(lengths):
                payload = rng.bytes(plen)
                if idx == 1:
                    payload = b"\x00" * plen
                elif idx == 2:
                    payload = b"\xff" * plen
                frame = Frame(
                    link_id=int(rng.integers(0, 256)),
                    kind=int(rng.integers(0, 256)),
                    seq=int(rng.integers(0, 65536)),
                    mcs=mcs,
                    payload=payload,
                )
                tx = modulate(frame, sps)
                assert tx.size == frame_samples(plen, mcs, sps)
                assert float(np.max(np.abs(tx))) <= 1.0

                max_off = SLOT_SAMPLES - tx.size
                offset = 0 if idx == 0 else (max_off if idx == 2 else int(rng.integers(0, max_off + 1)))
                cfo = float(rng.uniform(-10_000.0, 10_000.0))
                phase = float(rng.uniform(0.0, 2.0 * math.pi))
                scale = float(10.0 ** rng.uniform(-3.0, 3.5))
                rx = _apply_channel(
                    tx,
                    buf_len=SLOT_SAMPLES,
                    sps=sps,
                    sample_rate=SAMPLE_RATE_HZ,
                    snr_occ_db=None,
                    cfo_hz=cfo,
                    offset_int=offset,
                    frac_delay=0.0,
                    phase_rad=phase,
                    scale=scale,
                    rng=rng,
                )
                decoded, info = demodulate(rx, sps, SAMPLE_RATE_HZ)
                assert decoded == frame
                assert set(info.keys()) == {"energy_dbfs", "snr_db", "cfo_hz", "start_index"}
                assert abs(info["start_index"] - offset) <= 1
                assert abs(info["cfo_hz"] - cfo) < 50.0
                assert math.isfinite(info["energy_dbfs"])
                assert math.isfinite(info["snr_db"])

            # Also verify MAX_PAYLOAD = 255 round-trips for every MCS and sps in a buffer that fits
            full_frame = Frame(link_id=255, kind=255, seq=65535, mcs=mcs, payload=rng.bytes(MAX_PAYLOAD))
            tx_full = modulate(full_frame, sps)
            assert tx_full.size == frame_samples(MAX_PAYLOAD, mcs, sps)
            assert float(np.max(np.abs(tx_full))) <= 1.0
            buf_len = max(SLOT_SAMPLES, tx_full.size + 256)
            rx_full = _apply_channel(
                tx_full,
                buf_len=buf_len,
                sps=sps,
                sample_rate=SAMPLE_RATE_HZ,
                snr_occ_db=None,
                cfo_hz=-9800.0,
                offset_int=123,
                frac_delay=0.31,
                phase_rad=1.7,
                scale=2048.0,
                rng=rng,
            )
            decoded_full, _ = demodulate(rx_full, sps, SAMPLE_RATE_HZ)
            assert decoded_full == full_frame


def test_scale_invariance_and_energy_dbfs_reference() -> None:
    # energy_dbfs is relative to |x| = 1
    unit_tone = np.exp(1j * np.linspace(0.0, 20.0, 1024))
    _, info_unit = demodulate(unit_tone, 4, SAMPLE_RATE_HZ)
    assert info_unit["energy_dbfs"] == pytest.approx(0.0, abs=1e-6)

    _, info_2048 = demodulate(unit_tone * 2048.0, 4, SAMPLE_RATE_HZ)
    assert info_2048["energy_dbfs"] == pytest.approx(20.0 * math.log10(2048.0), abs=1e-5)

    _, info_small = demodulate(unit_tone * 0.1, 4, SAMPLE_RATE_HZ)
    assert info_small["energy_dbfs"] == pytest.approx(-20.0, abs=1e-6)

    # Scale invariance across wide dynamic range and complex64 input
    rng = np.random.default_rng(202602)
    frame = Frame(link_id=7, kind=3, seq=42, mcs=MCS_16QAM, payload=rng.bytes(120))
    tx = modulate(frame, 4)
    for scale in (1e-200, 1e-6, 1.0, 2048.0, 1e6, 1e200):
        rx = _apply_channel(
            tx,
            buf_len=SLOT_SAMPLES,
            sps=4,
            sample_rate=SAMPLE_RATE_HZ,
            snr_occ_db=25.0,
            cfo_hz=6200.0,
            offset_int=300,
            frac_delay=-0.25,
            phase_rad=2.4,
            scale=scale,
            rng=rng,
        )
        decoded, info = demodulate(rx, 4, SAMPLE_RATE_HZ)
        assert decoded == frame
        assert math.isfinite(info["energy_dbfs"])
        if 1e-4 <= scale <= 1e4:
            decoded_c64, _ = demodulate(rx.astype(np.complex64), 4, SAMPLE_RATE_HZ)
            assert decoded_c64 == frame


def test_all_supported_sps_2_to_16() -> None:
    rng = np.random.default_rng(202609)
    for sps in range(2, 17):
        frame = Frame(link_id=sps, kind=1, seq=sps * 10, mcs=MCS_QPSK, payload=rng.bytes(24))
        tx = modulate(frame, sps)
        assert tx.size == frame_samples(24, MCS_QPSK, sps)
        assert float(np.max(np.abs(tx))) <= 1.0
        rx = _apply_channel(
            tx,
            buf_len=tx.size + 64,
            sps=sps,
            sample_rate=SAMPLE_RATE_HZ,
            snr_occ_db=22.0,
            cfo_hz=9_800.0,
            offset_int=32,
            frac_delay=0.22,
            phase_rad=1.1,
            scale=2048.0,
            rng=rng,
        )
        decoded, _ = demodulate(rx, sps, SAMPLE_RATE_HZ)
        assert decoded == frame


def test_16qam_255b_with_residual_cfo_and_drift() -> None:
    """Verify 16-QAM over full 255-byte payload tracks residual CFO / LO drift."""
    rng = np.random.default_rng(202603)
    ok = 0
    trials = 50
    for i in range(trials):
        frame = Frame(link_id=i & 0xFF, kind=9, seq=i, mcs=MCS_16QAM, payload=rng.bytes(MAX_PAYLOAD))
        tx = modulate(frame, 4)
        offset = int(rng.integers(0, SLOT_SAMPLES - tx.size + 1))
        buf = np.zeros(SLOT_SAMPLES, dtype=np.complex128)
        buf[offset : offset + tx.size] = tx
        t = np.arange(SLOT_SAMPLES, dtype=np.float64) / SAMPLE_RATE_HZ
        cfo0 = float(rng.uniform(-9_500.0, 9_500.0))
        # Add 250 Hz/ms frequency chirp on top of random CFO + 20 dB SNR
        chirp_hz_per_s = 250_000.0 * (1.0 if i % 2 == 0 else -1.0)
        phase_t = 2.0 * math.pi * (cfo0 * t + 0.5 * chirp_hz_per_s * t * t) + float(rng.uniform(0.0, 2.0 * math.pi))
        scale = float(rng.uniform(200.0, 2048.0))
        p_sig = float(np.mean(tx.real * tx.real + tx.imag * tx.imag))
        sigma2 = p_sig * 4 / ((1.0 + RRC_BETA) * (10.0 ** (20.0 / 10.0)))
        noise = (rng.standard_normal(SLOT_SAMPLES) + 1j * rng.standard_normal(SLOT_SAMPLES)) * (
            scale * math.sqrt(sigma2 * 0.5)
        )
        rx = buf * scale * np.exp(1j * phase_t) + noise
        decoded, _ = demodulate(rx, 4, SAMPLE_RATE_HZ)
        if decoded == frame:
            ok += 1
    assert ok >= 49, f"16-QAM 255B with CFO drift: {ok}/{trials}"


def test_snr_sweep_per_mcs_with_cfo_timing_phase_scale() -> None:
    """Measure frame success rate at occupied-band SNR 6/9/12/15/20 dB (>=200 frames each)."""
    rng = np.random.default_rng(202604)
    sps = 4
    n_trials = 300
    snr_grid = (6.0, 9.0, 12.0, 15.0, 20.0)
    configs = (
        (MCS_BPSK, "BPSK", 64),
        (MCS_QPSK, "QPSK", 128),
        (MCS_16QAM, "16QAM", 255),
    )

    results: dict[tuple[int, float], float] = {}
    for mcs, name, pay_len in configs:
        summary_parts = []
        for snr_db in snr_grid:
            ok = 0
            for i in range(n_trials):
                frame = Frame(
                    link_id=i & 0xFF,
                    kind=mcs,
                    seq=i,
                    mcs=mcs,
                    payload=rng.bytes(pay_len),
                )
                tx = modulate(frame, sps)
                max_off = SLOT_SAMPLES - tx.size
                offset = int(rng.integers(0, max_off + 1))
                frac = float(rng.uniform(-0.5, 0.5))
                cfo = float(rng.uniform(-10_000.0, 10_000.0))
                phase = float(rng.uniform(0.0, 2.0 * math.pi))
                scale = float(10.0 ** rng.uniform(0.0, 3.5))
                rx = _apply_channel(
                    tx,
                    buf_len=SLOT_SAMPLES,
                    sps=sps,
                    sample_rate=SAMPLE_RATE_HZ,
                    snr_occ_db=snr_db,
                    cfo_hz=cfo,
                    offset_int=offset,
                    frac_delay=frac,
                    phase_rad=phase,
                    scale=scale,
                    rng=rng,
                )
                decoded, _ = demodulate(rx, sps, SAMPLE_RATE_HZ)
                if decoded == frame:
                    ok += 1
            rate = ok / n_trials
            results[(mcs, snr_db)] = rate
            summary_parts.append(f"{int(snr_db)}dB={100.0 * rate:.1f}%")
        print(f"PHY_SNR_SWEEP {name} ({pay_len}B, sps={sps}): " + ", ".join(summary_parts))

    assert results[(MCS_BPSK, 9.0)] >= 0.99
    assert results[(MCS_QPSK, 12.0)] >= 0.99
    assert results[(MCS_16QAM, 20.0)] >= 0.99


def test_zero_false_frames_pure_noise() -> None:
    rng = np.random.default_rng(202605)
    n_buffers = 2000
    false_frames = 0
    for i in range(n_buffers):
        scale = float(10.0 ** rng.uniform(-2.0, 3.3))
        noise = (rng.standard_normal(SLOT_SAMPLES) + 1j * rng.standard_normal(SLOT_SAMPLES)) * scale
        frame, info = demodulate(noise, 4, SAMPLE_RATE_HZ)
        assert isinstance(info, dict)
        assert "energy_dbfs" in info and math.isfinite(info["energy_dbfs"])
        if frame is not None:
            false_frames += 1
        else:
            assert not (set(info.keys()) - {"energy_dbfs", "snr_db", "cfo_hz", "start_index"})
    assert false_frames == 0


def test_zero_false_frames_truncated_buffers_and_no_header_leak() -> None:
    rng = np.random.default_rng(202606)
    n_buffers = 500
    false_frames = 0
    allowed_info_keys = {"energy_dbfs", "snr_db", "cfo_hz", "start_index"}
    for i in range(n_buffers):
        mcs = (MCS_BPSK, MCS_QPSK, MCS_16QAM)[i % 3]
        pay_len = int(rng.integers(0, 64))
        frame = Frame(link_id=11, kind=22, seq=i, mcs=mcs, payload=rng.bytes(pay_len))
        tx = modulate(frame, 4)
        # Half random cuts anywhere in the frame, half near-end cuts (1..32 samples missing)
        if i < n_buffers // 2:
            keep = int(rng.integers(1, tx.size))
        else:
            keep = tx.size - int(rng.integers(1, min(33, tx.size)))
        offset = SLOT_SAMPLES - keep
        rx = _apply_channel(
            tx[:keep],
            buf_len=SLOT_SAMPLES,
            sps=4,
            sample_rate=SAMPLE_RATE_HZ,
            snr_occ_db=25.0,
            cfo_hz=float(rng.uniform(-10_000.0, 10_000.0)),
            offset_int=offset,
            frac_delay=0.0,
            phase_rad=float(rng.uniform(0.0, 2.0 * math.pi)),
            scale=float(rng.uniform(100.0, 2048.0)),
            rng=rng,
        )
        decoded, info = demodulate(rx, 4, SAMPLE_RATE_HZ)
        if decoded is not None:
            false_frames += 1
        assert "energy_dbfs" in info and math.isfinite(info["energy_dbfs"])
        assert set(info.keys()) <= allowed_info_keys
    assert false_frames == 0

    # Corrupted CRC must also return None without leaking header fields
    frame = Frame(link_id=99, kind=77, seq=1234, mcs=MCS_BPSK, payload=b"secret-payload")
    tx = modulate(frame, 4)
    corrupted = tx.copy()
    # Invert the second half (payload + CRC) while leaving preamble and header intact
    corrupted[corrupted.size // 2 :] *= -1.0
    decoded, info = demodulate(corrupted, 4, SAMPLE_RATE_HZ)
    assert decoded is None
    assert set(info.keys()) == {"energy_dbfs", "snr_db", "cfo_hz", "start_index"}


def test_robustness_fuzz_never_raises() -> None:
    rng = np.random.default_rng(202607)
    valid_tx = modulate(Frame(1, 2, 3, MCS_QPSK, b"payload"), 4)
    with_one_nan = valid_tx.copy()
    with_one_nan[100] = complex(float("nan"), 0.0)
    with_one_inf = valid_tx.copy()
    with_one_inf[200] = complex(0.0, float("inf"))

    weird_inputs = [
        np.array([], dtype=np.complex128),
        np.zeros(1, dtype=np.complex128),
        np.zeros(17, dtype=np.complex128),
        np.zeros(SLOT_SAMPLES, dtype=np.complex128),
        np.full(SLOT_SAMPLES, 123.0 - 456.0j, dtype=np.complex128),
        np.full(SLOT_SAMPLES, float("nan"), dtype=np.complex128),
        np.full(SLOT_SAMPLES, float("inf"), dtype=np.complex128),
        np.full(SLOT_SAMPLES, complex(float("-inf"), float("nan")), dtype=np.complex128),
        np.full(SLOT_SAMPLES, 1e200 + 1e200j, dtype=np.complex128),
        np.full(SLOT_SAMPLES, 1e308 + 1e308j, dtype=np.complex128),
        np.full(SLOT_SAMPLES, 1e-320 + 0j, dtype=np.complex128),
        with_one_nan,
        with_one_inf,
        np.exp(1j * 2.0 * math.pi * 0.13 * np.arange(SLOT_SAMPLES)) * 2048.0,
        np.concatenate([[1e8 + 0j], np.zeros(SLOT_SAMPLES - 1, dtype=np.complex128)]),
        np.ones((32, 32), dtype=np.float32),
        np.arange(100, dtype=np.int16),
        [],
        [1.0, -1.0, 2.0],
        None,
        "bad-iq",
    ]
    for length in (0, 1, 2, 7, 15, 63, 128, 511, 1024, 4096):
        weird_inputs.append(rng.standard_normal(length) + 1j * rng.standard_normal(length))

    for iq in weird_inputs:
        frame, info = demodulate(iq, 4, SAMPLE_RATE_HZ)
        assert frame is None
        assert isinstance(info, dict)
        assert "energy_dbfs" in info
        assert isinstance(info["energy_dbfs"], float)
        assert math.isfinite(info["energy_dbfs"])
        assert info["energy_dbfs"] >= MIN_ENERGY_DBFS

    # Invalid sps / sample_rate must never raise
    for bad_sps, bad_fs in [
        (0, SAMPLE_RATE_HZ),
        (1, SAMPLE_RATE_HZ),
        (17, SAMPLE_RATE_HZ),
        (True, SAMPLE_RATE_HZ),
        ("4", SAMPLE_RATE_HZ),
        (4, 0.0),
        (4, -1.0),
        (4, float("nan")),
        (4, float("inf")),
        (4, None),
        (4, 10**400),
        (4, np.complex128(1.0 + 2.0j)),
    ]:
        frame, info = demodulate(valid_tx, bad_sps, bad_fs)  # type: ignore[arg-type]
        assert frame is None
        assert "energy_dbfs" in info and math.isfinite(info["energy_dbfs"])


def test_demodulate_overflow_and_hostile_coercion_never_raises() -> None:
    valid_tx = modulate(Frame(1, 2, 3, MCS_QPSK, b"payload"), 4)

    class BoomArray:
        def __array__(self, dtype=None):
            raise RuntimeError("hostile __array__")

    for bad_iq in ([10**400], [-(10**400)], BoomArray()):
        frame, info = demodulate(bad_iq, 4, SAMPLE_RATE_HZ)
        assert frame is None
        assert info == {"energy_dbfs": MIN_ENERGY_DBFS}

    for bad_fs in (10**400, -(10**400), np.complex128(2e6 + 1j)):
        frame, info = demodulate(valid_tx, 4, bad_fs)  # type: ignore[arg-type]
        assert frame is None
        assert "energy_dbfs" in info and math.isfinite(info["energy_dbfs"])


def test_demodulate_performance_4096_samples() -> None:
    rng = np.random.default_rng(202608)
    frame = Frame(link_id=5, kind=1, seq=99, mcs=MCS_16QAM, payload=rng.bytes(MAX_PAYLOAD))
    tx = modulate(frame, 4)
    rx_burst = _apply_channel(
        tx,
        buf_len=SLOT_SAMPLES,
        sps=4,
        sample_rate=SAMPLE_RATE_HZ,
        snr_occ_db=20.0,
        cfo_hz=7500.0,
        offset_int=400,
        frac_delay=0.27,
        phase_rad=0.9,
        scale=2048.0,
        rng=rng,
    )
    rx_noise = (rng.standard_normal(SLOT_SAMPLES) + 1j * rng.standard_normal(SLOT_SAMPLES)) * 100.0

    # Warm-up
    dec, _ = demodulate(rx_burst, 4, SAMPLE_RATE_HZ)
    assert dec == frame
    assert demodulate(rx_noise, 4, SAMPLE_RATE_HZ)[0] is None

    burst_ms = []
    for _ in range(100):
        t0 = time.perf_counter()
        demodulate(rx_burst, 4, SAMPLE_RATE_HZ)
        burst_ms.append((time.perf_counter() - t0) * 1000.0)

    noise_ms = []
    for _ in range(100):
        t0 = time.perf_counter()
        demodulate(rx_noise, 4, SAMPLE_RATE_HZ)
        noise_ms.append((time.perf_counter() - t0) * 1000.0)

    med_burst = float(np.median(burst_ms))
    med_noise = float(np.median(noise_ms))
    print(f"PHY_TIMING_4096: burst_median={med_burst:.3f} ms, noise_median={med_noise:.3f} ms")
    assert med_burst < 20.0
    assert med_noise < 20.0


def test_p5_demodulate_fast_path_early_return_and_exact_equivalence(monkeypatch) -> None:
    """P5 regression: no-candidate noise returns early without slow-path scaling or Stage 2; vectors unchanged."""
    from remoterf_device_core.adapters.pluto_fastslot import phy

    slow_calls = {"safe_energy": 0, "sample_symbols": 0, "fine_cfo": 0}
    orig_safe_energy = phy._safe_energy_dbfs
    orig_sample_symbols = phy._sample_symbols
    orig_fine_cfo = phy._fine_cfo_ml

    def spy_safe_energy(arr):
        slow_calls["safe_energy"] += 1
        return orig_safe_energy(arr)

    def spy_sample_symbols(sig, t_first, step, count):
        slow_calls["sample_symbols"] += 1
        return orig_sample_symbols(sig, t_first, step, count)

    def spy_fine_cfo(u):
        slow_calls["fine_cfo"] += 1
        return orig_fine_cfo(u)

    monkeypatch.setattr(phy, "_safe_energy_dbfs", spy_safe_energy)
    monkeypatch.setattr(phy, "_sample_symbols", spy_sample_symbols)
    monkeypatch.setattr(phy, "_fine_cfo_ml", spy_fine_cfo)

    rng = np.random.default_rng(202612)
    # 1. Pure white noise (normal scale) below the Schmidl-Cox threshold and all-zeros
    # must take the fast path (no _safe_energy_dbfs, no Stage 2).
    h = phy._RRC_FILTERS[4]
    d_lag, w_len = 16, 96
    n_m = SLOT_SAMPLES - d_lag - w_len + 1
    checked_below = 0
    for _ in range(50):
        scale = float(10.0 ** rng.uniform(-2.0, 3.3))
        noise = (rng.standard_normal(SLOT_SAMPLES) + 1j * rng.standard_normal(SLOT_SAMPLES)) * scale
        # Check whether this noise realization truly has no Schmidl-Cox candidate >= threshold.
        y_ref = np.convolve(noise / np.max(np.abs(noise)), h, mode="same")
        prod_ref = y_ref[d_lag:] * np.conj(y_ref[:-d_lag])
        cs_p_ref = np.concatenate([[0.0j], np.cumsum(prod_ref)])
        pw_ref = cs_p_ref[w_len : w_len + n_m] - cs_p_ref[:n_m]
        cs_e_ref = np.concatenate([[0.0], np.cumsum(y_ref.real**2 + y_ref.imag**2)])
        r_ref = 0.5 * (
            (cs_e_ref[w_len : w_len + n_m] - cs_e_ref[:n_m])
            + (cs_e_ref[d_lag + w_len : d_lag + w_len + n_m] - cs_e_ref[d_lag : d_lag + n_m])
        )
        max_m = float(np.max((pw_ref.real**2 + pw_ref.imag**2) / np.maximum(r_ref**2, 1e-30)))
        before_stage2 = slow_calls["sample_symbols"]

        frame, info = demodulate(noise, 4, SAMPLE_RATE_HZ)
        assert frame is None
        assert set(info.keys()) == {"energy_dbfs"}
        expected_db = max(MIN_ENERGY_DBFS, 10.0 * math.log10(float(np.mean(noise.real**2 + noise.imag**2))))
        assert info["energy_dbfs"] == pytest.approx(expected_db, abs=1e-9)
        if max_m < phy._SC_METRIC_THRESH:
            checked_below += 1
            assert slow_calls["sample_symbols"] == before_stage2

    assert checked_below >= 45
    z_frame, z_info = demodulate(np.zeros(SLOT_SAMPLES, dtype=np.complex128), 4, SAMPLE_RATE_HZ)
    assert z_frame is None and z_info == {"energy_dbfs": MIN_ENERGY_DBFS}
    assert slow_calls["safe_energy"] == 0

    # 2. Restored helpers still decode every MCS / extreme scale / impaired vector identically.
    monkeypatch.undo()
    vectors = [
        (MCS_BPSK, 4, 64, 10.0, -7200.0, 211, 0.23, 0.7, 2048.0),
        (MCS_QPSK, 4, 128, 14.0, 8400.0, 505, -0.37, 2.1, 1.0),
        (MCS_16QAM, 4, MAX_PAYLOAD, 22.0, -9100.0, 333, 0.19, 4.3, 1e-6),
        (MCS_16QAM, 4, 96, 24.0, 6100.0, 120, -0.11, 1.5, 1e-200),
        (MCS_QPSK, 8, 48, 18.0, -4500.0, 64, 0.41, 3.2, 1e200),
        (MCS_BPSK, 2, 32, 12.0, 5000.0, 18, 0.0, 0.4, 512.0),
    ]
    for idx, (mcs, sps, plen, snr_db, cfo_hz, offset, frac, phase, scale) in enumerate(vectors):
        f_tx = Frame(link_id=idx + 1, kind=mcs, seq=100 + idx, mcs=mcs, payload=rng.bytes(plen))
        tx = modulate(f_tx, sps)
        buf_len = max(SLOT_SAMPLES, offset + tx.size + 64)
        rx = _apply_channel(
            tx,
            buf_len=buf_len,
            sps=sps,
            sample_rate=SAMPLE_RATE_HZ,
            snr_occ_db=snr_db,
            cfo_hz=cfo_hz,
            offset_int=offset,
            frac_delay=frac,
            phase_rad=phase,
            scale=scale,
            rng=rng,
        )
        decoded, info = demodulate(rx, sps, SAMPLE_RATE_HZ)
        assert decoded == f_tx
        assert set(info.keys()) == {"energy_dbfs", "snr_db", "cfo_hz", "start_index"}
        assert abs(info["start_index"] - offset) <= 1
        cfo_tol_hz = (SAMPLE_RATE_HZ / sps) * 0.0015  # 0.15% of symbol rate at 10-24 dB SNR
        assert abs(info["cfo_hz"] - cfo_hz) < cfo_tol_hz
        assert math.isfinite(info["snr_db"]) and info["snr_db"] > snr_db - 4.0
