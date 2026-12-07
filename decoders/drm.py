"""DRM30 (Digital Radio Mondiale, MF/HF) decoder -- FAC, SDC, MSC and optional xHE-AAC audio.

Locks onto a DRM signal centred in the channel, equalises it with the pilot
cells, decodes the Fast Access Channel (CRC-checked channel parameters), identifies
the MSC mode (signalled by the FAC and cross-checked blindly from the constellation),
decodes the Service Description Channel (multiplex description, service labels, audio
parameters) and the Main Service Channel (time deinterleaver, multi-level decoder,
stream extraction, text message) and shows the FAC, SDC and MSC constellations.

xHE-AAC audio is decoded when the system has the Fraunhofer FDK AAC library
(``decoders.drm_audio``); without it the audio output stays silent.  The audio
path is experimental: it decodes the super frame directory, conceals damaged
super frames and resamples the result, but it has no bit reservoir handling and
no AAC (non xHE-AAC) support yet.  AAC services
are not decoded yet.
"""

from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

import numpy as np

from . import drm_audio
from . import drm_dump
from . import drm_tables as T
from .base import BaseDecoder, DecoderContext
from .common import LinearResampler
from .drm_ofdm import FW, DrmReceiver

# Fixed decision regions: every constellation is equalised to unit average power,
# so one constant scale per QAM order keeps the cells inside the same drawn box.
_QAM4_S = 1.0 / math.sqrt(2.0)
_QAM4_REF: List[List[float]] = [
    [-_QAM4_S, -_QAM4_S],
    [-_QAM4_S, _QAM4_S],
    [_QAM4_S, -_QAM4_S],
    [_QAM4_S, _QAM4_S],
]
_QAM4_SCALE = 1.2

_QAM16_S = 1.0 / math.sqrt(10.0)          # DRM 16-QAM: {1, 3}/sqrt(10) per axis
_QAM16_REF: List[List[float]] = [
    [i * _QAM16_S, q * _QAM16_S] for i in (-3, -1, 1, 3) for q in (-3, -1, 1, 3)
]
_QAM16_SCALE = 1.55                       # outer ring |z| = 1.342

_QAM64_S = 1.0 / math.sqrt(42.0)          # DRM 64-QAM: {1, 3, 5, 7}/sqrt(42) per axis
_QAM64_REF: List[List[float]] = [
    [i * _QAM64_S, q * _QAM64_S]
    for i in (-7, -5, -3, -1, 1, 3, 5, 7)
    for q in (-7, -5, -3, -1, 1, 3, 5, 7)
]
_QAM64_SCALE = 1.75                       # outer corner |z| = 1.527


def _qam_grid(name: Optional[str]) -> Tuple[List[List[float]], float]:
    """Reference points and full-scale magnitude for a QAM order name."""
    if name == "4-QAM":
        return _QAM4_REF, _QAM4_SCALE
    if name == "64-QAM":
        return _QAM64_REF, _QAM64_SCALE
    return _QAM16_REF, _QAM16_SCALE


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
        self._sdc: np.ndarray = np.zeros(0, dtype=np.complex64)
        self._msc: np.ndarray = np.zeros(0, dtype=np.complex64)
        # optional raw dump of the coded audio stream (BROWSDR_DRM_DUMP=<folder>)
        self.dump = drm_dump.DrmAudioDump()
        # xHE-AAC audio decoding, only when the FDK AAC library is installed
        self.audio = None
        self._audio_config = b""
        self._audio_sid = -1
        self._audio_next_index = None

    def reset(self) -> None:
        super().reset()
        self.rx.reset()
        self._fac = np.zeros(0, dtype=np.complex64)
        self._sdc = np.zeros(0, dtype=np.complex64)
        self._msc = np.zeros(0, dtype=np.complex64)
        if self.audio is not None:
            self.audio.reset()
        self._audio_config = b""
        self._audio_sid = -1
        self._audio_next_index = None
        if self.dump.enabled:
            self.dump.mark("reset")

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        if self.channel_lpf is not None:
            y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
        for frame in self.rx.push(y):
            self._fac = frame.cells
            if frame.sdc_cells is not None:
                self._sdc = frame.sdc_cells
            if frame.msc_cells is not None:
                self._msc = frame.msc_cells
            if frame.msc_frames and self.dump.enabled:
                self._dump_audio(frame)
            if frame.msc_frames:
                self._feed_audio(frame)
        if not self.rx.locked:
            self._fac = np.zeros(0, dtype=np.complex64)
            self._sdc = np.zeros(0, dtype=np.complex64)
            self._msc = np.zeros(0, dtype=np.complex64)
        # decoded xHE-AAC audio when the FDK library is available, silence otherwise
        pcm = self.audio.pull(y.size) if self.audio is not None else np.zeros(y.size, dtype=np.float32)
        audio = self._audio_chain(pcm, apply_lpf=False)
        if not capture_diag:
            return audio, None

        rx = self.rx
        mer = rx.fac_mer_db
        info = rx.fac_info
        fac_good = rx.locked and rx.fac_total > 0 and rx.fac_ok / max(rx.fac_total, 1) > 0.5
        if not rx.locked:
            state, tone = "SEARCHING", "warn"
        elif mer is None:
            state, tone = "ACQ", "info"
        else:
            state, tone = ("FAC OK", "ok") if fac_good else ("SYNC", "info")
        widgets: List[Dict[str, object]] = [
            {"id": "state", "type": "badge", "label": "Sync", "value": state, "tone": tone},
            {
                "id": "mode",
                "type": "badge",
                "label": "Mode",
                "value": f"RM {rx.mode_name} · {rx.so_hz / 1000:.1f} kHz" if rx.locked else "--",
                "tone": "info" if rx.locked else "neutral",
            },
            self._msc_badge(rx, info),
            {
                "id": "sdc_mode",
                "type": "badge",
                "label": "SDC",
                "value": info.sdc_name if (info and rx.locked) else "--",
                "tone": "info" if (info and rx.locked) else "neutral",
            },
            {
                "id": "services",
                "type": "badge",
                "label": "Services",
                "value": (
                    f"{info.n_audio} audio + {info.n_data} data · "
                    f"{'short' if info.interleaver_short else 'long'} ilv"
                    if (info and rx.locked) else "--"
                ),
                "tone": "info" if (info and rx.locked) else "neutral",
            },
            self._label_badge(rx),
            self._audio_badge(rx, self.audio),
            self._mux_badge(rx),
            self._msc_dec_metric(rx),
            self._stream_badge(rx),
            self._text_badge(rx),
            {
                "id": "sdc_crc",
                "type": "metric",
                "label": "SDC CRC",
                "value": f"{rx.sdc_ok}/{rx.sdc_total}" if rx.sdc_total else "--",
                "unit": "",
            },
            {
                "id": "fac_crc",
                "type": "metric",
                "label": "FAC CRC",
                "value": f"{rx.fac_ok}/{rx.fac_total}" if rx.fac_total else "--",
                "unit": "",
            },
            {
                "id": "mer",
                "type": "metric",
                "label": "FAC MER",
                "value": f"{mer:.1f}" if mer is not None else "--",
                "unit": "dB" if mer is not None else "",
            },
            {
                "id": "sdc_mer",
                "type": "metric",
                "label": "SDC MER",
                "value": f"{rx.sdc_mer_db:.1f}" if rx.sdc_mer_db is not None else "--",
                "unit": "dB" if rx.sdc_mer_db is not None else "",
            },
            {
                "id": "msc_mer",
                "type": "metric",
                "label": "MSC MER",
                "value": f"{rx.msc_mer_db:.1f}" if rx.msc_mer_db is not None else "--",
                "unit": "dB" if rx.msc_mer_db is not None else "",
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
        fac_w = self.build_constellation(
            self._fac, label="FAC cells (4-QAM)", max_pts=65,
            scale=_QAM4_SCALE, ref=_QAM4_REF,
        )
        fac_w["id"] = "fac"
        widgets.append(fac_w)

        sdc_label = f"SDC cells ({info.sdc_name})" if info else "SDC cells"
        sdc_ref, sdc_scale = _qam_grid("4-QAM" if (info and info.sdc_mode == 1) else "16-QAM")
        sdc_w = self.build_constellation(
            self._sdc, label=sdc_label, max_pts=420, scale=sdc_scale, ref=sdc_ref,
        )
        sdc_w["id"] = "sdc"
        widgets.append(sdc_w)

        # The FAC is authoritative for the MSC grid: the blind estimate is only a
        # sanity check and is far too unreliable on weak signals to drive the view.
        msc_name = "16-QAM" if (info is not None and info.msc_mode == 3) else "64-QAM"
        msc_ref, msc_scale = _qam_grid(msc_name)
        msc_label = f"MSC cells ({msc_name})" if self._msc.size else "MSC cells"
        msc_w = self.build_constellation(
            self._msc, label=msc_label, max_pts=2000, scale=msc_scale, ref=msc_ref,
        )
        msc_w["id"] = "msc"
        widgets.append(msc_w)

        widgets.append(
            self.build_spectrum(
                y, self.ch_rate, -0.5 * self.bw * 1.2, 0.5 * self.bw * 1.2,
                label="DRM channel", complex_in=True,
            )
        )
        return audio, widgets

    def _feed_audio(self, frame) -> None:
        """Hand the coded audio stream to the xHE-AAC decoder (created on demand)."""
        info = self.rx.sdc_info.audio
        if not info:
            return
        sid = min(info)
        au = info[sid]
        mux = self.rx.sdc_info.mux
        stream_len = mux.streams[au.stream_id][1] if mux and au.stream_id < len(mux.streams) else 0
        if self.audio is None or self._audio_sid != sid or self._audio_config != au.config:
            if self.audio is not None:
                self.audio.reset()
            self.audio = drm_audio.XheAacAudio(au.config, stream_len, self.audio_rate)
            self._audio_config = au.config
            self._audio_sid = sid
            self._audio_next_index = None
        if not self.audio.available:
            return
        stream_len = self.audio.stream_len
        for msc_frame in frame.msc_frames:
            # keep the audio stream aligned when multiplex frames were lost: the
            # super frame header CRC will reject the filler and conceal it
            if self._audio_next_index is not None and msc_frame.index > self._audio_next_index:
                for _ in range(min(msc_frame.index - self._audio_next_index, 3)):
                    self.audio.push(bytes(stream_len))
            self._audio_next_index = msc_frame.index + 1
            if au.stream_id < len(msc_frame.streams):
                self.audio.push(msc_frame.streams[au.stream_id])

    def _dump_audio(self, frame) -> None:
        """Write the coded audio stream of the selected service to the debug folder."""
        audio = self.rx.sdc_info.audio
        if not audio:
            return
        sid = min(audio)
        au = audio[sid]
        for msc_frame in frame.msc_frames:
            self.dump.frame(
                frame_index=msc_frame.index,
                streams=msc_frame.streams,
                sid=sid,
                stream_id=au.stream_id,
                audio=au,
                mux=self.rx.sdc_info.mux,
                labels=self.rx.sdc_info.labels,
                audio_sf=self.rx.audio_sf,
                ber=msc_frame.ber,
                erased=getattr(msc_frame, "erased", 0.0),
            )

    @staticmethod
    def _msc_badge(rx: DrmReceiver, info) -> Dict[str, object]:
        """MSC mode as signalled by the FAC (authoritative; no blind cross-check shown)."""
        if not (info and rx.locked):
            return {"id": "msc_mode", "type": "badge", "label": "MSC", "value": "--", "tone": "neutral"}
        value = info.msc_name
        if rx.grid is not None:
            value += f" · N={rx.grid.n_mux}"
        return {"id": "msc_mode", "type": "badge", "label": "MSC", "value": value, "tone": "ok"}

    @staticmethod
    def _label_badge(rx: DrmReceiver) -> Dict[str, object]:
        labels = rx.sdc_info.labels if rx.locked else {}
        if not labels:
            return {"id": "label", "type": "badge", "label": "Service", "value": "--", "tone": "neutral"}
        text = " · ".join(f"{lab}" if len(labels) == 1 else f"{sid}: {lab}" for sid, lab in sorted(labels.items()))
        return {"id": "label", "type": "badge", "label": "Service", "value": text.strip() or "(blank)", "tone": "ok"}

    @staticmethod
    def _audio_badge(rx: DrmReceiver, decoder=None) -> Dict[str, object]:
        audio = rx.sdc_info.audio if rx.locked else {}
        if not audio:
            return {"id": "audio", "type": "badge", "label": "Audio", "value": "--", "tone": "neutral"}
        au = audio[min(audio)]
        value = au.describe()
        if au.opus_extension:
            return {"id": "audio", "type": "badge", "label": "Audio", "value": value, "tone": "warn"}
        if au.coding_code == 3:                              # xHE-AAC: decoded when FDK is present
            if decoder is not None and decoder.available:
                if decoder.frames == 0:
                    return {"id": "audio", "type": "badge", "label": "Audio",
                            "value": f"{value} · waiting", "tone": "info"}
                return {"id": "audio", "type": "badge", "label": "Audio",
                        "value": f"{value} · FDK (exp.)", "tone": "warn"}
            return {"id": "audio", "type": "badge", "label": "Audio",
                    "value": f"{value} · no decoder", "tone": "warn"}
        return {"id": "audio", "type": "badge", "label": "Audio", "value": value, "tone": "info"}

    @staticmethod
    def _mux_badge(rx: DrmReceiver) -> Dict[str, object]:
        mux = rx.sdc_info.mux if rx.locked else None
        if mux is None:
            return {"id": "mux", "type": "badge", "label": "Multiplex", "value": "--", "tone": "neutral"}
        kbps = mux.total_bytes * 8 / 0.4 / 1000.0
        parts = [f"{len(mux.streams)} stream{'s' if len(mux.streams) != 1 else ''}",
                 f"PL A{mux.prot_a}/B{mux.prot_b}", f"{kbps:.1f} kbit/s"]
        return {"id": "mux", "type": "badge", "label": "Multiplex", "value": " · ".join(parts), "tone": "info"}

    @staticmethod
    def _msc_dec_metric(rx: DrmReceiver) -> Dict[str, object]:
        have = rx.locked and rx.msc_ok > 0
        return {
            "id": "msc_dec",
            "type": "metric",
            "label": "MSC frames",
            "value": f"{rx.msc_ok}" if have else "--",
            "unit": f"BER {rx.msc_ber:.3f}" if have else "",
        }

    @staticmethod
    def _stream_badge(rx: DrmReceiver) -> Dict[str, object]:
        if not (rx.locked and rx.msc_streams):
            return {"id": "stream", "type": "badge", "label": "Stream 0", "value": "--", "tone": "neutral"}
        sf = rx.audio_sf
        text = f"{len(rx.msc_streams[0])} B/frame"
        tone = "info"
        if sf is not None:
            if sf.borders_ok:
                spacing = sorted(set(sf.frame_lengths))
                text += f" · {sf.n_borders} frame borders ok" + (f" ({spacing[0]} B)" if len(spacing) == 1 else "")
                tone = "ok"
            else:
                text += " · frame header invalid"
                tone = "warn"
        return {"id": "stream", "type": "badge", "label": "Stream 0", "value": text, "tone": tone}

    @staticmethod
    def _text_badge(rx: DrmReceiver) -> Dict[str, object]:
        msg = rx.text.text if rx.locked else ""
        if not msg:
            return {"id": "text", "type": "badge", "label": "Text", "value": "--", "tone": "neutral"}
        line = " / ".join(p.strip() for p in msg.replace("\r", "").split("\n") if p.strip())
        return {"id": "text", "type": "badge", "label": "Text", "value": line, "tone": "ok"}
