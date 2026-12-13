"""Envelope AM decoder."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np

from .base import BaseDecoder, DecoderContext
from .common import AudioAgc, DcBlocker, LinearResampler, lowpass


class AMDecoder(BaseDecoder):
    iir_ok = True
    modes = ("AM",)
    titles = {"AM": "AM · Envelope"}

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        cutoff = min(0.5 * ctx.bw, 5000.0)
        self.audio_lpf = lowpass(ctx.ch_rate, cutoff, order=4)
        self.audio_agc = AudioAgc(target=0.5, attack=0.5, release=0.998)
        self.dcblock = DcBlocker(ctx.ch_rate, 20.0)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        pb = 0.5 * bw
        sb = min(pb + max(0.12 * bw, 250.0), 0.45 * ch_rate)
        pb = min(pb, 0.9 * sb)
        return (pb, sb)

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        if self.channel_lpf is not None:
            y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
        env = np.abs(y)
        audio = self.dcblock.process(env)
        audio = self._audio_chain(audio)

        if not capture_diag:
            return audio, None

        env_mean = float(np.mean(env)) + 1e-9 if env.size else 1.0
        mod_depth = float(np.clip(np.std(env) / env_mean, 0.0, 1.5)) if env.size else 0.0
        iq_db = self._rms_dbfs(y)
        widgets: List[Dict[str, object]] = [
            {"id": "det", "type": "badge", "label": "Detector", "value": "ENVELOPE", "tone": "info"},
            {"id": "level", "type": "metric", "label": "IF Level", "value": f"{iq_db:.1f}", "unit": "dBFS"},
            {"id": "mod", "type": "metric", "label": "Mod Depth", "value": f"{mod_depth * 100:.0f}", "unit": "%"},
            {"id": "agc", "type": "metric", "label": "AGC", "value": f"{self._agc_db():+.1f}", "unit": "dB"},
            self.build_constellation(y, label="Passband IQ"),
        ]
        return audio, widgets
