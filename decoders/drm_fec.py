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

from dataclasses import dataclass, field
from functools import lru_cache
from typing import Dict, List, Optional, Tuple

import numpy as np

from . import drm_accel as _ax

FAC_BITS = 72
FAC_CELLS = 65
_SQ = 1.0 / np.sqrt(2.0)

# generator polynomials of the mother code, 7-bit masks over (newest ... oldest)
_GEN = (0o155, 0o117, 0o123, 0o155)          # 133, 171, 145, 133 (octal, standard notation)
_GEN_NP = np.asarray(_GEN, dtype=np.int64)
_PARITY_NP = np.asarray([bin(i).count("1") & 1 for i in range(128)], dtype=np.uint8)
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
    return _ax.prbs(int(n))


def interleaver_table(n: int, t0: int = _BIT_INTERLEAVER_T0) -> np.ndarray:
    """Block interleaver permutation: pi(0)=0, pi(i)=(t0*pi(i-1)+q) mod s, skipping values >= n."""
    return _ax.interleaver_table(int(n), int(t0))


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

# Viterbi butterflies: predecessor states and the branch-metric sign tables for each of
# them, so the hot loop is a plain dot product per state.
_NS = np.arange(64)
_P0 = _NS >> 1                        # predecessor with oldest bit 0
_P1 = _P0 | 32                        # predecessor with oldest bit 1
_U_OF = _NS & 1
_SIGN0 = np.ascontiguousarray(_SIGN[_P0, _U_OF, :])
_SIGN1 = np.ascontiguousarray(_SIGN[_P1, _U_OF, :])


@lru_cache(maxsize=4)
def _fac_pattern_types() -> List[int]:
    """Puncturing pattern type of every FAC trellis step."""
    types = [{(0, 1): 3, (0,): 4}[_FAC_PUNCT[i % len(_FAC_PUNCT)]] for i in range(_N_STEPS)]
    return tuple(types)


def conv_encode_fac(bits72: np.ndarray) -> np.ndarray:
    """Convolutional encoding + puncturing of the 72 FAC bits (+6 zero tail bits) -> 130 bits."""
    return _encode_steps(np.asarray(bits72, dtype=np.uint8), _fac_pattern_types())


def viterbi_steps(steps: np.ndarray) -> Tuple[np.ndarray, float]:
    """Soft Viterbi over a depunctured (n_steps, 4) matrix (0 where a bit was punctured).

    Positive values favour bit 0.  The last 6 steps are the zero tail bits, so the path
    must end in state 0.  Returns (decoded bits incl. tail, normalised path metric).
    """
    return _ax.viterbi_decode(np.asarray(steps, dtype=np.float64), _SIGN0, _SIGN1, _P0, _P1)


def depuncture(soft: np.ndarray, step_types: List[int]) -> np.ndarray:
    """Spread received soft bits (transmission order) over the (n_steps, 4) trellis matrix."""
    rows, cols = _depuncture_index(tuple(step_types))
    steps = np.zeros((len(step_types), 4), dtype=np.float64)
    soft = np.asarray(soft, dtype=np.float64)
    assert soft.size == rows.size, (soft.size, rows.size)
    steps[rows, cols] = soft
    return steps


def viterbi_fac(soft: np.ndarray) -> Tuple[np.ndarray, float]:
    """Soft-decision Viterbi decoder for the punctured FAC code (130 deinterleaved soft bits)."""
    return viterbi_steps(depuncture(soft, _fac_pattern_types()))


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
    # ETSI TS 101 756 Table 12 / ES 201 980 Table 19 (0, 30, 31 are unspecified / not used)
    PROGRAMME_TYPES = (
        "", "News", "Current Affairs", "Information", "Sport", "Education", "Drama", "Culture",
        "Science", "Varied", "Pop Music", "Rock Music", "Easy Listening", "Light Classical",
        "Serious Classical", "Other Music", "Weather", "Finance", "Children's", "Social Affairs",
        "Religion", "Phone-In", "Travel", "Leisure", "Jazz Music", "Country Music",
        "National Music", "Oldies Music", "Folk Music", "Documentary", "", "",
    )
    # ETSI TS 101 968 Table 1: FAC Application identifiers when is_data is True
    DATA_APPS = {1: "EPG", 2: "Journaline", 3: "TMC", 4: "SlideShow"}

    @property
    def msc_name(self) -> str:
        return self.MSC_MODES[self.msc_mode]

    @property
    def sdc_name(self) -> str:
        return "4-QAM" if self.sdc_mode else "16-QAM"

    @property
    def language_name(self) -> str:
        return self.LANGUAGES[self.language] if self.language < len(self.LANGUAGES) else str(self.language)

    @property
    def programme_type_name(self) -> str:
        if self.is_data or not (0 <= self.service_descriptor < len(self.PROGRAMME_TYPES)):
            return ""
        return self.PROGRAMME_TYPES[self.service_descriptor]

    @property
    def data_app_name(self) -> str:
        return self.DATA_APPS.get(self.service_descriptor, "") if self.is_data else ""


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


def _weighted(soft: np.ndarray, weights) -> np.ndarray:
    """Scale soft values by channel power (|H|^2) with a bounded, normalised weight."""
    if weights is None:
        return soft
    w = np.asarray(weights, dtype=np.float64).ravel()
    if w.size * 2 == soft.size:                 # one weight per cell, two soft values
        w = np.repeat(w, 2)
    if w.size != soft.size:
        return soft
    scale = float(np.mean(w))
    if not np.isfinite(scale) or scale <= 0.0:
        return soft
    return soft * np.clip(w / scale, 0.05, 4.0)


def fac_decode(cells: np.ndarray, weights=None) -> FacResult:
    """Decode 65 equalised FAC cells (any scale) into the FAC word and fields."""
    z = np.asarray(cells, dtype=np.complex128)
    soft = np.empty(2 * FAC_CELLS)
    soft[0::2] = z.real
    soft[1::2] = z.imag
    soft = _weighted(soft, weights)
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


# --------------------------------------------------------------------------
# General puncturing tables (clause 7.3.2) and CRC-16
# --------------------------------------------------------------------------

# trellis-step pattern type -> mother-code outputs transmitted (x0..x3)
_PP_OUT = {0: (), 1: (0, 1, 2, 3), 2: (0, 1, 2), 3: (0, 1), 4: (0,), 5: (0, 2)}
_PP_OUT_T = tuple(_PP_OUT[i] for i in range(6))   # hashable form for the accelerator cache

#: [RX, RY, pattern types...]: RX input bits per period produce RY coded bits
PUNCT_PATTERNS = (
    (1, 4, 1), (3, 10, 1, 2, 2), (1, 3, 2), (4, 11, 2, 2, 2, 3), (1, 2, 3), (4, 7, 3, 5, 3, 4),
    (3, 5, 3, 4, 3), (2, 3, 3, 4), (8, 11, 3, 4, 4, 3, 4, 4, 3, 4), (3, 4, 3, 4, 4),
    (4, 5, 3, 4, 4, 4), (7, 8, 3, 4, 4, 4, 4, 4, 4), (8, 9, 3, 4, 4, 4, 4, 4, 4, 4),
)
#: tail-bit puncturing patterns (6 steps each), selected by the leftover bit count
TAIL_PATTERNS = (
    (3, 3, 3, 3, 3, 3), (2, 3, 3, 3, 3, 3), (2, 3, 3, 2, 3, 3), (2, 2, 3, 2, 3, 3), (2, 2, 3, 2, 2, 3),
    (2, 2, 2, 2, 2, 3), (2, 2, 2, 2, 2, 2), (1, 2, 2, 2, 2, 2), (1, 2, 2, 1, 2, 2), (1, 1, 2, 1, 2, 2),
    (1, 1, 2, 1, 2, 1), (1, 1, 1, 1, 2, 1),
)


def crc16(bits: np.ndarray) -> int:
    """16-bit CRC of annex D: G(x)=x^16+x^12+x^5+1, register preset to ones, result inverted."""
    reg = 0xFFFF
    for b in np.asarray(bits, dtype=np.int64):
        fb = ((reg >> 15) & 1) ^ int(b)
        reg = (reg << 1) & 0xFFFF
        if fb:
            reg ^= 0x1021
    return (~reg) & 0xFFFF


def _steps_for(rate_idx: int, m_info: int, n_coded: int) -> List[int]:
    """Pattern type of every trellis step (m_info body steps + 6 tail steps) for one level."""
    rx, ry = PUNCT_PATTERNS[rate_idx][0], PUNCT_PATTERNS[rate_idx][1]
    pats = PUNCT_PATTERNS[rate_idx][2:]
    tail_idx = n_coded - 12 - ry * ((n_coded - 12) // ry)
    types = [pats[i % rx] for i in range(m_info)] + list(TAIL_PATTERNS[tail_idx])
    coded = sum(len(_PP_OUT[t]) for t in types)
    assert coded == n_coded, (coded, n_coded, rate_idx)
    return types


def _encode_steps(bits: np.ndarray, types: List[int]) -> np.ndarray:
    """Punctured convolutional encoding of ``bits`` (+6 tail bits) following ``types``."""
    data = np.concatenate([np.asarray(bits, dtype=np.uint8), np.zeros(6, dtype=np.uint8)])
    out_j, starts, lens = _ax.step_layout(tuple(types), _PP_OUT_T)
    return _ax.conv_encode_steps(data, _GEN_NP, _PARITY_NP, out_j, starts, lens)


@lru_cache(maxsize=64)
def _depuncture_index(types: Tuple[int, ...]) -> Tuple[np.ndarray, np.ndarray]:
    """(row, column) positions of the received soft bits inside the (n_steps, 4) matrix."""
    rows: List[int] = []
    cols: List[int] = []
    for i, t in enumerate(types):
        for j in _PP_OUT[t]:
            rows.append(i)
            cols.append(j)
    return (
        np.asarray(rows, dtype=np.int64),
        np.asarray(cols, dtype=np.int64),
    )


# --------------------------------------------------------------------------
# SDC channel coding
# --------------------------------------------------------------------------

_SDC_RATE_4QAM = 4                # puncturing pattern index (rate 1/2)
_SDC_RATE_16QAM = (2, 7)          # per level (rates 1/3 and 2/3)
_SDC_T0 = {0: 13, 1: 21}          # bit interleaver parameter per interleaver index
_QAM16 = np.array([0.9486832980505138, -0.31622776601683794, 0.31622776601683794, -0.9486832980505138])


def _sdc_levels(n_cells: int, sdc_mode: int) -> List[Tuple[int, int, int]]:
    """[(rate_idx, info_bits M_p, interleaver_idx)] for each level of the SDC code."""
    n2 = 2 * n_cells
    rates = (_SDC_RATE_4QAM,) if sdc_mode == 1 else _SDC_RATE_16QAM
    seq = (1,) if sdc_mode == 1 else (0, 1)
    out = []
    for r, q in zip(rates, seq):
        rx, ry = PUNCT_PATTERNS[r][0], PUNCT_PATTERNS[r][1]
        out.append((r, rx * ((n2 - 12) // ry), q))
    return out


def sdc_block_bits(n_cells: int, sdc_mode: int) -> int:
    """Number of SDC bits L per superframe for ``n_cells`` SDC cells."""
    return sum(m for _, m, _ in _sdc_levels(n_cells, sdc_mode))


def sdc_encode(bits: np.ndarray, sdc_mode: int, n_cells: int) -> np.ndarray:
    """SDC block (L bits) -> ``n_cells`` unit-power cells (4-QAM if sdc_mode == 1 else 16-QAM)."""
    levels = _sdc_levels(n_cells, sdc_mode)
    bits = np.asarray(bits, dtype=np.uint8)
    assert bits.size == sum(m for _, m, _ in levels)
    scr = bits ^ prbs(bits.size)
    n2 = 2 * n_cells
    ys, pos = [], 0
    for rate, m, q in levels:
        coded = _encode_steps(scr[pos:pos + m], _steps_for(rate, m, n2))
        pos += m
        ys.append(coded[interleaver_table(n2, _SDC_T0[q])])
    if sdc_mode == 1:
        y = ys[0]
        return ((1 - 2.0 * y[0::2]) * _SQ + 1j * (1 - 2.0 * y[1::2]) * _SQ).astype(np.complex64)
    re = (ys[0][0::2].astype(int) << 1) | ys[1][0::2]
    im = (ys[0][1::2].astype(int) << 1) | ys[1][1::2]
    return (_QAM16[re] + 1j * _QAM16[im]).astype(np.complex64)


@dataclass
class SdcEntity:
    type: int
    version: int
    body: np.ndarray                    # bits of the entity body (without the 12-bit header)


@dataclass
class SdcBlock:
    crc_ok: bool
    afs_index: int
    entities: List[SdcEntity]
    bits: np.ndarray                    # all L bits after descrambling


def parse_sdc(bits: np.ndarray) -> SdcBlock:
    """Check the CRC-16 of a descrambled SDC block and split it into data entities (clause 6.4)."""
    b = np.asarray(bits, dtype=np.uint8)
    n_bytes = (b.size - 20) // 8
    useful = 20 + 8 * n_bytes
    data_end = 4 + 8 * n_bytes
    afs = int_from_bits(b[:4])
    crc_in = np.concatenate([bits_from_int(afs, 8), b[4:data_end]])
    ok = crc16(crc_in) == int_from_bits(b[data_end:useful])
    ents: List[SdcEntity] = []
    if ok:
        pos = 4
        while pos + 12 <= data_end:
            length = int_from_bits(b[pos:pos + 7])
            if length == 0:
                break
            version = int(b[pos + 7])
            etype = int_from_bits(b[pos + 8:pos + 12])
            nbits = 8 * length + 4
            if pos + 12 + nbits > data_end:
                break
            ents.append(SdcEntity(etype, version, b[pos + 12:pos + 12 + nbits].copy()))
            pos += 12 + nbits
    return SdcBlock(crc_ok=ok, afs_index=afs, entities=ents, bits=b)


def build_sdc_bits(n_bits: int, afs_index: int, entities: List[Tuple[int, int, np.ndarray]]) -> np.ndarray:
    """Assemble an SDC block of ``n_bits`` from (type, version, body_bits) entities (for tests)."""
    n_bytes = (n_bits - 20) // 8
    data = []
    for etype, ver, body in entities:
        body = np.asarray(body, dtype=np.uint8)
        assert (body.size - 4) % 8 == 0
        data.append(np.concatenate([bits_from_int((body.size - 4) // 8, 7), [ver], bits_from_int(etype, 4), body]))
    field = np.concatenate(data) if data else np.zeros(0, dtype=np.uint8)
    field = np.concatenate([field, np.zeros(8 * n_bytes - field.size, dtype=np.uint8)])
    assert field.size == 8 * n_bytes, "entities do not fit"
    crc = crc16(np.concatenate([bits_from_int(afs_index, 8), field]))
    out = np.concatenate([bits_from_int(afs_index, 4), field, bits_from_int(crc, 16)])
    return np.concatenate([out, np.zeros(n_bits - out.size, dtype=np.uint8)]).astype(np.uint8)


@dataclass
class SdcResult:
    block: SdcBlock
    ber: float
    margins: List[float]

    @property
    def crc_ok(self) -> bool:
        return self.block.crc_ok


def _llr_axis(x: np.ndarray, hard_y0: Optional[np.ndarray]) -> np.ndarray:
    """Max-log soft values (positive favours 0) for one 16-QAM axis.

    Level 0: y0 splits {idx 0,1} from {idx 2,3}.  Level 1 (``hard_y0`` known): y1 chooses within the pair.
    """
    d = (x[:, None] - _QAM16[None, :]) ** 2
    if hard_y0 is None:
        return np.minimum(d[:, 2], d[:, 3]) - np.minimum(d[:, 0], d[:, 1])
    base = 2 * hard_y0.astype(int)
    rows = np.arange(x.size)
    return d[rows, base + 1] - d[rows, base]


def sdc_decode(cells: np.ndarray, sdc_mode: int, weights=None) -> SdcResult:
    """Decode equalised SDC cells (unit power) into the SDC block."""
    z = np.asarray(cells, dtype=np.complex128)
    n_cells = z.size
    n2 = 2 * n_cells
    levels = _sdc_levels(n_cells, sdc_mode)
    out_bits: List[np.ndarray] = []
    margins: List[float] = []
    bers: List[float] = []
    y0_hard = None
    for li, (rate, m, q) in enumerate(levels):
        pi = interleaver_table(n2, _SDC_T0[q])
        if sdc_mode == 1:
            soft = np.empty(n2)
            soft[0::2], soft[1::2] = z.real, z.imag
            soft = _weighted(soft, weights)
        else:
            soft = np.empty(n2)
            h0 = None if li == 0 else y0_hard
            soft[0::2] = _llr_axis(z.real, None if li == 0 else h0[0::2])
            soft[1::2] = _llr_axis(z.imag, None if li == 0 else h0[1::2])
            soft = _weighted(soft, weights)
        deint = np.empty_like(soft)
        deint[pi] = soft
        types = _steps_for(rate, m, n2)
        bits, margin = viterbi_steps(depuncture(deint, types))
        margins.append(margin)
        out_bits.append(bits[:m])
        recoded = _encode_steps(bits[:m], types)
        bers.append(float(np.mean(recoded != (deint < 0).astype(np.uint8))))
        if li == 0 and sdc_mode == 0:
            y0_hard = recoded[pi]                    # interleaved level-0 bits, cell order
    scr = np.concatenate(out_bits)
    word = scr ^ prbs(scr.size)
    return SdcResult(block=parse_sdc(word), ber=float(max(bers)), margins=margins)


# --------------------------------------------------------------------------
# SDC data entities (clause 6.4.3)
# --------------------------------------------------------------------------

_AUDIO_CODING = {0: "AAC", 1: "CELP", 2: "HVXC", 3: "xHE-AAC"}
_AUDIO_MODE = {0: "mono", 1: "parametric stereo", 2: "stereo", 3: "reserved"}
_AUDIO_RATE = {1: 12000, 3: 24000, 5: 48000}
_AUDIO_RATE_XHE = {0: 9600, 1: 12000, 2: 16000, 3: 19200, 4: 24000, 5: 32000, 6: 38400, 7: 48000}
_PROT_NAMES = ("A0/B0", "A1/B1", "A2/B2", "A3/B3")


@dataclass
class MuxDescription:
    """Entity type 0: protection levels and stream lengths (bytes per 400 ms frame)."""

    prot_a: int
    prot_b: int
    streams: List[Tuple[int, int]]          # (length part A, length part B) per stream

    @property
    def total_bytes(self) -> int:
        return sum(a + b for a, b in self.streams)


@dataclass
class AudioInfo:
    """Entity type 9: audio coding description of one service."""

    short_id: int
    stream_id: int
    coding_code: int
    sbr: bool
    mode_code: int
    rate_code: int
    text_flag: bool
    enhancement: bool
    coder_field: int
    extra: bytes = b""
    #: codec specific configuration: the entity body from the audio coding field on
    config: bytes = b""

    @property
    def opus_extension(self) -> bool:
        """AAC with the reserved sampling-rate code 7: Dream's non-standard Opus signalling."""
        return self.coding_code == 0 and self.rate_code == 7

    @property
    def coding(self) -> str:
        return "Opus (Dream ext.)" if self.opus_extension else _AUDIO_CODING.get(self.coding_code, "?")

    @property
    def mode(self) -> str:
        return _AUDIO_MODE[self.mode_code]

    @property
    def sample_rate(self) -> Optional[int]:
        if self.opus_extension:
            return 48000
        table = _AUDIO_RATE_XHE if self.coding_code == 3 else _AUDIO_RATE
        return table.get(self.rate_code)

    def describe(self) -> str:
        rate = self.sample_rate
        parts = [self.coding, self.mode, f"{rate / 1000:g} kHz" if rate else "rate ?"]
        if self.sbr:
            parts.append("SBR")
        if self.text_flag:
            parts.append("text")
        return " · ".join(parts)


@dataclass
class DataInfo:
    """Entity type 5: application / data service description."""

    short_id: int
    stream_id: int
    packet_mode: bool
    app_domain: int = 0
    user_app_id: Optional[int] = None

    _APP_NAMES = {
        0x0002: "SlideShow",
        0x0003: "BWS",
        0x0004: "TPEG",
        0x0007: "EPG",
        0x044A: "Journaline",
    }

    @property
    def app_name(self) -> str:
        if self.app_domain in (0, 1) and self.user_app_id is not None:
            return self._APP_NAMES.get(self.user_app_id, "")
        return ""


@dataclass
class SdcInfo:
    """What the SDC has told us so far (merged over superframes)."""

    afs_index: int = 0
    mux: Optional[MuxDescription] = None
    labels: Dict[int, str] = field(default_factory=dict)
    audio: Dict[int, AudioInfo] = field(default_factory=dict)
    data: Dict[int, DataInfo] = field(default_factory=dict)
    lang_country: Dict[int, Tuple[str, str]] = field(default_factory=dict)
    utc: Optional[str] = None
    other_types: List[int] = field(default_factory=list)


def _bits_to_bytes(b: np.ndarray) -> bytes:
    return bytes(np.packbits(np.concatenate([b, np.zeros((-b.size) % 8, np.uint8)])).tolist())


def update_sdc_info(info: SdcInfo, block: SdcBlock) -> SdcInfo:
    """Merge the entities of a CRC-valid SDC block into ``info``."""
    from datetime import date, timedelta

    info.afs_index = block.afs_index
    seen_other: List[int] = []
    for e in block.entities:
        b = e.body
        if e.type == 0 and b.size >= 4 + 24:
            n = (b.size - 4) // 24
            streams = [(int_from_bits(b[4 + 24 * i:16 + 24 * i]), int_from_bits(b[16 + 24 * i:28 + 24 * i]))
                       for i in range(n)]
            info.mux = MuxDescription(int_from_bits(b[0:2]), int_from_bits(b[2:4]), streams)
        elif e.type == 1 and b.size >= 4:
            sid = int_from_bits(b[0:2])
            info.labels[sid] = _bits_to_bytes(b[4:]).decode("utf-8", errors="replace")
        elif e.type == 5 and b.size >= 12:
            sid = int_from_bits(b[0:2])
            stream_id = int_from_bits(b[2:4])
            pkt_mode = bool(b[4])
            if pkt_mode:
                app_domain = int_from_bits(b[17:20]) if b.size >= 20 else 0
                app_id = int_from_bits(b[20:36]) if (app_domain in (0, 1) and b.size >= 36) else None
            else:
                app_domain = int_from_bits(b[9:12])
                app_id = int_from_bits(b[12:28]) if (app_domain in (0, 1) and b.size >= 28) else None
            info.data[sid] = DataInfo(
                short_id=sid, stream_id=stream_id, packet_mode=pkt_mode,
                app_domain=app_domain, user_app_id=app_id,
            )
        elif e.type == 12 and b.size >= 44:
            sid = int_from_bits(b[0:2])
            lang = _bits_to_bytes(b[4:28]).decode("latin-1", errors="ignore").strip("\x00 -").lower()
            country = _bits_to_bytes(b[28:44]).decode("latin-1", errors="ignore").strip("\x00 -").upper()
            if lang or country:
                info.lang_country[sid] = (lang, country)
        elif e.type == 9 and b.size >= 20:
            sid = int_from_bits(b[0:2])
            info.audio[sid] = AudioInfo(
                short_id=sid, stream_id=int_from_bits(b[2:4]), coding_code=int_from_bits(b[4:6]),
                sbr=bool(b[6]), mode_code=int_from_bits(b[7:9]), rate_code=int_from_bits(b[9:12]),
                text_flag=bool(b[12]), enhancement=bool(b[13]), coder_field=int_from_bits(b[14:19]),
                extra=_bits_to_bytes(b[20:]),
                # the DRM xHE-AAC static config: everything the decoder needs to
                # parse the stream, starting at the audio coding field (clause 5.3.2)
                config=_bits_to_bytes(b[4:]),
            )
        elif e.type == 8 and b.size >= 28:
            mjd, hh, mm = int_from_bits(b[0:17]), int_from_bits(b[17:22]), int_from_bits(b[22:28])
            if 0 <= hh < 24 and 0 <= mm < 60:
                try:
                    d = date(1858, 11, 17) + timedelta(days=mjd)
                    info.utc = f"{d.isoformat()} {hh:02d}:{mm:02d} UTC"
                except OverflowError:
                    pass
        else:
            seen_other.append(e.type)
    info.other_types = sorted(set(seen_other))
    return info


# --------------------------------------------------------------------------
# MSC capacity (clause 7.3.1): consistency check against the SDC stream lengths
# --------------------------------------------------------------------------

# code-rate index per level for protection level (rows) -- equal error protection, part B only
_MSC16_RATES = ((2, 7), (4, 9))                          # 16-QAM SM
_MSC64_RATES = ((0, 4, 9), (2, 7, 10), (4, 9, 11), (7, 10, 12))   # 64-QAM SM


def msc_info_bits(n_mux: int, msc_mode: int, prot_b: int) -> Optional[int]:
    """Information bits per multiplex frame for equal error protection (no part A).

    Only the standard-mapping modes (``msc_mode`` 3 = 16-QAM SM, 0 = 64-QAM SM) are covered.
    """
    if msc_mode == 3 and prot_b < len(_MSC16_RATES):
        rates = _MSC16_RATES[prot_b]
    elif msc_mode == 0 and prot_b < len(_MSC64_RATES):
        rates = _MSC64_RATES[prot_b]
    else:
        return None
    total = 0
    for r in rates:
        rx, ry = PUNCT_PATTERNS[r][0], PUNCT_PATTERNS[r][1]
        total += rx * ((2 * n_mux - 12) // ry)
    return total
