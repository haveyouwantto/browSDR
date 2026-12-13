"""Abstract base class and shared helpers for modular channel decoders."""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

import numpy as np

from . import constellation
from ._accel import sosfilt_fast
from .common import (
    AudioAgc,
    BandpassFirDecimator,
    Decimator,
    FirDecimator,
    LinearResampler,
    MultiFirDecimator,
)



def iir_enabled(fs: float) -> bool:
    """Opt-in IIR channel decimation for phase-insensitive modes."""
    enabled = os.environ.get("BROWSDR_IIR", "").strip().lower()
    if enabled not in ("1", "true", "yes", "on"):
        return False
    try:
        minimum = float(os.environ.get("BROWSDR_IIR_MIN_FS", "20000000"))
    except ValueError:
        minimum = 20_000_000.0
    return fs >= minimum


def _largest_prime_factor(n: int) -> int:
    n = max(1, int(n))
    best = 1
    d = 2
    while d * d <= n:
        while n % d == 0:
            best = d
            n //= d
        d += 1 if d == 2 else 2
    if n > 1:
        best = max(best, n)
    return best


def _factor_decim_stages(fs: float, decim: int, sb_final: float) -> List[int]:
    """Factor ``decim`` into a wide-band first stage plus compact FIR stages."""
    d = int(decim)
    if d <= 1:
        return []
    if d < 12:
        return [d]

    min_fs1 = max(2.5 * sb_final, 800_000.0 if fs >= 4_000_000.0 else 200_000.0)
    max_d1 = min(d // 2, 48, max(3, int(fs // max(min_fs1, 1.0))))
    d1 = 1
    for cand in range(max_d1, 2, -1):
        if d % cand == 0:
            d1 = cand
            break
    if d1 <= 1:
        # Factorable fallback: pick smallest divisor >= 2
        for cand in range(2, min(d, 49)):
            if d % cand == 0:
                d1 = cand
                break
        if d1 <= 1:
            return [d]

    stages = [d1]
    rem = d // d1
    while rem > 1:
        picked = None
        for f in (8, 7, 6, 5, 4, 3, 2, 11, 13, 17):
            if f <= rem and rem % f == 0:
                picked = f
                break
        if picked is None:
            stages.append(rem)
            break
        stages.append(picked)
        rem //= picked
    return stages


@dataclass
class DecoderContext:
    """Front-end parameters and filters handed to each decoder instance."""

    mode: str
    bw: float
    fs: float
    ch_rate: float
    audio_fs: int
    out_fs: int
    audio_decim: int
    ad1: int
    ad2: int
    audio_rate: float
    channel_lpf: Optional[np.ndarray]
    stereo_enabled: bool = True


class BaseDecoder(ABC):
    """Base contract for pluggable channel decoders/demodulators."""

    modes: Tuple[str, ...] = ()
    titles: Dict[str, str] = {}
    onesided: bool = False
    #: True: no audio and no channelizer, the decoder is fed the raw capture
    data_only: bool = False
    #: opt-in: IIR channel decimation is acceptable for this mode
    iir_ok: bool = False
    iir_atten: float = 45.0

    def __init__(self, ctx: DecoderContext) -> None:
        self.ctx = ctx
        self.mode = ctx.mode
        self.bw = ctx.bw
        self.fs = ctx.fs
        self.ch_rate = ctx.ch_rate
        self.audio_fs = ctx.audio_fs
        self.out_fs = ctx.out_fs
        self.audio_decim = ctx.audio_decim
        self.ad1 = ctx.ad1
        self.ad2 = ctx.ad2
        self.audio_rate = ctx.audio_rate
        self.channel_lpf = ctx.channel_lpf
        self.stereo_enabled = ctx.stereo_enabled

        self.audio_lpf: Optional[np.ndarray] = None
        self.audio_agc: Optional[AudioAgc] = None
        self.resampler: Optional[LinearResampler] = None
        self.stereo: bool = False
        self.diag_active: bool = False

        self._zi_chan: Optional[np.ndarray] = None
        self._zi_lpf: Optional[np.ndarray] = None
        self._zi_audio: Optional[np.ndarray] = None
        self._audio_phase: int = 0
        self._diag_iq_scale: float = 0.0
        self._diag_spec_smooth: Optional[np.ndarray] = None
        self._spec_windows: Dict[int, Tuple[np.ndarray, float]] = {}
        self._eye_dc: Optional[float] = None
        self._eye_scale: Optional[float] = None

    # -- front-end planning hooks -----------------------------------------
    @classmethod
    def title_for(cls, mode: str) -> str:
        return cls.titles.get(mode, mode)

    @classmethod
    def output_rate(cls, mode: str, bw: float, fs: float, audio_fs: int) -> int:
        return int(audio_fs)

    @classmethod
    def channel_target(cls, mode: str, bw: float, fs: float, audio_fs: int) -> float:
        return max(4.0 * bw, float(audio_fs))

    @classmethod
    def select_decim(cls, mode: str, bw: float, fs: float, audio_fs: int) -> int:
        target = cls.channel_target(mode, bw, fs, audio_fs)
        d_max = max(1, int(fs // target))
        if d_max < 32 or _largest_prime_factor(d_max) <= 17:
            return d_max
        floor_d = max(16, int(d_max * 0.92))
        for d in range(d_max, floor_d - 1, -1):
            if _largest_prime_factor(d) <= 11:
                return d
        return d_max

    @classmethod
    def passband_for(cls, mode: str, bw: float, ch_rate: float) -> float:
        half_or_full = bw if cls.onesided else 0.5 * bw
        return min(half_or_full, 0.42 * ch_rate)

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        return None

    @classmethod
    def build_decimator(
        cls, mode: str, fs: float, decim: int, passband: float, bw: float
    ):
        decim = max(1, int(decim))
        if decim <= 1:
            return Decimator(fs, 1, passband=passband)
        if cls.iir_ok and iir_enabled(fs):
            return Decimator(fs, decim, passband=passband, atten=cls.iir_atten)
        ch_rate = fs / decim
        sb_final = 0.5 * ch_rate
        factors = _factor_decim_stages(fs, decim, sb_final)
        if len(factors) == 1:
            fir = BandpassFirDecimator(fs, decim, passband=passband, atten=45.0)
            if len(fir.taps) <= 256:
                return fir
            return Decimator(fs, decim, passband=passband)

        stages: List = []
        f_in = float(fs)
        for idx, f in enumerate(factors):
            f_out = f_in / f
            if idx < len(factors) - 1:
                st_sb = max(passband * 1.1, f_out - sb_final)
                if idx == 0:
                    st = BandpassFirDecimator(
                        f_in, f, passband=passband, stopband=st_sb, atten=45.0
                    )
                else:
                    st = FirDecimator(
                        f_in, f, passband=passband, stopband=st_sb, atten=45.0
                    )
                if len(st.taps) > 256:
                    st = Decimator(f_in, f, passband=passband)
            else:
                st = FirDecimator(
                    f_in, f, passband=passband, stopband=sb_final, atten=45.0
                )
                if len(st.taps) > 256:
                    st = Decimator(f_in, f, passband=passband)
            stages.append(st)
            f_in = f_out
        return MultiFirDecimator(stages) if len(stages) > 1 else stages[0]

    # -- runtime contract -------------------------------------------------
    @abstractmethod
    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        """Decode one complex channel-rate block.

        Returns ``(audio, widgets)`` where ``widgets`` is populated only when
        ``capture_diag`` is True.
        """

    def reset(self) -> None:
        self._zi_chan = None
        self._zi_lpf = None
        self._zi_audio = None
        self._audio_phase = 0
        self._diag_iq_scale = 0.0
        self._diag_spec_smooth = None
        self._eye_dc = None
        self._eye_scale = None
        if self.audio_agc is not None:
            self.audio_agc.reset()
        if self.resampler is not None:
            self.resampler.reset()

    def close(self) -> None:
        """Release any external/native resources held by the decoder."""
        self._spec_windows.clear()

    @property
    def pilot_amp(self) -> float:
        return 0.0

    # -- shared DSP helpers -----------------------------------------------
    def _sos(
        self, sos: np.ndarray, x: np.ndarray, attr: str, complex_zi: bool = False
    ) -> np.ndarray:
        zi = getattr(self, attr)
        if zi is None:
            zi = np.zeros(
                (sos.shape[0], 2),
                dtype=np.complex64 if complex_zi else np.float32,
            )
        y, zi = sosfilt_fast(sos, x, zi, complex_zi=complex_zi)
        setattr(self, attr, zi)
        return y

    def _decim_keep_phase(self, x: np.ndarray, decim: int, attr: str) -> np.ndarray:
        phase = getattr(self, attr)
        n_in = x.size
        y = x[phase::decim]
        setattr(self, attr, (phase - n_in) % decim)
        return y

    def _audio_chain(self, audio: np.ndarray, apply_lpf: bool = True) -> np.ndarray:
        if apply_lpf and self.audio_lpf is not None and audio.size:
            audio = self._sos(self.audio_lpf, audio, "_zi_audio")
        if audio.size and self.audio_decim > 1:
            audio = self._decim_keep_phase(audio, self.audio_decim, "_audio_phase")
        if self.resampler is not None and audio.size:
            audio = self.resampler.process(audio)
        if self.audio_agc is not None and audio.size:
            audio = self.audio_agc.process(audio)
        return audio

    # -- shared telemetry helpers -----------------------------------------
    def _agc_db(self) -> float:
        gain = float(getattr(self.audio_agc, "gain", 1.0) or 1.0) if self.audio_agc else 1.0
        return float(20.0 * np.log10(max(gain, 1e-6)))

    @staticmethod
    def _rms_dbfs(arr: Optional[np.ndarray]) -> float:
        if arr is None:
            return -120.0
        a = np.asarray(arr)
        if a.size == 0:
            return -120.0
        if np.iscomplexobj(a):
            p = float(np.mean(a.real * a.real + a.imag * a.imag))
        else:
            p = float(np.mean(a * a))
        return float(20.0 * np.log10(max(np.sqrt(max(p, 0.0)), 1e-6)))

    @staticmethod
    def build_table(wid: str, label: str, columns: list, rows: list) -> Dict[str, object]:
        """A table widget: ``columns`` are header names, ``rows`` lists of cells.

        Cells are shown as text.  Control characters are removed because cell
        data (SSIDs, device names) often comes off the air.  Short rows are
        padded and extra cells dropped, so every row matches the header.
        """
        def cell(v) -> str:
            return "".join(c for c in str("" if v is None else v) if c.isprintable())

        n = len(columns)
        return {
            "id": wid, "type": "table", "label": label,
            "columns": [cell(c) for c in columns],
            "rows": [[cell(v) for v in list(r)[:n]] + [""] * (n - len(r)) for r in rows[:500]],
        }

    def build_eye(
        self, disc: np.ndarray, sps: float, label: str = "Eye diagram",
        max_traces: int = 32, points: int = 48, trigger: bool = False,
    ) -> Dict[str, object]:
        """Eye diagram of a real FSK discriminator signal, two symbols wide.

        Symbol timing comes from the zero crossings.  ``trigger=True`` aligns
        each trace on its own transition, for asynchronous framing (RTTY's 1.5
        stop bits); otherwise one common symbol clock is used, so timing jitter
        and drift stay visible.

        The trace data is normalised by DC removal and RMS, not by a per-frame
        min/max or percentile rescale.  This keeps the vertical scale stable
        when the discriminator amplitude or noise changes.  Fewer traces and
        points also halve the telemetry payload.
        """
        empty = {"id": "eye", "type": "eye", "label": label,
                 "eye": np.zeros((0, points), np.int8)}
        d = np.asarray(disc, np.float64)
        if d.size < 4 * sps:
            return empty
        lo, hi = np.percentile(d, [5, 95])
        dc = 0.5 * (lo + hi)
        rms = float(np.sqrt(np.mean((d - dc) ** 2)))
        if rms <= 1e-12:
            return empty
        if self._eye_dc is None or self._eye_scale is None:
            self._eye_dc, self._eye_scale = dc, rms
        else:
            # Slow normalisation: old traces stay comparable between updates,
            # so the incremental delta stream can reuse them.
            self._eye_dc = 0.95 * self._eye_dc + 0.05 * dc
            self._eye_scale = 0.95 * self._eye_scale + 0.05 * rms
        d = (d - self._eye_dc) / max(self._eye_scale, 1e-12)
        k = np.flatnonzero((d[1:] >= 0) != (d[:-1] >= 0))
        if k.size < 2:
            return empty
        cross = k + d[k] / (d[k] - d[k + 1])            # sub-sample crossing times
        if trigger:
            starts = cross - 0.5 * sps
        else:
            phase = np.angle(np.sum(np.exp(2j * np.pi * cross / sps))) / (2 * np.pi)
            first = ((phase - 0.5) % 1.0) * sps         # crossings land at 0.5 and 1.5 UI
            starts = np.arange(first, d.size - 2 * sps, sps)
        starts = starts[(starts >= 0) & (starts + 2 * sps < d.size - 1)][-max_traces:]
        if not starts.size:
            return empty
        at = starts[:, None] + np.linspace(0, 2 * sps, points)
        traces = np.interp(at, np.arange(d.size), d)
        empty["eye"] = np.clip(np.rint(traces * 85), -127, 127).astype(np.int8)  # 1.0 -> 2/3 height
        return empty

    def build_constellation(
        self,
        samples: np.ndarray,
        label: str = "Baseband IQ",
        max_pts: int = 128,
        scale: Optional[float] = None,
        ref: Optional[List[List[float]]] = None,
        pdf_threshold: int = constellation.MAX_POINTS,
        sample_pts: int = constellation.SAMPLE_POINTS,
    ) -> Dict[str, object]:
        arr = np.asarray(samples)
        if arr.size == 0:
            out: Dict[str, object] = {
                "id": "iq",
                "type": "constellation",
                "label": label,
                "q": np.zeros((0, 2), dtype=np.int8),
                "density": np.zeros(0, dtype=np.uint8),
                "grid": 0,
                "scale": float(scale) if scale is not None and scale > 0 else 1.0,
                "axes": ["I", "Q"],
            }
            if ref is not None:
                out["ref"] = ref
            return out
        summarize = arr.size > int(pdf_threshold)
        if summarize:
            pts = arr.ravel()
        elif arr.size > max_pts:
            idx = np.linspace(0, arr.size - 1, max_pts, dtype=np.int32)
            pts = arr[idx]
        else:
            pts = arr
        if scale is not None and scale > 0:
            fixed = float(scale)
        else:
            mag_src = pts[:: max(1, pts.size // 2048)] if pts.size > 4096 else pts
            mags = np.abs(mag_src)
            peak = float(np.percentile(mags, 98)) if mags.size >= 8 else float(np.max(mags))
            fixed = max(peak * 1.15, 1e-9)
        inv = np.float32(127.0 / fixed)
        q = np.empty((pts.size, 2), dtype=np.int8)
        q[:, 0] = np.rint(np.clip(pts.real * inv, -127.0, 127.0)).astype(np.int8)
        q[:, 1] = np.rint(np.clip(pts.imag * inv, -127.0, 127.0)).astype(np.int8)
        if summarize:
            n_keep = max(1, min(int(max_pts), int(sample_pts)))
            q, density = constellation.summarize(q, sample_points=n_keep, grid=constellation.GRID)
            grid = constellation.GRID if density.size else 0
        else:
            density = np.zeros(0, dtype=np.uint8)
            grid = 0
        out = {
            "id": "iq",
            "type": "constellation",
            "label": label,
            "q": q,
            "density": density,
            "grid": grid,
            "scale": float(fixed),
            "axes": ["I", "Q"],
        }
        if ref is not None:
            out["ref"] = ref
        return out

    def build_spectrum(
        self,
        samples: np.ndarray,
        fs: float,
        min_hz: float,
        max_hz: float,
        *,
        label: str,
        x_unit: str = "kHz",
        x_scale: float = 1000.0,
        n_bins: int = 160,
        complex_in: bool = False,
        smooth_attr: str = "_diag_spec_smooth",
        markers: Optional[List[Dict[str, object]]] = None,
        y_min: float = -85.0,
        y_max: float = 5.0,
    ) -> Dict[str, object]:
        x = np.asarray(samples)
        if x.ndim > 1:
            x = x[:, 0]
        n_seg = min(int(x.size), 2048)
        nfft = 2048
        if n_seg == 0:
            vals = np.full(n_bins, y_min, dtype=np.float32)
        else:
            seg = x[-n_seg:]
            cached = self._spec_windows.get(n_seg)
            if cached is None:
                if len(self._spec_windows) > 8:
                    self._spec_windows.clear()
                win = np.hanning(n_seg).astype(np.float32)
                norm = float(np.sum(win)) * 0.5
                cached = (win, norm)
                self._spec_windows[n_seg] = cached
            win, norm = cached
            w_seg = seg * win if np.iscomplexobj(seg) else seg.astype(np.float32) * win
            if n_seg < nfft:
                pad = np.zeros(nfft, dtype=w_seg.dtype)
                pad[:n_seg] = w_seg
                w_seg = pad
            if complex_in:
                spec = np.fft.fftshift(np.fft.fft(w_seg)) / max(norm, 1e-12)
                freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
            else:
                spec = np.fft.rfft(w_seg.astype(np.float32, copy=False)) / max(norm, 1e-12)
                freqs = np.fft.rfftfreq(nfft, 1.0 / fs)

            span_hz = max(float(max_hz - min_hz), 1e-6)
            df = float(fs) / float(nfft)
            mask = (freqs >= min_hz - df) & (freqs <= max_hz + df)
            if not mask.any():
                vals = np.full(n_bins, y_min, dtype=np.float32)
            else:
                f_src = freqs[mask]
                amp_src = np.abs(spec[mask]).astype(np.float64, copy=False)
                in_span = (f_src >= min_hz) & (f_src <= max_hz)
                n_in = int(np.sum(in_span))
                if n_in >= n_bins and n_bins >= 2:
                    f_in = f_src[in_span]
                    a_in = amp_src[in_span]
                    bi = np.rint((f_in - min_hz) / span_hz * (n_bins - 1)).astype(np.int32)
                    bi = np.clip(bi, 0, n_bins - 1)
                    amp_bins = np.zeros(n_bins, dtype=np.float64)
                    hit = np.zeros(n_bins, dtype=bool)
                    np.maximum.at(amp_bins, bi, a_in)
                    hit[bi] = True
                    if not hit.all() and hit.any():
                        idx_all = np.arange(n_bins)
                        amp_bins[~hit] = np.interp(idx_all[~hit], idx_all[hit], amp_bins[hit])
                else:
                    f_dst = np.linspace(min_hz, max_hz, n_bins)
                    amp_bins = np.interp(f_dst, f_src, amp_src)
                vals = (20.0 * np.log10(amp_bins + 1e-9)).astype(np.float32)

        prev = getattr(self, smooth_attr, None)
        if prev is not None and prev.shape == vals.shape:
            vals = 0.6 * prev + 0.4 * vals
        setattr(self, smooth_attr, vals)

        out_w: Dict[str, object] = {
            "id": "spectrum",
            "type": "spectrum",
            "label": label,
            "data": vals,
            "x_min": round(min_hz / x_scale, 2),
            "x_max": round(max_hz / x_scale, 2),
            "x_unit": x_unit,
            "y_min": y_min,
            "y_max": y_max,
            "y_unit": "dB",
        }
        if markers:
            out_w["markers"] = markers
        return out_w
