"""Optional debug dump of the decoded DRM audio stream.

Enable it with the environment variable ``BROWSDR_DRM_DUMP``:

    BROWSDR_DRM_DUMP=1            -> ./drm_dump
    BROWSDR_DRM_DUMP=/tmp/drmout  -> that folder
    unset / 0 / off               -> disabled (the default)

For every audio service the decoder writes:

    audio_<sid>.bin   raw MSC stream bytes of that service (coded audio; the
                      decoder does not implement AAC/Opus, so this is exactly
                      what an external decoder needs)
    index.jsonl       one line per audio superframe (offsets, 12-bit frame
                      borders, BER, erased fraction) so the stream can be cut
                      back into audio frames
    meta.json         service label, audio coding parameters and the multiplex
                      description, refreshed whenever they change

Dumping is strictly best effort: every I/O error disables it for the rest of the
session instead of disturbing the receiver, and a byte budget stops runaway
files.
"""

from __future__ import annotations

import json
import os
import time
from typing import Dict, List, Optional

#: stop after this much data (per file and in total)
MAX_FILE_BYTES = 64 << 20
MAX_TOTAL_BYTES = 256 << 20

_DISABLED_WORDS = ("", "0", "off", "false", "no")


class DrmAudioDump:
    """Writes the coded audio stream plus a small index to a debug folder."""

    def __init__(self, folder: Optional[str] = None) -> None:
        raw = folder if folder is not None else os.environ.get("BROWSDR_DRM_DUMP", "")
        raw = (raw or "").strip()
        self.dir: Optional[str] = None
        self.error: Optional[str] = None
        self._files: Dict[int, object] = {}
        self._file_no: Dict[int, int] = {}
        self._index = None
        self._meta_key = None
        self._total = 0
        self._sf = 0
        if raw.lower() in _DISABLED_WORDS:
            return
        if raw.lower() in ("1", "on", "true", "yes"):
            raw = os.path.join(os.getcwd(), "drm_dump")
        try:
            os.makedirs(raw, exist_ok=True)
            self.dir = raw
        except (OSError, ValueError) as exc:       # unwritable path: stay silent
            self.error = str(exc)

    @property
    def enabled(self) -> bool:
        return self.dir is not None

    # ------------------------------------------------------------------ files
    def _file(self, sid: int):
        f = self._files.get(sid)
        if f is not None:
            return f
        name = os.path.join(self.dir, f"audio_{sid}.bin")
        f = open(name, "wb")                       # noqa: SIM115 - kept open on purpose
        self._files[sid] = f
        self._file_no[sid] = 0
        return f

    def _rotate(self, sid: int):
        f = self._files.get(sid)
        if f is not None:
            f.close()
        n = self._file_no.get(sid, 0) + 1
        self._file_no[sid] = n
        self._files[sid] = open(os.path.join(self.dir, f"audio_{sid}.{n:03d}.bin"), "wb")

    def _index_line(self, record: Dict[str, object]) -> None:
        if self._index is None:
            self._index = open(  # noqa: SIM115 - kept open on purpose
                os.path.join(self.dir, "index.jsonl"), "a", encoding="utf-8"
            )
        self._index.write(json.dumps(record, separators=(",", ":")) + "\n")
        self._index.flush()

    def _meta(self, key: tuple, payload: Dict[str, object]) -> None:
        if key == self._meta_key:
            return
        self._meta_key = key
        try:
            with open(os.path.join(self.dir, "meta.json"), "w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=1, ensure_ascii=False)
        except (OSError, ValueError) as exc:
            self._fail(exc)

    def _fail(self, exc: BaseException) -> None:
        self.error = str(exc)
        self.close()
        self.dir = None

    # ------------------------------------------------------------------ write
    def frame(
        self,
        *,
        frame_index: int,
        streams: List[bytes],
        sid: int,
        stream_id: int,
        audio,
        mux,
        labels: Dict[int, str],
        audio_sf,
        ber: float,
        erased: float = 0.0,
    ) -> None:
        """Append one decoded multiplex frame (only the audio service is dumped)."""
        if not self.enabled or stream_id >= len(streams):
            return
        if self._total >= MAX_TOTAL_BYTES:
            return
        data = streams[stream_id]
        if not data:
            return
        try:
            meta_key = (sid, audio.coding, audio.mode, audio.sample_rate, audio.sbr,
                        audio.text_flag, mux.prot_a if mux else -1, mux.prot_b if mux else -1,
                        tuple(mux.streams) if mux else ())
            self._meta(meta_key, {
                "service_id": sid,
                "label": labels.get(sid, ""),
                "audio": {
                    "coding": audio.coding,
                    "mode": audio.mode,
                    "sample_rate": audio.sample_rate,
                    "sbr": audio.sbr,
                    "text_flag": audio.text_flag,
                    "opus_extension": audio.opus_extension,
                },
                "multiplex": None if mux is None else {
                    "prot_a": mux.prot_a,
                    "prot_b": mux.prot_b,
                    "streams": [list(s) for s in mux.streams],
                    "total_bytes": mux.total_bytes,
                },
            })
            f = self._file(sid)
            pos = f.tell()
            if pos + len(data) > MAX_FILE_BYTES:
                self._rotate(sid)
                f = self._files[sid]
                pos = 0
            f.write(data)
            f.flush()                              # keep the file usable while running
            self._total += len(data)
            self._index_line({
                "t": round(time.time(), 3),
                "frame": frame_index,
                "sid": sid,
                "stream": stream_id,
                "file": os.path.basename(getattr(f, "name", "")),
                "offset": pos,
                "bytes": len(data),
                "ber": round(float(ber), 6),
                "erased": round(float(erased), 6),
                "borders": None if audio_sf is None else {
                    "n": audio_sf.n_borders,
                    "ok": audio_sf.borders_ok,
                    "lengths": list(audio_sf.frame_lengths),
                    "header_bytes": audio_sf.header_bytes,
                    "payload": audio_sf.payload,
                },
            })
        except (OSError, ValueError) as exc:
            self._fail(exc)

    def mark(self, event: str, **fields) -> None:
        """Record a non-audio event (lock loss, reconfiguration) in the index."""
        if not self.enabled:
            return
        try:
            self._index_line({"t": round(time.time(), 3), "event": event, **fields})
        except (OSError, ValueError) as exc:
            self._fail(exc)

    def close(self) -> None:
        for f in list(self._files.values()):
            try:
                f.close()
            except OSError:
                pass
        self._files.clear()
        if self._index is not None:
            try:
                self._index.close()
            except OSError:
                pass
            self._index = None
