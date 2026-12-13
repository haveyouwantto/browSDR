"""Fast decimating FIR channel extractor shared by the data decoders."""
from __future__ import annotations

import numpy as np
from numba import njit
from scipy.fft import fft


@njit(cache=True, fastmath=True, nogil=True)
def _decimate(re, im, tr, ti, step, out):
    m = tr.size
    for k in range(out.size):
        at = k * step
        a = np.float32(0.0)
        b = np.float32(0.0)
        r = re[at:at + m]
        i = im[at:at + m]
        for j in range(m):
            a += r[j] * tr[j] - i[j] * ti[j]
            b += r[j] * ti[j] + i[j] * tr[j]
        out[k] = a + 1j * b


class Capture:
    """Split a capture into real/imag once, then extract any number of channels."""

    def __init__(self, iq: np.ndarray):
        self.size = iq.size
        self.re = np.ascontiguousarray(iq.real, np.float32)
        self.im = np.ascontiguousarray(iq.imag, np.float32)

    def channel(self, taps: np.ndarray, fs: float, offset: float, decim: int) -> np.ndarray:
        """Band-pass at ``offset`` Hz with low-pass ``taps``, decimate, shift to DC."""
        m = taps.size
        # reversed taps: the kernel computes a dot product, not a convolution
        h = (taps * np.exp(2j * np.pi * offset / fs * np.arange(m)))[::-1]
        out = np.empty(max(0, (self.size - m) // decim + 1), np.complex64)
        _decimate(self.re, self.im, np.ascontiguousarray(h.real, np.float32),
                  np.ascontiguousarray(h.imag, np.float32), decim, out)
        n = np.arange(out.size, dtype=np.float64)
        phase = np.mod((n * decim + m - 1) * (offset / fs), 1.0)
        out *= np.exp(-2j * np.pi * phase).astype(np.complex64)
        return out


def band_power(iq: np.ndarray, fs: float, offsets: list, half_bw: float,
               block_seconds: float = 20e-6):
    """Coarse power-versus-time in several bands from one spectrogram.

    Returns ``(block_samples, [power per block for each offset])``.
    """
    nfft, block = 256, int(fs * block_seconds)
    per = min(4, block // nfft)          # a few FFTs per block is plenty
    n = iq.size // block
    if n < 8 or per < 1:
        return block, []
    frames = iq[:n * block].reshape(n, block)[:, :per * nfft].reshape(n, per, nfft)
    spec = fft(frames, axis=2)
    psd = (spec.real ** 2 + spec.imag ** 2).mean(1)
    freqs = np.fft.fftfreq(nfft, 1 / fs)
    return block, [psd[:, np.abs(freqs - f) <= half_bw].mean(1) for f in offsets]


def runs(hot: np.ndarray) -> np.ndarray:
    """``(start, stop)`` block indices of every run of True."""
    return np.flatnonzero(np.diff(np.concatenate(([0], hot.view(np.int8), [0])))).reshape(-1, 2)
