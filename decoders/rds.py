"""FM Broadcast RDS / RBDS (IEC 62106) 57 kHz BPSK & group decoder."""

from __future__ import annotations

from collections import deque
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

from .common import LinearResampler, Nco, lowpass, steep_lowpass

# Standard IEC 62106 Programme Type (PTY) names (indices 0..31).
PTY_NAMES: Tuple[str, ...] = (
    "None",
    "News",
    "Current Affairs",
    "Information",
    "Sport",
    "Education",
    "Drama",
    "Culture",
    "Science",
    "Varied",
    "Pop Music",
    "Rock Music",
    "Easy Listening",
    "Light Classical",
    "Serious Classical",
    "Other Music",
    "Weather",
    "Finance",
    "Children's",
    "Social Affairs",
    "Religion",
    "Phone-In",
    "Travel",
    "Leisure",
    "Jazz Music",
    "Country Music",
    "National Music",
    "Oldies Music",
    "Folk Music",
    "Documentary",
    "Alarm Test",
    "Alarm",
)

# IEC 62106 Annex B offset words (10-bit).
OFFSET_A = 0x0FC
OFFSET_B = 0x198
OFFSET_C = 0x168
OFFSET_CP = 0x350
OFFSET_D = 0x1B4

_ALL_OFFSETS = (OFFSET_A, OFFSET_B, OFFSET_C, OFFSET_CP, OFFSET_D)
_OFFSET_NAMES = {
    OFFSET_A: 0,
    OFFSET_B: 1,
    OFFSET_C: 2,
    OFFSET_CP: 2,
    OFFSET_D: 3,
}

# Generator polynomial: g(x) = x^10 + x^8 + x^7 + x^5 + x^4 + x^3 + 1 (0x5B9)
_POLY = 0x5B9

# IEC 62106 Annex E G0/G1 extended characters (0x80..0xFF); 0x20..0x7E follow ASCII.
_RDS_EXT_CHARS: Dict[int, str] = {
    0x80: "á", 0x81: "à", 0x82: "é", 0x83: "è", 0x84: "í", 0x85: "ì", 0x86: "ó", 0x87: "ò",
    0x88: "ú", 0x89: "ù", 0x8A: "Ñ", 0x8B: "Ç", 0x8C: "Ş", 0x8D: "β", 0x8E: "¡", 0x8F: "Ĳ",
    0x90: "â", 0x91: "ä", 0x92: "ê", 0x93: "ë", 0x94: "î", 0x95: "ï", 0x96: "ô", 0x97: "ö",
    0x98: "û", 0x99: "ü", 0x9A: "ñ", 0x9B: "ç", 0x9C: "ş", 0x9D: "ğ", 0x9E: "ı", 0x9F: "ĳ",
    0xA0: "ª", 0xA1: "α", 0xA2: "©", 0xA3: "‰", 0xA4: "Ğ", 0xA5: "ě", 0xA6: "ň", 0xA7: "ő",
    0xA8: "π", 0xA9: "€", 0xAA: "£", 0xAB: "$", 0xAC: "←", 0xAD: "↑", 0xAE: "→", 0xAF: "↓",
    0xB0: "º", 0xB1: "¹", 0xB2: "²", 0xB3: "³", 0xB4: "±", 0xB5: "İ", 0xB6: "ń", 0xB7: "ű",
    0xB8: "µ", 0xB9: "¿", 0xBA: "÷", 0xBB: "°", 0xBC: "¼", 0xBD: "½", 0xBE: "¾", 0xBF: "§",
    0xC0: "Á", 0xC1: "À", 0xC2: "É", 0xC3: "È", 0xC4: "Í", 0xC5: "Ì", 0xC6: "Ó", 0xC7: "Ò",
    0xC8: "Ú", 0xC9: "Ù", 0xCA: "Ř", 0xCB: "Č", 0xCC: "Š", 0xCD: "Ž", 0xCE: "Đ", 0xCF: "Ŀ",
    0xD0: "Â", 0xD1: "Ä", 0xD2: "Ê", 0xD3: "Ë", 0xD4: "Î", 0xD5: "Ï", 0xD6: "Ô", 0xD7: "Ö",
    0xD8: "Û", 0xD9: "Ü", 0xDA: "ř", 0xDB: "č", 0xDC: "š", 0xDD: "ž", 0xDE: "đ", 0xDF: "ŀ",
    0xE0: "Ã", 0xE1: "Å", 0xE2: "Æ", 0xE3: "Œ", 0xE4: "ŷ", 0xE5: "Ý", 0xE6: "Õ", 0xE7: "Ø",
    0xE8: "Þ", 0xE9: "Ŋ", 0xEA: "Ŕ", 0xEB: "Ć", 0xEC: "Ś", 0xED: "Ź", 0xEE: "Ŧ", 0xEF: "ð",
    0xF0: "ã", 0xF1: "å", 0xF2: "æ", 0xF3: "œ", 0xF4: "ŵ", 0xF5: "ý", 0xF6: "õ", 0xF7: "ø",
    0xF8: "þ", 0xF9: "ŋ", 0xFA: "ŕ", 0xFB: "ć", 0xFC: "ś", 0xFD: "ź", 0xFE: "ŧ", 0xFF: " ",
}


def _crc10_bits(val: int, width: int) -> int:
    reg = 0
    for shift in range(width - 1, -1, -1):
        top = (reg >> 9) & 1
        reg = ((reg << 1) | ((val >> shift) & 1)) & 0x3FF
        if top:
            reg ^= _POLY & 0x3FF
    return reg


def _build_crc_luts() -> Tuple[Tuple[int, ...], Tuple[int, ...]]:
    hi = tuple(_crc10_bits(b << 18, 26) for b in range(256))
    lo = tuple(_crc10_bits(b << 10, 18) for b in range(256))
    return hi, lo


_LUT_HI, _LUT_LO = _build_crc_luts()


def rds_syndrome(word26: int) -> int:
    """Compute the 10-bit IEC 62106 syndrome ``word26(x) mod g(x)``."""
    return (
        _LUT_HI[(word26 >> 18) & 0xFF]
        ^ _LUT_LO[(word26 >> 10) & 0xFF]
        ^ (word26 & 0x3FF)
    )


def rds_encode_block(info16: int, offset: int) -> int:
    """Encode a 16-bit information word into a 26-bit RDS block with ``offset``."""
    info16 &= 0xFFFF
    rem = _LUT_HI[(info16 >> 8) & 0xFF] ^ _LUT_LO[info16 & 0xFF]
    return (info16 << 10) | (rem ^ (offset & 0x3FF))


def decode_rds_char(byte_val: int) -> str:
    b = byte_val & 0xFF
    if 0x20 <= b <= 0x7E:
        return chr(b)
    if b in _RDS_EXT_CHARS:
        return _RDS_EXT_CHARS[b]
    return " "


def _rrc_taps(sps: int = 8, alpha: float = 1.0, num_taps: int = 25) -> np.ndarray:
    """Root-raised-cosine chip matched filter taps at ``sps`` samples per chip."""
    half = num_taps // 2
    t = np.arange(-half, half + 1, dtype=np.float64) / float(sps)
    h = np.zeros_like(t)
    for i, ti in enumerate(t):
        if abs(ti) < 1e-12:
            h[i] = 1.0 - alpha + (4.0 * alpha / np.pi)
        elif alpha > 0.0 and abs(abs(4.0 * alpha * ti) - 1.0) < 1e-9:
            h[i] = (alpha / np.sqrt(2.0)) * (
                (1.0 + 2.0 / np.pi) * np.sin(np.pi / (4.0 * alpha))
                + (1.0 - 2.0 / np.pi) * np.cos(np.pi / (4.0 * alpha))
            )
        else:
            num = np.sin(np.pi * ti * (1.0 - alpha)) + 4.0 * alpha * ti * np.cos(
                np.pi * ti * (1.0 + alpha)
            )
            den = np.pi * ti * (1.0 - (4.0 * alpha * ti) ** 2)
            h[i] = num / den
    h /= np.sum(h)
    return h.astype(np.float32)


class _BitStreamSync:
    """One half-bit phase candidate for 26-bit RDS block synchronization."""

    def __init__(self) -> None:
        self.raw_prev: int = 0
        self.reg: int = 0
        self.bits_seen: int = 0
        self.cand_blk: int = -1
        self.cand_wait: int = 0

    def reset(self) -> None:
        self.raw_prev = 0
        self.reg = 0
        self.bits_seen = 0
        self.cand_blk = -1
        self.cand_wait = 0

    def push_raw(self, raw_bit: int) -> Optional[int]:
        """Push differentially-encoded raw bit; return matched block idx (0..3) on 2nd consecutive match."""
        b = raw_bit ^ self.raw_prev
        self.raw_prev = raw_bit
        self.reg = ((self.reg << 1) | b) & 0x3FFFFFF
        self.bits_seen += 1
        if self.bits_seen < 26:
            return None

        if self.cand_wait > 0:
            self.cand_wait -= 1
            if self.cand_wait > 0:
                return None
            syn = rds_syndrome(self.reg)
            exp_blk = (self.cand_blk + 1) & 3
            matched = False
            if exp_blk == 0 and syn == OFFSET_A:
                matched = True
            elif exp_blk == 1 and syn == OFFSET_B:
                matched = True
            elif exp_blk == 2 and syn in (OFFSET_C, OFFSET_CP):
                matched = True
            elif exp_blk == 3 and syn == OFFSET_D:
                matched = True
            self.cand_blk = -1
            if matched:
                return exp_blk

        syn = rds_syndrome(self.reg)
        blk = _OFFSET_NAMES.get(syn)
        if blk is not None:
            self.cand_blk = blk
            self.cand_wait = 26
        return None


class RdsDecoder:
    """57 kHz RDS/RBDS physical + data-link decoder operating on FM MPX."""

    RDS_FS = 19_000.0  # 16 samples/bit = 8 samples/half-bit (2375 Hz chip rate)

    def __init__(self, ch_rate: float) -> None:
        self.ch_rate = float(ch_rate)

        # 57 kHz baseband downconversion & 2-stage decimation -> 19 kHz
        self.nco_57 = Nco(self.ch_rate, 57_000.0)
        self.lpf1 = lowpass(self.ch_rate, 6_000.0, order=4, atten=55.0)
        self.d1 = max(1, int(self.ch_rate // 57_000.0))
        self.r1 = self.ch_rate / self.d1
        self.lpf2 = steep_lowpass(self.r1, 2_400.0, 3_600.0, atten=60.0)
        self.resampler = LinearResampler(self.r1, self.RDS_FS)

        self._rrc = _rrc_taps(sps=8, alpha=1.0, num_taps=25)
        self._zi_rrc: Optional[np.ndarray] = None
        self._zi1: Optional[np.ndarray] = None
        self._zi2: Optional[np.ndarray] = None
        self._d1_phase: int = 0

        # AGC + Gardner TED (2 samples/chip = 4750 Hz, nominal 4.0 samples/step)
        self._rms: float = 0.0
        self._buf = np.zeros(0, dtype=np.complex64)
        self._mu: float = 0.0
        self._omega_sym: float = 4.0
        self._mid_flag: bool = False
        self._s_mid: complex = 0j
        self._s_prev: complex = 0j

        # 2nd-order BPSK Costas loop at 2375 Hz chip rate
        self._phi: float = 0.0
        self._freq: float = 0.0
        self._max_df: float = float(2.0 * np.pi * 25.0 / 2375.0)
        self._i_pow: float = 0.0
        self._q_pow: float = 0.0

        # Dual-phase Manchester bit formation + constellation ring
        self._chip_parity: int = 0
        self._z_prev: complex = 0j
        self._have_z_prev: bool = False
        self._phase_score: List[float] = [0.0, 0.0]
        self._locked_phase: int = 0
        self._const_ring: deque = deque(maxlen=128)

        # Bit / block / group state
        self._synced: bool = False
        self._search = (_BitStreamSync(), _BitStreamSync())
        self._sync_raw_prev: int = 0
        self._blk_reg: int = 0
        self._blk_bits: int = 0
        self._blk_idx: int = 0
        self._bad_run: int = 0
        self._blk_history: deque = deque(maxlen=50)

        self._grp_words: List[Optional[int]] = [None, None, None, None]
        self._grp_ver_b: bool = False

        # Decoded RDS programme fields
        self.pi: Optional[int] = None
        self._pi_cand: Optional[int] = None
        self._pi_cand_cnt: int = 0
        self.tp: bool = False
        self.ta: bool = False
        self.ms: Optional[bool] = None
        self.pty: Optional[int] = None
        self.groups_ok: int = 0
        self.ct_str: str = ""

        self._ps_chars: List[str] = [" "] * 8
        self._ps_seen: List[bool] = [False] * 4
        self._ptyn_chars: List[str] = [" "] * 8
        self._ptyn_seen: List[bool] = [False] * 2
        self._rt_chars: List[str] = [" "] * 64
        self._rt_seen: bool = False
        self._rt_end: int = 64
        self._rt_ab: Optional[int] = None

    def reset(self) -> None:
        self.nco_57.reset()
        self.resampler.reset()
        self._zi_rrc = None
        self._zi1 = None
        self._zi2 = None
        self._d1_phase = 0

        self._rms = 0.0
        self._buf = np.zeros(0, dtype=np.complex64)
        self._mu = 0.0
        self._omega_sym = 4.0
        self._mid_flag = False
        self._s_mid = 0j
        self._s_prev = 0j

        self._phi = 0.0
        self._freq = 0.0
        self._i_pow = 0.0
        self._q_pow = 0.0

        self._chip_parity = 0
        self._z_prev = 0j
        self._have_z_prev = False
        self._phase_score = [0.0, 0.0]
        self._locked_phase = 0
        self._const_ring.clear()

        self._clear_sync_state()
        self._clear_program_data()

    def _clear_sync_state(self) -> None:
        self._synced = False
        self._search[0].reset()
        self._search[1].reset()
        self._sync_raw_prev = 0
        self._blk_reg = 0
        self._blk_bits = 0
        self._blk_idx = 0
        self._bad_run = 0
        self._blk_history.clear()
        self._grp_words = [None, None, None, None]
        self._grp_ver_b = False

    def _clear_program_data(self) -> None:
        self.pi = None
        self._pi_cand = None
        self._pi_cand_cnt = 0
        self.tp = False
        self.ta = False
        self.ms = None
        self.pty = None
        self.groups_ok = 0
        self.ct_str = ""
        self._ps_chars = [" "] * 8
        self._ps_seen = [False] * 4
        self._ptyn_chars = [" "] * 8
        self._ptyn_seen = [False] * 2
        self._rt_chars = [" "] * 64
        self._rt_seen = False
        self._rt_end = 64
        self._rt_ab = None

    # -- physical layer ---------------------------------------------------
    def process(self, mpx: np.ndarray) -> None:
        if mpx.size == 0:
            return
        z57 = self.nco_57.process(mpx)
        if self._zi1 is None:
            self._zi1 = np.zeros((self.lpf1.shape[0], 2), dtype=np.complex64)
        z1, self._zi1 = signal.sosfilt(self.lpf1, z57, zi=self._zi1)
        if self.d1 > 1:
            n_in = z1.size
            z1 = z1[self._d1_phase::self.d1]
            self._d1_phase = (self._d1_phase - n_in) % self.d1
        if z1.size == 0:
            return

        if self._zi2 is None:
            self._zi2 = np.zeros((self.lpf2.shape[0], 2), dtype=np.complex64)
        z2, self._zi2 = signal.sosfilt(self.lpf2, z1, zi=self._zi2)
        z19 = self.resampler.process(z2)
        if z19.size == 0:
            return

        if self._zi_rrc is None:
            self._zi_rrc = np.zeros(len(self._rrc) - 1, dtype=np.complex64)
        zm, self._zi_rrc = signal.lfilter(self._rrc, [1.0], z19, zi=self._zi_rrc)

        blk_rms = float(np.sqrt(np.mean(zm.real * zm.real + zm.imag * zm.imag) + 1e-12))
        if self._rms <= 0.0:
            self._rms = blk_rms
        else:
            self._rms = 0.85 * self._rms + 0.15 * blk_rms
        x = (zm / np.float32(max(self._rms, 1e-6))).astype(np.complex64, copy=False)

        buf = np.concatenate((self._buf, x)) if self._buf.size else x
        L = int(buf.size)
        if L < 4:
            self._buf = buf
            return

        mu = self._mu
        omega = self._omega_sym
        mid_flag = self._mid_flag
        s_mid = self._s_mid
        s_prev = self._s_prev

        while mu < L - 2:
            i = int(mu)
            f = mu - i
            s = complex(buf[i]) * (1.0 - f) + complex(buf[i + 1]) * f
            if mid_flag:
                s_mid = s
                mid_flag = False
            else:
                ted = float(np.real((s - s_prev) * np.conj(s_mid)))
                if ted > 2.0:
                    ted = 2.0
                elif ted < -2.0:
                    ted = -2.0
                omega = min(4.06, max(3.94, omega - 0.0005 * ted))
                mu -= 0.025 * ted
                s_prev = s
                mid_flag = True
                self._on_chip(s)
            mu += omega

        consume = max(0, min(L - 2, int(mu)))
        self._buf = buf[consume:].copy()
        self._mu = mu - consume
        self._omega_sym = omega
        self._mid_flag = mid_flag
        self._s_mid = s_mid
        self._s_prev = s_prev

    def _on_chip(self, s_c: complex) -> None:
        # 2nd-order Costas BPSK carrier loop at 2375 Hz
        rot = np.exp(-1j * self._phi)
        z = s_c * rot
        zr = z.real
        zi = z.imag
        err = (zr * zi) / (zr * zr + zi * zi + 0.05)

        self._phi = float((self._phi + self._freq + 0.045 * err) % (2.0 * np.pi))
        self._freq = float(min(self._max_df, max(-self._max_df, self._freq + 0.0012 * err)))

        self._i_pow = 0.98 * self._i_pow + 0.02 * (zr * zr)
        self._q_pow = 0.98 * self._q_pow + 0.02 * (zi * zi)

        if not self._have_z_prev:
            self._z_prev = z
            self._have_z_prev = True
            self._chip_parity = 0
            return

        par = self._chip_parity
        self._chip_parity = 1 - par
        sym = 0.5 * (self._z_prev - z)
        self._phase_score[par] = 0.98 * self._phase_score[par] + 0.02 * (-self._z_prev.real * zr)
        self._z_prev = z

        raw_bit = 1 if sym.real >= 0.0 else 0

        if self._synced:
            if par == self._locked_phase:
                self._const_ring.append(np.complex64(sym))
                self._push_locked_raw(raw_bit)
        else:
            best_par = 0 if self._phase_score[0] >= self._phase_score[1] else 1
            if par == best_par:
                self._const_ring.append(np.complex64(sym))
            matched_blk = self._search[par].push_raw(raw_bit)
            if matched_blk is not None:
                self._synced = True
                self._locked_phase = par
                self._sync_raw_prev = raw_bit
                self._blk_reg = 0
                self._blk_bits = 0
                self._blk_idx = (matched_blk + 1) & 3
                self._bad_run = 0
                self._blk_history.clear()
                self._blk_history.append(1)
                self._grp_words = [None, None, None, None]
                self._grp_ver_b = False
                self._on_valid_block(matched_blk, (self._search[par].reg >> 10) & 0xFFFF, False)

    # -- data-link / group layer ------------------------------------------
    def _push_locked_raw(self, raw_bit: int) -> None:
        b = raw_bit ^ self._sync_raw_prev
        self._sync_raw_prev = raw_bit
        self._blk_reg = ((self._blk_reg << 1) | b) & 0x3FFFFFF
        self._blk_bits += 1
        if self._blk_bits < 26:
            return
        self._blk_bits = 0

        syn = rds_syndrome(self._blk_reg)
        blk = self._blk_idx
        self._blk_idx = (blk + 1) & 3

        valid = False
        ver_b = False
        if blk == 0 and syn == OFFSET_A:
            valid = True
        elif blk == 1 and syn == OFFSET_B:
            valid = True
        elif blk == 2 and syn == OFFSET_C:
            valid = True
        elif blk == 2 and syn == OFFSET_CP:
            valid = True
            ver_b = True
        elif blk == 3 and syn == OFFSET_D:
            valid = True

        if valid:
            self._bad_run = 0
            self._blk_history.append(1)
            self._on_valid_block(blk, (self._blk_reg >> 10) & 0xFFFF, ver_b)
        else:
            self._bad_run += 1
            self._blk_history.append(0)
            if blk == 0:
                self._grp_words = [None, None, None, None]
                self._grp_ver_b = False
            elif blk == 3:
                self._decode_group()
            bad_recent = len(self._blk_history) >= 40 and sum(self._blk_history) < 12
            if self._bad_run >= 20 or bad_recent:
                self._clear_sync_state()

    def _on_valid_block(self, blk: int, word: int, ver_b: bool) -> None:
        if blk == 0:
            self._grp_words = [word, None, None, None]
            self._grp_ver_b = False
            self._handle_pi(word)
            return

        self._grp_words[blk] = word
        if blk == 2:
            self._grp_ver_b = ver_b
        if blk == 3:
            self._decode_group()

    def _handle_pi(self, pi_word: int) -> None:
        if self.pi is None:
            if self._pi_cand == pi_word:
                self._pi_cand_cnt += 1
            else:
                self._pi_cand = pi_word
                self._pi_cand_cnt = 1
            if self._pi_cand_cnt >= 1:
                self.pi = pi_word
        elif pi_word != self.pi:
            if self._pi_cand == pi_word:
                self._pi_cand_cnt += 1
            else:
                self._pi_cand = pi_word
                self._pi_cand_cnt = 1
            if self._pi_cand_cnt >= 2:
                self._clear_program_data()
                self.pi = pi_word
        else:
            self._pi_cand = None
            self._pi_cand_cnt = 0

    def _decode_group(self) -> None:
        a, b, c, d = self._grp_words
        if b is None:
            return
        self.groups_ok += 1

        if self._grp_ver_b and c is not None and self.pi is None:
            self._handle_pi(c)

        grp_type = (b >> 12) & 0x0F
        ver = (b >> 11) & 1
        self.tp = bool((b >> 10) & 1)
        self.pty = (b >> 5) & 0x1F

        if grp_type == 0:
            self.ta = bool((b >> 4) & 1)
            self.ms = bool((b >> 3) & 1)
            seg = b & 0x03
            if d is not None:
                self._ps_chars[seg * 2] = decode_rds_char((d >> 8) & 0xFF)
                self._ps_chars[seg * 2 + 1] = decode_rds_char(d & 0xFF)
                self._ps_seen[seg] = True

        elif grp_type == 2:
            ab = (b >> 4) & 1
            if self._rt_ab is not None and ab != self._rt_ab:
                self._rt_chars = [" "] * 64
                self._rt_seen = False
                self._rt_end = 64
            self._rt_ab = ab
            seg = b & 0x0F
            if ver == 0:
                base = seg * 4
                if c is not None:
                    self._write_rt_pair(base, c)
                if d is not None:
                    self._write_rt_pair(base + 2, d)
            else:
                base = seg * 2
                if d is not None:
                    self._write_rt_pair(base, d)

        elif grp_type == 4 and ver == 0 and c is not None and d is not None:
            mjd = ((b & 0x03) << 15) | ((c >> 1) & 0x7FFF)
            hour = ((c & 1) << 4) | ((d >> 12) & 0x0F)
            minute = (d >> 6) & 0x3F
            tz_sign = -1 if (d & 0x20) else 1
            tz_half = d & 0x1F
            if mjd > 0 and 0 <= hour < 24 and 0 <= minute < 60 and tz_half <= 26:
                total_min = (hour * 60 + minute + tz_sign * tz_half * 30) % (24 * 60)
                lh, lm = divmod(total_min, 60)
                self.ct_str = f"{lh:02d}:{lm:02d}"

        elif grp_type == 10 and ver == 0:
            seg = b & 0x01
            base = seg * 4
            if c is not None:
                self._ptyn_chars[base] = decode_rds_char((c >> 8) & 0xFF)
                self._ptyn_chars[base + 1] = decode_rds_char(c & 0xFF)
            if d is not None:
                self._ptyn_chars[base + 2] = decode_rds_char((d >> 8) & 0xFF)
                self._ptyn_chars[base + 3] = decode_rds_char(d & 0xFF)
            if c is not None or d is not None:
                self._ptyn_seen[seg] = True

    def _write_rt_pair(self, pos: int, word: int) -> None:
        if pos < 0 or pos + 1 >= 64:
            return
        self._rt_seen = True
        for i, byte_val in enumerate(((word >> 8) & 0xFF, word & 0xFF)):
            idx = pos + i
            if byte_val == 0x0D:
                if idx < self._rt_end:
                    self._rt_end = idx
                self._rt_chars[idx] = " "
            else:
                self._rt_chars[idx] = decode_rds_char(byte_val)

    # -- telemetry output -------------------------------------------------
    def snr_db(self) -> Optional[float]:
        if self._i_pow <= 0.0 and self._q_pow <= 0.0:
            return None
        q = max(self._q_pow, 1e-6)
        sig = max(self._i_pow - self._q_pow, 1e-6)
        return float(np.clip(10.0 * np.log10(sig / q), -5.0, 35.0))

    def constellation_points(self) -> np.ndarray:
        if not self._const_ring:
            return np.zeros(0, dtype=np.complex64)
        pts = np.asarray(self._const_ring, dtype=np.complex64)
        rms = float(np.sqrt(np.mean(pts.real * pts.real + pts.imag * pts.imag)))
        if rms > 1e-6:
            pts = (pts / np.float32(rms)).astype(np.complex64, copy=False)
        return pts

    @property
    def ps(self) -> str:
        if not any(self._ps_seen):
            return ""
        return "".join(self._ps_chars).rstrip()

    @property
    def rt(self) -> str:
        if not self._rt_seen:
            return ""
        return "".join(self._rt_chars[:self._rt_end]).rstrip()

    @property
    def ptyn(self) -> str:
        if not any(self._ptyn_seen):
            return ""
        return "".join(self._ptyn_chars).strip()

    @property
    def pty_name(self) -> str:
        if self.pty is None or self.pty >= len(PTY_NAMES):
            return ""
        return PTY_NAMES[self.pty]

    def quality_pct(self) -> Optional[int]:
        if not self._blk_history:
            return None
        return int(round(100.0 * sum(self._blk_history) / len(self._blk_history)))

    def snapshot(self) -> Dict[str, object]:
        snr = self.snr_db()
        signal_present = snr is not None and snr > 2.5
        return {
            "synced": self._synced,
            "signal_present": signal_present,
            "pi": self.pi,
            "ps": self.ps,
            "rt": self.rt,
            "pty": self.pty,
            "pty_name": self.pty_name,
            "ptyn": self.ptyn,
            "tp": self.tp,
            "ta": self.ta,
            "ms": self.ms,
            "ct": self.ct_str,
            "snr_db": snr,
            "groups_ok": self.groups_ok,
            "quality_pct": self.quality_pct(),
        }
