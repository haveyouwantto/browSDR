"""DRM30 (ETSI ES 201 980) OFDM receiver core: sync, channel estimation, FAC cells.

Stage 1 of a DRM decoder.  Pure DSP, no channel decoding yet: the receiver locks
to a DRM signal, equalises it with the pilot cells and hands out the 65 FAC
cells of every transmission frame as complex 4-QAM symbols (ideally the four
points (+-1 +-j)/sqrt(2)).

Pipeline (all at a fixed working rate ``FW`` = 24 kHz, twice the DRM clock)::

    IQ at channel rate -> FracResampler -> acquisition (CP correlation,
    integer carrier offset from frequency pilots, frame start from time
    pilots, spectrum occupancy from the carrier edges) -> per-symbol tracking
    (FFT, timing ramp in the frequency domain, CFO loop on frequency pilots,
    window slip) -> channel estimate from scattered gain references
    (linear in time, then in frequency) -> FAC cells

Conventions: carrier ``k`` sits at ``k * FW / N`` Hz around the reference
frequency (``k = 0``, unused); the receiver expects the DRM channel centred on
0 Hz of the complex baseband it is given (within about +-3 kHz).
"""

from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

import numpy as np

from . import drm_accel, drm_fec, drm_msc
from . import drm_tables as T

#: working sample rate (Hz); an integer multiple (2x) of the DRM clock 12 kHz
FW = 24000.0
OS = 2

SQRT2 = math.sqrt(2.0)
FAC_CELLS = 65

# --------------------------------------------------------------------------
# Resampler
# --------------------------------------------------------------------------


class FracResampler:
    """Streaming windowed-sinc resampler for complex baseband (any ratio).

    The filter is tabulated on a fixed grid of fractional phases, so a block only
    costs one gather and one dot product per output sample instead of rebuilding a
    Kaiser-windowed sinc (``np.i0``/``np.sinc``) every time - the per-block cost of
    the naive form dominated the whole DRM receiver at 24 094 -> 24 000 Hz.
    """

    #: fractional-phase resolution of the polyphase table (1/512 sample)
    PHASES = 512

    def __init__(self, in_rate: float, out_rate: float, taps: int = 32, beta: float = 8.0):
        self.in_rate = float(in_rate)
        self.out_rate = float(out_rate)
        self.ratio = self.in_rate / self.out_rate       # input samples per output sample
        self.L = int(taps)
        self.half = self.L // 2
        self.cut = min(1.0, 1.0 / self.ratio) * 0.94
        self.beta = float(beta)
        self._i0_beta = float(np.i0(beta))
        self._j = np.arange(-self.half + 1, self.half + 1, dtype=np.int64)
        self._taps = self._design()
        self.reset()

    def _design(self) -> np.ndarray:
        """Kaiser-windowed sinc for every fractional phase, DC-normalised."""
        f = np.arange(self.PHASES, dtype=np.float64) / self.PHASES
        t = self._j[None, :] - f[:, None]
        arg = np.clip(1.0 - (t / self.half) ** 2, 0.0, None)
        win = np.i0(self.beta * np.sqrt(arg)) / self._i0_beta
        h = self.cut * np.sinc(self.cut * t) * win
        h /= np.maximum(h.sum(axis=1, keepdims=True), 1e-9)
        return np.ascontiguousarray(h, dtype=np.float32)

    def reset(self) -> None:
        self._buf = np.zeros(self.L, dtype=np.complex64)
        self._pos = float(self.half)

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.complex64)
        if abs(self.ratio - 1.0) < 1e-9:
            return x
        if x.size == 0:
            return np.zeros(0, dtype=np.complex64)
        buf = np.concatenate([self._buf, x])
        last = buf.size - 1 - self.half
        if last < self._pos:
            self._buf = buf
            return np.zeros(0, dtype=np.complex64)
        n_out = int((last - self._pos) // self.ratio) + 1
        p = self._pos + np.arange(n_out, dtype=np.float64) * self.ratio
        i0 = np.floor(p).astype(np.int64)
        phase = np.rint((p - i0) * self.PHASES).astype(np.int64) % self.PHASES
        y = np.einsum("nl,nl->n", buf[i0[:, None] + self._j[None, :]], self._taps[phase])
        p_next = p[-1] + self.ratio
        drop = max(0, int(math.floor(p_next)) - self.half)
        self._buf = buf[drop:]
        self._pos = p_next - drop
        return y.astype(np.complex64)


# --------------------------------------------------------------------------
# Mode grid: carrier map, pilots, FAC cells
# --------------------------------------------------------------------------


def valid_spectrum_occupancies(mode: str) -> List[int]:
    col = "ABCD".index(mode)
    return [
        so
        for so in range(6)
        if not (T.CARRIER_KMIN[so][col] == 0 and T.CARRIER_KMAX[so][col] == 0)
    ]


class ModeGrid:
    """Time-frequency structure of one transmission frame (robustness mode + SO)."""

    def __init__(self, mode: str, so: int, os_factor: Optional[int] = None):
        if mode not in T.MODES:
            raise ValueError(f"unknown robustness mode {mode!r}")
        tu12, tg12, nsym = T.MODE_TIMING[mode]
        col = "ABCD".index(mode)
        kmin, kmax = T.CARRIER_KMIN[so][col], T.CARRIER_KMAX[so][col]
        if kmin == 0 and kmax == 0:
            raise ValueError(f"mode {mode} has no spectrum occupancy {so}")
        if os_factor is None:
            os_factor = 4 if int(so) >= 4 else OS
        self.mode = mode
        self.so = int(so)
        self.os_factor = int(os_factor)
        self.fw = 12000.0 * self.os_factor
        self.N = tu12 * self.os_factor
        self.Tg = tg12 * self.os_factor
        self.Ts = self.N + self.Tg
        self.nsym = nsym
        self.kmin, self.kmax = int(kmin), int(kmax)
        self.k = np.arange(self.kmin, self.kmax + 1)
        self.nk = self.k.size
        self.spacing = self.fw / self.N
        spec = T.MODES[mode]
        self._spec = spec
        self.x, self.y, self.k0 = spec["const"]
        boosted = set(spec["gain"][so])

        self.scat_idx: List[np.ndarray] = []      # per symbol: indices into self.k
        self.scat_val: List[np.ndarray] = []
        self.lat_rows: List[Tuple[np.ndarray, np.ndarray]] = []
        self.freq_idx = np.array([c - self.kmin for c, _ in spec["freq"]], dtype=np.int64)
        if (self.freq_idx < 0).any() or (self.freq_idx >= self.nk).any():
            raise ValueError("frequency references outside the occupied carriers")
        self.freq_val: List[np.ndarray] = []
        tps = [(c, ph) for c, ph in spec["time"] if self.kmin <= c <= self.kmax]
        self.time_idx = np.array([c - self.kmin for c, _ in tps], dtype=np.int64)
        self.time_val = np.array(
            [SQRT2 * np.exp(2j * np.pi * ph / 1024.0) for _, ph in tps],
            dtype=np.complex128,
        )

        for s in range(nsym):
            kk, vv = self._scattered(s, boosted)
            self.scat_idx.append(kk - self.kmin)
            self.scat_val.append(vv)
            self.freq_val.append(self._freq_values(s))
        # the standard gives frequency/time references precedence over gain references
        for s in range(nsym):
            ks = {int(c): v for c, v in zip(self.scat_idx[s], self.scat_val[s])}
            if s == 0:
                for c, v in zip(self.time_idx, self.time_val):
                    ks[int(c)] = complex(v)
            for c, v in zip(self.freq_idx, self.freq_val[s]):
                ks[int(c)] = complex(v)
            keys = sorted(ks)
            self.scat_idx[s] = np.array(keys, dtype=np.int64)
            self.scat_val[s] = np.array([ks[c] for c in keys], dtype=np.complex128)

        # lattice carriers per row n (= s mod y): used for time interpolation
        self.row_idx: List[np.ndarray] = []
        for n in range(self.y):
            base = self.k0 + self.x * n
            lo = math.ceil((self.kmin - base) / (self.x * self.y))
            hi = math.floor((self.kmax - base) / (self.x * self.y))
            ks = np.array([base + self.x * self.y * p for p in range(lo, hi + 1)])
            self.row_idx.append(ks - self.kmin)
        # SDC cells: every cell of the first 2 (modes A, B) or 3 (C, D) symbols of a
        # superframe that is not a reference cell, an unused carrier or a FAC cell
        self.sdc_syms = (0, 1) if mode in ("A", "B") else (0, 1, 2)
        self.sdc_idx: Dict[int, np.ndarray] = {}
        for s in self.sdc_syms:
            pil = set(self.scat_idx[s].tolist())
            fac = {c - self.kmin for ss, c in spec["fac"] if ss == s}
            unused = {i for i, kk in enumerate(self.k) if kk == 0 or (mode == "A" and abs(kk) == 1)}
            self.sdc_idx[s] = np.array(
                [i for i in range(self.nk) if i not in pil | fac | unused], dtype=np.int64
            )
        self.n_sdc = int(sum(v.size for v in self.sdc_idx.values()))
        # MSC cells per position of the frame in the superframe (0 = first frame, which
        # also carries the SDC): everything that is not a reference, FAC, SDC or unused cell
        self.msc_idx: List[Dict[int, np.ndarray]] = []
        for pos in range(3):
            per_sym: Dict[int, np.ndarray] = {}
            for s in range(nsym):
                taken = set(self.scat_idx[s].tolist())
                taken |= {c - self.kmin for ss, c in spec["fac"] if ss == s}
                taken |= {i for i, kk in enumerate(self.k) if kk == 0 or (mode == "A" and abs(kk) == 1)}
                if pos == 0 and s in self.sdc_idx:
                    taken |= set(self.sdc_idx[s].tolist())
                per_sym[s] = np.array([i for i in range(self.nk) if i not in taken], dtype=np.int64)
            self.msc_idx.append(per_sym)
        self.n_msc_frame = [int(sum(v.size for v in d.values())) for d in self.msc_idx]
        total = sum(self.n_msc_frame)
        self.n_mux = total // 3                  # useful MSC cells per multiplex frame (N_MUX)
        self.n_dummy = total - 3 * self.n_mux    # unused cells at the end of the superframe
        # FAC cells in transmission order, grouped by symbol
        self.fac_syms = sorted({s for s, _ in spec["fac"]})
        self.fac_by_sym: Dict[int, Tuple[np.ndarray, np.ndarray]] = {}
        for s in self.fac_syms:
            order = [i for i, (ss, _) in enumerate(spec["fac"]) if ss == s]
            cars = [spec["fac"][i][1] - self.kmin for i in order]
            self.fac_by_sym[s] = (np.array(cars, dtype=np.int64), np.array(order, dtype=np.int64))

    def _scattered(self, s: int, boosted) -> Tuple[np.ndarray, np.ndarray]:
        spec = self._spec
        x, y, k0 = self.x, self.y, self.k0
        n, m = s % y, s // y
        base = k0 + x * n
        lo = math.ceil((self.kmin - base) / (x * y))
        hi = math.floor((self.kmax - base) / (x * y))
        ks, vs = [], []
        for p in range(lo, hi + 1):
            k = base + x * y * p
            phase = (
                4 * spec["Z"][n][m] + p * spec["W"][n][m] + p * p * (1 + s) * spec["Q"]
            ) % 1024
            amp = 2.0 if k in boosted else SQRT2
            ks.append(k)
            vs.append(amp * np.exp(2j * np.pi * phase / 1024.0))
        return np.array(ks, dtype=np.int64), np.array(vs, dtype=np.complex128)

    def _freq_values(self, s: int) -> np.ndarray:
        out = []
        for i, (_, ph) in enumerate(self._spec["freq"]):
            if self.mode == "D" and i != len(self._spec["freq"]) - 1 and (s % 2) == 1:
                ph = (ph + 512) % 1024
            out.append(SQRT2 * np.exp(2j * np.pi * ph / 1024.0))
        return np.array(out, dtype=np.complex128)


# --------------------------------------------------------------------------
# Acquisition
# --------------------------------------------------------------------------


@dataclass
class Acquisition:
    mode: str
    so: int
    f_total: float          # carrier offset to remove (Hz)
    w0: int                 # window start (index into the acquisition buffer) of a symbol 0
    tau: float              # channel delay estimate relative to the FFT window (samples)
    delta: int              # intended FFT window offset into the cyclic prefix (samples)
    cp_metric: float
    pilot_metric: float
    frame_metric: float
    so_edge_db: float
    scores: Dict[str, float] = field(default_factory=dict)


def _cp_scan(x: np.ndarray, tu: int, tg: int) -> Optional[Tuple[float, int, complex, np.ndarray]]:
    ts = tu + tg
    n = x.size
    if n < tu + 12 * ts:
        return None
    a = x[tu:]
    b = x[:-tu]
    c = a * np.conj(b)
    e = 0.5 * (a.real ** 2 + a.imag ** 2 + b.real ** 2 + b.imag ** 2)
    cs = np.concatenate([[0.0], np.cumsum(c)])
    es = np.concatenate([[0.0], np.cumsum(e)])
    m = c.size - tg + 1
    g = cs[tg:tg + m] - cs[:m]
    en = es[tg:tg + m] - es[:m]
    kk = m // ts
    if kk < 8:
        return None
    gs = g[: kk * ts].reshape(kk, ts).sum(axis=0)
    ens = en[: kk * ts].reshape(kk, ts).sum(axis=0)
    rho = np.abs(gs) / (ens + 1e-18)
    tau = int(np.argmax(rho))
    return float(rho[tau]), tau, complex(gs[tau]), rho


def _symbol_ffts(x: np.ndarray, w_first: int, ts: int, n: int, count: int) -> np.ndarray:
    idx = w_first + ts * np.arange(count)[:, None] + np.arange(n)[None, :]
    return np.fft.fft(x[idx], axis=1)


def detect_spectrum_occupancy(
    mode: str, power: np.ndarray, n: int
) -> Tuple[Optional[int], float]:
    """Pick the spectrum occupancy whose carrier edges best match ``power`` (per FFT bin)."""
    best, best_score = None, -1e9
    col = "ABCD".index(mode)
    eps = 1e-18
    half_n = n // 2
    for so in valid_spectrum_occupancies(mode):
        kmin, kmax = T.CARRIER_KMIN[so][col], T.CARRIER_KMAX[so][col]
        if max(abs(kmin), abs(kmax)) + 9 > half_n:
            continue
        lo_in = power[np.arange(kmin + 1, kmin + 5) % n].mean()
        lo_out = power[np.arange(kmin - 8, kmin - 2) % n].mean()
        hi_in = power[np.arange(kmax - 4, kmax) % n].mean()
        hi_out = power[np.arange(kmax + 3, kmax + 9) % n].mean()
        score = min(10 * math.log10((lo_in + eps) / (lo_out + eps)),
                    10 * math.log10((hi_in + eps) / (hi_out + eps)))
        if score > best_score:
            best, best_score = so, score
    return best, best_score


def acquire(
    x: np.ndarray,
    so_hint: Optional[int] = None,
    modes: Tuple[str, ...] = ("A", "B", "C", "D"),
    max_offset_hz: float = 3000.0,
    so_force: Optional[int] = None,
    os_factor: Optional[int] = None,
) -> Optional[Acquisition]:
    """Find robustness mode, carrier offset, symbol timing and frame start in ``x``."""
    x = np.asarray(x, dtype=np.complex128)
    if x.size < 2000:
        return None
    if os_factor is None:
        os_factor = 4 if (so_force is not None and so_force >= 4) or (so_hint is not None and so_hint >= 4) else OS
    fw = 12000.0 * os_factor
    scores: Dict[str, float] = {}
    best = None
    for mode in modes:
        tu12, tg12, _ = T.MODE_TIMING[mode]
        res = _cp_scan(x, tu12 * os_factor, tg12 * os_factor)
        if res is None:
            continue
        rho_max, tau, g, rho = res
        scores[mode] = rho_max
        if best is None or rho_max > best[0]:
            best = (rho_max, mode, tau, g, rho)
    if best is None:
        return None
    rho_max, mode, tau, g, rho = best
    floor = float(np.median(rho))
    if rho_max < 0.12 or rho_max < 2.5 * floor:
        return None

    tu12, tg12, nsym = T.MODE_TIMING[mode]
    n, tg = tu12 * os_factor, tg12 * os_factor
    ts = n + tg
    spacing = fw / n
    f_frac = float(np.angle(g)) * fw / (2.0 * np.pi * n)
    delta = max(2, tg // 8)

    nsyms = min(60, (x.size - tau - tg - n) // ts - 1)
    if nsyms < 12:
        return None
    t = np.arange(x.size)
    xr = x * np.exp(-2j * np.pi * f_frac * t / fw)
    w_first = tau + tg - delta
    X = _symbol_ffts(xr, w_first, ts, n, nsyms)

    # --- integer carrier offset from the frequency references ------------------
    spec = T.MODES[mode]
    kf = np.array([c for c, _ in spec["freq"]])
    pf = SQRT2 * np.exp(2j * np.pi * np.array([ph for _, ph in spec["freq"]]) / 1024.0)
    dmax = int(round(max_offset_hz / spacing))
    deltas = np.arange(-dmax, dmax + 1)
    idx = (kf[None, :] + deltas[:, None]) % n
    a = X[:, idx] / pf[None, None, :]
    num = np.zeros(deltas.size)
    den = np.zeros(deltas.size)
    for i, j in ((0, 1), (1, 2), (0, 2)):
        # each pair has its own (constant) phase slope: coherent over symbols only
        prod = a[:, :, i] * np.conj(a[:, :, j])
        num += np.abs(prod.sum(axis=0))
        den += np.abs(prod).sum(axis=0)
    fscore = num / (den + 1e-18)
    d_best = int(np.argmax(fscore))
    pilot_metric = float(fscore[d_best])
    others = np.delete(fscore, d_best)
    if pilot_metric < 0.35 or pilot_metric < 2.0 * float(np.median(others) + 1e-9):
        return None
    delta_bins = int(deltas[d_best])
    f_total = f_frac + delta_bins * spacing

    # --- re-derotate with the full offset, spectrum occupancy, frame start ----
    xr = x * np.exp(-2j * np.pi * f_total * t / fw)
    X = _symbol_ffts(xr, w_first, ts, n, nsyms)
    power = (np.abs(X) ** 2).mean(axis=0)
    so, so_db = detect_spectrum_occupancy(mode, power, n)
    if so_force is not None and so_force in valid_spectrum_occupancies(mode):
        so = so_force
    elif so is None or so_db < 4.0:
        so = so_hint if so_hint is not None and so_hint in valid_spectrum_occupancies(mode) else None
    if so is None:
        return None
    grid = ModeGrid(mode, so, os_factor=os_factor)

    tp_k = grid.time_idx + grid.kmin
    u = X[:, tp_k % n] / grid.time_val[None, :]
    taus = np.arange(-n // 8, tg + n // 8 + 1)
    e = np.exp(2j * np.pi * np.outer(taus, tp_k) / n)
    d = np.abs(e @ u.T)                       # (n_tau, nsyms)
    den_t = np.abs(u).sum(axis=1)[None, :]
    metric_i = (d / (den_t + 1e-18)).max(axis=0)
    fold = np.array([metric_i[r::nsym].mean() for r in range(nsym)])
    r_best = int(np.argmax(fold))
    frame_metric = float(fold[r_best] / (np.median(fold) + 1e-9))
    if fold[r_best] < 0.45 or frame_metric < 1.4:
        return None
    sel = np.arange(r_best, nsyms, nsym)
    tau_hat = float(taus[int(np.argmax((d[:, sel]).mean(axis=1)))])
    # Refine delay using coherent y-symbol scattered-pilot groups (unambiguous spacing x)
    n_blk = (nsyms - r_best) // grid.y
    if n_blk >= 1:
        pdp = np.zeros(taus.size, dtype=np.float64)
        for blk in range(n_blk):
            ks_list, hs_list = [], []
            for j in range(grid.y):
                sym_i = r_best + blk * grid.y + j
                sm = (blk * grid.y + j) % nsym
                ks_l = grid.k[grid.scat_idx[sm]]
                ks_list.append(ks_l)
                hs_list.append(X[sym_i, ks_l % n] / grid.scat_val[sm])
            ks_b = np.concatenate(ks_list)
            hs_b = np.concatenate(hs_list)
            pdp += np.abs(np.exp(2j * np.pi * np.outer(taus, ks_b) / n) @ hs_b) ** 2
        tau_hat = float(taus[int(np.argmax(pdp))])
    return Acquisition(
        mode=mode, so=so, f_total=f_total, w0=int(w_first + r_best * ts), tau=tau_hat,
        delta=delta, cp_metric=float(rho_max), pilot_metric=pilot_metric,
        frame_metric=frame_metric, so_edge_db=float(so_db), scores=scores,
    )


# --------------------------------------------------------------------------
# Tracking receiver
# --------------------------------------------------------------------------


def _ideal_levels(name: str) -> np.ndarray:
    return {
        "4-QAM": np.array([-1.0, 1.0]) / math.sqrt(2.0),
        "16-QAM": np.array([-3.0, -1.0, 1.0, 3.0]) / math.sqrt(10.0),
        "64-QAM": np.array([-7.0, -5.0, -3.0, -1.0, 1.0, 3.0, 5.0, 7.0]) / math.sqrt(42.0),
    }[name]


#: noise-variance candidates fitted by the blind constellation classifier
_LL_VARIANCES = np.geomspace(1e-5, 0.6, 28)


def constellation_mer(cells: np.ndarray, name: str) -> float:
    """MER (dB) of unit-power cells against the nearest point of a square QAM grid."""
    lv = _ideal_levels(name)
    c = np.asarray(cells)
    dec = lv[np.abs(c.real[:, None] - lv[None, :]).argmin(1)] + 1j * lv[
        np.abs(c.imag[:, None] - lv[None, :]).argmin(1)
    ]
    err = float(np.mean(np.abs(c - dec) ** 2))
    return 10.0 * math.log10(1.0 / max(err, 1e-9))


def identify_constellation(cells: np.ndarray, max_cells: int = 1500) -> Tuple[Optional[str], Dict[str, float]]:
    """Blind classification of equalised unit-power cells as 4-, 16- or 64-QAM.

    Compares the best-case mean log-likelihood of each square grid under a
    Gaussian noise model (variance fitted per grid), which penalises the finer
    grid's tendency to "explain" noise.  The three 64-QAM mappings of the
    standard (SM, HMsym, HMmix) share one point grid, so they cannot be told
    apart here; the FAC signals which one is used.
    Returns (best name or None, {name: mean log-likelihood}).
    """
    c = np.asarray(cells, dtype=np.complex128)
    c = c[np.isfinite(c)]
    if c.size < 64:
        return None, {}
    if c.size > max_cells:
        c = c[np.linspace(0, c.size - 1, max_cells).astype(int)]
    c = c / math.sqrt(float(np.mean(np.abs(c) ** 2)) + 1e-18)
    re = np.ascontiguousarray(c.real)
    im = np.ascontiguousarray(c.imag)
    scores: Dict[str, float] = {}
    for name in ("4-QAM", "16-QAM", "64-QAM"):
        best, _ = drm_accel.qam_best_ll(re, im, _ideal_levels(name), _LL_VARIANCES)
        scores[name] = best
    return max(scores, key=scores.get), scores


@dataclass
class FacFrame:
    """One transmission frame: equalised FAC cells, their decoding, and (once per
    superframe) the equalised SDC cells."""

    index: int
    cells: np.ndarray                          # 65 complex64 FAC cells, transmission order
    mer_db: float
    crc_ok: bool = False
    info: Optional[drm_fec.FacInfo] = None
    ber: float = 0.0                           # raw bit error rate of the FAC
    frame_pos: Optional[int] = None            # 0..2 position in the superframe (None = unknown)
    sdc_cells: Optional[np.ndarray] = None     # complex64, only on the first frame of a superframe
    sdc_mer_db: Optional[float] = None
    msc_cells: Optional[np.ndarray] = None     # complex64, this frame's MSC cells (dummies removed)
    msc_mer_db: Optional[float] = None         # vs the grid signalled by the FAC
    sdc: Optional[drm_fec.SdcResult] = None    # decoded SDC block (superframe-first frames only)
    msc_frames: List[drm_msc.MscFrame] = field(default_factory=list)   # multiplex frames decoded now


def _sdc_mer(cells: np.ndarray, sdc_mode: int) -> float:
    """MER of SDC cells against the ideal 4-QAM (mode 1) or 16-QAM (mode 0) points."""
    if sdc_mode == 1:
        dec = (np.sign(cells.real) + 1j * np.sign(cells.imag)) / SQRT2
    else:
        lv = np.array([-3.0, -1.0, 1.0, 3.0]) / math.sqrt(10.0)
        dec = lv[np.abs(cells.real[:, None] - lv[None, :]).argmin(1)] + 1j * lv[
            np.abs(cells.imag[:, None] - lv[None, :]).argmin(1)
        ]
    err = float(np.mean(np.abs(cells - dec) ** 2))
    return 10.0 * math.log10(1.0 / max(err, 1e-9))


class DrmReceiver:
    """Streaming DRM30 receiver front end producing equalised FAC cells."""

    ACQ_SECONDS = 1.6
    RETRY_SECONDS = 0.5
    LOCK_MIN_COH = 0.30
    LOCK_LOSS_FRAMES = 4
    MSC_ID_RECHECK = 100          # frames between blind MSC re-classifications once stable
    WIENER_MIN_PILOTS = 6         # fewer pilot estimates than this: keep the linear interpolation

    def __init__(self, in_rate: float = FW, so_hint: Optional[int] = None, os_factor: Optional[int] = None):
        self.in_rate = float(in_rate)
        self.so_hint = so_hint
        if os_factor is None:
            os_factor = 4 if (so_hint is not None and so_hint >= 4) else OS
        self.os_factor = int(os_factor)
        self.fw = 12000.0 * self.os_factor
        self.rs = FracResampler(in_rate, self.fw)
        self.reset()

    # ------------------------------------------------------------- state
    def reset(self) -> None:
        self.rs.reset()
        self._buf = np.zeros(0, dtype=np.complex64)
        self._buf0 = 0                 # absolute index of _buf[0]
        self._total = 0
        self._since_try = 10 ** 9      # allow an immediate first attempt
        self.locked = False
        self.grid: Optional[ModeGrid] = None
        self.acq: Optional[Acquisition] = None
        self.cfo_hz = 0.0
        self.timing = 0.0
        self.coherence = 0.0
        self.fac_mer_db: Optional[float] = None
        self.frames = 0
        self._bad_frames = 0
        self.fac_info: Optional[drm_fec.FacInfo] = None
        self.fac_services: Dict[int, drm_fec.FacInfo] = {}
        self.fac_ok = 0
        self.fac_total = 0
        self.fac_last_ok: Optional[bool] = None
        self.sdc_mer_db: Optional[float] = None
        self.msc_mer_db: Optional[float] = None
        self.channel_h: Optional[np.ndarray] = None
        self._ir_err_smooth: Optional[float] = None
        self.msc_dec = drm_msc.MscDecoder()
        self.msc_ok = 0                                # multiplex frames decoded
        self.msc_bytes = 0
        self.msc_ber = 0.0
        self.msc_streams: List[bytes] = []             # streams of the latest decoded frame
        self.text = drm_msc.TextMessageDecoder()
        self.audio_sf: Optional[drm_msc.AudioSuperframe] = None
        self._sf_msc: Dict[int, Dict[int, np.ndarray]] = {}
        self._sf_msc_w: Dict[int, Dict[int, np.ndarray]] = {}
        self.sdc_ok = 0
        self.sdc_total = 0
        self.sdc_last_ok: Optional[bool] = None
        self.sdc_ber = 0.0
        self.sdc_info = drm_fec.SdcInfo()
        self.msc_detected: Optional[str] = None       # blind classification of the MSC grid
        self.msc_scores: Dict[str, float] = {}
        # Wiener (MMSE) channel interpolation instead of the plain linear one
        self.wiener = os.environ.get("BROWSDR_DRM_NO_WIENER", "").strip().lower() not in (
            "1", "true", "yes", "on")
        self._msc_recent: List[np.ndarray] = []
        self._msc_stable = 0                          # consecutive identical classifications
        self._msc_checked = -10 ** 9                  # frame index of the last classification
        self._forced_so: Optional[int] = None
        self._so_mismatch = 0

    @property
    def mode_name(self) -> str:
        return f"{self.grid.mode}" if self.grid else "--"

    @property
    def so_hz(self) -> float:
        return T.SPECTRUM_OCCUPANCY_HZ[self.grid.so] if self.grid else 0.0

    def _lock(self, acq: Acquisition) -> None:
        g = ModeGrid(acq.mode, acq.so, os_factor=self.os_factor)
        self.grid, self.acq = g, acq
        self.locked = True
        self._w = int(acq.w0)           # absolute index of next FFT window start
        self._s = 0                     # frame symbol index of that window
        self._f = acq.f_total
        self._phi = 2.0 * np.pi * self._f * self._w / self.fw
        self._tau = float(acq.tau)
        self._tau_rate = 0.0
        self._delta = float(acq.delta)
        self._n_ar = np.arange(g.N)
        self._k_ramp = g.k.astype(np.float64)
        self._hist: Dict[int, dict] = {}
        self._sym_count = 0
        self._prev_fp: Optional[np.ndarray] = None
        self._fac_acc: Dict[int, np.ndarray] = {}
        self._fac_w: Dict[int, np.ndarray] = {}
        self._eq_buf: Dict[int, Dict[int, np.ndarray]] = {}
        self._eq_w: Dict[int, Dict[int, np.ndarray]] = {}
        self._fac_done: Dict[int, Tuple[np.ndarray, "drm_fec.FacResult", float]] = {}
        self._sf_offset: Optional[int] = None
        self._sf_msc = {}
        self._sf_msc_w = {}
        self.msc_dec = drm_msc.MscDecoder()
        self.text = drm_msc.TextMessageDecoder()
        self.audio_sf = None
        self.msc_streams = []
        self._sdc_mode: Optional[int] = None
        self._frame_no = 0
        self._bad_frames = 0
        self.cfo_hz = self._f
        self.timing = self._tau
        self._ir_err_smooth = None

    # ------------------------------------------------------------- input
    def push(self, y: np.ndarray) -> List[FacFrame]:
        """Feed complex baseband at the input rate; return newly completed FAC frames."""
        x = self.rs.process(np.asarray(y, dtype=np.complex64))
        out: List[FacFrame] = []
        if x.size == 0:
            return out
        self._buf = np.concatenate([self._buf, x])
        self._total += x.size
        self._since_try += x.size
        if not self.locked:
            self._search()
        if self.locked:
            out = self._track()
        return out

    # ------------------------------------------------------- acquisition
    def _search(self) -> None:
        need = int(self.ACQ_SECONDS * self.fw)
        if self._buf.size < need:
            return
        if self._since_try < int(self.RETRY_SECONDS * self.fw):
            return
        self._since_try = 0
        max_off = 5000.0 if self.os_factor >= 4 else 3000.0
        acq = acquire(
            self._buf[-need:],
            so_hint=self.so_hint,
            max_offset_hz=max_off,
            so_force=self._forced_so,
            os_factor=self.os_factor,
        )
        if acq is None:
            keep = need // 2
            drop = self._buf.size - keep
            self._buf = self._buf[drop:]
            self._buf0 += drop
            return
        base = self._buf.size - need
        acq.w0 += base
        self._lock(acq)
        self._w += self._buf0

    # ----------------------------------------------------------- tracking
    def _track(self) -> List[FacFrame]:
        g = self.grid
        out: List[FacFrame] = []
        while self.locked and (self._w - self._buf0) + g.N <= self._buf.size:
            frame = self._process_symbol()
            if frame is not None:
                out.append(frame)
        # trim consumed samples
        keep_from = self._w - 2 * g.Ts
        drop = keep_from - self._buf0
        if self.locked and drop > 4 * g.Ts:
            self._buf = self._buf[drop:]
            self._buf0 += drop
        return out

    def _process_symbol(self) -> Optional[FacFrame]:
        g = self.grid
        s = self._s
        i0 = self._w - self._buf0
        seg = self._buf[i0:i0 + g.N].astype(np.complex128)
        rot = np.exp(-1j * (self._phi + 2.0 * np.pi * self._f / self.fw * self._n_ar))
        spec = np.fft.fft(seg * rot)
        xk = spec[g.k % g.N] * np.exp(2j * np.pi * self._k_ramp * self._tau / g.N)

        # ---- per-symbol measurements ----------------------------------------
        sidx = g.scat_idx[s]
        pv = g.scat_val[s]
        hp = xk[sidx] / pv
        rec = {"s": s, "x": xk, "hp": hp}
        self._hist[self._sym_count] = rec

        # timing: slope of the gain-reference phase between neighbouring lattice carriers
        step = g.x * g.y
        lat = g.row_idx[s % g.y]
        lat_h = xk[lat] / self._val_at(s, lat)
        r = np.sum(lat_h[1:] * np.conj(lat_h[:-1]))
        d_tau = -float(np.angle(r)) * g.N / (2.0 * np.pi * step)

        # carrier offset: frequency references, symbol to symbol
        fp = xk[g.freq_idx] / g.freq_val[s]
        d_f = 0.0
        if self._prev_fp is not None:
            d_f = float(np.angle(np.sum(fp * np.conj(self._prev_fp)))) * self.fw / (2.0 * np.pi * g.Ts)
        self._prev_fp = fp

        # lock quality: time references coherence in the first symbol of a frame
        if s == 0:
            u = xk[g.time_idx] / g.time_val
            self.coherence = float(np.abs(u.sum()) / (np.abs(u).sum() + 1e-18))
            if self.coherence < self.LOCK_MIN_COH:
                self._bad_frames += 1
            else:
                self._bad_frames = 0

        # Guard against 2*pi aliasing of the step = x*y slope (period N/step < Tg)
        half_alias = min(g.Tg // 2, max(4, g.N // (4 * step)))
        if self._ir_err_smooth is not None and abs(self._ir_err_smooth) > half_alias:
            d_tau = max(-1.5, min(1.5, self._ir_err_smooth))
            rate_gain = 0.0
        else:
            if self.coherence < 0.4:
                d_tau *= 0.25
            rate_gain = 0.002 if (self.coherence >= 0.65 and abs(d_tau) <= 3.0) else 0.0

        # loops
        self._tau_rate = max(-0.4, min(0.4, self._tau_rate + rate_gain * d_tau))
        self._tau += 0.15 * d_tau + self._tau_rate
        self._f += 0.25 * d_f
        slip = 0
        if self._tau > self._delta + 1.5:
            slip = 1
        elif self._tau < self._delta - 1.5:
            slip = -1
        self._tau -= slip
        adv = g.Ts + slip
        self._w += adv
        self._phi += 2.0 * np.pi * self._f * adv / self.fw
        self._phi = math.fmod(self._phi, 2.0 * np.pi)
        self.cfo_hz = self._f
        self.timing = self._tau

        # ---- delayed equalisation of symbol (count - 2) ----------------------
        frame = None
        e = self._sym_count - 2
        if e >= 0 and e in self._hist:
            frame = self._equalise(e)
        for old in [c for c in self._hist if c < self._sym_count - 6]:
            del self._hist[old]

        self._sym_count += 1
        self._s = (s + 1) % g.nsym
        if self._bad_frames >= self.LOCK_LOSS_FRAMES:
            self._drop_lock()
        return frame

    def _val_at(self, s: int, idx: np.ndarray) -> np.ndarray:
        g = self.grid
        pos = np.searchsorted(g.scat_idx[s], idx)
        return g.scat_val[s][pos]

    def _channel(self, e: int) -> np.ndarray:
        """Channel estimate for all carriers of symbol counter ``e``."""
        g = self.grid
        rec = self._hist[e]
        s = rec["s"]
        ks_all, h_all, diffs = [], [], []
        for n in range(g.y):
            lat = g.row_idx[n]
            d = (s - n) % g.y
            e_prev, e_next = e - d, e - d + g.y
            hp = self._hist.get(e_prev)
            hn = self._hist.get(e_next) if d > 0 else None
            if hp is None and hn is None:
                continue
            if hp is not None:
                hv = hp["x"][lat] / self._val_at(hp["s"], lat)
            if hn is not None:
                hnv = hn["x"][lat] / self._val_at(hn["s"], lat)
            if hp is not None and hn is not None:
                w = d / g.y
                h = (1.0 - w) * hv + w * hnv
                diffs.append(hv - hnv)      # noise probe: same pilots, y symbols apart
            else:
                h = hv if hp is not None else hnv
            ks_all.append(lat)
            h_all.append(h)
        if not ks_all:
            return np.ones(g.nk, dtype=np.complex128)
        kk = np.concatenate(ks_all)
        hh = np.concatenate(h_all)
        # frequency references give direct estimates at their own carriers
        fidx = g.freq_idx
        hf = rec["x"][fidx] / g.freq_val[s]
        kk = np.concatenate([kk, fidx])
        hh = np.concatenate([hh, hf])
        order = np.argsort(kk, kind="stable")
        kk, hh = kk[order], hh[order]
        uk, ui = np.unique(kk, return_index=True)
        hh = hh[ui]
        grid_i = np.arange(g.nk)
        if self.wiener and len(uk) >= self.WIENER_MIN_PILOTS:
            sigma2 = None
            if diffs:
                # the probe also sees the channel change between the two symbols, so
                # halve it: over-estimating the noise makes the Wiener filter smooth
                # away real fast-fading structure
                dv = np.concatenate(diffs)
                sigma2 = 0.25 * float(np.mean(np.abs(dv) ** 2))
            wiener = self._wiener(uk, hh, grid_i, sigma2)
            if wiener is not None:
                return wiener
        return np.interp(grid_i, uk, hh.real) + 1j * np.interp(grid_i, uk, hh.imag)

    def _wiener(self, uk: np.ndarray, hh: np.ndarray, grid_i: np.ndarray,
                sigma2: Optional[float] = None) -> Optional[np.ndarray]:
        """Wiener filtering of the channel estimate in the delay domain.

        The linearly interpolated estimate is transformed to its impulse response,
        every tap is scaled by ``|h_tau|^2 / (|h_tau|^2 + sigma^2/N)`` (the MMSE gain
        for that tap) and the result is transformed back.  Taps that only carry noise
        are attenuated, real echoes - including the ones that fall outside the guard
        interval because of the receiver's timing offset - are kept, and no matrix
        inversion is involved, so it stays stable on flat and multipath channels
        alike.  ``sigma2`` is the per-carrier noise power measured on the pilots.
        """
        g = self.grid
        n = int(g.N)
        if n < 16 or uk.size < self.WIENER_MIN_PILOTS:
            return None
        if sigma2 is None or not np.isfinite(sigma2) or sigma2 <= 0.0:
            sigma2 = self._pilot_noise(hh, uk)
        if sigma2 is None:
            return None
        lin = np.interp(grid_i, uk, hh.real) + 1j * np.interp(grid_i, uk, hh.imag)
        full = np.zeros(n, dtype=np.complex128)
        full[g.k % n] = lin
        ir = np.fft.ifft(full)
        power = ir.real * ir.real + ir.imag * ir.imag
        noise_tap = float(sigma2) / n
        signal = np.clip(power - noise_tap, 0.0, None)
        gain = signal / (signal + noise_tap + 1e-30)
        filtered = np.fft.fft(ir * gain)
        return filtered[g.k % n]

    @staticmethod
    def _pilot_noise(hh: np.ndarray, uk: np.ndarray) -> Optional[float]:
        """Noise variance of the pilot estimates from their residual to the neighbours.

        Only used when no time-domain probe is available (start of a lock): for a
        slowly varying channel the second difference of the pilots is dominated by
        noise, so ``|h[i] - (h[i-1]+h[i+1])/2|^2`` scaled by 2/3 estimates it.  The
        value is capped at a quarter of the mean pilot power so that a strongly
        frequency-selective channel cannot make the filter over-cautious.
        """
        if hh.size < 5 or np.any(np.diff(uk) <= 0):
            return None
        res = hh[1:-1] - 0.5 * (hh[:-2] + hh[2:])
        var = float(np.mean(np.abs(res) ** 2)) * (2.0 / 3.0)
        ref = float(np.mean(np.abs(hh) ** 2))
        if not np.isfinite(var) or ref <= 0.0:
            return None
        return max(min(var, 0.25 * ref), 1e-9 * ref)

    def _equalise(self, e: int) -> Optional[FacFrame]:
        """Equalise symbol counter ``e``; return a finished frame after its last symbol."""
        g = self.grid
        rec = self._hist[e]
        s = rec["s"]
        h = self._channel(e)
        self.channel_h = h
        if h.size >= 2:
            full = np.zeros(g.N, dtype=np.complex128)
            full[g.k % g.N] = h
            p = np.abs(np.fft.ifft(full)) ** 2
            half = min(g.N // 4, max(g.Tg, 32))
            win = np.concatenate([p[-half:], p[:half + 1]])
            pk_idx = int(np.argmax(win))
            pk = pk_idx - half
            d = int(round(self._delta))
            lo = max(0, half - d)
            hi = min(win.size, half + d + 1)
            near_zero = float(np.max(win[lo:hi]))
            pk_pow = float(win[pk_idx])
            # Do not chase secondary echoes inside [0, Tg] while a live path remains near 0.
            displaced = (pk < -d) or (pk > g.Tg - d) or (near_zero < 0.20 * pk_pow)
            target = float(pk) if displaced else 0.0
            self._ir_err_smooth = (
                target if self._ir_err_smooth is None else 0.94 * self._ir_err_smooth + 0.06 * target
            )
        xe = rec["x"] / h
        fno = self._frame_no
        self._eq_buf.setdefault(fno, {})[s] = xe
        # |H|^2 per cell: the equalised cell noise is sigma^2 / |H|^2, so this is the
        # channel state information the Viterbi decoder needs
        self._eq_w.setdefault(fno, {})[s] = (h.real * h.real + h.imag * h.imag).astype(np.float32)
        if s in g.fac_by_sym:
            cars, order = g.fac_by_sym[s]
            acc = self._fac_acc.setdefault(fno, np.full(FAC_CELLS, np.nan + 0j))
            acc[order] = xe[cars]
            wacc = self._fac_w.setdefault(fno, np.zeros(FAC_CELLS))
            wacc[order] = (h.real * h.real + h.imag * h.imag)[cars]
        if s == g.fac_syms[-1]:
            self._decode_fac(fno)
        if s != g.nsym - 1:
            return None
        return self._finish_frame(fno)

    def _decode_fac(self, fno: int) -> None:
        g = self.grid
        cells = self._fac_acc.get(fno)
        if cells is None or np.isnan(cells).any():
            return
        dec = (np.sign(cells.real) + 1j * np.sign(cells.imag)) / SQRT2
        err = float(np.mean(np.abs(cells - dec) ** 2))
        mer = 10.0 * math.log10(1.0 / max(err, 1e-9))
        self.fac_mer_db = mer
        res = drm_fec.fac_decode(cells, self._fac_w.pop(fno, None))
        self.fac_total += 1
        self.fac_last_ok = bool(res.crc_ok)
        self._fac_done[fno] = (cells, res, mer)
        if not res.crc_ok:
            return
        self.fac_ok += 1
        if self.fac_info is not None and res.info.reconfig_index != self.fac_info.reconfig_index:
            self.fac_services.clear()
        self.fac_info = res.info
        self.fac_services[res.info.short_id] = res.info
        self._sf_offset = (res.info.frame_in_superframe - fno) % 3
        self._sdc_mode = res.info.sdc_mode
        if res.info.spectrum_occupancy != g.so:
            self._so_mismatch += 1
            if self._so_mismatch >= 2 and res.info.spectrum_occupancy in valid_spectrum_occupancies(g.mode):
                self._forced_so = res.info.spectrum_occupancy      # re-acquire with the signalled SO
                if self._forced_so >= 4 and self.os_factor < 4 and self.in_rate >= 36000.0:
                    self.os_factor = 4
                    self.fw = 48000.0
                    self.rs = FracResampler(self.in_rate, self.fw)
                    self._buf = np.zeros(0, dtype=np.complex64)
                    self._buf0 = self._total
                self._drop_lock()
        else:
            self._so_mismatch = 0

    def _finish_frame(self, fno: int) -> Optional[FacFrame]:
        g = self.grid
        buf = self._eq_buf.pop(fno, {})
        wbuf = self._eq_w.pop(fno, {})
        self._fac_acc.pop(fno, None)
        self._fac_w.pop(fno, None)
        done = self._fac_done.pop(fno, None)
        self._frame_no += 1
        self._eq_buf = {k: v for k, v in self._eq_buf.items() if k >= self._frame_no - 2}
        self._eq_w = {k: v for k, v in self._eq_w.items() if k >= self._frame_no - 2}
        self._fac_acc = {k: v for k, v in self._fac_acc.items() if k >= self._frame_no - 2}
        self._fac_w = {k: v for k, v in self._fac_w.items() if k >= self._frame_no - 2}
        self._fac_done = {k: v for k, v in self._fac_done.items() if k >= self._frame_no - 2}
        if done is None or len(buf) < g.nsym or not self.locked:
            return None
        cells, res, mer = done
        self.frames += 1
        frame_pos = None if self._sf_offset is None else (fno + self._sf_offset) % 3

        sdc_cells = sdc_mer = sdc_res = None
        if frame_pos == 0:
            sdc_cells = np.concatenate(
                [buf[sy][g.sdc_idx[sy]] for sy in g.sdc_syms], dtype=np.complex64
            )
            sdc_w = None
            if wbuf:
                sdc_w = np.concatenate(
                    [wbuf[sy][g.sdc_idx[sy]] for sy in g.sdc_syms], dtype=np.float32
                )
            if self._sdc_mode is not None:
                sdc_mer = _sdc_mer(sdc_cells, self._sdc_mode)
                self.sdc_mer_db = sdc_mer
                sdc_res = drm_fec.sdc_decode(sdc_cells, self._sdc_mode, sdc_w)
                self.sdc_total += 1
                self.sdc_last_ok = bool(sdc_res.crc_ok)
                self.sdc_ber = sdc_res.ber
                if sdc_res.crc_ok:
                    self.sdc_ok += 1
                    drm_fec.update_sdc_info(self.sdc_info, sdc_res.block)

        msc_cells = msc_mer = msc_w = None
        if frame_pos is not None:
            msc_cells = np.concatenate(
                [buf[sy][g.msc_idx[frame_pos][sy]] for sy in range(g.nsym)], dtype=np.complex64
            )
            if wbuf:
                msc_w = np.concatenate(
                    [wbuf[sy][g.msc_idx[frame_pos][sy]] for sy in range(g.nsym)], dtype=np.float32
                )
            if frame_pos == 2 and g.n_dummy:
                msc_cells = msc_cells[: msc_cells.size - g.n_dummy]
                if msc_w is not None:
                    msc_w = msc_w[: msc_w.size - g.n_dummy]
            if self.fac_info is not None:
                msc_mer = constellation_mer(msc_cells, "16-QAM" if self.fac_info.msc_mode == 3 else "64-QAM")
                self.msc_mer_db = msc_mer
            self._update_msc_identity(msc_cells)
        msc_frames = self._run_msc(fno, frame_pos, msc_cells, msc_w)
        return FacFrame(
            index=self.frames, cells=cells.astype(np.complex64, copy=False), mer_db=mer, crc_ok=res.crc_ok,
            info=res.info, ber=res.ber, frame_pos=frame_pos, sdc_cells=sdc_cells, sdc_mer_db=sdc_mer,
            msc_cells=msc_cells, msc_mer_db=msc_mer, sdc=sdc_res, msc_frames=msc_frames,
        )

    def _run_msc(self, fno: int, frame_pos: Optional[int], msc_cells: Optional[np.ndarray],
                 msc_w: Optional[np.ndarray] = None) -> List[drm_msc.MscFrame]:
        """Collect the MSC cells of a superframe and decode its three multiplex frames."""
        g = self.grid
        info, mux = self.fac_info, self.sdc_info.mux
        if frame_pos is None or msc_cells is None:
            return []
        sf_id = (fno + self._sf_offset) // 3
        self._sf_msc.setdefault(sf_id, {})[frame_pos] = msc_cells
        if msc_w is not None:
            self._sf_msc_w.setdefault(sf_id, {})[frame_pos] = msc_w
        for old in [k for k in self._sf_msc if k < sf_id - 1]:
            del self._sf_msc[old]
            self._sf_msc_w.pop(old, None)
        parts = self._sf_msc[sf_id]
        if frame_pos != 2 or len(parts) < 3 or info is None or mux is None:
            return []
        cfg = self.msc_dec.configure(info.msc_mode, info.interleaver_short, g.n_mux, mux.prot_a, mux.prot_b,
                                     mux.streams)
        if not cfg:
            return []
        allc = np.concatenate([parts[0], parts[1], parts[2]])
        if allc.size != 3 * g.n_mux:
            return []
        wparts = self._sf_msc_w.pop(sf_id, {})
        allw = None
        if len(wparts) == 3:
            allw = np.concatenate([wparts[0], wparts[1], wparts[2]])
            if allw.size != allc.size:
                allw = None
        out: List[drm_msc.MscFrame] = []
        for k in range(3):
            w = None if allw is None else allw[k * g.n_mux:(k + 1) * g.n_mux]
            fr = self.msc_dec.push(3 * sf_id + k, allc[k * g.n_mux:(k + 1) * g.n_mux], w)
            if fr is not None:
                out.append(fr)
                self.msc_ok += 1
                self.msc_bytes += sum(len(s) for s in fr.streams)
                self.msc_ber = fr.ber
                self.msc_streams = fr.streams
                self._on_msc_frame(fr)
        return out

    def _on_msc_frame(self, fr: drm_msc.MscFrame) -> None:
        """Per-frame stream processing that needs no audio decoder: text message, audio framing."""
        for sid, au in sorted(self.sdc_info.audio.items()):
            if au.stream_id >= len(fr.streams):
                continue
            data = fr.streams[au.stream_id]
            if au.text_flag and len(data) >= 4:
                self.text.push(data[-4:])
            nfr, nb = drm_msc.audio_frame_counts(au)
            if nfr:
                self.audio_sf = drm_msc.split_audio_superframe(data, nfr, nb, 4 if au.text_flag else 0)
            break

    def _update_msc_identity(self, cells: np.ndarray) -> None:
        """Blind constellation class from the most recent ~3 frames of MSC cells.

        Once the class has been confirmed twice in a row it is only re-checked
        every ``MSC_ID_RECHECK`` frames: the FAC already signals the mode, this is
        just a cross-check, and the classifier is the most expensive part of the
        receiver.
        """
        self._msc_recent.append(cells)
        del self._msc_recent[:-3]
        if not (self.frames % 3 == 0 or self.msc_detected is None):
            return
        if self._msc_stable >= 2 and self.msc_detected is not None:
            if (self.frames - self._msc_checked) < self.MSC_ID_RECHECK:
                return
        name, scores = identify_constellation(np.concatenate(self._msc_recent), max_cells=1000)
        self._msc_checked = self.frames
        if name is not None:
            self._msc_stable = self._msc_stable + 1 if name == self.msc_detected else 0
            self.msc_detected, self.msc_scores = name, scores

    def _drop_lock(self) -> None:
        self.locked = False
        self._buf = self._buf[-int(0.3 * self.fw):]
        self._buf0 = self._total - self._buf.size
        self._since_try = 10 ** 9
        self.fac_mer_db = None
        self.fac_last_ok = None
        self.sdc_last_ok = None
        self.channel_h = None
        self._ir_err_smooth = None
        self.fac_services.clear()
