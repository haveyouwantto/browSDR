"""BLE advertising as a virtual (data-only) decoder."""
from __future__ import annotations

import threading
import time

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
        packets = ble.scan(iq, fs, center, max_offset=usable / 2)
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
        self._note = "channels " + ", ".join(map(str, channels))

    def result_widgets(self):
        now = time.time()
        with self._lock:
            rows = sorted(self._devices.values(), key=lambda d: d["level_dbfs"], reverse=True)
            lines = []
            for d in rows[:60]:
                # names come off the air: strip control characters
                name = "".join(c for c in d.get("name", "") if c.isprintable())
                company = f" co=0x{d['company_id']:04x}" if "company_id" in d else ""
                if "aux_info" in d:
                    company += f" [{d['aux_info']}]"
                lines.append(f"{d['address']}  {d['level_dbfs']:6.1f} dB  x{d['count']}  "
                             f"{now - d['seen']:3.0f}s  {d['type']}{company} {name}".rstrip())
        return [
            {"id": "note", "type": "text", "label": "Status", "value": self._note},
            {"id": "followed", "type": "metric", "label": "Pointers followed",
             "value": str(self._followed), "unit": ""},
            {"id": "why", "type": "text", "label": "Last pointer failure", "value": self._why or "none"},
            {"id": "ext", "type": "metric", "label": "Extended, unresolved",
             "value": str(self._extended), "unit": ""},
            {"id": "count", "type": "metric", "label": "Devices", "value": str(len(rows)), "unit": ""},
            {"id": "log", "type": "mltext_inc", "label": "Advertisers", "mono": True,
             "max_lines": 60, "clear": True, "value": "\n".join(lines)},
        ]
