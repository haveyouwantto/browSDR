"""Wi-Fi beacon / probe-response receiver.

Two PHYs: 802.11b 1 Mb/s DSSS (long preamble) and 802.11a/g OFDM at the
rate-1/2 rates (6, 12, 24 Mb/s).  Only frames with a correct FCS are reported.
"""
from __future__ import annotations

import zlib

import numpy as np
from numba import njit
from scipy.signal import firwin, resample_poly

from .channelizer import Capture, band_power, runs

RATE = 20_000_000


# 6 GHz channel numbers overlap 2.4 GHz ones; a +1000 offset keeps the key unique.
SIX_GHZ_BASE = 1000


def channel_freq(ch: int) -> int:
    if ch >= SIX_GHZ_BASE:
        return 5_950_000_000 + 5_000_000 * (ch - SIX_GHZ_BASE)
    if ch == 14:
        return 2_484_000_000
    return (2_407_000_000 if ch < 14 else 5_000_000_000) + 5_000_000 * ch


def channel_label(ch: int) -> int:
    return ch - SIX_GHZ_BASE if ch >= SIX_GHZ_BASE else ch


CHANNELS = {c: channel_freq(c) for c in
            [*range(1, 15), *range(36, 65, 4), *range(100, 145, 4), *range(149, 166, 4),
             *(SIX_GHZ_BASE + c for c in range(1, 234, 4))]}


def channelise(capture: Capture, fs: float, offset: float) -> np.ndarray:
    """One channel of the capture at 20 MS/s."""
    decim = int(round(fs / RATE))
    if decim < 1 or abs(fs / decim - RATE) > 1:
        raise ValueError("sample rate must be a multiple of 20 MS/s")
    taps = np.ones(1) if decim == 1 else firwin(8 * decim + 1, 9.5e6, fs=fs)
    return capture.channel(taps, fs, offset, decim)


# -- MAC layer ---------------------------------------------------------------

_CIPHERS = {1: "WEP-40", 2: "TKIP", 4: "CCMP", 5: "WEP-104", 6: "AES-CMAC",
            8: "GCMP", 9: "GCMP-256", 10: "CCMP-256", 11: "BIP-GMAC-128",
            12: "BIP-GMAC-256", 13: "BIP-CMAC-256"}
_AKMS = {1: "WPA2-EAP", 2: "WPA2-PSK", 3: "FT-WPA2-EAP", 4: "FT-WPA2-PSK",
         5: "WPA2-EAP", 6: "WPA2-PSK", 7: "TDLS", 8: "WPA3-SAE", 9: "FT-WPA3-SAE",
         10: "AP-PEER-KEY", 11: "WPA2-EAP-192", 12: "WPA2-EAP-192",
         13: "FT-WPA2-EAP-192", 14: "FILS-SHA256", 15: "FILS-SHA384",
         16: "FT-FILS-SHA256", 17: "FT-FILS-SHA384", 18: "OWE",
         19: "FT-WPA2-PSK-384", 20: "WPA2-PSK-384", 24: "WPA3-SAE-EXT",
         25: "FT-WPA3-SAE-EXT"}

_HT_RATES_20 = (6.5, 13, 19.5, 26, 39, 52, 58.5, 65)
_VHT_RATES_20 = _HT_RATES_20 + (78, 86.7)
_HE_RATES_20 = (8.6, 17.2, 25.8, 34.4, 51.6, 68.8, 77.4, 86.0,
                103.2, 114.7, 129.0, 143.4)
_EHT_RATES_20 = _HE_RATES_20 + (154.9, 172.1)
# data subcarriers per bandwidth; the rates above are for the 20 MHz column
_HT_VHT_CARRIERS = {20: 52, 40: 108, 80: 234, 160: 468}
_HE_CARRIERS = {20: 234, 40: 468, 80: 980, 160: 1960, 320: 3920}


def parse_frame(psdu: bytes) -> dict | None:
    """Parse a beacon or probe response whose FCS is correct."""
    if len(psdu) < 40 or zlib.crc32(psdu[:-4]).to_bytes(4, "little") != psdu[-4:]:
        return None
    if psdu[0] not in (0x80, 0x50):
        return None
    capability = int.from_bytes(psdu[34:36], "little")
    out = {"type": "beacon" if psdu[0] == 0x80 else "probe resp",
           "bssid": ":".join(f"{b:02X}" for b in psdu[16:22]),
           "ssid": "", "channel": None}
    if len(psdu) >= 36:
        interval_tu = int.from_bytes(psdu[32:34], "little")
        tsf = int.from_bytes(psdu[24:32], "little")
        out["beacon_interval_tu"] = interval_tu
        out["beacon_interval"] = round(interval_tu * 1.024)
        out["tsf_us"] = tsf
        out["uptime"] = int(tsf / 1e6)

    rates, security = [], []
    ht_cap = ht_op = vht_cap = vht_op = None
    he_cap = he_op = eht_cap = eht_op = None
    he_6ghz_width = he_6ghz_channel = he_vht_width = None
    ds_channel = None
    rsn = None
    country = country_env = country_power = None
    stations = util = admission = None
    dtim_count = dtim_period = None
    bss_color = None
    bss_color_partial = bss_color_disabled = False
    twt_required = False
    wpa = wmm = wps = False

    i, body = 36, psdu[:-4]
    while i + 2 <= len(body):
        tag, n = body[i], body[i + 1]
        val = body[i + 2:i + 2 + n]
        if len(val) != n:
            break
        if tag == 0:
            out["ssid"] = val.rstrip(b"\0").decode("utf-8", "replace")
        elif tag in (1, 50):                        # supported / extended rates
            rates += [(b & 0x7F) * 0.5 for b in val if b & 0x7F]
        elif tag == 3 and n == 1:
            ds_channel = val[0]
        elif tag == 5 and n >= 2:
            dtim_count, dtim_period = val[0], val[1]
        elif tag == 7 and n >= 3:
            code = val[:2].decode("ascii", "replace").strip()
            if code:
                country = code
            country_env = {0x20: "", ord("I"): "indoor", ord("O"): "outdoor"}.get(val[2], "")
            powers, j = [], 3
            while j + 3 <= n and val[j] != 201:      # country extension triplet
                powers.append(val[j + 2] - 256 if val[j + 2] > 127 else val[j + 2])
                j += 3
            if powers:
                country_power = max(powers)
        elif tag == 11 and n >= 5:                  # QBSS load
            stations = int.from_bytes(val[0:2], "little")
            util = round(val[2] * 100 / 255, 1)
            admission = int.from_bytes(val[3:5], "little")
        elif tag == 45 and n >= 26:
            ht_cap = val
        elif tag == 48 and n >= 2:
            rsn = val
        elif tag == 61 and n >= 2:
            ht_op = val
        elif tag == 191 and n >= 12:
            vht_cap = val
        elif tag == 192 and n >= 5:
            vht_op = val
        elif tag == 221 and val[:3] == b"\x00\x50\xf2" and len(val) >= 4:
            kind = val[3]
            if kind == 1:
                wpa = True
            elif kind == 2:
                wmm = True
            elif kind == 4:
                wps = True
        elif tag == 255 and n >= 2:
            ext, ext_val = val[0], val[1:]
            if ext == 35 and len(ext_val) >= 17:
                he_cap = ext_val
            elif ext == 36 and len(ext_val) >= 6:
                he_op = ext_val
            elif ext == 106 and len(ext_val) >= 5:
                eht_op = ext_val
            elif ext == 108 and len(ext_val) >= 11:
                eht_cap = ext_val
        i += 2 + n

    twt = []
    if he_cap is not None:
        if he_cap[0] & 0x02:
            twt.append("req")
        if he_cap[0] & 0x04:
            twt.append("resp")
        if len(he_cap) >= 3 and he_cap[2] & 0x10:
            twt.append("bcast")
        if len(he_cap) >= 4 and he_cap[3] & 0x40:
            twt.append("flex")

    # -- channel, band and bandwidth -----------------------------------------
    channel = ds_channel
    if ht_op is not None:
        channel = ht_op[0] if channel is None else channel
    if he_op is not None:
        params = int.from_bytes(he_op[0:4], "little")
        color_info = (params >> 24) & 0xFF
        bss_color = color_info & 0x3F
        bss_color_partial = bool(color_info & 0x40)
        bss_color_disabled = bool(color_info & 0x80)
        twt_required = bool(params & 0x8)
        pos = 6
        if params & (1 << 14):                      # VHT operation information
            if len(he_op) >= pos + 3:
                he_vht_width = {1: 80, 2: 160, 3: "80+80"}.get(he_op[pos])
            pos += 3
        if params & (1 << 15):                      # co-hosted BSSID indicator
            pos += 1
        if params & (1 << 17) and len(he_op) >= pos + 5:   # 6 GHz operation info
            six = he_op[pos:pos + 5]
            he_6ghz_channel = six[0]
            he_6ghz_width = (20, 40, 80, 160)[six[1] & 3]
            channel = he_6ghz_channel
    if twt_required:
        twt.append("required")

    six_ghz = he_6ghz_channel is not None
    band = "6 GHz" if six_ghz else ("5 GHz" if channel is not None and channel > 14 else
                                    "2.4 GHz" if channel is not None else
                                    "5 GHz" if (vht_cap or eht_cap) else "")

    width = None
    if ht_op is not None:
        width = 40 if (ht_op[1] & 3) in (1, 3) else 20
    elif ht_cap is not None and int.from_bytes(ht_cap[0:2], "little") & 0x0002:
        width = 20                                # capable of 40, operation unknown
    if vht_op is not None:
        width = {0: width or 20, 1: 80, 2: 160, 3: "80+80"}.get(vht_op[0], width)
    elif he_vht_width is not None:
        width = he_vht_width
    if he_6ghz_width is not None:
        width = he_6ghz_width
    if eht_op is not None and eht_op[0] & 0x01 and len(eht_op) >= 8:
        ewidth = eht_op[5] & 0x07                 # EHT operation information
        width = (20, 40, 80, 160, 320)[ewidth] if ewidth < 5 else width
    if width is None and (channel is not None or ht_cap or vht_cap or he_cap or eht_cap):
        width = 20
    max_width = _max_width(band, width, ht_cap, vht_cap, he_cap, eht_cap)

    # -- PHY generation -------------------------------------------------------
    if eht_cap is not None:
        wifi, phy = "Wi-Fi 7", "802.11be"
    elif he_cap is not None:
        wifi, phy = ("Wi-Fi 6E" if six_ghz else "Wi-Fi 6"), "802.11ax"
    elif vht_cap is not None:
        wifi, phy = "Wi-Fi 5", "802.11ac"
    elif ht_cap is not None:
        wifi, phy = "Wi-Fi 4", "802.11n"
    elif band == "2.4 GHz":
        wifi, phy = "802.11b/g", "802.11b/g"
    elif band == "5 GHz":
        wifi, phy = "802.11a", "802.11a"
    else:
        wifi = phy = ""

    # -- security -------------------------------------------------------------
    rsn_info = _parse_rsn(rsn) if rsn else None
    if wpa:
        security.append("WPA")
    if rsn_info:
        akms = rsn_info["akm"] or ["RSN"]
        if "WPA2-PSK" in akms and "WPA3-SAE" in akms:
            akms = ["WPA2/WPA3-PSK"] + [a for a in akms
                                         if a not in ("WPA2-PSK", "WPA3-SAE")]
        security += akms
    if not security:
        security = ["WEP" if capability & 0x10 else "open"]

    # -- useful extras --------------------------------------------------------
    max_rate = streams = None
    if width is not None:
        if eht_cap is not None:
            max_rate, streams = _eht_max_rate(eht_cap, width)
        elif he_cap is not None:
            max_rate, streams = _he_max_rate(he_cap, width)
        elif vht_cap is not None:
            max_rate, streams = _vht_max_rate(vht_cap, width)
        elif ht_cap is not None:
            max_rate, streams = _ht_max_rate(ht_cap, width)
    if max_rate is None and rates:
        max_rate = max(rates)

    out.update({
        "channel": channel, "band": band, "width": width, "max_width": max_width,
        "wifi": wifi, "phy": phy,
        "security": "/".join(dict.fromkeys(security)),
    })
    if channel is not None:
        freq = (5_950_000_000 + 5_000_000 * channel if six_ghz
                else channel_freq(channel))
        out["freq_mhz"] = round(freq / 1e6, 1)
    if max_rate is not None:
        out["max_rate"] = round(max_rate, 1)
    if streams:
        out["streams"] = streams
    speed_text = _max_speed_text(band, rates, width, ht_cap, vht_cap, he_cap, eht_cap)
    if speed_text:
        out["max_speed"] = speed_text
    if rsn_info and rsn_info["pmf"]:
        out["pmf"] = rsn_info["pmf"]
    if wps:
        out["wps"] = True
    if wmm:
        out["wmm"] = True
    if country:
        out["country"] = country
    if country_env:
        out["country_env"] = country_env
    if country_power is not None:
        out["country_power"] = country_power
    if stations is not None:
        out["stations"] = stations
    if util is not None:
        out["util"] = util
    if admission is not None and admission != 0xFFFF:
        out["admission"] = admission
    if dtim_period is not None:
        out["dtim_period"] = dtim_period
        out["dtim_count"] = dtim_count
        out["dtim"] = dtim_period
    if bss_color is not None:
        out["bss_color"] = bss_color
        if bss_color_partial:
            out["bss_color_partial"] = True
        if bss_color_disabled:
            out["bss_color_disabled"] = True
    if twt:
        out["twt"] = "+".join(twt)
    return out


def _suite(suite: bytes, names: dict, wpa_names: dict | None = None) -> str:
    if len(suite) < 4:
        return ""
    if suite[:3] == b"\x00\x0f\xac":
        return names.get(suite[3], f"{suite[3]:02X}")
    if suite[:3] == b"\x00\x50\xf2":
        return (wpa_names or names).get(suite[3], "WPA")
    if suite[:3] == b"\x50\x6f\x9a" and suite[3] == 2:
        return "DPP"
    return suite.hex().upper()


def _parse_rsn(rsn: bytes) -> dict:
    """RSN element: AKMs, ciphers and management-frame protection."""
    info = {"version": None, "group": "", "pairwise": [], "akm": [],
            "caps": 0, "pmf": ""}
    if len(rsn) < 2:
        return info
    info["version"] = int.from_bytes(rsn[0:2], "little")
    if len(rsn) < 6:
        return info
    info["group"] = _suite(rsn[2:6], _CIPHERS)
    pos = 6
    if pos + 2 > len(rsn):
        return info
    count = int.from_bytes(rsn[pos:pos + 2], "little")
    pos += 2
    for _ in range(count):
        if pos + 4 > len(rsn):
            return info
        info["pairwise"].append(_suite(rsn[pos:pos + 4], _CIPHERS))
        pos += 4
    if pos + 2 > len(rsn):
        return info
    count = int.from_bytes(rsn[pos:pos + 2], "little")
    pos += 2
    for _ in range(count):
        if pos + 4 > len(rsn):
            return info
        info["akm"].append(_suite(rsn[pos:pos + 4], _AKMS,
                                  {1: "WPA-EAP", 2: "WPA-PSK"}))
        pos += 4
    if pos + 2 <= len(rsn):
        info["caps"] = int.from_bytes(rsn[pos:pos + 2], "little")
        if info["caps"] & 0x0080:
            info["pmf"] = "required"
        elif info["caps"] & 0x0040:
            info["pmf"] = "capable"
    return info


def _width_mhz(width) -> int:
    if width == "80+80":
        return 160                               # two 80 MHz segments
    return int(width or 20)


def _best_rate(pairs, table, width, sgi: bool,
               carriers: dict) -> tuple[float | None, int | None]:
    """Highest PHY rate and the largest number of spatial streams."""
    base = carriers[20]
    factor = carriers.get(_width_mhz(width), base) / base
    factor *= 10 / 9 if sgi else 1.0
    best = 0.0
    stream_count = 0
    for nss, mcs in pairs:
        if nss > 0 and 0 <= mcs < len(table):
            stream_count = max(stream_count, nss)
            best = max(best, table[mcs] * nss * factor)
    return best or None, stream_count or None


def _ht_max_rate(cap: bytes, width) -> tuple[float | None, int | None]:
    if len(cap) < 13:
        return None, None
    info = int.from_bytes(cap[0:2], "little")
    mask = int.from_bytes(cap[3:13], "little")
    sgi = bool(info & (0x20 if _width_mhz(width) <= 20 else 0x40))
    pairs = []
    for nss in range(1, 5):
        highest = None
        for mcs in range((nss - 1) * 8, nss * 8):
            if mask & (1 << mcs):
                highest = mcs & 7
        if highest is not None:
            pairs.append((nss, highest))
    return _best_rate(pairs, _HT_RATES_20, width, sgi, _HT_VHT_CARRIERS)


def _vht_max_rate(cap: bytes, width) -> tuple[float | None, int | None]:
    if len(cap) < 6:
        return None, None
    info = int.from_bytes(cap[0:4], "little")
    rx_map = int.from_bytes(cap[4:6], "little")
    sgi = bool(info & (0x20 if _width_mhz(width) <= 80 else 0x40))
    pairs = []
    for nss in range(1, 9):
        code = (rx_map >> (2 * (nss - 1))) & 3
        if code != 3:
            pairs.append((nss, {0: 7, 1: 8, 2: 9}[code]))
    return _best_rate(pairs, _VHT_RATES_20, width, sgi, _HT_VHT_CARRIERS)


def _he_max_rate(cap: bytes, width) -> tuple[float | None, int | None]:
    # HE capability: 6 MAC + 11 PHY bytes, then two 2-byte maps per bandwidth.
    if len(cap) < 19:
        return None, None
    w = _width_mhz(width)
    offset = 25 if width == "80+80" else 21 if w >= 160 else 17
    if offset + 2 > len(cap):
        offset = 17
    rx_map = int.from_bytes(cap[offset:offset + 2], "little")
    pairs = []
    for nss in range(1, 9):
        code = (rx_map >> (2 * (nss - 1))) & 3
        if code != 3:
            pairs.append((nss, {0: 7, 1: 9, 2: 11}[code]))
    return _best_rate(pairs, _HE_RATES_20, width, False, _HE_CARRIERS)


def _eht_max_rate(cap: bytes, width) -> tuple[float | None, int | None]:
    # EHT capability: 11 fixed bytes, then 3-byte MCS/NSS maps per bandwidth.
    if len(cap) < 14:
        return None, None
    w = _width_mhz(width)
    group = 0 if w <= 80 else 1 if w < 320 else 2
    offset = 11 + 3 * group
    if offset + 3 > len(cap):
        offset = 11
    b0, b1, b2 = cap[offset:offset + 3]
    pairs = []
    for mcs, nss in ((9, b0 & 0x0F), (11, b1 & 0x0F), (13, b2 & 0x0F)):
        if nss:
            pairs.append((nss, mcs))
    return _best_rate(pairs, _EHT_RATES_20, width, False, _HE_CARRIERS)





def _max_width(band, width, ht_cap, vht_cap, he_cap, eht_cap) -> int | None:
    """Largest channel width the AP advertises a capability for."""
    if width is None:
        return None
    best = _width_mhz(width)
    if ht_cap is not None and int.from_bytes(ht_cap[0:2], "little") & 0x0002:
        best = max(best, 40)
    if vht_cap is not None and band != "2.4 GHz":
        info = int.from_bytes(vht_cap[0:4], "little")
        best = max(best, 160 if info & 0x000C else 80)
    if he_cap is not None and len(he_cap) >= 7:
        phy0 = he_cap[6]
        if phy0 & 0x18:                          # 160 or 80+80 MHz in 5 GHz
            best = max(best, 160)
        elif phy0 & 0x04:                        # 40/80 MHz in 5 GHz
            best = max(best, 80)
        elif phy0 & 0x02:                        # 40 MHz in 2.4 GHz
            best = max(best, 40)
    if eht_cap is not None and len(eht_cap) >= 3:
        if band == "6 GHz" and eht_cap[2] & 0x02:    # 320 MHz in 6 GHz
            best = max(best, 320)
        elif band != "2.4 GHz":
            best = max(best, 160)
    return best


def _speed_rate(rate: float) -> str:
    return f"{rate:.0f}" if rate >= 100 else f"{rate:g}"


def _mode_width(width, maximum: int):
    """Width usable by one PHY generation; keep ``80+80`` when it fits."""
    if width == "80+80" and maximum >= 160:
        return width
    return min(_width_mhz(width), maximum)


def _max_speed_text(band, rates, width, ht_cap, vht_cap, he_cap, eht_cap) -> str:
    """Per-generation maxima, e.g. ``b11/g54/n300(2)/ax574(2)``."""
    parts = []

    def add(prefix: str, result) -> None:
        rate, nss = result
        if rate:
            parts.append(f"{prefix}{_speed_rate(rate)}" + (f"({nss})" if nss else ""))

    if band == "2.4 GHz":
        b = max((r for r in rates if r in (1.0, 2.0, 5.5, 11.0)), default=None)
        g = max((r for r in rates if r >= 6), default=None)
        if b is not None:
            parts.append("b" + _speed_rate(b))
        if g is not None:
            parts.append("g" + _speed_rate(g))
    elif band == "5 GHz":
        a = max((r for r in rates if r >= 6), default=None)
        if a is not None:
            parts.append("a" + _speed_rate(a))

    if ht_cap is not None and band in ("2.4 GHz", "5 GHz"):
        add("n", _ht_max_rate(ht_cap, _mode_width(width, 40)))
    if vht_cap is not None and band == "5 GHz":
        add("ac", _vht_max_rate(vht_cap, _mode_width(width, 160)))
    if he_cap is not None:
        add("ax", _he_max_rate(he_cap, _mode_width(width, 160)))
    if eht_cap is not None:
        add("be", _eht_max_rate(eht_cap, _mode_width(width, 320)))
    return "/".join(parts)


# -- 802.11b, 1 Mb/s ----------------------------------------------------------

_BARKER = np.repeat([1, -1, 1, 1, -1, 1, 1, 1, -1, -1, -1], 2).astype(np.float32)
_SFD = np.array([(0xF3A0 >> i) & 1 for i in range(16)], np.uint8)


def decode_dsss(x: np.ndarray, burst: bool = False) -> list:
    """``x``: one channel at 20 MS/s; ``burst`` means it is already one burst."""
    power = np.abs(x) ** 2
    step = 400                                            # 20 us blocks
    blocks = power[:power.size // step * step].reshape(-1, step).mean(1)
    if blocks.size < (1 if burst else 30):
        return []
    on = np.concatenate(([False], blocks > 4 * np.percentile(blocks, 20), [False]))
    edges = np.flatnonzero(on[1:] != on[:-1]).reshape(-1, 2)
    if burst:
        edges = [(0, blocks.size)]
    found = []
    for a, b in edges:
        if b - a < 30:                                    # a 1 Mb/s beacon is > 600 us
            continue
        lo, hi = max(0, a - 1) * step, min(x.size, (b + 1) * step)
        y = resample_poly(x[lo:hi], 11, 10).astype(np.complex64)   # 2 samples per chip
        c = np.convolve(y, _BARKER[::-1], "valid")
        at = 0
        # routers with several SSIDs send beacons back to back in one burst
        while c.size - at > 400 * 22:
            part = c[at:]
            head = part[:3300 // 22 * 22 if part.size >= 3300 else part.size // 22 * 22].reshape(-1, 22)
            phase = int(np.argmax((np.abs(head) ** 2).sum(0)))
            for ph in (phase, (phase + 1) % 22, (phase - 1) % 22):
                frame, used = _dsss_frame(part[ph::22])
                if frame:
                    frame.update(rate="1M DSSS", level=float(power[lo:hi].mean()))
                    found.append(frame)
                    break
            if not used:
                break
            at += used * 22
    return found


def _dsss_frame(sym: np.ndarray):
    """Return ``(frame or None, symbols consumed)``."""
    d = sym[1:] * np.conj(sym[:-1])
    if d.size < 400:
        return None, 0
    theta = 0.5 * np.angle(np.sum(d[:128] ** 2))          # carrier offset
    r = (np.real(d * np.exp(-1j * theta)) < 0).astype(np.uint8)
    bits = r[7:] ^ r[3:-4] ^ r[:-7]                       # self-synchronising descrambler
    if bits.size < 400:
        return None, 0
    windows = np.lib.stride_tricks.sliding_window_view(bits[:400], 16)
    hit = np.flatnonzero((windows != _SFD).sum(1) == 0)
    if not hit.size:
        return None, 0
    start = hit[0] + 16
    header = np.packbits(bits[start:start + 48], bitorder="little")
    if header.size < 6 or header[0] != 0x0A:
        return None, 0
    n = (int(header[2]) | int(header[3]) << 8) // 8
    data = bits[start + 48:start + 48 + 8 * n]
    if not 40 <= n <= 2346 or data.size < 8 * n:
        return None, 0
    frame = parse_frame(np.packbits(data, bitorder="little").tobytes())
    if frame:
        points = (d * np.exp(-1j * theta))[start + 55:start + 55 + 8 * n]
        frame["cfo_hz"] = float(theta * 1e6 / (2 * np.pi))
        points = points / max(np.mean(np.abs(points)), 1e-20)
        evm = _evm_db([points], 1)
        if evm is not None:
            frame["evm_db"] = round(evm, 1)
        frame["iq"] = points.astype(np.complex64)
    return frame, int(start + 56 + 8 * n)


# -- 802.11a/g OFDM -----------------------------------------------------------

_L = np.array([1, 1, -1, -1, 1, 1, -1, 1, -1, 1, 1, 1, 1, 1, 1, -1, -1, 1, 1, -1, 1, -1, 1, 1, 1, 1,
               0, 1, -1, -1, 1, 1, -1, 1, -1, 1, -1, -1, -1, -1, -1, 1, 1, -1, -1, 1, -1, 1, -1, 1,
               1, 1, 1], np.float32)                      # long training, carriers -26..26
_USED = np.arange(-26, 27) % 64
_PILOTS = np.array([-21, -7, 7, 21])
_DATA = np.array([k for k in range(-26, 27) if k and abs(k) not in (7, 21)])
_LTF_F = np.zeros(64, np.complex64)
_LTF_F[_USED] = _L
_LTF_T = np.fft.ifft(_LTF_F).astype(np.complex64)
# SIGNAL RATE field (R1..R4) -> coded bits per carrier, name
_RATES = {(1, 1, 0, 1): (1, "6M OFDM"), (0, 1, 0, 1): (2, "12M OFDM"), (1, 0, 0, 1): (4, "24M OFDM")}


def scrambler_sequence(seed: list, n: int) -> np.ndarray:
    s = np.empty(max(n, 7), np.uint8)
    s[:7] = seed
    for i in range(7, s.size):
        s[i] = s[i - 4] ^ s[i - 7]
    return s[:n]


_POLARITY = 1.0 - 2.0 * scrambler_sequence([0, 0, 0, 0, 1, 1, 1], 127)


def interleave_map(nbpsc: int) -> np.ndarray:
    """Position on air of each coded bit ``k`` of one symbol."""
    n = 48 * nbpsc
    s = max(nbpsc // 2, 1)
    k = np.arange(n)
    i = (n // 16) * (k % 16) + k // 16
    return s * (i // s) + (i + n - 16 * i // n) % s


@njit(cache=True)
def viterbi(soft):
    """K=7, rate 1/2 (133, 171), ending in state 0.  Positive soft value = 1."""
    n = soft.size // 2
    metric = np.full(64, -1e18)
    metric[0] = 0.0
    back = np.zeros((n, 64), np.uint8)
    par = np.zeros(128, np.int64)
    for i in range(1, 128):
        par[i] = par[i >> 1] ^ (i & 1)
    for t in range(n):
        new = np.full(64, -1e18)
        a, b = soft[2 * t], soft[2 * t + 1]
        for state in range(64):
            for bit in range(2):
                reg = (bit << 6) | state
                m = metric[state]
                m += a if par[reg & 0o133] else -a
                m += b if par[reg & 0o171] else -b
                nxt = reg >> 1
                if m > new[nxt]:
                    new[nxt] = m
                    back[t, nxt] = state & 1
        metric = new
    out = np.zeros(n, np.uint8)
    state = 0
    for t in range(n - 1, -1, -1):
        out[t] = state >> 5
        state = ((state << 1) & 63) | back[t, state]
    return out


def decode_ofdm(x: np.ndarray, burst: bool = False) -> list:
    """``x``: one channel at 20 MS/s.  Finds preambles by their 0.8 us period."""
    if x.size < 2000:
        return []
    pr = x[16:] * np.conj(x[:-16])
    box = np.ones(64)
    p = np.convolve(pr, box, "valid")
    r = np.convolve(np.abs(x[16:]) ** 2, box, "valid")
    hot = np.abs(p) > 0.65 * r
    if not burst:
        hot &= r > 3 * np.percentile(r, 20)
    found, busy, run = [], 0, 0
    for n in np.flatnonzero(hot):
        run = run + 1 if n and hot[n - 1] else 1
        if run != 32 or n < busy:
            continue
        frame, length = _ofdm_frame(x, int(n) - 31, float(np.angle(p[n]) / 16))
        busy = n + max(length, 400)
        if frame:
            found.append(frame)
    return found


def _evm_db(points, nbpsc: int) -> float | None:
    """RMS EVM of the equalised data carriers, in dB."""
    if not points:
        return None
    y = np.concatenate(points).astype(np.complex128)
    if nbpsc == 1:
        ref = np.sign(y.real).astype(np.complex128)
    elif nbpsc == 2:
        ref = (np.sign(y.real) + 1j * np.sign(y.imag)) / np.sqrt(2)
    else:
        levels = np.array([-3.0, -1.0, 1.0, 3.0]) / np.sqrt(10)
        re = levels[np.argmin(np.abs(y.real[:, None] - levels), axis=1)]
        im = levels[np.argmin(np.abs(y.imag[:, None] - levels), axis=1)]
        ref = re + 1j * im
    err = y - ref
    ratio = np.sqrt(np.mean(np.abs(err) ** 2) / max(np.mean(np.abs(ref) ** 2), 1e-20))
    return float(20 * np.log10(max(ratio, 1e-6)))


def _delay_spread_ns(h53: np.ndarray) -> float | None:
    """RMS delay spread from the 53-carrier channel estimate."""
    grid = np.zeros(256, np.complex128)
    grid[np.arange(-26, 27) % 256] = h53 * np.hanning(55)[1:-1]
    ir = np.abs(np.fft.ifft(grid))
    window = np.concatenate((ir[-64:], ir[:128]))
    power = window ** 2
    peak = power.max()
    if peak <= 0:
        return None
    keep = power > peak * 0.01              # ignore multipath below -20 dB
    times = (np.arange(window.size) - 64) * 12.5
    power, times = power[keep], times[keep]
    mean = np.sum(times * power) / np.sum(power)
    return float(np.sqrt(np.sum((times - mean) ** 2 * power) / np.sum(power)))


def _ofdm_frame(x, start, coarse):
    seg = x[start:start + 480]
    if seg.size < 480:
        return None, 0
    seg = seg * np.exp(-1j * coarse * np.arange(seg.size))
    c = np.abs(np.correlate(seg, _LTF_T, "valid"))
    both = c[:-64] + c[64:]
    t1 = int(np.argmax(both))
    base = start + t1
    if t1 < 32 or both[t1] < 4 * np.mean(c):
        return None, 0
    s = x[base:base + 128 + 80 * 450]
    s = s * np.exp(-1j * coarse * np.arange(s.size))
    fine = np.angle(np.vdot(s[:64], s[64:128])) / 64
    s = s * np.exp(-1j * fine * np.arange(s.size))
    cfo_hz = float((coarse + fine) * RATE / (2 * np.pi))
    back = 3                                              # sample inside the cyclic prefix
    h = (np.fft.fft(x_window(s, -back))
         + np.fft.fft(x_window(s, 64 - back))) / 2 * _LTF_F
    weight = np.abs(h[_DATA % 64]) ** 2

    def symbol(k):
        at = 128 + 80 * k + 16 - back
        if at + 64 > s.size:
            return None
        f = np.fft.fft(s[at:at + 64])
        eq = f * np.conj(h) / np.maximum(np.abs(h) ** 2, 1e-20)
        ref = _POLARITY[k % 127] * np.array([1, 1, 1, -1])
        err = eq[_PILOTS % 64] * ref * np.abs(h[_PILOTS % 64]) ** 2
        common = np.angle(err.sum())
        slope = np.sum(_PILOTS * np.angle(err * np.exp(-1j * common))) / np.sum(_PILOTS ** 2)
        return eq[_DATA % 64] * np.exp(-1j * (common + slope * _DATA))

    first = symbol(0)
    if first is None:
        return None, 0
    soft = (first.real * weight)[interleave_map(1)]
    sig = viterbi(soft.astype(np.float64))
    rate = _RATES.get(tuple(int(b) for b in sig[:4]))
    length = int(sum(int(b) << i for i, b in enumerate(sig[5:17])))
    if rate is None or sig[:18].sum() % 2 or not 40 <= length <= 1600:
        return None, 0
    nbpsc, name = rate
    ndbps = 24 * nbpsc
    nsym = (16 + 8 * length + 6 + ndbps - 1) // ndbps
    imap = interleave_map(nbpsc)
    soft, points = [], []
    for k in range(1, nsym + 1):
        y = symbol(k)
        if y is None:
            return None, 0
        points.append(y)
        if nbpsc == 1:
            bits = (y.real * weight)[:, None]
        elif nbpsc == 2:
            bits = np.stack((y.real, y.imag), 1) * weight[:, None]
        else:
            t = 2 / np.sqrt(10)
            bits = np.stack((y.real, t - np.abs(y.real), y.imag, t - np.abs(y.imag)), 1) * weight[:, None]
        soft.append(bits.reshape(-1)[imap])
    soft = np.concatenate(soft)[:2 * (16 + 8 * length + 6)]
    data = viterbi(soft.astype(np.float64))
    data = data ^ scrambler_sequence(data[:7], data.size)
    frame = parse_frame(np.packbits(data[16:16 + 8 * length], bitorder="little").tobytes())
    if frame:
        # undo the early FFT window so that the impulse response starts near 0
        aligned = h * np.exp(2j * np.pi * np.fft.fftfreq(64) * back)
        h53 = aligned[_USED]
        frame.update(h=h53.astype(np.complex64))
        frame.update(rate=name, iq=np.concatenate(points).astype(np.complex64),
                     level=float(np.mean(np.abs(x[base:base + 128]) ** 2)))
        frame["cfo_hz"] = cfo_hz
        evm = _evm_db(points, nbpsc)
        if evm is not None:
            frame["evm_db"] = round(evm, 1)
        spread = _delay_spread_ns(h53)
        if spread is not None:
            frame["delay_spread_ns"] = round(spread, 1)
    return frame, 80 * (nsym + 1) + 128


def x_window(s, at):
    """64 samples from ``at``; a slightly negative start wraps into the guard interval."""
    return s[at:at + 64] if at >= 0 else np.concatenate((s[64 + at:64], s[:64 + at]))


# -- energy detection ---------------------------------------------------------

BLOCK_SECONDS = 20e-6
MIN_SECONDS, MAX_SECONDS = 180e-6, 8e-3        # short OFDM up to a chain of DSSS


def detect(iq: np.ndarray, fs: float, center: float, channels: list) -> list:
    """Find beacon-sized bursts: ``(start, stop, channel, power)`` in samples.

    One coarse spectrogram covers every channel.  A transmission spills into
    neighbouring channel numbers, so hits with matching timing keep only the strongest.
    """
    block, powers = band_power(iq, fs, [CHANNELS[c] - center for c in channels], 8e6,
                               BLOCK_SECONDS)
    hits = []
    for ch, power in zip(channels, powers):
        hot = power > 4 * np.percentile(power, 10)
        hot[1:-1] |= hot[:-2] & hot[2:]                   # bridge one-block fades
        for a, b in runs(hot):
            if MIN_SECONDS <= (b - a) * BLOCK_SECONDS <= MAX_SECONDS:
                hits.append((int(a), int(b), ch, float(power[a:b].mean())))
    kept: list = []
    for a, b, ch, level in sorted(hits, key=lambda h: -h[3]):
        # the same transmission seen on a neighbouring number has (nearly) the
        # same start and end; a mere partial overlap is a different one
        if not any(min(b, kb) - max(a, ka) > 0.7 * (max(b, kb) - min(a, ka))
                   and abs(CHANNELS[ch] - CHANNELS[kc]) <= 10e6
                   for ka, kb, kc, _ in kept):
            kept.append((a, b, ch, level))
    return [(a * block, b * block, ch, level) for a, b, ch, level in kept]


def _decode_on(iq: np.ndarray, fs: float, center: float, start: int, stop: int,
                 channel: int) -> list:
    margin = int(40e-6 * fs)
    x = channelise(Capture(iq[max(0, start - margin):stop + margin]), fs,
                   CHANNELS[channel] - center)
    found = decode_ofdm(x, burst=True)
    if not found and channel <= 14 and stop - start >= 500e-6 * fs:
        found = decode_dsss(x, burst=True)
    for f in found:
        f["level_dbfs"] = round(10 * np.log10(f.pop("level") + 1e-20), 1)
        f["heard_on"] = channel_label(channel)
        if "cfo_hz" in f:
            f["cfo_ppm"] = round(f.pop("cfo_hz") / CHANNELS[channel] * 1e6, 2)
        if f["channel"] is None:
            f["channel"] = channel_label(channel)
    return found


def decode_burst(iq: np.ndarray, fs: float, center: float, start: int, stop: int,
                 channel: int) -> list:
    """Decode one detected burst; long ones are also tried one channel either side."""
    found = _decode_on(iq, fs, center, start, stop, channel)
    if found or stop - start < 1e-3 * fs:
        return found
    # 5/6 GHz channel numbers are 4 apart, 2.4 GHz ones are 1 apart.  A
    # 160 MHz transmission can be loudest on any of its eight 20 MHz channels.
    step, span = (1, 4) if channel <= 14 else (4, 7)
    for n in range(1, span + 1):
        for other in (channel - n * step, channel + n * step):
            if other not in CHANNELS or abs(CHANNELS[other] - center) > fs / 2 - 6e6:
                continue
            found = _decode_on(iq, fs, center, start, stop, other)
            if found:
                return found
    return found


def scan_channel(capture: Capture, fs: float, center: float, channel: int) -> list:
    """Search a whole capture on one channel, without energy gating (slow)."""
    x = channelise(capture, fs, CHANNELS[channel] - center)
    found = decode_ofdm(x) + (decode_dsss(x) if channel <= 14 else [])
    for f in found:
        f["level_dbfs"] = round(10 * np.log10(f.pop("level") + 1e-20), 1)
        f["heard_on"] = channel_label(channel)
        if "cfo_hz" in f:
            f["cfo_ppm"] = round(f.pop("cfo_hz") / CHANNELS[channel] * 1e6, 2)
        if f["channel"] is None:
            f["channel"] = channel_label(channel)
    return found
