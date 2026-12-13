"""Wi-Fi beacons as a virtual (data-only) decoder."""
from __future__ import annotations

import threading
import time

import numpy as np

from . import wifi
from .data import DataDecoder

EXPIRE_SECONDS = 180.0
BUDGET_SECONDS = 0.8          # decode time spent on each snapshot
_REF = {"1M DSSS": [[-1, 0], [1, 0]], "6M OFDM": [[-1, 0], [1, 0]],
        "12M OFDM": [[a / 1.414, b / 1.414] for a in (-1, 1) for b in (-1, 1)],
        "24M OFDM": [[a / 3.162, b / 3.162] for a in (-3, -1, 1, 3) for b in (-3, -1, 1, 3)]}


def _num(value, digits: int = 1) -> str:
    if value is None or value == "":
        return ""
    return f"{value:.{digits}f}".rstrip("0").rstrip(".")


def _wifi(ap: dict) -> str:
    name, phy = ap.get("wifi", ""), ap.get("phy", "")
    return f"{name} ({phy})" if phy and phy != name else name


def _uptime(seconds) -> str:
    if seconds is None:
        return ""
    seconds = int(seconds)
    days, rem = divmod(seconds, 86400)
    hours, rem = divmod(rem, 3600)
    minutes, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours:02d}:{minutes:02d}"
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _bss_color(ap: dict) -> str:
    color = ap.get("bss_color")
    if color is None:
        return ""
    if ap.get("bss_color_disabled"):
        return f"{color} (off)"
    if ap.get("bss_color_partial"):
        return f"{color} (partial)"
    return str(color)


class WiFiDecoder(DataDecoder):
    modes = ("WIFI",)
    titles = {"WIFI": "Wi-Fi beacons"}
    snapshot_seconds = 0.11       # just over one 102.4 ms beacon interval
    interval = 0.5

    def __init__(self, ctx):
        super().__init__(ctx)
        self._aps: dict = {}
        self._lock = threading.Lock()
        self._turn = 0
        self._smooth = None
        self._h = None          # carriers -26..26 of the last OFDM beacon
        self._points = (np.zeros(0, np.complex64), "")
        self._note = "waiting for the first snapshot"

    def decode(self, iq, fs, center, usable):
        if fs % wifi.RATE:
            self._note = "set the sample rate to a multiple of 20 MS/s"
            return
        visible = [c for c, f in wifi.CHANNELS.items() if abs(f - center) <= usable / 2 - 6e6]
        if not visible:
            self._note = "no Wi-Fi channel inside the captured band"
            return
        bursts = wifi.detect(iq, fs, center, visible)   # strongest first
        start, frames, done = time.monotonic(), [], 0
        # if there are more bursts than time, later snapshots start further down
        skip = self._turn % len(bursts) if bursts else 0
        for a, b, channel, _ in bursts[skip:] + bursts[:skip]:
            if time.monotonic() - start > BUDGET_SECONDS:
                break
            frames += wifi.decode_burst(iq, fs, center, a, b, channel)
            done += 1
        self._turn = 0 if done == len(bursts) else skip + done
        if frames:
            best = max(frames, key=lambda f: f["level_dbfs"])
            self._points = (best["iq"], best["rate"])
        ofdm = [f for f in frames if "h" in f]
        if ofdm:
            self._h = max(ofdm, key=lambda f: f["level_dbfs"])["h"]
        for f in frames:
            del f["iq"]
            f.pop("h", None)
        now = time.time()
        with self._lock:
            for f in frames:
                old = self._aps.get(f["bssid"], {"count": 0, "level_dbfs": -999.0, "seen": 0})
                # neighbouring channels hear the same AP, weaker: keep the best level
                if now - old["seen"] < 20:
                    f["level_dbfs"] = max(f["level_dbfs"], old["level_dbfs"])
                if not f["ssid"]:
                    f.pop("ssid")             # do not erase a name from a probe response
                old.update(f)
                old["count"] += 1
                old["seen"] = now
                self._aps[f["bssid"]] = old
            self._aps = {k: v for k, v in self._aps.items() if now - v["seen"] < EXPIRE_SECONDS}
        self._note = (f"{len(bursts)} bursts, {done} tried, {len(frames)} beacons "
                      f"in {time.monotonic() - start:.2f} s")

    def _response_widgets(self):
        """Channel and impulse response from the OFDM long training symbols."""
        freq = np.full(53, -30.0, np.float32)
        impulse = np.full(192, -40.0, np.float32)
        h = self._h
        if h is not None:
            h = h.astype(np.complex128)
            h[26] = (h[25] + h[27]) / 2                       # the DC carrier is unused
            mag = np.abs(h)
            freq = (20 * np.log10(mag / np.sqrt(np.mean(mag ** 2)) + 1e-9)).astype(np.float32)
            grid = np.zeros(256, np.complex128)               # 4x oversampled: 12.5 ns
            grid[np.arange(-26, 27) % 256] = h * np.hanning(55)[1:-1]
            ir = np.abs(np.fft.ifft(grid))
            # same span as DRM: Tg before the main path to 2 Tg after (Tg = 0.8 us)
            window = np.concatenate((ir[-64:], ir[:128]))
            impulse = (20 * np.log10(window / max(window.max(), 1e-12) + 1e-9)).astype(np.float32)
            # light smoothing between updates, as the DRM plots do
            if self._smooth is not None:
                freq = 0.5 * self._smooth[0] + 0.5 * freq
                impulse = 0.5 * self._smooth[1] + 0.5 * impulse
            self._smooth = (freq, impulse)
        grey = "rgba(148, 163, 184, 0.45)"
        return [
            {"id": "channel_resp", "type": "spectrum", "label": "Channel response",
             "data": freq, "x_min": -8.12, "x_max": 8.12, "x_unit": "MHz",
             "y_min": -30.0, "y_max": 8.0, "y_unit": "dB",
             "markers": [{"x": 0.0, "label": "0", "color": grey}]},
            {"id": "impulse_resp", "type": "spectrum", "label": "Impulse response",
             "data": impulse, "x_min": -0.8, "x_max": 1.59, "x_unit": "us",
             "y_min": -40.0, "y_max": 2.0, "y_unit": "dB",
             "markers": [{"x": 0.0, "label": "0", "color": grey},
                         {"x": 0.8, "label": "Tg", "color": "rgba(250, 204, 21, 0.55)"}]},
        ]

    def result_widgets(self):
        now = time.time()
        with self._lock:
            rows = sorted(self._aps.values(), key=lambda a: a["level_dbfs"], reverse=True)
            table = [[a.get("ssid") or "<hidden>", a["bssid"], a.get("channel", ""),
                      _num(a.get("freq_mhz")), a.get("band", ""),
                      a.get("width", ""), a.get("max_width", ""),
                      _wifi(a), a.get("streams", ""),
                      a.get("max_speed", ""), a.get("security", ""), a.get("pmf", ""),
                      a.get("rate", ""), f"{a['level_dbfs']:.1f}", _num(a.get("util")),
                      a.get("stations", ""), a.get("country", ""),
                      a["count"], f"{now - a['seen']:.0f}"]
                     for a in rows[:100]]
            fingerprint = [[a.get("ssid") or "<hidden>", a["bssid"],
                            _num(a.get("cfo_ppm"), 2), _num(a.get("evm_db")),
                            _num(a.get("delay_spread_ns"), 0), _uptime(a.get("uptime")),
                            a.get("beacon_interval", ""), a.get("dtim_period", ""),
                            _bss_color(a), a.get("twt", "")]
                           for a in rows[:100]]
        points, rate = self._points
        return [
            self.build_constellation(points, label=f"Last decoded frame {rate}".strip(),
                                     ref=_REF.get(rate), scale=1.6),
            *self._response_widgets(),
            {"id": "note", "type": "text", "label": "Status", "value": self._note},
            {"id": "count", "type": "metric", "label": "Access points", "value": str(len(rows)), "unit": ""},
            self.build_table("networks", "Networks",
                             ["SSID", "BSSID", "Ch", "Freq MHz", "Band", "Width MHz",
                              "Max width", "Wi-Fi", "Streams", "Max speed", "Security",
                              "PMF", "Rate", "dBFS", "Util %", "Clients", "Country",
                              "Seen", "Age s"], table),
            self.build_table("fingerprint", "RF and beacon fingerprint",
                             ["SSID", "BSSID", "CFO ppm", "EVM dB", "Delay ns", "Uptime",
                              "Beacon ms", "DTIM", "BSS Color", "TWT"], fingerprint),
        ]
