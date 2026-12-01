"""Single-sideband (USB / LSB) decoder."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np

from .base import BaseDecoder, DecoderContext
from .common import AudioAgc, LinearResampler, Nco, lowpass


class SSBDecoder(BaseDecoder):
    modes = ("USB", "LSB")
    titles = {
        "USB": "USB · Upper Sideband",
        "LSB": "LSB · Lower Sideband",
    }
    onesided = True

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        cutoff = max(200.0, 0.55 * ctx.bw)
        self.audio_lpf = lowpass(ctx.ch_rate, cutoff, order=4)
        shift = 0.5 * ctx.bw if ctx.mode == "USB" else -0.5 * ctx.bw
        self.ssb_nco_down = Nco(ctx.ch_rate, shift)
        self.ssb_nco_up = Nco(ctx.ch_rate, -shift)
        self.audio_agc = AudioAgc(target=0.5, attack=0.6, release=0.995)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)

    @classmethod
    def channel_target(cls, mode: str, bw: float, fs: float, audio_fs: int) -> float:
        return max(4.0 * bw, 24_000.0, float(audio_fs))

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        pb = 0.52 * bw
        sb = min(pb + max(0.12 * bw, 250.0), 0.45 * ch_rate)
        pb = min(pb, 0.9 * sb)
        return (pb, sb)

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        down = self.ssb_nco_down.process(y)
        chan = self.channel_lpf if self.channel_lpf is not None else self.audio_lpf
        filtered = self._sos(chan, down, "_zi_lpf", complex_zi=True)
        audio = 2.0 * self.ssb_nco_up.process(filtered).real
        audio = self._audio_chain(audio, apply_lpf=False)

        if not capture_diag:
            return audio, None

        rms_db = self._rms_dbfs(audio)
        max_hz = min(max(self.bw * 1.2, 3200.0), 6000.0)
        widgets: List[Dict[str, object]] = [
            {"id": "det", "type": "badge", "label": "Filter", "value": self.mode, "tone": "info"},
            {
                "id": "bw",
                "type": "metric",
                "label": "Width",
                "value": f"{self.bw / 1000:.2f}" if self.bw >= 1000 else f"{self.bw:.0f}",
                "unit": "kHz" if self.bw >= 1000 else "Hz",
            },
            {"id": "audio_rms", "type": "metric", "label": "Audio RMS", "value": f"{rms_db:.1f}", "unit": "dBFS"},
            {"id": "agc", "type": "metric", "label": "AGC", "value": f"{self._agc_db():+.1f}", "unit": "dB"},
            self.build_spectrum(
                audio, float(self.out_fs), 0.0, max_hz,
                label="Audio Spectrum", x_unit="kHz", x_scale=1000.0,
                y_min=-80.0, y_max=5.0,
            ),
        ]
        return audio, widgets
