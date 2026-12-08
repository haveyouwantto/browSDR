"""Streaming Opus encoder (via ctypes libopus) and minimal WebM muxer for MSE.

Zero third-party Python dependencies: loads the system ``libopus`` shared
library (already present on Debian/Raspberry Pi OS via ``libopus0``) and wraps
each 20 ms Opus packet in a streaming WebM ``Cluster`` / ``SimpleBlock`` for
low-latency HTTP playback over Media Source Extensions (``audio/webm; codecs="opus"``).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import struct
import sys
from typing import List, Optional

import numpy as np

from decoders.common import LinearResampler

_OPUS_OK = 0
_OPUS_APPLICATION_AUDIO = 2049
_OPUS_SET_BITRATE_REQUEST = 4002
_OPUS_SET_COMPLEXITY_REQUEST = 4010
_OPUS_GET_LOOKAHEAD_REQUEST = 4027
_OPUS_RATES = (8000, 12000, 16000, 24000, 48000)
_UNKNOWN_SIZE = b"\x01\xff\xff\xff\xff\xff\xff\xff"


def _ebml_vint_size(n: int) -> bytes:
    """Encode an EBML element data size (known length)."""
    if n < 0x7F:
        return bytes((0x80 | n,))
    if n < 0x3FFF:
        return struct.pack(">H", 0x4000 | n)
    if n < 0x1FFFFF:
        b = struct.pack(">I", 0x200000 | n)
        return b[1:]
    if n < 0x0FFFFFFF:
        return struct.pack(">I", 0x10000000 | n)
    return struct.pack(">Q", 0x0100000000000000 | n)


def _ebml_uint(v: int) -> bytes:
    """Encode a big-endian unsigned integer with minimum non-zero byte length."""
    if v == 0:
        return b"\x00"
    nbytes = max(1, (v.bit_length() + 7) // 8)
    return v.to_bytes(nbytes, "big")


def _ebml_elem(eid: bytes, payload: bytes) -> bytes:
    return eid + _ebml_vint_size(len(payload)) + payload


class WebmOpusMuxer:
    """Incremental streaming WebM container for fixed-rate 20 ms Opus packets."""

    CLUSTER_MAX_MS = 2000

    def __init__(
        self,
        sample_rate: int = 48000,
        channels: int = 2,
        pre_skip: int = 312,
    ) -> None:
        self.sample_rate = int(sample_rate)
        self.channels = int(channels)
        self.pre_skip = max(0, int(pre_skip))
        self._header_sent = False
        self._cluster_ts: Optional[int] = None
        self._ts_ms = 0

    def header(self) -> bytes:
        """Build the WebM EBML header + Segment(unknown) + Info + Tracks."""
        ebml_body = (
            _ebml_elem(b"\x42\x86", b"\x01")          # EBMLVersion = 1
            + _ebml_elem(b"\x42\xf7", b"\x01")        # EBMLReadVersion = 1
            + _ebml_elem(b"\x42\xf2", b"\x04")        # EBMLMaxIDLength = 4
            + _ebml_elem(b"\x42\xf3", b"\x08")        # EBMLMaxSizeLength = 8
            + _ebml_elem(b"\x42\x82", b"webm")        # DocType
            + _ebml_elem(b"\x42\x87", b"\x04")        # DocTypeVersion = 4
            + _ebml_elem(b"\x42\x85", b"\x02")        # DocTypeReadVersion = 2
        )
        ebml = _ebml_elem(b"\x1a\x45\xdf\xa3", ebml_body)

        info_body = (
            _ebml_elem(b"\x2a\xd7\xb1", _ebml_uint(1_000_000))  # TimestampScale = 1 ms
            + _ebml_elem(b"\x4d\x80", b"browSDR")               # MuxingApp
            + _ebml_elem(b"\x57\x41", b"browSDR")               # WritingApp
        )
        info = _ebml_elem(b"\x15\x49\xa9\x66", info_body)

        opus_head = struct.pack(
            "<8sBBHIhB",
            b"OpusHead",
            1,
            self.channels,
            self.pre_skip,
            self.sample_rate,
            0,
            0,
        )
        codec_delay_ns = int(round(self.pre_skip * 1_000_000_000 / 48000.0))
        audio_body = (
            _ebml_elem(b"\xb5", struct.pack(">d", float(self.sample_rate)))  # SamplingFrequency
            + _ebml_elem(b"\x9f", _ebml_uint(self.channels))                 # Channels
        )
        track_entry_body = (
            _ebml_elem(b"\xd7", b"\x01")                              # TrackNumber = 1
            + _ebml_elem(b"\x73\xc5", b"\x01")                        # TrackUID = 1
            + _ebml_elem(b"\x83", b"\x02")                            # TrackType = 2 (Audio)
            + _ebml_elem(b"\x86", b"A_OPUS")                          # CodecID
            + _ebml_elem(b"\x63\xa2", opus_head)                      # CodecPrivate
            + _ebml_elem(b"\x56\xaa", _ebml_uint(codec_delay_ns))     # CodecDelay
            + _ebml_elem(b"\x56\xbb", _ebml_uint(80_000_000))         # SeekPreRoll = 80 ms
            + _ebml_elem(b"\xe1", audio_body)                         # Audio
        )
        tracks = _ebml_elem(b"\x16\x54\xae\x6b", _ebml_elem(b"\xae", track_entry_body))

        segment = b"\x18\x53\x80\x67" + _UNKNOWN_SIZE + info + tracks
        return ebml + segment

    def write_packet(self, packet: bytes, duration_ms: int = 20) -> bytes:
        """Wrap one Opus frame into WebM Cluster/SimpleBlock bytes."""
        out = bytearray()
        if not self._header_sent:
            self._header_sent = True
            out += self.header()
        if (
            self._cluster_ts is None
            or (self._ts_ms - self._cluster_ts) >= self.CLUSTER_MAX_MS
        ):
            self._cluster_ts = self._ts_ms
            out += b"\x1f\x43\xb6\x75" + _UNKNOWN_SIZE
            out += _ebml_elem(b"\xe7", _ebml_uint(self._cluster_ts))
        rel_ts = self._ts_ms - self._cluster_ts
        block_payload = struct.pack(">BhB", 0x81, rel_ts, 0x80) + packet
        out += _ebml_elem(b"\xa3", block_payload)
        self._ts_ms += int(duration_ms)
        return bytes(out)


class _LibOpus:
    """Lazy ctypes loader for the system libopus library."""

    _LIB_NAMES = (
        "opus",
        "libopus.so.0",
        "libopus.so",
        "libopus.0.dylib",
        "libopus.dylib",
        "libopus-0.dll",
        "opus.dll",
    )
    _lib = None
    _failed = False

    @classmethod
    def find(cls) -> Optional[str]:
        override = os.environ.get("BROWSDR_OPUS_LIB", "").strip()
        if override and os.path.exists(override):
            return override
        for name in ("opus", "opus-0"):
            path = ctypes.util.find_library(name)
            if path:
                return path
        for name in cls._LIB_NAMES:
            try:
                ctypes.CDLL(name)
                return name
            except OSError:
                continue
        return None

    @classmethod
    def load(cls):
        if cls._lib is not None or cls._failed:
            return cls._lib
        path = cls.find()
        try:
            lib = ctypes.CDLL(path) if path else None
        except OSError:
            lib = None
        if lib is None:
            cls._failed = True
            return None
        try:
            lib.opus_encoder_create.restype = ctypes.c_void_p
            lib.opus_encoder_create.argtypes = [
                ctypes.c_int32,
                ctypes.c_int,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
            ]
            lib.opus_encode_float.restype = ctypes.c_int32
            lib.opus_encode_float.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_float),
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_ubyte),
                ctypes.c_int32,
            ]
            lib.opus_encoder_destroy.restype = None
            lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
            # Variadic ctl helper bindings for fixed int32 and int32* requests
            lib.opus_encoder_ctl.restype = ctypes.c_int
        except AttributeError:
            cls._failed = True
            return None
        cls._lib = lib
        return lib


def available() -> bool:
    """Return True if a usable libopus shared library is installed."""
    return _LibOpus.load() is not None


class OpusEncoder:
    """Stereo float32 streaming Opus encoder (20 ms frames, 48 kHz default)."""

    def __init__(
        self,
        sample_rate: int = 48000,
        channels: int = 2,
        bitrate: Optional[int] = None,
        complexity: int = 5,
    ) -> None:
        in_rate = int(sample_rate)
        self.channels = int(channels)
        self._resampler_l: Optional[LinearResampler] = None
        self._resampler_r: Optional[LinearResampler] = None
        if in_rate in _OPUS_RATES:
            self.sample_rate = in_rate
        else:
            self.sample_rate = 48000
            self._resampler_l = LinearResampler(float(in_rate), 48000)
            self._resampler_r = LinearResampler(float(in_rate), 48000)

        self.frame_size = self.sample_rate // 50  # 20 ms
        self._handle = None
        self._lib = _LibOpus.load()
        self._fifo = np.zeros((0, self.channels), dtype=np.float32)
        self._out_buf = (ctypes.c_ubyte * 4000)()
        self.pre_skip = 312

        if self._lib is None:
            return
        err = ctypes.c_int(0)
        handle = self._lib.opus_encoder_create(
            self.sample_rate, self.channels, _OPUS_APPLICATION_AUDIO, ctypes.byref(err)
        )
        if not handle or err.value != _OPUS_OK:
            if handle:
                self._lib.opus_encoder_destroy(handle)
            return
        self._handle = handle

        if bitrate is None:
            env_br = os.environ.get("BROWSDR_OPUS_BITRATE", "").strip()
            bitrate = int(env_br) if env_br.isdigit() else 64000
        # NOTE: opus_encoder_ctl is variadic with no argtypes set; handle MUST be
        # passed as c_void_p so ctypes does not truncate 64-bit pointers to c_int.
        if sys.platform != "darwin":
            try:
                h_ptr = ctypes.c_void_p(handle)
                self._lib.opus_encoder_ctl(
                    h_ptr, ctypes.c_int(_OPUS_SET_BITRATE_REQUEST), ctypes.c_int32(int(bitrate))
                )
                self._lib.opus_encoder_ctl(
                    h_ptr, ctypes.c_int(_OPUS_SET_COMPLEXITY_REQUEST), ctypes.c_int32(int(complexity))
                )
                lookahead = ctypes.c_int32(0)
                if (
                    self._lib.opus_encoder_ctl(
                        h_ptr, ctypes.c_int(_OPUS_GET_LOOKAHEAD_REQUEST), ctypes.byref(lookahead)
                    )
                    == _OPUS_OK
                    and lookahead.value > 0
                ):
                    self.pre_skip = int(round(lookahead.value * 48000.0 / self.sample_rate))
            except Exception:
                pass

    @property
    def ready(self) -> bool:
        return self._handle is not None

    def encode(self, pcm: np.ndarray) -> List[bytes]:
        """Accept float32 stereo samples, return list of 20 ms Opus packets."""
        if self._handle is None or pcm is None or pcm.size == 0:
            return []
        arr = np.asarray(pcm, dtype=np.float32)
        if arr.ndim == 1:
            arr = np.repeat(arr[:, None], self.channels, axis=1)
        if self._resampler_l is not None and self._resampler_r is not None:
            l = self._resampler_l.process(arr[:, 0])
            r = self._resampler_r.process(arr[:, 1])
            n = min(l.size, r.size)
            if n == 0:
                return []
            arr = np.column_stack((l[:n], r[:n])).astype(np.float32, copy=False)
        self._fifo = np.concatenate((self._fifo, arr), axis=0)
        packets: List[bytes] = []
        fsz = self.frame_size
        pos = 0
        total = self._fifo.shape[0]
        while total - pos >= fsz:
            blk = np.ascontiguousarray(self._fifo[pos:pos + fsz], dtype=np.float32)
            ptr = blk.ctypes.data_as(ctypes.POINTER(ctypes.c_float))
            n_bytes = int(
                self._lib.opus_encode_float(
                    self._handle, ptr, fsz, self._out_buf, len(self._out_buf)
                )
            )
            if n_bytes > 0:
                packets.append(bytes(self._out_buf[:n_bytes]))
            pos += fsz
        if pos > 0:
            self._fifo = self._fifo[pos:].copy()
        return packets

    def close(self) -> None:
        if self._handle is not None and self._lib is not None:
            self._lib.opus_encoder_destroy(self._handle)
        self._handle = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass
