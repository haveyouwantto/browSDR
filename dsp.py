"""Streaming DSP for browSDR.

Everything here is stateful across blocks and block-size independent, so it can
be fed whatever chunk the hardware thread delivers.

Receive path::

    IQ (fs) -> NCO (tuning offset) -> multi-stage decimation -> channel rate
            -> mode demodulator -> audio LPF -> /N -> linear resample
            -> 48 kHz float32 audio

The spectrum path (crop / zoom) is separate and stateless.
"""

from __future__ import annotations

import json
import struct
import threading
import time
import zlib
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

AUDIO_FS = 48000

# ---------------------------------------------------------------------------
# FFT backend
# ---------------------------------------------------------------------------

try:  # pragma: no cover - depends on the host
    import pyfftw

    pyfftw.interfaces.cache.enable()
    pyfftw.interfaces.cache.set_keepalive_time(5.0)
    from pyfftw.interfaces.numpy_fft import fft as _fft

    FFTW_AVAILABLE = True
except Exception:  # noqa: BLE001
    from numpy.fft import fft as _fft

    FFTW_AVAILABLE = False


def fft_1d(x: np.ndarray) -> np.ndarray:
    if FFTW_AVAILABLE:
        try:
            return _fft(x, threads=1, overwrite_input=False)
        except Exception:  # noqa: BLE001
            return np.fft.fft(x)
    return np.fft.fft(x)


# ---------------------------------------------------------------------------
# filter helpers
# ---------------------------------------------------------------------------


def lowpass(fs: float, cutoff: float, order: int = 4, atten: float = 60.0) -> np.ndarray:
    """Elliptic low-pass as second order sections (float32)."""
    cutoff = max(min(cutoff, 0.45 * fs), fs * 1e-6)
    return signal.ellip(
        order, 0.5, atten, cutoff / (fs / 2.0), btype="low", output="sos"
    ).astype(np.float32)


def steep_lowpass(fs: float, passband: float, stopband: float,
                  atten: float = 70.0, ripple: float = 0.5,
                  max_order: int = 12) -> np.ndarray:
    """Elliptic channel filter with a narrow transition band.

    ``passband``/``stopband`` are absolute frequencies in Hz.  This is what
    gives the demodulators their adjacent channel rejection: the stopband
    starts just outside the wanted signal instead of at the Nyquist frequency.
    """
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
    """Stateful complex mixer ``exp(-2j*pi*f*n/fs)``.

    The per-block table is computed once and cached, while a scalar carries the
    residual phase to the next block.  Keeping the LO phase-continuous matters:
    restarting the phase ramp every block (as the old code did) adds a click at
    the block rate and wrecks SSB/CW audio.
    """

    def __init__(self, fs: float, freq: float = 0.0):
        self.fs = float(fs)
        self._freq = float(freq)
        self.state = np.complex64(1.0)
        self._tables: Dict[int, np.ndarray] = {}

    @property
    def freq(self) -> float:
        return self._freq

    @freq.setter
    def freq(self, value: float) -> None:
        value = float(value)
        if value != self._freq:
            self._freq = value
            self._tables.clear()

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

    def process(self, x: np.ndarray) -> np.ndarray:
        n = x.shape[-1]
        if n == 0 or abs(self._freq) < 1e-6:
            return x
        y = x * (self._table(n) * self.state)
        self.state = np.complex64(
            self.state * np.exp(-2j * np.pi * self._freq * n / self.fs)
        )
        return y

    def reset(self) -> None:
        self.state = np.complex64(1.0)


class Decimator:
    """Multi-stage, stateful complex decimator with anti-alias filtering."""

    def __init__(self, fs: float, decim: int, passband: Optional[float] = None,
                 atten: float = 60.0):
        self.fs = float(fs)
        self.decim = max(1, int(decim))
        self.stages: List[Tuple[int, np.ndarray]] = []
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
            fs_in = out_rate
        self.out_rate = fs_in
        self._zi: List[Optional[np.ndarray]] = [None] * len(self.stages)
        #: per-stage decimation phase carried between blocks (keeps the
        #: output grid continuous: no extra sample at block boundaries)
        self._phase: List[int] = [0] * len(self.stages)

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
                y, zi = signal.sosfilt(sos, y, zi=zi)
                self._zi[i] = zi
                phase = self._phase[i]
                n_in = y.size
                y = y[phase::factor]
                self._phase[i] = (phase - n_in) % factor
            else:
                y = signal.sosfilt(sos, y)
                y = y[::factor]
        return y


class FirDecimator:
    """Linear-phase (FIR) polyphase decimator.

    Used for wide channels (broadcast FM): an IIR anti-alias filter has a
    frequency dependent group delay, which phase-modulates the 19 kHz pilot and
    destroys stereo separation (measured ~13 dB instead of >40 dB).  A linear
    phase FIR has a constant delay for every frequency, so pilot and subcarrier
    stay coherent.

    The output is phase tracked against an absolute sample counter, so the
    decimation phase is preserved even when input blocks are not multiples of
    ``decim``.
    """

    def __init__(self, fs: float, decim: int, passband: float,
                 stopband: Optional[float] = None, atten: float = 50.0):
        self.fs = float(fs)
        self.decim = max(1, int(decim))
        nyq = self.fs / 2.0
        stopband = float(stopband if stopband is not None else 0.5 * self.fs / self.decim)
        passband = min(float(passband), 0.97 * stopband)
        width = max((stopband - passband) / nyq, 1e-4)
        numtaps, beta = signal.kaiserord(atten, width)
        numtaps = int(max(numtaps, 3))
        if numtaps % 2 == 0:
            numtaps += 1
        cutoff = 0.5 * (passband + stopband) / nyq
        taps = signal.firwin(numtaps, cutoff, window=("kaiser", beta))
        self.taps = taps.astype(np.float32)
        self.taps /= self.taps.sum()
        self.delay = (len(self.taps) - 1) // 2
        self.out_rate = self.fs / self.decim
        #: extra history so that the absolute output grid stays aligned mod decim
        self._hist_extra = self.decim - 1
        self.reset()

    def reset(self) -> None:
        self._history = np.zeros(len(self.taps) - 1 + self._hist_extra, dtype=np.complex64)
        self._start_abs = 0        # absolute input index of _history[0]
        self._next_abs = 0         # absolute input index of the next output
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
            # prepend zeros so absolute position 0 is the first input sample
            # and the history length is a multiple of decim (output grid stays
            # aligned to input sample 0 for ever)
            head = len(self.taps) - 1
            head += (-head) % self.decim
            self._history = np.zeros(head, dtype=np.complex64)
            self._start_abs = -head
            self._primed = True

        buf = np.concatenate((self._history, x))
        if buf.dtype != np.complex64:
            buf = buf.astype(np.complex64)
        i_first = (self._next_abs - self._start_abs) // self.decim
        i_last = (buf.size - 1) // self.decim
        n_out = i_last - i_first + 1
        if n_out <= 0:
            y = np.zeros(0, dtype=np.complex64)
        else:
            conv = signal.upfirdn(self.taps, buf, 1, self.decim)
            y = conv[i_first:i_first + n_out]
            self._next_abs += n_out * self.decim

        keep_min = len(self.taps) - 1
        extra = (buf.size - keep_min) % self.decim
        keep = keep_min + extra
        self._history = buf[-keep:].copy()
        self._start_abs += buf.size - keep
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
        # Prefer smaller final factor (cheaper high-taps last stage) and higher decim
        score = (min(factors), -d)
        if score < best_score:
            best_score = score
            best = d
    return best if best is not None else d_max


def _build_wfm_decimator(fs: float, decim: int, pb: float, sb: float,
                         atten: float = 55.0):
    factors: List[int] = []
    d = int(decim)
    cur_fs = float(fs)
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
        if idx < len(factors) - 1:
            st_sb = max(pb * 1.1, f_out - sb)
            stages.append(FirDecimator(f_in, f, passband=pb, stopband=st_sb, atten=atten))
        else:
            stages.append(FirDecimator(f_in, f, passband=pb, stopband=sb, atten=atten))
        f_in = f_out
    return MultiFirDecimator(stages) if len(stages) > 1 else stages[0]


class LinearResampler:
    """Sample-exact rational resampler using linear interpolation.

    Only used for the last small correction (e.g. 51.2 kHz -> 48 kHz) after the
    audio was already band-limited, where linear interpolation is perfectly
    adequate and cheap.  Positions are tracked as exact rationals (``p/q``) so
    the output cannot drift relative to the input.
    """

    def __init__(self, fs_in: float, fs_out: float = AUDIO_FS):
        from fractions import Fraction

        self._imag: Optional["LinearResampler"] = None
        ratio = Fraction(float(fs_in) / float(fs_out)).limit_denominator(1_000_000)
        self.p = int(ratio.numerator)    # input samples per output sample
        self.q = int(ratio.denominator)
        self.prev = np.float32(0.0)
        self.have_prev = False
        self.in_count = 0
        self.out_count = 0

    def reset(self) -> None:
        self.have_prev = False
        self.in_count = 0
        self.out_count = 0

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x)
        if np.iscomplexobj(x):
            # resample I and Q independently with matching, independent state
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
        # largest output index whose interpolation pair (i, i+1) is available
        jmax = (last * self.q - 1) // self.p
        n_out = jmax - j0 + 1
        if n_out <= 0:
            self.prev = np.float32(x[-1])
            self.have_prev = True
            self.in_count += x.size
            return np.zeros(0, dtype=np.float32)

        pos = np.arange(j0, j0 + n_out, dtype=np.int64) * self.p
        i0 = pos // self.q - base
        frac = (pos % self.q).astype(np.float32) / self.q
        y = buf[i0] * (1.0 - frac) + buf[i0 + 1] * frac

        self.out_count = j0 + n_out
        self.in_count += x.size
        self.prev = np.float32(x[-1])
        self.have_prev = True
        return y.astype(np.float32, copy=False)


class WienerDenoiser:
    """Streaming Wiener (spectral) denoiser for demodulated audio.

    Decision-directed a-priori SNR estimation plus a minimum-statistics noise
    floor (a rolling low percentile of the power spectrum).  The transform is
    a 50 % overlap-add STFT, so it works on whatever block size the
    demodulator produces and adds only ``frame - hop`` samples of latency.

    Stereo input uses a single gain mask for both channels, which keeps the
    stereo image intact (independent masks would shift the L/R balance).
    """

    def __init__(self, fs: float = AUDIO_FS, frame: int = 1024,
                 hop: Optional[int] = None, strength: float = 1.0,
                 noise_window: float = 1.0, percentile: float = 25.0):
        self.fs = float(fs)
        self.frame = int(max(64, frame))
        self.hop = int(hop if hop is not None else self.frame // 2)
        if self.hop <= 0 or self.hop > self.frame:
            self.hop = self.frame // 2
        self.strength = float(np.clip(strength, 0.0, 1.0))
        # sqrt-Hann analysis + sqrt-Hann synthesis -> Hann OLA, which sums to
        # one at 50 % overlap (no extra scaling needed).
        self.window = np.sqrt(
            signal.windows.hann(self.frame, sym=False)
        ).astype(np.float32)
        self.noise_frames = int(np.clip(
            round(float(noise_window) * self.fs / self.hop), 8, 256
        ))
        self.noise_percentile = float(np.clip(percentile, 1.0, 50.0))
        self.noise_update_every = max(1, self.noise_frames // 8)
        self.dd_alpha = 0.98
        self.gain_smooth = 0.5
        self.gain_floor = 0.10       # -20 dB residual, avoids musical noise
        self.reset()

    def reset(self, channels: Optional[int] = None) -> None:
        self._channels = channels
        self._in = None
        self._out = None
        self._noise = None
        self._hist = None
        self._hist_pos = 0
        self._hist_count = 0
        self._since_noise = 0
        self._gain_prev = None
        self._gamma_prev = None

    def _prepare(self, channels: int, bins: int) -> None:
        self._channels = channels
        self._in = np.zeros((channels, self.frame - self.hop), dtype=np.float32)
        self._out = np.zeros((channels, self.frame), dtype=np.float32)
        self._gain_prev = np.ones(bins, dtype=np.float32)
        self._gamma_prev = np.ones(bins, dtype=np.float32)
        self._hist = None
        self._noise = None

    def _median_noise(self, est: np.ndarray) -> np.ndarray:
        """Remove narrow tonal peaks from the noise estimate.

        A CW note or a steady carrier occupies only a few FFT bins, so a
        temporal minimum/percentile would otherwise learn it as "noise" and
        suppress it.  A short median filter across frequency keeps the
        broadband noise floor while dropping isolated tones.
        """
        if est.size < 9:
            return est
        pad = 4
        padded = np.pad(est, (pad, pad), mode="edge")
        view = np.lib.stride_tricks.sliding_window_view(padded, 9)
        return np.median(view, axis=-1).astype(np.float32)

    def _gain(self, power: np.ndarray, strength: float) -> np.ndarray:
        bins = power.size
        if self._hist is None:
            self._hist = np.empty((self.noise_frames, bins), dtype=np.float32)
            self._hist[:] = power
            self._hist_count = self.noise_frames
            self._noise = self._median_noise(power.copy())
        else:
            self._hist[self._hist_pos] = power
            self._hist_pos = (self._hist_pos + 1) % self.noise_frames
            self._hist_count = min(self._hist_count + 1, self.noise_frames)
            self._since_noise += 1
            if self._since_noise >= self.noise_update_every:
                self._since_noise = 0
                est = np.percentile(
                    self._hist[: self._hist_count], self.noise_percentile,
                    axis=0,
                ).astype(np.float32)
                est = self._median_noise(est)
                self._noise = 0.8 * self._noise + 0.2 * est

        noise = self._noise + 1e-12
        gamma = power / noise
        # decision-directed a-priori SNR: smooth the previous clean power and
        # add the current excess over the noise floor
        xi = (self.dd_alpha * self._gain_prev * self._gain_prev * self._gamma_prev
              + (1.0 - self.dd_alpha) * np.maximum(gamma - 1.0, 0.0))
        gain = xi / (1.0 + xi)

        # 3-bin smoothing damps isolated "musical noise" spikes; keep the
        # centre weight high so a narrow CW note is not pulled down by its
        # neighbours
        if bins > 2:
            smoothed = gain.copy()
            smoothed[1:-1] = (0.15 * gain[:-2] + 0.7 * gain[1:-1]
                              + 0.15 * gain[2:])
            gain = smoothed
        gain = (self.gain_smooth * gain
                + (1.0 - self.gain_smooth) * self._gain_prev)
        gain = np.maximum(gain, self.gain_floor)

        # strength is applied in the dB domain: gain**s.  A linear blend
        # (1 - s*(1-gain)) makes the first 80 % of the slider almost
        # indistinguishable and only the last steps audible; the power curve
        # spreads the attenuation evenly in dB.
        s = float(np.clip(strength, 0.0, 1.0))
        if s <= 0.0:
            out_gain = np.ones_like(gain)
        elif s >= 1.0:
            out_gain = gain
        else:
            out_gain = np.power(gain, np.float32(s))
        self._gain_prev = gain.astype(np.float32)
        self._gamma_prev = gamma.astype(np.float32)
        return out_gain.astype(np.float32)

    def process(self, x: np.ndarray, strength: Optional[float] = None) -> np.ndarray:
        x = np.asarray(x, dtype=np.float32)
        if x.size == 0:
            return x
        mono = x.ndim == 1
        if mono:
            data = x[None, :]
        elif x.ndim == 2:
            data = x.T
        else:
            return x

        channels = data.shape[0]
        bins = self.frame // 2 + 1
        if self._channels != channels or self._in is None:
            self._prepare(channels, bins)

        buf = np.concatenate((self._in, data), axis=1)
        n_frames = (buf.shape[1] - self.frame) // self.hop + 1
        if n_frames <= 0:
            self._in = buf
            return np.zeros((0,) if mono else (0, channels), dtype=np.float32)

        s = self.strength if strength is None else float(np.clip(strength, 0.0, 1.0))
        pieces = []
        for i in range(n_frames):
            start = i * self.hop
            frame = buf[:, start:start + self.frame] * self.window
            spec = np.fft.rfft(frame, axis=-1)
            power = np.mean(spec.real * spec.real + spec.imag * spec.imag, axis=0)
            gain = self._gain(power, s)
            y = np.fft.irfft(spec * gain, n=self.frame, axis=-1) * self.window
            self._out += y
            pieces.append(self._out[:, : self.hop].copy())
            self._out[:, : self.frame - self.hop] = self._out[:, self.hop:]
            self._out[:, self.frame - self.hop:] = 0.0

        self._in = buf[:, n_frames * self.hop:].copy()
        out = np.concatenate(pieces, axis=1)
        return out[0] if mono else out.T.copy()


class AudioAgc:
    """Peak AGC with attack/release, driven by block statistics."""

    def __init__(self, target: float = 0.5, attack: float = 0.5,
                 release: float = 0.999, max_gain: float = 5000.0):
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


# ---------------------------------------------------------------------------
# demodulator
# ---------------------------------------------------------------------------

#: modes understood by :class:`Demodulator`
MODES = ("AM", "SAM", "SAM-U", "SAM-L", "DSB", "USB", "LSB", "CW", "NFM", "WFM", "RAW")


class Demodulator:
    """Per-client demodulator chain (one instance per web session).

    ``configure()`` is cheap to call on every block: the pipeline is only
    rebuilt when a relevant parameter changed.
    """

    def __init__(self, fs: float, audio_fs: int = AUDIO_FS):
        self.fs = float(fs)
        self.audio_fs = int(audio_fs)
        self.out_fs = int(audio_fs)
        self._key: Optional[Tuple] = None
        self.mode = "AM"
        self.bw = 6000.0
        self.f_offset = 0.0
        self.ch_rate = self.fs
        self.stereo = False
        #: when True (default) WFM always emits 2 channels so that a running
        #: MP3 stream never has to change its channel count mid-stream
        self.stereo_enabled = True
        self._diag_until: float = 0.0
        self._diag_last_ts: float = 0.0
        self._diag_seq: int = 0
        self._diag_payload: Optional[Dict[str, object]] = None
        self._diag_lock = threading.Lock()
        self._diag_mpx_smooth: Optional[np.ndarray] = None
        self._diag_spec_smooth: Optional[np.ndarray] = None
        self._diag_iq_scale: float = 0.0
        self._sam_locked_out: bool = False
        self._sam_snr_db: Optional[float] = None
        self._dsb_last_iq: Optional[np.ndarray] = None
        self._dsb_last_ratio: float = 0.0
        self._wfm_last_snr: float = 0.0
        self._wfm_last_blend: float = 0.0
        self._build("AM", 6000.0, 0.0)

    # -- pipeline construction -------------------------------------------
    def configure(self, mode: str, bw: float, f_offset: float,
                  fs: Optional[float] = None) -> bool:
        mode = (mode or "AM").upper()
        if mode not in MODES:
            mode = "AM"
        bw = float(max(100.0, bw))
        f_offset = float(f_offset)
        if fs is not None and float(fs) != self.fs:
            self.fs = float(fs)
            self._key = None
        key = (mode, round(bw, 3), round(f_offset, 1))
        if key == self._key:
            return False
        self._build(mode, bw, f_offset)
        self._key = key
        return True

    @staticmethod
    def output_rate(mode: str, bw: float, fs: float,
                    audio_fs: int = AUDIO_FS) -> int:
        if str(mode).upper() == "RAW":
            return int(min(max(float(audio_fs), round(float(bw))), float(fs)))
        return int(audio_fs)

    def _channel_target(self, mode: str, bw: float) -> float:
        if mode == "WFM":
            # wide channel: keeps the whole 200 kHz FM signal far away from the
            # decimation filter edge (avoids group-delay induced pilot phase
            # modulation that ruins stereo separation)
            target = 512_000.0
        elif mode == "NFM":
            target = 4.0 * bw
        elif mode in ("AM", "SAM", "SAM-U", "SAM-L", "DSB"):
            target = 4.0 * bw
        elif mode in ("USB", "LSB"):
            target = max(4.0 * bw, 24_000.0)
        elif mode == "CW":
            target = max(6.0 * bw, 12_000.0)
        else:  # RAW
            target = float(self.output_rate("RAW", bw, self.fs, self.audio_fs))
        return max(target, self.audio_fs)

    def _build(self, mode: str, bw: float, f_offset: float) -> None:
        self.mode = mode
        self.bw = bw
        self.f_offset = f_offset
        self.out_fs = self.output_rate(mode, bw, self.fs, self.audio_fs)

        # --- IQ decimation ------------------------------------------------
        if mode == "WFM":
            decim = _smooth_wfm_decim(self.fs)
        else:
            decim = max(1, int(self.fs // self._channel_target(mode, bw)))
        self.decim = decim
        self.ch_rate = self.fs / decim
        onesided = mode in ("USB", "LSB", "SAM-U", "SAM-L")
        passband = min(bw if onesided else 0.5 * bw, 0.42 * self.ch_rate)
        self.channel_lpf = None
        edges = self._channel_edges(mode, bw)
        if edges is not None:
            self.channel_lpf = steep_lowpass(
                self.ch_rate, edges[0], edges[1], atten=70.0
            )
        self.mixer = Nco(self.fs, f_offset)
        # Anti-alias decimation.  A polyphase FIR is *much* cheaper than an IIR
        # cascade for narrow channels (it only computes 1/decim of the outputs)
        # and it is linear phase, which keeps the FM pilot coherent with the
        # 38 kHz subcarrier.  For channels whose passband is close to the
        # output Nyquist (RAW) the FIR would need hundreds of taps, so fall
        # back to the cheap IIR cascade there.
        if mode == "WFM":
            # multi-stage linear-phase FIR: keep +-88 kHz flat for stereo MPX
            # while strongly rejecting adjacent FM stations at +-200 kHz
            pb = min(passband, 88e3, 0.36 * self.ch_rate)
            sb = min(0.48 * self.ch_rate, max(pb + 35e3, min(140e3, 0.5 * bw + 40e3)))
            self.decimator = _build_wfm_decimator(
                self.fs, decim, pb=pb, sb=sb, atten=55.0,
            )
        else:
            fir = FirDecimator(self.fs, decim, passband=passband, atten=45.0)
            cost = len(fir.taps) * self.ch_rate      # MAC/s
            if cost <= 20e6:
                self.decimator = fir
            else:
                self.decimator = Decimator(self.fs, decim, passband=passband)

        # --- audio side ---------------------------------------------------
        self.audio_decim = max(1, int(self.ch_rate // self.audio_fs))
        # split the audio decimation in two steps so the de-emphasis filter can
        # run at the lower rate (it is the cheapest correct place to put it)
        self.ad1 = 1
        for f in (5, 4, 3, 2):
            if self.audio_decim % f == 0:
                self.ad1 = f
                break
        if self.ad1 == 1:
            self.ad1 = self.audio_decim
        self.ad2 = self.audio_decim // self.ad1
        audio_rate = self.ch_rate / self.audio_decim

        self._zi_audio = None
        self._zi_lpf = None
        self._zi_chan = None
        self._zi_sam_ref = None
        self._zi_deemph = None
        self._audio_phase = 0
        self._wfm_phase1 = 0
        self._wfm_phase2 = 0
        self.sam_ref_lpf = None
        self._diag_mpx_smooth = None
        self._diag_spec_smooth = None
        self._diag_iq_scale = 0.0
        self._sam_locked_out = False
        self._sam_snr_db = None
        self._dsb_last_iq = None
        self._dsb_last_ratio = 0.0
        self._wfm_last_snr = 0.0
        self._wfm_last_blend = 0.0
        with self._diag_lock:
            self._diag_payload = None

        if mode == "WFM":
            self._audio_cutoff = 15_000.0
            self.audio_lpf = lowpass(self.ch_rate, 15_000.0, order=6)
            self.mono_lpf = lowpass(self.ch_rate, 15_000.0, order=6)
            self.lmr_lpf = lowpass(self.ch_rate, 15_000.0, order=6)
            self.deemph = self._deemph_sos(self.ch_rate / self.ad1, 75e-6)
            self.dcblock = DcBlocker(self.ch_rate, 20.0)
            self.audio_agc = AudioAgc(target=0.45, attack=0.6, release=0.995, max_gain=3.0)
            self._zi_mono = None
            self._zi_lmr = None
            self._zi_mono_de = None
            self._zi_lmr_de = None
            self._zi_pilot = None
            self._zi_guard = None
            self.rs_mono = LinearResampler(audio_rate, self.audio_fs)
            self.rs_lmr = LinearResampler(audio_rate, self.audio_fs)
            # 19 kHz pilot -> analytic pilot -> squared -> 38 kHz subcarrier.
            # Deriving the subcarrier from the pilot itself (instead of a PLL)
            # is drift free: any pilot frequency error is doubled coherently.
            self.nco_pilot = Nco(self.ch_rate, 19_000.0)
            self.nco_sub = Nco(self.ch_rate, -38_000.0)
            self.pilot_lpf = lowpass(self.ch_rate, 80.0, order=2)
            self.nco_guard = Nco(self.ch_rate, 21_000.0)
            self.guard_lpf = lowpass(self.ch_rate, 500.0, order=2)
            self._pilot_amp = 0.0
            self._guard_power = 0.0
            self._last_sample = np.complex64(0.0)
            self._have_last = False
            self.stereo = False

        elif mode == "NFM":
            self._audio_cutoff = min(0.32 * bw, 3500.0)
            self.audio_lpf = lowpass(self.ch_rate, self._audio_cutoff, order=4)
            # NFM de-emphasis is applied at the audio rate (after resampling)
            self.deemph = self._deemph_sos(self.audio_fs, 300e-6)
            self.dcblock = DcBlocker(self.ch_rate, 20.0)
            self.audio_agc = AudioAgc(target=0.5, attack=0.6, release=0.995, max_gain=4.0)
            self._zi_deemph_on = True
            self.resampler = LinearResampler(audio_rate, self.audio_fs)
            self._last_sample = np.complex64(0.0)
            self._have_last = False

        elif mode in ("AM", "SAM", "SAM-U", "SAM-L"):
            self._audio_cutoff = min(bw if mode in ("SAM-U", "SAM-L") else 0.5 * bw, 6000.0 if mode in ("SAM-U", "SAM-L") else 5000.0)
            self.audio_lpf = lowpass(self.ch_rate, self._audio_cutoff, order=4)
            self.audio_agc = AudioAgc(target=0.5, attack=0.5, release=0.998)
            self.dcblock = DcBlocker(self.ch_rate, 20.0)
            self.resampler = LinearResampler(audio_rate, self.audio_fs)
            if mode in ("SAM", "SAM-U", "SAM-L"):
                # synchronous detector carrier tracking state
                self._sam_phase = 0.0        # carrier phase at block start (rad)
                self._sam_omega = 0.0        # carrier frequency offset (rad/sample)
                self._sam_locked = False
                self._sam_acq = np.zeros(0, dtype=np.complex64)
                self._sam_zi = None
                self._sam_ratio = 0.0
                self._sam_weak = 0
                self._sam_settle = 0
            if mode in ("SAM-U", "SAM-L"):
                shift = 0.5 * bw if mode == "SAM-U" else -0.5 * bw
                self.ssb_nco_down = Nco(self.ch_rate, shift)
                self.ssb_nco_up = Nco(self.ch_rate, -shift)
                # carrier-tracking prefilter: keeps [-400 Hz, +bw] (or [-bw, +400 Hz])
                # so strong opposite-sideband interference cannot swamp the carrier ratio
                ref_margin = 400.0
                ref_shift = 0.5 * (bw - ref_margin) if mode == "SAM-U" else -0.5 * (bw - ref_margin)
                ref_pb = 0.5 * (bw + ref_margin)
                ref_sb = min(ref_pb + max(0.12 * bw, 250.0), 0.45 * self.ch_rate)
                ref_pb = min(ref_pb, 0.9 * ref_sb)
                self.sam_ref_nco_down = Nco(self.ch_rate, ref_shift)
                self.sam_ref_nco_up = Nco(self.ch_rate, -ref_shift)
                self.sam_ref_lpf = steep_lowpass(self.ch_rate, ref_pb, ref_sb, atten=70.0)

        elif mode == "DSB":
            self._audio_cutoff = min(0.5 * bw, 6000.0)
            self.audio_lpf = lowpass(self.ch_rate, self._audio_cutoff, order=4)
            self.audio_agc = AudioAgc(target=0.5, attack=0.6, release=0.995)
            self.dcblock = DcBlocker(self.ch_rate, 20.0)
            self.resampler = LinearResampler(audio_rate, self.audio_fs)
            self._dsb_phase = 0.0
            self._dsb_omega = 0.0
            self._dsb_theta2 = 0.0
            self._dsb_locked = False
            self._dsb_acq = np.zeros(0, dtype=np.complex64)
            self._dsb_zi = None
            self._dsb_weak = 0
            self._dsb_settle = 0

        elif mode in ("USB", "LSB"):
            self._audio_cutoff = max(200.0, 0.55 * bw)
            self.audio_lpf = lowpass(self.ch_rate, self._audio_cutoff, order=4)
            shift = 0.5 * bw if mode == "USB" else -0.5 * bw
            self.ssb_nco_down = Nco(self.ch_rate, shift)
            self.ssb_nco_up = Nco(self.ch_rate, -shift)
            self.audio_agc = AudioAgc(target=0.5, attack=0.6, release=0.995)
            self.resampler = LinearResampler(audio_rate, self.audio_fs)

        elif mode == "CW":
            self._audio_cutoff = max(150.0, min(0.75 * bw, 900.0))
            self.audio_lpf = lowpass(self.ch_rate, self._audio_cutoff, order=4)
            # shift the (zero-beat) CW signal up to an audible 700 Hz note
            self.cw_nco = Nco(self.ch_rate, -700.0)
            self.audio_agc = AudioAgc(target=0.5, attack=0.6, release=0.995)
            self.resampler = LinearResampler(audio_rate, self.audio_fs)

        else:  # RAW: no demodulation, rate-converted IQ at out_fs as stereo floats
            self._audio_cutoff = 0.45 * self.ch_rate
            self.audio_lpf = None
            self.audio_agc = None
            # complex rate conversion ch_rate -> out_fs (exact, drift free)
            self.resampler = LinearResampler(self.ch_rate, self.out_fs)

    def _channel_edges(self, mode: str, bw: float):
        """(passband, stopband) in Hz for the selectivity filter."""
        # the user bandwidth is the *passband*: keep it flat right to bw/2 and
        # put the 70 dB point a short step further out
        if mode in ("AM", "SAM", "DSB"):
            pb = 0.5 * bw
            sb = pb + max(0.12 * bw, 250.0)
        elif mode in ("SAM-U", "SAM-L"):
            pb = 0.48 * bw
            sb = 0.50 * bw + max(0.06 * bw, 150.0)
        elif mode == "NFM":
            pb = 0.5 * bw
            sb = pb + max(0.15 * bw, 400.0)
        elif mode in ("USB", "LSB"):
            pb = 0.52 * bw
            sb = pb + max(0.12 * bw, 250.0)
        elif mode == "CW":
            pb = 0.5 * bw
            sb = pb + max(0.3 * bw, 150.0)
        elif mode == "RAW":
            pb = 0.5 * bw
            sb = min(pb + max(0.12 * bw, 250.0), 0.47 * self.out_fs)
        else:
            return None
        sb = min(sb, 0.45 * self.ch_rate)
        pb = min(pb, 0.9 * sb)
        return (pb, sb)

    @staticmethod
    def _deemph_sos(fs: float, tau: float) -> np.ndarray:
        a = float(1.0 - np.exp(-1.0 / (fs * tau)))
        return np.asarray(
            signal.tf2sos([a, 0.0, 0.0], [1.0, -(1.0 - a), 0.0]), dtype=np.float32
        )

    def reset(self) -> None:
        self._key = None
        self._build(self.mode, self.bw, self.f_offset)

    # -- helpers ----------------------------------------------------------
    def _sos(self, sos: np.ndarray, x: np.ndarray, attr: str,
             complex_zi: bool = False) -> np.ndarray:
        zi = getattr(self, attr)
        if zi is None:
            dtype = np.complex64 if complex_zi else np.float32
            zi = np.zeros((sos.shape[0], 2), dtype=dtype)
        y, zi = signal.sosfilt(sos, x, zi=zi)
        setattr(self, attr, zi)
        return y

    def _decim_keep_phase(self, x: np.ndarray, factor: int, attr: str) -> np.ndarray:
        if factor <= 1 or x.size == 0:
            return x
        ph = getattr(self, attr)
        n = x.size
        y = x[ph::factor]
        setattr(self, attr, (ph - n) % factor)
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

    # -- main entry point -------------------------------------------------
    def process(self, x: np.ndarray) -> np.ndarray:
        """Consume a block of complex baseband, return float32 audio.

        Shape is ``(n,)`` for mono and ``(n, 2)`` for stereo WFM.
        """
        if x.size == 0:
            return np.zeros(0, dtype=np.float32)
        y = self.mixer.process(x)
        y = self.decimator.process(y)
        if y.size == 0:
            return np.zeros(0, dtype=np.float32)

        mode = self.mode
        ch_rate = self.ch_rate
        diag_due = self._diag_due()
        diag_iq = None
        diag_mpx = None
        diag_disc = None
        diag_spec_sig = None

        if mode in ("AM", "SAM"):
            if self.channel_lpf is not None:
                y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
            if mode == "SAM":
                z, locked = self._sync_am_iq(y)
                audio = z.real if locked else np.abs(y).astype(np.float32)
                if diag_due:
                    diag_iq = z if locked else y
            else:
                audio = np.abs(y)
                if diag_due:
                    diag_iq = y
            audio = self.dcblock.process(audio)
            audio = self._audio_chain(audio)

        elif mode in ("SAM-U", "SAM-L"):
            y_track = y
            if self.sam_ref_lpf is not None:
                down_ref = self.sam_ref_nco_down.process(y)
                filt_ref = self._sos(self.sam_ref_lpf, down_ref, "_zi_sam_ref",
                                     complex_zi=True)
                y_track = self.sam_ref_nco_up.process(filt_ref)
            z, locked = self._sync_am_iq(y, y_track=y_track)
            if locked:
                down = self.ssb_nco_down.process(z)
                chan = self.channel_lpf if self.channel_lpf is not None else self.audio_lpf
                filtered = self._sos(chan, down, "_zi_lpf", complex_zi=True)
                audio = 2.0 * self.ssb_nco_up.process(filtered).real
            else:
                audio = np.abs(y_track).astype(np.float32)
            if diag_due:
                diag_iq = z if locked else y_track
            audio = self.dcblock.process(audio)
            audio = self._audio_chain(audio, apply_lpf=False)

        elif mode == "DSB":
            if self.channel_lpf is not None:
                y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
            audio = self._dsb(y)
            if diag_due:
                diag_iq = self._dsb_last_iq if self._dsb_last_iq is not None else y
            audio = self.dcblock.process(audio)
            audio = self._audio_chain(audio)

        elif mode in ("USB", "LSB"):
            down = self.ssb_nco_down.process(y)
            chan = self.channel_lpf if self.channel_lpf is not None else self.audio_lpf
            filtered = self._sos(chan, down, "_zi_lpf", complex_zi=True)
            audio = 2.0 * self.ssb_nco_up.process(filtered).real
            audio = self._audio_chain(audio, apply_lpf=False)
            if diag_due:
                diag_spec_sig = audio

        elif mode == "CW":
            # narrow filter at baseband, then shift to a 700 Hz beat note
            chan = self.channel_lpf if self.channel_lpf is not None else self.audio_lpf
            filtered = self._sos(chan, y, "_zi_lpf", complex_zi=True)
            beat = 2.0 * self.cw_nco.process(filtered).real
            audio = self._audio_chain(beat, apply_lpf=False)
            if diag_due:
                diag_spec_sig = audio

        elif mode in ("WFM", "NFM"):
            if mode == "NFM" and self.channel_lpf is not None:
                y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
            if self._have_last:
                prev = np.empty(y.size + 1, dtype=np.complex64)
                prev[0] = self._last_sample
                prev[1:] = y
            else:
                prev = y
            disc = np.angle(prev[1:] * np.conj(prev[:-1]))
            self._last_sample = np.complex64(y[-1])
            self._have_last = True

            if mode == "NFM":
                if diag_due:
                    diag_disc = disc
                    diag_iq = y
                audio = disc * (ch_rate / (2.0 * np.pi)) / max(0.6 * self.bw, 1000.0)
                audio = self.dcblock.process(audio)
                if self.audio_lpf is not None and audio.size:
                    audio = self._sos(self.audio_lpf, audio, "_zi_audio")
                if audio.size and self.audio_decim > 1:
                    audio = self._decim_keep_phase(audio, self.audio_decim, "_audio_phase")
                if self.resampler is not None and audio.size:
                    audio = self.resampler.process(audio)
                if getattr(self, "_zi_deemph_on", False) and audio.size:
                    audio = self._sos(self.deemph, audio.astype(np.float32),
                                      "_zi_deemph")
                if self.audio_agc is not None and audio.size:
                    audio = self.audio_agc.process(audio)
            else:
                mpx = disc * (ch_rate / (2.0 * np.pi)) / 75_000.0
                mpx = self.dcblock.process(mpx)
                if diag_due:
                    diag_mpx = mpx
                audio = self._wfm(mpx.astype(np.float32))

        else:  # RAW: filtered IQ at audio_fs as an (n, 2) stereo block
            if self.channel_lpf is not None:
                y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
            y = self.resampler.process(y)
            audio = np.empty((y.size, 2), dtype=np.float32)
            audio[:, 0] = y.real
            audio[:, 1] = y.imag
            if diag_due:
                diag_iq = y
                diag_spec_sig = y

        out = np.nan_to_num(audio, nan=0.0, posinf=0.0, neginf=0.0)
        if diag_due:
            self._capture_diag(
                mode,
                diag_iq=diag_iq,
                mpx=diag_mpx,
                disc=diag_disc,
                spec_sig=diag_spec_sig,
                audio=out,
            )
        return out

    def _sync_am(self, y: np.ndarray) -> np.ndarray:
        z, locked = self._sync_am_iq(y)
        return z.real if locked else np.abs(y).astype(np.float32)

    def _sync_am_iq(self, y: np.ndarray,
                    y_track: Optional[np.ndarray] = None) -> Tuple[Optional[np.ndarray], bool]:
        """Synchronous AM carrier tracker returning carrier-locked baseband ``z``.

        The carrier is first *acquired* from the spectrum of the channel
        signal (the strongest line near the tuned frequency - the carrier of a
        broadcast AM station is a discrete line, the modulation is not), then
        tracked with a slow phase loop that follows drift and free-wheels
        through fades.

        The loop is deliberately slow (a few Hz of bandwidth): the low
        frequency part of the modulation sits only a few Hz away from the
        carrier and must not pull the reference around.
        """
        ref_in = y_track if y_track is not None else y
        n = y.size
        if n < 8:
            return None, False
        fs = self.ch_rate
        level = float(np.mean(np.abs(ref_in))) + 1e-12

        # ------------------------------------------------ frequency acquisition
        if not self._sam_locked:
            self._sam_acq = np.concatenate((self._sam_acq, ref_in))[-8192:]
            if self._sam_acq.size >= 8192 and (self._sam_acq.size % 4096) < n:
                freq = self._sam_acquire()
                if freq is not None:
                    self._sam_omega = 2.0 * np.pi * freq / fs
                    self._sam_phase = 0.0
                    self._sam_zi = None
                    self._sam_locked = True
                    self._sam_weak = 0
                    self._sam_acq = np.zeros(0, dtype=np.complex64)
            # envelope until the carrier is found
            self._sam_phase = float(
                (self._sam_phase + self._sam_omega * n) % (2.0 * np.pi)
            )
            self._sam_locked_out = False
            self._sam_snr_db = None
            return None, False

        # ------------------------------------------------------- phase tracking
        # The carrier phase is *measured* every block instead of being
        # accumulated in a loop: a narrow complex low pass of the de-rotated
        # signal gives the carrier phasor, its rotation gives the residual
        # frequency, and the phase of the current block is extrapolated from
        # that.  Nothing to tune, nothing that can run away, no phase
        # discontinuity when the gain changes.
        idx = np.arange(n, dtype=np.float64)
        a = 1.0 - np.exp(-2.0 * np.pi * self.SAM_BW / fs)
        if self._sam_zi is None:
            self._sam_zi = np.zeros(1, dtype=np.complex64)

        # continuous (open loop) de-rotation ramp: a per-block ramp that
        # restarts at zero would be discontinuous and the carrier low pass
        # would see a phase jump of omega*n every block
        ph = self._sam_phase + self._sam_omega * idx
        de = np.exp(-1j * ph).astype(np.complex64)
        ref, self._sam_zi = signal.lfilter(
            [a], [1.0, -(1.0 - a)], ref_in * de, zi=self._sam_zi
        )
        mc = complex(np.mean(ref))
        ratio = abs(mc) / level
        self._sam_ratio = 0.9 * self._sam_ratio + 0.1 * ratio

        locked_out = False
        z = None
        if ratio > 0.10:
            rate = 0.0
            if self._sam_settle > 0:
                self._sam_settle -= 1
            else:
                if ref.size > 1:
                    rate = float(np.angle(np.mean(ref[1:] * np.conj(ref[:-1]))))
                # frequency-locked loop: direct measurement, bounded by the
                # filter bandwidth (no integrator that could run away)
                if ratio > 0.15:
                    self._sam_omega += self.SAM_KF * rate
            # one pole low pass lags by tau samples; extrapolate to this block
            tau = (1.0 - a) / a
            theta = float(np.angle(mc)) + rate * (idx - 0.5 * (n - 1) + tau)
            self._sam_weak = 0
            z = (y * np.exp(-1j * (ph + theta))).astype(np.complex64)
            locked_out = True
            if self._diag_due():
                c_ang = float(np.angle(mc))
                ref_rot = ref * np.exp(-1j * c_ang)
                q_var = float(np.var(ref_rot.imag)) + 1e-12
                c_pow = float(abs(mc) ** 2)
                self._sam_snr_db = float(np.clip(10.0 * np.log10(max(c_pow, 1e-12) / q_var), -10.0, 60.0))
        else:
            # fade / no carrier: flywheel, and fall back to the envelope if it
            # stays that way (SAM must never be worse than plain AM)
            self._sam_weak += 1
            if self._sam_weak > 250:          # ~5 s without a carrier
                self._sam_locked = False
                self._sam_acq = np.zeros(0, dtype=np.complex64)
                self._sam_weak = 0

        # advance the open loop ramp; the phase itself is measured every block
        # (feed forward), so nothing accumulates and nothing can run away
        self._sam_phase = float(
            (self._sam_phase + self._sam_omega * n) % (2.0 * np.pi)
        )
        self._sam_locked_out = locked_out
        if not locked_out:
            self._sam_snr_db = None
        return z, locked_out

    #: carrier reference low pass bandwidth (Hz) - a few Hz: the modulation's
    #: low frequency content is only a few Hz away and must not pull the loop
    SAM_BW = 8.0
    SAM_KF = 0.4
    SAM_SEARCH_HZ = 300.0
    SAM_PREFER_HZ = 60.0

    def _sam_acquire(self):
        """Frequency of the strongest line near DC, or None if there is none."""
        buf = self._sam_acq
        if buf.size < 4096:
            return None
        nfft = 1 << 14
        spec = np.abs(np.fft.fftshift(np.fft.fft(buf * np.hanning(buf.size), nfft)))
        freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / self.ch_rate))
        mask = np.abs(freqs) <= self.SAM_SEARCH_HZ
        if not mask.any():
            return None
        band, f = spec[mask], freqs[mask]
        med = float(np.median(band)) + 1e-20
        i = int(np.argmax(band))
        if band[i] < 8.0 * med:
            return None
        # a decent line close to the tuned frequency wins: that is where the
        # operator tunes the carrier, a strong sideband may lie further away
        near = np.abs(f) <= self.SAM_PREFER_HZ
        if near.any():
            j = int(np.argmax(band[near]))
            if band[near][j] >= 0.5 * band[i]:
                i = int(np.where(near)[0][j])
        return float(f[i])

    # -- DSB-SC (suppressed-carrier synchronous detector via squaring) ----
    DSB_BW = 12.0
    DSB_KF = 0.35
    DSB_SEARCH_HZ = 300.0

    def _dsb_acquire(self):
        """Estimate suppressed-carrier offset from the squared signal spectrum."""
        buf = self._dsb_acq.astype(np.complex128)
        if buf.size < 4096:
            return None
        nfft = 1 << 14
        sq = buf * buf
        spec = np.abs(np.fft.fftshift(np.fft.fft(sq * np.hanning(sq.size), nfft)))
        freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / self.ch_rate))
        mask = np.abs(freqs) <= 2.0 * self.DSB_SEARCH_HZ
        if not mask.any():
            return None
        band, f = spec[mask], freqs[mask]
        med = float(np.median(band)) + 1e-30
        i = int(np.argmax(band))
        if band[i] < 6.0 * med:
            return None
        near = np.abs(f) <= 2.0 * self.SAM_PREFER_HZ
        if near.any():
            j = int(np.argmax(band[near]))
            if band[near][j] >= 0.5 * band[i]:
                i = int(np.where(near)[0][j])
        return 0.5 * float(f[i])

    def _dsb(self, y: np.ndarray) -> np.ndarray:
        """Double-sideband suppressed-carrier (DSB-SC) synchronous detector.

        Squaring ``y = m(t) * exp(j*(df*t + phi))`` yields
        ``m(t)^2 * exp(2j*(df*t + phi))``, whose positive mean ``E[m^2]``
        creates a discrete carrier at ``2*df`` even when the carrier itself is
        completely suppressed.  Unwrapping the doubled phase mod ``4*pi`` keeps
        ``0.5 * theta2`` continuous across ``+-pi`` so audio polarity never flips.
        """
        n = y.size
        if n < 8:
            return y.real.astype(np.float32)
        fs = self.ch_rate
        idx = np.arange(n, dtype=np.float64)

        if not self._dsb_locked:
            self._dsb_acq = np.concatenate((self._dsb_acq, y))[-8192:]
            if self._dsb_acq.size >= 4096 and (self._dsb_acq.size % 2048) < n:
                freq = self._dsb_acquire()
                if freq is not None:
                    self._dsb_omega = 2.0 * np.pi * freq / fs
                    self._dsb_phase = 0.0
                    self._dsb_theta2 = 0.0
                    self._dsb_zi = None
                    self._dsb_locked = True
                    self._dsb_weak = 0
                    self._dsb_acq = np.zeros(0, dtype=np.complex64)
            ph = self._dsb_phase + self._dsb_omega * idx
            audio = (y * np.exp(-1j * (ph + 0.5 * self._dsb_theta2))).real
            self._dsb_phase = float(
                (self._dsb_phase + self._dsb_omega * n) % (2.0 * np.pi)
            )
            self._dsb_last_ratio = 0.0
            if self._diag_due():
                self._dsb_last_iq = y
            return audio.astype(np.float32)

        a = 1.0 - np.exp(-2.0 * np.pi * self.DSB_BW / fs)
        if self._dsb_zi is None:
            self._dsb_zi = np.zeros(1, dtype=np.complex128)
        ph = self._dsb_phase + self._dsb_omega * idx
        z = y.astype(np.complex128) * np.exp(-1j * ph)
        ref2, self._dsb_zi = signal.lfilter(
            [a], [1.0, -(1.0 - a)], z * z, zi=self._dsb_zi
        )
        mc2 = complex(np.mean(ref2))
        level2 = float(np.mean(z.real * z.real + z.imag * z.imag)) + 1e-30
        ratio = abs(mc2) / level2
        self._dsb_last_ratio = float(ratio)

        if ratio > 0.15:
            rate2 = 0.0
            if self._dsb_settle > 0:
                self._dsb_settle -= 1
            else:
                if ref2.size > 1:
                    rate2 = float(np.angle(np.mean(ref2[1:] * np.conj(ref2[:-1]))))
                if ratio > 0.20:
                    self._dsb_omega += 0.5 * self.DSB_KF * rate2
            tau = (1.0 - a) / a
            diff2 = float(np.angle(mc2 * np.exp(-1j * self._dsb_theta2)))
            theta2_mid = (self._dsb_theta2 + diff2) % (4.0 * np.pi)
            self._dsb_theta2 = (theta2_mid + (1.0 - self.DSB_KF) * rate2 * n) % (4.0 * np.pi)
            theta = 0.5 * theta2_mid + 0.5 * rate2 * (idx - 0.5 * (n - 1) + tau)
            self._dsb_weak = 0
            z_locked = z * np.exp(-1j * theta)
            if self._diag_due():
                self._dsb_last_iq = z_locked.astype(np.complex64)
            audio = z_locked.real
        else:
            # pause in speech / fade: flywheel coherently without rectifying
            self._dsb_weak += 1
            if self._dsb_weak > 250:
                self._dsb_locked = False
                self._dsb_acq = np.zeros(0, dtype=np.complex64)
                self._dsb_weak = 0
            z_fly = z * np.exp(-1j * (0.5 * self._dsb_theta2))
            if self._diag_due():
                self._dsb_last_iq = z_fly.astype(np.complex64)
            audio = z_fly.real

        self._dsb_phase = float(
            (self._dsb_phase + self._dsb_omega * n) % (2.0 * np.pi)
        )
        return audio.astype(np.float32)

    # -- WFM (mono + stereo) ---------------------------------------------
    def _wfm(self, mpx: np.ndarray) -> np.ndarray:
        # ---- pilot detection and 38 kHz subcarrier ----------------------
        p19 = self.nco_pilot.process(mpx)
        p_lp = self._sos(self.pilot_lpf, p19, "_zi_pilot", complex_zi=True)
        # |p_lp|^2 = |p38| and is flat across a block: one scalar is enough
        probe = p_lp[::8]
        power = float(np.mean(np.square(probe.real) + np.square(probe.imag))) + 1e-12
        amp = float(np.sqrt(power))
        self._pilot_amp = 0.9 * self._pilot_amp + 0.1 * amp

        # guard band at 21 kHz (between 19 kHz pilot and 23 kHz L-R): estimates
        # the true FM noise floor so pure static never triggers stereo
        g21 = self.nco_guard.process(mpx)
        g_lp = self._sos(self.guard_lpf, g21, "_zi_guard", complex_zi=True)
        g_probe = g_lp[::8]
        g_power = float(np.mean(np.square(g_probe.real) + np.square(g_probe.imag))) * (80.0 / 500.0)
        self._guard_power = (
            g_power if self._guard_power <= 0.0
            else 0.9 * self._guard_power + 0.1 * g_power
        )
        pilot_snr = (self._pilot_amp * self._pilot_amp) / max(self._guard_power, 1e-12)
        stereo = (self._pilot_amp > 0.010) and (pilot_snr > 16.0)
        self.stereo = stereo
        # smooth stereo blend: full separation when pilot SNR >= ~24 dB,
        # gradually narrows L-R on noisy signals to keep 38 kHz hiss low
        blend = float(np.clip((pilot_snr - 16.0) / 500.0, 0.0, 1.0)) ** 0.5
        self._wfm_last_snr = float(pilot_snr)
        self._wfm_last_blend = float(blend if stereo else 0.0)

        # ---- L+R and L-R -------------------------------------------------
        mono = self._sos(self.mono_lpf, mpx, "_zi_mono")
        # p_lp is the pilot at baseband: squaring and shifting back to
        # +38 kHz gives a coherent subcarrier.  Re(x*conj(c)) is expanded into
        # real arithmetic to avoid a per-sample complex multiply + conjugate.
        p38 = self.nco_sub.process(p_lp * p_lp)
        lmr = (mpx.real * p38.real + mpx.imag * p38.imag)
        lmr *= np.float32(2.0 / power)
        lmr = self._sos(self.lmr_lpf, lmr, "_zi_lmr")

        if self.ad1 > 1:
            n_m = mono.size
            ph1 = self._wfm_phase1
            mono = mono[ph1::self.ad1]
            lmr = lmr[ph1::self.ad1]
            self._wfm_phase1 = (ph1 - n_m) % self.ad1
        mono = self._sos(self.deemph, mono, "_zi_mono_de")
        lmr = self._sos(self.deemph, lmr, "_zi_lmr_de")
        if self.ad2 > 1:
            n_m2 = mono.size
            ph2 = self._wfm_phase2
            mono = mono[ph2::self.ad2]
            lmr = lmr[ph2::self.ad2]
            self._wfm_phase2 = (ph2 - n_m2) % self.ad2
        mono = self.rs_mono.process(mono)
        lmr = self.rs_lmr.process(lmr)

        if stereo:
            k = min(mono.size, lmr.size)
            if k == 0:
                return np.zeros(0, dtype=np.float32)
            lmr_s = lmr[:k] * np.float32(blend)
            out = np.empty((k, 2), dtype=np.float32)
            out[:, 0] = 0.5 * (mono[:k] + lmr_s)
            out[:, 1] = 0.5 * (mono[:k] - lmr_s)
        elif self.stereo_enabled:
            out = np.repeat(mono[:, None], 2, axis=1)
        else:
            out = mono

        if self.audio_agc is not None and out.size:
            out = self.audio_agc.process(out)
        return out.astype(np.float32, copy=False)

    # -- decoder telemetry (on-demand data-driven widgets) ----------------
    DIAG_INTERVAL = 0.08
    _MODE_TITLES = {
        "AM": "AM · Envelope",
        "SAM": "SAM · Synchronous AM",
        "SAM-U": "SAM-U · Upper Sync AM",
        "SAM-L": "SAM-L · Lower Sync AM",
        "DSB": "DSB · Suppressed Carrier",
        "USB": "USB · Upper Sideband",
        "LSB": "LSB · Lower Sideband",
        "CW": "CW · Morse",
        "NFM": "NFM · Narrow FM",
        "WFM": "WFM · Broadcast FM",
        "RAW": "RAW · Baseband IQ",
    }

    def enable_diagnostics(self, ttl: float = 2.0) -> None:
        self._diag_until = max(self._diag_until, time.monotonic() + float(ttl))

    def disable_diagnostics(self) -> None:
        self._diag_until = 0.0

    def _diag_due(self) -> bool:
        now = time.monotonic()
        return now < self._diag_until and (now - self._diag_last_ts) >= self.DIAG_INTERVAL

    def _build_constellation(self, samples: np.ndarray, label: str = "Baseband IQ",
                             max_pts: int = 128) -> Dict[str, object]:
        arr = np.asarray(samples)
        if arr.size == 0:
            return {"id": "iq", "type": "constellation", "label": label,
                    "points": [], "scale": 1.0, "axes": ["I", "Q"]}
        if arr.size > max_pts:
            idx = np.linspace(0, arr.size - 1, max_pts, dtype=np.int32)
            pts = arr[idx]
        else:
            pts = arr
        mags = np.abs(pts)
        peak = float(np.percentile(mags, 98)) if mags.size >= 8 else float(np.max(mags))
        peak = max(peak, 1e-6)
        if self._diag_iq_scale <= 0.0:
            self._diag_iq_scale = peak
        else:
            self._diag_iq_scale = 0.75 * self._diag_iq_scale + 0.25 * peak
        scale = max(self._diag_iq_scale * 1.15, 1e-6)
        coords = [[round(float(z.real), 3), round(float(z.imag), 3)] for z in pts]
        return {
            "id": "iq",
            "type": "constellation",
            "label": label,
            "points": coords,
            "scale": round(float(scale), 4),
            "axes": ["I", "Q"],
        }

    def _build_spectrum(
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
        nfft = 2048 if x.size >= 2048 else (1024 if x.size >= 1024 else 512)
        if x.size < nfft:
            pad = np.zeros(nfft, dtype=x.dtype)
            pad[-x.size:] = x
            seg = pad
        else:
            seg = x[-nfft:]
        win = np.hanning(nfft).astype(np.float32)
        norm = float(np.sum(win)) * 0.5
        if complex_in:
            spec = np.fft.fftshift(np.fft.fft(seg * win)) / max(norm, 1e-12)
            freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / fs))
        else:
            spec = np.fft.rfft(seg.astype(np.float32) * win) / max(norm, 1e-12)
            freqs = np.fft.rfftfreq(nfft, 1.0 / fs)

        mask = (freqs >= min_hz) & (freqs <= max_hz)
        if not mask.any():
            vals = np.full(n_bins, y_min, dtype=np.float32)
        else:
            db = 20.0 * np.log10(np.abs(spec[mask]) + 1e-9)
            if db.size >= n_bins:
                edges = np.linspace(0, db.size, n_bins + 1, dtype=np.int32)
                vals = np.array([
                    float(np.max(db[edges[i]:max(edges[i] + 1, edges[i + 1])]))
                    for i in range(n_bins)
                ], dtype=np.float32)
            else:
                src_x = np.linspace(0.0, 1.0, db.size)
                dst_x = np.linspace(0.0, 1.0, n_bins)
                vals = np.interp(dst_x, src_x, db).astype(np.float32)

        prev = getattr(self, smooth_attr, None)
        if prev is not None and prev.shape == vals.shape:
            vals = 0.6 * prev + 0.4 * vals
        setattr(self, smooth_attr, vals)

        out_w: Dict[str, object] = {
            "id": "spectrum",
            "type": "spectrum",
            "label": label,
            "data": [round(float(v), 1) for v in vals],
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

    def _capture_diag(
        self,
        mode: str,
        *,
        diag_iq: Optional[np.ndarray] = None,
        mpx: Optional[np.ndarray] = None,
        disc: Optional[np.ndarray] = None,
        spec_sig: Optional[np.ndarray] = None,
        audio: Optional[np.ndarray] = None,
    ) -> None:
        now = time.monotonic()
        self._diag_last_ts = now
        agc_gain = float(getattr(self.audio_agc, "gain", 1.0) or 1.0) if self.audio_agc else 1.0
        agc_db = 20.0 * np.log10(max(agc_gain, 1e-6))

        audio_arr = np.asarray(audio, dtype=np.float32) if audio is not None else np.zeros(0, dtype=np.float32)
        rms = float(np.sqrt(np.mean(audio_arr * audio_arr))) if audio_arr.size else 0.0
        rms_db = float(20.0 * np.log10(max(rms, 1e-6)))

        widgets: List[Dict[str, object]] = []

        if mode in ("SAM", "SAM-U", "SAM-L"):
            locked = bool(self._sam_locked_out)
            freq_hz = float(self._sam_omega * self.ch_rate / (2.0 * np.pi))
            ratio = float(np.clip(self._sam_ratio, 0.0, 1.0))
            widgets.append({
                "id": "lock", "type": "badge", "label": "Carrier",
                "value": "LOCKED" if locked else ("TRACKING" if self._sam_locked else "ACQUIRING"),
                "tone": "ok" if locked else "warn",
            })
            widgets.append({
                "id": "offset", "type": "metric", "label": "Offset",
                "value": f"{freq_hz:+.1f}" if self._sam_locked else "--",
                "unit": "Hz",
            })
            widgets.append({
                "id": "snr", "type": "metric", "label": "Carrier SNR",
                "value": f"{self._sam_snr_db:.1f}" if self._sam_snr_db is not None else "--",
                "unit": "dB",
            })
            widgets.append({
                "id": "agc", "type": "metric", "label": "AGC",
                "value": f"{agc_db:+.1f}", "unit": "dB",
            })
            widgets.append({
                "id": "coherence", "type": "meter", "label": "Coherence",
                "value": round(ratio, 3), "min": 0.0, "max": 1.0,
                "display": f"{ratio * 100:.0f}%",
                "tone": "ok" if ratio > 0.2 else "warn",
            })
            if diag_iq is not None:
                widgets.append(self._build_constellation(diag_iq, label="Baseband IQ"))

        elif mode == "DSB":
            locked = bool(self._dsb_locked)
            freq_hz = float(self._dsb_omega * self.ch_rate / (2.0 * np.pi))
            ratio = float(np.clip(self._dsb_last_ratio, 0.0, 1.0))
            widgets.append({
                "id": "lock", "type": "badge", "label": "Carrier",
                "value": "LOCKED" if (locked and ratio > 0.15) else ("FLYWHEEL" if locked else "ACQUIRING"),
                "tone": "ok" if (locked and ratio > 0.15) else "warn",
            })
            widgets.append({
                "id": "offset", "type": "metric", "label": "Offset",
                "value": f"{freq_hz:+.1f}" if locked else "--",
                "unit": "Hz",
            })
            widgets.append({
                "id": "agc", "type": "metric", "label": "AGC",
                "value": f"{agc_db:+.1f}", "unit": "dB",
            })
            widgets.append({
                "id": "coherence", "type": "meter", "label": "Squaring lock",
                "value": round(ratio, 3), "min": 0.0, "max": 1.0,
                "display": f"{ratio * 100:.0f}%",
                "tone": "ok" if ratio > 0.2 else "warn",
            })
            if diag_iq is not None:
                widgets.append(self._build_constellation(diag_iq, label="Baseband IQ"))

        elif mode == "WFM":
            stereo = bool(self.stereo)
            snr_db = float(10.0 * np.log10(max(self._wfm_last_snr, 1e-6)))
            blend = float(np.clip(self._wfm_last_blend, 0.0, 1.0))
            widgets.append({
                "id": "stereo", "type": "badge", "label": "Output",
                "value": "STEREO" if stereo else "MONO",
                "tone": "ok" if stereo else "neutral",
            })
            widgets.append({
                "id": "pilot_snr", "type": "metric", "label": "Pilot SNR",
                "value": f"{snr_db:.1f}", "unit": "dB",
            })
            widgets.append({
                "id": "pilot", "type": "metric", "label": "19k Pilot",
                "value": f"{self._pilot_amp:.3f}", "unit": "",
            })
            widgets.append({
                "id": "agc", "type": "metric", "label": "AGC",
                "value": f"{agc_db:+.1f}", "unit": "dB",
            })
            widgets.append({
                "id": "blend", "type": "meter", "label": "Stereo blend",
                "value": round(blend, 3), "min": 0.0, "max": 1.0,
                "display": f"{blend * 100:.0f}%",
                "tone": "ok" if stereo else "neutral",
            })
            if mpx is not None and mpx.size:
                max_khz = min(76.0, 0.48 * self.ch_rate / 1000.0)
                markers = [
                    {"x": 19.0, "label": "19k", "color": "#facc15"},
                    {"x": 38.0, "label": "38k", "color": "#34d399"},
                ]
                if max_khz >= 58.0:
                    markers.append({"x": 57.0, "label": "57k", "color": "#c084fc"})
                widgets.append(self._build_spectrum(
                    mpx, self.ch_rate, 0.0, max_khz * 1000.0,
                    label="FM MPX Spectrum", x_unit="kHz", x_scale=1000.0,
                    smooth_attr="_diag_mpx_smooth", markers=markers,
                    y_min=-80.0, y_max=5.0,
                ))

        elif mode == "AM":
            env = np.abs(diag_iq) if diag_iq is not None and diag_iq.size else np.zeros(1, dtype=np.float32)
            env_mean = float(np.mean(env)) + 1e-9
            mod_depth = float(np.clip(np.std(env) / env_mean, 0.0, 1.5))
            iq_rms = float(np.sqrt(np.mean(np.abs(diag_iq) ** 2))) if diag_iq is not None and diag_iq.size else 0.0
            iq_db = 20.0 * np.log10(max(iq_rms, 1e-6))
            widgets.append({"id": "det", "type": "badge", "label": "Detector", "value": "ENVELOPE", "tone": "info"})
            widgets.append({"id": "level", "type": "metric", "label": "IF Level", "value": f"{iq_db:.1f}", "unit": "dBFS"})
            widgets.append({"id": "mod", "type": "metric", "label": "Mod Depth", "value": f"{mod_depth * 100:.0f}", "unit": "%"})
            widgets.append({"id": "agc", "type": "metric", "label": "AGC", "value": f"{agc_db:+.1f}", "unit": "dB"})
            if diag_iq is not None:
                widgets.append(self._build_constellation(diag_iq, label="Passband IQ"))

        elif mode == "NFM":
            if disc is not None and disc.size:
                freq_inst = disc * (self.ch_rate / (2.0 * np.pi))
                dc_hz = float(np.mean(freq_inst))
                dev_khz = float(np.percentile(np.abs(freq_inst - dc_hz), 98)) / 1000.0
            else:
                dc_hz, dev_khz = 0.0, 0.0
            iq_rms = float(np.sqrt(np.mean(np.abs(diag_iq) ** 2))) if diag_iq is not None and diag_iq.size else 0.0
            iq_db = 20.0 * np.log10(max(iq_rms, 1e-6))
            widgets.append({"id": "det", "type": "badge", "label": "Detector", "value": "FM DISC", "tone": "info"})
            widgets.append({"id": "err", "type": "metric", "label": "Tuning Err", "value": f"{dc_hz:+.0f}", "unit": "Hz"})
            widgets.append({"id": "dev", "type": "metric", "label": "Peak Dev", "value": f"{dev_khz:.2f}", "unit": "kHz"})
            widgets.append({"id": "level", "type": "metric", "label": "IF Level", "value": f"{iq_db:.1f}", "unit": "dBFS"})
            widgets.append({"id": "agc", "type": "metric", "label": "AGC", "value": f"{agc_db:+.1f}", "unit": "dB"})
            if diag_iq is not None:
                widgets.append(self._build_constellation(diag_iq, label="Phasor IQ"))

        elif mode in ("USB", "LSB", "CW"):
            widgets.append({"id": "det", "type": "badge", "label": "Filter", "value": mode, "tone": "info"})
            widgets.append({"id": "bw", "type": "metric", "label": "Width", "value": f"{self.bw / 1000:.2f}" if self.bw >= 1000 else f"{self.bw:.0f}", "unit": "kHz" if self.bw >= 1000 else "Hz"})
            widgets.append({"id": "audio_rms", "type": "metric", "label": "Audio RMS", "value": f"{rms_db:.1f}", "unit": "dBFS"})
            widgets.append({"id": "agc", "type": "metric", "label": "AGC", "value": f"{agc_db:+.1f}", "unit": "dB"})
            if spec_sig is not None and spec_sig.size:
                if mode == "CW":
                    max_hz = 2000.0
                    markers = [{"x": 700.0, "label": "700 Hz", "color": "#38bdf8"}]
                    x_unit, x_scale = "Hz", 1.0
                else:
                    max_hz = min(max(self.bw * 1.2, 3200.0), 6000.0)
                    markers = None
                    x_unit, x_scale = "kHz", 1000.0
                widgets.append(self._build_spectrum(
                    spec_sig, float(self.out_fs), 0.0, max_hz,
                    label="Audio Spectrum", x_unit=x_unit, x_scale=x_scale,
                    markers=markers, y_min=-80.0, y_max=5.0,
                ))

        else:  # RAW
            iq_rms = float(np.sqrt(np.mean(np.abs(diag_iq) ** 2))) if diag_iq is not None and diag_iq.size else 0.0
            iq_db = 20.0 * np.log10(max(iq_rms, 1e-6))
            widgets.append({"id": "det", "type": "badge", "label": "Stream", "value": "IQ PASSTHROUGH", "tone": "info"})
            widgets.append({"id": "rate", "type": "metric", "label": "Out Rate", "value": f"{self.out_fs / 1000:.1f}", "unit": "kS/s"})
            widgets.append({"id": "level", "type": "metric", "label": "IQ RMS", "value": f"{iq_db:.1f}", "unit": "dBFS"})
            if diag_iq is not None:
                widgets.append(self._build_constellation(diag_iq, label="Baseband IQ"))
            if spec_sig is not None and spec_sig.size:
                half_khz = 0.5 * self.out_fs / 1000.0
                widgets.append(self._build_spectrum(
                    spec_sig, float(self.out_fs), -half_khz * 1000.0, half_khz * 1000.0,
                    label="IQ Spectrum", x_unit="kHz", x_scale=1000.0,
                    complex_in=True, y_min=-90.0, y_max=5.0,
                ))

        self._capture_diag_commit(mode, widgets)

    _SCHEMA_KEYS = (
        "id", "type", "label", "unit", "min", "max", "axes", "ref",
        "x_min", "x_max", "x_unit", "y_min", "y_max", "y_unit",
        "markers", "mono",
    )

    @classmethod
    def _pack_diag(
        cls, mode: str, title: str, active: bool, seq: int,
        widgets: List[Dict[str, object]],
    ) -> Dict[str, object]:
        schema_widgets: List[Dict[str, object]] = []
        values: Dict[str, Dict[str, object]] = {}
        for idx, w in enumerate(widgets):
            wid = str(w.get("id") or f"w{idx}")
            sw = {k: w[k] for k in cls._SCHEMA_KEYS if k in w}
            sw["id"] = wid
            vw = {k: v for k, v in w.items() if k not in cls._SCHEMA_KEYS}
            schema_widgets.append(sw)
            values[wid] = vw

        schema_core = {
            "mode": mode,
            "title": title,
            "active": active,
            "widgets": schema_widgets,
        }
        raw = json.dumps(schema_core, sort_keys=True, separators=(",", ":")).encode("utf-8")
        schema_id = f"{mode}:{int(active)}:{zlib.crc32(raw):08x}"
        schema = dict(schema_core, schema_id=schema_id)
        data = {"schema_id": schema_id, "values": values}
        return {
            "schema_id": schema_id,
            "mode": mode,
            "active": active,
            "seq": seq,
            "schema": schema,
            "data": data,
            "widgets": widgets,
        }

    def _capture_diag_commit(self, mode: str, widgets: List[Dict[str, object]]) -> None:
        title = self._MODE_TITLES.get(mode, mode)
        with self._diag_lock:
            self._diag_seq += 1
            self._diag_payload = self._pack_diag(mode, title, True, self._diag_seq, widgets)

    def diagnostics(self, mode: Optional[str] = None, bw: Optional[float] = None) -> Dict[str, object]:
        cur_mode = (mode or self.mode).upper()
        cur_bw = float(bw if bw is not None else self.bw)
        with self._diag_lock:
            payload = self._diag_payload
            seq = self._diag_seq
        recent = (time.monotonic() - self._diag_last_ts) < 1.0
        if payload is not None and recent and payload.get("mode") == cur_mode:
            return payload
        bw_str = f"{cur_bw / 1000:.2f} kHz" if cur_bw >= 1000 else f"{cur_bw:.0f} Hz"
        return self._pack_diag(
            cur_mode,
            self._MODE_TITLES.get(cur_mode, cur_mode),
            False,
            seq,
            [
                {"id": "state", "type": "badge", "label": "Decoder", "value": "IDLE", "tone": "neutral"},
                {"id": "bw", "type": "metric", "label": "Filter", "value": bw_str, "unit": ""},
                {"id": "hint", "type": "text", "label": "Status", "value": "Start audio to stream live decoder telemetry."},
            ],
        )


# ---------------------------------------------------------------------------
# spectrum
# ---------------------------------------------------------------------------


def encode_spectrum_db(db: np.ndarray) -> bytes:
    """Delta/varint encode a dB spectrum (wire format kept from the app).

    First value is a big-endian int16 in 0.1 dB units, every following value is
    the difference: one byte when it fits 7 bits, two bytes otherwise.
    """
    vals = np.clip(np.asarray(db, dtype=np.float32) * 10.0, -20000.0, 20000.0)
    vals = np.rint(vals).astype(np.int32)
    if vals.size == 0:
        return b""

    out = bytearray(struct.pack(">h", int(np.clip(vals[0], -32768, 32767))))
    if vals.size == 1:
        return bytes(out)

    deltas = np.diff(vals)
    np.clip(deltas, -16383, 16383, out=deltas)
    small = (deltas >= -64) & (deltas <= 63)

    counts = np.where(small, 1, 2)
    offsets = np.cumsum(counts) - counts
    hi = np.where(small, deltas & 0x7F, 0x80 | ((deltas >> 8) & 0x7F)).astype(np.uint8)
    lo = (deltas & 0xFF).astype(np.uint8)

    buf = np.empty(int(counts.sum()), dtype=np.uint8)
    buf[offsets] = hi
    big = ~small
    if big.any():
        buf[offsets[big] + 1] = lo[big]

    out += buf.tobytes()
    return bytes(out)


class SpectrumAnalyzer:
    """Stateless FFT for the waterfall / panadapter.

    * ``crop`` (zoom < 2): mix to the view centre, crop the middle bins.
    * ``zoom`` (zoom >= 2): mix, decimate by ``M`` with an anti-alias filter
      and transform ``width`` samples - a fraction of the cost of a giant FFT.
    """

    def __init__(self, fs: float):
        self.fs = float(fs)
        self._windows: Dict[int, np.ndarray] = {}
        self._decimators: Dict[int, Decimator] = {}

    def _mix(self, seg: np.ndarray, freq: float) -> np.ndarray:
        """``seg * exp(-2j*pi*freq*k/fs)`` without building an n-point table.

        Dragging the view changes ``freq`` on every frame, which made a cached
        table useless: each frame evaluated up to 2M complex exponentials
        (tens of ms) and parked 16 MB per entry.  The rotation factors split as
        exp(-j w (a*B + b)) = exp(-j w a B) * exp(-j w b): two tables of about
        sqrt(n) entries and two broadcast multiplies, no per-sample exp.
        """
        n = seg.size
        if abs(freq) < 1e-3:
            return seg
        block = 1 << max(1, (n.bit_length() - 1) // 2)        # ~ sqrt(n)
        rows = n // block
        w = -2.0 * np.pi * freq / self.fs
        fine = np.exp(1j * w * np.arange(block, dtype=np.float64)).astype(np.complex64)
        out = np.empty(n, dtype=np.complex64)
        if rows:
            coarse = np.exp(
                1j * w * block * np.arange(rows + 1, dtype=np.float64)
            ).astype(np.complex64)
            head = out[: rows * block].reshape(rows, block)
            np.multiply(seg[: rows * block].reshape(rows, block), fine, out=head)
            np.multiply(head, coarse[:rows, None], out=head)
            tail_phase = coarse[rows]
        else:
            tail_phase = np.complex64(1.0)
        rest = n - rows * block
        if rest:
            out[rows * block:] = seg[rows * block:] * (fine[:rest] * tail_phase)
        return out

    def _window(self, n: int) -> np.ndarray:
        w = self._windows.get(n)
        if w is None:
            if len(self._windows) > 12:
                self._windows.clear()
            w = signal.windows.hann(n, sym=False).astype(np.float32)
            self._windows[n] = w
        return w

    def _decimator(self, m: int) -> Decimator:
        d = self._decimators.get(m)
        if d is None:
            if len(self._decimators) > 8:
                self._decimators.clear()
            d = Decimator(self.fs, m, passband=0.40 * self.fs / m)
            self._decimators[m] = d
        return d

    @staticmethod
    def input_size(width: int, zoom: float, max_size: int = 1 << 19) -> int:
        """Number of IQ samples needed for one frame."""
        width = max(8, int(width))
        zoom = max(1.0, float(zoom))
        if zoom < 2.0:
            return int(min(max(width, width * zoom), max_size))
        m = max(2, int(round(zoom)))
        n = min(m * width, max_size)
        m = max(2, n // width)
        return m * width

    def compute(
        self, segment: np.ndarray, width: int, zoom: float, f_offset: float
    ) -> Tuple[np.ndarray, float]:
        """Return ``(dB spectrum with width bins, actual span in Hz)``.

        The zoomed path only decimates *half* way to the display rate and
        transforms twice as many bins, then keeps the middle ``width`` bins.
        Decimating all the way would put the anti-alias filter's passband edge
        at 0.4 * span, i.e. the outer 20 % of the viewport would sit in the
        filter transition band and look cut off.
        """
        width = max(8, int(width))
        zoom = max(1.0, float(zoom))
        n = int(segment.size)
        if n < 8:
            return np.full(width, -200.0, dtype=np.float32), self.fs

        if zoom < 2.0:
            n_in = int(min(max(width, width * zoom), n))
            dec = 1
        else:
            m = max(2, int(round(zoom)))
            n_in = min(m * width, n)
            # decimate to twice the bin spacing: passband 0.8*span >> viewport
            dec = int(round(m / 2))
            dec = max(1, min(dec, max(1, n_in // (2 * width))))

        n_fft = n_in // dec
        if n_fft < width:                      # not enough samples: no decimation
            dec = max(1, n_in // width)
            n_fft = max(width, n_in // dec)
        n_in = dec * n_fft

        mix = self._mix(segment[-n_in:], f_offset)
        if dec > 1:
            y = self._decimator(dec).process(mix, stateful=False)
            if y.size < n_fft:
                y = np.concatenate((y, np.zeros(n_fft - y.size, np.complex64)))
            elif y.size > n_fft:
                y = y[:n_fft]
        else:
            y = mix
        window = self._window(n_fft)
        spec = np.abs(fft_1d(y * window))
        win_sum = float(window.sum())
        span = self.fs * width / n_in

        spec = np.fft.fftshift(spec)
        start = (spec.size - width) // 2
        spec = spec[max(0, start):max(0, start) + width]
        if spec.size != width:
            spec = np.pad(spec, (0, max(0, width - spec.size)))[:width]
        db = 20.0 * np.log10(spec * (2.0 / max(win_sum, 1.0)) + 1e-12)
        return db.astype(np.float32), float(span)


# ---------------------------------------------------------------------------
# SLIP framing (bytes.replace runs at C speed, two passes)
# ---------------------------------------------------------------------------

_ESC_7D = b"\x7d\x5d"
_ESC_7E = b"\x7d\x5e"


def slip_frame(payload: bytes) -> bytes:
    return payload.replace(b"\x7d", _ESC_7D).replace(b"\x7e", _ESC_7E) + b"\x7e"
