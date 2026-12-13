"""BLE advertising as a virtual (data-only) decoder."""
from __future__ import annotations

import threading
import time

import numpy as np

from . import ble
from .data import DataDecoder

EXPIRE_SECONDS = 120.0


class BLEDecoder(DataDecoder):
    modes = ("BLE",)
    titles = {"BLE": "Bluetooth LE advertising"}

    def __init__(self, ctx):
        super().__init__(ctx)
        self._devices: dict = {}
        self._lock = threading.Lock()
        self._extended = 0      # extended adverts whose address we never got
        self._eye = np.zeros(0, np.float32)
        self._followed = 0
        self._why = ""
        self._note = "waiting for the first snapshot"

    def decode(self, iq, fs, center, usable):
        channels = [c for c, f in ble.CHANNELS.items() if abs(f - center) <= usable / 2 - 1e6]
        if fs % ble.RATE:
            self._note = "set the sample rate to a multiple of 4 MS/s"
            return
        if not channels:
            self._note = "no advertising channel in view (2402, 2426, 2480 MHz)"
            return
        began, stats = time.monotonic(), {}
        packets = ble.scan(iq, fs, center, max_offset=usable / 2, stats=stats)
        took = time.monotonic() - began
        eyes = [p.pop("eye") for p in packets if "eye" in p]
        if eyes:
            self._eye = max(eyes, key=len)
        now = time.time()
        with self._lock:
            for pkt in packets:
                status = pkt.get("aux_status")
                self._followed += status == "ok"
                if status and status != "ok":
                    self._why = status
                if "address" not in pkt:
                    self._extended += pkt["type"] == "ADV_EXT_IND"
                    continue
                old = self._devices.get(pkt["address"], {"count": 0})
                if pkt["type"] in ("SCAN_REQ", "CONNECT_IND") and old["count"]:
                    pkt.pop("type")          # keep what the advertiser itself sent
                old.update(pkt)
                old["count"] += 1
                old["seen"] = now
                self._devices[pkt["address"]] = old
            self._devices = {a: d for a, d in self._devices.items()
                             if now - d["seen"] < EXPIRE_SECONDS}
        self._note = (f"channels {', '.join(map(str, channels))}: {stats['bursts']} bursts, "
                      f"{len(packets)} packets in {took:.2f} s")

    def result_widgets(self):
        now = time.time()
        with self._lock:
            rows = sorted(self._devices.values(), key=lambda d: d["level_dbfs"], reverse=True)
            table = [[d["address"], d.get("name", ""),
                      f"0x{d['company_id']:04x}" if "company_id" in d else "",
                      d["type"], d.get("aux_info", ""), f"{d['level_dbfs']:.1f}",
                      d["count"], f"{now - d['seen']:.0f}"] for d in rows[:100]]
        return [
            self.build_eye(self._eye, ble.SPS, label="Eye (last packet)"),
            {"id": "note", "type": "text", "label": "Status", "value": self._note},
            {"id": "followed", "type": "metric", "label": "Pointers followed",
             "value": str(self._followed), "unit": ""},
            {"id": "why", "type": "text", "label": "Last pointer failure", "value": self._why or "none"},
            {"id": "ext", "type": "metric", "label": "Extended, unresolved",
             "value": str(self._extended), "unit": ""},
            {"id": "count", "type": "metric", "label": "Devices", "value": str(len(rows)), "unit": ""},
            self.build_table("devices", "Advertisers",
                             ["Address", "Name", "Company", "Type", "Aux", "dBFS", "Seen", "Age s"], table),
        ]
