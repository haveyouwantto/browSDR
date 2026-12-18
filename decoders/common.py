"""Shared DSP primitives used by decoders and the receiver front-end."""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

from ._accel import (
    bp_fir_decim_fast,
    fir_decim_fast,
    linear_resample_f32_fast,
    nco_mul_fast,
    nco_mul_tiled_fast,
    sosfilt_fast,
)

AUDIO_FS = 48000

# ---------------------------------------------------------------------------
# filter design selection / runtime summary
# ---------------------------------------------------------------------------

_FILTER_DESIGN_LOCAL = threading.local()
_FIR_DESIGN_CACHE: Dict[Tuple, Tuple[np.ndarray, str]] = {}
_FIR_DESIGN_CACHE_LOCK = threading.Lock()


@contextmanager
def collect_filter_designs():
    """Capture filter designs created by the current call chain, in order."""
    prev = getattr(_FILTER_DESIGN_LOCAL, "entries", None)
    if prev is not None:
        yield prev
        return
    entries = []
    _FILTER_DESIGN_LOCAL.entries = entries
    try:
        yield entries
    finally:
        _FILTER_DESIGN_LOCAL.entries = None


def _record_filter_design(name: str, order: int) -> None:
    entries = getattr(_FILTER_DESIGN_LOCAL, "entries", None)
    if entries is not None:
        entries.append((name, int(order)))


def _format_filter_chain(chain) -> str:
    return " -> ".join(f"{name}({int(order)})" for name, order in chain)


def filter_design_summary(chains=()) -> str:
    texts = []
    for chain in chains:
        text = _format_filter_chain(chain)
        if text and text not in texts:
            texts.append(text)
    return " | ".join(texts) if texts else "idle"


def dsp_backend_summary() -> str:
    from ._accel import NUMBA_AVAILABLE

    return "NumPy/SciPy + Numba" if NUMBA_AVAILABLE else "NumPy/SciPy"


def lowpass(fs: float, cutoff: float, order: int = 4, atten: float = 60.0) -> np.ndarray:
    """Elliptic low-pass as second order sections (float32)."""
    cutoff = max(min(cutoff, 0.45 * fs), fs * 1e-6)
    return signal.ellip(
        order, 0.5, atten, cutoff / (fs / 2.0), btype="low", output="sos"
    ).astype(np.float32)


def steep_lowpass(
    fs: float,
    passband: float,
    stopband: float,
    atten: float = 70.0,
    ripple: float = 0.5,
    max_order: int = 12,
) -> np.ndarray:
    """Elliptic channel filter with a narrow transition band."""
    nyq = 0.5 * fs
    stopband = min(max(stopband, passband * 1.02), 0.495 * fs)
    passband = min(max(passband, fs * 1e-5), 0.97 * stopband)
    try:
        order, wn = signal.ellipord(passband / nyq, stopband / nyq, ripple, atten)
    except Exception:  # noqa: BLE001
        order, wn = 6, passband / nyq
    order = int(max(2, min(int(order), max_order)))
    return signal.ellip(
        order, ripple, atten, wn, btype="low", output="sos"
    ).astype(np.float32)


def deemph_sos(fs: float, tau: float) -> np.ndarray:
    a = float(1.0 - np.exp(-1.0 / (fs * tau)))
    return np.asarray(
        signal.tf2sos([a, 0.0, 0.0], [1.0, -(1.0 - a), 0.0]), dtype=np.float32
    )


def _split_decim(decim: int, max_stage: int = 12) -> List[int]:
    """Factor a decimation ratio into a few cheap stages."""
    stages: List[int] = []
    d = int(decim)
    while d > 1:
        f = min(d, max_stage)
        while f > 1 and d % f:
            f -= 1
        if f < 2:
            f = d
        stages.append(f)
        d //= f
    return stages


class Nco:
    """Stateful complex mixer ``exp(-2j*pi*f*n/fs)``."""

    TILE = 4096

    def __init__(self, fs: float, freq: float = 0.0):
        self.fs = float(fs)
        self._freq = float(freq)
        self._phase = 0.0
        self.state = np.complex64(1.0)
        self._tables: Dict[int, np.ndarray] = {}
        self._tile: Optional[np.ndarray] = None
        self._tile_step = np.complex64(1.0)

    @property
    def freq(self) -> float:
        return self._freq

    @freq.setter
    def freq(self, value: float) -> None:
        value = float(value)
        if value != self._freq:
            self._freq = value
            self._tables.clear()
            self._tile = None

    def _table(self, n: int) -> np.ndarray:
        table = self._tables.get(n)
        if table is None:
            if len(self._tables) > 8:
                self._tables.clear()
            table = np.exp(
                -2j * np.pi * self._freq * np.arange(n, dtype=np.float64) / self.fs
            ).astype(np.complex64)
            self._tables[n] = table
        return table

    def _ensure_tile(self) -> Tuple[np.ndarray, np.complex64]:
        if self._tile is None:
            w = -2.0 * np.pi * self._freq / self.fs
            self._tile = np.exp(
                1j * w * np.arange(self.TILE, dtype=np.float64)
            ).astype(np.complex64)
            self._tile_step = np.complex64(np.exp(1j * w * self.TILE))
        return self._tile, self._tile_step

    def process(self, x: np.ndarray) -> np.ndarray:
        n = x.shape[-1]
        if n == 0 or abs(self._freq) < 1e-6:
            return x
        tile, tile_step = self._ensure_tile()
        y = nco_mul_tiled_fast(x, tile, self.state, tile_step)
        self._phase = (self._phase - 2.0 * np.pi * self._freq * n / self.fs) % (2.0 * np.pi)
        self.state = np.complex64(np.exp(1j * self._phase))
        return y

    def reset(self) -> None:
        self._phase = 0.0
        self.state = np.complex64(1.0)


class Decimator:
    """Multi-stage, stateful complex decimator with anti-alias filtering."""

    def __init__(
        self,
        fs: float,
        decim: int,
        passband: Optional[float] = None,
        atten: float = 60.0,
    ):
        self.fs = float(fs)
        self.decim = max(1, int(decim))
        self.stages: List[Tuple[int, np.ndarray]] = []
        self.stage_orders: List[int] = []
        fs_in = self.fs
        if passband is None:
            passband = 0.4 * self.fs / self.decim
        for factor in _split_decim(self.decim):
            out_rate = fs_in / factor
            wp = min(passband, 0.42 * out_rate)
            ws = 0.5 * out_rate
            wp = min(wp, 0.97 * ws)
            try:
                order, wn = signal.ellipord(
                    wp / (fs_in / 2.0), ws / (fs_in / 2.0), 0.5, atten
                )
            except Exception:  # noqa: BLE001
                order, wn = 6, wp / (fs_in / 2.0)
            order = int(max(2, min(int(order), 8)))
            sos = signal.ellip(
                order, 0.5, atten, wn, btype="low", output="sos"
            ).astype(np.float32)
            self.stages.append((factor, sos))
            self.stage_orders.append(order)
            fs_in = out_rate
        self.out_rate = fs_in
        self.order = sum(self.stage_orders)
        self._zi: List[Optional[np.ndarray]] = [None] * len(self.stages)
        self._phase: List[int] = [0] * len(self.stages)
        if self.stages:
            self.design_method = "IIR elliptic"
            for order in self.stage_orders:
                _record_filter_design(self.design_method, order)

    def reset(self) -> None:
        self._zi = [None] * len(self.stages)
        self._phase = [0] * len(self.stages)

    def process(self, x: np.ndarray, stateful: bool = True) -> np.ndarray:
        y = x
        for i, (factor, sos) in enumerate(self.stages):
            if stateful:
                zi = self._zi[i]
                if zi is None:
                    zi = np.zeros((sos.shape[0], 2), dtype=np.complex64)
                y, zi = sosfilt_fast(sos, y, zi, complex_zi=True)
                self._zi[i] = zi
                phase = self._phase[i]
                n_in = y.size
                y = y[phase::factor]
                self._phase[i] = (phase - n_in) % factor
            else:
                y = signal.sosfilt(sos, y)
                y = y[::factor]
        return y


def _kaiser_fir_taps(
    fs: float, passband: float, stopband: float, atten: float
) -> np.ndarray:
    """Classic Kaiser-window low-pass FIR (the original design)."""
    nyq = fs / 2.0
    passband = min(float(passband), 0.97 * stopband)
    width = max((stopband - passband) / nyq, 1e-4)
    numtaps, beta = signal.kaiserord(atten, width)
    numtaps = int(max(numtaps, 3))
    if numtaps % 2 == 0:
        numtaps += 1
    cutoff = 0.5 * (passband + stopband) / nyq
    return signal.firwin(numtaps, cutoff, window=("kaiser", beta))


def _alias_firls_spec(
    fs: float, decim: int, passband: float, stopband: float
):
    """Least-squares multi-band spec for an intermediate decimation stage.

    Only the passband and the bands that alias into it are constrained; the
    large unused regions between alias bands are left as don't-care regions.
    Returns ``None`` when no useful alias-band design exists (notably the
    final stage, whose stopband already reaches the output Nyquist).
    """
    f_out = fs / decim
    nyq_out = 0.5 * f_out
    if decim <= 1 or stopband <= nyq_out * 1.000001:
        return None
    half_bw = min(nyq_out, f_out - stopband)
    p = min(float(passband), 0.97 * stopband)
    if half_bw <= p or half_bw <= 0.0:
        return None

    intervals = []
    k = 1
    while True:
        lo = k * f_out - half_bw
        if lo >= fs / 2.0:
            break
        hi = min(k * f_out + half_bw, fs / 2.0)
        if hi > lo:
            intervals.append((max(lo, p), hi))
        k += 1
        if k > 4096:
            return None
    if not intervals:
        return None

    merged = []
    for lo, hi in intervals:
        if merged and lo <= merged[-1][1] + 1e-9:
            merged[-1] = (merged[-1][0], max(merged[-1][1], hi))
        else:
            merged.append((lo, hi))
    if merged[0][0] <= p + 1e-9:
        return None

    bands = [0.0, p]
    desired = [1.0, 1.0]
    weights = [1.0]
    for lo, hi in merged:
        bands.extend((lo, hi))
        desired.extend((0.0, 0.0))
        weights.append(1.0)
    return bands, desired, weights, p, merged


def _alias_firls_ok(
    taps: np.ndarray, fs: float, passband: float, merged, atten: float
) -> bool:
    points = [np.linspace(0.0, passband, 512)]
    for lo, hi in merged:
        points.append(np.linspace(lo, hi, 512))
    w = np.concatenate(points)
    _, h = signal.freqz(taps, 1.0, worN=w, fs=fs)
    mag = np.abs(h)
    pb = mag[:512]
    if pb.size == 0 or float(np.max(np.abs(pb - 1.0))) > 0.002:
        return False
    limit = 10.0 ** (-(float(atten) + 1.0) / 20.0)
    idx = 512
    for _ in merged:
        seg = mag[idx:idx + 512]
        idx += 512
        if seg.size and float(seg.max()) > limit:
            return False
    return True


def _design_fir_taps(
    fs: float, decim: int, passband: float, stopband: float, atten: float
):
    """Choose the fastest FIR design meeting the requested attenuation."""
    key = (
        round(float(fs), 3),
        int(decim),
        round(float(passband), 3),
        round(float(stopband), 3),
        round(float(atten), 3),
    )
    with _FIR_DESIGN_CACHE_LOCK:
        cached = _FIR_DESIGN_CACHE.get(key)
    if cached is not None:
        return cached

    kaiser = _kaiser_fir_taps(fs, passband, stopband, atten).astype(np.float64)
    s = float(kaiser.sum())
    if s != 0.0:
        kaiser = kaiser / s
    taps = kaiser.astype(np.float32)
    method = "Kaiser FIR"

    spec = _alias_firls_spec(fs, decim, passband, stopband)
    if spec is not None and len(kaiser) > 5:
        bands, desired, weights, p, merged = spec
        nk = len(kaiser)
        nt = max(3, int(nk * 0.5))
        if nt % 2 == 0:
            nt += 1
        attempts = 0
        while nt < nk and attempts < 16:
            attempts += 1
            try:
                candidate = signal.firls(
                    nt, bands, desired, weight=weights, fs=fs
                )
            except Exception:  # noqa: BLE001 - fall back to Kaiser
                candidate = None
            if candidate is not None and np.all(np.isfinite(candidate)):
                csum = float(candidate.sum())
                if abs(csum) > 1e-12:
                    candidate = candidate / csum
                    if _alias_firls_ok(candidate, fs, p, merged, atten):
                        taps = candidate.astype(np.float32)
                        method = "alias-band FIRLS"
                        break
            nt += 2

    result = (taps, method)
    with _FIR_DESIGN_CACHE_LOCK:
        if len(_FIR_DESIGN_CACHE) >= 256:
            _FIR_DESIGN_CACHE.clear()
        _FIR_DESIGN_CACHE[key] = result
    return result


class FirDecimator:
    """Linear-phase (FIR) polyphase decimator."""

    def __init__(
        self,
        fs: float,
        decim: int,
        passband: float,
        stopband: Optional[float] = None,
        atten: float = 50.0,
    ):
        self.fs = float(fs)
        self.decim = max(1, int(decim))
        stopband = float(stopband if stopband is not None else 0.5 * self.fs / self.decim)
        passband = min(float(passband), 0.97 * stopband)
        taps, method = _design_fir_taps(
            self.fs, self.decim, passband, stopband, atten
        )
        self.taps = np.array(taps, dtype=np.float32, copy=True)
        self.taps /= self.taps.sum()
        self.design_method = method
        self.order = len(self.taps) - 1
        _record_filter_design(method, self.order)
        self._taps_rev = np.ascontiguousarray(self.taps[::-1], dtype=np.float32)
        self.delay = (len(self.taps) - 1) // 2
        self.out_rate = self.fs / self.decim
        self._hist_extra = self.decim - 1
        self.reset()

    def reset(self) -> None:
        self._history = np.zeros(len(self.taps) - 1 + self._hist_extra, dtype=np.complex64)
        self._start_abs = 0
        self._next_abs = 0
        self.in_count = 0
        self._primed = False

    def process(self, x: np.ndarray, stateful: bool = True) -> np.ndarray:
        if x.size == 0:
            return x
        if not stateful:
            y = signal.upfirdn(self.taps, x, 1, self.decim)
            skip = self.delay // self.decim
            return y[skip:]
        if not self._primed:
            head = len(self.taps) - 1
            head += (-head) % self.decim
            self._history = np.zeros(head, dtype=np.complex64)
            self._start_abs = -head
            self._primed = True

        hist = self._history
        total_len = hist.size + x.size
        i_first = (self._next_abs - self._start_abs) // self.decim
        i_last = (total_len - 1) // self.decim
        n_out = i_last - i_first + 1
        if n_out <= 0:
            y = np.zeros(0, dtype=np.complex64)
        else:
            y = fir_decim_fast(
                hist, x, self.taps, self._taps_rev, self.decim, i_first, n_out
            )
            self._next_abs += n_out * self.decim

        keep_min = len(self.taps) - 1
        extra = (total_len - keep_min) % self.decim
        keep = keep_min + extra
        if x.size >= keep:
            self._history = np.array(x[-keep:], dtype=np.complex64, copy=True)
        else:
            merged = np.concatenate((hist, x.astype(np.complex64, copy=False)))
            self._history = np.array(merged[-keep:], dtype=np.complex64, copy=True)
        self._start_abs += total_len - keep
        self.in_count += x.size
        return y


class BandpassFirDecimator(FirDecimator):
    """Frequency-translating polyphase FIR decimator (fuses NCO + stage-1 FIR)."""

    TILE = 4096

    def __init__(
        self,
        fs: float,
        decim: int,
        passband: float,
        stopband: Optional[float] = None,
        atten: float = 50.0,
        freq: float = 0.0,
    ):
        self._freq = float(freq)
        self._phase = 0.0
        self._state = np.complex64(1.0)
        self._ctaps = np.zeros(0, dtype=np.complex64)
        self._taps_rev_r = np.zeros(0, dtype=np.float32)
        self._taps_rev_i = np.zeros(0, dtype=np.float32)
        self._tile = np.zeros(0, dtype=np.complex64)
        self._tile_step = np.complex64(1.0)
        super().__init__(fs, decim, passband, stopband=stopband, atten=atten)
        self._rebuild_freq_tables()

    @property
    def freq(self) -> float:
        return self._freq

    @freq.setter
    def freq(self, value: float) -> None:
        value = float(value)
        if value != self._freq:
            self._freq = value
            self._rebuild_freq_tables()

    def set_freq(self, value: float) -> None:
        self.freq = value

    def _rebuild_freq_tables(self) -> None:
        nt = len(self.taps)
        w0 = 2.0 * np.pi * self._freq / self.fs
        ctaps = (self.taps * np.exp(1j * w0 * np.arange(nt, dtype=np.float64))).astype(np.complex64)
        self._ctaps = ctaps
        rev = ctaps[::-1]
        self._taps_rev_r = np.ascontiguousarray(rev.real, dtype=np.float32)
        self._taps_rev_i = np.ascontiguousarray(rev.imag, dtype=np.float32)
        w_out = -w0 * self.decim
        self._tile = np.exp(1j * w_out * np.arange(self.TILE, dtype=np.float64)).astype(np.complex64)
        self._tile_step = np.complex64(np.exp(1j * w_out * self.TILE))

    def reset(self) -> None:
        super().reset()
        self._phase = 0.0
        self._state = np.complex64(1.0)

    def process(self, x: np.ndarray, stateful: bool = True) -> np.ndarray:
        if x.size == 0:
            return x
        if abs(self._freq) < 1e-6:
            return super().process(x, stateful=stateful)
        if not stateful:
            y = signal.upfirdn(self._ctaps, x, 1, self.decim)
            skip = self.delay // self.decim
            y = y[skip:]
            w_out = -2.0 * np.pi * self._freq * self.decim / self.fs
            k = np.arange(skip, skip + y.size, dtype=np.float64)
            return (y * np.exp(1j * w_out * k)).astype(np.complex64, copy=False)
        if not self._primed:
            head = len(self.taps) - 1
            head += (-head) % self.decim
            self._history = np.zeros(head, dtype=np.complex64)
            self._start_abs = -head
            self._primed = True

        hist = self._history
        total_len = hist.size + x.size
        i_first = (self._next_abs - self._start_abs) // self.decim
        i_last = (total_len - 1) // self.decim
        n_out = i_last - i_first + 1
        if n_out <= 0:
            y = np.zeros(0, dtype=np.complex64)
        else:
            y = bp_fir_decim_fast(
                hist, x, self._ctaps, self._taps_rev_r, self._taps_rev_i,
                self.decim, i_first, n_out,
                self._tile, self._state, self._tile_step,
            )
            self._next_abs += n_out * self.decim
            self._phase = (
                self._phase - 2.0 * np.pi * self._freq * (n_out * self.decim) / self.fs
            ) % (2.0 * np.pi)
            self._state = np.complex64(np.exp(1j * self._phase))

        keep_min = len(self.taps) - 1
        extra = (total_len - keep_min) % self.decim
        keep = keep_min + extra
        if x.size >= keep:
            self._history = np.array(x[-keep:], dtype=np.complex64, copy=True)
        else:
            merged = np.concatenate((hist, x.astype(np.complex64, copy=False)))
            self._history = np.array(merged[-keep:], dtype=np.complex64, copy=True)
        self._start_abs += total_len - keep
        self.in_count += x.size
        return y


class MultiFirDecimator:
    """Cascade of linear-phase :class:`FirDecimator` stages for high rates."""

    def __init__(self, stages: List[FirDecimator]):
        self.stages = stages
        self.decim = 1
        for s in stages:
            self.decim *= s.decim
        self.out_rate = stages[-1].out_rate

    def reset(self) -> None:
        for s in self.stages:
            s.reset()

    def process(self, x: np.ndarray, stateful: bool = True) -> np.ndarray:
        y = x
        for s in self.stages:
            y = s.process(y, stateful=stateful)
        return y


def _smooth_wfm_decim(fs: float, min_rate: float = 320_000.0) -> int:
    """Pick a composite decimation ratio keeping ``ch_rate >= min_rate``."""
    d_max = max(1, int(fs // min_rate))
    if d_max < 4:
        return d_max
    best = None
    best_score = (999, 0)
    for d in range(d_max, max(3, d_max - 5), -1):
        rem = d
        factors: List[int] = []
        for f in (5, 4, 3, 2):
            while rem % f == 0:
                factors.append(f)
                rem //= f
        if rem != 1:
            continue
        score = (min(factors), -d)
        if score < best_score:
            best_score = score
            best = d
    return best if best is not None else d_max


def _build_wfm_decimator(
    fs: float, decim: int, pb: float, sb: float, atten: float = 55.0,
    bandpass: bool = False,
):
    factors: List[int] = []
    d = int(decim)
    cur_fs = float(fs)
    # At high input rates (e.g. 80 MS/s), take a larger first stage (e.g. 25)
    # so the heavy input pass runs only once instead of cascading multiple
    # high-rate stages.
    if d >= 10:
        min_fs1 = max(2.2 * sb, 1_500_000.0 if fs >= 4_000_000.0 else 450_000.0)
        max_d1 = int(cur_fs // min_fs1)
        best_d1 = 1
        for cand in range(min(d, max_d1, 36), 3, -1):
            if d % cand == 0 and (d // cand) >= 2:
                best_d1 = cand
                break
        if best_d1 >= 4:
            factors.append(best_d1)
            cur_fs /= best_d1
            d //= best_d1

    while d >= 4:
        picked = None
        for f in (5, 4, 3, 2):
            if d % f == 0 and (cur_fs / f) >= max(2.2 * sb, 450e3) and (d // f) >= 2:
                picked = f
                break
        if picked is None:
            break
        factors.append(picked)
        cur_fs /= picked
        d //= picked
    factors.append(d)

    stages: List[FirDecimator] = []
    f_in = float(fs)
    for idx, f in enumerate(factors):
        f_out = f_in / f
        stage_cls = BandpassFirDecimator if (idx == 0 and bandpass) else FirDecimator
        if idx < len(factors) - 1:
            st_sb = max(pb * 1.1, f_out - sb)
            stages.append(stage_cls(f_in, f, passband=pb, stopband=st_sb, atten=atten))
        else:
            stages.append(stage_cls(f_in, f, passband=pb, stopband=sb, atten=atten))
        f_in = f_out
    return MultiFirDecimator(stages) if len(stages) > 1 else stages[0]


class LinearResampler:
    """Sample-exact rational resampler using linear interpolation."""

    def __init__(self, fs_in: float, fs_out: float = AUDIO_FS):
        from fractions import Fraction

        self._imag: Optional["LinearResampler"] = None
        ratio = Fraction(float(fs_in) / float(fs_out)).limit_denominator(1_000_000)
        self.p = int(ratio.numerator)
        self.q = int(ratio.denominator)
        self.prev = np.float32(0.0)
        self.have_prev = False
        self.in_count = 0
        self.out_count = 0

    def reset(self) -> None:
        self.have_prev = False
        self.in_count = 0
        self.out_count = 0
        if self._imag is not None:
            self._imag.reset()

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x)
        if np.iscomplexobj(x):
            if self._imag is None:
                self._imag = LinearResampler(self.p, self.q)
            return self.process(x.real) + 1j * self._imag.process(x.imag)
        x = x.astype(np.float32, copy=False)
        if x.size == 0:
            return x
        if self.have_prev:
            buf = np.empty(x.size + 1, dtype=np.float32)
            buf[0] = self.prev
            buf[1:] = x
            base = self.in_count - 1
        else:
            buf = x
            base = 0

        last = base + buf.size - 1
        j0 = self.out_count
        jmax = (last * self.q - 1) // self.p
        n_out = jmax - j0 + 1
        if n_out <= 0:
            self.prev = np.float32(x[-1])
            self.have_prev = True
            self.in_count += x.size
            return np.zeros(0, dtype=np.float32)

        y = linear_resample_f32_fast(buf, base, j0, n_out, self.p, self.q)

        self.out_count = j0 + n_out
        self.in_count += x.size
        self.prev = np.float32(x[-1])
        self.have_prev = True
        return y


class AudioAgc:
    """Peak AGC with attack/release, driven by block statistics."""

    def __init__(
        self,
        target: float = 0.5,
        attack: float = 0.5,
        release: float = 0.999,
        max_gain: float = 5000.0,
    ):
        self.target = target
        self.attack = attack
        self.release = release
        self.max_gain = max_gain
        self.gain = 0.0
        self._peak = 0.0

    def reset(self) -> None:
        self.gain = 0.0
        self._peak = 0.0

    def process(self, x: np.ndarray) -> np.ndarray:
        if x.size == 0:
            return x
        peak = float(np.max(np.abs(x)))
        if not np.isfinite(peak) or peak <= 0.0:
            return x
        if self.gain <= 0.0:
            self.gain = self.target / peak
        coeff = self.attack if peak > self._peak else self.release
        self._peak = coeff * self._peak + (1.0 - coeff) * peak
        target_gain = min(self.target / max(self._peak, 1e-12), self.max_gain)
        self.gain = coeff * self.gain + (1.0 - coeff) * target_gain
        return (x * self.gain).astype(np.float32, copy=False)


class DcBlocker:
    """First order DC blocker (carrier removal for AM)."""

    def __init__(self, fs: float, cutoff: float = 20.0):
        self.a = float(np.exp(-2.0 * np.pi * cutoff / fs))
        self.b = np.asarray([1.0, -1.0], dtype=np.float32)
        self.a_coeff = np.asarray([1.0, -self.a], dtype=np.float32)
        self.zi = np.zeros(1, dtype=np.float32)

    def process(self, x: np.ndarray) -> np.ndarray:
        y, self.zi = signal.lfilter(self.b, self.a_coeff, x, zi=self.zi)
        return y

    def reset(self) -> None:
        self.zi = np.zeros(1, dtype=np.float32)


class Squelch:
    """Channel-power squelch with hysteresis-driven open/close state.

    The level is the smoothed power of the *channel* (IF) samples in dBFS, so
    the decision is made on the same signal the demodulator sees, on the
    server, and costs one ``mean`` per block.  Rising levels follow ``attack``,
    falling ones ``release``, so a short gap in speech does not drop the gate.
    ``hysteresis_db`` keeps a signal sitting right at the threshold from
    chattering; the caller ramps the gain to avoid clicks.
    """

    def __init__(
        self,
        attack: float = 0.55,
        release: float = 0.14,
        hysteresis_db: float = 3.0,
    ) -> None:
        self.attack = float(np.clip(attack, 0.01, 1.0))
        self.release = float(np.clip(release, 0.01, 1.0))
        self.hysteresis_db = float(max(0.0, hysteresis_db))
        self.level_db: Optional[float] = None
        self.open: bool = False
        self.gain: float = 0.0

    def reset(self) -> None:
        self.level_db = None
        self.open = False
        self.gain = 0.0

    def update(self, y: Optional[np.ndarray]) -> float:
        """Fold one channel block into the smoothed power estimate (dBFS)."""
        if y is None or y.size == 0:
            return self.level_db if self.level_db is not None else -200.0
        p = float(np.mean(y.real * y.real + y.imag * y.imag))
        db = 10.0 * float(np.log10(max(p, 1e-20)))
        if self.level_db is None:
            self.level_db = db
        else:
            coeff = self.attack if db > self.level_db else self.release
            self.level_db += coeff * (db - self.level_db)
        return self.level_db

    def gate(self, threshold_db: float) -> bool:
        """Update and return whether the gate is open (hysteresis applied)."""
        if self.level_db is None:
            self.open = False
        elif self.open:
            if self.level_db < float(threshold_db) - self.hysteresis_db:
                self.open = False
        elif self.level_db > float(threshold_db) + self.hysteresis_db:
            self.open = True
        return self.open


class IncrementalTextLog:
    """Bounded rolling log producing per-tick incremental deltas for ``mltext_inc``."""

    def __init__(self, max_chars: int = 8192, max_lines: int = 200) -> None:
        self.max_chars = max(256, int(max_chars))
        self.max_lines = max(10, int(max_lines))
        self._full: str = ""
        self._pending: str = ""
        self._cleared: bool = False

    def reset(self) -> None:
        self._full = ""
        self._pending = ""
        self._cleared = True

    def append(self, text: str) -> None:
        if not text:
            return
        self._pending += text
        self._full += text
        if len(self._full) > self.max_chars:
            self._full = self._full[-self.max_chars:]
        lines = self._full.splitlines(keepends=True)
        if len(lines) > self.max_lines:
            self._full = "".join(lines[-self.max_lines:])

    def widget(
        self,
        wid: str,
        label: str,
        *,
        mono: bool = True,
    ) -> Dict[str, object]:
        delta = self._pending
        self._pending = ""
        cleared = self._cleared
        self._cleared = False
        return {
            "id": wid,
            "type": "mltext_inc",
            "label": label,
            "value": delta,
            "full": self._full,
            "clear": cleared,
            "mono": mono,
            "max_lines": self.max_lines,
        }
