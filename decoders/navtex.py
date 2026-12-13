"""NAVTEX / SITOR-B (100 Bd FSK + CCIR 476 / ITU-R M.476 FEC) decoder."""

from __future__ import annotations

import re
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

_CR = chr(13)
_LF = chr(10)

# Control codewords in CCIR 476 (7-bit integer b7..b1, b1 = first bit on air, Z=1, A=0)
_CCIR_ALPHA = 0x0F
_CCIR_BETA = 0x33
_CCIR_RQ = 0x66
_CCIR_BLANK = 0x6A

# Complete 35-entry CCIR 476 (ITU-R M.476-5 Table I) 4-of-7 code table (b7..b1)
_CCIR476_REV: Dict[int, Tuple[str, str]] = {
    0x47: ("A", "-"),
    0x72: ("B", "?"),
    0x1D: ("C", ":"),
    0x53: ("D", "$"),
    0x56: ("E", "3"),
    0x1B: ("F", "!"),
    0x35: ("G", "&"),
    0x69: ("H", "#"),
    0x4D: ("I", "8"),
    0x17: ("J", "'"),
    0x1E: ("K", "("),
    0x65: ("L", ")"),
    0x39: ("M", "."),
    0x59: ("N", ","),
    0x71: ("O", "9"),
    0x2D: ("P", "0"),
    0x2E: ("Q", "1"),
    0x55: ("R", "4"),
    0x4B: ("S", "'"),
    0x74: ("T", "5"),
    0x4E: ("U", "7"),
    0x3C: ("V", "="),
    0x27: ("W", "2"),
    0x3A: ("X", "/"),
    0x2B: ("Y", "6"),
    0x63: ("Z", "+"),
    0x78: (_CR, _CR),
    0x6C: (_LF, _LF),
    0x5C: (" ", " "),
    0x36: ("<FIGS>", "<FIGS>"),
    0x5A: ("<LTRS>", "<LTRS>"),
    _CCIR_BLANK: ("", ""),
    _CCIR_ALPHA: ("<ALPHA>", "<ALPHA>"),
    _CCIR_BETA: ("<BETA>", "<BETA>"),
    _CCIR_RQ: ("<RQ>", "<RQ>"),
}

_CCIR_FIGS_CODE = 0x36
_CCIR_LTRS_CODE = 0x5A

_CHAR_TO_CCIR_LTRS: Dict[str, int] = {
    ltr: code
    for code, (ltr, _) in _CCIR476_REV.items()
    if ltr and not ltr.startswith("<")
}
_CHAR_TO_CCIR_FIGS: Dict[str, int] = {
    fig: code
    for code, (ltr, fig) in _CCIR476_REV.items()
    if fig and not ltr.startswith("<")
}

_IS_4OF7: Tuple[bool, ...] = tuple(bin(i).count("1") == 4 for i in range(128))
_ZCZC_RE = re.compile(r"ZCZC\s+([A-Z]{2}[0-9]{2})")


def encode_ccir476_fec(text: str, phasing: int = 8) -> List[int]:
    """Encode ASCII ``text`` into a 7-bit CCIR 476 Mode B (FEC) DX/RX word stream.

    Each returned 7-bit word is ordered ``b7..b1`` so bit 0 (LSB) is transmitted first.
    """
    chars: List[int] = [_CCIR_LTRS_CODE]
    figs = False
    for ch in text.upper():
        if ch in (" ", _CR, _LF):
            chars.append(_CHAR_TO_CCIR_LTRS[ch])
        elif ch in _CHAR_TO_CCIR_LTRS:
            if figs:
                chars.append(_CCIR_LTRS_CODE)
                figs = False
            chars.append(_CHAR_TO_CCIR_LTRS[ch])
        elif ch in _CHAR_TO_CCIR_FIGS:
            if not figs:
                chars.append(_CCIR_FIGS_CODE)
                figs = True
            chars.append(_CHAR_TO_CCIR_FIGS[ch])

    out: List[int] = []
    for _ in range(max(0, int(phasing))):
        out.append(_CCIR_RQ)
        out.append(_CCIR_ALPHA)

    # Mode B (FEC) interleaving: DX[k] at even slot, RX[k] = DX[k-2] at odd slot (+5 words)
    padded = chars + [_CCIR_ALPHA, _CCIR_ALPHA]
    for k, w_dx in enumerate(padded):
        w_rx = padded[k - 2] if k >= 2 else _CCIR_ALPHA
        out.append(w_dx)
        out.append(w_rx)
    return out


def _bits_to_word7(bits: List[int], offset: int, inv: bool) -> int:
    val = 0
    for k in range(7):
        b = bits[offset + k]
        if inv:
            b ^= 1
        if b:
            val |= 1 << k
    return val


class NAVTEXDecoder(BaseDecoder):
    """100 Bd FSK NAVTEX / SITOR-B decoder (170 / 200 Hz shift + CCIR 476 FEC)."""

    modes = ("NAVTEX",)
    titles = {"NAVTEX": "NAVTEX · 100 Bd SITOR-B"}

    BAUD = 100.0
    CANDIDATE_SHIFTS = (170.0, 200.0)
    NAVTEX_FS = 1600.0  # 16 samples/bit at 100 Bd

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        self._eye_buf = np.zeros(0, np.float32)
        self.audio_lpf = lowpass(
            ctx.ch_rate, min(1000.0 + 0.5 * ctx.bw + 200.0, 4000.0), order=4
        )
        self.audio_agc = AudioAgc(target=0.45, attack=0.5, release=0.998)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)
        self.mon_nco = Nco(ctx.ch_rate, -1000.0)

        d1 = max(1, int(ctx.ch_rate // 3200.0))
        r1 = ctx.ch_rate / d1
        self._decim1: Optional[Decimator] = (
            Decimator(ctx.ch_rate, d1, passband=min(0.5 * ctx.bw + 150.0, 0.4 * r1))
            if d1 > 1
            else None
        )
        self._rs_nav = LinearResampler(r1, self.NAVTEX_FS)

        # Twin-peak AFC state
        self._afc_buf = np.zeros(0, dtype=np.complex64)
        self._afc_win: Optional[np.ndarray] = None
        self._afc_cooldown: int = 0
        self._carrier_hz: float = 0.0
        self._shift_hz: float = 170.0
        self._no_char_samples: int = 0

        # Dual 16-tap (10 ms) boxcar matched filters at +/- 0.5 * shift_hz
        self._nco_center = Nco(self.NAVTEX_FS, 0.0)
        self._nco_mark = Nco(self.NAVTEX_FS, 0.5 * self._shift_hz)
        self._nco_space = Nco(self.NAVTEX_FS, -0.5 * self._shift_hz)
        self._mf_taps = np.full(16, 1.0 / 16.0, dtype=np.float32)
        self._zi_mark: Optional[np.ndarray] = None
        self._zi_space: Optional[np.ndarray] = None

        self._hi_pow: float = 0.0
        self._lo_pow: float = 0.0

        # 16-sps eye-energy symbol clock recovery
        self._eye = np.zeros(16, dtype=np.float64)
        self._sample_idx: int = 0
        self._cur_ph: int = 0
        self._samples_since_bit: int = 16

        # CCIR 476 sync + DX/RX FEC state
        self._bit_buf: List[int] = []
        self._word_synced: bool = False
        self._inv: bool = False
        self._bad_streak: int = 0
        self._word_buf: List[int] = []
        self._dx_phase: Optional[int] = None  # 0=even DX, 1=odd DX

        # Character / NAVTEX message state
        self._figs: bool = False
        self._last_cr: bool = False
        self._tail: str = ""
        self._msg_id: str = ""
        self.chars_ok: int = 0
        self.fec_recovered: int = 0
        self.errors: int = 0
        self.log = IncrementalTextLog(max_chars=8192, max_lines=200)

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        pb = 0.5 * bw
        sb = min(pb + max(0.15 * bw, 150.0), 0.45 * ch_rate)
        pb = min(pb, 0.9 * sb)
        return (pb, sb)

    def reset(self) -> None:
        self._eye_buf = np.zeros(0, np.float32)
        super().reset()
        self.mon_nco.reset()
        if self._decim1 is not None:
            self._decim1.reset()
        self._rs_nav.reset()
        self._afc_buf = np.zeros(0, dtype=np.complex64)
        self._afc_cooldown = 0
        self._carrier_hz = 0.0
        self._shift_hz = 170.0
        self._no_char_samples = 0
        self._nco_center.freq = 0.0
        self._nco_center.reset()
        self._nco_mark.freq = 0.5 * self._shift_hz
        self._nco_mark.reset()
        self._nco_space.freq = -0.5 * self._shift_hz
        self._nco_space.reset()
        self._zi_mark = None
        self._zi_space = None
        self._hi_pow = 0.0
        self._lo_pow = 0.0
        self._eye.fill(0.0)
        self._sample_idx = 0
        self._cur_ph = 0
        self._samples_since_bit = 16
        self._bit_buf.clear()
        self._word_synced = False
        self._inv = False
        self._bad_streak = 0
        self._word_buf.clear()
        self._dx_phase = None
        self._figs = False
        self._last_cr = False
        self._tail = ""
        self._msg_id = ""
        self.chars_ok = 0
        self.fec_recovered = 0
        self.errors = 0
        self.log.reset()

    def _acquire_fsk(self, z: np.ndarray) -> None:
        self._afc_buf = np.concatenate((self._afc_buf, z))[-2048:]
        self._afc_cooldown += int(z.size)
        if self._afc_buf.size < 1024 or self._afc_cooldown < 512:
            return
        self._afc_cooldown = 0
        snr = self.snr_db()
        if (
            self._word_synced
            and snr is not None
            and snr > 3.5
            and self._no_char_samples < int(self.ch_rate * 3.0)
        ):
            return

        buf = self._afc_buf
        if self._afc_win is None or self._afc_win.size != buf.size:
            self._afc_win = np.hanning(buf.size).astype(np.float32)
        nfft = 2048
        spec = np.abs(np.fft.fftshift(np.fft.fft(buf * self._afc_win, nfft))) ** 2
        freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / self.NAVTEX_FS))
        df = self.NAVTEX_FS / nfft
        lim = max(50.0, 0.5 * self.bw - 120.0)
        med = float(np.median(spec)) + 1e-20

        best_score = 0.0
        best_f: Optional[float] = None
        best_shift = self._shift_hz
        cur_score = 0.0

        for shift_hz in self.CANDIDATE_SHIFTS:
            half = int(round(0.5 * shift_hz / df))
            for idx in range(half + 3, nfft - half - 3):
                fc = float(freqs[idx])
                if abs(fc) > lim:
                    continue
                p_lo = float(np.max(spec[idx - half - 3 : idx - half + 4]))
                p_hi = float(np.max(spec[idx + half - 3 : idx + half + 4]))
                geo = float(np.sqrt(p_lo * p_hi))
                if geo > 5.0 * med:
                    score = geo + 0.25 * (p_lo + p_hi)
                    if shift_hz == self._shift_hz and abs(fc - self._carrier_hz) < 12.0:
                        if score > cur_score:
                            cur_score = score
                    if score > best_score:
                        best_score = score
                        best_f = fc
                        best_shift = shift_hz

        if best_f is None:
            return

        shift_changed = best_shift != self._shift_hz and (
            not self._word_synced or cur_score <= 0.0 or best_score > 1.25 * cur_score
        )
        freq_changed = abs(best_f - self._carrier_hz) > 8.0
        if shift_changed or freq_changed:
            if shift_changed:
                self._shift_hz = best_shift
                self._nco_mark.freq = 0.5 * self._shift_hz
                self._nco_space.freq = -0.5 * self._shift_hz
            if freq_changed:
                delta_f = abs(best_f - self._carrier_hz)
                self._carrier_hz = best_f
                self._nco_center.freq = best_f
                if delta_f > 25.0:
                    self._zi_mark = None
                    self._zi_space = None
            self._no_char_samples = 0

    def _try_word_sync(self) -> None:
        n = len(self._bit_buf)
        if n < 84:  # need >= 12 words (84 bits)
            return
        best_score = (-1, -1)
        second_score = (-1, -1)
        best_cfg: Optional[Tuple[bool, int]] = None
        best_words: List[int] = []

        for inv in (False, True):
            for off in range(7):
                nw = (n - off) // 7
                if nw < 10:
                    continue
                words = [_bits_to_word7(self._bit_buf, off + i * 7, inv) for i in range(nw)]
                valid = sum(1 for w in words if _IS_4OF7[w])
                reps = sum(
                    1
                    for i in range(nw - 5)
                    if _IS_4OF7[words[i]]
                    and (
                        words[i] == words[i + 5]
                        or (words[i] == _CCIR_RQ and words[i + 1] == _CCIR_ALPHA)
                    )
                )
                score = (valid, reps)
                if score > best_score:
                    second_score = best_score
                    best_score = score
                    best_cfg = (inv, off)
                    best_words = words
                elif score > second_score:
                    second_score = score

        if best_cfg is None:
            return
        nw_best = len(best_words)
        valid_best, _ = best_score
        valid_second, _ = second_score
        if valid_best >= max(10, int(0.82 * nw_best)) and (
            valid_best >= valid_second + 2 or best_score[1] >= 2
        ):
            inv, off = best_cfg
            self._inv = inv
            self._word_synced = True
            self._bad_streak = 0
            consumed = off + nw_best * 7
            del self._bit_buf[:consumed]
            self._word_buf.extend(best_words)
            self._process_words()
        elif n > 210:
            del self._bit_buf[: n - 140]

    def _process_words(self) -> None:
        if self._dx_phase is None:
            if len(self._word_buf) < 12:
                return
            score0 = 0
            score1 = 0
            nw = len(self._word_buf)
            for i in range(0, nw - 5):
                wi = self._word_buf[i]
                if not _IS_4OF7[wi]:
                    continue
                pts = 0
                if wi == self._word_buf[i + 5]:
                    pts += 2
                if wi == _CCIR_RQ and self._word_buf[i + 1] == _CCIR_ALPHA:
                    pts += 2
                if (i & 1) == 0:
                    score0 += pts
                else:
                    score1 += pts

            if score0 >= score1 + 2 or (nw >= 24 and score0 >= score1):
                self._dx_phase = 0
            elif score1 >= score0 + 2 or (nw >= 24 and score1 > score0):
                self._dx_phase = 1
                self._word_buf.pop(0)  # align index 0 to DX
            else:
                return

        while len(self._word_buf) >= 6:
            w_dx = self._word_buf[0]
            w_rx = self._word_buf[5]
            del self._word_buf[:2]
            if _IS_4OF7[w_dx]:
                self._emit_ccir_word(w_dx)
            elif _IS_4OF7[w_rx]:
                self.fec_recovered += 1
                self._emit_ccir_word(w_rx)
            else:
                self.errors += 1
                if self.chars_ok > 0:
                    self.log.append("*")

    def _emit_ccir_word(self, code: int) -> None:
        pair = _CCIR476_REV.get(code)
        if pair is None:
            return
        ltr, fig = pair
        if ltr in ("<ALPHA>", "<BETA>", "<RQ>", ""):
            self._no_char_samples = 0
            return
        if ltr == "<FIGS>":
            self._figs = True
            self._no_char_samples = 0
            return
        if ltr == "<LTRS>":
            self._figs = False
            self._no_char_samples = 0
            return

        ch = fig if self._figs else ltr
        if ch == _CR:
            self._last_cr = True
            self._append_text(_LF)
        elif ch == _LF:
            if not self._last_cr:
                self._append_text(_LF)
            self._last_cr = False
        else:
            self._last_cr = False
            self._append_text(ch)
        self.chars_ok += 1
        self._no_char_samples = 0

    def _append_text(self, ch: str) -> None:
        self.log.append(ch)
        self._tail = (self._tail + ch)[-32:]
        m = _ZCZC_RE.search(self._tail)
        if m:
            self._msg_id = m.group(1)
        elif "NNNN" in self._tail[-8:]:
            self._msg_id = ""

    def _push_bit(self, bit: int) -> None:
        self._bit_buf.append(bit)
        if not self._word_synced:
            self._try_word_sync()
            return

        while len(self._bit_buf) >= 7:
            w = _bits_to_word7(self._bit_buf, 0, self._inv)
            del self._bit_buf[:7]
            if _IS_4OF7[w]:
                self._bad_streak = 0
            else:
                self._bad_streak += 1
                if self._bad_streak >= 8:
                    self._word_synced = False
                    self._dx_phase = None
                    self._word_buf.clear()
                    self._bit_buf.clear()
                    return
            self._word_buf.append(w)
            self._process_words()

    def _push_disc_sample(self, d: float) -> None:
        p = self._sample_idx & 15
        self._sample_idx += 1
        self._samples_since_bit += 1
        self._eye[p] = 0.992 * self._eye[p] + 0.008 * abs(d)

        if p == self._cur_ph and self._samples_since_bit >= 12:
            self._samples_since_bit = 0
            self._push_bit(1 if d >= 0.0 else 0)

        if p == 15:
            best_ph = int(np.argmax(self._eye))
            if best_ph != self._cur_ph and self._eye[best_ph] > 1.06 * self._eye[self._cur_ph]:
                diff = (best_ph - self._cur_ph + 8) % 16 - 8
                if diff > 0:
                    self._cur_ph = (self._cur_ph + 1) & 15
                elif diff < 0:
                    self._cur_ph = (self._cur_ph - 1) & 15

    def snr_db(self) -> Optional[float]:
        if self._hi_pow <= 0.0 and self._lo_pow <= 0.0:
            return None
        lo = max(self._lo_pow, 1e-12)
        sig = max(self._hi_pow - lo, 1e-12)
        return float(np.clip(10.0 * np.log10(sig / lo), -5.0, 35.0))

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        if self.channel_lpf is not None:
            y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)

        self._no_char_samples += int(y.size)

        z1 = self._decim1.process(y) if self._decim1 is not None else y
        z_nav = self._rs_nav.process(z1) if z1.size else np.zeros(0, dtype=np.complex64)
        if z_nav.size:
            self._acquire_fsk(z_nav)
            zc = self._nco_center.process(z_nav)
            if self._zi_mark is None:
                self._zi_mark = np.zeros(self._mf_taps.size - 1, dtype=np.complex64)
            if self._zi_space is None:
                self._zi_space = np.zeros(self._mf_taps.size - 1, dtype=np.complex64)
            m_lp, self._zi_mark = signal.lfilter(
                self._mf_taps, [1.0], self._nco_mark.process(zc), zi=self._zi_mark
            )
            s_lp, self._zi_space = signal.lfilter(
                self._mf_taps, [1.0], self._nco_space.process(zc), zi=self._zi_space
            )
            m_env = np.abs(m_lp)
            s_env = np.abs(s_lp)
            hi = np.maximum(m_env, s_env)
            lo = np.minimum(m_env, s_env)
            self._hi_pow = 0.92 * self._hi_pow + 0.08 * float(np.mean(hi * hi))
            self._lo_pow = 0.92 * self._lo_pow + 0.08 * float(np.mean(lo * lo))

            disc = m_env - s_env
            # rolling window of about 100 symbols for the eye diagram
            keep = int(100 * self.NAVTEX_FS / self.BAUD)
            self._eye_buf = np.concatenate((self._eye_buf[-keep:], disc.astype(np.float32)))[-keep:]
            for d in disc:
                self._push_disc_sample(float(d))

        mon = self.mon_nco.process(y).real
        audio = self._audio_chain(mon)

        if not capture_diag:
            return audio, None

        snr = self.snr_db()
        active = snr is not None and snr > 3.0
        state_val = (
            "SYNC"
            if self._word_synced
            else ("LOCKED" if active else "SEARCHING")
        )
        state_tone = "ok" if self._word_synced else ("info" if active else "warn")
        pol_val = f"{int(round(self._shift_hz))}Hz " + ("REV" if self._inv else "NORM")
        widgets: List[Dict[str, object]] = [
            {
                "id": "state",
                "type": "badge",
                "label": "FEC",
                "value": state_val,
                "tone": state_tone,
            },
            {
                "id": "shift",
                "type": "badge",
                "label": "Shift",
                "value": pol_val if active or self._word_synced else f"{int(round(self._shift_hz))}Hz",
                "tone": "info" if self._word_synced else "neutral",
            },
            {
                "id": "msg",
                "type": "badge",
                "label": "Msg",
                "value": self._msg_id if self._msg_id else ("SITOR-B" if self._word_synced else "--"),
                "tone": "ok" if self._msg_id else "neutral",
            },
            {
                "id": "offset",
                "type": "metric",
                "label": "Offset",
                "value": f"{self._carrier_hz:+.1f}" if active else "--",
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
                "value": f"{self.chars_ok}/{self.fec_recovered}",
                "unit": "ch/fec",
            },
            {"id": "agc", "type": "metric", "label": "AGC", "value": f"{self._agc_db():+.1f}", "unit": "dB"},
            self.log.widget("text", "NAVTEX / SITOR-B Output", mono=True),
        ]
        half_hz = 0.5 * self.bw
        m_sign = -1.0 if self._inv else 1.0
        markers = [
            {"x": round(self._carrier_hz - m_sign * 0.5 * self._shift_hz, 1), "label": "S", "color": "#38bdf8"},
            {"x": round(self._carrier_hz + m_sign * 0.5 * self._shift_hz, 1), "label": "M", "color": "#f0c36d"},
        ]
        widgets.append(self.build_eye(self._eye_buf, self.NAVTEX_FS / self.BAUD, trigger=False))
        widgets.append(
            self.build_spectrum(
                y,
                self.ch_rate,
                -half_hz,
                half_hz,
                label=f"FSK Passband ({int(round(self._shift_hz))} Hz)",
                x_unit="Hz",
                x_scale=1.0,
                complex_in=True,
                markers=markers,
                y_min=-85.0,
                y_max=5.0,
            )
        )
        return audio, widgets
