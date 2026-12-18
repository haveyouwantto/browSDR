"""Streaming DSP for browSDR.

Everything here is stateful across blocks and block-size independent, so it can
be fed whatever chunk the hardware thread delivers.

Receive path::

    IQ (fs) -> NCO (tuning offset) -> multi-stage decimation -> channel rate
            -> BaseDecoder plugin -> 48 kHz float32 audio

The spectrum path (crop / zoom) is separate and stateless.
"""

from __future__ import annotations

import json
import os
import struct
import threading
import time
import zlib
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

from decoders import (  # noqa: F401 - re-exported / plugin registry
    MODES,
    BaseDecoder,
    DecoderContext,
    create_decoder,
    get_decoder_class,
)
from decoders.common import (  # noqa: F401 - re-exported for callers
    AUDIO_FS,
    AudioAgc,
    BandpassFirDecimator,
    DcBlocker,
    Decimator,
    FirDecimator,
    LinearResampler,
    MultiFirDecimator,
    Nco,
    Squelch,
    collect_filter_designs,
    lowpass,
    steep_lowpass,
)

# ---------------------------------------------------------------------------
# FFT backend
# ---------------------------------------------------------------------------

try:  # pragma: no cover - depends on the host
    import pyfftw

    pyfftw.interfaces.cache.enable()
    pyfftw.interfaces.cache.set_keepalive_time(5.0)
    from pyfftw.interfaces.numpy_fft import fft as _fft

    FFTW_AVAILABLE = True
except Exception:  # noqa: BLE001
    from numpy.fft import fft as _fft

    FFTW_AVAILABLE = False


def fft_1d(x: np.ndarray) -> np.ndarray:
    if FFTW_AVAILABLE:
        try:
            return _fft(x, threads=1, overwrite_input=False)
        except Exception:  # noqa: BLE001
            return np.fft.fft(x)
    return np.fft.fft(x)


# ---------------------------------------------------------------------------
# audio post-processing
# ---------------------------------------------------------------------------


class WienerDenoiser:
    """Streaming Wiener (spectral) denoiser for demodulated audio.

    Decision-directed a-priori SNR estimation plus a minimum-statistics noise
    floor (a rolling low percentile of the power spectrum).  The transform is
    a 50 % overlap-add STFT, so it works on whatever block size the
    demodulator produces and adds only ``frame - hop`` samples of latency.

    Stereo input uses a single gain mask for both channels, which keeps the
    stereo image intact (independent masks would shift the L/R balance).
    """

    def __init__(
        self,
        fs: float = AUDIO_FS,
        frame: int = 1024,
        hop: Optional[int] = None,
        strength: float = 1.0,
        noise_window: float = 1.0,
        percentile: float = 25.0,
    ):
        self.fs = float(fs)
        self.frame = int(max(64, frame))
        self.hop = int(hop if hop is not None else self.frame // 2)
        if self.hop <= 0 or self.hop > self.frame:
            self.hop = self.frame // 2
        self.strength = float(np.clip(strength, 0.0, 1.0))
        self.window = np.sqrt(
            signal.windows.hann(self.frame, sym=False)
        ).astype(np.float32)
        self.noise_frames = int(
            np.clip(round(float(noise_window) * self.fs / self.hop), 8, 256)
        )
        self.noise_percentile = float(np.clip(percentile, 1.0, 50.0))
        self.noise_update_every = max(1, self.noise_frames // 8)
        self.dd_alpha = 0.98
        self.gain_smooth = 0.5
        self.gain_floor = 0.10
        self.reset()

    def reset(self, channels: Optional[int] = None) -> None:
        self._channels = channels
        self._in = None
        self._out = None
        self._noise = None
        self._hist = None
        self._hist_pos = 0
        self._hist_count = 0
        self._since_noise = 0
        self._gain_prev = None
        self._gamma_prev = None

    def _prepare(self, channels: int, bins: int) -> None:
        self._channels = channels
        self._in = np.zeros((channels, self.frame - self.hop), dtype=np.float32)
        self._out = np.zeros((channels, self.frame), dtype=np.float32)
        self._gain_prev = np.ones(bins, dtype=np.float32)
        self._gamma_prev = np.ones(bins, dtype=np.float32)
        self._hist = None
        self._noise = None

    def _median_noise(self, est: np.ndarray) -> np.ndarray:
        if est.size < 9:
            return est
        pad = 4
        padded = np.pad(est, (pad, pad), mode="edge")
        view = np.lib.stride_tricks.sliding_window_view(padded, 9)
        return np.median(view, axis=-1).astype(np.float32)

    def _gain(self, power: np.ndarray, strength: float) -> np.ndarray:
        bins = power.size
        if self._hist is None:
            self._hist = np.empty((self.noise_frames, bins), dtype=np.float32)
            self._hist[:] = power
            self._hist_count = self.noise_frames
            self._noise = self._median_noise(power.copy())
        else:
            self._hist[self._hist_pos] = power
            self._hist_pos = (self._hist_pos + 1) % self.noise_frames
            self._hist_count = min(self._hist_count + 1, self.noise_frames)
            self._since_noise += 1
            if self._since_noise >= self.noise_update_every:
                self._since_noise = 0
                est = np.percentile(
                    self._hist[: self._hist_count], self.noise_percentile, axis=0
                ).astype(np.float32)
                est = self._median_noise(est)
                self._noise = 0.8 * self._noise + 0.2 * est

        noise = self._noise + 1e-12
        gamma = power / noise
        xi = (
            self.dd_alpha * self._gain_prev * self._gain_prev * self._gamma_prev
            + (1.0 - self.dd_alpha) * np.maximum(gamma - 1.0, 0.0)
        )
        gain = xi / (1.0 + xi)

        if bins > 2:
            smoothed = gain.copy()
            smoothed[1:-1] = 0.15 * gain[:-2] + 0.7 * gain[1:-1] + 0.15 * gain[2:]
            gain = smoothed
        gain = self.gain_smooth * gain + (1.0 - self.gain_smooth) * self._gain_prev
        gain = np.maximum(gain, self.gain_floor)

        s = float(np.clip(strength, 0.0, 1.0))
        if s <= 0.0:
            out_gain = np.ones_like(gain)
        elif s >= 1.0:
            out_gain = gain
        else:
            out_gain = np.power(gain, np.float32(s))
        self._gain_prev = gain.astype(np.float32)
        self._gamma_prev = gamma.astype(np.float32)
        return out_gain.astype(np.float32)

    def process(self, x: np.ndarray, strength: Optional[float] = None) -> np.ndarray:
        x = np.asarray(x, dtype=np.float32)
        if x.size == 0:
            return x
        mono = x.ndim == 1
        if mono:
            data = x[None, :]
        elif x.ndim == 2:
            data = x.T
        else:
            return x

        channels = data.shape[0]
        bins = self.frame // 2 + 1
        if self._channels != channels or self._in is None:
            self._prepare(channels, bins)

        buf = np.concatenate((self._in, data), axis=1)
        n_frames = (buf.shape[1] - self.frame) // self.hop + 1
        if n_frames <= 0:
            self._in = buf
            return np.zeros((0,) if mono else (0, channels), dtype=np.float32)

        s = self.strength if strength is None else float(np.clip(strength, 0.0, 1.0))
        pieces = []
        for i in range(n_frames):
            start = i * self.hop
            frame = buf[:, start:start + self.frame] * self.window
            spec = np.fft.rfft(frame, axis=-1)
            power = np.mean(spec.real * spec.real + spec.imag * spec.imag, axis=0)
            gain = self._gain(power, s)
            y = np.fft.irfft(spec * gain, n=self.frame, axis=-1) * self.window
            self._out += y
            pieces.append(self._out[:, : self.hop].copy())
            self._out[:, : self.frame - self.hop] = self._out[:, self.hop:]
            self._out[:, self.frame - self.hop:] = 0.0

        self._in = buf[:, n_frames * self.hop:].copy()
        out = np.concatenate(pieces, axis=1)
        return out[0] if mono else out.T.copy()


# ---------------------------------------------------------------------------
# demodulator host (front-end mixer/decimator + pluggable BaseDecoder)
# ---------------------------------------------------------------------------


class Demodulator:
    """Per-client receiver chain delegating mode DSP to a :class:`BaseDecoder`."""

    DIAG_INTERVAL = 0.08
    _SCHEMA_KEYS = (
        "id", "type", "label", "unit", "format", "min", "max", "axes", "ref",
        "x_min", "x_max", "x_unit", "y_min", "y_max", "y_unit",
        "markers", "mono", "max_lines",
    )

    def __init__(self, fs: float, audio_fs: int = AUDIO_FS):
        self.fs = float(fs)
        self.audio_fs = int(audio_fs)
        self.out_fs = int(audio_fs)
        self._key: Optional[Tuple] = None
        self._chain_key: Optional[Tuple] = None
        self._bp_stage: Optional[BandpassFirDecimator] = None
        self.mixer: Optional[Nco] = None
        self.mode = "AM"
        self.bw = 6000.0
        self.f_offset = 0.0
        #: hardware tuning, only used by data-only decoders
        self.center_freq = 0.0
        self.usable_bw = self.fs
        self.ch_rate = self.fs
        self._stereo_enabled = True

        #: server-side squelch (channel power gate); RAW never uses it
        self.squelch = Squelch()
        self.squelch_enabled = False
        self.squelch_threshold = -70.0

        self._diag_until: float = 0.0
        self._diag_last_ts: float = 0.0
        self._diag_seq: int = 0
        self._diag_payload: Optional[Dict[str, object]] = None
        self._diag_lock = threading.Lock()

        self.decoder: BaseDecoder
        self.filter_chain = ()
        self._build("AM", 6000.0, 0.0)
        self._chain_key = ("AM", 6000.0, self.fs)
        self._key = ("AM", 6000.0, 0.0)

    @property
    def stereo_enabled(self) -> bool:
        return self._stereo_enabled

    @stereo_enabled.setter
    def stereo_enabled(self, value: bool) -> None:
        self._stereo_enabled = bool(value)
        if hasattr(self, "decoder") and self.decoder is not None:
            self.decoder.stereo_enabled = self._stereo_enabled

    @property
    def stereo(self) -> bool:
        return bool(getattr(self.decoder, "stereo", False))

    @property
    def _pilot_amp(self) -> float:
        return float(getattr(self.decoder, "pilot_amp", 0.0))

    @property
    def audio_agc(self) -> Optional[AudioAgc]:
        return getattr(self.decoder, "audio_agc", None)

    # -- pipeline construction -------------------------------------------
    def configure(
        self, mode: str, bw: float, f_offset: float, fs: Optional[float] = None
    ) -> bool:
        mode = (mode or "AM").upper()
        if mode not in MODES:
            mode = "AM"
        bw = float(max(100.0, bw))
        f_offset = float(f_offset)
        if fs is not None and float(fs) != self.fs:
            self.fs = float(fs)
            self._key = None
            self._chain_key = None
        chain_key = (mode, round(bw, 3), self.fs)
        key = (mode, round(bw, 3), round(f_offset, 1))
        if chain_key != self._chain_key:
            self._build(mode, bw, f_offset)
            self._chain_key = chain_key
            self._key = key
            return True
        if key != self._key:
            self.f_offset = f_offset
            if self._bp_stage is not None:
                self._bp_stage.set_freq(f_offset)
            elif self.mixer is not None:
                self.mixer.freq = f_offset
            self._key = key
        return False

    @staticmethod
    def output_rate(
        mode: str, bw: float, fs: float, audio_fs: int = AUDIO_FS
    ) -> int:
        cls = get_decoder_class(mode)
        return cls.output_rate((mode or "AM").upper(), float(bw), float(fs), int(audio_fs))

    def _build(self, mode: str, bw: float, f_offset: float) -> None:
        with collect_filter_designs() as entries:
            self._build_chain(mode, bw, f_offset)
        self.filter_chain = tuple(entries)

    def _build_chain(self, mode: str, bw: float, f_offset: float) -> None:
        self.mode = mode
        self.bw = bw
        self.f_offset = f_offset

        decoder_cls = get_decoder_class(mode)
        if decoder_cls.data_only:
            self._build_data(mode, bw, decoder_cls)
            return
        self.out_fs = decoder_cls.output_rate(mode, bw, self.fs, self.audio_fs)

        decim = decoder_cls.select_decim(mode, bw, self.fs, self.audio_fs)
        self.decim = decim
        self.ch_rate = self.fs / decim

        passband = decoder_cls.passband_for(mode, bw, self.ch_rate)
        edges = decoder_cls.channel_edges(mode, bw, self.ch_rate, self.out_fs)
        self.channel_lpf = (
            steep_lowpass(self.ch_rate, edges[0], edges[1], atten=70.0)
            if edges is not None
            else None
        )

        self.decimator = decoder_cls.build_decimator(mode, self.fs, decim, passband, bw)
        if isinstance(self.decimator, BandpassFirDecimator):
            self._bp_stage = self.decimator
            self._bp_stage.set_freq(f_offset)
            self.mixer = None
        elif (
            isinstance(self.decimator, MultiFirDecimator)
            and self.decimator.stages
            and isinstance(self.decimator.stages[0], BandpassFirDecimator)
        ):
            self._bp_stage = self.decimator.stages[0]
            self._bp_stage.set_freq(f_offset)
            self.mixer = None
        else:
            self._bp_stage = None
            self.mixer = Nco(self.fs, f_offset)

        self.audio_decim = max(1, int(self.ch_rate // self.audio_fs))
        self.ad1 = 1
        for f in (5, 4, 3, 2):
            if self.audio_decim % f == 0:
                self.ad1 = f
                break
        if self.ad1 == 1:
            self.ad1 = self.audio_decim
        self.ad2 = self.audio_decim // self.ad1
        audio_rate = self.ch_rate / self.audio_decim

        ctx = DecoderContext(
            mode=mode,
            bw=bw,
            fs=self.fs,
            ch_rate=self.ch_rate,
            audio_fs=self.audio_fs,
            out_fs=self.out_fs,
            audio_decim=self.audio_decim,
            ad1=self.ad1,
            ad2=self.ad2,
            audio_rate=audio_rate,
            channel_lpf=self.channel_lpf,
            stereo_enabled=self._stereo_enabled,
        )
        self._install(create_decoder(ctx))

    def _install(self, decoder: BaseDecoder) -> None:
        old_dec = getattr(self, "decoder", None)
        self.decoder = decoder
        if old_dec is not None and old_dec is not self.decoder:
            try:
                old_dec.close()
            except Exception:  # noqa: BLE001
                pass

        with self._diag_lock:
            self._diag_payload = None

    def _build_data(self, mode: str, bw: float, decoder_cls) -> None:
        """No mixer or decimator: the decoder sees the capture at full rate."""
        self.out_fs = self.audio_fs
        self.decim, self.ch_rate = 1, self.fs
        self.mixer = self._bp_stage = self.decimator = self.channel_lpf = None
        self.audio_decim = self.ad1 = self.ad2 = 1
        self._install(create_decoder(DecoderContext(
            mode=mode, bw=bw, fs=self.fs, ch_rate=self.fs, audio_fs=self.audio_fs,
            out_fs=self.audio_fs, audio_decim=1, ad1=1, ad2=1,
            audio_rate=self.audio_fs, channel_lpf=None,
        )))

    def _process_data(self, chunks) -> np.ndarray:
        now = time.monotonic()
        diag_active = now < self._diag_until
        diag_due = diag_active and (now - self._diag_last_ts) >= self.DIAG_INTERVAL
        dec = self.decoder
        dec.diag_active = diag_active
        dec.center_freq, dec.usable_bw = self.center_freq, self.usable_bw
        parts, widgets = [], None
        for i, ch in enumerate(chunks):
            audio, w = dec.process(ch, capture_diag=diag_due and i == len(chunks) - 1)
            parts.append(audio)
            widgets = w if w is not None else widgets
        if widgets is not None:
            self._diag_last_ts = time.monotonic()
            self._capture_diag_commit(self.mode, widgets)
        return np.concatenate(parts) if parts else np.zeros(0, dtype=np.float32)

    def reset(self) -> None:
        self._key = None
        self._chain_key = None
        self._build(self.mode, self.bw, self.f_offset)

    def close(self) -> None:
        self.disable_diagnostics()
        dec = getattr(self, "decoder", None)
        if dec is not None:
            try:
                dec.close()
            except Exception:  # noqa: BLE001
                pass
        with self._diag_lock:
            self._diag_payload = None

    # -- squelch -----------------------------------------------------------
    def configure_squelch(self, enabled: bool, threshold_db: float) -> None:
        """Apply the client's squelch settings (cheap; safe to call per block)."""
        enabled = bool(enabled) and self.mode != "RAW"
        if not enabled and self.squelch_enabled:
            self.squelch.reset()
        self.squelch_enabled = enabled
        self.squelch_threshold = float(threshold_db)

    @property
    def squelch_level_db(self) -> Optional[float]:
        return self.squelch.level_db

    @property
    def squelch_open(self) -> bool:
        return bool(self.squelch.open)

    def _apply_squelch(self, y: np.ndarray, audio: np.ndarray) -> np.ndarray:
        """Gate ``audio`` on the channel power, ramping so the mute never clicks."""
        sq = self.squelch
        if not self.squelch_enabled:
            return audio
        sq.update(y)
        target = 1.0 if sq.gate(self.squelch_threshold) else 0.0
        if audio.size == 0:
            return audio
        if target == 1.0 and sq.gain >= 0.999:
            sq.gain = 1.0
            return audio
        if target == 0.0 and sq.gain <= 0.001:
            sq.gain = 0.0
            return np.zeros_like(audio)
        ramp = np.linspace(sq.gain, target, audio.shape[0], dtype=np.float32)
        sq.gain = target
        if audio.ndim == 1:
            return (audio * ramp).astype(np.float32, copy=False)
        return (audio * ramp[:, None]).astype(np.float32, copy=False)

    # -- main entry point -------------------------------------------------
    def process(self, x: np.ndarray) -> np.ndarray:
        """Consume a block of complex baseband, return float32 audio."""
        if x.size == 0:
            return np.zeros(0, dtype=np.float32)
        if self.decoder.data_only:
            return self._process_data((x,))
        y = self.mixer.process(x) if self.mixer is not None else x
        y = self.decimator.process(y)
        if y.size == 0:
            return np.zeros(0, dtype=np.float32)

        now = time.monotonic()
        diag_active = now < self._diag_until
        diag_due = diag_active and (now - self._diag_last_ts) >= self.DIAG_INTERVAL
        self.decoder.diag_active = diag_active
        audio, widgets = self.decoder.process(y, capture_diag=diag_due)
        if self.squelch_enabled:
            audio = self._apply_squelch(y, audio)
        out = np.nan_to_num(audio, nan=0.0, posinf=0.0, neginf=0.0)
        if diag_due and widgets is not None:
            self._diag_last_ts = time.monotonic()
            self._capture_diag_commit(self.mode, widgets)
        return out

    def process_chunks(self, chunks: Tuple[np.ndarray, ...] | List[np.ndarray]) -> np.ndarray:
        """Consume one or two contiguous slices without concatenating at input rate."""
        if self.decoder.data_only:
            return self._process_data(chunks)
        if len(chunks) == 1:
            return self.process(chunks[0])
        parts = []
        for ch in chunks:
            if ch.size == 0:
                continue
            y = self.mixer.process(ch) if self.mixer is not None else ch
            y = self.decimator.process(y)
            if y.size:
                parts.append(y)
        if not parts:
            return np.zeros(0, dtype=np.float32)
        y = parts[0] if len(parts) == 1 else np.concatenate(parts)

        now = time.monotonic()
        diag_active = now < self._diag_until
        diag_due = diag_active and (now - self._diag_last_ts) >= self.DIAG_INTERVAL
        self.decoder.diag_active = diag_active
        audio, widgets = self.decoder.process(y, capture_diag=diag_due)
        if self.squelch_enabled:
            audio = self._apply_squelch(y, audio)
        out = np.nan_to_num(audio, nan=0.0, posinf=0.0, neginf=0.0)
        if diag_due and widgets is not None:
            self._diag_last_ts = time.monotonic()
            self._capture_diag_commit(self.mode, widgets)
        return out

    # -- decoder telemetry ------------------------------------------------
    def enable_diagnostics(self, ttl: float = 2.0) -> None:
        self._diag_until = max(self._diag_until, time.monotonic() + float(ttl))

    def disable_diagnostics(self) -> None:
        self._diag_until = 0.0

    def _diag_due(self) -> bool:
        now = time.monotonic()
        return now < self._diag_until and (now - self._diag_last_ts) >= self.DIAG_INTERVAL

    @classmethod
    def _pack_diag(
        cls,
        mode: str,
        title: str,
        active: bool,
        seq: int,
        widgets: List[Dict[str, object]],
    ) -> Dict[str, object]:
        schema_widgets: List[Dict[str, object]] = []
        values: Dict[str, Dict[str, object]] = {}
        for idx, w in enumerate(widgets[:256]):
            wid = str(w.get("id") or f"w{idx}")
            sw = {k: w[k] for k in cls._SCHEMA_KEYS if k in w}
            sw["id"] = wid
            sw["slot"] = idx
            vw = {k: v for k, v in w.items() if k not in cls._SCHEMA_KEYS}
            schema_widgets.append(sw)
            values[wid] = vw

        schema_core = {
            "mode": mode,
            "title": title,
            "active": active,
            "widgets": schema_widgets,
        }
        raw = json.dumps(schema_core, sort_keys=True, separators=(",", ":")).encode("utf-8")
        schema_uid = zlib.crc32(raw) & 0xFFFFFFFF
        schema_id = f"{mode}:{int(active)}:{schema_uid:08x}"
        schema = dict(schema_core, schema_id=schema_id, schema_uid=schema_uid)
        data = {"schema_id": schema_id, "schema_uid": schema_uid, "values": values}
        return {
            "schema_id": schema_id,
            "schema_uid": schema_uid,
            "mode": mode,
            "active": active,
            "seq": seq,
            "schema": schema,
            "data": data,
            "widgets": widgets,
        }

    def _capture_diag_commit(self, mode: str, widgets: List[Dict[str, object]]) -> None:
        title = get_decoder_class(mode).title_for(mode)
        with self._diag_lock:
            self._diag_seq += 1
            self._diag_payload = self._pack_diag(mode, title, True, self._diag_seq, widgets)

    def diagnostics(
        self, mode: Optional[str] = None, bw: Optional[float] = None
    ) -> Dict[str, object]:
        cur_mode = (mode or self.mode).upper()
        cur_bw = float(bw if bw is not None else self.bw)
        with self._diag_lock:
            payload = self._diag_payload
            seq = self._diag_seq
        recent = (time.monotonic() - self._diag_last_ts) < 1.0
        if payload is not None and recent and payload.get("mode") == cur_mode:
            return payload
        bw_str = f"{cur_bw / 1000:.2f} kHz" if cur_bw >= 1000 else f"{cur_bw:.0f} Hz"
        title = get_decoder_class(cur_mode).title_for(cur_mode)
        return self._pack_diag(
            cur_mode,
            title,
            False,
            seq,
            [
                {"id": "state", "type": "badge", "label": "Decoder", "value": "IDLE", "tone": "neutral"},
                {"id": "bw", "type": "metric", "label": "Filter", "value": bw_str, "unit": ""},
                {"id": "hint", "type": "text", "label": "Status", "value": "Start audio to stream live decoder telemetry."},
            ],
        )


# ---------------------------------------------------------------------------
# spectrum
# ---------------------------------------------------------------------------


def encode_spectrum_db(db: np.ndarray) -> bytes:
    """Delta/varint encode a dB spectrum (wire format kept from the app)."""
    vals = np.clip(np.asarray(db, dtype=np.float32) * 10.0, -20000.0, 20000.0)
    vals = np.rint(vals).astype(np.int32)
    if vals.size == 0:
        return b""

    out = bytearray(struct.pack(">h", int(np.clip(vals[0], -32768, 32767))))
    if vals.size == 1:
        return bytes(out)

    deltas = np.diff(vals)
    np.clip(deltas, -16383, 16383, out=deltas)
    small = (deltas >= -64) & (deltas <= 63)

    counts = np.where(small, 1, 2)
    offsets = np.cumsum(counts) - counts
    hi = np.where(small, deltas & 0x7F, 0x80 | ((deltas >> 8) & 0x7F)).astype(np.uint8)
    lo = (deltas & 0xFF).astype(np.uint8)

    buf = np.empty(int(counts.sum()), dtype=np.uint8)
    buf[offsets] = hi
    big = ~small
    if big.any():
        buf[offsets[big] + 1] = lo[big]

    out += buf.tobytes()
    return bytes(out)


class SpectrumAnalyzer:
    """Stateless FFT for the waterfall / panadapter."""

    def __init__(self, fs: float):
        self.fs = float(fs)
        self._windows: Dict[int, np.ndarray] = {}
        self._decimators: Dict[int, Decimator] = {}
        self._inc: Optional[dict] = None     # incremental zoom state (see compute_from_ring)

    def _mix(self, seg: np.ndarray, freq: float) -> np.ndarray:
        n = seg.size
        if abs(freq) < 1e-3:
            return seg
        block = 1 << max(1, (n.bit_length() - 1) // 2)
        rows = n // block
        w = -2.0 * np.pi * freq / self.fs
        fine = np.exp(1j * w * np.arange(block, dtype=np.float64)).astype(np.complex64)
        out = np.empty(n, dtype=np.complex64)
        if rows:
            coarse = np.exp(
                1j * w * block * np.arange(rows + 1, dtype=np.float64)
            ).astype(np.complex64)
            head = out[: rows * block].reshape(rows, block)
            np.multiply(seg[: rows * block].reshape(rows, block), fine, out=head)
            np.multiply(head, coarse[:rows, None], out=head)
            tail_phase = coarse[rows]
        else:
            tail_phase = np.complex64(1.0)
        rest = n - rows * block
        if rest:
            out[rows * block:] = seg[rows * block:] * (fine[:rest] * tail_phase)
        return out

    def _window(self, n: int) -> np.ndarray:
        w = self._windows.get(n)
        if w is None:
            if len(self._windows) > 12:
                self._windows.clear()
            w = signal.windows.hann(n, sym=False).astype(np.float32)
            self._windows[n] = w
        return w

    def _decimator(self, m: int) -> Decimator:
        d = self._decimators.get(m)
        if d is None:
            if len(self._decimators) > 8:
                self._decimators.clear()
            d = Decimator(self.fs, m, passband=0.40 * self.fs / m)
            self._decimators[m] = d
        return d

    @staticmethod
    def input_size(width: int, zoom: float, max_size: int = 1 << 19) -> int:
        width = max(8, int(width))
        zoom = max(1.0, float(zoom))
        if zoom < 2.0:
            return int(min(max(width, width * zoom), max_size))
        m = max(2, int(round(zoom)))
        n = min(m * width, max_size)
        m = max(2, n // width)
        return m * width

    @staticmethod
    def _zoom_geometry(width: int, zoom: float, max_size: int) -> Tuple[int, int, int]:
        """(dec, n_fft, n_in) for zoom >= 2; identical to the stateless path."""
        n_in = SpectrumAnalyzer.input_size(width, zoom, max_size)
        m = max(2, int(round(zoom)))
        dec = int(round(m / 2))
        dec = max(1, min(dec, max(1, n_in // (2 * width))))
        n_fft = n_in // dec
        if n_fft < width:
            dec = max(1, n_in // width)
            n_fft = max(width, n_in // dec)
        return dec, n_fft, dec * n_fft

    def compute_from_ring(
        self, ring, width: int, zoom: float, f_offset: float,
        max_size: int = 1 << 19,
    ) -> Tuple[np.ndarray, float]:
        """Spectrum straight from a ring buffer, incremental for zoom >= 2.

        The stateless ``compute`` re-mixes and re-filters ``zoom * width`` raw
        samples every frame, although only ``fs / fps`` of them are new.  Here
        each raw sample is mixed + decimated exactly once; the decimated output
        is kept in a rolling ``n_fft`` buffer that is windowed and FFT'd per
        frame.  Cost scales with the *new* samples instead of with zoom.
        The state is rebuilt (one full-cost frame) when the view, zoom, width
        or ring changes, or when the reader falls more than ``n_in`` behind.
        """
        width = max(8, int(width))
        zoom = max(1.0, float(zoom))
        if zoom < 2.0:                       # cheap path: no decimation needed
            self._inc = None
            seg, _ = ring.latest(self.input_size(width, zoom, max_size))
            return self.compute(seg, width, zoom, f_offset)

        dec, n_fft, n_in = self._zoom_geometry(width, zoom, max_size)
        key = (id(ring), width, dec, n_fft, round(float(f_offset), 1))
        st = self._inc
        if st is None or st["key"] != key:
            st = self._inc = {
                "key": key,
                "nco": Nco(self.fs, float(f_offset)),
                "dec": Decimator(self.fs, dec, passband=0.40 * self.fs / dec)
                if dec > 1 else None,
                "hist": np.zeros(n_fft, dtype=np.complex64),
                "pos": None,
            }
        total = ring.total
        pos = st["pos"]
        if pos is None or pos > total or total - pos > n_in:
            pos = max(ring.oldest, total - n_in)      # (re)prime from the live edge
            st["nco"].reset()
            if st["dec"] is not None:
                st["dec"].reset()
        new, _ = ring.read(pos, total - pos)
        st["pos"] = pos + int(new.size)
        if new.size:
            y = st["nco"].process(new)
            if st["dec"] is not None:
                y = st["dec"].process(y)
            hist = st["hist"]
            if y.size >= n_fft:
                hist[:] = y[-n_fft:]
            elif y.size:
                hist[:-y.size] = hist[y.size:].copy()
                hist[-y.size:] = y
        if st["pos"] < 16:
            return np.full(width, -200.0, dtype=np.float32), self.fs

        window = self._window(n_fft)
        spec = np.fft.fftshift(np.abs(fft_1d(st["hist"] * window)))
        start = max(0, (spec.size - width) // 2)
        spec = spec[start:start + width]
        if spec.size != width:
            spec = np.pad(spec, (0, width - spec.size))
        db = 20.0 * np.log10(spec * (2.0 / max(float(window.sum()), 1.0)) + 1e-12)
        return db.astype(np.float32), float(self.fs * width / n_in)

    def compute(
        self, segment: np.ndarray, width: int, zoom: float, f_offset: float
    ) -> Tuple[np.ndarray, float]:
        width = max(8, int(width))
        zoom = max(1.0, float(zoom))
        n = int(segment.size)
        if n < 8:
            return np.full(width, -200.0, dtype=np.float32), self.fs

        if zoom < 2.0:
            n_in = int(min(max(width, width * zoom), n))
            dec = 1
        else:
            m = max(2, int(round(zoom)))
            n_in = min(m * width, n)
            dec = int(round(m / 2))
            dec = max(1, min(dec, max(1, n_in // (2 * width))))

        n_fft = n_in // dec
        if n_fft < width:
            dec = max(1, n_in // width)
            n_fft = max(width, n_in // dec)
        n_in = dec * n_fft

        mix = self._mix(segment[-n_in:], f_offset)
        if dec > 1:
            y = self._decimator(dec).process(mix, stateful=False)
            if y.size < n_fft:
                y = np.concatenate((y, np.zeros(n_fft - y.size, np.complex64)))
            elif y.size > n_fft:
                y = y[:n_fft]
        else:
            y = mix
        window = self._window(n_fft)
        spec = np.abs(fft_1d(y * window))
        win_sum = float(window.sum())
        span = self.fs * width / n_in

        spec = np.fft.fftshift(spec)
        start = (spec.size - width) // 2
        spec = spec[max(0, start):max(0, start) + width]
        if spec.size != width:
            spec = np.pad(spec, (0, max(0, width - spec.size)))[:width]
        db = 20.0 * np.log10(spec * (2.0 / max(win_sum, 1.0)) + 1e-12)
        return db.astype(np.float32), float(span)


# ---------------------------------------------------------------------------
# SLIP framing (bytes.replace runs at C speed, two passes)
# ---------------------------------------------------------------------------

_ESC_7D = b"\x7d\x5d"
_ESC_7E = b"\x7d\x5e"


def slip_frame(payload: bytes) -> bytes:
    return payload.replace(b"\x7d", _ESC_7D).replace(b"\x7e", _ESC_7E) + b"\x7e"


# ---------------------------------------------------------------------------
# binary decoder telemetry encoder (slot-indexed, zero JSON per frame)
# ---------------------------------------------------------------------------

_TONE_IDS = {"neutral": 0, "ok": 1, "warn": 2, "bad": 3, "info": 4}
# types that are only re-sent when their value changes
_SCALAR_TYPES = frozenset(("badge", "metric", "text", "meter", "table"))


def encode_decoder_schema(snap: Dict[str, object]) -> bytes:
    """Frame 0x01: ``[0x01][schema_uid: u32 LE][schema JSON UTF-8]``."""
    schema = snap["schema"]
    uid = int(snap["schema_uid"]) & 0xFFFFFFFF
    body = json.dumps(schema, separators=(",", ":")).encode("utf-8")
    return struct.pack("<BI", 0x01, uid) + body


def _eye_min_interval() -> float:
    try:
        fps = float(os.environ.get("BROWSDR_EYE_FPS", "2"))
    except ValueError:
        fps = 2.0
    return 1.0 / max(0.5, min(20.0, fps))


def _eye_ideal_signs(row: np.ndarray, points: int) -> int:
    q0 = max(0, min(points - 1, points // 4))
    q1 = max(q0, min(points - 1, (3 * points) // 4))
    return (1 if row[q0] >= 0 else 0) | (2 if row[q1] >= 0 else 0)


def _eye_ideal(points: int, signs: int) -> np.ndarray:
    half = points // 2
    ideal = np.empty(points, dtype=np.int16)
    ideal[:half] = 85 if (signs & 1) else -85
    ideal[half:] = 85 if (signs & 2) else -85
    return ideal


def _eye_delta_row(row: np.ndarray, points: int) -> bytes:
    """One row as residual from the ideal +/- square wave, or raw if needed."""
    row_i = np.asarray(row, dtype=np.int16)
    signs = _eye_ideal_signs(row_i, points)
    diff = row_i - _eye_ideal(points, signs)
    if np.any(np.abs(diff) > 127):
        return bytes([signs | 0x80]) + row_i.astype(np.int8).tobytes()
    return bytes([signs]) + diff.astype(np.int8).tobytes()


def _eye_incremental(eye: np.ndarray, prev: np.ndarray):
    traces, points = eye.shape
    if prev.shape != eye.shape or traces == 0:
        return []
    cur_i = eye.astype(np.int16)
    prev_i = prev.astype(np.int16)
    best_shift, best_err = 0, None
    for shift in range(0, max(1, traces // 2) + 1):
        overlap = traces - shift
        if overlap < max(1, traces // 2):
            continue
        err = float(np.mean(np.abs(cur_i[:overlap] - prev_i[shift:])))
        if best_err is None or err < best_err:
            best_shift, best_err = shift, err
    shift = best_shift
    overlap = traces - shift
    new_rows = eye[overlap:]
    patch_rows = [
        i for i in range(overlap)
        if int(np.max(np.abs(cur_i[i] - prev_i[i + shift]))) > 2
    ]
    raw = bytearray([shift, len(new_rows), len(patch_rows)])
    for row in new_rows:
        raw += row.astype(np.int8).tobytes()
    for i in patch_rows:
        raw += bytes([i]) + eye[i].astype(np.int8).tobytes()
    delta = bytearray([shift, len(new_rows), len(patch_rows)])
    for row in new_rows:
        delta += _eye_delta_row(row, points)
    for i in patch_rows:
        delta += bytes([i]) + _eye_delta_row(eye[i], points)
    return [(2, bytes(raw)), (3, bytes(delta))]


def _encode_eye(eye: np.ndarray, prev: np.ndarray | None):
    """Return (mode, payload); choose the smallest zlib-compressed candidate."""
    traces, points = eye.shape
    candidates = []
    if traces == 0:
        candidates.append((0, b""))
    else:
        candidates.append((0, eye.tobytes()))
        candidates.append((1, b"".join(_eye_delta_row(row, points) for row in eye)))
        if prev is not None:
            candidates.extend(_eye_incremental(eye, prev))
    return min(candidates, key=lambda item: len(zlib.compress(item[1], 1)))


def encode_decoder_data(
    snap: Dict[str, object],
    prev_scalars: Optional[Dict[int, Dict[str, object]]] = None,
    send_full: bool = False,
) -> bytes:
    """Frame 0x02: ``[0x02][schema_uid: u32 LE]`` followed by sequential slot records."""
    schema = snap["schema"]
    values = snap["data"]["values"]
    uid = int(snap["schema_uid"]) & 0xFFFFFFFF
    out = bytearray(struct.pack("<BI", 0x02, uid))

    for sw in schema["widgets"]:
        slot = int(sw["slot"]) & 0xFF
        wtype = sw.get("type", "text")
        wid = sw["id"]
        val = values.get(wid) or {}

        if prev_scalars is not None and wtype in _SCALAR_TYPES:
            if prev_scalars.get(slot) == val:
                continue
            prev_scalars[slot] = dict(val)

        if wtype in ("badge", "metric"):
            tone_id = _TONE_IDS.get(str(val.get("tone", "neutral")), 0)
            raw_s = str(val.get("value", "")).encode("utf-8")[:255]
            out += struct.pack("<BBB", slot, tone_id, len(raw_s))
            out += raw_s
        elif wtype == "meter":
            tone_id = _TONE_IDS.get(str(val.get("tone", "info")), 4)
            fval = float(val.get("value", 0.0))
            disp = str(val.get("display", "")).encode("utf-8")[:255]
            out += struct.pack("<BBfB", slot, tone_id, fval, len(disp))
            out += disp
        elif wtype == "eye":
            eye = np.ascontiguousarray(val.get("eye", np.zeros((0, 0))), dtype=np.int8)
            if eye.ndim != 2:
                eye = np.zeros((0, 0), dtype=np.int8)
            traces, points = eye.shape
            now = time.monotonic()
            prev_eye = None
            stored = prev_scalars.get(slot) if prev_scalars is not None else None
            if not send_full and isinstance(stored, dict):
                last = stored.get("eye_time")
                if last is not None and now - last < _eye_min_interval():
                    continue                # throttle: keep the last sent eye
                candidate = stored.get("eye")
                if isinstance(candidate, np.ndarray) and candidate.ndim == 2:
                    prev_eye = candidate
            mode, payload = _encode_eye(eye, prev_eye)
            if prev_scalars is not None:
                prev_scalars[slot] = {"eye": eye.copy(), "eye_time": now}
            if mode == 2 and payload == b"\x00\x00\x00":
                continue                    # unchanged: no eye record at all
            out += struct.pack("<BBHH", slot, mode, traces, points)
            out += payload
        elif wtype == "table":
            table = {"columns": val.get("columns", []), "rows": val.get("rows", [])}
            raw_s = json.dumps(table, separators=(",", ":")).encode("utf-8")
            out += struct.pack("<BI", slot, len(raw_s))
            out += raw_s
        elif wtype == "constellation":
            scale = float(val.get("scale", 1.0) or 1.0)
            q_raw = val.get("q")
            if q_raw is not None:
                q = np.ascontiguousarray(q_raw, dtype=np.int8)
            else:
                pts = np.asarray(val.get("points") or [], dtype=np.float32)
                if pts.ndim == 2 and pts.shape[0] > 0:
                    q = np.rint(
                        np.clip((pts[:, :2] / scale) * 127.0, -127.0, 127.0)
                    ).astype(np.int8)
                else:
                    q = np.zeros((0, 2), dtype=np.int8)
            if q.ndim == 2 and q.shape[0] > 0:
                n_pts = min(int(q.shape[0]), 65535)
                out += struct.pack("<BfH", slot, scale, n_pts)
                out += np.ascontiguousarray(q[:n_pts, :2]).tobytes()
            else:
                out += struct.pack("<BfH", slot, scale, 0)
            grid = int(val.get("grid") or 0)
            dens_raw = val.get("density")
            if grid > 0 and dens_raw is not None:
                dens = np.ascontiguousarray(dens_raw, dtype=np.uint8).ravel()
                need = grid * grid
                if dens.size >= need:
                    out += struct.pack("<B", grid & 0xFF)
                    out += dens[:need].tobytes()
                else:
                    out += b"\x00"
            else:
                out += b"\x00"
        elif wtype == "spectrum":
            raw_data = val.get("data")
            arr = np.asarray(raw_data if raw_data is not None else (), dtype=np.float32)
            enc = encode_spectrum_db(arr)
            if len(enc) > 65535:
                enc = enc[:65535]
            out += struct.pack("<BH", slot, len(enc))
            out += enc
        elif wtype == "mltext_inc":
            if send_full:
                text_s = str(val.get("full") if val.get("full") is not None else val.get("value", ""))
                flags = 0x01
            else:
                cleared = bool(val.get("clear", False))
                text_s = str(val.get("value", ""))
                if not cleared and not text_s:
                    continue
                flags = 0x01 if cleared else 0x00
            raw_s = text_s.encode("utf-8")[-65535:] if len(text_s) > 65535 else text_s.encode("utf-8")
            if len(raw_s) > 65535:
                raw_s = raw_s[-65535:]
            out += struct.pack("<BBH", slot, flags, len(raw_s))
            out += raw_s
        else:  # text / fallback
            raw_s = str(val.get("value", "")).encode("utf-8")[:65535]
            out += struct.pack("<BH", slot, len(raw_s))
            out += raw_s

    return bytes(out)


def decoder_widgets_for_json(widgets: List[Dict[str, object]]) -> List[Dict[str, object]]:
    """Expand compact NumPy arrays in ``widgets`` only when JSON is requested."""
    out: List[Dict[str, object]] = []
    for w in widgets:
        item = dict(w)
        if "eye" in item:
            item["eye"] = np.asarray(item["eye"]).tolist()
        if "q" in item:
            q = np.asarray(item.pop("q"), dtype=np.int8)
            sc = float(item.get("scale", 1.0) or 1.0)
            item["points"] = np.round(q.astype(np.float32) * (sc / 127.0), 6).tolist()
        if "density" in item:
            dens = np.asarray(item.pop("density"), dtype=np.uint8)
            if dens.size > 0:
                item["density"] = dens.tolist()
            else:
                item.pop("grid", None)
        if "data" in item and isinstance(item["data"], np.ndarray):
            item["data"] = [round(float(v), 1) for v in item["data"]]
        if item.get("type") == "mltext_inc":
            item["value"] = str(item.pop("full", item.get("value", "")))
            item.pop("clear", None)
        out.append(item)
    return out
