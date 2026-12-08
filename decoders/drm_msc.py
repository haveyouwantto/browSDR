"""DRM30 Main Service Channel decoding (ETSI ES 201 980 clauses 6.2, 7.3-7.6), standard-mapping modes.

Pipeline per multiplex frame (N_MUX cells, 400 ms)::

    cells -> time deinterleaver (depth 5 long / 1 short) -> multi-level decoder
    (per level: bit deinterleave, Viterbi, re-encode, feed the next level) ->
    energy dispersal -> [part A bits | part B bits] -> streams

``MscLayout`` derives all sizes from the FAC (MSC mode, interleaver depth), the
SDC multiplex description (protection levels, stream lengths) and the cell
count.  Both directions are implemented; the encoder is used by the synthetic
transmitter in the tests.  Supported: 16-QAM SM and 64-QAM SM.  Hierarchical
modes (HMsym/HMmix) are not implemented.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Dict, List, Optional, Tuple

import numpy as np

from . import drm_fec as F

SYMB_T0 = 5
D_LONG = 5
D_SHORT = 1
_QAM64 = np.array([1.0801234497, -0.1543033499, 0.4629100498, -0.7715167498,
                   0.7715167498, -0.4629100498, 0.1543033499, -1.0801234497])

# (rate pattern per level ..., RY_Icm) per protection level, and bit-interleaver index per level
_SCHEMES = {
    3: dict(name="16-QAM SM", levels=2, table=F._QAM16, interl=(0, 1),
            prot=((2, 7, 3), (4, 9, 4))),
    0: dict(name="64-QAM SM", levels=3, table=_QAM64, interl=(-1, 0, 1),
            prot=((0, 4, 9, 4), (2, 7, 10, 15), (4, 9, 11, 8), (7, 10, 12, 45))),
}


def supported(msc_mode: int) -> bool:
    return msc_mode in _SCHEMES


def _pat(rate_idx: int) -> Tuple[int, int, Tuple[int, ...]]:
    p = F.PUNCT_PATTERNS[rate_idx]
    return p[0], p[1], tuple(p[2:])


@dataclass
class MscLayout:
    """Sizes and code parameters of one multiplex frame."""

    msc_mode: int
    n_mux: int
    prot_a: int
    prot_b: int
    len_a_bytes: int                          # sum of part-A lengths of all streams
    levels: int = 0
    n1: int = 0
    n2: int = 0
    rates_a: Tuple[int, ...] = ()
    rates_b: Tuple[int, ...] = ()
    m_a: List[int] = field(default_factory=list)
    m_b: List[int] = field(default_factory=list)
    table: np.ndarray = None
    _types: Dict[int, List[int]] = field(default_factory=dict, repr=False, compare=False)
    _perm: Dict[int, Optional[np.ndarray]] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        sc = _SCHEMES[self.msc_mode]
        self.levels = sc["levels"]
        self.table = sc["table"]
        pa, pb = sc["prot"][self.prot_a], sc["prot"][self.prot_b]
        self.rates_a, self.rates_b = pa[:self.levels], pb[:self.levels]
        ry_icm = pa[self.levels]
        if self.len_a_bytes > 0:
            sum_r = sum(Fraction(_pat(r)[0], _pat(r)[1]) for r in self.rates_a)
            self.n1 = math.ceil(Fraction(8 * self.len_a_bytes) / (2 * ry_icm * sum_r)) * ry_icm
        if self.n1 > self.n_mux:
            self.n1 = 0
        self.n2 = self.n_mux - self.n1
        for p in range(self.levels):
            rx, ry, _ = _pat(self.rates_a[p])
            self.m_a.append(int(2 * self.n1 * rx / ry) if self.n1 else 0)
            rx, ry, _ = _pat(self.rates_b[p])
            self.m_b.append(rx * ((2 * self.n2 - 12) // ry))

    @property
    def total_bits(self) -> int:
        return sum(self.m_a) + sum(self.m_b)

    @property
    def bits_a(self) -> int:
        return sum(self.m_a)

    def step_types(self, p: int) -> List[int]:
        """Trellis-step puncturing types of level ``p`` (part A, part B, tail)."""
        cached = self._types.get(p)
        if cached is not None:
            return cached
        types: List[int] = []
        if self.m_a[p]:
            rx, _, pats = _pat(self.rates_a[p])
            types += [pats[i % rx] for i in range(self.m_a[p])]
        rx, ry, pats = _pat(self.rates_b[p])
        types += [pats[i % rx] for i in range(self.m_b[p])]
        n2c = 2 * self.n2
        tail_idx = n2c - 12 - ry * ((n2c - 12) // ry)
        types += list(F.TAIL_PATTERNS[tail_idx])
        coded = sum(len(F._PP_OUT[t]) for t in types)
        assert coded == 2 * self.n_mux, (coded, 2 * self.n_mux, self)
        self._types[p] = types
        return types

    def bit_perm(self, p: int) -> Optional[np.ndarray]:
        """Bit-interleaver permutation (length 2N) of level ``p``; None = not interleaved."""
        if p in self._perm:
            return self._perm[p]
        q = _SCHEMES[self.msc_mode]["interl"][p]
        if q < 0:
            self._perm[p] = None
            return None
        t0 = F._SDC_T0[q]
        parts = []
        if self.n1:
            parts.append(F.interleaver_table(2 * self.n1, t0))
        parts.append(2 * self.n1 + F.interleaver_table(2 * self.n2, t0))
        perm = np.concatenate(parts)
        perm.flags.writeable = False
        self._perm[p] = perm
        return perm

    # ----------------------------------------------------------------- stream split
    def split_streams(self, bits: np.ndarray, streams: List[Tuple[int, int]]) -> List[bytes]:
        """Cut the descrambled block into streams: (part A bytes + part B bytes) of each."""
        out: List[bytes] = []
        off_b = 8 * sum(a for a, _ in streams)
        off_a = 0
        for a, b in streams:
            chunk = np.concatenate([bits[off_a:off_a + 8 * a], bits[off_b:off_b + 8 * b]])
            out.append(bytes(np.packbits(chunk.astype(np.uint8)).tolist()))
            off_a += 8 * a
            off_b += 8 * b
        return out


# --------------------------------------------------------------------------
# Multi-level coding
# --------------------------------------------------------------------------


def msc_encode(bits: np.ndarray, lay: MscLayout) -> np.ndarray:
    """One multiplex frame of ``lay.total_bits`` bits -> ``n_mux`` unit-power cells."""
    bits = np.asarray(bits, dtype=np.uint8)
    assert bits.size == lay.total_bits
    scr = bits ^ F.prbs(bits.size)
    a_bits, b_bits = scr[:lay.bits_a], scr[lay.bits_a:]
    ys: List[np.ndarray] = []
    pa = pb = 0
    for p in range(lay.levels):
        lvl = np.concatenate([a_bits[pa:pa + lay.m_a[p]], b_bits[pb:pb + lay.m_b[p]]])
        pa += lay.m_a[p]
        pb += lay.m_b[p]
        coded = F._encode_steps(lvl, lay.step_types(p))
        perm = lay.bit_perm(p)
        ys.append(coded[perm] if perm is not None else coded)
    re = np.zeros(lay.n_mux, dtype=int)
    im = np.zeros(lay.n_mux, dtype=int)
    for p in range(lay.levels):
        sh = lay.levels - 1 - p
        re |= ys[p][0::2].astype(int) << sh
        im |= ys[p][1::2].astype(int) << sh
    return (lay.table[re] + 1j * lay.table[im]).astype(np.complex64)


def _axis_llr(x: np.ndarray, table: np.ndarray, levels: int, p: int, prefix: np.ndarray) -> np.ndarray:
    """Max-log soft value (positive favours 0) of level ``p`` for one axis given higher-level bits."""
    n = x.size
    d = ((x[:, None] - table[None, :]) ** 2).reshape(n, 1 << p, 1 << (levels - p))
    sub = d[np.arange(n), prefix, :]
    half = sub.shape[1] // 2
    return sub[:, half:].min(axis=1) - sub[:, :half].min(axis=1)


@dataclass
class MscBlock:
    bits: np.ndarray                 # descrambled block (part A bits then part B bits)
    ber: float                       # re-encode mismatch rate over the worst level
    level_ber: List[float]


def msc_decode(cells: np.ndarray, lay: MscLayout, weights: Optional[np.ndarray] = None) -> MscBlock:
    """Multi-level soft decoding of one (deinterleaved) multiplex frame.

    ``weights`` is the per-cell channel power (|H|^2).  The cells are equalised to
    unit power, so their noise power is sigma^2 / |H|^2: scaling the soft values by
    |H|^2 gives the Viterbi decoder the channel state information it needs to
    discount carriers that sat in a fade.
    """
    z = np.asarray(cells, dtype=np.complex128)
    n2 = 2 * lay.n_mux
    w = None
    if weights is not None:
        w = np.asarray(weights, dtype=np.float64).ravel()
        if w.size == n2 // 2:           # one weight per cell, two soft values each
            w = np.repeat(w, 2)
        if w.size != n2:
            w = None
        else:
            scale = float(np.mean(w))
            w = np.clip(w / scale, 0.05, 4.0) if scale > 0.0 else None
    prefix_re = np.zeros(lay.n_mux, dtype=int)
    prefix_im = np.zeros(lay.n_mux, dtype=int)
    lvl_bits: List[np.ndarray] = []
    bers: List[float] = []
    for p in range(lay.levels):
        soft = np.empty(n2)
        soft[0::2] = _axis_llr(z.real, lay.table, lay.levels, p, prefix_re)
        soft[1::2] = _axis_llr(z.imag, lay.table, lay.levels, p, prefix_im)
        if w is not None:
            soft *= w
        perm = lay.bit_perm(p)
        deint = soft
        if perm is not None:
            deint = np.empty_like(soft)
            deint[perm] = soft
        types = lay.step_types(p)
        bits, _ = F.viterbi_steps(F.depuncture(deint, types))
        info = bits[: lay.m_a[p] + lay.m_b[p]]
        lvl_bits.append(info)
        recoded = F._encode_steps(info, types)
        bers.append(float(np.mean(recoded != (deint < 0).astype(np.uint8))))
        y = recoded[perm] if perm is not None else recoded
        prefix_re = (prefix_re << 1) | y[0::2].astype(int)
        prefix_im = (prefix_im << 1) | y[1::2].astype(int)
    a_part, b_part = [], []
    for p, info in enumerate(lvl_bits):
        a_part.append(info[:lay.m_a[p]])
        b_part.append(info[lay.m_a[p]:])
    scr = np.concatenate(a_part + b_part)
    return MscBlock(bits=scr ^ F.prbs(scr.size), ber=max(bers), level_ber=bers)


# --------------------------------------------------------------------------
# Time interleaver
# --------------------------------------------------------------------------


def symbol_interleaver_table(n_mux: int) -> np.ndarray:
    return F.interleaver_table(n_mux, SYMB_T0)


def time_interleave(frames: List[np.ndarray], depth: int) -> List[np.ndarray]:
    """Transmit-side cell interleaver (for tests): out_m[i] = in_{m - (i mod D)}[pi(i)]."""
    n = frames[0].size
    pi = symbol_interleaver_table(n)
    out = []
    for m in range(len(frames)):
        o = np.zeros(n, dtype=frames[0].dtype)
        for k in range(depth):
            idx = np.arange(k, n, depth)
            src = frames[m - k] if m - k >= 0 else None
            o[idx] = src[pi[idx]] if src is not None else 0
        out.append(o)
    return out


class TimeDeinterleaver:
    """Receive-side cell deinterleaver with erasures for cells not yet received.

    Feed the received multiplex frames in order with consecutive indices; ``push`` returns
    ``(index, block, erased_fraction)`` of the block that became complete: index - (D - 1).
    """

    def __init__(self, n_mux: int, depth: int):
        self.n = n_mux
        self.depth = depth
        self.pi = symbol_interleaver_table(n_mux)
        self.mem: Dict[int, np.ndarray] = {}
        self.got: Dict[int, np.ndarray] = {}
        self.wmem: Dict[int, np.ndarray] = {}
        self.last_weights: Optional[np.ndarray] = None
        self.first: Optional[int] = None
        # the cell positions written by each of the ``depth`` frames never change
        self._src = [np.arange(k, n_mux, depth) for k in range(depth)]
        self._dst = [self.pi[idx] for idx in self._src]

    def push(self, index: int, cells: Optional[np.ndarray],
             weights: Optional[np.ndarray] = None) -> Optional[Tuple[int, np.ndarray, float]]:
        """``cells=None`` marks a missing frame: nothing is written, its cells stay erased.

        ``weights`` (channel power per cell) is deinterleaved like the cells and left in
        :attr:`last_weights` for the block that :meth:`push` returns.
        """
        n, d = self.n, self.depth
        if self.first is None:
            self.first = index
        for k in range(d):
            tgt = index - k
            if tgt not in self.mem:
                self.mem[tgt] = np.zeros(n, dtype=np.complex128)
                self.got[tgt] = np.zeros(n, dtype=bool)
                self.wmem[tgt] = np.ones(n, dtype=np.float32)
            if cells is None:
                continue
            src, dst = self._src[k], self._dst[k]
            self.mem[tgt][dst] = cells[src]
            self.got[tgt][dst] = True
            if weights is not None and np.size(weights) == n:
                self.wmem[tgt][dst] = weights[src]
        done = index - (d - 1)
        for old in [k for k in self.mem if k < done]:
            del self.mem[old], self.got[old], self.wmem[old]
        if done in self.mem:
            erased = 1.0 - float(self.got[done].mean())
            self.last_weights = self.wmem.pop(done, None)
            return done, self.mem.pop(done), erased
        return None


# --------------------------------------------------------------------------
# Text message (clause 6.5): 4 bytes per audio superframe
# --------------------------------------------------------------------------


class TextMessageDecoder:
    """Reassembles the DRM text message from the last 4 bytes of each audio frame."""

    MAX_BYTES = 2 + 16 + 2

    def __init__(self) -> None:
        self.buf = bytearray()
        self.segments: Dict[int, bytes] = {}
        self.n_segments = 0
        self.toggle: Optional[int] = None
        self.text = ""
        self.crc_ok = 0
        self.crc_bad = 0

    def push(self, four: bytes) -> None:
        if len(four) != 4:
            return
        if four == b"\xff\xff\xff\xff":
            self._finish_segment()
            self.buf = bytearray()
        elif len(self.buf) < self.MAX_BYTES:
            self.buf += four

    def _finish_segment(self) -> None:
        b = bytes(self.buf)
        if len(b) < 4:
            return
        bits = F.bits_from_int(int.from_bytes(b[:2], "big"), 16)
        toggle, first, last, command = (int(x) for x in bits[:4])
        if command:
            body_len = 0
        else:
            body_len = F.int_from_bits(bits[4:8]) + 1
            seg_id = F.int_from_bits(bits[9:12])
            if first:
                seg_id = 0
        if len(b) < 2 + body_len + 2:
            self.crc_bad += 1
            return
        crc_in = np.unpackbits(np.frombuffer(b[:2 + body_len], dtype=np.uint8))
        if F.crc16(crc_in) != int.from_bytes(b[2 + body_len:4 + body_len], "big"):
            self.crc_bad += 1
            return
        self.crc_ok += 1
        if command:
            if F.int_from_bits(bits[4:8]) == 1:
                self.segments.clear()
                self.n_segments = 0
                self.text = ""
            return
        if self.toggle is not None and toggle != self.toggle:
            self.segments.clear()
            self.n_segments = 0
        self.toggle = toggle
        body = b[2:2 + body_len]
        if seg_id in self.segments and self.segments[seg_id] != body:
            self.segments.clear()
            self.n_segments = 0
        self.segments[seg_id] = body
        if last:
            self.n_segments = seg_id + 1
        if self.n_segments and all(i in self.segments for i in range(self.n_segments)):
            raw = b"".join(self.segments[i] for i in range(self.n_segments))
            txt = raw.decode("utf-8", errors="replace")
            self.text = txt.replace("\x0b", "\n\n").replace("\x1f", "\n").replace("\x0a", "\n")


def text_message_pieces(text: str, toggle: int = 0, seg_len: int = 16) -> List[bytes]:
    """Encode ``text`` as the 4-byte pieces carried in successive audio frames (for tests)."""
    raw = text.encode("utf-8")
    chunks = [raw[i:i + seg_len] for i in range(0, len(raw), seg_len)] or [b""]
    pieces: List[bytes] = [b"\xff\xff\xff\xff"]
    for sid, ch in enumerate(chunks):
        first, last = int(sid == 0), int(sid == len(chunks) - 1)
        hdr = np.concatenate([[toggle, first, last, 0], F.bits_from_int(len(ch) - 1, 4), [0],
                              F.bits_from_int(sid, 3), F.bits_from_int(0, 4)]).astype(np.uint8)
        hb = bytes(np.packbits(hdr).tolist())
        body = hb + ch
        crc = F.crc16(np.unpackbits(np.frombuffer(body, dtype=np.uint8)))
        seg = body + crc.to_bytes(2, "big")
        seg += b"\x00" * ((-len(seg)) % 4)
        pieces += [seg[i:i + 4] for i in range(0, len(seg), 4)]
        pieces.append(b"\xff\xff\xff\xff")
    return pieces


# --------------------------------------------------------------------------
# Audio superframe structure (no audio decoding)
# --------------------------------------------------------------------------


@dataclass
class AudioSuperframe:
    """Result of reading the 12-bit frame-border header of an audio stream (nothing is decoded)."""

    n_borders: int
    header_bytes: int
    borders_ok: bool                 # borders increase and stay inside the stream
    frame_lengths: List[int]         # bytes between consecutive borders
    trailing: int                    # bytes after the last border (last frame, CRCs, padding)
    payload: int


def audio_frame_counts(au) -> Tuple[int, int]:
    """(audio frames per superframe, number of 12-bit borders in the header) for an audio service.

    AAC in robustness modes A-D: 5 frames at 12 kHz, 10 at 24 kHz, header of N-1 borders.
    Opus (Dream extension): 20 frames with 20 borders.  xHE-AAC has no frame header.
    Returns (0, 0) when the layout is not known.
    """
    if au.opus_extension:
        return 20, 20
    if au.coding_code == 0:
        n = {12000: 5, 24000: 10}.get(au.sample_rate or 0, 0)
        return n, max(n - 1, 0)
    return 0, 0


def split_audio_superframe(stream: bytes, n_frames: int, n_borders: int, text_bytes: int = 0) -> AudioSuperframe:
    """Read the border header of an audio stream: ``n_borders`` 12-bit frame borders (end offsets
    of the frames, in bytes after the header; a border smaller than its predecessor wraps by 4096).
    Reports whether they are consistent.  No audio is decoded."""
    body = stream[: len(stream) - text_bytes] if text_bytes else stream
    bits = np.unpackbits(np.frombuffer(body, dtype=np.uint8))
    header_bits = 12 * n_borders + (4 if n_borders == 9 else 0)
    header_bytes = (header_bits + 7) // 8
    payload = max(len(body) - header_bytes, 0)
    lengths: List[int] = []
    prev = 0
    ok = n_borders > 0 and header_bits <= bits.size
    for i in range(n_borders if ok else 0):
        bd = F.int_from_bits(bits[12 * i:12 * i + 12])
        if bd < prev:
            bd += 4096
        lengths.append(bd - prev)
        prev = bd
    ok = ok and all(l > 0 for l in lengths) and prev <= payload
    return AudioSuperframe(n_borders, header_bytes, ok, lengths, payload - prev, payload)


# --------------------------------------------------------------------------
# MSC decoder: ties it together
# --------------------------------------------------------------------------


@dataclass
class MscFrame:
    index: int                      # multiplex frame counter (3 per superframe)
    streams: List[bytes]
    ber: float
    erased: float                   # fraction of cells that were missing at the time of decoding


class MscDecoder:
    """Per-multiplex-frame MSC decoder; (re)configure whenever FAC/SDC parameters change."""

    def __init__(self) -> None:
        self.key = None
        self.layout: Optional[MscLayout] = None
        self.deint: Optional[TimeDeinterleaver] = None
        self.streams_def: List[Tuple[int, int]] = []
        self.frames = 0
        self.last_ber = 0.0
        self.next_index: Optional[int] = None

    def configure(self, msc_mode: int, short_interleaver: bool, n_mux: int, prot_a: int, prot_b: int,
                  streams: List[Tuple[int, int]]) -> bool:
        key = (msc_mode, short_interleaver, n_mux, prot_a, prot_b, tuple(streams))
        if key == self.key:
            return self.layout is not None
        self.key = key
        self.frames = 0
        self.next_index = None
        self.streams_def = list(streams)
        if not supported(msc_mode):
            self.layout = self.deint = None
            return False
        try:
            self.layout = MscLayout(msc_mode, n_mux, prot_a, prot_b, sum(a for a, _ in streams))
            self.layout.step_types(0)           # validates the sizes
        except (AssertionError, IndexError, ZeroDivisionError):
            self.layout = self.deint = None
            return False
        self.deint = TimeDeinterleaver(n_mux, D_SHORT if short_interleaver else D_LONG)
        return True

    def push(self, index: int, cells: np.ndarray, weights: Optional[np.ndarray] = None) -> Optional[MscFrame]:
        """Add one received multiplex frame; return a decoded frame when one completes."""
        if self.layout is None or self.deint is None:
            return None
        if self.next_index is not None and index != self.next_index:
            gap = index - self.next_index
            if gap > self.deint.depth + 2 or gap < 0:
                self.deint = TimeDeinterleaver(self.layout.n_mux, self.deint.depth)
            else:
                # a short gap: feed erased frames so the interleaver memory stays aligned
                for miss in range(self.next_index, index):
                    self.deint.push(miss, None)
        self.next_index = index + 1
        res = self.deint.push(index, np.asarray(cells, dtype=np.complex128), weights)
        if res is None:
            return None
        done, block, erased = res
        if erased > 0.0:
            return None                 # incomplete at start-up: not decodable yet
        blk = msc_decode(block, self.layout, self.deint.last_weights)
        self.frames += 1
        self.last_ber = blk.ber
        return MscFrame(done, self.layout.split_streams(blk.bits, self.streams_def), blk.ber, erased)
