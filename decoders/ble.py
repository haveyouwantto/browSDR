"""Bluetooth LE advertising decoder.

Legacy and extended advertising on the primary channels (37/38/39, 1M PHY),
following AuxPtr to the secondary channels (1M or 2M PHY) when the target lies
inside the same capture.  The Coded PHY is not supported.
"""
from __future__ import annotations
import numpy as np
from scipy.signal import firwin, fftconvolve

from .channelizer import Capture, band_power, runs

CHANNELS = {37: 2_402_000_000, 38: 2_426_000_000, 39: 2_480_000_000}
ACCESS_ADDRESS = 0x8E89BED6
SPS = 4                      # samples per 1 us symbol after channelising
RATE = SPS * 1_000_000
PDU_TYPES = {0: "ADV_IND", 1: "ADV_DIRECT_IND", 2: "ADV_NONCONN_IND",
             3: "SCAN_REQ", 4: "SCAN_RSP", 5: "CONNECT_IND", 6: "ADV_SCAN_IND",
             7: "ADV_EXT_IND"}
_SYNC = np.array([(0xAA >> i) & 1 for i in range(8)]
                 + [(ACCESS_ADDRESS >> i) & 1 for i in range(32)])
_TEMPLATE = np.repeat(2.0 * _SYNC - 1.0, SPS)
_MAX_BITS = (2 + 37 + 3) * 8


def whitening(channel: int, n: int) -> np.ndarray:
    r = [1] + [(channel >> i) & 1 for i in range(5, -1, -1)]
    out = np.empty(n, np.uint8)
    for k in range(n):
        o = out[k] = r[6]
        r = [o, r[0], r[1], r[2], r[3] ^ o, r[4], r[5]]
    return out


def crc24(data: bytes) -> bytes:
    s = 0xAAAAAA                       # 0x555555, bit-reversed
    for byte in data:
        for i in range(8):
            fb = (s ^ (byte >> i)) & 1
            s >>= 1
            if fb:
                s ^= 0xDA6000
    return s.to_bytes(3, "little")


def channelise(iq: np.ndarray, fs: float, offset: float, rate: float = RATE) -> np.ndarray:
    """Shift ``offset`` Hz to DC and resample an integer-ratio capture to ``rate``."""
    decim = int(round(fs / rate))
    if decim < 1 or abs(fs / decim - rate) > 1:
        raise ValueError(f"sample rate must be a multiple of {rate / 1e6:g} MS/s")
    taps = firwin(12 * decim + 1, 0.15 * rate, fs=fs)
    return Capture(iq).channel(taps, fs, offset, decim)


def _parse_ad(data: bytes) -> dict:
    info = {}
    i = 0
    while i + 1 < len(data) and data[i]:
        n, kind = data[i], data[i + 1]
        val = data[i + 2:i + 1 + n]
        if len(val) != n - 1:
            break
        if kind in (0x08, 0x09):
            info["name"] = val.decode("utf-8", "replace")
        elif kind == 0xFF and len(val) >= 2:
            info["company_id"] = int.from_bytes(val[:2], "little")
            info["manufacturer_data"] = val[2:].hex()
        elif kind in (0x02, 0x03):
            info["uuids16"] = [f"{int.from_bytes(val[j:j+2], 'little'):04x}"
                               for j in range(0, len(val) - 1, 2)]
        elif kind == 0x16 and len(val) >= 2:
            info["service_data"] = f"{int.from_bytes(val[:2], 'little'):04x}:{val[2:].hex()}"
        elif kind == 0x0A and val:
            info["tx_power"] = int.from_bytes(val[:1], "little", signed=True)
        i += n + 1
    return info


def _parse_extended(body: bytes) -> dict:
    """Common extended header (Bluetooth 5). The address is usually absent."""
    out: dict = {}
    if not body:
        return out
    hdr = body[1:1 + (body[0] & 0x3F)]
    if not hdr:
        return out
    flags, i = hdr[0], 1
    if flags & 0x01 and len(hdr) >= i + 6:
        out["address"] = ":".join(f"{b:02X}" for b in hdr[i:i + 6][::-1])
        i += 6
    if flags & 0x02:
        i += 6                                        # TargetA
    if flags & 0x04:
        i += 1                                        # CTEInfo
    if flags & 0x08 and len(hdr) >= i + 2:
        out["sid"] = hdr[i + 1] >> 4
        i += 2
    if flags & 0x10 and len(hdr) >= i + 3:
        unit = 300 if hdr[i] & 0x80 else 30
        word = int.from_bytes(hdr[i + 1:i + 3], "little")
        out["aux"] = {"channel": hdr[i] & 0x3F, "unit_us": unit,
                      "offset_us": (word & 0x1FFF) * unit, "phy": word >> 13}
    return out


def parse_pdu(pdu: bytes) -> dict:
    kind = pdu[0] & 0x0F
    body = pdu[2:]
    out = {"type": PDU_TYPES.get(kind, f"RFU_{kind}")}
    if kind == 7:
        out.update(_parse_extended(body))
        if body:
            out.update(_parse_ad(body[1 + (body[0] & 0x3F):]))
        if "address" in out:
            out["address_type"] = "random" if pdu[0] & 0x40 else "public"
    elif len(body) >= 6:
        # SCAN_REQ / CONNECT_IND: the sender comes first, then the target
        out["address"] = ":".join(f"{b:02X}" for b in body[5::-1])
        random = bool(pdu[0] & 0x40)
        out["address_type"] = "random" if random else "public"
        if kind in (0, 2, 4, 6):
            out.update(_parse_ad(body[6:]))
    return out


def decode_channel(x: np.ndarray, channel: int, phy: int = 0, max_len: int = 37) -> list:
    """Decode every CRC-valid packet in a baseband block at 4 samples/symbol.

    ``phy`` 0 is LE 1M (4 MS/s), 1 is LE 2M (8 MS/s, two preamble bytes).
    """
    sync_bits = np.concatenate((_SYNC[:8], _SYNC)) if phy == 1 else _SYNC
    template = np.repeat(2.0 * sync_bits - 1.0, SPS)
    rate = RATE * (phy + 1)
    if x.size < template.size + 64:
        return []
    d = np.angle(x[1:] * np.conj(x[:-1])).astype(np.float32)
    m = template.size
    # normalised correlation, insensitive to carrier offset (zero-mean template)
    t = template - template.mean()
    num = fftconvolve(d, t[::-1], mode="valid")
    c1 = np.concatenate(([0.0], np.cumsum(d, dtype=np.float64)))
    c2 = np.concatenate(([0.0], np.cumsum(d.astype(np.float64) ** 2)))
    var = (c2[m:] - c2[:-m]) - (c1[m:] - c1[:-m]) ** 2 / m
    score = num / np.sqrt(np.maximum(var, 1e-9) * np.sum(t * t))
    white = whitening(channel, (2 + max_len + 3) * 8)
    # weak packets often only pass the CRC with some post-detection smoothing
    variants = [np.convolve(d, np.ones(w, np.float32) / w, "same") for w in (1, 2, 4)]
    found, busy_until = [], 0
    for i in np.flatnonzero(score > 0.6):
        if i < busy_until:
            continue
        for v, phase in ((v, p) for v in variants for p in (2, 3, 1, 4)):
            data, dc = _slice(v, i, phase, white, sync_bits, max_len)
            if data is None:
                continue
            end = 2 + data[1]
            stop = i + (sync_bits.size + (end + 3) * 8) * SPS
            power = float(np.mean(np.abs(x[i:stop]) ** 2))
            pkt = parse_pdu(data[:end])
            pkt.update(channel=channel, sample=int(i), pdu=data[:end].hex(),
                       level_dbfs=round(float(10 * np.log10(power + 1e-20)), 1),
                       freq_offset_khz=round(float(dc) * rate / (2 * np.pi) / 1e3, 1))
            pkt["eye"] = d[i:stop].astype(np.float32)
            found.append(pkt)
            busy_until = stop
            break
    return found


def _slice(d, i, phase, white, sync_bits, max_len):
    """Slice bits from a sync candidate; return the PDU+CRC only if the CRC holds."""
    template = np.repeat(2.0 * sync_bits - 1.0, SPS)
    sync = d[i:i + template.size]
    n_sync = sync_bits.size
    dc = 0.5 * (sync[template > 0].mean() + sync[template < 0].mean())
    pos = d[i + phase:i + phase + (n_sync + white.size) * SPS:SPS]
    bits = (pos > dc).astype(np.uint8)
    if bits.size < n_sync + 40 or np.count_nonzero(bits[:n_sync] != sync_bits) > 2:
        return None, dc
    payload = bits[n_sync:]
    data = np.packbits(payload ^ white[:payload.size], bitorder="little").tobytes()
    end = 2 + data[1]
    if not 6 <= data[1] <= max_len or (end + 3) * 8 > payload.size:
        return None, dc
    if crc24(data[:end]) != data[end:end + 3]:
        return None, dc
    return data[:end + 3], dc


def channel_freq(channel: int) -> int:
    """RF centre of a BLE channel index."""
    if channel in CHANNELS:
        return CHANNELS[channel]
    return 2_404_000_000 + 2_000_000 * (channel if channel <= 10 else channel + 1)


def follow_aux(iq, fs, center, limit, pkt, start: int) -> str:
    """Decode the packet(s) an AuxPtr refers to and merge them into ``pkt``.

    ``start`` is the capture sample where the pointing packet began.
    """
    aux = pkt["aux"]
    for _hop in range(4):                       # AUX_ADV_IND plus chain PDUs
        ch, phy = aux["channel"], aux["phy"]
        if phy > 1:
            return "coded PHY"
        if ch > 36:
            return "bad pointer"
        offset = channel_freq(ch) - center
        if abs(offset) > limit:
            return "out of band"
        rate = RATE * (phy + 1)
        due = start + int(aux["offset_us"] * fs / 1e6)
        lo = max(0, due - int(100e-6 * fs))
        # the packet may start up to one unit late and lasts at most ~2.2 ms
        hi = due + int((aux["unit_us"] + 2300) * 1e-6 * fs)
        if lo >= iq.size:
            return "past snapshot"
        x = channelise(iq[lo:hi], fs, offset, rate)
        decim = int(round(fs / rate))
        latest = due + int((aux["unit_us"] + 100) * 1e-6 * fs)
        found = [p for p in decode_channel(x, ch, phy, 255)
                 if p["type"] == "ADV_EXT_IND" and lo + p["sample"] * decim <= latest]
        if not found:
            return "missed"
        got = found[0]
        for key in ("address", "address_type", "name", "company_id", "manufacturer_data",
                    "uuids16", "service_data", "tx_power", "sid"):
            if key in got:
                pkt[key] = got[key]
        pkt["aux_info"] = f"ch{ch} {phy + 1}M"
        if "aux" not in got:
            break
        aux, start = got["aux"], lo + got["sample"] * decim
    return "ok"


def detect(power: np.ndarray, block: int, fs: float) -> list:
    """Sample ranges of one channel that could hold an advertising packet."""
    hot = power > 4 * np.percentile(power, 10)
    spans: list = []
    for a, b in runs(hot):
        # an advertisement lasts 80 us to 2.1 ms; longer is some other signal
        if not 60e-6 <= (b - a) * block / fs <= 2.5e-3:
            continue
        lo, hi = max(0, a - 2) * block, (b + 2) * block
        if spans and lo <= spans[-1][1]:
            spans[-1][1] = hi                 # merge, so nothing is decoded twice
        else:
            spans.append([lo, hi])
    return spans


def scan(iq: np.ndarray, fs: float, center: float, max_offset: float | None = None,
         stats: dict | None = None) -> list:
    """Decode every advertising channel that falls inside the capture.

    Only the stretches where a channel shows energy are channelised.
    """
    limit = (max_offset or fs / 2) - 1e6
    channels = [c for c, f in CHANNELS.items() if abs(f - center) <= limit]
    decim = int(round(fs / RATE))
    block, powers = band_power(iq, fs, [CHANNELS[c] - center for c in channels], 1e6)
    out, bursts = [], 0
    for ch, power in zip(channels, powers):
        for lo, hi in detect(power, block, fs):
            bursts += 1
            x = channelise(iq[lo:hi], fs, CHANNELS[ch] - center)
            for pkt in decode_channel(x, ch):
                start = lo + pkt["sample"] * decim
                pkt["sample"] = int(start // decim)   # relative to the whole capture
                if "aux" in pkt:
                    pkt["aux_status"] = follow_aux(iq, fs, center, limit, pkt, start)
                out.append(pkt)
    if stats is not None:
        stats["bursts"] = bursts
    return out
