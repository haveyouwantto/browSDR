"""Narrow-band FM (NFM) decoder."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np

from .base import BaseDecoder, DecoderContext
from .common import AudioAgc, DcBlocker, LinearResampler, deemph_sos, lowpass


class NFMDecoder(BaseDecoder):
    iir_ok = True
    modes = ("NFM",)
    titles = {"NFM": "NFM · Narrow FM"}

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        # The channel filter already passes everything up to bw/2, which is the
        # highest instantaneous frequency (and therefore audio tone) a channel
        # of this width can represent, so the audio low-pass follows the same
        # limit instead of the old fixed 3.5 kHz ceiling.
        cutoff = min(0.5 * ctx.bw, 0.45 * ctx.audio_rate, 0.45 * ctx.ch_rate)
        cutoff = max(cutoff, 300.0)
        self.audio_lpf = lowpass(ctx.ch_rate, cutoff, order=4)
        self.deemph = deemph_sos(ctx.audio_fs, 300e-6)
        self.dcblock = DcBlocker(ctx.ch_rate, 20.0)
        self.audio_agc = AudioAgc(target=0.5, attack=0.6, release=0.995, max_gain=4.0)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)
        self._zi_deemph: Optional[np.ndarray] = None
        self._last_sample = np.complex64(0.0)
        self._have_last = False

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        pb = 0.5 * bw
        sb = min(pb + max(0.15 * bw, 400.0), 0.45 * ch_rate)
        pb = min(pb, 0.9 * sb)
        return (pb, sb)

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        if self.channel_lpf is not None:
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

        audio = disc * (self.ch_rate / (2.0 * np.pi)) / max(0.6 * self.bw, 1000.0)
        audio = self.dcblock.process(audio)
        if self.audio_lpf is not None and audio.size:
            audio = self._sos(self.audio_lpf, audio, "_zi_audio")
        if audio.size and self.audio_decim > 1:
            audio = self._decim_keep_phase(audio, self.audio_decim, "_audio_phase")
        if self.resampler is not None and audio.size:
            audio = self.resampler.process(audio)
        if audio.size:
            audio = self._sos(self.deemph, audio.astype(np.float32), "_zi_deemph")
        if self.audio_agc is not None and audio.size:
            audio = self.audio_agc.process(audio)

        if not capture_diag:
            return audio, None

        if disc.size:
            freq_inst = disc * (self.ch_rate / (2.0 * np.pi))
            dc_hz = float(np.mean(freq_inst))
            dev_khz = float(np.percentile(np.abs(freq_inst - dc_hz), 98)) / 1000.0
        else:
            dc_hz, dev_khz = 0.0, 0.0
        iq_db = self._rms_dbfs(y)
        widgets: List[Dict[str, object]] = [
            {"id": "det", "type": "badge", "label": "Detector", "value": "FM DISC", "tone": "info"},
            {"id": "err", "type": "metric", "label": "Tuning Err", "value": f"{dc_hz:+.0f}", "unit": "Hz"},
            {"id": "dev", "type": "metric", "label": "Peak Dev", "value": f"{dev_khz:.2f}", "unit": "kHz"},
            {"id": "level", "type": "metric", "label": "IF Level", "value": f"{iq_db:.1f}", "unit": "dBFS"},
            {"id": "agc", "type": "metric", "label": "AGC", "value": f"{self._agc_db():+.1f}", "unit": "dB"},
            self.build_constellation(y, label="Phasor IQ"),
        ]
        return audio, widgets
