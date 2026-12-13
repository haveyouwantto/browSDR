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


def channel_freq(ch: int) -> int:
    if ch == 14:
        return 2_484_000_000
    return (2_407_000_000 if ch < 14 else 5_000_000_000) + 5_000_000 * ch


CHANNELS = {c: channel_freq(c) for c in
            [*range(1, 15), *range(36, 65, 4), *range(100, 145, 4), *range(149, 166, 4)]}


def channelise(capture: Capture, fs: float, offset: float) -> np.ndarray:
    """One channel of the capture at 20 MS/s."""
    decim = int(round(fs / RATE))
    if decim < 1 or abs(fs / decim - RATE) > 1:
        raise ValueError("sample rate must be a multiple of 20 MS/s")
    taps = np.ones(1) if decim == 1 else firwin(8 * decim + 1, 9.5e6, fs=fs)
    return capture.channel(taps, fs, offset, decim)


# -- MAC layer ---------------------------------------------------------------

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
    security = []
    i, body = 36, psdu[:-4]
    while i + 2 <= len(body):
        tag, n = body[i], body[i + 1]
        val = body[i + 2:i + 2 + n]
        if len(val) != n:
            break
        if tag == 0:
            out["ssid"] = val.rstrip(b"\0").decode("utf-8", "replace")
        elif tag == 3 and n == 1:
            out["channel"] = val[0]
        elif tag == 61 and n >= 1 and out["channel"] is None:
            out["channel"] = val[0]                  # HT operation (5 GHz)
        elif tag == 48 and n >= 8:
            security += _akm(val)
        elif tag == 221 and val[:4] == b"\x00\x50\xf2\x01":
            security.append("WPA")
        i += 2 + n
    if not security:
        security = ["WEP" if capability & 0x10 else "open"]
    out["security"] = "/".join(dict.fromkeys(security))
    return out


def _akm(rsn: bytes) -> list:
    names = {1: "WPA2-EAP", 2: "WPA2-PSK", 5: "WPA2-EAP", 6: "WPA2-PSK",
             8: "WPA3-SAE", 12: "WPA3-EAP", 18: "OWE"}
    pairs = int.from_bytes(rsn[6:8], "little")
    i = 8 + 4 * pairs
    count = int.from_bytes(rsn[i:i + 2], "little")
    out = [names.get(rsn[i + 5 + 4 * k], "RSN") for k in range(count) if i + 5 + 4 * k < len(rsn)]
    return out or ["RSN"]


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
        frame["iq"] = (points / np.mean(np.abs(points))).astype(np.complex64)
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
        frame.update(h=aligned[_USED].astype(np.complex64))
        frame.update(rate=name, iq=np.concatenate(points).astype(np.complex64), level=float(np.mean(np.abs(x[base:base + 128]) ** 2)))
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
        f["heard_on"] = channel
        if f["channel"] is None:
            f["channel"] = channel
    return found


def decode_burst(iq: np.ndarray, fs: float, center: float, start: int, stop: int,
                 channel: int) -> list:
    """Decode one detected burst; long ones are also tried one channel either side."""
    found = _decode_on(iq, fs, center, start, stop, channel)
    if found or stop - start < 1e-3 * fs:
        return found
    for other in (channel - 1, channel + 1):
        # the loudest channel number can be one off when transmissions overlap
        if other in CHANNELS and abs(CHANNELS[other] - center) <= fs / 2 - 6e6:
            found = _decode_on(iq, fs, center, start, stop, other)
            if found:
                break
    return found


def scan_channel(capture: Capture, fs: float, center: float, channel: int) -> list:
    """Search a whole capture on one channel, without energy gating (slow)."""
    x = channelise(capture, fs, CHANNELS[channel] - center)
    found = decode_ofdm(x) + (decode_dsss(x) if channel <= 14 else [])
    for f in found:
        f["level_dbfs"] = round(10 * np.log10(f.pop("level") + 1e-20), 1)
        f["heard_on"] = channel
        if f["channel"] is None:
            f["channel"] = channel
    return found
