"""Double-sideband suppressed-carrier (DSB-SC) synchronous decoder."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

from .base import BaseDecoder, DecoderContext
from .common import AudioAgc, DcBlocker, LinearResampler, lowpass


class DSBDecoder(BaseDecoder):
    modes = ("DSB",)
    titles = {"DSB": "DSB · Suppressed Carrier"}

    DSB_BW = 12.0
    DSB_KF = 0.35
    DSB_SEARCH_HZ = 300.0
    SAM_PREFER_HZ = 60.0

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        cutoff = min(0.5 * ctx.bw, 6000.0)
        self.audio_lpf = lowpass(ctx.ch_rate, cutoff, order=4)
        self.audio_agc = AudioAgc(target=0.5, attack=0.6, release=0.995)
        self.dcblock = DcBlocker(ctx.ch_rate, 20.0)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)

        self._dsb_phase = 0.0
        self._dsb_omega = 0.0
        self._dsb_theta2 = 0.0
        self._dsb_locked = False
        self._dsb_acq = np.zeros(0, dtype=np.complex64)
        self._dsb_zi: Optional[np.ndarray] = None
        self._dsb_weak = 0
        self._dsb_settle = 0
        self._dsb_last_ratio = 0.0
        self._acq_win: Optional[np.ndarray] = None

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        pb = 0.5 * bw
        sb = min(pb + max(0.12 * bw, 250.0), 0.45 * ch_rate)
        pb = min(pb, 0.9 * sb)
        return (pb, sb)

    @property
    def locked(self) -> bool:
        return self._dsb_locked

    @property
    def carrier_offset_hz(self) -> float:
        return float(self._dsb_omega * self.ch_rate / (2.0 * np.pi))

    def _dsb_acquire(self) -> Optional[float]:
        buf = self._dsb_acq.astype(np.complex128)
        if buf.size < 4096:
            return None
        nfft = 1 << 14
        sq = buf * buf
        if self._acq_win is None or self._acq_win.size != sq.size:
            self._acq_win = np.hanning(sq.size).astype(np.float64)
        spec = np.abs(np.fft.fftshift(np.fft.fft(sq * self._acq_win, nfft)))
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

    def _dsb(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[np.ndarray]]:
        n = y.size
        if n < 8:
            return y.real.astype(np.float32), y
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
            self._dsb_phase = float((self._dsb_phase + self._dsb_omega * n) % (2.0 * np.pi))
            self._dsb_last_ratio = 0.0
            return audio.astype(np.float32), (y if capture_diag else None)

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
            z_out = z * np.exp(-1j * theta)
            audio = z_out.real
        else:
            self._dsb_weak += 1
            if self._dsb_weak > 250:
                self._dsb_locked = False
                self._dsb_acq = np.zeros(0, dtype=np.complex64)
                self._dsb_weak = 0
            z_out = z * np.exp(-1j * (0.5 * self._dsb_theta2))
            audio = z_out.real

        self._dsb_phase = float((self._dsb_phase + self._dsb_omega * n) % (2.0 * np.pi))
        diag_iq = z_out.astype(np.complex64) if capture_diag else None
        return audio.astype(np.float32), diag_iq

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        if self.channel_lpf is not None:
            y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
        audio, diag_iq = self._dsb(y, capture_diag=capture_diag)
        audio = self.dcblock.process(audio)
        audio = self._audio_chain(audio)

        if not capture_diag:
            return audio, None

        locked = bool(self._dsb_locked)
        freq_hz = self.carrier_offset_hz
        ratio = float(np.clip(self._dsb_last_ratio, 0.0, 1.0))
        widgets: List[Dict[str, object]] = [
            {
                "id": "lock",
                "type": "badge",
                "label": "Carrier",
                "value": "LOCKED" if (locked and ratio > 0.15) else ("FLYWHEEL" if locked else "ACQUIRING"),
                "tone": "ok" if (locked and ratio > 0.15) else "warn",
            },
            {
                "id": "offset",
                "type": "metric",
                "label": "Offset",
                "value": f"{freq_hz:+.1f}" if locked else "--",
                "unit": "Hz",
            },
            {
                "id": "agc",
                "type": "metric",
                "label": "AGC",
                "value": f"{self._agc_db():+.1f}",
                "unit": "dB",
            },
            {
                "id": "coherence",
                "type": "meter",
                "label": "Squaring lock",
                "value": round(ratio, 3),
                "min": 0.0,
                "max": 1.0,
                "display": f"{ratio * 100:.0f}%",
                "tone": "ok" if ratio > 0.2 else "warn",
            },
            self.build_constellation(diag_iq if diag_iq is not None else y, label="Baseband IQ"),
        ]
        return audio, widgets
