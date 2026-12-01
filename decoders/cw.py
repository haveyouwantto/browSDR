"""CW (Morse) narrow-band decoder with 700 Hz beat oscillator."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np

from .base import BaseDecoder, DecoderContext
from .common import AudioAgc, LinearResampler, Nco, lowpass


class CWDecoder(BaseDecoder):
    modes = ("CW",)
    titles = {"CW": "CW · Morse"}

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        cutoff = max(150.0, min(0.75 * ctx.bw, 900.0))
        self.audio_lpf = lowpass(ctx.ch_rate, cutoff, order=4)
        self.cw_nco = Nco(ctx.ch_rate, -700.0)
        self.audio_agc = AudioAgc(target=0.5, attack=0.6, release=0.995)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)

    @classmethod
    def channel_target(cls, mode: str, bw: float, fs: float, audio_fs: int) -> float:
        return max(6.0 * bw, 12_000.0, float(audio_fs))

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        pb = 0.5 * bw
        sb = min(pb + max(0.3 * bw, 150.0), 0.45 * ch_rate)
        pb = min(pb, 0.9 * sb)
        return (pb, sb)

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        chan = self.channel_lpf if self.channel_lpf is not None else self.audio_lpf
        filtered = self._sos(chan, y, "_zi_lpf", complex_zi=True)
        beat = 2.0 * self.cw_nco.process(filtered).real
        audio = self._audio_chain(beat, apply_lpf=False)

        if not capture_diag:
            return audio, None

        rms_db = self._rms_dbfs(audio)
        widgets: List[Dict[str, object]] = [
            {"id": "det", "type": "badge", "label": "Filter", "value": "CW", "tone": "info"},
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
                audio, float(self.out_fs), 0.0, 2000.0,
                label="Audio Spectrum", x_unit="Hz", x_scale=1.0,
                markers=[{"x": 700.0, "label": "700 Hz", "color": "#38bdf8"}],
                y_min=-80.0, y_max=5.0,
            ),
        ]
        return audio, widgets
