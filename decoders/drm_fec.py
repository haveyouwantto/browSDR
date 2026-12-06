"""DRM30 FAC channel coding and parsing (ETSI ES 201 980 clauses 6.3, 7.2-7.5, annex D).

The Fast Access Channel carries 72 bits per transmission frame (64 information
bits plus an 8-bit CRC).  On the air it is

    72 bits -> energy dispersal (PRBS x^9+x^5+1) -> rate-1/4 K=7 convolutional
    code with 6 tail bits, punctured to rate 3/5 -> 130 bits -> bit interleaver
    -> 65 4-QAM cells

This module implements both directions: ``fac_encode`` (used by the synthetic
transmitter in the tests) and ``fac_decode`` (soft Viterbi) plus the field parser.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np

FAC_BITS = 72
FAC_CELLS = 65
_SQ = 1.0 / np.sqrt(2.0)

# generator polynomials of the mother code, 7-bit masks over (newest ... oldest)
_GEN = (0o155, 0o117, 0o123, 0o155)          # 133, 171, 145, 133 (octal, standard notation)
# FAC puncturing pattern (rate 3/5): outputs kept per trellis step, repeating
_FAC_PUNCT = ((0, 1), (0,), (0, 1))
_BIT_INTERLEAVER_T0 = 21


# --------------------------------------------------------------------------
# CRC, PRBS, interleaver
# --------------------------------------------------------------------------


def crc8(bits: np.ndarray) -> int:
    """8-bit CRC of annex D: G(x)=x^8+x^4+x^3+x^2+1, register preset to ones, result inverted."""
    reg = 0xFF
    for b in np.asarray(bits, dtype=np.int64):
        fb = ((reg >> 7) & 1) ^ int(b)
        reg = (reg << 1) & 0xFF
        if fb:
            reg ^= 0x1D
    return (~reg) & 0xFF


def prbs(n: int) -> np.ndarray:
    """Energy-dispersal sequence, P(x)=x^9+x^5+1, register initialised to all ones."""
    reg = 0x1FF
    out = np.empty(n, dtype=np.uint8)
    for i in range(n):
        bit = ((reg >> 4) ^ (reg >> 8)) & 1
        reg = ((reg << 1) | bit) & 0x1FF
        out[i] = bit
    return out


def interleaver_table(n: int, t0: int = _BIT_INTERLEAVER_T0) -> np.ndarray:
    """Block interleaver permutation: pi(0)=0, pi(i)=(t0*pi(i-1)+q) mod s, skipping values >= n."""
    s = 1 << int(np.floor(np.log2(n)) + 1)
    q = s // 4 - 1
    pi = np.zeros(n, dtype=np.int64)
    for i in range(1, n):
        v = (t0 * pi[i - 1] + q) % s
        while v >= n:
            v = (t0 * v + q) % s
        pi[i] = v
    return pi


_PI130 = interleaver_table(2 * FAC_CELLS)
_PRBS72 = prbs(FAC_BITS)


# --------------------------------------------------------------------------
# Convolutional code
# --------------------------------------------------------------------------


def _parity(v: int) -> int:
    return bin(v).count("1") & 1


def _build_trellis() -> Tuple[np.ndarray, np.ndarray]:
    """out_bits[state, u, j] and next_state[state, u]; state = previous 6 input bits (bit0 newest)."""
    out = np.zeros((64, 2, 4), dtype=np.int8)
    nxt = np.zeros((64, 2), dtype=np.int64)
    for s in range(64):
        for u in range(2):
            sr = ((s << 1) | u) & 0x7F
            nxt[s, u] = sr & 0x3F
            for j, g in enumerate(_GEN):
                out[s, u, j] = _parity(sr & g)
    return out, nxt


_OUT, _NEXT = _build_trellis()
_SIGN = (1 - 2 * _OUT.astype(np.float64))           # +1 for bit 0, -1 for bit 1
_N_STEPS = FAC_BITS + 6


def _fac_pattern() -> List[Tuple[int, ...]]:
    return [_FAC_PUNCT[i % len(_FAC_PUNCT)] for i in range(_N_STEPS)]


def conv_encode_fac(bits72: np.ndarray) -> np.ndarray:
    """Convolutional encoding + puncturing of the 72 FAC bits (+6 zero tail bits) -> 130 bits."""
    data = np.concatenate([np.asarray(bits72, dtype=np.uint8), np.zeros(6, dtype=np.uint8)])
    sr = 0
    out: List[int] = []
    for i, keep in enumerate(_fac_pattern()):
        sr = ((sr << 1) | int(data[i])) & 0x7F
        for j in keep:
            out.append(_parity(sr & _GEN[j]))
    return np.array(out, dtype=np.uint8)


def viterbi_fac(soft: np.ndarray) -> Tuple[np.ndarray, float]:
    """Soft-decision Viterbi decoder for the punctured FAC code.

    ``soft`` holds 130 values in transmission order after deinterleaving; positive favours bit 0.
    Returns (78 decoded bits including tail, normalised path-metric margin).
    """
    pat = _fac_pattern()
    steps = np.zeros((_N_STEPS, 4), dtype=np.float64)
    pos = 0
    for i, keep in enumerate(pat):
        for j in keep:
            steps[i, j] = soft[pos]
            pos += 1
    pm = np.full(64, -1e18)
    pm[0] = 0.0
    dec = np.zeros((_N_STEPS, 64), dtype=np.int8)
    ns = np.arange(64)
    p0 = ns >> 1                       # predecessor with oldest bit 0
    p1 = p0 | 32                       # predecessor with oldest bit 1
    u_of = ns & 1
    for i in range(_N_STEPS):
        bm = np.einsum("sub,b->su", _SIGN, steps[i])
        c0 = pm[p0] + bm[p0, u_of]
        c1 = pm[p1] + bm[p1, u_of]
        take1 = c1 > c0
        pm = np.where(take1, c1, c0)
        dec[i] = take1
    # tail bits force the encoder back to state 0
    state = 0
    bits = np.zeros(_N_STEPS, dtype=np.uint8)
    for i in range(_N_STEPS - 1, -1, -1):
        b = int(dec[i, state])
        bits[i] = state & 1
        state = (state >> 1) | (b << 5)
    margin = float(pm[0] / max(np.abs(steps).sum(), 1e-12))
    return bits, margin


# --------------------------------------------------------------------------
# FAC encode / decode
# --------------------------------------------------------------------------


def bits_from_int(value: int, width: int) -> np.ndarray:
    return np.array([(value >> (width - 1 - i)) & 1 for i in range(width)], dtype=np.uint8)


def int_from_bits(bits: np.ndarray) -> int:
    v = 0
    for b in bits:
        v = (v << 1) | int(b)
    return v


def fac_encode(info64: np.ndarray) -> np.ndarray:
    """64 FAC information bits -> 65 unit-power 4-QAM cells (CRC, scrambling, coding, interleaving)."""
    info64 = np.asarray(info64, dtype=np.uint8)
    assert info64.size == FAC_BITS - 8
    word = np.concatenate([info64, bits_from_int(crc8(info64), 8)])
    scr = word ^ _PRBS72
    coded = conv_encode_fac(scr)                       # 130 bits
    inter = coded[_PI130]                              # out[i] = in[pi(i)]
    i_bits, q_bits = inter[0::2], inter[1::2]
    return ((1 - 2.0 * i_bits) * _SQ + 1j * (1 - 2.0 * q_bits) * _SQ).astype(np.complex64)


@dataclass
class FacInfo:
    """Decoded FAC content (clause 6.3)."""

    base_enhancement: int
    identity: int                  # raw 2-bit field
    frame_in_superframe: int       # 0..2 (identity 3 means "first frame, AFS invalid")
    spectrum_occupancy: int
    interleaver_short: bool        # False = long (2 s), True = short (400 ms)
    msc_mode: int                  # 0 64-QAM SM, 1 64-QAM HMmix, 2 64-QAM HMsym, 3 16-QAM SM
    sdc_mode: int                  # 0 16-QAM, 1 4-QAM
    n_audio: int
    n_data: int
    reconfig_index: int
    service_id: int
    short_id: int
    ca_indication: int
    language: int
    is_data: bool
    service_descriptor: int

    MSC_MODES = ("64-QAM SM", "64-QAM HMmix", "64-QAM HMsym", "16-QAM SM")
    LANGUAGES = (
        "none", "Arabic", "Bengali", "Chinese (Mandarin)", "Dutch", "English", "French", "German",
        "Hindi", "Japanese", "Javanese", "Korean", "Portuguese", "Russian", "Spanish", "Other",
    )

    @property
    def msc_name(self) -> str:
        return self.MSC_MODES[self.msc_mode]

    @property
    def sdc_name(self) -> str:
        return "4-QAM" if self.sdc_mode else "16-QAM"

    @property
    def language_name(self) -> str:
        return self.LANGUAGES[self.language] if self.language < len(self.LANGUAGES) else str(self.language)


_SERVICES_CODE = {1: (0, 1), 2: (0, 2), 3: (0, 3), 15: (0, 4), 4: (1, 0), 5: (1, 1), 6: (1, 2), 7: (1, 3),
                  8: (2, 0), 9: (2, 1), 10: (2, 2), 12: (3, 0), 13: (3, 1), 0: (4, 0)}
_SERVICES_REV = {v: k for k, v in _SERVICES_CODE.items()}


def parse_fac(word: np.ndarray) -> FacInfo:
    """Parse the 64 information bits (CRC already checked) of one FAC block."""
    b = np.asarray(word, dtype=np.uint8)
    p = [0]

    def take(n: int) -> int:
        v = int_from_bits(b[p[0]:p[0] + n])
        p[0] += n
        return v

    base = take(1)
    ident = take(2)
    so = take(4)
    ilv = take(1)
    msc = take(2)
    sdc = take(1)
    nsrv = take(4)
    reconf = take(3)
    take(2)                                   # rfu
    sid = take(24)
    short_id = take(2)
    ca = take(1)
    lang = take(4)
    adflag = take(1)
    desc = take(5)
    na, nd = _SERVICES_CODE.get(nsrv, (-1, -1))
    return FacInfo(
        base_enhancement=base, identity=ident, frame_in_superframe=0 if ident == 3 else ident,
        spectrum_occupancy=so, interleaver_short=bool(ilv), msc_mode=msc, sdc_mode=sdc,
        n_audio=na, n_data=nd, reconfig_index=reconf, service_id=sid, short_id=short_id,
        ca_indication=ca, language=lang, is_data=bool(adflag), service_descriptor=desc,
    )


def build_fac_info_bits(
    *, identity: int, spectrum_occupancy: int, msc_mode: int, sdc_mode: int,
    interleaver_short: bool = True, n_audio: int = 1, n_data: int = 0, reconfig_index: int = 0,
    service_id: int = 0x123456, short_id: int = 0, ca: int = 0, language: int = 5,
    is_data: bool = False, service_descriptor: int = 0,
) -> np.ndarray:
    """Assemble the 64 FAC information bits (transmitter side, for tests)."""
    parts = [
        (0, 1), (identity, 2), (spectrum_occupancy, 4), (int(interleaver_short), 1),
        (msc_mode, 2), (sdc_mode, 1), (_SERVICES_REV[(n_audio, n_data)], 4), (reconfig_index, 3),
        (0, 2), (service_id, 24), (short_id, 2), (ca, 1), (language, 4), (int(is_data), 1),
        (service_descriptor, 5), (0, 7),
    ]
    bits = np.concatenate([bits_from_int(v, w) for v, w in parts])
    assert bits.size == FAC_BITS - 8
    return bits


@dataclass
class FacResult:
    crc_ok: bool
    word: np.ndarray               # 72 bits after descrambling
    info: Optional[FacInfo]
    ber: float                     # raw bit error rate estimate (re-encoded vs received hard decisions)
    margin: float


def fac_decode(cells: np.ndarray) -> FacResult:
    """Decode 65 equalised FAC cells (any scale) into the FAC word and fields."""
    z = np.asarray(cells, dtype=np.complex128)
    soft = np.empty(2 * FAC_CELLS)
    soft[0::2] = z.real
    soft[1::2] = z.imag
    deint = np.empty_like(soft)
    deint[_PI130] = soft                                # inverse of out[i] = in[pi(i)]
    bits78, margin = viterbi_fac(deint)
    scr = bits78[:FAC_BITS]
    word = scr ^ _PRBS72
    crc_ok = crc8(word[:64]) == int_from_bits(word[64:])
    # raw BER: re-encode the decoded bits and compare with hard decisions
    hard = (deint < 0).astype(np.uint8)
    ber = float(np.mean(conv_encode_fac(scr) != hard))
    info = parse_fac(word[:64]) if crc_ok else None
    return FacResult(crc_ok=crc_ok, word=word, info=info, ber=ber, margin=margin)
