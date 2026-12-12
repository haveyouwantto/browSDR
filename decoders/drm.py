"""DRM30 (Digital Radio Mondiale, MF/HF) decoder -- FAC, SDC, MSC and xHE-AAC audio.

Locks onto a DRM signal centred in the channel, equalises it with the pilot
cells, decodes the Fast Access Channel (CRC-checked channel parameters),
decodes the Service Description Channel (multiplex description, service labels,
audio parameters) and the Main Service Channel (time deinterleaver, multi-level
decoder, stream extraction, text message), and shows the FAC, SDC and MSC
constellations.

xHE-AAC audio is decoded when the system has the Fraunhofer FDK AAC library
(``decoders.drm_audio``); without it the audio output stays silent.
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
        return 48000.0 if bw > 12000.0 else FW

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        if bw > 12000.0:
            pb = min(0.78 * bw + 200.0, 0.38 * ch_rate)
            sb = min(pb + 2500.0, 0.48 * ch_rate)
            return (pb, max(sb, pb * 1.08))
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
        self._ch_resp_smooth: Optional[np.ndarray] = None
        self._ir_resp_smooth: Optional[np.ndarray] = None
        # optional raw dump of the coded audio stream (BROWSDR_DRM_DUMP=<folder>)
        self.dump = drm_dump.DrmAudioDump()
        # decoded DRM audio (AAC / xHE-AAC via FDK, Opus via libopus)
        self.audio = None
        self._audio_config = b""
        self._audio_sid = -1
        self._audio_stream_len = 0
        self._audio_len_a = 0
        self._audio_next_index = None

    def reset(self) -> None:
        super().reset()
        self.rx.reset()
        self._fac = np.zeros(0, dtype=np.complex64)
        self._sdc = np.zeros(0, dtype=np.complex64)
        self._msc = np.zeros(0, dtype=np.complex64)
        self._ch_resp_smooth = None
        self._ir_resp_smooth = None
        if self.audio is not None:
            self.audio.close()
            self.audio = None
        self._audio_config = b""
        self._audio_sid = -1
        self._audio_stream_len = 0
        self._audio_len_a = 0
        self._audio_next_index = None
        if self.dump.enabled:
            self.dump.mark("reset")

    def close(self) -> None:
        if self.audio is not None:
            try:
                self.audio.close()
            except Exception:  # noqa: BLE001
                pass
            self.audio = None
        if self.dump is not None:
            try:
                self.dump.close()
            except Exception:  # noqa: BLE001
                pass
        super().close()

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
            self._audio_badge(rx, self.audio),
            self._services_widget(rx),
            self._text_badge(rx),
        ]
        if rx.locked and rx.sdc_info.utc:
            widgets.append({"id": "utc", "type": "badge", "label": "UTC", "value": rx.sdc_info.utc, "tone": "info"})
        widgets.extend([
            {
                "id": "mer",
                "type": "metric",
                "label": "FAC MER",
                "value": f"{mer:.1f}{' ✗' if rx.fac_last_ok is False else ''}" if mer is not None else "--",
                "unit": "dB" if mer is not None else "",
                "tone": "bad" if (mer is not None and rx.fac_last_ok is False) else "neutral",
            },
            {
                "id": "sdc_mer",
                "type": "metric",
                "label": "SDC MER",
                "value": f"{rx.sdc_mer_db:.1f}{' ✗' if rx.sdc_last_ok is False else ''}" if rx.sdc_mer_db is not None else "--",
                "unit": "dB" if rx.sdc_mer_db is not None else "",
                "tone": "bad" if (rx.sdc_mer_db is not None and rx.sdc_last_ok is False) else "neutral",
            },
            {
                "id": "msc_mer",
                "type": "metric",
                "label": "MSC MER",
                "value": f"{rx.msc_mer_db:.1f}" if rx.msc_mer_db is not None else "--",
                "unit": "dB" if rx.msc_mer_db is not None else "",
            },
            self._msc_dec_metric(rx),
            {
                "id": "offset",
                "type": "metric",
                "label": "Offset",
                "value": f"{rx.cfo_hz:+.1f}" if rx.locked else "--",
                "unit": "Hz" if rx.locked else "",
            },
        ])
        fac_w = self.build_constellation(
            self._fac, label="FAC (4-QAM)", max_pts=65,
            scale=_QAM4_SCALE, ref=_QAM4_REF,
        )
        fac_w["id"] = "fac"
        widgets.append(fac_w)

        sdc_label = f"SDC ({info.sdc_name})" if info else "SDC"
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
        msc_label = f"MSC ({info.msc_name})" if info else "MSC"
        msc_w = self.build_constellation(
            self._msc, label=msc_label, max_pts=2000, scale=msc_scale, ref=msc_ref,
        )
        msc_w["id"] = "msc"
        widgets.append(msc_w)

        widgets.append(self._channel_response_widget(rx))
        widgets.append(self._impulse_response_widget(rx))
        return audio, widgets

    def _feed_audio(self, frame) -> None:
        """Hand the coded audio stream to the DRM audio decoder (created on demand)."""
        info = self.rx.sdc_info.audio
        if not info:
            return
        sid = min(info)
        au = info[sid]
        mux = self.rx.sdc_info.mux
        text_bytes = 4 if au.text_flag else 0
        if mux and au.stream_id < len(mux.streams):
            len_a, len_b = mux.streams[au.stream_id]
        else:
            len_a, len_b = 0, 0
        raw_len = len_a + len_b
        stream_len = raw_len - text_bytes
        if stream_len <= 0:
            return
        if (
            self._audio_sid != sid
            or self._audio_config != au.config
            or self._audio_stream_len != stream_len
            or self._audio_len_a != len_a
        ):
            if self.audio is not None:
                self.audio.close()
            self.audio = drm_audio.create_drm_audio(au, stream_len, len_a, self.audio_rate)
            self._audio_config = au.config
            self._audio_sid = sid
            self._audio_stream_len = stream_len
            self._audio_len_a = len_a
            self._audio_next_index = None
        if self.audio is None or not self.audio.available:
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
                payload = msc_frame.streams[au.stream_id]
                if text_bytes and len(payload) >= text_bytes:
                    payload = payload[:-text_bytes]
                self.audio.push(payload)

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
    def _services_widget(rx: DrmReceiver) -> Dict[str, object]:
        if not rx.locked:
            return {"id": "label", "type": "text", "label": "Service", "value": "--"}
        si = rx.sdc_info
        fac_map = rx.fac_services
        sids = sorted(set(si.labels) | set(si.audio) | set(si.data) | set(fac_map))
        if not sids:
            return {"id": "label", "type": "text", "label": "Service", "value": "--"}
        mux = si.mux
        lines: List[str] = []
        for sid in sids:
            fac = fac_map.get(sid)
            name = si.labels.get(sid, "").strip() or f"Service {sid}"
            pty = ""
            if sid in si.audio:
                au = si.audio[sid]
                kind = au.coding
                stream_id = au.stream_id
                if fac is not None:
                    pty = fac.programme_type_name
            elif sid in si.data:
                da = si.data[sid]
                app = da.app_name or (fac.data_app_name if fac is not None else "")
                kind = f"Data ({app})" if app else ("Data (pkt)" if da.packet_mode else "Data")
                stream_id = da.stream_id
            elif fac is not None:
                app = fac.data_app_name
                kind = f"Data ({app})" if (fac.is_data and app) else ("Data" if fac.is_data else "Audio")
                pty = fac.programme_type_name
                stream_id = -1
            else:
                kind = "Service"
                stream_id = -1
            parts = [name, kind]
            if mux is not None and 0 <= stream_id < len(mux.streams):
                a, b = mux.streams[stream_id]
                kbps = (a + b) * 8 / 0.4 / 1000.0
                parts.append(f"{kbps:.1f} kbps")
            if pty:
                parts.append(pty)
            lang_name = fac.language_name if (fac is not None and fac.language != 0) else ""
            lc = si.lang_country.get(sid)
            if lc is not None:
                iso_lang, country = lc
                if lang_name and country:
                    parts.append(f"{lang_name} ({country})")
                elif lang_name:
                    parts.append(lang_name)
                elif iso_lang and country:
                    parts.append(f"{iso_lang} ({country})")
                elif iso_lang or country:
                    parts.append(iso_lang or country)
            elif lang_name:
                parts.append(lang_name)
            if fac is not None and fac.ca_indication:
                parts.append("CA")
            lines.append(" · ".join(parts))
        return {"id": "label", "type": "text", "label": "Service", "value": chr(10).join(lines)}

    @staticmethod
    def _audio_badge(rx: DrmReceiver, decoder=None) -> Dict[str, object]:
        audio = rx.sdc_info.audio if rx.locked else {}
        if not audio:
            return {"id": "audio", "type": "badge", "label": "Audio", "value": "--", "tone": "neutral"}
        au = audio[min(audio)]
        rate = au.sample_rate
        value = " · ".join([au.coding, au.mode, f"{rate / 1000:g} kHz" if rate else "rate ?"])
        if au.opus_extension or au.coding_code in (0, 3):
            if decoder is not None and decoder.available:
                if decoder.frames == 0:
                    return {"id": "audio", "type": "badge", "label": "Audio",
                            "value": f"{value} · waiting", "tone": "info"}
                return {"id": "audio", "type": "badge", "label": "Audio",
                        "value": value, "tone": "ok"}
            return {"id": "audio", "type": "badge", "label": "Audio",
                    "value": f"{value} · no decoder", "tone": "warn"}
        return {"id": "audio", "type": "badge", "label": "Audio", "value": value, "tone": "info"}

    @staticmethod
    def _msc_dec_metric(rx: DrmReceiver) -> Dict[str, object]:
        have = rx.locked and rx.msc_ok > 0
        return {
            "id": "msc_dec",
            "type": "metric",
            "label": "MSC",
            "format": "si_bytes",
            "value": int(rx.msc_bytes) if have else "--",
            "unit": f"BER {rx.msc_ber:.3f}" if have else "",
        }

    def _channel_response_widget(self, rx: DrmReceiver) -> Dict[str, object]:
        y_min, y_max = -30.0, 8.0
        n_bins = 160
        g = rx.grid
        h = rx.channel_h
        if rx.locked and g is not None and h is not None and h.size >= 2:
            mag = np.abs(h).astype(np.float64, copy=False)
            ref = max(float(np.sqrt(np.mean(mag * mag))), 1e-12)
            rel = mag / ref
            if rel.size != n_bins:
                rel = np.interp(np.linspace(0.0, rel.size - 1.0, n_bins), np.arange(rel.size), rel)
            vals = (20.0 * np.log10(rel + 1e-9)).astype(np.float32)
            x_min = round(float(g.kmin * g.spacing) / 1000.0, 2)
            x_max = round(float(g.kmax * g.spacing) / 1000.0, 2)
        else:
            half_khz = round(0.5 * self.bw / 1000.0, 2)
            x_min, x_max = -half_khz, half_khz
            vals = np.full(n_bins, y_min, dtype=np.float32)
        if self._ch_resp_smooth is not None and self._ch_resp_smooth.shape == vals.shape:
            vals = (0.5 * self._ch_resp_smooth + 0.5 * vals).astype(np.float32)
        self._ch_resp_smooth = vals
        return {
            "id": "channel_resp",
            "type": "spectrum",
            "label": "Channel response",
            "data": vals,
            "x_min": x_min,
            "x_max": x_max,
            "x_unit": "kHz",
            "y_min": y_min,
            "y_max": y_max,
            "y_unit": "dB",
            "markers": [{"x": 0.0, "label": "0", "color": "rgba(148, 163, 184, 0.45)"}],
        }

    def _impulse_response_widget(self, rx: DrmReceiver) -> Dict[str, object]:
        y_min, y_max = -40.0, 2.0
        g = rx.grid
        h = rx.channel_h
        if rx.locked and g is not None and h is not None and h.size >= 2:
            full = np.zeros(g.N, dtype=np.complex128)
            full[g.k % g.N] = h
            ir = np.fft.ifft(full)
            pre = min(g.N // 4, max(24, g.Tg // 2))
            post = min(g.N // 2, max(64, int(1.5 * g.Tg)))
            ir_win = np.abs(np.concatenate([ir[-pre:], ir[:post]]))
            peak = max(float(np.max(ir_win)), 1e-12)
            vals = (20.0 * np.log10(ir_win / peak + 1e-9)).astype(np.float32)
            fw = float(getattr(rx, "fw", FW))
            x_min = round(-pre / fw * 1000.0, 2)
            x_max = round((post - 1) / fw * 1000.0, 2)
            tg_ms = round(g.Tg / fw * 1000.0, 2)
            markers = [
                {"x": 0.0, "label": "0", "color": "rgba(148, 163, 184, 0.45)"},
                {"x": tg_ms, "label": "Tg", "color": "rgba(250, 204, 21, 0.55)"},
            ]
        else:
            x_min, x_max = -1.33, 4.0
            vals = np.full(128, y_min, dtype=np.float32)
            markers = [{"x": 0.0, "label": "0", "color": "rgba(148, 163, 184, 0.45)"}]
        if self._ir_resp_smooth is not None and self._ir_resp_smooth.shape == vals.shape:
            vals = (0.5 * self._ir_resp_smooth + 0.5 * vals).astype(np.float32)
        self._ir_resp_smooth = vals
        return {
            "id": "impulse_resp",
            "type": "spectrum",
            "label": "Impulse response",
            "data": vals,
            "x_min": x_min,
            "x_max": x_max,
            "x_unit": "ms",
            "y_min": y_min,
            "y_max": y_max,
            "y_unit": "dB",
            "markers": markers,
        }

    @staticmethod
    def _text_badge(rx: DrmReceiver) -> Dict[str, object]:
        msg = rx.text.text if rx.locked else ""
        line = " / ".join(p.strip() for p in msg.replace("\r", "").split("\n") if p.strip()) if msg else ""
        if not line:
            return {"id": "text", "type": "badge", "label": "Text", "value": "--", "tone": "neutral"}
        return {"id": "text", "type": "badge", "label": "Text", "value": line, "tone": "ok"}
