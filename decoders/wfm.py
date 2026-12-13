"""Broadcast Wideband FM (WFM) mono + 19 kHz pilot stereo decoder."""

from __future__ import annotations

import os
from typing import Dict, List, Optional, Tuple

import numpy as np

from ._accel import fm_disc_dc_fast, wfm_lmr_mix_fast
from .base import BaseDecoder, DecoderContext
from .common import (
    AudioAgc,
    DcBlocker,
    Decimator,
    LinearResampler,
    Nco,
    _build_wfm_decimator,
    _smooth_wfm_decim,
    deemph_sos,
    lowpass,
)
from .rds import RdsDecoder


def _wfm_iir_enabled(fs: float) -> bool:
    enabled = os.environ.get("BROWSDR_WFM_IIR", "").strip().lower()
    if enabled not in ("1", "true", "yes", "on"):
        return False
    try:
        minimum = float(os.environ.get("BROWSDR_WFM_IIR_MIN_FS", "20000000"))
    except ValueError:
        minimum = 20_000_000.0
    return fs >= minimum


class WFMDecoder(BaseDecoder):
    modes = ("WFM",)
    titles = {"WFM": "WFM · Broadcast FM"}

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        self.audio_lpf = lowpass(ctx.ch_rate, 15_000.0, order=6)
        self.mono_lpf = lowpass(ctx.ch_rate, 15_000.0, order=6)
        self.lmr_lpf = lowpass(ctx.ch_rate, 15_000.0, order=6)
        self.deemph = deemph_sos(ctx.ch_rate / max(1, ctx.ad1), 75e-6)
        self.dcblock = DcBlocker(ctx.ch_rate, 20.0)
        self.audio_agc = AudioAgc(target=0.45, attack=0.6, release=0.995, max_gain=3.0)

        self._zi_mono: Optional[np.ndarray] = None
        self._zi_lmr: Optional[np.ndarray] = None
        self._zi_mono_de: Optional[np.ndarray] = None
        self._zi_lmr_de: Optional[np.ndarray] = None
        self._zi_pilot: Optional[np.ndarray] = None
        self._zi_guard: Optional[np.ndarray] = None
        self._wfm_phase1 = 0
        self._wfm_phase2 = 0

        self.rs_mono = LinearResampler(ctx.audio_rate, ctx.audio_fs)
        self.rs_lmr = LinearResampler(ctx.audio_rate, ctx.audio_fs)
        self.nco_pilot = Nco(ctx.ch_rate, 19_000.0)
        self.nco_sub = Nco(ctx.ch_rate, -38_000.0)
        self.pilot_lpf = lowpass(ctx.ch_rate, 80.0, order=2)
        self.nco_guard = Nco(ctx.ch_rate, 21_000.0)
        self.guard_lpf = lowpass(ctx.ch_rate, 500.0, order=4, atten=60.0)

        self._pilot_amp = 0.0
        self._guard_power = 0.0
        self._last_sample = np.complex64(0.0)
        self._have_last = False
        self.stereo = False
        self._wfm_last_snr = 0.0
        self._wfm_last_blend = 0.0
        self._diag_mpx_smooth: Optional[np.ndarray] = None
        self.rds: Optional[RdsDecoder] = (
            RdsDecoder(ctx.ch_rate) if ctx.ch_rate >= 130_000.0 else None
        )
        self._rds_running: bool = False

    @classmethod
    def channel_target(cls, mode: str, bw: float, fs: float, audio_fs: int) -> float:
        return max(512_000.0, float(audio_fs))

    @classmethod
    def select_decim(cls, mode: str, bw: float, fs: float, audio_fs: int) -> int:
        return _smooth_wfm_decim(fs)

    @classmethod
    def build_decimator(
        cls, mode: str, fs: float, decim: int, passband: float, bw: float
    ):
        ch_rate = fs / max(1, decim)
        pb = min(passband, 88e3, 0.36 * ch_rate)
        sb = min(0.48 * ch_rate, max(pb + 35e3, min(140e3, 0.5 * bw + 40e3)))
        if _wfm_iir_enabled(fs):
            # Opt-in high-rate path.  IIR is much cheaper at 40-80 MS/s but has
            # non-linear phase, so it stays off unless requested at launch.
            return Decimator(fs, decim, passband=pb, atten=55.0)
        return _build_wfm_decimator(fs, decim, pb=pb, sb=sb, atten=55.0, bandpass=True)

    @property
    def pilot_amp(self) -> float:
        return self._pilot_amp

    def reset(self) -> None:
        super().reset()
        self._zi_mono = None
        self._zi_lmr = None
        self._zi_mono_de = None
        self._zi_lmr_de = None
        self._zi_pilot = None
        self._zi_guard = None
        self._wfm_phase1 = 0
        self._wfm_phase2 = 0
        self.rs_mono.reset()
        self.rs_lmr.reset()
        self.nco_pilot.reset()
        self.nco_sub.reset()
        self.nco_guard.reset()
        self.dcblock.reset()
        self._pilot_amp = 0.0
        self._guard_power = 0.0
        self._last_sample = np.complex64(0.0)
        self._have_last = False
        self.stereo = False
        self._wfm_last_snr = 0.0
        self._wfm_last_blend = 0.0
        self._diag_mpx_smooth = None
        self._rds_running = False
        if self.rds is not None:
            self.rds.reset()

    def _wfm(self, mpx: np.ndarray) -> np.ndarray:
        p19 = self.nco_pilot.process(mpx)
        p_lp = self._sos(self.pilot_lpf, p19, "_zi_pilot", complex_zi=True)
        probe = p_lp[::8]
        power = float(np.mean(np.square(probe.real) + np.square(probe.imag))) + 1e-12
        amp = float(np.sqrt(power))
        self._pilot_amp = 0.9 * self._pilot_amp + 0.1 * amp

        g21 = self.nco_guard.process(mpx)
        g_lp = self._sos(self.guard_lpf, g21, "_zi_guard", complex_zi=True)
        g_probe = g_lp[::8]
        g_power = (
            float(np.mean(np.square(g_probe.real) + np.square(g_probe.imag)))
            * (80.0 / 500.0)
        )
        self._guard_power = (
            g_power if self._guard_power <= 0.0
            else 0.9 * self._guard_power + 0.1 * g_power
        )
        pilot_snr = (self._pilot_amp * self._pilot_amp) / max(self._guard_power, 1e-12)
        stereo = (self._pilot_amp > 0.010) and (pilot_snr > 16.0)
        self.stereo = stereo
        blend = float(np.clip((pilot_snr - 16.0) / 500.0, 0.0, 1.0)) ** 0.5
        self._wfm_last_snr = float(pilot_snr)
        self._wfm_last_blend = float(blend if stereo else 0.0)

        mono = self._sos(self.mono_lpf, mpx, "_zi_mono")
        # ITU-R BS.450-3: pilot sin(19k) -> p_lp = -j*|p_lp|, so +1j * p_lp^2 aligns Re(p38) with sin(38k)
        n_mpx = mpx.shape[-1]
        if n_mpx > 0:
            tbl_sub = self.nco_sub._table(n_mpx)
            lmr = wfm_lmr_mix_fast(mpx, p_lp, tbl_sub, self.nco_sub.state, 2.0 / power)
            if lmr is None:
                p38 = self.nco_sub.process(np.complex64(1j) * p_lp * p_lp)
                lmr = mpx * p38.real
                lmr *= np.float32(2.0 / power)
            else:
                self.nco_sub.state = np.complex64(
                    self.nco_sub.state * np.exp(-2j * np.pi * self.nco_sub.freq * n_mpx / self.nco_sub.fs)
                )
        else:
            lmr = np.zeros(0, dtype=np.float32)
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

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        scale = (self.ch_rate / (2.0 * np.pi)) / 75_000.0
        mpx, self._last_sample, self.dcblock.zi = fm_disc_dc_fast(
            y,
            self._last_sample,
            self._have_last,
            scale,
            self.dcblock.a,
            self.dcblock.zi,
        )
        self._have_last = True
        audio = self._wfm(mpx)

        run_rds = self.rds is not None and (self.diag_active or capture_diag)
        if run_rds and self.rds is not None:
            if not self._rds_running:
                self.rds.reset()
                self._rds_running = True
            self.rds.process(mpx.astype(np.float32, copy=False))
        else:
            self._rds_running = False

        if not capture_diag:
            return audio, None

        stereo = bool(self.stereo)
        snr_db = float(10.0 * np.log10(max(self._wfm_last_snr, 1e-6)))
        blend = float(np.clip(self._wfm_last_blend, 0.0, 1.0))

        rds = self.rds.snapshot() if self.rds is not None else None
        rds_synced = bool(rds and rds["synced"])
        rds_sig = bool(rds and rds["signal_present"])
        rds_pi = rds["pi"] if rds else None
        rds_snr = rds["snr_db"] if rds else None
        rds_qual = rds["quality_pct"] if rds else None
        rds_ps = str(rds["ps"] or "") if rds else ""
        rds_rt = str(rds["rt"] or "") if rds else ""

        prog_parts: List[str] = []
        if rds:
            pty_name = str(rds["pty_name"] or "")
            ptyn = str(rds["ptyn"] or "")
            if pty_name:
                prog_parts.append(f"{pty_name} ({ptyn})" if ptyn else pty_name)
            elif ptyn:
                prog_parts.append(ptyn)
            if rds["tp"]:
                prog_parts.append("TA" if rds["ta"] else "TP")
            if rds["ms"] is not None:
                prog_parts.append("Music" if rds["ms"] else "Speech")
            if rds["ct"]:
                prog_parts.append(str(rds["ct"]))

        widgets: List[Dict[str, object]] = [
            {
                "id": "stereo",
                "type": "badge",
                "label": "Output",
                "value": "STEREO" if stereo else "MONO",
                "tone": "ok" if stereo else "neutral",
            },
            {
                "id": "rds_sync",
                "type": "badge",
                "label": "RDS",
                "value": "LOCKED" if rds_synced else ("SYNCING" if rds_sig else "NO RDS"),
                "tone": "ok" if rds_synced else ("warn" if rds_sig else "neutral"),
            },
            {"id": "pilot_snr", "type": "metric", "label": "Pilot SNR", "value": f"{snr_db:.1f}", "unit": "dB"},
            {"id": "pilot", "type": "metric", "label": "19k Pilot", "value": f"{self._pilot_amp:.3f}", "unit": ""},
            {
                "id": "rds_pi",
                "type": "metric",
                "label": "RDS PI",
                "value": f"{rds_pi:04X}" if rds_pi is not None else "--",
                "unit": "",
                "tone": "ok" if rds_pi is not None else "neutral",
            },
            {
                "id": "rds_snr",
                "type": "metric",
                "label": "57k SNR",
                "value": f"{rds_snr:.1f}" if rds_snr is not None else "--",
                "unit": "dB" if rds_snr is not None else "",
            },
            {
                "id": "rds_qual",
                "type": "metric",
                "label": "RDS Sync",
                "value": f"{rds_qual}%" if rds_qual is not None else "--",
                "unit": "",
                "tone": "ok" if (rds_qual is not None and rds_qual >= 80) else ("warn" if rds_qual is not None else "neutral"),
            },
            {"id": "agc", "type": "metric", "label": "AGC", "value": f"{self._agc_db():+.1f}", "unit": "dB"},
            {
                "id": "blend",
                "type": "meter",
                "label": "Stereo blend",
                "value": round(blend, 3),
                "min": 0.0,
                "max": 1.0,
                "display": f"{blend * 100:.0f}%",
                "tone": "ok" if stereo else "neutral",
            },
            {
                "id": "rds_ps",
                "type": "text",
                "label": "Station (PS)",
                "value": rds_ps if rds_ps else "--",
                "mono": True,
            },
            {
                "id": "rds_prog",
                "type": "text",
                "label": "Programme",
                "value": " · ".join(prog_parts) if prog_parts else "--",
            },
            {
                "id": "rds_rt",
                "type": "text",
                "label": "RadioText",
                "value": rds_rt if rds_rt else "--",
            },
        ]
        if self.rds is not None:
            const_w = self.build_constellation(
                self.rds.constellation_points(),
                label="RDS 57k BPSK",
                scale=1.2,
                ref=[[-1.0, 0.0], [1.0, 0.0]],
            )
            widgets.append(const_w)
        if mpx.size:
            max_khz = min(76.0, 0.48 * self.ch_rate / 1000.0)
            markers = [
                {"x": 19.0, "label": "19k", "color": "#facc15"},
                {"x": 38.0, "label": "38k", "color": "#34d399"},
            ]
            if max_khz >= 58.0:
                markers.append({"x": 57.0, "label": "57k", "color": "#c084fc"})
            widgets.append(
                self.build_spectrum(
                    mpx,
                    self.ch_rate,
                    0.0,
                    max_khz * 1000.0,
                    label="FM MPX Spectrum",
                    x_unit="kHz",
                    x_scale=1000.0,
                    smooth_attr="_diag_mpx_smooth",
                    markers=markers,
                    y_min=-80.0,
                    y_max=5.0,
                )
            )
        return audio, widgets
