"""CW (Morse) narrow-band decoder with 700 Hz beat oscillator and adaptive WPM Morse decoding."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

from .base import BaseDecoder, DecoderContext
from .common import (
    AudioAgc,
    Decimator,
    IncrementalTextLog,
    LinearResampler,
    Nco,
    lowpass,
)

# ITU-R M.1677-1 International Morse Code + standard amateur prosigns/punctuation
_MORSE_TO_CHAR: Dict[str, str] = {
    ".-": "A",
    "-...": "B",
    "-.-.": "C",
    "-..": "D",
    ".": "E",
    "..-.": "F",
    "--.": "G",
    "....": "H",
    "..": "I",
    ".---": "J",
    "-.-": "K",
    ".-..": "L",
    "--": "M",
    "-.": "N",
    "---": "O",
    ".--.": "P",
    "--.-": "Q",
    ".-.": "R",
    "...": "S",
    "-": "T",
    "..-": "U",
    "...-": "V",
    ".--": "W",
    "-..-": "X",
    "-.--": "Y",
    "--..": "Z",
    "-----": "0",
    ".----": "1",
    "..---": "2",
    "...--": "3",
    "....-": "4",
    ".....": "5",
    "-....": "6",
    "--...": "7",
    "---..": "8",
    "----.": "9",
    ".-.-.-": ".",
    "--..--": ",",
    "..--..": "?",
    ".----.": "'",
    "-.-.--": "!",
    "-..-.": "/",
    "-.--.": "(",
    "-.--.-": ")",
    ".-...": "&",
    "---...": ":",
    "-.-.-.": ";",
    "-...-": "=",
    ".-.-.": "+",
    "-....-": "-",
    "..--.-": "_",
    ".-..-.": '"',
    "...-..-": "$",
    ".--.-.": "@",
    "...-.-": "<SK>",
    "-.-.-": "<KA>",
    "-...-.-": "<BK>",
}

_CHAR_TO_MORSE: Dict[str, str] = {
    ch: code for code, ch in _MORSE_TO_CHAR.items() if len(ch) == 1
}


def encode_morse(text: str) -> List[Tuple[int, int]]:
    """Encode ASCII ``text`` into ``[(state, units), ...]`` Morse keying intervals.

    ``state`` is ``1`` (key-down) or ``0`` (key-up); ``units`` is in dit lengths.
    """
    out: List[Tuple[int, int]] = []
    need_word_gap = False
    need_char_gap = False
    for ch in text.upper():
        if ch in (" ", chr(9), chr(13), chr(10)):
            if out and out[-1][0] == 1:
                need_word_gap = True
                need_char_gap = False
            continue
        code = _CHAR_TO_MORSE.get(ch)
        if not code:
            continue
        if need_word_gap:
            out.append((0, 7))
            need_word_gap = False
        elif need_char_gap:
            out.append((0, 3))
        for idx, sym in enumerate(code):
            if idx > 0:
                out.append((0, 1))
            out.append((1, 3 if sym == "-" else 1))
        need_char_gap = True
    if out:
        out.append((0, 7))
    return out


class CWDecoder(BaseDecoder):
    modes = ("CW",)
    titles = {"CW": "CW · Morse"}

    CW_FS = 2000.0
    ENV_DECIM = 4
    ENV_FS = 500.0  # 2.0 ms per envelope sample
    DT_MS = 1000.0 / ENV_FS
    MIN_PULSE_MS = 20.0  # <= 60 WPM
    AFC_LOOKAHEAD = 240  # 120 ms lookahead at 2000 Hz so first dit/dah isn't clipped

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        cutoff = max(150.0, min(0.75 * ctx.bw, 900.0))
        self.audio_lpf = lowpass(ctx.ch_rate, cutoff, order=4)
        self.cw_nco = Nco(ctx.ch_rate, -700.0)
        self.audio_agc = AudioAgc(target=0.5, attack=0.6, release=0.995)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)

        # Downsample channel baseband to 2000 Hz for AFC + narrowband envelope detection
        d1 = max(1, int(ctx.ch_rate // 4000.0))
        r1 = ctx.ch_rate / d1
        self._decim1: Optional[Decimator] = (
            Decimator(ctx.ch_rate, d1, passband=min(0.5 * ctx.bw + 150.0, 0.4 * r1))
            if d1 > 1
            else None
        )
        self._rs_cw = LinearResampler(r1, self.CW_FS)

        # AFC carrier tracker inside [-bw/2, +bw/2] with 120 ms lookahead FIFO
        self._afc_buf = np.zeros(0, dtype=np.complex64)
        self._cw_fifo = np.zeros(0, dtype=np.complex64)
        self._afc_win: Optional[np.ndarray] = None
        self._afc_cooldown: int = 0
        self._carrier_hz: float = 0.0
        self._carrier_hold_samples: int = 0
        self._carrier_present: bool = False
        self._peak_spec_pow: float = 0.0
        self._locked_peak_pow: float = 0.0
        self._fft_snr_db: Optional[float] = None

        # Ringing-free 49-tap Hann FIR (~61 Hz noise BW at 2000 Hz) + 10 ms post-env smoother
        self._nco_bb = Nco(self.CW_FS, 0.0)
        taps = np.hanning(51)[1:-1].astype(np.float32)
        taps /= np.sum(taps)
        self._env_taps = taps
        self._zi_bb: Optional[np.ndarray] = None
        self._env_phase: int = 0
        self._post_taps = np.full(5, 0.2, dtype=np.float32)
        self._zi_post: Optional[np.ndarray] = None

        # Envelope floor/peak & Schmitt slicer state (500 Hz)
        self._env_hist: List[float] = []
        self._env_floor: float = 0.0
        self._env_peak: float = 0.0
        self._floor_tick: int = 0
        self._key_down: bool = False
        self._state_down: bool = False
        self._dur_ms: float = 0.0
        self._debounce_cnt: int = 0
        self._long_key: bool = False
        self._char_flushed: bool = False
        self._word_flushed: bool = False
        self._idle_ms: float = 0.0

        # Adaptive WPM & Morse symbol state
        self._dot_ms: float = 60.0  # 20 WPM default
        self._calibrated: bool = False
        self._pulse_hist: List[float] = []
        self._gap_hist: List[float] = []
        self._startup_mode: bool = True
        self._startup_events: List[Tuple[str, float]] = []
        self._cur_sym: str = ""
        self._last_emitted: str = ""
        self.chars_ok: int = 0
        self.log = IncrementalTextLog(max_chars=8192, max_lines=200)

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

    def reset(self) -> None:
        super().reset()
        self.cw_nco.reset()
        if self._decim1 is not None:
            self._decim1.reset()
        self._rs_cw.reset()
        self._afc_buf = np.zeros(0, dtype=np.complex64)
        self._cw_fifo = np.zeros(0, dtype=np.complex64)
        self._afc_cooldown = 0
        self._carrier_hz = 0.0
        self._carrier_hold_samples = 0
        self._carrier_present = False
        self._peak_spec_pow = 0.0
        self._locked_peak_pow = 0.0
        self._fft_snr_db = None
        self._nco_bb.freq = 0.0
        self._nco_bb.reset()
        self._zi_bb = None
        self._env_phase = 0
        self._zi_post = None
        self._env_hist.clear()
        self._env_floor = 0.0
        self._env_peak = 0.0
        self._floor_tick = 0
        self._key_down = False
        self._state_down = False
        self._dur_ms = 0.0
        self._debounce_cnt = 0
        self._long_key = False
        self._char_flushed = False
        self._word_flushed = False
        self._idle_ms = 0.0
        self._dot_ms = 60.0
        self._calibrated = False
        self._pulse_hist.clear()
        self._gap_hist.clear()
        self._startup_mode = True
        self._startup_events.clear()
        self._cur_sym = ""
        self._last_emitted = ""
        self.chars_ok = 0
        self.log.reset()

    def _acquire_cw(self, z: np.ndarray) -> None:
        self._afc_buf = np.concatenate((self._afc_buf, z))[-1024:]
        self._afc_cooldown += int(z.size)
        step = 160 if self._carrier_present else 40
        if self._afc_buf.size < 128 or self._afc_cooldown < step:
            return
        self._afc_cooldown = 0

        buf = self._afc_buf
        if self._afc_win is None or self._afc_win.size != buf.size:
            self._afc_win = np.hanning(buf.size).astype(np.float32)
        nfft = 1024
        spec = np.abs(np.fft.fftshift(np.fft.fft(buf * self._afc_win, nfft))) ** 2
        freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / self.CW_FS))
        lim = max(45.0, 0.5 * self.bw)
        mask = np.abs(freqs) <= lim
        if not mask.any():
            return

        band = spec[mask]
        f_band = freqs[mask]
        idx = int(np.argmax(band))
        peak_pow = float(band[idx])
        self._peak_spec_pow = max(self._peak_spec_pow * 0.992, peak_pow)
        if peak_pow < max(1e-12, 1e-4 * self._peak_spec_pow):
            return

        sorted_band = np.sort(band)
        n_trim = max(1, int(0.75 * sorted_band.size))
        noise_bin = float(np.mean(sorted_band[:n_trim])) / 0.538 + 1e-16
        est_hz = float(f_band[idx])
        ratio = peak_pow / noise_bin

        if ratio < 20.0:
            self._fft_snr_db = float(
                np.clip(10.0 * np.log10(max(ratio - 1.0, 1e-3)) - 12.0, -5.0, 35.0)
            )
            return

        self._fft_snr_db = float(np.clip(10.0 * np.log10(max(ratio, 1.0)), 0.0, 35.0))
        hold_ms = max(900.0, min(2200.0, 10.0 * self._dot_ms))
        self._carrier_hold_samples = int(hold_ms / self.DT_MS)

        cur_mask = np.abs(f_band - self._carrier_hz) <= 12.0
        cur_pow = float(np.max(band[cur_mask])) if cur_mask.any() else 0.0
        delta = abs(est_hz - self._carrier_hz)

        if not self._carrier_present or self._idle_ms > 2500.0:
            self._locked_peak_pow = peak_pow
            if delta > 4.0:
                self._set_carrier(est_hz, reset_sym=False)
        elif delta <= 18.0:
            self._locked_peak_pow = max(0.85 * self._locked_peak_pow, cur_pow)
            if delta > 4.0:
                self._set_carrier(0.5 * self._carrier_hz + 0.5 * est_hz, reset_sym=False)
        elif peak_pow > 4.0 * max(self._locked_peak_pow, cur_pow):
            self._locked_peak_pow = peak_pow
            self._set_carrier(est_hz, reset_sym=delta > 25.0)

    def _set_carrier(self, freq_hz: float, reset_sym: bool) -> None:
        self._carrier_hz = float(freq_hz)
        self._nco_bb.freq = self._carrier_hz
        if reset_sym:
            self._cur_sym = ""
            self._startup_events.clear()
            self._startup_mode = True
            self._state_down = False
            self._key_down = False
            self._dur_ms = 0.0
            self._debounce_cnt = 0

    def _estimate_dot_ms(self) -> Optional[float]:
        if len(self._pulse_hist) < 2:
            return None
        arr = np.sort(np.asarray(self._pulse_hist[-12:], dtype=np.float64))
        if arr[-1] / max(arr[0], 1e-6) >= 1.95:
            # Find bimodal split minimizing truncated error to {d, 3*d}
            best_score = 1e18
            best_dot: Optional[float] = None
            for k in range(arr.size - 1):
                if arr[k + 1] / max(arr[k], 1e-6) < 1.55:
                    continue
                dit_c = float(np.median(arr[: k + 1]))
                dah_c = float(np.median(arr[k + 1 :]))
                ratio = dah_c / max(dit_c, 1e-6)
                if not (1.9 <= ratio <= 4.6):
                    continue
                cand = float(np.clip(0.55 * dit_c + 0.45 * (dah_c / 3.0), 22.0, 260.0))
                err_d = np.minimum(
                    np.abs(arr - cand) / cand,
                    np.abs(arr - 3.0 * cand) / (3.0 * cand),
                )
                score = float(np.sum(np.minimum(err_d, 0.45)))
                if score < best_score:
                    best_score = score
                    best_dot = cand
            if best_dot is not None:
                return best_dot

        med_p = float(np.median(arr))
        if len(self._gap_hist) >= 2:
            min_g = float(np.percentile(self._gap_hist[-16:], 25))
            if med_p > 2.1 * min_g:
                return float(np.clip(med_p / 3.0, 22.0, 260.0))
            return float(np.clip(med_p, 22.0, 260.0))
        return None

    def _update_dot_ms(self) -> None:
        est = self._estimate_dot_ms()
        if est is None:
            return
        if not self._calibrated:
            self._dot_ms = est
            self._calibrated = True
            return
        rel = abs(est - self._dot_ms) / max(self._dot_ms, 1.0)
        alpha = 0.45 if rel > 0.30 else 0.18
        self._dot_ms = (1.0 - alpha) * self._dot_ms + alpha * est

    def _flush_char(self) -> None:
        if not self._cur_sym:
            return
        sym = self._cur_sym
        self._cur_sym = ""
        if len(sym) > 7:
            return
        ch = _MORSE_TO_CHAR.get(sym)
        if ch is None:
            ch = "*"
        self.log.append(ch)
        self._last_emitted = ch
        self.chars_ok += 1

    def _flush_word_space(self) -> None:
        if self.chars_ok > 0 and self._last_emitted not in (" ", chr(10), ""):
            self.log.append(" ")
            self._last_emitted = " "

    def _decode_pulse(self, dur_ms: float) -> None:
        if dur_ms < self.MIN_PULSE_MS or dur_ms > 1000.0:
            return
        self._cur_sym += "-" if dur_ms >= 1.9 * self._dot_ms else "."
        if len(self._cur_sym) > 10:
            self._cur_sym = ""

    def _decode_gap(self, gap_ms: float) -> None:
        if gap_ms >= 2.1 * self._dot_ms:
            self._flush_char()
        if gap_ms >= 5.2 * self._dot_ms:
            self._flush_word_space()

    def _flush_startup(self) -> None:
        if not self._startup_mode:
            return
        self._update_dot_ms()
        if not self._calibrated and self._pulse_hist:
            self._dot_ms = float(np.clip(min(self._pulse_hist), 22.0, 260.0))
            self._calibrated = True
        self._startup_mode = False
        events = self._startup_events
        self._startup_events = []
        for kind, dur in events:
            if kind == "P":
                self._decode_pulse(dur)
            else:
                self._decode_gap(dur)

    def _on_pulse(self, dur_ms: float) -> None:
        if self._long_key:
            self._long_key = False
            return
        if dur_ms < self.MIN_PULSE_MS or dur_ms > 1000.0:
            return
        self._idle_ms = 0.0
        self._pulse_hist.append(dur_ms)
        if len(self._pulse_hist) > 16:
            del self._pulse_hist[0]

        if self._startup_mode:
            self._startup_events.append(("P", dur_ms))
            n_p = sum(1 for k, _ in self._startup_events if k == "P")
            est = self._estimate_dot_ms()
            if n_p >= 5 or (est is not None and n_p >= 3) or len(self._startup_events) >= 12:
                self._flush_startup()
            return

        self._update_dot_ms()
        self._decode_pulse(dur_ms)

    def _on_gap(self, gap_ms: float) -> None:
        if gap_ms < self.MIN_PULSE_MS:
            return
        if gap_ms <= 350.0:
            self._gap_hist.append(gap_ms)
            if len(self._gap_hist) > 24:
                del self._gap_hist[0]
        if self._startup_mode:
            if self._startup_events:
                self._startup_events.append(("G", gap_ms))
            return
        self._decode_gap(gap_ms)

    def _push_env_sample(self, e: float) -> None:
        if self._carrier_hold_samples > 0:
            self._carrier_hold_samples -= 1
        self._carrier_present = self._carrier_hold_samples > 0

        self._env_hist.append(e)
        if len(self._env_hist) > 500:
            del self._env_hist[0]
        self._floor_tick += 1
        if len(self._env_hist) < 20:
            self._env_floor = min(self._env_hist)
        elif self._floor_tick >= 20:
            self._floor_tick = 0
            self._env_floor = float(np.percentile(self._env_hist, 25))

        if e > self._env_peak:
            self._env_peak = 0.70 * self._env_peak + 0.30 * e
        else:
            decay = 0.995 if self._idle_ms > 500.0 else 0.997
            self._env_peak = decay * self._env_peak + (1.0 - decay) * e
        if self._env_peak < self._env_floor:
            self._env_peak = self._env_floor

        span = self._env_peak - self._env_floor
        active_sig = (
            self._carrier_present
            and span > 1e-6
            and self._env_peak > 2.8 * max(self._env_floor, 1e-12)
        )
        th_hi = self._env_floor + 0.50 * span
        th_lo = self._env_floor + 0.32 * span
        raw_down = active_sig and (e >= th_lo if self._key_down else e >= th_hi)
        self._key_down = raw_down

        if raw_down != self._state_down:
            self._debounce_cnt += 1
            if self._debounce_cnt >= 5:  # 10 ms deglitch
                confirmed_dur = max(0.0, self._dur_ms - 4.0 * self.DT_MS)
                if self._state_down:
                    self._on_pulse(confirmed_dur)
                    self._state_down = False
                    self._char_flushed = False
                    self._word_flushed = False
                else:
                    self._on_gap(confirmed_dur)
                    self._state_down = True
                self._dur_ms = 5.0 * self.DT_MS
                self._debounce_cnt = 0
            else:
                self._dur_ms += self.DT_MS
        else:
            self._debounce_cnt = 0
            self._dur_ms += self.DT_MS

        if self._state_down:
            self._idle_ms = 0.0
            if self._dur_ms > 1500.0:
                self._long_key = True
                self._cur_sym = ""
                self._startup_events.clear()
        else:
            self._idle_ms += self.DT_MS
            if self._startup_mode and self._startup_events:
                est = self._estimate_dot_ms()
                ref_dot = est if est is not None else max(min(self._pulse_hist), 22.0)
                if self._dur_ms >= max(2.4 * ref_dot, 260.0):
                    self._flush_startup()
            if not self._startup_mode:
                if not self._char_flushed and self._dur_ms >= 2.1 * self._dot_ms:
                    self._flush_char()
                    self._char_flushed = True
                if (
                    self._char_flushed
                    and not self._word_flushed
                    and self._dur_ms >= 5.2 * self._dot_ms
                ):
                    self._flush_word_space()
                    self._word_flushed = True

    @property
    def wpm(self) -> float:
        return 1200.0 / max(self._dot_ms, 1.0)

    def snr_db(self) -> Optional[float]:
        if self._fft_snr_db is not None:
            return self._fft_snr_db
        if self._env_peak <= 0.0:
            return None
        if self._env_floor <= 1e-12:
            return 35.0
        return float(np.clip(20.0 * np.log10(self._env_peak / self._env_floor), -5.0, 35.0))

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        chan = self.channel_lpf if self.channel_lpf is not None else self.audio_lpf
        filtered = self._sos(chan, y, "_zi_lpf", complex_zi=True)

        z1 = self._decim1.process(filtered) if self._decim1 is not None else filtered
        z_cw = self._rs_cw.process(z1) if z1.size else np.zeros(0, dtype=np.complex64)
        if z_cw.size:
            self._acquire_cw(z_cw)
            self._cw_fifo = np.concatenate((self._cw_fifo, z_cw))
            if self._cw_fifo.size > self.AFC_LOOKAHEAD:
                ready_n = self._cw_fifo.size - self.AFC_LOOKAHEAD
                z_ready = self._cw_fifo[:ready_n]
                self._cw_fifo = self._cw_fifo[ready_n:]
                zb = self._nco_bb.process(z_ready)
                if self._zi_bb is None:
                    self._zi_bb = np.zeros(self._env_taps.size - 1, dtype=np.complex64)
                bb, self._zi_bb = signal.lfilter(self._env_taps, [1.0], zb, zi=self._zi_bb)
                env_2k = np.abs(bb)
                sub = env_2k[self._env_phase :: self.ENV_DECIM]
                self._env_phase = (self._env_phase - env_2k.size) % self.ENV_DECIM
                if sub.size:
                    if self._zi_post is None:
                        self._zi_post = np.zeros(self._post_taps.size - 1, dtype=np.float32)
                    smooth, self._zi_post = signal.lfilter(
                        self._post_taps, [1.0], sub.astype(np.float32, copy=False), zi=self._zi_post
                    )
                    for e in smooth:
                        self._push_env_sample(float(e))

        beat = 2.0 * self.cw_nco.process(filtered).real
        audio = self._audio_chain(beat, apply_lpf=False)

        if not capture_diag:
            return audio, None

        snr = self.snr_db()
        active = self._carrier_present and snr is not None and snr > 4.0
        decoding = active and self._idle_ms < 2500.0 and self._calibrated
        widgets: List[Dict[str, object]] = [
            {
                "id": "state",
                "type": "badge",
                "label": "Morse",
                "value": "DECODING" if decoding else ("CARRIER" if active else "SEARCHING"),
                "tone": "ok" if decoding else ("info" if active else "warn"),
            },
            {
                "id": "wpm",
                "type": "metric",
                "label": "Speed",
                "value": f"{self.wpm:.0f}" if self._calibrated else "--",
                "unit": "WPM" if self._calibrated else "",
            },
            {
                "id": "offset",
                "type": "metric",
                "label": "Offset",
                "value": f"{self._carrier_hz:+.0f}" if active else "--",
                "unit": "Hz" if active else "",
            },
            {
                "id": "snr",
                "type": "metric",
                "label": "SNR",
                "value": f"{snr:.1f}" if snr is not None else "--",
                "unit": "dB" if snr is not None else "",
            },
            {
                "id": "chars",
                "type": "metric",
                "label": "Decoded",
                "value": str(self.chars_ok),
                "unit": "ch",
            },
            {
                "id": "agc",
                "type": "metric",
                "label": "AGC",
                "value": f"{self._agc_db():+.1f}",
                "unit": "dB",
            },
            self.log.widget("text", "Morse Output", mono=True),
            self.build_spectrum(
                audio,
                float(self.out_fs),
                0.0,
                2000.0,
                label="Audio Spectrum",
                x_unit="Hz",
                x_scale=1.0,
                markers=[{"x": 700.0, "label": "700 Hz", "color": "#38bdf8"}],
                y_min=-80.0,
                y_max=5.0,
            ),
        ]
        return audio, widgets
