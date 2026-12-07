"""PSK31 (31.25 Bd BPSK + G3PLX Varicode) narrowband HF decoder."""

from __future__ import annotations

from typing import Dict, List, Optional, Tuple

import numpy as np

from .base import BaseDecoder, DecoderContext
from .common import AudioAgc, IncrementalTextLog, LinearResampler, Nco, lowpass
from .psk import BpskDemodulator


def _build_varicode_tables() -> Tuple[Tuple[str, ...], Dict[str, str]]:
    """Build bijective 128-entry G3PLX PSK31 Varicode encode/decode tables."""
    # Canonical G3PLX assignments for L=1..8 (all 54 Fibonacci strings) + L=9..10
    fixed: Dict[int, str] = {
        0x20: "1",
        0x65: "11",
        0x74: "101", 0x6F: "111",
        0x61: "1011", 0x6E: "1101", 0x69: "1111",
        0x72: "10101", 0x73: "10111", 0x6C: "11011", 0x0A: "11101", 0x0D: "11111",
        0x68: "101011", 0x64: "101101", 0x63: "101111", 0x2D: "110101",
        0x75: "110111", 0x6D: "111011", 0x66: "111101", 0x70: "111111",
        0x2E: "1010101", 0x54: "1010111", 0x67: "1011011", 0x79: "1011101",
        0x62: "1011111", 0x77: "1101011", 0x76: "1101101", 0x53: "1101111",
        0x2C: "1110101", 0x45: "1110111", 0x52: "1111011", 0x41: "1111101", 0x49: "1111111",
        # L=8 (21 codes)
        0x4F: "10101011", 0x43: "10101101", 0x4E: "10101111", 0x44: "10110101",
        0x30: "10110111", 0x4D: "10111011", 0x31: "10111101", 0x6B: "10111111",
        0x4C: "11010101", 0x32: "11010111", 0x50: "11011011", 0x78: "11011101",
        0x33: "11011111", 0x42: "11101011", 0x34: "11101101", 0x09: "11101111",
        0x3A: "11110101", 0x55: "11110111", 0x46: "11111011", 0x47: "11111101", 0x35: "11111111",
        # L=9 common ham/ASCII chars
        0x48: "101010101", 0x57: "101010111", 0x4B: "101011011", 0x56: "101011101",
        0x59: "101011111", 0x36: "101101011", 0x37: "101101101", 0x38: "101101111",
        0x39: "101110101", 0x2F: "101110111", 0x3F: "101111011", 0x3D: "101111101",
        0x08: "101111111", 0x2B: "110101011", 0x28: "110101101", 0x29: "110101111",
        0x2A: "110110101", 0x51: "110110111", 0x4A: "110111011", 0x58: "110111101",
        0x5A: "110111111", 0x7A: "111010101", 0x71: "111010111", 0x6A: "111011011",
        0x21: "111011101", 0x22: "111011111", 0x27: "111101011", 0x3B: "111101101",
        0x23: "111101111", 0x24: "111110101", 0x25: "111110111", 0x26: "111111011",
        0x40: "111111101", 0x5F: "111111111",
    }

    pool: List[str] = []
    for L in range(1, 11):
        for v in range(1 << L):
            s = format(v, f"0{L}b")
            if s.startswith("1") and s.endswith("1") and "00" not in s:
                pool.append(s)

    used = set(fixed.values())
    rem = [c for c in pool if c not in used]
    rem_iter = iter(rem)

    table = [""] * 128
    for code_pt in range(128):
        if code_pt in fixed:
            table[code_pt] = fixed[code_pt]
    # Assign remaining printable ASCII first, then control chars
    for code_pt in list(range(0x20, 0x7F)) + list(range(0x00, 0x20)) + [0x7F]:
        if not table[code_pt]:
            table[code_pt] = next(rem_iter)

    dec_map: Dict[str, str] = {cw: chr(i) for i, cw in enumerate(table)}
    return tuple(table), dec_map


CHAR_TO_VARICODE, VARICODE_TO_CHAR = _build_varicode_tables()


def encode_varicode(text: str) -> List[int]:
    """Encode ASCII ``text`` into PSK31 differential bit stream (0=reversal, 1=steady)."""
    bits: List[int] = [0, 0]
    for ch in text:
        code = ord(ch)
        if code < 128:
            cw = CHAR_TO_VARICODE[code]
            bits.extend(1 if b == "1" else 0 for b in cw)
            bits.extend((0, 0))
    return bits


class PSK31Decoder(BaseDecoder):
    """Coherent 31.25 Bd BPSK31 + G3PLX Varicode decoder."""

    modes = ("PSK31",)
    titles = {"PSK31": "PSK31 · BPSK31 Varicode"}

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        self.audio_lpf = lowpass(
            ctx.ch_rate, min(800.0 + 0.5 * ctx.bw + 200.0, 4000.0), order=4
        )
        self.audio_agc = AudioAgc(target=0.45, attack=0.5, release=0.998)
        self.resampler = LinearResampler(ctx.audio_rate, ctx.audio_fs)
        self.mon_nco = Nco(ctx.ch_rate, -800.0)

        self.bpsk = BpskDemodulator(
            ctx.ch_rate,
            31.25,
            carrier_hz=0.0,
            passband_hz=45.0,
            stopband_hz=110.0,
            sps=8,
            rrc_alpha=1.0,
            costas_bw=0.045,
            max_freq_offset_hz=12.0,
            constellation_len=max(1, round(31.25 * 0.125)),
        )

        # Coarse carrier acquisition probe (~3 kHz complex buffer)
        self._probe_decim = max(1, int(ctx.ch_rate // 3000.0))
        self._probe_rate = ctx.ch_rate / self._probe_decim
        self._probe_phase = 0
        self._probe_buf = np.zeros(0, dtype=np.complex64)
        self._probe_win: Optional[np.ndarray] = None
        self._coarse_hz: float = 0.0
        self._no_char_samples: int = 0
        self._last_cr: bool = False

        # Differential + Varicode state
        self._prev_raw: int = 0
        self._have_raw: bool = False
        self._last_zero: bool = False
        self._bit_acc: str = ""
        self.chars_ok: int = 0
        self.log = IncrementalTextLog(max_chars=8192, max_lines=200)

    @classmethod
    def channel_edges(
        cls, mode: str, bw: float, ch_rate: float, out_fs: int
    ) -> Optional[Tuple[float, float]]:
        pb = 0.5 * bw
        sb = min(pb + max(0.15 * bw, 120.0), 0.45 * ch_rate)
        pb = min(pb, 0.9 * sb)
        return (pb, sb)

    def reset(self) -> None:
        super().reset()
        self.mon_nco.reset()
        self.bpsk.reset()
        self.bpsk.set_carrier_hz(0.0)
        self._probe_phase = 0
        self._probe_buf = np.zeros(0, dtype=np.complex64)
        self._coarse_hz = 0.0
        self._no_char_samples = 0
        self._last_cr = False
        self._prev_raw = 0
        self._have_raw = False
        self._last_zero = False
        self._bit_acc = ""
        self.chars_ok = 0
        self.log.reset()

    def _acquire_carrier(self, y: np.ndarray) -> None:
        n_in = y.size
        sub = y[self._probe_phase::self._probe_decim]
        self._probe_phase = (self._probe_phase - n_in) % self._probe_decim
        if sub.size == 0:
            return
        self._probe_buf = np.concatenate((self._probe_buf, sub))[-512:]
        if self._probe_buf.size < 256:
            return

        snr = self.bpsk.snr_db()
        if snr is not None and snr > 3.0 and self._no_char_samples < int(self.ch_rate * 3.0):
            return

        buf = self._probe_buf
        if self._probe_win is None or self._probe_win.size != buf.size:
            self._probe_win = np.hanning(buf.size).astype(np.float32)
        nfft = 1024
        spec = np.abs(np.fft.fftshift(np.fft.fft(buf * self._probe_win, nfft)))
        freqs = np.fft.fftshift(np.fft.fftfreq(nfft, 1.0 / self._probe_rate))
        lim = max(30.0, 0.5 * self.bw - 20.0)
        mask = np.abs(freqs) <= lim
        if not mask.any():
            return
        band = spec[mask]
        f_band = freqs[mask]
        med = float(np.median(band)) + 1e-20
        idx = int(np.argmax(band))
        if band[idx] < 5.5 * med:
            return
        est_hz = float(f_band[idx])
        if abs(est_hz - self._coarse_hz) > 6.0:
            self._coarse_hz = est_hz
            self.bpsk.set_carrier_hz(est_hz)
            self.bpsk.reset()
            self._have_raw = False
            self._bit_acc = ""
            self._last_zero = False
            self._no_char_samples = 0

    def _push_symbol(self, sym: complex) -> None:
        raw = 1 if sym.real >= 0.0 else 0
        if not self._have_raw:
            self._prev_raw = raw
            self._have_raw = True
            return
        bit = 0 if (raw ^ self._prev_raw) else 1
        self._prev_raw = raw

        if bit == 0:
            if self._last_zero:
                if self._bit_acc.endswith("0"):
                    cw = self._bit_acc[:-1]
                else:
                    cw = self._bit_acc
                if cw:
                    ch = VARICODE_TO_CHAR.get(cw)
                    if ch is not None:
                        self._emit_char(ch)
                self._bit_acc = ""
            else:
                self._last_zero = True
                if self._bit_acc:
                    self._bit_acc += "0"
        else:
            self._last_zero = False
            self._bit_acc += "1"
            if len(self._bit_acc) > 14:
                self._bit_acc = ""

    def _emit_char(self, ch: str) -> None:
        code = ord(ch)
        if code == 0x0D:
            self._last_cr = True
            self.log.append(chr(10))
            self.chars_ok += 1
            self._no_char_samples = 0
        elif code == 0x0A:
            if not self._last_cr:
                self.log.append(chr(10))
            self._last_cr = False
            self.chars_ok += 1
            self._no_char_samples = 0
        elif code == 0x09:
            self._last_cr = False
            self.log.append(" ")
            self.chars_ok += 1
            self._no_char_samples = 0
        elif 0x20 <= code <= 0x7E:
            self._last_cr = False
            self.log.append(ch)
            self.chars_ok += 1
            self._no_char_samples = 0

    @property
    def carrier_offset_hz(self) -> float:
        return float(self._coarse_hz + self.bpsk.freq_offset_hz())

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        if self.channel_lpf is not None:
            y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)

        self._no_char_samples += int(y.size)
        self._acquire_carrier(y)

        syms = self.bpsk.process(y)
        for s in syms:
            self._push_symbol(complex(s))

        mon = self.mon_nco.process(y).real
        audio = self._audio_chain(mon)

        if not capture_diag:
            return audio, None

        snr = self.bpsk.snr_db()
        locked = snr is not None and snr > 2.5
        offset_hz = self.carrier_offset_hz
        widgets: List[Dict[str, object]] = [
            {
                "id": "lock",
                "type": "badge",
                "label": "Carrier",
                "value": "LOCKED" if locked else "SEARCHING",
                "tone": "ok" if locked else "warn",
            },
            {
                "id": "offset",
                "type": "metric",
                "label": "Offset",
                "value": f"{offset_hz:+.1f}" if locked else "--",
                "unit": "Hz" if locked else "",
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
            self.log.widget("text", "Decoded Text", mono=True),
        ]
        const_w = self.build_constellation(
            self.bpsk.constellation_points(),
            label="PSK31 BPSK",
            scale=1.2,
            ref=[[-1.0, 0.0], [1.0, 0.0]],
        )
        widgets.append(const_w)

        half_khz = round(0.5 * self.bw / 1000.0, 2)
        markers = [{"x": round(offset_hz / 1000.0, 3), "label": "RX", "color": "#f0c36d"}]
        widgets.append(
            self.build_spectrum(
                y,
                self.ch_rate,
                -0.5 * self.bw,
                0.5 * self.bw,
                label=f"Passband (±{half_khz} kHz)",
                x_unit="kHz",
                x_scale=1000.0,
                complex_in=True,
                markers=markers,
                y_min=-85.0,
                y_max=5.0,
            )
        )
        return audio, widgets
