"""Audio decoding for the DRM plugin (xHE-AAC, Standard AAC, and Dream Opus).

xHE-AAC audio super frames follow ETSI ES 201 980 clause 5.3.1.1: a 2 byte
header (frame border count ``b`` 4 bits, bit reservoir level 4 bits, CRC-8 8
bits), the payload with coded USAC frames that may span super frames, and a
reverse-ordered directory of ``b`` 16 bit entries at the end.

Standard AAC audio super frames (ETSI ES 201 980 clause 5.3.1.1) carry ``N``
frames per 400 ms multiplex frame (5 at 12 kHz, 10 at 24 kHz, 20 at 48 kHz),
a header of ``N - 1`` 12-bit frame borders, optional Part A higher-protected
prefixes, ``N`` 8-bit CRCs at the start of Part B, and Part B lower-protected
tails.  Each frame is handed to ``libfdk-aac`` (``TT_DRM``) as ``[CRC] + HPP + LPP``.

Dream's non-standard Opus extension (``coding_code=0, rate_code=7``) packs 20
fixed-20 ms 48 kHz Opus packets per 400 ms super frame: 30 bytes of twenty
12-bit cumulative end offsets, 20 bytes of per-packet CRC-8 check words, and
the Opus packets starting at byte 50.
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


def crc8_drm(data: bytes) -> int:
    """Compute the 8-bit CRC of ETSI ES 201 980 annex D (G8 = x^8+x^4+x^3+x^2+1)."""
    reg = 0xFF
    for byte in data:
        for k in range(7, -1, -1):
            bit = (byte >> k) & 1
            msb = (reg >> 7) & 1
            reg = (reg << 1) & 0xFF
            if msb ^ bit:
                reg ^= 0x1D
    return reg ^ 0xFF


def header_crc_ok(superframe: bytes) -> bool:
    """Validate the 8 bit fixed header CRC (ETSI ES 201 980 annex D)."""
    if len(superframe) < 2:
        return False
    return crc8_drm(superframe[:1]) == superframe[1]


def _make_crc16_table() -> Tuple[int, ...]:
    tbl = []
    for byte in range(256):
        reg = byte << 8
        for _ in range(8):
            reg = ((reg << 1) ^ 0x1021) & 0xFFFF if (reg & 0x8000) else (reg << 1) & 0xFFFF
        tbl.append(reg)
    return tuple(tbl)


_CRC16_TABLE = _make_crc16_table()


def audio_crc_ok(au: bytes) -> bool:
    """Validate the 16-bit audio frame content CRC (ETSI ES 201 980 clause 5.3.1.2, annex D)."""
    if len(au) < 3:
        return False
    reg = 0xFFFF
    tbl = _CRC16_TABLE
    mv = memoryview(au)
    for b in mv[:-2]:
        reg = ((reg << 8) & 0xFFFF) ^ tbl[((reg >> 8) ^ b) & 0xFF]
    expected = (mv[-2] << 8) | mv[-1]
    return (reg ^ 0xFFFF) == expected


#: largest USAC access unit: the bit reservoir bounds it to 6144 bit per channel
#: (ETSI ES 201 980 clause 5.3.1.3), i.e. 768 bytes for a mono service
_MAX_FRAME = 6144 // 8

#: largest USAC output buffer (4096 samples, stereo)
_MAX_PCM = 8192
#: FDK flag: generate a concealed substitute frame
_AACDEC_CONCEAL = 1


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
        self._after_bad = False        # next frame's head was inside a bad super frame
        self.bad_superframes = 0
        self.frames = 0

    def reset(self) -> None:
        self.__init__()

    def push(self, data: bytes, frame_len: int) -> List[Tuple[bytes, bool]]:
        """Feed one multiplex frame; returns ``(access unit, intact)`` pairs."""
        if frame_len <= 0 or not data:
            return []
        self._pending += data
        out: List[Tuple[bytes, bool]] = []
        while len(self._pending) >= frame_len:
            sf = bytes(self._pending[:frame_len])
            del self._pending[:frame_len]
            out.extend(self._parse(sf))
        self.frames += len(out)
        return out

    def _parse(self, sf: bytes) -> List[Tuple[bytes, bool]]:
        head = sf[0]
        b = head >> 4
        plen = len(sf) - 2 - 2 * b
        intact = header_crc_ok(sf)
        if not intact or b == 0 or b > 15 or plen <= 0:
            # The header CRC (annex D) failed or the header is impossible: the
            # frame count is unknown, so conceal the usual three frames and wait for
            # the next super frame instead of emitting data from a wrong position.
            self.bad_superframes += 1
            self._pending = bytearray()
            self._last = len(self._payload)
            self._after_bad = True
            return [(b"", False)] * 3
        base = len(self._payload)
        borders: List[int] = []
        prev_pos = plen
        dir_ok = True
        for i in range(b):
            j = len(sf) - 2 * (b - i)
            value = (sf[j] << 8) | sf[j + 1]
            if (value & 0x0F) != b:
                dir_ok = False
                break
            idx = value >> 4
            if idx == 0xFFF:           # border 1 byte before this super frame (in previous)
                pos = -1
            elif idx == 0xFFE:         # border 2 bytes before this super frame (in previous)
                pos = -2
            elif 0 <= idx < plen:
                pos = idx
            else:
                dir_ok = False
                break
            if pos >= prev_pos:
                dir_ok = False
                break
            prev_pos = pos
            if base + pos >= 0:
                borders.append(base + pos)
        if not dir_ok:
            self.bad_superframes += 1
            self._pending = bytearray()
            self._last = len(self._payload)
            self._after_bad = True
            return [(b"", False)] * 3
        self._payload += sf[2:2 + plen]
        borders.reverse()
        out: List[Tuple[bytes, bool]] = []
        for pos in borders:
            if pos < self._last:
                continue
            if pos == self._last:
                self._after_bad = False
                continue
            frame_ok = not self._after_bad
            self._after_bad = False
            out.append((bytes(self._payload[self._last:pos]), frame_ok))
            self._last = pos
        if self._last > 4096:
            del self._payload[:self._last]
            self._last = 0
        elif len(self._payload) - self._last > 4 * _MAX_FRAME:
            del self._payload[:len(self._payload) - _MAX_FRAME]
            self._last = 0
            self._after_bad = True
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

    def conceal(self) -> Optional[np.ndarray]:
        """Generate a substitute frame through the built-in error concealment."""
        return self._decode(None)

    def decode(self, access_unit: bytes) -> Optional[np.ndarray]:
        """Decode one USAC access unit; returns float32 mono samples or ``None``."""
        return self._decode(access_unit)

    def _decode(self, access_unit: Optional[bytes]) -> Optional[np.ndarray]:
        lib = self._lib
        if self._handle is None or lib is None:
            return None
        if access_unit is not None and not access_unit:
            return None
        # USAC frame sizes go up to 4096 samples; CStreamInfo is only filled in
        # after the first frame, so always provide the largest buffer
        size = _MAX_PCM
        flags = 0
        if access_unit is None:
            flags = _AACDEC_CONCEAL
        else:
            buf = (ctypes.c_ubyte * len(access_unit)).from_buffer_copy(access_unit)
            arr = (ctypes.POINTER(ctypes.c_ubyte) * 1)(buf)
            length = (ctypes.c_uint * 1)(len(access_unit))
            valid = (ctypes.c_uint * 1)(len(access_unit))
            lib.aacDecoder_Fill(self._handle, arr, length, valid)
        out = (ctypes.c_int16 * size)()
        err = int(lib.aacDecoder_DecodeFrame(self._handle, out, size, flags))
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

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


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
        self._rate = 0.0
        self._fifo = np.zeros(0, dtype=np.float32)
        self.frames = 0
        self.errors = 0
        self.concealed = 0
        if self._decoder.ready:
            self._set_rate(float(self._decoder.sample_rate or self.NATIVE_RATE))
        else:
            self._decoder.close()

    def _set_rate(self, rate: float) -> None:
        """(Re)build the resampler once the real output rate of the stream is known."""
        if rate <= 0.0:
            return
        self._rate = rate
        self._resampler = (
            LinearResampler(rate, self._out_rate) if abs(rate - self._out_rate) > 1e-6 else None
        )

    # -- state -------------------------------------------------------------
    @property
    def available(self) -> bool:
        return self._decoder.ready

    @property
    def stream_len(self) -> int:
        """Length of one multiplex frame of this audio stream (from the SDC)."""
        return self._stream_len

    @property
    def sample_rate(self) -> int:
        return int(self._decoder.sample_rate or 0)

    @property
    def status(self) -> str:
        if not self._decoder.ready:
            return self._decoder.error or "unavailable"
        return f"{self.sample_rate / 1000:g} kHz"

    def close(self) -> None:
        self._decoder.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def reset(self) -> None:
        self._framer.reset()
        self._fifo = np.zeros(0, dtype=np.float32)
        self.frames = 0
        self.errors = 0
        self.concealed = 0
        if self._resampler is not None:
            self._resampler.reset()

    # -- data --------------------------------------------------------------
    def push(self, data: bytes) -> None:
        """Feed the audio stream bytes of one multiplex frame.

        Damaged super frames are recognised by the fixed header CRC of clause
        5.3.1.1 (annex D), not by an error rate: every super frame with an intact
        header is decoded, and only the ones the decoder rejects or that lost their
        header are concealed.
        """
        if not self._decoder.ready or not data:
            return
        for au, intact in self._framer.push(data, self._stream_len):
            decoded = intact and 2 < len(au) <= _MAX_FRAME and audio_crc_ok(au)
            if decoded:
                pcm = self._decoder.decode(au)
                if pcm is None:
                    pcm = self._decoder.conceal()
                    decoded = False
            else:
                pcm = self._decoder.conceal()
            if self._decoder.sample_rate and self._rate != float(self._decoder.sample_rate):
                self._set_rate(float(self._decoder.sample_rate))
            if pcm is None:
                # even the concealment refused (no decoder state yet): keep the
                # timeline intact with a silent frame of the nominal length
                pcm = np.zeros(int(self._decoder.frame_size or 4096), dtype=np.float32)
                decoded = False
                self.errors += 1
            if decoded:
                self.frames += 1
            else:
                self.concealed += 1
            if self._resampler is not None and pcm.size:
                pcm = self._resampler.process(pcm)
            self._fifo = np.concatenate([self._fifo, pcm.astype(np.float32)])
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


# --------------------------------------------------------------------------
# Standard AAC (ETSI ES 201 980 clause 5.3.1.1)
# --------------------------------------------------------------------------


def _unpack_12bit_borders(buf: bytes, count: int) -> List[int]:
    borders: List[int] = []
    for i in range(count):
        bit_off = 12 * i
        b0 = buf[bit_off // 8]
        b1 = buf[bit_off // 8 + 1]
        if (bit_off & 7) == 0:
            borders.append((b0 << 4) | (b1 >> 4))
        else:
            borders.append(((b0 & 0x0F) << 8) | b1)
    return borders


class AacFramer:
    """Split a Standard DRM AAC stream into ``[CRC-8] + HPP + LPP`` access units."""

    def __init__(self, n_frames: int, len_a: int = 0) -> None:
        self.n_frames = int(n_frames)
        self.n_borders = max(self.n_frames - 1, 0)
        self.header_bytes = (12 * self.n_borders + 7) // 8
        self.len_a = max(int(len_a or 0), 0)
        self._pending = bytearray()
        self.bad_superframes = 0
        self.frames = 0

    def reset(self) -> None:
        self._pending.clear()
        self.bad_superframes = 0
        self.frames = 0

    def push(self, data: bytes, stream_len: int) -> List[Tuple[bytes, bool]]:
        if stream_len <= 0 or self.n_frames <= 0 or not data:
            return []
        self._pending += data
        out: List[Tuple[bytes, bool]] = []
        while len(self._pending) >= stream_len:
            sf = bytes(self._pending[:stream_len])
            del self._pending[:stream_len]
            out.extend(self._parse(sf))
        self.frames += len(out)
        return out

    def _parse(self, sf: bytes) -> List[Tuple[bytes, bool]]:
        n = self.n_frames
        hb = self.header_bytes
        if len(sf) < hb + n:
            self.bad_superframes += 1
            return [(b"", False)] * n
        borders = _unpack_12bit_borders(sf, self.n_borders)
        hpp_total = max(self.len_a - hb, 0) if self.len_a >= hb else 0
        hpp_len = hpp_total // n
        rem_a = hpp_total % n
        crc_off = hb + n * hpp_len + rem_a
        lpp_start = crc_off + n
        total_audio = len(sf) - hb - n - rem_a
        if lpp_start > len(sf) or total_audio <= 0:
            self.bad_superframes += 1
            return [(b"", False)] * n
        prev = 0
        for b in borders:
            if b < prev or b > total_audio:
                self.bad_superframes += 1
                return [(b"", False)] * n
            prev = b
        starts = [0] + borders
        ends = borders + [total_audio]
        crcs = sf[crc_off : crc_off + n]
        lpp_off = lpp_start
        out: List[Tuple[bytes, bool]] = []
        for i in range(n):
            flen = ends[i] - starts[i]
            if flen < hpp_len or lpp_off + (flen - hpp_len) > len(sf):
                out.append((b"", False))
                continue
            hpp = sf[hb + i * hpp_len : hb + (i + 1) * hpp_len]
            lpp_len = flen - hpp_len
            lpp = sf[lpp_off : lpp_off + lpp_len]
            lpp_off += lpp_len
            out.append((bytes((crcs[i],)) + hpp + lpp, True))
        return out


class AacAudio:
    """Decode a Standard DRM AAC stream into PCM via ``libfdk-aac`` (``TT_DRM``)."""

    def __init__(
        self,
        config: bytes,
        stream_len: int,
        len_a: int,
        out_rate: float,
        n_frames: int,
        nominal_rate: float = 24000.0,
        nominal_frame_size: int = 960,
    ) -> None:
        self._framer = AacFramer(n_frames=n_frames, len_a=len_a)
        self._stream_len = max(int(stream_len or 0), 0)
        self._decoder = FdkAacDecoder(config)
        self._out_rate = float(out_rate)
        self._nominal_frame_size = int(nominal_frame_size)
        self._resampler = None
        self._rate = 0.0
        self._fifo = np.zeros(0, dtype=np.float32)
        self.frames = 0
        self.errors = 0
        self.concealed = 0
        if self._decoder.ready:
            self._set_rate(float(self._decoder.sample_rate or nominal_rate))
        else:
            self._decoder.close()

    def _set_rate(self, rate: float) -> None:
        if rate <= 0.0:
            return
        self._rate = rate
        self._resampler = (
            LinearResampler(rate, self._out_rate) if abs(rate - self._out_rate) > 1e-6 else None
        )

    @property
    def available(self) -> bool:
        return self._decoder.ready

    @property
    def stream_len(self) -> int:
        return self._stream_len

    @property
    def sample_rate(self) -> int:
        return int(self._decoder.sample_rate or self._rate or 0)

    @property
    def status(self) -> str:
        if not self._decoder.ready:
            return self._decoder.error or "unavailable"
        return f"{self.sample_rate / 1000:g} kHz"

    def close(self) -> None:
        self._decoder.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def reset(self) -> None:
        self._framer.reset()
        self._fifo = np.zeros(0, dtype=np.float32)
        self.frames = 0
        self.errors = 0
        self.concealed = 0
        if self._resampler is not None:
            self._resampler.reset()

    def push(self, data: bytes) -> None:
        if not self._decoder.ready or not data:
            return
        for au, intact in self._framer.push(data, self._stream_len):
            decoded = intact and len(au) > 1
            if decoded:
                pcm = self._decoder.decode(au)
                if pcm is None:
                    pcm = self._decoder.conceal()
                    decoded = False
            else:
                pcm = self._decoder.conceal()
            if self._decoder.sample_rate and self._rate != float(self._decoder.sample_rate):
                self._set_rate(float(self._decoder.sample_rate))
            if pcm is None:
                pcm = np.zeros(int(self._decoder.frame_size or self._nominal_frame_size), dtype=np.float32)
                decoded = False
                self.errors += 1
            if decoded:
                self.frames += 1
            else:
                self.concealed += 1
            if self._resampler is not None and pcm.size:
                pcm = self._resampler.process(pcm)
            self._fifo = np.concatenate([self._fifo, pcm.astype(np.float32)])
        limit = int(self._out_rate * 2.0)
        if self._fifo.size > limit:
            self._fifo = self._fifo[-limit:]

    def pull(self, count: int) -> np.ndarray:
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


# --------------------------------------------------------------------------
# Dream Opus extension (coding_code=0, rate_code=7)
# --------------------------------------------------------------------------


class DreamOpusFramer:
    """Split a Dream Opus superframe (20 × 20 ms @ 48 kHz) into Opus packets.

    Layout per 400 ms superframe:
    - 30 bytes: twenty 12-bit cumulative end offsets (in bytes from byte 50)
    - 20 bytes: twenty 8-bit Annex-D CRC check words covering ``pkt[:-1]``
    - byte 50+: Opus packets
    """

    N_FRAMES = 20
    HEADER_BYTES = 30
    CRC_BYTES = 20
    PAYLOAD_OFF = HEADER_BYTES + CRC_BYTES

    def __init__(self) -> None:
        self._pending = bytearray()
        self.bad_superframes = 0
        self.frames = 0

    def reset(self) -> None:
        self._pending.clear()
        self.bad_superframes = 0
        self.frames = 0

    def push(self, data: bytes, stream_len: int) -> List[Tuple[bytes, bool]]:
        if stream_len <= 0 or not data:
            return []
        self._pending += data
        out: List[Tuple[bytes, bool]] = []
        while len(self._pending) >= stream_len:
            sf = bytes(self._pending[:stream_len])
            del self._pending[:stream_len]
            out.extend(self._parse(sf))
        self.frames += len(out)
        return out

    def _parse(self, sf: bytes) -> List[Tuple[bytes, bool]]:
        if len(sf) <= self.PAYLOAD_OFF:
            self.bad_superframes += 1
            return [(b"", False)] * self.N_FRAMES
        borders = _unpack_12bit_borders(sf, self.N_FRAMES)
        payload_len = len(sf) - self.PAYLOAD_OFF
        prev = 0
        for b in borders:
            if b <= prev or b > payload_len:
                self.bad_superframes += 1
                return [(b"", False)] * self.N_FRAMES
            prev = b
        crcs = sf[self.HEADER_BYTES : self.PAYLOAD_OFF]
        payload = sf[self.PAYLOAD_OFF :]
        out: List[Tuple[bytes, bool]] = []
        prev = 0
        for i, end in enumerate(borders):
            pkt = payload[prev:end]
            prev = end
            ok = len(pkt) >= 2 and crc8_drm(pkt[:-1]) == crcs[i]
            out.append((pkt, ok))
        return out


class OpusDecoder:
    """Opus packet decoder using ``ctypes`` ``libopus`` with optional ``av`` fallback."""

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
    _lib_failed = False

    def __init__(self, sample_rate: int = 48000, channels: int = 1) -> None:
        self.sample_rate = int(sample_rate)
        self.channels = 2 if int(channels) == 2 else 1
        self.frame_size = 960
        self.error: Optional[str] = None
        self._handle = None
        self._av_codec = None
        self._av_pkt = None
        self._pcm_buf = None

        lib = self._load()
        if lib is not None:
            err = ctypes.c_int(0)
            handle = lib.opus_decoder_create(self.sample_rate, self.channels, ctypes.byref(err))
            if handle and err.value == 0:
                self._handle = handle
                self._pcm_buf = (ctypes.c_float * (5760 * self.channels))()
                return
            if handle:
                lib.opus_decoder_destroy(handle)
        try:
            import av  # type: ignore

            codec = av.CodecContext.create("opus", "r")
            codec.sample_rate = self.sample_rate
            codec.layout = "stereo" if self.channels == 2 else "mono"
            codec.open()
            self._av_codec = codec
            self._av_pkt = av.Packet
            return
        except Exception:
            pass
        self.error = "libopus not installed"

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
        try:
            lib.opus_decoder_create.restype = ctypes.c_void_p
            lib.opus_decoder_create.argtypes = [
                ctypes.c_int32,
                ctypes.c_int,
                ctypes.POINTER(ctypes.c_int),
            ]
            lib.opus_decode_float.restype = ctypes.c_int
            lib.opus_decode_float.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ctypes.c_ubyte),
                ctypes.c_int32,
                ctypes.POINTER(ctypes.c_float),
                ctypes.c_int,
                ctypes.c_int,
            ]
            lib.opus_decoder_destroy.restype = None
            lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
        except AttributeError:
            cls._lib_failed = True
            return None
        cls._lib = lib
        return lib

    @property
    def ready(self) -> bool:
        return self._handle is not None or self._av_codec is not None

    def conceal(self) -> Optional[np.ndarray]:
        return self._decode(None)

    def decode(self, packet: bytes) -> Optional[np.ndarray]:
        return self._decode(packet)

    def _decode(self, packet: Optional[bytes]) -> Optional[np.ndarray]:
        if self._handle is not None and self._lib is not None:
            if packet is None:
                n = int(self._lib.opus_decode_float(self._handle, None, 0, self._pcm_buf, 960, 0))
            elif not packet:
                return None
            else:
                buf = (ctypes.c_ubyte * len(packet)).from_buffer_copy(packet)
                n = int(self._lib.opus_decode_float(
                    self._handle, buf, len(packet), self._pcm_buf, 5760, 0
                ))
            if n <= 0:
                return None
            arr = np.ctypeslib.as_array(self._pcm_buf)[: n * self.channels].copy()
            if self.channels > 1:
                arr = arr.reshape(-1, self.channels).mean(axis=1)
            return arr.astype(np.float32, copy=False)

        if self._av_codec is not None:
            if packet is None:
                return np.zeros(self.frame_size, dtype=np.float32)
            if not packet:
                return None
            try:
                frames = self._av_codec.decode(self._av_pkt(packet))
            except Exception:
                return None
            if not frames:
                return None
            parts = []
            for af in frames:
                arr = af.to_ndarray()
                if arr.ndim == 2:
                    arr = arr.mean(axis=0)
                parts.append(arr.astype(np.float32, copy=False))
            return np.concatenate(parts) if len(parts) > 1 else parts[0]
        return None

    def close(self) -> None:
        if self._handle is not None and self._lib is not None:
            self._lib.opus_decoder_destroy(self._handle)
        self._handle = None
        self._av_codec = None

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


class DreamOpusAudio:
    """Decode a Dream Opus extension stream (48 kHz, 20 ms packets) into PCM."""

    NATIVE_RATE = 48000.0

    def __init__(self, stream_len: int, out_rate: float, channels: int = 1) -> None:
        self._framer = DreamOpusFramer()
        self._stream_len = max(int(stream_len or 0), 0)
        self._decoder = OpusDecoder(sample_rate=48000, channels=channels)
        self._out_rate = float(out_rate)
        self._resampler = (
            LinearResampler(self.NATIVE_RATE, self._out_rate)
            if abs(self.NATIVE_RATE - self._out_rate) > 1e-6 else None
        )
        self._fifo = np.zeros(0, dtype=np.float32)
        self.frames = 0
        self.errors = 0
        self.concealed = 0
        if not self._decoder.ready:
            self._decoder.close()

    @property
    def available(self) -> bool:
        return self._decoder.ready

    @property
    def stream_len(self) -> int:
        return self._stream_len

    @property
    def sample_rate(self) -> int:
        return int(self._decoder.sample_rate)

    @property
    def status(self) -> str:
        if not self._decoder.ready:
            return self._decoder.error or "unavailable"
        return "48 kHz"

    def close(self) -> None:
        self._decoder.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass

    def reset(self) -> None:
        self._framer.reset()
        self._fifo = np.zeros(0, dtype=np.float32)
        self.frames = 0
        self.errors = 0
        self.concealed = 0
        if self._resampler is not None:
            self._resampler.reset()

    def push(self, data: bytes) -> None:
        if not self._decoder.ready or not data:
            return
        for pkt, intact in self._framer.push(data, self._stream_len):
            decoded = intact and len(pkt) >= 2
            if decoded:
                pcm = self._decoder.decode(pkt)
                if pcm is None:
                    pcm = self._decoder.conceal()
                    decoded = False
            else:
                pcm = self._decoder.conceal()
            if pcm is None:
                pcm = np.zeros(self._decoder.frame_size, dtype=np.float32)
                decoded = False
                self.errors += 1
            if decoded:
                self.frames += 1
            else:
                self.concealed += 1
            if self._resampler is not None and pcm.size:
                pcm = self._resampler.process(pcm)
            self._fifo = np.concatenate([self._fifo, pcm.astype(np.float32)])
        limit = int(self._out_rate * 2.0)
        if self._fifo.size > limit:
            self._fifo = self._fifo[-limit:]

    def pull(self, count: int) -> np.ndarray:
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


def create_drm_audio(au, stream_len: int, len_a: int, out_rate: float):
    """Build the audio pipeline matching SDC Entity 9 ``AudioInfo``."""
    if au.opus_extension:
        ch = 2 if au.mode_code == 2 else 1
        return DreamOpusAudio(stream_len=stream_len, out_rate=out_rate, channels=ch)
    if au.coding_code == 0:
        core_rate = au.sample_rate or 0
        n_frames = {12000: 5, 24000: 10, 48000: 20}.get(core_rate, 0)
        if n_frames <= 0:
            return None
        nominal_rate = float(core_rate * (2 if au.sbr else 1))
        nominal_fs = 960 * (2 if au.sbr else 1)
        return AacAudio(
            config=au.config,
            stream_len=stream_len,
            len_a=len_a,
            out_rate=out_rate,
            n_frames=n_frames,
            nominal_rate=nominal_rate,
            nominal_frame_size=nominal_fs,
        )
    if au.coding_code == 3:
        return XheAacAudio(au.config, stream_len, out_rate)
    return None
