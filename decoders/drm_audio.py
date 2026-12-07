"""xHE-AAC audio decoding for the DRM plugin.

The audio super frames follow ETSI ES 201 980 clause 5.3.1.1: a 2 byte header
(frame border count ``b`` 4 bits, bit reservoir level 4 bits, CRC-8 8 bits), the
payload with the coded USAC frames as a continuous byte sequence that may span
super frames, and a directory of ``b`` 16 bit entries at the end of the super
frame (12 bit frame border index, 4 bit frame border count, reverse order).

The coded frames are handed to the system's Fraunhofer FDK AAC library
(``libfdk-aac``) through ctypes.  That library is optional: when it is not
installed :class:`XheAacAudio` reports ``available == False``, :meth:`pull`
returns silence and the rest of the DRM plugin is unaffected.

The static decoder configuration is not an MPEG-4 AudioSpecificConfig: for DRM
it is the codec specific part of SDC data entity type 9, which the library
parses itself (``c5 38 e3 1e 00`` for a 32 kHz mono xHE-AAC service).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
from typing import List, Optional, Tuple

import numpy as np

from .common import LinearResampler

#: FDK transport type for DRM (TT_DRM, see libSYS/include/FDK_audio.h)
_TRANSPORT_DRM = 12
#: decoder error codes that mean "this access unit was not accepted"
_DEC_OK = 0x0000
_DEC_NOT_ENOUGH_BITS = 0x1002

#: USAC frames are stored in the payload as full bytes; the payload of one
#: super frame is limited to 510 bytes by the DRM multiplex frame size
_MAX_FRAME = 512

#: largest USAC output buffer (4096 samples, stereo)
_MAX_PCM = 8192


# --------------------------------------------------------------------------
# Super frame framing
# --------------------------------------------------------------------------

class XheAacFramer:
    """Split the coded audio stream into USAC access units.

    ``push`` takes whole multiplex frames of the audio stream (``frame_len``
    bytes each, as signalled in the SDC multiplex description), parses the
    super frame header and directory and returns every access unit that became
    complete.  Frames that straddle super frames are carried over.
    """

    def __init__(self) -> None:
        self._payload = bytearray()
        self._last = 0                 # start of the pending frame inside _payload
        self._pending = bytearray()    # incomplete super frame
        self.bad_superframes = 0
        self.frames = 0

    def reset(self) -> None:
        self.__init__()

    def push(self, data: bytes, frame_len: int) -> List[bytes]:
        if frame_len <= 0 or not data:
            return []
        self._pending += data
        out: List[bytes] = []
        while len(self._pending) >= frame_len:
            sf = bytes(self._pending[:frame_len])
            del self._pending[:frame_len]
            out.extend(self._parse(sf))
        self.frames += len(out)
        return out

    def _parse(self, sf: bytes) -> List[bytes]:
        head = sf[0]
        b = head >> 4
        plen = len(sf) - 2 - 2 * b
        if b == 0 or b > 15 or plen <= 0:
            self.bad_superframes += 1
            return []
        base = len(self._payload)
        self._payload += sf[2:2 + plen]
        borders: List[int] = []
        for i in range(b):
            j = len(sf) - 2 * (b - i)
            value = (sf[j] << 8) | sf[j + 1]
            idx = value >> 4
            if idx == 0xFFF:           # frame starts at the last payload byte
                pos = plen - 1
            elif idx == 0xFFE:         # frame starts 2 payload bytes before the end
                pos = plen - 2
            else:
                pos = idx
            if 0 <= pos < plen:
                borders.append(base + pos)
        borders.sort()
        out: List[bytes] = []
        for pos in borders:
            if pos <= self._last:
                continue
            out.append(bytes(self._payload[self._last:pos]))
            self._last = pos
        if self._last > 4096:
            del self._payload[:self._last]
            self._last = 0
        return out


# --------------------------------------------------------------------------
# Fraunhofer FDK AAC library
# --------------------------------------------------------------------------

class FdkAacDecoder:
    """Thin ctypes wrapper around the public FDK AAC decoder API.

    Only the calls needed to decode raw (out of band configured) access units are
    bound.  ``aacDecoder_GetStreamInfo`` is read as the first three integers of
    ``CStreamInfo`` (sample rate, frame size, channel count), which is the stable
    part of that structure.
    """

    _LIB_NAMES = (
        "fdk-aac", "libfdk-aac.so.2", "libfdk-aac.so",
        "libfdk-aac-2.dll", "libfdk-aac.2.dylib", "libfdk-aac.dylib",
    )
    _lib = None                 # cached ctypes.CDLL (lazy)
    _lib_failed = False

    def __init__(self, config: bytes) -> None:
        self._handle = None
        self.sample_rate = 0
        self.frame_size = 0
        self.channels = 0
        self.error = None
        lib = self._load()
        if lib is None:
            self.error = "libfdk-aac not installed"
            return
        if not config:
            self.error = "no xHE-AAC configuration"
            return
        handle = lib.aacDecoder_Open(_TRANSPORT_DRM, 1)
        if not handle:
            self.error = "aacDecoder_Open failed"
            return
        buf = (ctypes.c_ubyte * len(config)).from_buffer_copy(config)
        arr = (ctypes.POINTER(ctypes.c_ubyte) * 1)(buf)
        length = (ctypes.c_uint * 1)(len(config))
        err = int(lib.aacDecoder_ConfigRaw(handle, arr, length))
        if err != _DEC_OK:
            lib.aacDecoder_Close(handle)
            self.error = f"configuration rejected (0x{err:04x})"
            return
        self._handle = handle
        self._read_info()

    # -- library loading ---------------------------------------------------
    @classmethod
    def find(cls) -> Optional[str]:
        """Path of the FDK AAC shared library, or ``None`` when unavailable.

        ``BROWSDR_DRM_FDK`` may point at the library explicitly (handy on a
        Raspberry Pi where it may live outside the loader's default search path).
        """
        override = os.environ.get("BROWSDR_DRM_FDK", "").strip()
        if override and os.path.exists(override):
            return override
        for name in cls._LIB_NAMES:
            path = ctypes.util.find_library(name)
            if path:
                return path
        for name in ("libfdk-aac.so.2", "libfdk-aac.so", "libfdk-aac.dylib", "libfdk-aac-2.dll"):
            try:
                ctypes.CDLL(name)
                return name
            except OSError:
                continue
        return None

    @classmethod
    def _load(cls):
        if cls._lib is not None or cls._lib_failed:
            return cls._lib
        path = cls.find()
        try:
            lib = ctypes.CDLL(path) if path else None
        except OSError:
            lib = None
        if lib is None:
            cls._lib_failed = True
            return None
        u8p = ctypes.POINTER(ctypes.c_ubyte)
        lib.aacDecoder_Open.restype = ctypes.c_void_p
        lib.aacDecoder_Open.argtypes = [ctypes.c_int, ctypes.c_uint]
        lib.aacDecoder_ConfigRaw.restype = ctypes.c_int
        lib.aacDecoder_ConfigRaw.argtypes = [ctypes.c_void_p, ctypes.POINTER(u8p), ctypes.POINTER(ctypes.c_uint)]
        lib.aacDecoder_Fill.restype = ctypes.c_int
        lib.aacDecoder_Fill.argtypes = [ctypes.c_void_p, ctypes.POINTER(u8p), ctypes.POINTER(ctypes.c_uint),
                                        ctypes.POINTER(ctypes.c_uint)]
        lib.aacDecoder_DecodeFrame.restype = ctypes.c_int
        lib.aacDecoder_DecodeFrame.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int16),
                                               ctypes.c_int, ctypes.c_uint]
        lib.aacDecoder_GetStreamInfo.restype = ctypes.c_void_p
        lib.aacDecoder_GetStreamInfo.argtypes = [ctypes.c_void_p]
        lib.aacDecoder_Close.argtypes = [ctypes.c_void_p]
        cls._lib = lib
        return lib

    # -- decoding ----------------------------------------------------------
    @property
    def ready(self) -> bool:
        return self._handle is not None

    def _read_info(self) -> None:
        lib = self._lib
        info = lib.aacDecoder_GetStreamInfo(self._handle)
        if not info:
            return
        values = (ctypes.c_int * 3).from_address(info)
        self.sample_rate, self.frame_size, self.channels = int(values[0]), int(values[1]), int(values[2])

    def decode(self, access_unit: bytes) -> Optional[np.ndarray]:
        """Decode one USAC access unit; returns int16 mono samples or ``None``."""
        lib = self._lib
        if self._handle is None or lib is None or not access_unit:
            return None
        # USAC frame sizes go up to 4096 samples; CStreamInfo is only filled in
        # after the first frame, so always provide the largest buffer
        size = _MAX_PCM
        buf = (ctypes.c_ubyte * len(access_unit)).from_buffer_copy(access_unit)
        arr = (ctypes.POINTER(ctypes.c_ubyte) * 1)(buf)
        length = (ctypes.c_uint * 1)(len(access_unit))
        valid = (ctypes.c_uint * 1)(len(access_unit))
        lib.aacDecoder_Fill(self._handle, arr, length, valid)
        out = (ctypes.c_int16 * size)()
        err = int(lib.aacDecoder_DecodeFrame(self._handle, out, size, 0))
        if err != _DEC_OK:
            return None
        if self.frame_size == 0:
            self._read_info()
        samples = int(self.frame_size or 0)
        channels = max(int(self.channels or 1), 1)
        count = min(samples * channels, size)
        data = np.frombuffer(out, dtype=np.int16)[:count].astype(np.float32)
        if channels > 1:
            data = data.reshape(-1, channels).mean(axis=1)
        return data / 32768.0

    def close(self) -> None:
        if self._handle is not None and self._lib is not None:
            self._lib.aacDecoder_Close(self._handle)
        self._handle = None


# --------------------------------------------------------------------------
# Audio pipeline
# --------------------------------------------------------------------------

class XheAacAudio:
    """Decode the coded audio stream of one DRM service into PCM.

    ``push`` takes the audio stream bytes of one multiplex frame (and the stream
    length from the SDC multiplex description); ``pull`` returns exactly the
    requested number of samples at the output rate, zero padded while a super
    frame has not been decoded yet.
    """

    #: native output rate of a DRM xHE-AAC stream (32 kHz mono in this service)
    NATIVE_RATE = 32000.0

    def __init__(self, config: bytes, stream_len: int, out_rate: float) -> None:
        self._framer = XheAacFramer()
        self._stream_len = max(int(stream_len or 0), 0)
        self._decoder = FdkAacDecoder(config)
        self._out_rate = float(out_rate)
        self._resampler = None
        self._fifo = np.zeros(0, dtype=np.float32)
        self.frames = 0
        self.errors = 0
        if self._decoder.ready and self._decoder.sample_rate and self._out_rate != self._decoder.sample_rate:
            self._resampler = LinearResampler(float(self._decoder.sample_rate), self._out_rate)
        elif not self._decoder.ready:
            self._decoder.close()

    # -- state -------------------------------------------------------------
    @property
    def available(self) -> bool:
        return self._decoder.ready

    @property
    def sample_rate(self) -> int:
        return int(self._decoder.sample_rate or 0)

    @property
    def status(self) -> str:
        if not self._decoder.ready:
            return self._decoder.error or "unavailable"
        return f"{self.sample_rate / 1000:g} kHz"

    def reset(self) -> None:
        self._framer.reset()
        self._fifo = np.zeros(0, dtype=np.float32)
        self.frames = 0
        self.errors = 0
        if self._resampler is not None:
            self._resampler.reset()

    # -- data --------------------------------------------------------------
    def push(self, data: bytes) -> None:
        """Feed the audio stream bytes of one multiplex frame."""
        if not self._decoder.ready or not data:
            return
        for au in self._framer.push(data, self._stream_len):
            if len(au) > _MAX_FRAME:
                self.errors += 1
                continue
            pcm = self._decoder.decode(au)
            if pcm is None:
                self.errors += 1
                continue
            if self._resampler is not None and pcm.size:
                pcm = self._resampler.process(pcm)
            self._fifo = np.concatenate([self._fifo, pcm.astype(np.float32)])
            self.frames += 1
        # never let an undecoded service grow without bound
        limit = int(self._out_rate * 2.0)
        if self._fifo.size > limit:
            self._fifo = self._fifo[-limit:]

    def pull(self, count: int) -> np.ndarray:
        """Return exactly ``count`` samples at the output rate (zero padded)."""
        if count <= 0:
            return np.zeros(0, dtype=np.float32)
        if self._fifo.size >= count:
            out = self._fifo[:count]
            self._fifo = self._fifo[count:]
            return out
        out = np.zeros(count, dtype=np.float32)
        if self._fifo.size:
            out[:self._fifo.size] = self._fifo
        self._fifo = np.zeros(0, dtype=np.float32)
        return out
