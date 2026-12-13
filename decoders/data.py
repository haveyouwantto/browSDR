"""Virtual (data-only) decoders: silent audio, results via decoder telemetry.

A ``DataDecoder`` skips the channel mixer/decimator and sees the raw capture.
It does not decode continuously: while telemetry is being watched it copies a
short snapshot every ``interval`` seconds and decodes it on a background
thread, so the audio loop only ever pays for the copy.

Subclasses set ``modes``, implement ``decode`` (worker thread) and
``result_widgets`` (audio thread).
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np

from .base import BaseDecoder

# one worker for all data decoders, so they cannot crowd out the audio threads
_POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="data-decode")


class DataDecoder(BaseDecoder):
    data_only = True
    snapshot_seconds = 0.1
    interval = 1.0            # seconds between the starts of two snapshots

    def __init__(self, ctx):
        super().__init__(ctx)
        self.center_freq = 0.0    # both set by the host before every block
        self.usable_bw = ctx.fs
        self.error = ""
        self._silence = 0.0
        self._job = None
        self._next = 0.0
        self._buf = None
        self._fill = 0
        self._buf_center = 0.0
        self.snapshots = 0

    def process(self, x, capture_diag=False):
        self._silence += x.size * self.audio_fs / self.fs
        n = int(self._silence)
        self._silence -= n
        if self.diag_active:
            self._collect(x)
        else:
            self._buf = None
        widgets = self._widgets() if capture_diag else None
        return np.zeros(n, dtype=np.float32), widgets

    def _collect(self, x):
        if self._job is not None:
            if not self._job.done():
                return
            exc = self._job.exception()
            self.error = f"{type(exc).__name__}: {exc}" if exc else ""
            self._job = None
        if self._buf is None:
            if time.monotonic() < self._next:
                return
            self._next = time.monotonic() + self.interval
            self._buf = np.empty(int(self.fs * self.snapshot_seconds), np.complex64)
            self._fill, self._buf_center = 0, self.center_freq
        if self.center_freq != self._buf_center:
            self._buf = None              # retuned mid-snapshot
            return
        k = min(x.size, self._buf.size - self._fill)
        self._buf[self._fill:self._fill + k] = x[:k]   # copy: x is a ring view
        self._fill += k
        if self._fill == self._buf.size:
            self._job = _POOL.submit(self.decode, self._buf, self.fs,
                                     self._buf_center, self.usable_bw)
            self._buf = None
            self.snapshots += 1

    def _widgets(self):
        state = "ERROR" if self.error else "DECODING" if self._job else "SAMPLING"
        out = [
            {"id": "state", "type": "badge", "label": "Decoder", "value": state,
             "tone": "bad" if self.error else "good"},
            {"id": "snaps", "type": "metric", "label": "Snapshots",
             "value": str(self.snapshots), "unit": ""},
        ]
        if self.error:
            out.append({"id": "error", "type": "text", "label": "Error", "value": self.error})
        return out + self.result_widgets()

    def decode(self, iq: np.ndarray, fs: float, center: float, usable: float) -> None:
        raise NotImplementedError

    def result_widgets(self) -> list:
        return []
