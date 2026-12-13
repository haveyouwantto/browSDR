"""RTTY (45.45 Bd, 170 Hz shift FSK + 5-bit ITA2 Baudot) decoder."""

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

# CCITT-2 / US-TTY ITA2 5-bit Baudot tables (0x00 .. 0x1F)
_ITA2_LTRS: Tuple[str, ...] = (
    "", "E", chr(10), "A", " ", "S", "I", "U",
    chr(13), "D", "R", "J", "N", "F", "C", "K",
    "T", "Z", "L", "W", "H", "Y", "P", "Q",
    "O", "B", "G", "", "M", "X", "V", "",
)

_ITA2_FIGS: Tuple[str, ...] = (
    "", "3", chr(10), "-", " ", "", "8", "7",
    chr(13), "$", "4", "'", ",", "!", ":", "(",
    "5", "+", ")", "2", "#", "6", "0", "1",
    "9", "?", "&", "", ".", "/", ";", "",
)

_LTRS_CODE = 0x1F
_FIGS_CODE = 0x1B

_CHAR_TO_LTRS = {ch: i for i, ch in enumerate(_ITA2_LTRS) if ch}
_CHAR_TO_FIGS = {ch: i for i, ch in enumerate(_ITA2_FIGS) if ch}


def encode_baudot(text: str) -> List[int]:
    """Encode ASCII ``text`` to 5-bit ITA2 Baudot code words (with LTRS/FIGS shifts)."""
    out: List[int] = [_LTRS_CODE]
    figs = False
    for ch in text.upper():
        if ch in (" ", chr(10), chr(13)):
            out.append(_CHAR_TO_LTRS[ch])
        elif ch in _CHAR_TO_LTRS:
            if figs:
                out.append(_LTRS_CODE)
                figs = False
            out.append(_CHAR_TO_LTRS[ch])
        elif ch in _CHAR_TO_FIGS:
            if not figs:
                out.append(_FIGS_CODE)
                figs = True
            out.append(_CHAR_TO_FIGS[ch])
    return out


class RTTYDecoder(BaseDecoder):
    """45.45 Bd / 170 Hz shift FSK RTTY decoder with twin-tone AFC & ITA2 framing."""

    modes = ("RTTY",)
    titles = {"RTTY": "RTTY · 45.45 Bd FSK"}

    BAUD = 45.454545
    SHIFT_HZ = 170.0
    RTTY_FS = 1818.181818  # 40 samples/bit -> decimate by 5 -> 8 samples/bit UART

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        self._eye_buf = np.zeros(0, np.float32)
        self.audio_lpf = lowpass(
            ctx.ch_rate, min(1000.0 + 0.5 * ctx.bw + 200.0, 4000.0), order=4
        )
        self.audio_agc = AudioAgc(target=0.45, attack=0.5, release=0.998)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)
        self.mon_nco = Nco(ctx.ch_rate, -1000.0)

        # Decimate channel baseband down to >= 2400 Hz, then resample to 1818.18 Hz
        d1 = max(1, int(ctx.ch_rate // 2400.0))
        r1 = ctx.ch_rate / d1
        self._decim1: Optional[Decimator] = (
            Decimator(ctx.ch_rate, d1, passband=min(0.5 * ctx.bw + 120.0, 0.4 * r1))
            if d1 > 1
            else None
        )
        self._rs_rtty = LinearResampler(r1, self.RTTY_FS)

        # AFC twin-peak search buffer
        self._afc_buf = np.zeros(0, dtype=np.complex64)
        self._afc_win: Optional[np.ndarray] = None
        self._carrier_hz: float = 0.0
        self._no_char_samples: int = 0

        # Dual matched-filter envelope detector (Mark = +85 Hz, Space = -85 Hz)
        self._nco_center = Nco(self.RTTY_FS, 0.0)
        self._nco_mark = Nco(self.RTTY_FS, 0.5 * self.SHIFT_HZ)
        self._nco_space = Nco(self.RTTY_FS, -0.5 * self.SHIFT_HZ)
        self._mf_taps = np.full(40, 1.0 / 40.0, dtype=np.float32)
        self._zi_mark: Optional[np.ndarray] = None
        self._zi_space: Optional[np.ndarray] = None
        self._disc_phase: int = 0

        self._hi_pow: float = 0.0
        self._lo_pow: float = 0.0

        # UART framer at 8 samples/bit (45.45 Bd)
        self._state: int = 0  # 0=WAIT_START, 1=CHECK_START, 2=DATA, 3=STOP
        self._wait: int = 0
        self._bit_idx: int = 0
        self._byte_val: int = 0
        self._prev_mark: bool = True
        self._figs: bool = False
        self._last_cr: bool = False
        self.chars_ok: int = 0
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
        self._rs_rtty.reset()
        self._afc_buf = np.zeros(0, dtype=np.complex64)
        self._carrier_hz = 0.0
        self._no_char_samples = 0
        self._nco_center.freq = 0.0
        self._nco_center.reset()
        self._nco_mark.reset()
        self._nco_space.reset()
        self._zi_mark = None
        self._zi_space = None
        self._disc_phase = 0
        self._hi_pow = 0.0
        self._lo_pow = 0.0
        self._state = 0
        self._wait = 0
        self._bit_idx = 0
        self._byte_val = 0
        self._prev_mark = True
        self._figs = False
        self._last_cr = False
        self.chars_ok = 0
        self.log.reset()

    def _acquire_rtty(self, z: np.ndarray) -> None:
        self._afc_buf = np.concatenate((self._afc_buf, z))[-1024:]
        if self._afc_buf.size < 512:
            return
        snr = self.snr_db()
        if snr is not None and snr > 3.5 and self._no_char_samples < int(self.ch_rate * 2.5):
            return

        buf = self._afc_buf
        if self._afc_win is None or self._afc_win.size != buf.size:
            self._afc_win = np.hanning(buf.size).astype(np.float32)
        nfft = 1024
        spec = np.abs(np.fft.fftshift(np.fft.fft(buf * self._afc_win, nfft))) ** 2
        freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / self.RTTY_FS))
        df = self.RTTY_FS / nfft
        half_shift = int(round(0.5 * self.SHIFT_HZ / df))
        lim = max(50.0, 0.5 * self.bw - 105.0)
        med = float(np.median(spec)) + 1e-20

        best_score = 0.0
        best_f = None
        for idx in range(half_shift + 2, nfft - half_shift - 2):
            fc = float(freqs[idx])
            if abs(fc) > lim:
                continue
            p_space = float(np.max(spec[idx - half_shift - 2:idx - half_shift + 3]))
            p_mark = float(np.max(spec[idx + half_shift - 2:idx + half_shift + 3]))
            geo = float(np.sqrt(p_space * p_mark))
            if geo > 5.0 * med:
                score = geo + 0.25 * (p_space + p_mark)
                if score > best_score:
                    best_score = score
                    best_f = fc

        if best_f is not None and abs(best_f - self._carrier_hz) > 10.0:
            self._carrier_hz = best_f
            self._nco_center.freq = best_f
            self._nco_center.reset()
            self._zi_mark = None
            self._zi_space = None
            self._no_char_samples = 0

    def _push_disc_sample(self, d: float) -> None:
        mark = d >= 0.0
        st = self._state
        if st == 0:  # WAIT_START
            if self._prev_mark and not mark:
                self._state = 1
                self._wait = 4
        elif st == 1:  # CHECK_START (mid-start bit)
            self._wait -= 1
            if self._wait <= 0:
                if not mark:
                    self._state = 2
                    self._bit_idx = 0
                    self._byte_val = 0
                    self._wait = 8
                else:
                    self._state = 0
        elif st == 2:  # DATA (5 bits LSB first)
            self._wait -= 1
            if self._wait <= 0:
                if mark:
                    self._byte_val |= (1 << self._bit_idx)
                self._bit_idx += 1
                if self._bit_idx >= 5:
                    self._state = 3
                    self._wait = 8
                else:
                    self._wait = 8
        else:  # STOP
            self._wait -= 1
            if self._wait <= 0:
                if mark:
                    self._decode_baudot(self._byte_val & 0x1F)
                self._state = 0
        self._prev_mark = mark

    def _decode_baudot(self, code: int) -> None:
        if code == _LTRS_CODE:
            self._figs = False
            self._no_char_samples = 0
            return
        if code == _FIGS_CODE:
            self._figs = True
            self._no_char_samples = 0
            return
        ch = _ITA2_FIGS[code] if self._figs else _ITA2_LTRS[code]
        if not ch:
            return
        if ch == chr(13):
            self._last_cr = True
            self.log.append(chr(10))
        elif ch == chr(10):
            if not self._last_cr:
                self.log.append(chr(10))
            self._last_cr = False
        else:
            self._last_cr = False
            self.log.append(ch)
        self.chars_ok += 1
        self._no_char_samples = 0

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
        z_rtty = self._rs_rtty.process(z1) if z1.size else np.zeros(0, dtype=np.complex64)
        if z_rtty.size:
            self._acquire_rtty(z_rtty)
            zc = self._nco_center.process(z_rtty)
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
            keep = int(100 * self.RTTY_FS / self.BAUD)
            self._eye_buf = np.concatenate((self._eye_buf[-keep:], disc.astype(np.float32)))[-keep:]
            sub = disc[self._disc_phase::5]
            self._disc_phase = (self._disc_phase - disc.size) % 5
            for d in sub:
                self._push_disc_sample(float(d))

        mon = self.mon_nco.process(y).real
        audio = self._audio_chain(mon)

        if not capture_diag:
            return audio, None

        snr = self.snr_db()
        active = snr is not None and snr > 3.0
        widgets: List[Dict[str, object]] = [
            {
                "id": "state",
                "type": "badge",
                "label": "FSK",
                "value": "LOCKED" if active else "SEARCHING",
                "tone": "ok" if active else "warn",
            },
            {
                "id": "shift",
                "type": "badge",
                "label": "Shift",
                "value": "FIGS" if self._figs else "LTRS",
                "tone": "info" if self._figs else "neutral",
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
                "value": str(self.chars_ok),
                "unit": "ch",
            },
            {"id": "agc", "type": "metric", "label": "AGC", "value": f"{self._agc_db():+.1f}", "unit": "dB"},
            self.log.widget("text", "RTTY Output", mono=True),
        ]
        half_hz = 0.5 * self.bw
        markers = [
            {"x": round(self._carrier_hz - 0.5 * self.SHIFT_HZ, 1), "label": "S", "color": "#38bdf8"},
            {"x": round(self._carrier_hz + 0.5 * self.SHIFT_HZ, 1), "label": "M", "color": "#f0c36d"},
        ]
        widgets.append(self.build_eye(self._eye_buf, self.RTTY_FS / self.BAUD, trigger=True))
        widgets.append(
            self.build_spectrum(
                y,
                self.ch_rate,
                -half_hz,
                half_hz,
                label="FSK Passband (170 Hz)",
                x_unit="Hz",
                x_scale=1.0,
                complex_in=True,
                markers=markers,
                y_min=-85.0,
                y_max=5.0,
            )
        )
        return audio, widgets
