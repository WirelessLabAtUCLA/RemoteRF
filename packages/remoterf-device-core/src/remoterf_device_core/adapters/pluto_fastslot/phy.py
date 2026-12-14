"""Built-in burst PHY for the pluto_fastslot closed_loop profile.

Pure NumPy + stdlib, deterministic, and stateless. Implements RRC-shaped burst
framing (BPSK/QPSK/16-QAM) with a two-part BPSK preamble for timing and CFO
acquisition, single-tap channel equalization, 2nd-order decision-directed phase
tracking, and CRC-16/CCITT-FALSE integrity checking.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import struct

import numpy as np
from numpy.lib.stride_tricks import as_strided

__all__ = [
    "MCS_BPSK",
    "MCS_QPSK",
    "MCS_16QAM",
    "MAX_PAYLOAD",
    "MIN_SPS",
    "MAX_SPS",
    "RRC_BETA",
    "MIN_ENERGY_DBFS",
    "Frame",
    "crc16_ccitt",
    "frame_samples",
    "modulate",
    "demodulate",
]

MCS_BPSK, MCS_QPSK, MCS_16QAM = 0, 1, 2
MAX_PAYLOAD = 255
MIN_SPS = 2
MAX_SPS = 16
RRC_BETA = 0.35
MIN_ENERGY_DBFS = -120.0

_RRC_SPAN = 6  # +-3 symbols -> 6*sps + 1 taps (>= 38.6 dB SIR across sps 2..16, 48.3 dB at sps=4)
_N_STS = 32
_N_LTS = 32
_N_PRE = _N_STS + _N_LTS
_N_HDR_BYTES = 6
_N_HDR_BITS = _N_HDR_BYTES * 8
_N_CRC_BYTES = 2

_BITS_PER_SYM: dict[int, int] = {
    MCS_BPSK: 1,
    MCS_QPSK: 2,
    MCS_16QAM: 4,
}

_INV_SQRT2 = 1.0 / math.sqrt(2.0)
_INV_SQRT10 = 1.0 / math.sqrt(10.0)
_QAM16_LEVELS = np.array([-3.0, -1.0, 3.0, 1.0], dtype=np.float64) * _INV_SQRT10
_QAM16_LEVELS.setflags(write=False)

# Two-part DC-balanced BPSK preamble:
# - STS: 8 repeats of [+1, +1, -1, -1] (32 symbols). Lag-4 autocorrelation gives
#   CFO-invariant detection and unambiguous CFO range +-Rs/8 (+-62.5 kHz at 2 MS/s sps=4,
#   +-31.25 kHz at sps=8, +-15.625 kHz at sps=16); lag-16 unwrapping sharpens coarse CFO 4x.
# - LTS: 32-symbol DC-balanced low-sidelobe sequence (max sidelobe 6/32 across STS+LTS).
_STS = np.tile(np.array([1.0, 1.0, -1.0, -1.0], dtype=np.float64), 8)
_STS.setflags(write=False)
_LTS = np.array(
    [
        -1.0, 1.0, -1.0, -1.0, 1.0, 1.0, -1.0, 1.0,
        -1.0, -1.0, -1.0, 1.0, -1.0, 1.0, 1.0, 1.0,
        -1.0, 1.0, 1.0, -1.0, 1.0, -1.0, 1.0, 1.0,
        -1.0, -1.0, -1.0, 1.0, 1.0, 1.0, -1.0, -1.0,
    ],
    dtype=np.float64,
)
_LTS.setflags(write=False)
_LTS_C128 = np.ascontiguousarray(_LTS, dtype=np.complex128)
_LTS_C128.setflags(write=False)
_PREAMBLE = np.concatenate([_STS, _LTS])
_PREAMBLE.setflags(write=False)

_INTERP_M_FLOAT = np.arange(-3, 5, dtype=np.float64)
_INTERP_M_FLOAT.setflags(write=False)
_INTERP_M_INT = np.arange(-3, 5, dtype=np.intp)
_INTERP_M_INT.setflags(write=False)

_K_PRE = np.arange(_N_PRE, dtype=np.float64)
_K_PRE.setflags(write=False)
_K_PRE_SQ = _K_PRE * _K_PRE
_K_PRE_SQ.setflags(write=False)
_K_PRE_MAT = np.ascontiguousarray(
    np.vstack([np.ones(_N_PRE, dtype=np.complex128), _K_PRE, _K_PRE_SQ]),
    dtype=np.complex128,
)
_K_PRE_MAT.setflags(write=False)

_SC_METRIC_THRESH = 0.30
# Prefilter factor for |P|^2 >= 0.25 * thresh * (E0 + E1)^2 (1e-12 slack avoids boundary rounding mismatch).
_SC_PREFILTER_SCALE = 0.25 * _SC_METRIC_THRESH * (1.0 - 1e-12)
_PRE_RHO_THRESH = 0.35
_MAX_CANDIDATES = 6


def _build_crc16_table() -> tuple[int, ...]:
    table: list[int] = []
    for byte in range(256):
        crc = byte << 8
        for _ in range(8):
            if crc & 0x8000:
                crc = ((crc << 1) ^ 0x1021) & 0xFFFF
            else:
                crc = (crc << 1) & 0xFFFF
        table.append(crc)
    return tuple(table)


_CRC16_TABLE: tuple[int, ...] = _build_crc16_table()


def crc16_ccitt(data: bytes) -> int:
    """Compute CRC-16/CCITT-FALSE (poly 0x1021, init 0xFFFF, no reflection/xorout)."""
    crc = 0xFFFF
    table = _CRC16_TABLE
    for byte in data:
        crc = ((crc << 8) & 0xFFFF) ^ table[((crc >> 8) ^ byte) & 0xFF]
    return crc


def _build_scrambler(n_bits: int) -> np.ndarray:
    """Deterministic additive 7-bit LFSR sequence (x^7 + x^4 + 1, seed 0x7F)."""
    state = 0x7F
    out = np.empty(n_bits, dtype=np.uint8)
    for i in range(n_bits):
        fb = ((state >> 6) ^ (state >> 3)) & 1
        out[i] = fb
        state = ((state << 1) | fb) & 0x7F
    out.setflags(write=False)
    return out


_SCRAMBLE_HDR = _build_scrambler(_N_HDR_BITS)
_SCRAMBLE_PAY = _build_scrambler((MAX_PAYLOAD + _N_CRC_BYTES) * 8)


def _build_rrc_filter(sps: int) -> np.ndarray:
    """Unit-energy root-raised-cosine impulse response (beta=0.35, span=6 symbols)."""
    n_taps = _RRC_SPAN * sps + 1
    t = (np.arange(n_taps, dtype=np.float64) - 0.5 * (n_taps - 1)) / sps
    h = np.empty(n_taps, dtype=np.float64)
    beta = RRC_BETA
    for i, ti in enumerate(t):
        if abs(ti) < 1e-12:
            h[i] = 1.0 + beta * (4.0 / math.pi - 1.0)
        elif abs(abs(4.0 * beta * ti) - 1.0) < 1e-12:
            h[i] = (beta / math.sqrt(2.0)) * (
                (1.0 + 2.0 / math.pi) * math.sin(math.pi / (4.0 * beta))
                + (1.0 - 2.0 / math.pi) * math.cos(math.pi / (4.0 * beta))
            )
        else:
            num = (
                math.sin(math.pi * ti * (1.0 - beta))
                + 4.0 * beta * ti * math.cos(math.pi * ti * (1.0 + beta))
            )
            den = math.pi * ti * (1.0 - (4.0 * beta * ti) ** 2)
            h[i] = num / den
    h /= math.sqrt(float(np.dot(h, h)))
    h.setflags(write=False)
    return h


_RRC_FILTERS: tuple[np.ndarray | None, ...] = tuple(
    _build_rrc_filter(sps) if MIN_SPS <= sps <= MAX_SPS else None
    for sps in range(MAX_SPS + 1)
)


def _as_readonly_c128(arr: np.ndarray | None) -> np.ndarray | None:
    if arr is None:
        return None
    out = np.ascontiguousarray(arr, dtype=np.complex128)
    out.setflags(write=False)
    return out


_RRC_FILTERS_C128: tuple[np.ndarray | None, ...] = tuple(
    _as_readonly_c128(h) for h in _RRC_FILTERS
)
_MIN_FRAME_SAMPLES: tuple[int, ...] = tuple(
    (_N_PRE + _N_HDR_BITS + ((_N_CRC_BYTES * 8) // _BITS_PER_SYM[MCS_16QAM]) + _RRC_SPAN) * sps
    if MIN_SPS <= sps <= MAX_SPS
    else 0
    for sps in range(MAX_SPS + 1)
)


@dataclass(frozen=True)
class Frame:
    """Burst PHY frame container."""

    link_id: int  # 0..255
    kind: int  # 0..255
    seq: int  # 0..65535
    mcs: int  # MCS_*
    payload: bytes  # len <= MAX_PAYLOAD


def _validate_int_range(value: object, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, np.integer)):
        raise ValueError(f"{name} must be an integer")
    ival = int(value)
    if ival < lo or ival > hi:
        raise ValueError(f"{name} must be in {lo}..{hi}, got {ival}")
    return ival


def _validate_mcs(mcs: object) -> int:
    ival = _validate_int_range(mcs, "mcs", MCS_BPSK, MCS_16QAM)
    return ival


def _validate_sps(sps: object) -> int:
    return _validate_int_range(sps, "sps", MIN_SPS, MAX_SPS)


def frame_samples(payload_len: int, mcs: int, sps: int) -> int:
    """Return exact TX sample length (including RRC filter tails) for a frame."""
    plen = _validate_int_range(payload_len, "payload_len", 0, MAX_PAYLOAD)
    mcs_i = _validate_mcs(mcs)
    sps_i = _validate_sps(sps)
    bps = _BITS_PER_SYM[mcs_i]
    n_pay_syms = ((plen + _N_CRC_BYTES) * 8) // bps
    n_syms = _N_PRE + _N_HDR_BITS + n_pay_syms
    return (n_syms + _RRC_SPAN) * sps_i


def _bits_to_symbols(bits: np.ndarray, mcs: int) -> np.ndarray:
    if mcs == MCS_BPSK:
        return (2.0 * bits - 1.0).astype(np.complex128)
    if mcs == MCS_QPSK:
        b = bits.reshape(-1, 2)
        i_val = 2.0 * b[:, 0] - 1.0
        q_val = 2.0 * b[:, 1] - 1.0
        return (i_val + 1j * q_val) * _INV_SQRT2
    b = bits.reshape(-1, 4)
    i_idx = (b[:, 0] << 1) | b[:, 1]
    q_idx = (b[:, 2] << 1) | b[:, 3]
    return _QAM16_LEVELS[i_idx] + 1j * _QAM16_LEVELS[q_idx]


def modulate(frame: Frame, sps: int) -> np.ndarray:
    """Modulate a Frame into RRC-shaped complex128 baseband samples with peak |x| <= 1.0."""
    if not isinstance(frame, Frame):
        raise ValueError("frame must be a Frame instance")
    link_id = _validate_int_range(frame.link_id, "link_id", 0, 255)
    kind = _validate_int_range(frame.kind, "kind", 0, 255)
    seq = _validate_int_range(frame.seq, "seq", 0, 65535)
    mcs = _validate_mcs(frame.mcs)
    if not isinstance(frame.payload, bytes):
        raise ValueError("payload must be bytes")
    pay_len = len(frame.payload)
    if pay_len > MAX_PAYLOAD:
        raise ValueError(f"payload length must be <= {MAX_PAYLOAD}, got {pay_len}")
    sps_i = _validate_sps(sps)

    hdr_bytes = struct.pack("<BBHBB", link_id, kind, seq, mcs, pay_len)
    crc = crc16_ccitt(hdr_bytes + frame.payload)
    pay_crc_bytes = frame.payload + struct.pack("<H", crc)

    hdr_bits = np.unpackbits(np.frombuffer(hdr_bytes, dtype=np.uint8)) ^ _SCRAMBLE_HDR
    n_pay_bits = len(pay_crc_bytes) * 8
    pay_bits = (
        np.unpackbits(np.frombuffer(pay_crc_bytes, dtype=np.uint8))
        ^ _SCRAMBLE_PAY[:n_pay_bits]
    )

    hdr_syms = _bits_to_symbols(hdr_bits, MCS_BPSK)
    pay_syms = _bits_to_symbols(pay_bits, mcs)
    syms = np.concatenate([_PREAMBLE.astype(np.complex128), hdr_syms, pay_syms])

    up = np.zeros(syms.size * sps_i, dtype=np.complex128)
    up[::sps_i] = syms
    h = _RRC_FILTERS[sps_i]
    assert h is not None
    tx = np.convolve(up, h, mode="full").astype(np.complex128, copy=False)

    peak = float(np.max(np.abs(tx)))
    if peak > 0.0:
        # Leave 1e-9 headroom so floating-point rounding never yields peak > 1.0.
        tx *= (1.0 - 1e-9) / peak
    return tx


def _safe_energy_dbfs(arr: np.ndarray) -> tuple[float, float, np.ndarray | None]:
    """Compute finite energy_dbfs (relative to |x|=1) and peak-normalized copy if finite."""
    if arr.size == 0:
        return MIN_ENERGY_DBFS, 0.0, None
    re = arr.real
    im = arr.imag
    finite_mask = np.isfinite(re) & np.isfinite(im)
    all_finite = bool(np.all(finite_mask))
    if not all_finite:
        if not bool(np.any(finite_mask)):
            return MIN_ENERGY_DBFS, 0.0, None
        sub = arr[finite_mask]
        max_abs = float(max(np.max(np.abs(sub.real)), np.max(np.abs(sub.imag))))
        if max_abs <= 0.0 or not math.isfinite(max_abs):
            return MIN_ENERGY_DBFS, 0.0, None
        norm_re = sub.real / max_abs
        norm_im = sub.imag / max_abs
        mean_p = float(np.mean(norm_re * norm_re + norm_im * norm_im))
        if not math.isfinite(mean_p) or mean_p <= 0.0:
            return MIN_ENERGY_DBFS, 0.0, None
        energy = 10.0 * math.log10(mean_p) + 20.0 * math.log10(max_abs)
        return float(max(MIN_ENERGY_DBFS, energy)), max_abs, None

    max_abs = float(max(np.max(np.abs(re)), np.max(np.abs(im))))
    if max_abs <= 0.0 or not math.isfinite(max_abs):
        return MIN_ENERGY_DBFS, 0.0, None
    scaled_re = re / max_abs
    scaled_im = im / max_abs
    if not bool(np.all(np.isfinite(scaled_re) & np.isfinite(scaled_im))):
        return MIN_ENERGY_DBFS, max_abs, None
    mean_p = float(np.mean(scaled_re * scaled_re + scaled_im * scaled_im))
    if not math.isfinite(mean_p) or mean_p <= 0.0:
        return MIN_ENERGY_DBFS, max_abs, None
    energy = 10.0 * math.log10(mean_p) + 20.0 * math.log10(max_abs)
    scaled = scaled_re + 1j * scaled_im
    return float(max(MIN_ENERGY_DBFS, energy)), max_abs, scaled


def _sample_symbols(sig: np.ndarray, t_first: float, step: int, count: int) -> np.ndarray:
    """Sample `count` symbols spaced by `step` starting at fractional index `t_first`."""
    base = math.floor(t_first)
    delta = t_first - base
    n = sig.size
    if delta < 1e-4:
        if base >= 0 and base + (count - 1) * step < n:
            return sig[base : base + count * step : step]
        idx = np.clip(base + np.arange(count, dtype=np.intp) * step, 0, n - 1)
        return sig[idx]
    if delta > 1.0 - 1e-4:
        b1 = base + 1
        if b1 >= 0 and b1 + (count - 1) * step < n:
            return sig[b1 : b1 + count * step : step]
        idx = np.clip(b1 + np.arange(count, dtype=np.intp) * step, 0, n - 1)
        return sig[idx]
    pi = math.pi
    sin = math.sin
    cos = math.cos
    w_list = [0.0] * 8
    w_sum = 0.0
    for i in range(8):
        px = pi * (delta - (i - 3))
        val = (sin(px) / px) * (0.5 * (1.0 + cos(0.25 * px)))
        w_list[i] = val
        w_sum += val
    inv_sum = 1.0 / w_sum
    w = np.array([v * inv_sum for v in w_list], dtype=np.complex128)
    lo = base - 3
    hi = base + (count - 1) * step + 4
    if lo >= 0 and hi < n:
        s0 = sig.strides[0]
        view = as_strided(sig[lo:], shape=(count, 8), strides=(step * s0, s0))
        return view @ w
    centers = base + np.arange(count, dtype=np.intp) * step
    tap_idx = np.clip(centers[:, None] + _INTERP_M_INT[None, :], 0, n - 1)
    return sig[tap_idx] @ w


def _fine_cfo_ml(u: np.ndarray) -> float:
    """ML frequency offset estimate (rad/symbol) from modulation-wiped preamble symbols."""
    half = _N_PRE // 2
    p_half = np.vdot(u[:half], u[half:])
    w = math.atan2(p_half.imag, p_half.real) / half
    k = _K_PRE
    k_mat = _K_PRE_MAT
    for _ in range(3):
        e = u * np.exp(-1j * w * k)
        s0, s1, s2 = k_mat @ e
        # F(w) = |s0(w)|^2, ds0/dw = -j*s1, d2s0/dw2 = -s2
        g1 = 2.0 * (s0.real * s1.imag - s0.imag * s1.real)
        g2 = 2.0 * (
            (s1.real * s1.real + s1.imag * s1.imag)
            - (s0.real * s2.real + s0.imag * s2.imag)
        )
        if g2 < -1e-12:
            step = -g1 / g2
            if abs(step) < 0.05:
                w += step
    return w


def _demod_dd_pll(
    syms: np.ndarray, mcs: int, phase: float, freq: float
) -> tuple[np.ndarray, float, float]:
    """2nd-order decision-directed PLL with Gray demapping."""
    n = syms.size
    re_list = syms.real.tolist()
    im_list = syms.imag.tolist()
    cos = math.cos
    sin = math.sin
    if mcs == MCS_BPSK:
        bits = bytearray(n)
        alpha, beta = 0.04, 0.0008
        for k in range(n):
            c = cos(phase)
            s = sin(phase)
            vr = re_list[k]
            vi = im_list[k]
            re = vr * c + vi * s
            im = vi * c - vr * s
            if re >= 0.0:
                bits[k] = 1
                err = im
            else:
                err = -im
            if err > 0.7:
                err = 0.7
            elif err < -0.7:
                err = -0.7
            freq += beta * err
            phase += freq + alpha * err
        return np.frombuffer(bits, dtype=np.uint8), phase, freq

    if mcs == MCS_QPSK:
        bits = bytearray(2 * n)
        alpha, beta = 0.04, 0.0008
        inv_s2 = _INV_SQRT2
        idx2 = 0
        for k in range(n):
            c = cos(phase)
            s = sin(phase)
            vr = re_list[k]
            vi = im_list[k]
            re = vr * c + vi * s
            im = vi * c - vr * s
            if re >= 0.0:
                bits[idx2] = 1
                di = inv_s2
            else:
                di = -inv_s2
            if im >= 0.0:
                bits[idx2 + 1] = 1
                dq = inv_s2
            else:
                dq = -inv_s2
            idx2 += 2
            err = im * di - re * dq
            if err > 0.7:
                err = 0.7
            elif err < -0.7:
                err = -0.7
            freq += beta * err
            phase += freq + alpha * err
        return np.frombuffer(bits, dtype=np.uint8), phase, freq

    # MCS_16QAM
    bits = bytearray(4 * n)
    alpha, beta = 0.035, 0.0007
    thresh = 2.0 * _INV_SQRT10
    l1 = _INV_SQRT10
    l3 = 3.0 * _INV_SQRT10
    idx4 = 0
    for k in range(n):
        c = cos(phase)
        s = sin(phase)
        vr = re_list[k]
        vi = im_list[k]
        re = vr * c + vi * s
        im = vi * c - vr * s
        if re < 0.0:
            if re < -thresh:
                di = -l3
            else:
                bits[idx4 + 1] = 1
                di = -l1
        else:
            bits[idx4] = 1
            if re > thresh:
                di = l3
            else:
                bits[idx4 + 1] = 1
                di = l1

        if im < 0.0:
            if im < -thresh:
                dq = -l3
            else:
                bits[idx4 + 3] = 1
                dq = -l1
        else:
            bits[idx4 + 2] = 1
            if im > thresh:
                dq = l3
            else:
                bits[idx4 + 3] = 1
                dq = l1
        idx4 += 4

        err = im * di - re * dq
        if err > 0.5:
            err = 0.5
        elif err < -0.5:
            err = -0.5
        freq += beta * err
        phase += freq + alpha * err
    return np.frombuffer(bits, dtype=np.uint8), phase, freq


def demodulate(iq, sps: int, sample_rate: float) -> tuple[Frame | None, dict]:
    """Demodulate a burst frame from complex IQ samples.

    Never raises on arbitrary input. The returned info dict always contains
    ``energy_dbfs`` (float, relative to ``|x| = 1``), and when a preamble is
    detected also contains ``snr_db``, ``cfo_hz``, and ``start_index``.
    A ``Frame`` is returned only when CRC-16 passes; otherwise ``None`` is
    returned without leaking header fields.
    """
    if (
        type(iq) is np.ndarray
        and iq.dtype == np.complex128
        and iq.ndim == 1
        and iq.flags.c_contiguous
    ):
        arr = iq
    else:
        try:
            arr = np.ascontiguousarray(iq, dtype=np.complex128).ravel()
        except Exception:
            return None, {"energy_dbfs": MIN_ENERGY_DBFS}

    n = arr.size
    if n == 0:
        return None, {"energy_dbfs": MIN_ENERGY_DBFS}

    # Fast single-pass energy + finiteness check for normal finite scales; avoids
    # extra passes and peak-normalization copy on the no-candidate fast path.
    f_arr = arr.view(np.float64)
    total_p = float(np.dot(f_arr, f_arr))
    if 1e-80 < total_p < 1e80:
        energy_dbfs = max(MIN_ENERGY_DBFS, 10.0 * math.log10(total_p / n))
        scaled: np.ndarray | None = None
        work_sig = arr
    elif total_p == 0.0 and float(f_arr.max()) == 0.0 and float(f_arr.min()) == 0.0:
        return None, {"energy_dbfs": MIN_ENERGY_DBFS}
    else:
        energy_dbfs, _, scaled = _safe_energy_dbfs(arr)
        if scaled is None:
            return None, {"energy_dbfs": energy_dbfs}
        work_sig = scaled

    # Validate receiver parameters without raising.
    if type(sps) is int:
        sps_i = sps
    elif isinstance(sps, bool) or not isinstance(sps, (int, np.integer)):
        return None, {"energy_dbfs": energy_dbfs}
    else:
        try:
            sps_i = int(sps)
        except Exception:
            return None, {"energy_dbfs": energy_dbfs}
    if sps_i < MIN_SPS or sps_i > MAX_SPS:
        return None, {"energy_dbfs": energy_dbfs}

    if type(sample_rate) is float:
        fs = sample_rate
    elif type(sample_rate) is int:
        try:
            fs = float(sample_rate)
        except OverflowError:
            return None, {"energy_dbfs": energy_dbfs}
    elif isinstance(sample_rate, (bool, complex, np.complexfloating)) or not isinstance(
        sample_rate, (int, float, np.integer, np.floating)
    ):
        return None, {"energy_dbfs": energy_dbfs}
    else:
        try:
            fs = float(sample_rate)
        except (TypeError, ValueError, OverflowError):
            return None, {"energy_dbfs": energy_dbfs}
    if not math.isfinite(fs) or fs <= 0.0:
        return None, {"energy_dbfs": energy_dbfs}

    if n < _MIN_FRAME_SAMPLES[sps_i]:
        return None, {"energy_dbfs": energy_dbfs}

    h_c128 = _RRC_FILTERS_C128[sps_i]
    assert h_c128 is not None
    half_len = (_RRC_SPAN // 2) * sps_i

    # Stage 1: RRC matched filter (symmetric real filter -> correlate == convolve) +
    # CFO-invariant Schmidl-Cox STS detection with division-free early exit.
    y = np.correlate(work_sig, h_c128, mode="same")
    d_lag = 4 * sps_i
    w_len = 24 * sps_i
    n_m = n - d_lag - w_len + 1
    if n_m <= 0:
        return None, {"energy_dbfs": energy_dbfs}

    yf = y.view(np.float64).reshape(n, 2)
    sq = yf * yf
    cs_e = np.empty(n + 1, dtype=np.float64)
    cs_e[0] = 0.0
    np.add(sq[:, 0], sq[:, 1], out=cs_e[1:])
    np.cumsum(cs_e[1:], out=cs_e[1:])

    cs_p = np.empty(n - d_lag + 1, dtype=np.complex128)
    cs_p[0] = 0.0
    np.conjugate(y[:-d_lag], out=cs_p[1:])
    cs_p[1:] *= y[d_lag:]
    np.cumsum(cs_p[1:], out=cs_p[1:])
    p_win = cs_p[w_len : w_len + n_m] - cs_p[:n_m]

    e0 = cs_e[w_len : w_len + n_m] - cs_e[:n_m]
    e1 = cs_e[d_lag + w_len : d_lag + w_len + n_m] - cs_e[d_lag : d_lag + n_m]
    rhs = e0 + e1
    rhs *= rhs
    rhs *= _SC_PREFILTER_SCALE

    pf = p_win.view(np.float64).reshape(n_m, 2)
    psq2 = sq[:n_m]
    np.multiply(pf, pf, out=psq2)
    p_sq = np.add(psq2[:, 0], psq2[:, 1])

    above = p_sq >= rhs
    if not bool(above.any()):
        return None, {"energy_dbfs": energy_dbfs}

    total_e = float(cs_e[-1])
    if scaled is not None:
        r_floor = max(1e-12, 1e-11 * total_e)
    elif total_e >= 0.1 * total_p:
        r_floor = 1e-11 * total_e
    else:
        max_abs = max(abs(float(f_arr.min())), abs(float(f_arr.max())))
        r_floor = max(1e-12 * max_abs * max_abs, 1e-11 * total_e)

    above &= e0 >= r_floor
    above &= e1 >= r_floor
    if not bool(above.any()):
        return None, {"energy_dbfs": energy_dbfs}

    hit_idx = np.flatnonzero(above)
    r_hit = 0.5 * (e0[hit_idx] + e1[hit_idx])
    m_hit = p_sq[hit_idx] / (r_hit * r_hit)
    keep = m_hit >= _SC_METRIC_THRESH
    if not bool(keep.any()):
        return None, {"energy_dbfs": energy_dbfs}
    if not bool(keep.all()):
        hit_idx = hit_idx[keep]
        m_hit = m_hit[keep]

    # Select top non-overlapping peaks above threshold (exact tie-break by lowest index).
    candidates: list[int] = []
    suppress = 24 * sps_i
    work_m = m_hit.copy()
    for _ in range(_MAX_CANDIDATES):
        pos = int(np.argmax(work_m))
        if float(work_m[pos]) < _SC_METRIC_THRESH:
            break
        idx = int(hit_idx[pos])
        candidates.append(idx)
        work_m[np.abs(hit_idx - idx) <= suppress] = 0.0

    # Normalize only after at least one preamble candidate crosses threshold.
    if scaled is None:
        max_abs = max(abs(float(f_arr.min())), abs(float(f_arr.max())))
        scaled = arr * (1.0 / max_abs)

    best_pre_info: dict | None = None
    best_rho = -1.0
    d16 = 16 * sps_i

    for n_peak in candidates:
        # Stage 2a: Coarse CFO from lag-4, unwrapped and refined with lag-16.
        p_pk = p_win[n_peak]
        w_c4 = math.atan2(p_pk.imag, p_pk.real) / d_lag
        n0 = max(0, n_peak - 2 * sps_i)
        n1 = min(n - d16, n0 + d16)
        if n1 - n0 >= 8 * sps_i:
            p16 = np.vdot(y[n0:n1], y[n0 + d16 : n1 + d16])
            if p16.real * p16.real + p16.imag * p16.imag > 0.0:
                phi16_pred = w_c4 * d16
                phi16_meas = math.atan2(p16.imag, p16.real)
                dphi = (phi16_meas - phi16_pred + math.pi) % (2.0 * math.pi) - math.pi
                w_coarse = (phi16_pred + dphi) / d16
            else:
                w_coarse = w_c4
        else:
            w_coarse = w_c4

        # Stage 2b: Derotate local preamble region by coarse CFO and correlate LTS.
        t_sts0_est = n_peak - 2 * sps_i
        t_lts0_est = t_sts0_est + _N_STS * sps_i
        search_rad = 12 * sps_i
        win_lo = max(_N_STS * sps_i, t_lts0_est - search_rad)
        win_hi = min(n - (_N_LTS - 1) * sps_i - 1, t_lts0_est + search_rad)
        if win_hi < win_lo:
            continue

        s_lo = max(0, win_lo - _N_STS * sps_i - half_len - 4)
        s_hi = min(n, win_hi + (_N_LTS - 1) * sps_i + half_len + 5)
        seg = scaled[s_lo:s_hi]
        idx_rel = np.arange(s_hi - s_lo, dtype=np.float64)
        z = np.correlate(seg * np.exp(-1j * w_coarse * idx_rel), h_c128, mode="same")

        n_off = win_hi - win_lo + 1
        z_lts = as_strided(
            z[win_lo - s_lo :],
            shape=(n_off, _N_LTS),
            strides=(z.strides[0], sps_i * z.strides[0]),
        )
        corr = z_lts @ _LTS_C128
        abs_corr = np.abs(corr)
        m_pk = int(np.argmax(abs_corr))
        if 0 < m_pk < abs_corr.size - 1:
            ym = float(abs_corr[m_pk - 1])
            y0 = float(abs_corr[m_pk])
            yp = float(abs_corr[m_pk + 1])
            denom = ym - 2.0 * y0 + yp
            delta = 0.5 * (ym - yp) / denom if denom < -1e-12 else 0.0
            delta = max(-0.5, min(0.5, delta))
        else:
            delta = 0.0

        t_lts0 = (win_lo + m_pk) + delta
        t_sym0 = t_lts0 - _N_STS * sps_i
        t_start = t_sym0 - half_len
        if t_sym0 < 0.0 or t_sym0 + (_N_PRE - 1) * sps_i > n - 1:
            continue

        # Stage 2c: Full 64-symbol preamble check, ML fine CFO, channel, SNR.
        y_pre = _sample_symbols(z, t_sym0 - s_lo, sps_i, _N_PRE)
        u = y_pre * _PREAMBLE
        dw = _fine_cfo_ml(u)
        u_corr = u * np.exp(-1j * dw * _K_PRE)
        h_hat = np.mean(u_corr)
        h_pow = float(h_hat.real * h_hat.real + h_hat.imag * h_hat.imag)
        pre_pow = float(np.mean(y_pre.real * y_pre.real + y_pre.imag * y_pre.imag))
        rho = h_pow / (pre_pow + 1e-30)
        if rho < _PRE_RHO_THRESH:
            continue

        w_total = w_coarse + dw / sps_i
        cfo_hz = float(w_total * fs / (2.0 * math.pi))
        resid = u_corr - h_hat
        noise_var = float(np.sum(resid.real * resid.real + resid.imag * resid.imag)) / (_N_PRE - 2)
        sig_pow = max(0.0, h_pow - noise_var / _N_PRE)
        if noise_var <= 1e-15 * max(sig_pow, 1e-30):
            snr_db = 60.0
        elif sig_pow <= 0.0:
            snr_db = -30.0
        else:
            snr_db = float(10.0 * math.log10(sig_pow / noise_var))

        pre_info = {
            "energy_dbfs": energy_dbfs,
            "snr_db": snr_db,
            "cfo_hz": cfo_hz,
            "start_index": max(0, int(round(t_start))),
        }
        if rho > best_rho:
            best_rho = rho
            best_pre_info = pre_info

        # Stage 3: Header demodulation (exact CFO-derotated matched filter).
        if t_start < -0.5 or t_sym0 + (_N_PRE + _N_HDR_BITS - 1) * sps_i > n - 1:
            continue

        hdr_s_lo = max(0, int(math.floor(t_sym0)) - half_len - 4)
        hdr_s_hi = min(
            n,
            int(math.ceil(t_sym0 + (_N_PRE + _N_HDR_BITS - 1) * sps_i)) + half_len + 5,
        )
        h_seg = scaled[hdr_s_lo:hdr_s_hi]
        h_idx = np.arange(hdr_s_lo, hdr_s_hi, dtype=np.float64) - t_sym0
        h_z = np.correlate(h_seg * np.exp(-1j * w_total * h_idx), h_c128, mode="same")

        pre_hdr_syms = _sample_symbols(h_z, t_sym0 - hdr_s_lo, sps_i, _N_PRE + _N_HDR_BITS)
        h_exact = np.mean(pre_hdr_syms[:_N_PRE] * _PREAMBLE)
        if abs(h_exact) < 1e-15:
            continue
        inv_h = 1.0 / h_exact
        hdr_eq = pre_hdr_syms[_N_PRE:] * inv_h
        hdr_bits_scr, pll_phase, pll_freq = _demod_dd_pll(hdr_eq, MCS_BPSK, 0.0, 0.0)
        hdr_bits = hdr_bits_scr ^ _SCRAMBLE_HDR
        hdr_bytes = np.packbits(hdr_bits).tobytes()
        link_id, kind, seq, mcs, pay_len = struct.unpack("<BBHBB", hdr_bytes)
        if mcs not in _BITS_PER_SYM or pay_len > MAX_PAYLOAD:
            continue

        exp_len = frame_samples(pay_len, mcs, sps_i)
        if t_start + exp_len > n + 0.5:
            continue

        # Stage 4: Payload + CRC demodulation with continued DD-PLL phase tracking.
        n_pay_syms = ((pay_len + _N_CRC_BYTES) * 8) // _BITS_PER_SYM[mcs]
        p_sym_start = _N_PRE + _N_HDR_BITS
        p_t_first = t_sym0 + p_sym_start * sps_i
        p_t_last = t_sym0 + (p_sym_start + n_pay_syms - 1) * sps_i
        p_s_lo = max(0, int(math.floor(p_t_first)) - half_len - 4)
        p_s_hi = min(n, int(math.ceil(p_t_last)) + half_len + 5)
        p_seg = scaled[p_s_lo:p_s_hi]
        p_idx = np.arange(p_s_lo, p_s_hi, dtype=np.float64) - t_sym0
        p_z = np.correlate(p_seg * np.exp(-1j * w_total * p_idx), h_c128, mode="same")

        p_syms = _sample_symbols(p_z, p_t_first - p_s_lo, sps_i, n_pay_syms) * inv_h
        pay_bits_scr, _, _ = _demod_dd_pll(p_syms, mcs, pll_phase, pll_freq)
        n_pay_bits = (pay_len + _N_CRC_BYTES) * 8
        pay_bits = pay_bits_scr ^ _SCRAMBLE_PAY[:n_pay_bits]
        pay_crc_bytes = np.packbits(pay_bits).tobytes()
        payload = pay_crc_bytes[:-2]
        rx_crc = struct.unpack("<H", pay_crc_bytes[-2:])[0]

        if crc16_ccitt(hdr_bytes + payload) == rx_crc:
            frame = Frame(
                link_id=int(link_id),
                kind=int(kind),
                seq=int(seq),
                mcs=int(mcs),
                payload=payload,
            )
            return frame, pre_info

    if best_pre_info is not None:
        return None, best_pre_info
    return None, {"energy_dbfs": energy_dbfs}
