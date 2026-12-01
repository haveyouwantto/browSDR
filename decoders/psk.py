"""Generic BPSK / PSK physical-layer demodulator primitives (RDS, PSK31, etc.)."""

from __future__ import annotations

from collections import deque
from typing import Optional, Tuple

import numpy as np
from scipy import signal

from .common import Decimator, LinearResampler, Nco, lowpass, steep_lowpass


def rrc_taps(sps: int = 8, alpha: float = 1.0, num_taps: int = 25) -> np.ndarray:
    """Root-raised-cosine matched filter taps at ``sps`` samples per symbol."""
    half = num_taps // 2
    t = np.arange(-half, half + 1, dtype=np.float64) / float(sps)
    h = np.zeros_like(t)
    for i, ti in enumerate(t):
        if abs(ti) < 1e-12:
            h[i] = 1.0 - alpha + (4.0 * alpha / np.pi)
        elif alpha > 0.0 and abs(abs(4.0 * alpha * ti) - 1.0) < 1e-9:
            h[i] = (alpha / np.sqrt(2.0)) * (
                (1.0 + 2.0 / np.pi) * np.sin(np.pi / (4.0 * alpha))
                + (1.0 - 2.0 / np.pi) * np.cos(np.pi / (4.0 * alpha))
            )
        else:
            num = np.sin(np.pi * ti * (1.0 - alpha)) + 4.0 * alpha * ti * np.cos(
                np.pi * ti * (1.0 + alpha)
            )
            den = np.pi * ti * (1.0 - (4.0 * alpha * ti) ** 2)
            h[i] = num / den
    h /= np.sum(h)
    return h.astype(np.float32)


def normalize_constellation(points: np.ndarray) -> np.ndarray:
    """Normalize complex constellation symbols to unit RMS for display."""
    if points.size == 0:
        return np.zeros(0, dtype=np.complex64)
    pts = np.asarray(points, dtype=np.complex64)
    rms = float(np.sqrt(np.mean(pts.real * pts.real + pts.imag * pts.imag)))
    if rms > 1e-6:
        pts = (pts / np.float32(rms)).astype(np.complex64, copy=False)
    return pts


def _costas_gains(loop_bw: float, damping: float = 0.707) -> Tuple[float, float]:
    """2nd-order digital Costas PI gains from normalized noise bandwidth ``Bn * T``."""
    theta = float(loop_bw) / (damping + 1.0 / (4.0 * damping))
    den = 1.0 + 2.0 * damping * theta + theta * theta
    kp = (4.0 * damping * theta) / den
    ki = (4.0 * theta * theta) / den
    return float(kp), float(ki)


class BpskDemodulator:
    """Reusable coherent BPSK demodulator (downconversion, matched filter, Gardner TED, Costas PLL).

    Processes real or complex input blocks at ``in_rate`` and emits recovered
    phase-aligned complex BPSK symbols at ``symbol_rate`` (e.g. ``2375.0`` Hz
    chips for RDS or ``31.25`` Hz symbols for PSK31).
    """

    def __init__(
        self,
        in_rate: float,
        symbol_rate: float,
        *,
        carrier_hz: float = 0.0,
        passband_hz: Optional[float] = None,
        stopband_hz: Optional[float] = None,
        sps: int = 8,
        rrc_alpha: Optional[float] = 1.0,
        rrc_span_syms: int = 3,
        matched_taps: Optional[np.ndarray] = None,
        costas_bw: float = 0.016,
        max_freq_offset_hz: float = 25.0,
        coarse_afc: Optional[bool] = None,
        ted_kp: float = 0.025,
        ted_ki: float = 0.0005,
        omega_tol: float = 0.015,
        constellation_len: int = 128,
    ) -> None:
        self.in_rate = float(in_rate)
        self.symbol_rate = float(symbol_rate)
        self.carrier_hz = float(carrier_hz)
        self.sps = max(4, int(sps))
        self.work_rate = float(self.sps) * self.symbol_rate

        pb = float(passband_hz if passband_hz is not None else 1.05 * self.symbol_rate)
        sb = float(stopband_hz if stopband_hz is not None else 1.6 * pb)

        self.nco: Optional[Nco] = (
            Nco(self.in_rate, self.carrier_hz) if abs(self.carrier_hz) > 1e-6 else None
        )

        # Stage 1: integer decimation down to >= max(3.5 * stopband, 3.0 * work_rate)
        r1_target = max(3.5 * sb, 3.0 * self.work_rate)
        self.d1 = max(1, int(self.in_rate // r1_target))
        self.r1 = self.in_rate / self.d1
        self._decim1: Optional[Decimator] = None
        self._lpf1: Optional[np.ndarray] = None
        if self.d1 > 12:
            self._decim1 = Decimator(self.in_rate, self.d1, passband=max(pb, min(0.35 * self.r1, sb)))
        elif self.d1 > 1:
            cutoff1 = min(0.35 * self.r1, max(2.5 * pb, sb * 1.5))
            self._lpf1 = lowpass(self.in_rate, cutoff1, order=4, atten=55.0)

        # Stage 2: steep channel filter rejecting adjacent subcarriers/signals -> work_rate
        sb2 = min(sb, 0.45 * self.r1)
        pb2 = min(pb, 0.90 * sb2)
        self.lpf2 = steep_lowpass(self.r1, pb2, sb2, atten=60.0)
        self.resampler = LinearResampler(self.r1, self.work_rate)

        # Optional chip/symbol matched filter at work_rate
        if matched_taps is not None:
            taps = np.asarray(matched_taps, dtype=np.float32)
            taps_sum = float(np.sum(taps))
            self._mf_taps: Optional[np.ndarray] = taps / taps_sum if abs(taps_sum) > 1e-12 else taps
        elif rrc_alpha is not None:
            num_taps = max(5, int(rrc_span_syms) * self.sps + 1)
            if num_taps % 2 == 0:
                num_taps += 1
            self._mf_taps = rrc_taps(sps=self.sps, alpha=float(rrc_alpha), num_taps=num_taps)
        else:
            self._mf_taps = None

        self._zi1: Optional[np.ndarray] = None
        self._zi2: Optional[np.ndarray] = None
        self._zi_mf: Optional[np.ndarray] = None
        self._d1_phase: int = 0

        # RMS AGC + Gardner TED (2 samples/symbol)
        self._nom_omega = 0.5 * float(self.sps)
        self._omega_min = self._nom_omega * (1.0 - float(omega_tol))
        self._omega_max = self._nom_omega * (1.0 + float(omega_tol))
        self._ted_kp = float(ted_kp)
        self._ted_ki = float(ted_ki)

        self._rms: float = 0.0
        self._buf = np.zeros(0, dtype=np.complex64)
        self._mu: float = 0.0
        self._omega_sym: float = self._nom_omega
        self._mid_flag: bool = False
        self._s_mid: complex = 0j
        self._s_prev: complex = 0j

        # 2nd-order Costas BPSK carrier loop at symbol_rate
        self._costas_kp, self._costas_ki = _costas_gains(costas_bw)
        self._max_freq_hz = float(abs(max_freq_offset_hz))
        self._max_df = float(2.0 * np.pi * self._max_freq_hz / self.symbol_rate)
        self._phi: float = 0.0
        self._freq: float = 0.0
        self._i_pow: float = 0.0
        self._q_pow: float = 0.0

        # Squaring FFT coarse AFC when max_freq_offset_hz exceeds Costas pull-in
        self._use_coarse_afc: bool = (
            bool(coarse_afc)
            if coarse_afc is not None
            else (self._max_freq_hz > 0.025 * self.symbol_rate)
        )
        self._afc_buf = np.zeros(0, dtype=np.complex64)
        self._afc_cooldown: int = 0

        self._const_ring: Optional[deque] = (
            deque(maxlen=int(constellation_len)) if constellation_len > 0 else None
        )

    def reset(self) -> None:
        if self.nco is not None:
            self.nco.reset()
        if self._decim1 is not None:
            self._decim1.reset()
        self.resampler.reset()
        self._zi1 = None
        self._zi2 = None
        self._zi_mf = None
        self._d1_phase = 0

        self._rms = 0.0
        self._buf = np.zeros(0, dtype=np.complex64)
        self._mu = 0.0
        self._omega_sym = self._nom_omega
        self._mid_flag = False
        self._s_mid = 0j
        self._s_prev = 0j

        self._phi = 0.0
        self._freq = 0.0
        self._i_pow = 0.0
        self._q_pow = 0.0
        self._afc_buf = np.zeros(0, dtype=np.complex64)
        self._afc_cooldown = 0
        if self._const_ring is not None:
            self._const_ring.clear()

    def set_carrier_hz(self, carrier_hz: float) -> None:
        """Retune the front-end NCO frequency without tearing down filter layout."""
        self.carrier_hz = float(carrier_hz)
        if abs(self.carrier_hz) > 1e-6:
            if self.nco is None:
                self.nco = Nco(self.in_rate, self.carrier_hz)
            else:
                self.nco.freq = self.carrier_hz
        elif self.nco is not None:
            self.nco.freq = 0.0

    def _try_coarse_afc(self, x: np.ndarray) -> None:
        if self._i_pow > 2.2 * max(self._q_pow, 1e-9):
            if self._afc_buf.size:
                self._afc_buf = np.zeros(0, dtype=np.complex64)
            return
        if self._afc_cooldown > 0:
            self._afc_cooldown -= int(x.size)
            return
        self._afc_buf = np.concatenate((self._afc_buf, x))[-256:]
        if self._afc_buf.size < 128:
            return
        sq = (self._afc_buf.astype(np.complex128)) ** 2
        win = np.hanning(sq.size)
        nfft = 1024
        spec = np.abs(np.fft.fftshift(np.fft.fft(sq * win, nfft)))
        freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / self.work_rate))
        mask = np.abs(freqs) <= 2.0 * self._max_freq_hz
        if mask.any():
            band = spec[mask]
            f_band = freqs[mask]
            med = float(np.median(band)) + 1e-30
            idx = int(np.argmax(band))
            if band[idx] >= 5.0 * med:
                est_hz = 0.5 * float(f_band[idx])
                self._freq = float(
                    min(self._max_df, max(-self._max_df, 2.0 * np.pi * est_hz / self.symbol_rate))
                )
        self._afc_buf = np.zeros(0, dtype=np.complex64)
        self._afc_cooldown = 16 * self.sps

    def process(self, samples: np.ndarray) -> np.ndarray:
        """Demodulate one input block and return recovered complex BPSK symbols."""
        if samples.size == 0:
            return np.zeros(0, dtype=np.complex64)

        z = self.nco.process(samples) if self.nco is not None else samples
        if not np.iscomplexobj(z):
            z = z.astype(np.complex64)

        if self._decim1 is not None:
            z1 = self._decim1.process(z)
        elif self._lpf1 is not None:
            if self._zi1 is None:
                self._zi1 = np.zeros((self._lpf1.shape[0], 2), dtype=np.complex64)
            z1, self._zi1 = signal.sosfilt(self._lpf1, z, zi=self._zi1)
            n_in = z1.size
            z1 = z1[self._d1_phase::self.d1]
            self._d1_phase = (self._d1_phase - n_in) % self.d1
        else:
            z1 = z
        if z1.size == 0:
            return np.zeros(0, dtype=np.complex64)

        if self._zi2 is None:
            self._zi2 = np.zeros((self.lpf2.shape[0], 2), dtype=np.complex64)
        z2, self._zi2 = signal.sosfilt(self.lpf2, z1, zi=self._zi2)
        zw = self.resampler.process(z2)
        if zw.size == 0:
            return np.zeros(0, dtype=np.complex64)

        if self._mf_taps is not None:
            if self._zi_mf is None:
                self._zi_mf = np.zeros(len(self._mf_taps) - 1, dtype=np.complex64)
            zm, self._zi_mf = signal.lfilter(self._mf_taps, [1.0], zw, zi=self._zi_mf)
        else:
            zm = zw

        blk_rms = float(np.sqrt(np.mean(zm.real * zm.real + zm.imag * zm.imag) + 1e-12))
        if self._rms <= 0.0:
            self._rms = blk_rms
        else:
            self._rms = 0.85 * self._rms + 0.15 * blk_rms
        x = (zm / np.float32(max(self._rms, 1e-6))).astype(np.complex64, copy=False)
        if self._use_coarse_afc:
            self._try_coarse_afc(x)

        buf = np.concatenate((self._buf, x)) if self._buf.size else x
        n_buf = int(buf.size)
        if n_buf < 4:
            self._buf = buf
            return np.zeros(0, dtype=np.complex64)

        mu = self._mu
        omega = self._omega_sym
        mid_flag = self._mid_flag
        s_mid = self._s_mid
        s_prev = self._s_prev
        omega_min = self._omega_min
        omega_max = self._omega_max
        ted_kp = self._ted_kp
        ted_ki = self._ted_ki

        phi = self._phi
        freq = self._freq
        kp = self._costas_kp
        ki = self._costas_ki
        max_df = self._max_df
        i_pow = self._i_pow
        q_pow = self._q_pow
        two_pi = 2.0 * np.pi

        syms = []
        while mu < n_buf - 2:
            i = int(mu)
            f = mu - i
            s = complex(buf[i]) * (1.0 - f) + complex(buf[i + 1]) * f
            if mid_flag:
                s_mid = s
                mid_flag = False
            else:
                ted = float(np.real((s - s_prev) * np.conj(s_mid)))
                if ted > 2.0:
                    ted = 2.0
                elif ted < -2.0:
                    ted = -2.0
                omega = min(omega_max, max(omega_min, omega - ted_ki * ted))
                mu -= ted_kp * ted
                s_prev = s
                mid_flag = True

                # 2nd-order Costas BPSK phase + frequency correction
                z_rot = s * np.exp(-1j * phi)
                zr = z_rot.real
                zi = z_rot.imag
                err = (zr * zi) / (zr * zr + zi * zi + 0.05)
                phi = (phi + freq + kp * err) % two_pi
                freq = min(max_df, max(-max_df, freq + ki * err))
                i_pow = 0.98 * i_pow + 0.02 * (zr * zr)
                q_pow = 0.98 * q_pow + 0.02 * (zi * zi)
                syms.append(z_rot)
            mu += omega

        consume = max(0, min(n_buf - 2, int(mu)))
        self._buf = buf[consume:].copy()
        self._mu = mu - consume
        self._omega_sym = omega
        self._mid_flag = mid_flag
        self._s_mid = s_mid
        self._s_prev = s_prev
        self._phi = float(phi)
        self._freq = float(freq)
        self._i_pow = float(i_pow)
        self._q_pow = float(q_pow)

        if not syms:
            return np.zeros(0, dtype=np.complex64)
        out = np.asarray(syms, dtype=np.complex64)
        if self._const_ring is not None:
            self._const_ring.extend(out)
        return out

    def snr_db(self) -> Optional[float]:
        """Estimated baseband BPSK SNR in dB from Costas I/Q power ratio."""
        if self._i_pow <= 0.0 and self._q_pow <= 0.0:
            return None
        q = max(self._q_pow, 1e-6)
        sig = max(self._i_pow - self._q_pow, 1e-6)
        return float(np.clip(10.0 * np.log10(sig / q), -5.0, 35.0))

    def freq_offset_hz(self) -> float:
        """Residual carrier frequency offset tracked by the Costas loop (Hz)."""
        return float(self._freq * self.symbol_rate / (2.0 * np.pi))

    def constellation_points(self) -> np.ndarray:
        """Recent unit-RMS normalized BPSK constellation symbols."""
        if self._const_ring is None or not self._const_ring:
            return np.zeros(0, dtype=np.complex64)
        return normalize_constellation(np.asarray(self._const_ring, dtype=np.complex64))
