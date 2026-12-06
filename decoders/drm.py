"""DRM30 (Digital Radio Mondiale, MF/HF) decoder -- stage 1: sync + FAC constellation.

Locks onto a DRM signal centred in the channel, equalises it with the pilot
cells and shows the Fast Access Channel (FAC) constellation.  Channel decoding
(FAC/SDC/MSC) and audio are not implemented yet, so the audio output is silent.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

import numpy as np

from . import drm_tables as T
from .base import BaseDecoder, DecoderContext
from .common import LinearResampler
from .drm_ofdm import FW, DrmReceiver

_FAC_S = 1.0 / math.sqrt(2.0)
_FAC_REF: List[List[float]] = [
    [-_FAC_S, -_FAC_S],
    [-_FAC_S, _FAC_S],
    [_FAC_S, -_FAC_S],
    [_FAC_S, _FAC_S],
]
_FAC_SCALE = 1.2


class DRMDecoder(BaseDecoder):
    """DRM30 OFDM receiver front end (robustness modes A-D)."""

    modes = ("DRM",)
    titles = {"DRM": "DRM · Digital Radio Mondiale"}

    @classmethod
    def channel_target(cls, mode: str, bw: float, fs: float, audio_fs: int) -> float:
        return FW

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        pb = min(0.5 * bw + 150.0, 0.30 * ch_rate)
        sb = min(pb + 0.25 * bw, 0.46 * ch_rate)
        return (pb, max(sb, pb * 1.1))

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)
        so_hint = int(np.argmin([abs(ctx.bw - b) for b in T.SPECTRUM_OCCUPANCY_HZ]))
        self.rx = DrmReceiver(in_rate=ctx.ch_rate, so_hint=so_hint)
        self._fac: np.ndarray = np.zeros(0, dtype=np.complex64)

    def reset(self) -> None:
        super().reset()
        self.rx.reset()
        self._fac = np.zeros(0, dtype=np.complex64)

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        if self.channel_lpf is not None:
            y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
        for frame in self.rx.push(y):
            self._fac = frame.cells
        if not self.rx.locked:
            self._fac = np.zeros(0, dtype=np.complex64)
        # no audio decoder yet: keep the audio path alive with silence of the right length
        audio = self._audio_chain(np.zeros(y.size, dtype=np.float32), apply_lpf=False)
        if not capture_diag:
            return audio, None

        rx = self.rx
        mer = rx.fac_mer_db
        state = "SYNC" if rx.locked and mer is not None else ("ACQ" if rx.locked else "SEARCHING")
        tone = "ok" if state == "SYNC" else ("info" if state == "ACQ" else "warn")
        widgets: List[Dict[str, object]] = [
            {"id": "state", "type": "badge", "label": "Sync", "value": state, "tone": tone},
            {
                "id": "mode",
                "type": "badge",
                "label": "Mode",
                "value": f"RM {rx.mode_name} · {rx.so_hz / 1000:.1f} kHz" if rx.locked else "--",
                "tone": "info" if rx.locked else "neutral",
            },
            {
                "id": "mer",
                "type": "metric",
                "label": "FAC MER",
                "value": f"{mer:.1f}" if mer is not None else "--",
                "unit": "dB" if mer is not None else "",
            },
            {
                "id": "offset",
                "type": "metric",
                "label": "Offset",
                "value": f"{rx.cfo_hz:+.1f}" if rx.locked else "--",
                "unit": "Hz" if rx.locked else "",
            },
            {
                "id": "timing",
                "type": "metric",
                "label": "Delay",
                "value": f"{rx.timing:.1f}" if rx.locked else "--",
                "unit": "smp" if rx.locked else "",
            },
        ]
        widgets.append(
            self.build_constellation(
                self._fac, label="FAC cells", max_pts=65, scale=_FAC_SCALE, ref=_FAC_REF
            )
        )
        widgets.append(
            self.build_spectrum(
                y, self.ch_rate, -0.5 * self.bw * 1.2, 0.5 * self.bw * 1.2,
                label="DRM channel", complex_in=True,
            )
        )
        return audio, widgets
