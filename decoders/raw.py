"""Lossless rate-converted baseband IQ passthrough (RAW) decoder."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np

from .base import BaseDecoder, DecoderContext
from .common import LinearResampler


class RAWDecoder(BaseDecoder):
    modes = ("RAW",)
    titles = {"RAW": "RAW · Baseband IQ"}

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        self.audio_lpf = None
        self.audio_agc = None
        self.resampler = LinearResampler(ctx.ch_rate, ctx.out_fs)

    @classmethod
    def output_rate(cls, mode: str, bw: float, fs: float, audio_fs: int) -> int:
        return int(min(max(float(audio_fs), round(float(bw))), float(fs)))

    @classmethod
    def channel_target(cls, mode: str, bw: float, fs: float, audio_fs: int) -> float:
        return float(cls.output_rate(mode, bw, fs, audio_fs))

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        pb = 0.5 * bw
        sb = min(pb + max(0.12 * bw, 250.0), 0.47 * out_fs, 0.45 * ch_rate)
        pb = min(pb, 0.9 * sb)
        return (pb, sb)

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        if self.channel_lpf is not None:
            y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
        y = self.resampler.process(y)
        audio = np.empty((y.size, 2), dtype=np.float32)
        audio[:, 0] = y.real
        audio[:, 1] = y.imag

        if not capture_diag:
            return audio, None

        iq_db = self._rms_dbfs(y)
        half_khz = 0.5 * self.out_fs / 1000.0
        widgets: List[Dict[str, object]] = [
            {"id": "det", "type": "badge", "label": "Stream", "value": "IQ PASSTHROUGH", "tone": "info"},
            {"id": "rate", "type": "metric", "label": "Out Rate", "value": f"{self.out_fs / 1000:.1f}", "unit": "kS/s"},
            {"id": "level", "type": "metric", "label": "IQ RMS", "value": f"{iq_db:.1f}", "unit": "dBFS"},
            self.build_constellation(y, label="Baseband IQ"),
            self.build_spectrum(
                y, float(self.out_fs), -half_khz * 1000.0, half_khz * 1000.0,
                label="IQ Spectrum", x_unit="kHz", x_scale=1000.0,
                complex_in=True, y_min=-90.0, y_max=5.0,
            ),
        ]
        return audio, widgets
