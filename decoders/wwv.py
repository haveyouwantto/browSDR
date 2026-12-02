"""WWV / WWVH 100 Hz BCD time-code decoder built on top of SAM."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np
from scipy import signal

from .base import DecoderContext
from .common import Decimator, DcBlocker, IncrementalTextLog, LinearResampler, Nco
from .sam import SAMDecoder

_MARKER_SECS = frozenset((9, 19, 29, 39, 49, 59))


def _encode_bcd(value: int, weights: Tuple[int, ...]) -> List[str]:
    """Encode an integer into LSB-first BCD bits according to ``weights``."""
    rem = int(value)
    out: List[str] = []
    # Standard BCD encodes each decimal digit separately; caller splits digits.
    for w in weights:
        out.append("1" if (rem & w) else "0")
    return out


def encode_wwv_frame(
    dt_utc: datetime,
    *,
    dut1: float = 0.0,
    dst1: bool = False,
    dst2: bool = False,
    lsw: bool = False,
) -> List[str]:
    """Encode a UTC minute ``dt_utc`` into a 60-symbol WWV 100 Hz frame.

    Symbol ``0`` is ``'-'`` (omitted 100 Hz pulse at ``:00``); symbols ``9, 19, 29, 39, 49, 59``
    are ``'P'`` position markers; all other seconds are ``'0'`` or ``'1'``.
    """
    if dt_utc.tzinfo is not None:
        dt_utc = dt_utc.astimezone(timezone.utc)
    bits = ["0"] * 60
    bits[0] = "-"
    for s in _MARKER_SECS:
        bits[s] = "P"

    if dst1:
        bits[2] = "1"
    if lsw:
        bits[3] = "1"

    year = dt_utc.year % 100
    y_t, y_u = divmod(year, 10)
    for idx, b in enumerate(_encode_bcd(y_u, (1, 2, 4, 8))):
        bits[4 + idx] = b
    for idx, b in enumerate(_encode_bcd(y_t, (1, 2, 4, 8))):
        bits[51 + idx] = b

    m_t, m_u = divmod(dt_utc.minute, 10)
    for idx, b in enumerate(_encode_bcd(m_u, (1, 2, 4, 8))):
        bits[10 + idx] = b
    for idx, b in enumerate(_encode_bcd(m_t, (1, 2, 4))):
        bits[15 + idx] = b

    h_t, h_u = divmod(dt_utc.hour, 10)
    for idx, b in enumerate(_encode_bcd(h_u, (1, 2, 4, 8))):
        bits[20 + idx] = b
    for idx, b in enumerate(_encode_bcd(h_t, (1, 2))):
        bits[25 + idx] = b

    doy = dt_utc.timetuple().tm_yday
    d_h, rem = divmod(doy, 100)
    d_t, d_u = divmod(rem, 10)
    for idx, b in enumerate(_encode_bcd(d_u, (1, 2, 4, 8))):
        bits[30 + idx] = b
    for idx, b in enumerate(_encode_bcd(d_t, (1, 2, 4, 8))):
        bits[35 + idx] = b
    for idx, b in enumerate(_encode_bcd(d_h, (1, 2))):
        bits[40 + idx] = b

    dut_tenths = int(round(abs(float(dut1)) * 10.0))
    dut_tenths = min(7, max(0, dut_tenths))
    bits[50] = "1" if dut1 >= 0.0 else "0"
    if dst2:
        bits[55] = "1"
    for idx, b in enumerate(_encode_bcd(dut_tenths, (1, 2, 4))):
        bits[56 + idx] = b
    return bits


class WWVDecoder(SAMDecoder):
    """SAM-backed NIST WWV / WWVH 100 Hz BCD time-code decoder."""

    modes = ("WWV",)
    titles = {"WWV": "WWV · 100 Hz Time Code"}

    WWV_FS = 1000.0
    ENV_DECIM = 10
    ENV_FS = 100.0  # 10 ms per envelope sample
    DT_MS = 1000.0 / ENV_FS

    def __init__(self, ctx: DecoderContext) -> None:
        super().__init__(ctx)
        self._wwv_dcblock = DcBlocker(ctx.ch_rate, 25.0)
        d1 = max(1, int(ctx.ch_rate // 2000.0))
        r1 = ctx.ch_rate / d1
        self._wwv_decim: Optional[Decimator] = (
            Decimator(ctx.ch_rate, d1, passband=min(250.0, 0.4 * r1))
            if d1 > 1
            else None
        )
        self._rs_wwv = LinearResampler(r1, self.WWV_FS)
        self._nco_100 = Nco(self.WWV_FS, 100.0)

        # Ringing-free 51-tap Hann FIR (~29 Hz noise BW, nulls at 40 Hz & DC image)
        taps = np.hanning(53)[1:-1].astype(np.float32)
        taps /= np.sum(taps)
        self._env_taps = taps
        self._zi_100: Optional[np.ndarray] = None
        self._env_phase: int = 0

        # Envelope floor/peak & Schmitt slicer state (100 Hz)
        self._sample_idx: int = 0
        self._env_hist: List[float] = []
        self._env_floor: float = 0.0
        self._env_peak: float = 0.0
        self._floor_tick: int = 0
        self._key_down: bool = False
        self._state_down: bool = False
        self._dur_ms: float = 0.0
        self._debounce_cnt: int = 0
        self._rise_idx: int = -1

        # 1-pps & 60-second WWV frame state
        self._prev_rise_idx: int = -1
        self._prev_bit: str = ""
        self._last_p_idx: int = -1
        self._mod10_aligned: bool = False
        self._sec_mod10: int = 0
        self._frame_synced: bool = False
        self._sec: int = 0
        self._p_mismatch: int = 0
        self._bits: List[Optional[str]] = [None] * 60
        self._unsync_bits: List[str] = []
        self._last_pulse_label: str = "--"
        self._last_pulse_tone: str = "neutral"
        self._last_logged_key: str = ""
        self.frames_ok: int = 0
        self.log = IncrementalTextLog(max_chars=8192, max_lines=200)

    def reset(self) -> None:
        super().reset()
        self._wwv_dcblock.reset()
        if self._wwv_decim is not None:
            self._wwv_decim.reset()
        self._rs_wwv.reset()
        self._nco_100.reset()
        self._zi_100 = None
        self._env_phase = 0
        self._sample_idx = 0
        self._env_hist.clear()
        self._env_floor = 0.0
        self._env_peak = 0.0
        self._floor_tick = 0
        self._key_down = False
        self._state_down = False
        self._dur_ms = 0.0
        self._debounce_cnt = 0
        self._rise_idx = -1
        self._prev_rise_idx = -1
        self._prev_bit = ""
        self._last_p_idx = -1
        self._mod10_aligned = False
        self._sec_mod10 = 0
        self._frame_synced = False
        self._sec = 0
        self._p_mismatch = 0
        self._bits = [None] * 60
        self._unsync_bits.clear()
        self._last_pulse_label = "--"
        self._last_pulse_tone = "neutral"
        self._last_logged_key = ""
        self.frames_ok = 0
        self.log.reset()

    def _bcd(self, indices: Tuple[int, ...], weights: Tuple[int, ...]) -> Optional[int]:
        val = 0
        for idx, w in zip(indices, weights):
            b = self._bits[idx]
            if b == "1":
                val += w
            elif b != "0":
                return None
        return val

    def _bit_val(self, idx: int) -> Optional[int]:
        b = self._bits[idx]
        if b == "1":
            return 1
        if b == "0":
            return 0
        return None

    def _decode_fields(self) -> Dict[str, object]:
        y_u = self._bcd((4, 5, 6, 7), (1, 2, 4, 8))
        if y_u is not None and y_u > 9:
            y_u = None
        y_t = self._bcd((51, 52, 53, 54), (1, 2, 4, 8))
        if y_t is not None and y_t > 9:
            y_t = None

        m_u = self._bcd((10, 11, 12, 13), (1, 2, 4, 8))
        if m_u is not None and m_u > 9:
            m_u = None
        m_t = self._bcd((15, 16, 17), (1, 2, 4))
        if m_t is not None and m_t > 5:
            m_t = None

        h_u = self._bcd((20, 21, 22, 23), (1, 2, 4, 8))
        if h_u is not None and h_u > 9:
            h_u = None
        h_t = self._bcd((25, 26), (1, 2))
        if h_t is not None and h_t > 2:
            h_t = None
        if h_t == 2 and h_u is not None and h_u > 3:
            h_u = None

        d_u = self._bcd((30, 31, 32, 33), (1, 2, 4, 8))
        if d_u is not None and d_u > 9:
            d_u = None
        d_t = self._bcd((35, 36, 37, 38), (1, 2, 4, 8))
        if d_t is not None and d_t > 9:
            d_t = None
        d_h = self._bcd((40, 41), (1, 2))
        if d_h is not None and d_h > 3:
            d_h = None

        doy: Optional[int] = None
        if d_h is not None and d_t is not None and d_u is not None:
            cand = d_h * 100 + d_t * 10 + d_u
            if 1 <= cand <= 366:
                doy = cand

        year: Optional[int] = None
        if y_t is not None and y_u is not None:
            year = 2000 + y_t * 10 + y_u

        month: Optional[int] = None
        day: Optional[int] = None
        if year is not None and doy is not None:
            try:
                dt = datetime(year, 1, 1) + timedelta(days=doy - 1)
                if dt.year == year:
                    month, day = dt.month, dt.day
            except Exception:  # noqa: BLE001
                pass

        dut_sign = self._bit_val(50)
        dut_mag = self._bcd((56, 57, 58), (1, 2, 4))
        dut1: Optional[float] = None
        if dut_sign is not None and dut_mag is not None:
            dut1 = (1.0 if dut_sign else -1.0) * (dut_mag * 0.1)

        dst1 = self._bit_val(2)
        lsw = self._bit_val(3)
        dst2 = self._bit_val(55)
        return {
            "y_t": y_t,
            "y_u": y_u,
            "year": year,
            "month": month,
            "day": day,
            "d_h": d_h,
            "d_t": d_t,
            "d_u": d_u,
            "doy": doy,
            "h_t": h_t,
            "h_u": h_u,
            "m_t": m_t,
            "m_u": m_u,
            "dut1": dut1,
            "dst1": dst1,
            "dst2": dst2,
            "lsw": lsw,
        }

    def progressive_time_text(self) -> str:
        """Return a human-readable UTC clock string revealing each digit as bits arrive."""
        if not self._frame_synced:
            if self._mod10_aligned:
                return f"20??-??-?? ??:??:?{self._sec_mod10} UTC  (aligning :00)"
            return "20??-??-?? ??:??:?? UTC  (searching :00)"

        f = self._decode_fields()
        y_t, y_u = f["y_t"], f["y_u"]
        year_str = f"20{y_t if y_t is not None else '?'}{y_u if y_u is not None else '?'}"
        if f["month"] is not None and f["day"] is not None:
            date_str = f"{year_str}-{f['month']:02d}-{f['day']:02d}"
        else:
            date_str = f"{year_str}-??-??"

        hr_str = f"{f['h_t'] if f['h_t'] is not None else '?'}{f['h_u'] if f['h_u'] is not None else '?'}"
        min_str = f"{f['m_t'] if f['m_t'] is not None else '?'}{f['m_u'] if f['m_u'] is not None else '?'}"
        sec_str = f"{self._live_sec():02d}"

        extras: List[str] = []
        if f["doy"] is not None:
            extras.append(f"DOY {f['doy']:03d}")
        elif f["d_u"] is not None or f["d_t"] is not None or f["d_h"] is not None:
            dh = f["d_h"] if f["d_h"] is not None else "?"
            dt = f["d_t"] if f["d_t"] is not None else "?"
            du = f["d_u"] if f["d_u"] is not None else "?"
            extras.append(f"DOY {dh}{dt}{du}")
        if f["dut1"] is not None:
            extras.append(f"DUT1 {f['dut1']:+.1f}s")

        tail = ("  " + "  ".join(extras)) if extras else ""
        return f"{date_str} {hr_str}:{min_str}:{sec_str} UTC{tail}"

    def _live_sec(self) -> int:
        if (
            self._frame_synced
            and self._sec == 59
            and self._prev_rise_idx >= 0
            and not self._state_down
            and (self._sample_idx - self._prev_rise_idx) >= 120
        ):
            return 0
        return self._sec

    def _frame_bits_text(self) -> str:
        if not self._frame_synced:
            if not self._unsync_bits:
                return "--"
            return "".join(self._unsync_bits[-30:])
        groups: List[str] = []
        for start in range(0, 60, 10):
            chunk = "".join(
                (self._bits[i] if self._bits[i] is not None else ".")
                for i in range(start, start + 10)
            )
            if chunk.replace(".", ""):
                groups.append(chunk)
        return " ".join(groups) if groups else "--"

    def _commit_minute_log(self) -> None:
        if not self._frame_synced:
            return
        f = self._decode_fields()
        if f["h_t"] is None or f["h_u"] is None or f["m_t"] is None or f["m_u"] is None:
            return
        hr = int(f["h_t"]) * 10 + int(f["h_u"])
        mn = int(f["m_t"]) * 10 + int(f["m_u"])
        if f["year"] is not None and f["month"] is not None and f["day"] is not None:
            date_part = f"{f['year']:04d}-{f['month']:02d}-{f['day']:02d}"
        else:
            y_t = f["y_t"] if f["y_t"] is not None else "?"
            y_u = f["y_u"] if f["y_u"] is not None else "?"
            date_part = f"20{y_t}{y_u}-??-??"
        key = f"{date_part} {hr:02d}:{mn:02d}"
        if key == self._last_logged_key:
            return
        self._last_logged_key = key
        self.frames_ok += 1

        tags: List[str] = []
        if f["doy"] is not None:
            tags.append(f"DOY {f['doy']:03d}")
        if f["dut1"] is not None:
            tags.append(f"DUT1 {f['dut1']:+.1f}s")
        dst1, dst2 = f["dst1"], f["dst2"]
        if dst1 is not None and dst2 is not None:
            if dst1 and dst2:
                tags.append("DST")
            elif not dst1 and not dst2:
                tags.append("STD")
            elif dst1 and not dst2:
                tags.append("DST+1")
            else:
                tags.append("DST-1")
        if f["lsw"]:
            tags.append("LEAP")
        suffix = ("  " + "  ".join(tags)) if tags else ""
        self.log.append(f"{key} UTC{suffix}" + chr(10))

    def _on_pulse(self, rise_idx: int, dur_ms: float) -> None:
        if dur_ms < 90.0 or dur_ms > 900.0:
            return
        if dur_ms < 335.0:
            bit = "0"
            self._last_pulse_label = f"0 ({dur_ms:.0f}ms)"
            self._last_pulse_tone = "neutral"
        elif dur_ms < 635.0:
            bit = "1"
            self._last_pulse_label = f"1 ({dur_ms:.0f}ms)"
            self._last_pulse_tone = "info"
        else:
            bit = "P"
            self._last_pulse_label = f"P ({dur_ms:.0f}ms)"
            self._last_pulse_tone = "ok"

        if self._prev_rise_idx < 0:
            self._prev_rise_idx = rise_idx
            self._prev_bit = bit
            self._unsync_bits.append(bit)
            if bit == "P":
                self._last_p_idx = rise_idx
            return

        dt_ms = (rise_idx - self._prev_rise_idx) * self.DT_MS

        # Exact :59 (P0) -> :00 (hole) -> :01 minute boundary detection
        if (
            1800.0 <= dt_ms <= 2200.0
            and self._prev_bit == "P"
            and (not self._frame_synced or self._sec == 59)
        ):
            if self._frame_synced:
                self._commit_minute_log()
            self._bits = [None] * 60
            self._bits[0] = "-"
            self._bits[1] = bit
            self._sec = 1
            self._frame_synced = True
            self._mod10_aligned = True
            self._sec_mod10 = 1
            self._p_mismatch = 0
            self._prev_rise_idx = rise_idx
            self._prev_bit = bit
            return

        n_step = int(round(dt_ms / 1000.0))
        if not (1 <= n_step <= 10 and abs(dt_ms - n_step * 1000.0) <= 240.0):
            # Timing glitch / long fade: reset pulse epoch tracking without nuking synced frame
            self._prev_rise_idx = rise_idx
            self._prev_bit = bit
            self._unsync_bits = [bit]
            if bit == "P":
                self._last_p_idx = rise_idx
            return

        if self._frame_synced:
            prev_sec = self._sec
            new_sec = prev_sec + n_step
            if new_sec >= 60:
                self._commit_minute_log()
                self._bits = [None] * 60
                self._bits[0] = "-"
                new_sec %= 60
            for missed in range(prev_sec + 1, min(new_sec, 60)):
                if missed != 0 and self._bits[missed] is None:
                    self._bits[missed] = "?"
            self._sec = new_sec
            self._bits[self._sec] = bit

            if bit == "P":
                if (self._sec % 10) == 9:
                    self._p_mismatch = 0
                else:
                    self._p_mismatch += 1
                    if self._p_mismatch >= 2:
                        self._frame_synced = False
                        self._p_mismatch = 0
            elif (self._sec % 10) == 9:
                self._p_mismatch += 1
                if self._p_mismatch >= 2:
                    self._frame_synced = False
                    self._p_mismatch = 0

            if self._frame_synced and self._sec == 59:
                self._commit_minute_log()
        else:
            if self._mod10_aligned:
                self._sec_mod10 = (self._sec_mod10 + n_step) % 10
            if bit == "P":
                if self._last_p_idx >= 0:
                    p_dt = (rise_idx - self._last_p_idx) * self.DT_MS
                    k10 = round(p_dt / 10000.0)
                    if k10 >= 1 and abs(p_dt - k10 * 10000.0) <= 280.0:
                        self._mod10_aligned = True
                        self._sec_mod10 = 9
                self._last_p_idx = rise_idx
            self._unsync_bits.append(bit)
            if len(self._unsync_bits) > 40:
                del self._unsync_bits[0]

        self._prev_rise_idx = rise_idx
        self._prev_bit = bit

    def _push_env_sample(self, e: float) -> None:
        self._sample_idx += 1
        self._env_hist.append(e)
        if len(self._env_hist) > 400:
            del self._env_hist[0]
        self._floor_tick += 1
        if len(self._env_hist) < 20:
            self._env_floor = min(self._env_hist)
        elif self._floor_tick >= 20:
            self._floor_tick = 0
            self._env_floor = float(np.percentile(self._env_hist, 25))

        if e > self._env_peak:
            self._env_peak = 0.65 * self._env_peak + 0.35 * e
        else:
            self._env_peak = 0.996 * self._env_peak + 0.004 * e
        if self._env_peak < self._env_floor:
            self._env_peak = self._env_floor

        span = self._env_peak - self._env_floor
        active_sig = span > 1e-6 and self._env_peak > 2.0 * max(self._env_floor, 1e-12)
        th_hi = self._env_floor + 0.48 * span
        th_lo = self._env_floor + 0.30 * span
        raw_down = active_sig and (e >= th_lo if self._key_down else e >= th_hi)
        self._key_down = raw_down

        if raw_down != self._state_down:
            self._debounce_cnt += 1
            if self._debounce_cnt >= 2:  # 20 ms deglitch
                confirmed_dur = max(0.0, self._dur_ms - self.DT_MS)
                if self._state_down:
                    self._on_pulse(self._rise_idx, confirmed_dur)
                    self._state_down = False
                else:
                    self._state_down = True
                    self._rise_idx = self._sample_idx - 1
                self._dur_ms = 2.0 * self.DT_MS
                self._debounce_cnt = 0
            else:
                self._dur_ms += self.DT_MS
        else:
            self._debounce_cnt = 0
            self._dur_ms += self.DT_MS

    def process(
        self, y: np.ndarray, capture_diag: bool = False
    ) -> Tuple[np.ndarray, Optional[List[Dict[str, object]]]]:
        if self.channel_lpf is not None:
            y = self._sos(self.channel_lpf, y, "_zi_chan", complex_zi=True)
        z, locked = self._sync_am_iq(y, capture_diag=capture_diag)
        raw_bb = z.real if locked else np.abs(y).astype(np.float32)

        # Extract 100 Hz subcarrier before audio AGC
        bb_ac = self._wwv_dcblock.process(raw_bb)
        c_bb = bb_ac.astype(np.complex64, copy=False)
        z1 = self._wwv_decim.process(c_bb) if self._wwv_decim is not None else c_bb
        z_1k = self._rs_wwv.process(z1.real) if z1.size else np.zeros(0, dtype=np.float32)
        if z_1k.size:
            zb = self._nco_100.process(z_1k.astype(np.complex64, copy=False))
            if self._zi_100 is None:
                self._zi_100 = np.zeros(self._env_taps.size - 1, dtype=np.complex64)
            bb_100, self._zi_100 = signal.lfilter(
                self._env_taps, [1.0], zb, zi=self._zi_100
            )
            env_1k = np.abs(bb_100)
            sub = env_1k[self._env_phase :: self.ENV_DECIM]
            self._env_phase = (self._env_phase - env_1k.size) % self.ENV_DECIM
            for e in sub:
                self._push_env_sample(float(e))

        audio = self.dcblock.process(raw_bb)
        audio = self._audio_chain(audio)
        diag_iq = z if locked else y

        if not capture_diag:
            return audio, None

        freq_hz = self.carrier_offset_hz
        ratio = float(np.clip(self._sam_ratio, 0.0, 1.0))
        live_sec = self._live_sec()
        if self._frame_synced:
            sync_val = f"SYNC :{live_sec:02d}"
            sync_tone = "ok"
        elif self._mod10_aligned:
            sync_val = f"10s :{self._sec_mod10}"
            sync_tone = "info"
        else:
            sync_val = "SEARCHING"
            sync_tone = "warn"

        f = self._decode_fields() if self._frame_synced else {}
        dut1 = f.get("dut1")
        dst1, dst2, lsw = f.get("dst1"), f.get("dst2"), f.get("lsw")
        dst_val = "--"
        if dst1 is not None and dst2 is not None:
            dst_val = "DST" if (dst1 and dst2) else ("STD" if (not dst1 and not dst2) else "TRANS")
            if lsw:
                dst_val += "+LS"

        widgets: List[Dict[str, object]] = [
            {
                "id": "lock",
                "type": "badge",
                "label": "SAM",
                "value": "LOCKED" if self._sam_locked_out else ("TRACKING" if self._sam_locked else "ACQUIRING"),
                "tone": "ok" if self._sam_locked_out else "warn",
            },
            {
                "id": "sync",
                "type": "badge",
                "label": "Frame",
                "value": sync_val,
                "tone": sync_tone,
            },
            {
                "id": "pulse",
                "type": "badge",
                "label": "Pulse",
                "value": self._last_pulse_label,
                "tone": self._last_pulse_tone,
            },
            {
                "id": "offset",
                "type": "metric",
                "label": "Offset",
                "value": f"{freq_hz:+.1f}" if self._sam_locked else "--",
                "unit": "Hz",
            },
            {
                "id": "snr",
                "type": "metric",
                "label": "Carrier SNR",
                "value": f"{self._sam_snr_db:.1f}" if self._sam_snr_db is not None else "--",
                "unit": "dB",
            },
            {
                "id": "dut1",
                "type": "metric",
                "label": "DUT1",
                "value": f"{dut1:+.1f}" if dut1 is not None else "--",
                "unit": "s" if dut1 is not None else "",
            },
            {
                "id": "dst",
                "type": "metric",
                "label": "Scale",
                "value": dst_val,
                "unit": "",
            },
            {
                "id": "time",
                "type": "text",
                "label": "WWV UTC Time",
                "value": self.progressive_time_text(),
                "mono": True,
            },
            {
                "id": "bits",
                "type": "text",
                "label": "Frame Bits (s=0..59)",
                "value": self._frame_bits_text(),
                "mono": True,
            },
            self.log.widget("text_log", "Decoded Minutes", mono=True),
            {
                "id": "coherence",
                "type": "meter",
                "label": "SAM Coherence",
                "value": round(ratio, 3),
                "min": 0.0,
                "max": 1.0,
                "display": f"{ratio * 100:.0f}%",
                "tone": "ok" if ratio > 0.2 else "warn",
            },
            self.build_constellation(diag_iq, label="Baseband IQ"),
        ]
        return audio, widgets
