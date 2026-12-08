"""Synchronous AM (SAM / SAM-U / SAM-L / SAM-B) carrier-tracking decoder."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

from .base import BaseDecoder, DecoderContext
from .common import AudioAgc, DcBlocker, LinearResampler, Nco, lowpass, steep_lowpass


class SAMDecoder(BaseDecoder):
    modes = ("SAM", "SAM-U", "SAM-L", "SAM-B")
    titles = {
        "SAM": "SAM · Synchronous AM",
        "SAM-U": "SAM-U · Upper Sync AM",
        "SAM-L": "SAM-L · Lower Sync AM",
        "SAM-B": "SAM-B · Binaural Sync AM",
    }

    SAM_BW = 8.0
    SAM_KF = 0.4
    SAM_SEARCH_HZ = 300.0
    SAM_PREFER_HZ = 60.0

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        onesided = ctx.mode in ("SAM-U", "SAM-L")
        binaural = ctx.mode == "SAM-B"
        cutoff = min(ctx.bw if onesided else 0.5 * ctx.bw, 6000.0 if onesided else 5000.0)
        self.audio_lpf = lowpass(ctx.ch_rate, cutoff, order=4)
        self.audio_agc = AudioAgc(target=0.5, attack=0.5, release=0.998)
        self.dcblock = DcBlocker(ctx.ch_rate, 20.0)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)

        self._sam_phase = 0.0
        self._sam_omega = 0.0
        self._sam_locked = False
        self._sam_locked_out = False
        self._sam_acq = np.zeros(0, dtype=np.complex64)
        self._sam_zi: Optional[np.ndarray] = None
        self._sam_ratio = 0.0
        self._sam_weak = 0
        self._sam_settle = 0
        self._sam_snr_db: Optional[float] = None
        self._acq_win: Optional[np.ndarray] = None

        self.sam_ref_lpf: Optional[np.ndarray] = None
        self._zi_sam_ref: Optional[np.ndarray] = None
        self.dcblock_r: Optional[DcBlocker] = None
        self.resampler_r: Optional[LinearResampler] = None
        self._audio_phase_r: int = 0
        self._zi_lpf_l: Optional[np.ndarray] = None
        self._zi_lpf_r: Optional[np.ndarray] = None
        self._zi_audio_r: Optional[np.ndarray] = None
        self.sb_lpf: Optional[np.ndarray] = None

        if onesided:
            shift = 0.5 * ctx.bw if ctx.mode == "SAM-U" else -0.5 * ctx.bw
            self.ssb_nco_down = Nco(ctx.ch_rate, shift)
            self.ssb_nco_up = Nco(ctx.ch_rate, -shift)
            ref_margin = 400.0
            ref_shift = 0.5 * (ctx.bw - ref_margin) if ctx.mode == "SAM-U" else -0.5 * (ctx.bw - ref_margin)
            ref_pb = 0.5 * (ctx.bw + ref_margin)
            ref_sb = min(ref_pb + max(0.12 * ctx.bw, 250.0), 0.45 * ctx.ch_rate)
            ref_pb = min(ref_pb, 0.9 * ref_sb)
            self.sam_ref_nco_down = Nco(ctx.ch_rate, ref_shift)
            self.sam_ref_nco_up = Nco(ctx.ch_rate, -ref_shift)
            self.sam_ref_lpf = steep_lowpass(ctx.ch_rate, ref_pb, ref_sb, atten=70.0)
        elif binaural:
            self.dcblock_r = DcBlocker(ctx.ch_rate, 20.0)
            self.resampler_r = LinearResampler(ctx.audio_rate, ctx.audio_fs)
            sb_shift = 0.25 * ctx.bw
            self.usb_nco_down = Nco(ctx.ch_rate, sb_shift)
            self.usb_nco_up = Nco(ctx.ch_rate, -sb_shift)
            self.lsb_nco_down = Nco(ctx.ch_rate, -sb_shift)
            self.lsb_nco_up = Nco(ctx.ch_rate, sb_shift)
            sb_pb = 0.24 * ctx.bw
            sb_sb = min(0.25 * ctx.bw + max(0.03 * ctx.bw, 75.0), 0.45 * ctx.ch_rate)
            sb_pb = min(sb_pb, 0.9 * sb_sb)
            self.sb_lpf = steep_lowpass(ctx.ch_rate, sb_pb, sb_sb, atten=70.0)

    def reset(self) -> None:
        super().reset()
        self._sam_phase = 0.0
        self._sam_omega = 0.0
        self._sam_locked = False
        self._sam_locked_out = False
        self._sam_acq = np.zeros(0, dtype=np.complex64)
        self._sam_zi = None
        self._sam_ratio = 0.0
        self._sam_weak = 0
        self._sam_settle = 0
        self._sam_snr_db = None
        self._zi_sam_ref = None
        self._zi_lpf_l = None
        self._zi_lpf_r = None
        self._zi_audio_r = None
        self._audio_phase_r = 0
        self.dcblock.reset()
        if self.dcblock_r is not None:
            self.dcblock_r.reset()
        if self.resampler_r is not None:
            self.resampler_r.reset()
        for attr in (
            "ssb_nco_down", "ssb_nco_up", "sam_ref_nco_down", "sam_ref_nco_up",
            "usb_nco_down", "usb_nco_up", "lsb_nco_down", "lsb_nco_up",
        ):
            nco = getattr(self, attr, None)
            if nco is not None:
                nco.reset()

    @classmethod
    def passband_for(cls, mode: str, bw: float, ch_rate: float) -> float:
        onesided = mode in ("SAM-U", "SAM-L")
        return min(bw if onesided else 0.5 * bw, 0.42 * ch_rate)

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        if mode in ("SAM-U", "SAM-L"):
            pb = 0.48 * bw
            sb = 0.50 * bw + max(0.06 * bw, 150.0)
        else:
            pb = 0.5 * bw
            sb = pb + max(0.12 * bw, 250.0)
        sb = min(sb, 0.45 * ch_rate)
        pb = min(pb, 0.9 * sb)
        return (pb, sb)

    @property
    def locked(self) -> bool:
        return self._sam_locked

    @property
    def ratio(self) -> float:
        return self._sam_ratio

    @property
    def carrier_offset_hz(self) -> float:
        return float(self._sam_omega * self.ch_rate / (2.0 * np.pi))

    def _sam_acquire(self) -> Optional[float]:
        buf = self._sam_acq
        if buf.size < 4096:
            return None
        nfft = 1 << 14
        if self._acq_win is None or self._acq_win.size != buf.size:
            self._acq_win = np.hanning(buf.size).astype(np.float32)
        spec = np.abs(np.fft.fftshift(np.fft.fft(buf * self._acq_win, nfft)))
        freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / self.ch_rate))
        mask = np.abs(freqs) <= self.SAM_SEARCH_HZ
        if not mask.any():
            return None
        band, f = spec[mask], freqs[mask]
        med = float(np.median(band)) + 1e-20
        i = int(np.argmax(band))
        if band[i] < 8.0 * med:
            return None
        near = np.abs(f) <= self.SAM_PREFER_HZ
        if near.any():
            j = int(np.argmax(band[near]))
            if band[near][j] >= 0.5 * band[i]:
                i = int(np.where(near)[0][j])
        return float(f[i])

    def _sync_am_iq(
        self,
        y: np.ndarray,
        y_track: Optional[np.ndarray] = None,
        capture_diag: bool = False,
    ) -> Tuple[Optional[np.ndarray], bool]:
        ref_in = y_track if y_track is not None else y
        n = y.size
        if n < 8:
            return None, False
        fs = self.ch_rate
        level = float(np.mean(np.abs(ref_in))) + 1e-12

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
            self._sam_phase = float((self._sam_phase + self._sam_omega * n) % (2.0 * np.pi))
            self._sam_locked_out = False
            self._sam_snr_db = None
            return None, False

        idx = np.arange(n, dtype=np.float64)
        a = 1.0 - np.exp(-2.0 * np.pi * self.SAM_BW / fs)
        if self._sam_zi is None:
            self._sam_zi = np.zeros(1, dtype=np.complex64)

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
                if ratio > 0.15:
                    self._sam_omega += self.SAM_KF * rate
            tau = (1.0 - a) / a
            theta = float(np.angle(mc)) + rate * (idx - 0.5 * (n - 1) + tau)
            self._sam_weak = 0
            z = (y * np.exp(-1j * (ph + theta))).astype(np.complex64)
            locked_out = True
            if capture_diag:
                c_ang = float(np.angle(mc))
                ref_rot = ref * np.exp(-1j * c_ang)
                q_var = float(np.var(ref_rot.imag)) + 1e-12
                c_pow = float(abs(mc) ** 2)
                self._sam_snr_db = float(
                    np.clip(10.0 * np.log10(max(c_pow, 1e-12) / q_var), -10.0, 60.0)
                )
        else:
            self._sam_weak += 1
            if self._sam_weak > 250:
                self._sam_locked = False
                self._sam_acq = np.zeros(0, dtype=np.complex64)
                self._sam_weak = 0

        self._sam_phase = float((self._sam_phase + self._sam_omega * n) % (2.0 * np.pi))
        self._sam_locked_out = locked_out
        if not locked_out:
            self._sam_snr_db = None
        return z, locked_out

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        if self.mode == "SAM":
            self.stereo = False
            if self.channel_lpf is not None:
                y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
            z, locked = self._sync_am_iq(y, capture_diag=capture_diag)
            audio = z.real if locked else np.abs(y).astype(np.float32)
            audio = self.dcblock.process(audio)
            audio = self._audio_chain(audio)
            diag_iq = z if locked else y
        elif self.mode == "SAM-B":
            if self.channel_lpf is not None:
                y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
            z, locked = self._sync_am_iq(y, capture_diag=capture_diag)
            if locked and z is not None:
                down_l = self.lsb_nco_down.process(z)
                filt_l = self._sos(self.sb_lpf, down_l, "_zi_lpf_l", complex_zi=True)
                lsb = 2.0 * self.lsb_nco_up.process(filt_l).real

                down_r = self.usb_nco_down.process(z)
                filt_r = self._sos(self.sb_lpf, down_r, "_zi_lpf_r", complex_zi=True)
                usb = 2.0 * self.usb_nco_up.process(filt_r).real

                lsb = self.dcblock.process(lsb)
                usb = self.dcblock_r.process(usb)
                if self.audio_lpf is not None and lsb.size:
                    lsb = self._sos(self.audio_lpf, lsb, "_zi_audio")
                    usb = self._sos(self.audio_lpf, usb, "_zi_audio_r")
                if lsb.size and self.audio_decim > 1:
                    lsb = self._decim_keep_phase(lsb, self.audio_decim, "_audio_phase")
                    usb = self._decim_keep_phase(usb, self.audio_decim, "_audio_phase_r")
                if self.resampler is not None and lsb.size:
                    lsb = self.resampler.process(lsb)
                    usb = self.resampler_r.process(usb)
                if self.stereo_enabled:
                    self.stereo = True
                    k = min(lsb.size, usb.size)
                    if k == 0:
                        audio = np.zeros((0, 2), dtype=np.float32)
                    else:
                        audio = np.empty((k, 2), dtype=np.float32)
                        audio[:, 0] = lsb[:k]
                        audio[:, 1] = usb[:k]
                else:
                    self.stereo = False
                    audio = (0.5 * (lsb + usb)).astype(np.float32, copy=False)
                if self.audio_agc is not None and audio.size:
                    audio = self.audio_agc.process(audio)
            else:
                self.stereo = False
                env = self.dcblock.process(np.abs(y).astype(np.float32))
                mono = self._audio_chain(env)
                if self.stereo_enabled and mono.size:
                    audio = np.repeat(mono[:, None], 2, axis=1)
                else:
                    audio = mono
            diag_iq = z if locked else y
        else:
            self.stereo = False
            y_track = y
            if self.sam_ref_lpf is not None:
                down_ref = self.sam_ref_nco_down.process(y)
                filt_ref = self._sos(
                    self.sam_ref_lpf, down_ref, "_zi_sam_ref", complex_zi=True
                )
                y_track = self.sam_ref_nco_up.process(filt_ref)
            z, locked = self._sync_am_iq(y, y_track=y_track, capture_diag=capture_diag)
            if locked:
                down = self.ssb_nco_down.process(z)
                chan = self.channel_lpf if self.channel_lpf is not None else self.audio_lpf
                filtered = self._sos(chan, down, "_zi_lpf", complex_zi=True)
                audio = 2.0 * self.ssb_nco_up.process(filtered).real
            else:
                audio = np.abs(y_track).astype(np.float32)
            audio = self.dcblock.process(audio)
            audio = self._audio_chain(audio, apply_lpf=False)
            diag_iq = z if locked else y_track

        if not capture_diag:
            return audio, None

        freq_hz = self.carrier_offset_hz
        ratio = float(np.clip(self._sam_ratio, 0.0, 1.0))
        widgets: List[Dict[str, object]] = [
            {
                "id": "lock",
                "type": "badge",
                "label": "Carrier",
                "value": "LOCKED" if self._sam_locked_out else ("TRACKING" if self._sam_locked else "ACQUIRING"),
                "tone": "ok" if self._sam_locked_out else "warn",
            },
            {
                "id": "offset",
                "type": "metric",
                "label": "Offset",
                "value": f"{freq_hz:+.1f}" if self._sam_locked else "--",
                "unit": "Hz",
            },
            {
                "id": "snr",
                "type": "metric",
                "label": "Carrier SNR",
                "value": f"{self._sam_snr_db:.1f}" if self._sam_snr_db is not None else "--",
                "unit": "dB",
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
                "label": "Coherence",
                "value": round(ratio, 3),
                "min": 0.0,
                "max": 1.0,
                "display": f"{ratio * 100:.0f}%",
                "tone": "ok" if ratio > 0.2 else "warn",
            },
            self.build_constellation(diag_iq, label="Baseband IQ"),
        ]
        if self.mode == "SAM-B":
            widgets.insert(
                1,
                {
                    "id": "output",
                    "type": "badge",
                    "label": "Output",
                    "value": "L=LSB · R=USB" if self.stereo else ("MONO" if not self.stereo_enabled else "ENVELOPE"),
                    "tone": "ok" if self.stereo else "warn",
                },
            )
        return audio, widgets
