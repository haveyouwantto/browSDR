"""Minimal ctypes bindings for the SoapySDR C API.

Why ctypes: the project runs on Python 3.10 (uv-managed venv) while distro
SoapySDR python bindings are built for the system Python.  The C API is stable
and gives us the full sample path (CS16/CF32) without any subprocess or
8-bit rtl_tcp hop.

Only the parts needed by browSDR are wrapped.  All calls are thread-safe as
long as a single thread drives one device/stream (we do: one hardware thread).
"""

from __future__ import annotations

import ctypes
import ctypes.util
import os
import threading
from typing import Dict, List, Optional


# ---------------------------------------------------------------------------
# library loading
# ---------------------------------------------------------------------------

_lib: Optional[ctypes.CDLL] = None
_lib_lock = threading.Lock()


def _find_library() -> str:
    name = ctypes.util.find_library("SoapySDR")
    candidates = [c for c in (name, "libSoapySDR.so.0.8", "libSoapySDR.so") if c]
    for cand in candidates:
        try:
            ctypes.CDLL(cand)
            return cand
        except OSError:
            continue
    raise OSError(
        "libSoapySDR not found. Install it with: sudo apt install libsoapysdr0.8"
    )


class Kwargs(ctypes.Structure):
    _fields_ = [
        ("size", ctypes.c_size_t),
        ("keys", ctypes.POINTER(ctypes.c_char_p)),
        ("vals", ctypes.POINTER(ctypes.c_char_p)),
    ]


class Range(ctypes.Structure):
    _fields_ = [
        ("minimum", ctypes.c_double),
        ("maximum", ctypes.c_double),
        ("step", ctypes.c_double),
    ]


def _kwargs_to_dict(kw: Kwargs) -> Dict[str, str]:
    out = {}
    for i in range(kw.size):
        k = kw.keys[i]
        v = kw.vals[i]
        out[(k or b"").decode("utf-8", "replace")] = (v or b"").decode("utf-8", "replace")
    return out


def _lib_api(lib: ctypes.CDLL) -> ctypes.CDLL:
    c = ctypes
    lib.SoapySDRDevice_lastError.restype = c.c_char_p
    lib.SoapySDRDevice_lastError.argtypes = []

    lib.SoapySDR_setLogLevel.restype = None
    lib.SoapySDR_setLogLevel.argtypes = [c.c_int]

    lib.SoapySDRDevice_enumerateStrArgs.restype = c.POINTER(Kwargs)
    lib.SoapySDRDevice_enumerateStrArgs.argtypes = [c.c_char_p, c.POINTER(c.c_size_t)]

    lib.SoapySDRDevice_makeStrArgs.restype = c.c_void_p
    lib.SoapySDRDevice_makeStrArgs.argtypes = [c.c_char_p]

    lib.SoapySDRDevice_unmake.restype = c.c_int
    lib.SoapySDRDevice_unmake.argtypes = [c.c_void_p]

    lib.SoapySDRDevice_getDriverKey.restype = c.c_char_p
    lib.SoapySDRDevice_getDriverKey.argtypes = [c.c_void_p]
    lib.SoapySDRDevice_getHardwareKey.restype = c.c_char_p
    lib.SoapySDRDevice_getHardwareKey.argtypes = [c.c_void_p]
    lib.SoapySDRDevice_getHardwareInfo.restype = Kwargs
    lib.SoapySDRDevice_getHardwareInfo.argtypes = [c.c_void_p]

    lib.SoapySDRDevice_getNumChannels.restype = c.c_size_t
    lib.SoapySDRDevice_getNumChannels.argtypes = [c.c_void_p, c.c_int]

    # -- stream formats
    lib.SoapySDRDevice_getStreamFormats.restype = c.POINTER(c.c_char_p)
    lib.SoapySDRDevice_getStreamFormats.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.POINTER(c.c_size_t)
    ]

    # -- tuning / rates / gains
    lib.SoapySDRDevice_setSampleRate.restype = c.c_int
    lib.SoapySDRDevice_setSampleRate.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.c_double
    ]
    lib.SoapySDRDevice_getSampleRate.restype = c.c_double
    lib.SoapySDRDevice_getSampleRate.argtypes = [c.c_void_p, c.c_int, c.c_size_t]
    lib.SoapySDRDevice_listSampleRates.restype = c.POINTER(c.c_double)
    lib.SoapySDRDevice_listSampleRates.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.POINTER(c.c_size_t)
    ]
    lib.SoapySDRDevice_getSampleRateRange.restype = c.POINTER(Range)
    lib.SoapySDRDevice_getSampleRateRange.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.POINTER(c.c_size_t)
    ]

    lib.SoapySDRDevice_setFrequency.restype = c.c_int
    lib.SoapySDRDevice_setFrequency.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.c_double, c.c_void_p
    ]
    lib.SoapySDRDevice_getFrequency.restype = c.c_double
    lib.SoapySDRDevice_getFrequency.argtypes = [c.c_void_p, c.c_int, c.c_size_t]
    lib.SoapySDRDevice_getFrequencyRange.restype = c.POINTER(Range)
    lib.SoapySDRDevice_getFrequencyRange.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.POINTER(c.c_size_t)
    ]

    lib.SoapySDRDevice_setBandwidth.restype = c.c_int
    lib.SoapySDRDevice_setBandwidth.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.c_double
    ]
    lib.SoapySDRDevice_getBandwidth.restype = c.c_double
    lib.SoapySDRDevice_getBandwidth.argtypes = [c.c_void_p, c.c_int, c.c_size_t]
    lib.SoapySDRDevice_listBandwidths.restype = c.POINTER(c.c_double)
    lib.SoapySDRDevice_listBandwidths.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.POINTER(c.c_size_t)
    ]

    lib.SoapySDRDevice_listAntennas.restype = c.POINTER(c.c_char_p)
    lib.SoapySDRDevice_listAntennas.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.POINTER(c.c_size_t)
    ]
    lib.SoapySDRDevice_setAntenna.restype = c.c_int
    lib.SoapySDRDevice_setAntenna.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.c_char_p
    ]
    lib.SoapySDRDevice_getAntenna.restype = c.c_char_p
    lib.SoapySDRDevice_getAntenna.argtypes = [c.c_void_p, c.c_int, c.c_size_t]

    lib.SoapySDRDevice_hasGainMode.restype = c.c_bool
    lib.SoapySDRDevice_hasGainMode.argtypes = [c.c_void_p, c.c_int, c.c_size_t]
    lib.SoapySDRDevice_setGainMode.restype = c.c_int
    lib.SoapySDRDevice_setGainMode.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.c_bool
    ]
    lib.SoapySDRDevice_getGainMode.restype = c.c_bool
    lib.SoapySDRDevice_getGainMode.argtypes = [c.c_void_p, c.c_int, c.c_size_t]
    lib.SoapySDRDevice_setGain.restype = c.c_int
    lib.SoapySDRDevice_setGain.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.c_double
    ]
    lib.SoapySDRDevice_getGain.restype = c.c_double
    lib.SoapySDRDevice_getGain.argtypes = [c.c_void_p, c.c_int, c.c_size_t]
    lib.SoapySDRDevice_getGainRange.restype = Range
    lib.SoapySDRDevice_getGainRange.argtypes = [c.c_void_p, c.c_int, c.c_size_t]
    lib.SoapySDRDevice_listGains.restype = c.POINTER(c.c_char_p)
    lib.SoapySDRDevice_listGains.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.POINTER(c.c_size_t)
    ]
    lib.SoapySDRDevice_setGainElement.restype = c.c_int
    lib.SoapySDRDevice_setGainElement.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.c_char_p, c.c_double
    ]

    lib.SoapySDRDevice_hasFrequencyCorrection.restype = c.c_bool
    lib.SoapySDRDevice_hasFrequencyCorrection.argtypes = [c.c_void_p, c.c_int, c.c_size_t]
    lib.SoapySDRDevice_getFrequencyCorrection.restype = c.c_double
    lib.SoapySDRDevice_getFrequencyCorrection.argtypes = [c.c_void_p, c.c_int, c.c_size_t]
    lib.SoapySDRDevice_setFrequencyCorrection.restype = c.c_int
    lib.SoapySDRDevice_setFrequencyCorrection.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.c_double
    ]

    lib.SoapySDRDevice_hasDCOffsetMode.restype = c.c_bool
    lib.SoapySDRDevice_hasDCOffsetMode.argtypes = [c.c_void_p, c.c_int, c.c_size_t]
    lib.SoapySDRDevice_setDCOffsetMode.restype = c.c_int
    lib.SoapySDRDevice_setDCOffsetMode.argtypes = [
        c.c_void_p, c.c_int, c.c_size_t, c.c_bool
    ]

    # -- settings
    lib.SoapySDRDevice_writeSetting.restype = c.c_int
    lib.SoapySDRDevice_writeSetting.argtypes = [c.c_void_p, c.c_char_p, c.c_char_p]
    lib.SoapySDRDevice_readSetting.restype = c.c_char_p
    lib.SoapySDRDevice_readSetting.argtypes = [c.c_void_p, c.c_char_p]

    # -- streams
    lib.SoapySDRDevice_setupStream.restype = c.c_void_p
    lib.SoapySDRDevice_setupStream.argtypes = [
        c.c_void_p, c.c_int, c.c_char_p,
        c.POINTER(c.c_size_t), c.c_size_t, c.c_void_p,
    ]
    lib.SoapySDRDevice_closeStream.restype = c.c_int
    lib.SoapySDRDevice_closeStream.argtypes = [c.c_void_p, c.c_void_p]
    lib.SoapySDRDevice_getStreamMTU.restype = c.c_size_t
    lib.SoapySDRDevice_getStreamMTU.argtypes = [c.c_void_p, c.c_void_p]
    lib.SoapySDRDevice_activateStream.restype = c.c_int
    lib.SoapySDRDevice_activateStream.argtypes = [
        c.c_void_p, c.c_void_p, c.c_int, c.c_longlong, c.c_size_t
    ]
    lib.SoapySDRDevice_deactivateStream.restype = c.c_int
    lib.SoapySDRDevice_deactivateStream.argtypes = [
        c.c_void_p, c.c_void_p, c.c_int, c.c_longlong
    ]
    lib.SoapySDRDevice_readStream.restype = c.c_int
    lib.SoapySDRDevice_readStream.argtypes = [
        c.c_void_p, c.c_void_p,
        c.POINTER(c.c_void_p), c.c_size_t,
        c.POINTER(c.c_int), c.POINTER(c.c_longlong), c.c_long,
    ]
    return lib


def lib() -> ctypes.CDLL:
    global _lib
    if _lib is None:
        with _lib_lock:
            if _lib is None:
                _lib = _lib_api(ctypes.CDLL(_find_library()))
                # keep the driver banners quiet; warnings still print
                _lib.SoapySDR_setLogLevel(3)  # SOAPY_SDR_WARNING
    return _lib


#: SoapySDR direction constant for receive streams
RX = 1
TX = 0

SOAPY_SDR_TIMEOUT = -1
SOAPY_SDR_STREAM_ERROR = -2
SOAPY_SDR_CORRUPTION = -3
SOAPY_SDR_OVERFLOW = -4
SOAPY_SDR_NOT_SUPPORTED = -5
SOAPY_SDR_TIME_ERROR = -6
SOAPY_SDR_UNDERFLOW = -7

_ERRORS = {
    SOAPY_SDR_TIMEOUT: "TIMEOUT",
    SOAPY_SDR_STREAM_ERROR: "STREAM_ERROR",
    SOAPY_SDR_CORRUPTION: "CORRUPTION",
    SOAPY_SDR_OVERFLOW: "OVERFLOW",
    SOAPY_SDR_NOT_SUPPORTED: "NOT_SUPPORTED",
    SOAPY_SDR_TIME_ERROR: "TIME_ERROR",
    SOAPY_SDR_UNDERFLOW: "UNDERFLOW",
}


class StreamError(RuntimeError):
    """The RX stream failed (typically: the device went away)."""


def _raise_soapy(what: str, code: int = 0) -> None:
    msg = lib().SoapySDRDevice_lastError()
    detail = (msg or b"").decode("utf-8", "replace")
    err = _ERRORS.get(code, f"code {code}")
    raise RuntimeError(f"SoapySDR: {what} failed ({err}): {detail}")


def list_devices(args: str = "") -> List[Dict[str, str]]:
    """Enumerate SoapySDR devices. ``args`` is a Soapy markup string."""
    l = lib()
    n = ctypes.c_size_t(0)
    ptr = l.SoapySDRDevice_enumerateStrArgs(args.encode(), ctypes.byref(n))
    if not ptr:
        return []
    return [_kwargs_to_dict(ptr[i]) for i in range(n.value)]


def _string_list(ptr, n: int) -> List[str]:
    if not ptr:
        return []
    return [(ptr[i] or b"").decode("utf-8", "replace") for i in range(n)]


def _double_list(ptr, n: int) -> List[float]:
    if not ptr:
        return []
    return [float(ptr[i]) for i in range(n)]


def _range_list(ptr, n: int) -> List[Dict[str, float]]:
    if not ptr:
        return []
    return [
        {"minimum": ptr[i].minimum, "maximum": ptr[i].maximum, "step": ptr[i].step}
        for i in range(n)
    ]


class SoapyRx:
    """A single-channel RX device with one active stream.

    Supported stream formats: ``CS16`` (int16 IQ, native for most HF/VHF
    hardware) and ``CF32`` (float32 IQ).
    """

    def __init__(
        self,
        device_args: str = "",
        sample_rate: float = 2_048_000.0,
        center_freq: float = 100e6,
        bandwidth: float = 0.0,
        antenna: str = "",
        gain: Optional[float] = None,
        auto_gain: bool = True,
        frequency_correction: float = 0.0,
        stream_format: str = "CS16",
        channel: int = 0,
        dc_offset_auto: bool = True,
        settings: Optional[Dict[str, str]] = None,
        read_timeout_us: int = 100_000,
    ):
        self.device_args = device_args
        self.channel = channel
        self._l = lib()

        self._dev = self._l.SoapySDRDevice_makeStrArgs(device_args.encode())
        if not self._dev:
            _raise_soapy(f"opening device '{device_args or 'default'}'")

        self._stream = None
        self._mtu = 0
        self._active = False
        self._lock = threading.RLock()
        self._buffs = (ctypes.c_void_p * 1)()
        self._flags = ctypes.c_int(0)
        self._time_ns = ctypes.c_longlong(0)
        self._last_buf_ptr = 0

        self._info = _kwargs_to_dict(self._l.SoapySDRDevice_getHardwareInfo(self._dev))
        self.driver = (self._l.SoapySDRDevice_getDriverKey(self._dev) or b"").decode()
        self.hardware = (self._l.SoapySDRDevice_getHardwareKey(self._dev) or b"").decode()

        self.stream_format = stream_format.upper()
        self.sample_rate = float(sample_rate)
        self.center_freq = float(center_freq)
        self.bandwidth = float(bandwidth)
        self.read_timeout_us = int(read_timeout_us)

        # capability snapshot (before we touch anything)
        self.formats = self._get_formats()
        self.sample_rates = self._get_sample_rates()
        self.antennas = self._get_antennas()
        self.gain_range = self._l.SoapySDRDevice_getGainRange(self._dev, RX, channel)
        self.gain_names = self._get_gain_names()

        # sample rate first: many drivers (sdrplay/uhd) want the rate before
        # the analog bandwidth / stream setup.
        self._apply_sample_rate(self.sample_rate)
        if self.bandwidth > 0:
            self.set_bandwidth(self.bandwidth)
        self.set_frequency(self.center_freq)
        if antenna:
            self.set_antenna(antenna)
        if frequency_correction:
            self.set_frequency_correction(frequency_correction)
        self.frequency_correction = float(frequency_correction or 0.0)
        if settings:
            for k, v in settings.items():
                self.write_setting(k, v)

        self.set_gain_mode(auto_gain)
        if gain is not None and not auto_gain:
            self.set_gain(gain)

        if dc_offset_auto:
            try:
                if self._l.SoapySDRDevice_hasDCOffsetMode(self._dev, RX, channel):
                    self._l.SoapySDRDevice_setDCOffsetMode(self._dev, RX, channel, True)
            except Exception:
                pass

        self._open_stream()

    # -- capabilities ------------------------------------------------------
    def _get_formats(self) -> List[str]:
        n = ctypes.c_size_t(0)
        ptr = self._l.SoapySDRDevice_getStreamFormats(
            self._dev, RX, self.channel, ctypes.byref(n)
        )
        return _string_list(ptr, n.value)

    def _get_sample_rates(self) -> List[float]:
        n = ctypes.c_size_t(0)
        ptr = self._l.SoapySDRDevice_listSampleRates(
            self._dev, RX, self.channel, ctypes.byref(n)
        )
        rates = _double_list(ptr, n.value)
        if not rates:
            n = ctypes.c_size_t(0)
            ptr = self._l.SoapySDRDevice_getSampleRateRange(
                self._dev, RX, self.channel, ctypes.byref(n)
            )
            for r in _range_list(ptr, n.value):
                rates.append(float(r["minimum"]))
                rates.append(float(r["maximum"]))
        return rates

    def _get_antennas(self) -> List[str]:
        n = ctypes.c_size_t(0)
        ptr = self._l.SoapySDRDevice_listAntennas(
            self._dev, RX, self.channel, ctypes.byref(n)
        )
        return _string_list(ptr, n.value)

    def _get_gain_names(self) -> List[str]:
        n = ctypes.c_size_t(0)
        ptr = self._l.SoapySDRDevice_listGains(
            self._dev, RX, self.channel, ctypes.byref(n)
        )
        return _string_list(ptr, n.value)

    def bandwidths(self) -> List[float]:
        n = ctypes.c_size_t(0)
        ptr = self._l.SoapySDRDevice_listBandwidths(
            self._dev, RX, self.channel, ctypes.byref(n)
        )
        return _double_list(ptr, n.value)

    def describe(self) -> Dict[str, object]:
        """JSON-friendly description used by the web UI."""
        return {
            "driver": self.driver,
            "hardware": self.hardware,
            "info": self._info,
            "device_args": self.device_args,
            "sample_rate": self.get_sample_rate(),
            "sample_rates": self.sample_rates,
            "bandwidth": self.get_bandwidth(),
            "bandwidths": self.bandwidths(),
            "antennas": self.antennas,
            "antenna": self.get_antenna(),
            "gains": self.gain_names,
            "gain": {
                "min": self.gain_range.minimum,
                "max": self.gain_range.maximum,
                "step": self.gain_range.step or 0.1,
                "value": self.get_gain(),
                "auto": self.get_gain_mode(),
            },
            "formats": self.formats,
            "stream_format": self.stream_format,
            "frequency": self.get_frequency(),
            "frequency_range": self._frequency_range(),
            "frequency_correction": self.frequency_correction,
            "frequency_correction_supported": self.has_frequency_correction(),
        }

    def _frequency_range(self) -> List[Dict[str, float]]:
        n = ctypes.c_size_t(0)
        ptr = self._l.SoapySDRDevice_getFrequencyRange(
            self._dev, RX, self.channel, ctypes.byref(n)
        )
        return _range_list(ptr, n.value)

    # -- stream ------------------------------------------------------------
    def _open_stream(self) -> None:
        chans = (ctypes.c_size_t * 1)(self.channel)
        self._stream = self._l.SoapySDRDevice_setupStream(
            self._dev, RX, self.stream_format.encode(), chans, 1, None
        )
        if not self._stream:
            _raise_soapy(f"setupStream({self.stream_format})")
        self._mtu = int(self._l.SoapySDRDevice_getStreamMTU(self._dev, self._stream))
        if self._mtu <= 0:
            self._mtu = 4096
        self._activate()

    def _activate(self) -> None:
        code = self._l.SoapySDRDevice_activateStream(self._dev, self._stream, 0, 0, 0)
        if code != 0:
            _raise_soapy("activateStream", code)
        self._active = True

    @property
    def mtu(self) -> int:
        return self._mtu

    @property
    def itemsize(self) -> int:
        """Bytes per complex element for the negotiated stream format."""
        return 4 if self.stream_format == "CS16" else 8

    def read(self, buffer) -> int:
        """Read up to ``len(buffer)`` complex samples into ``buffer``.

        ``buffer`` must be a C-contiguous numpy array with dtype int16 of
        shape ``(2*N,)`` for CS16, or float32 ``(2*N,)`` for CF32.
        Returns the number of complex samples read (0 on timeout/error).
        """
        with self._lock:
            if self._stream is None:
                return 0
            # MTU is a hard limit, not a hint: HydraSDR answers a larger
            # request with STREAM_ERROR (-12, "unexpected hardware or receiver
            # state"), which the worker sees as a lost device. Keep the clamp.
            n = min(len(buffer) // 2, self._mtu)
            addr = buffer.ctypes.data
            if addr != self._last_buf_ptr:
                self._buffs[0] = addr
                self._last_buf_ptr = addr
            self._flags.value = 0
            self._time_ns.value = 0
            ret = self._l.SoapySDRDevice_readStream(
                self._dev, self._stream, self._buffs, n,
                ctypes.byref(self._flags), ctypes.byref(self._time_ns),
                self.read_timeout_us,
            )
            if ret > 0:
                return ret
            if ret in (SOAPY_SDR_TIMEOUT, SOAPY_SDR_OVERFLOW,
                       SOAPY_SDR_CORRUPTION, SOAPY_SDR_TIME_ERROR,
                       SOAPY_SDR_UNDERFLOW):
                return 0        # transient: the caller just reads again
            # STREAM_ERROR / NOT_SUPPORTED / unknown: what a driver returns
            # when the device was unplugged.  Raise so the worker can count
            # consecutive failures and start its reconnect logic.
            raise StreamError(
                f"readStream: {_ERRORS.get(ret, ret)}"
                f" ({(self._l.SoapySDRDevice_lastError() or b'').decode()})"
            )

    def pause_stream(self) -> None:
        """Deactivate the stream while idle (keeps device handle open)."""
        with self._lock:
            if self._stream is None or not self._active:
                return
            code = self._l.SoapySDRDevice_deactivateStream(self._dev, self._stream, 0, 0)
            self._active = False
            if code != 0:
                self._l.SoapySDRDevice_closeStream(self._dev, self._stream)
                self._stream = None

    def resume_stream(self) -> None:
        """Reactivate the stream (recreating it if the driver requires)."""
        with self._lock:
            if self._stream is None:
                self._open_stream()
                return
            if self._active:
                return
            code = self._l.SoapySDRDevice_activateStream(self._dev, self._stream, 0, 0, 0)
            if code != 0:
                self._l.SoapySDRDevice_closeStream(self._dev, self._stream)
                self._stream = None
                self._open_stream()
            else:
                self._active = True

    def restart_stream(self) -> None:
        """Recreate the stream (needed by some drivers after a rate change)."""
        with self._lock:
            self._close_stream()
            self._open_stream()

    def _close_stream(self) -> None:
        if self._stream is None:
            return
        if self._active:
            self._l.SoapySDRDevice_deactivateStream(self._dev, self._stream, 0, 0)
            self._active = False
        self._l.SoapySDRDevice_closeStream(self._dev, self._stream)
        self._stream = None

    # -- configuration -----------------------------------------------------
    def _apply_sample_rate(self, rate: float) -> None:
        code = self._l.SoapySDRDevice_setSampleRate(self._dev, RX, self.channel, float(rate))
        if code != 0:
            _raise_soapy(f"setSampleRate({rate})", code)
        self.sample_rate = self.get_sample_rate()

    def set_sample_rate(self, rate: float) -> float:
        with self._lock:
            self._apply_sample_rate(rate)
            if self._stream is not None:
                self.restart_stream()
            self._apply_ppm_locked()
            return self.sample_rate

    def get_sample_rate(self) -> float:
        return float(self._l.SoapySDRDevice_getSampleRate(self._dev, RX, self.channel))

    def set_frequency(self, freq: float) -> float:
        with self._lock:
            code = self._l.SoapySDRDevice_setFrequency(
                self._dev, RX, self.channel, float(freq), None
            )
            if code != 0:
                _raise_soapy(f"setFrequency({freq})", code)
            self.center_freq = float(freq)
            # the sdrplay driver applies the ppm factor to the LO it is handed,
            # so every retune would silently drop the correction: redo it here
            self._apply_ppm_locked()
            return self.center_freq

    def get_frequency(self) -> float:
        return float(self._l.SoapySDRDevice_getFrequency(self._dev, RX, self.channel))

    def set_bandwidth(self, bw: float) -> float:
        with self._lock:
            code = self._l.SoapySDRDevice_setBandwidth(self._dev, RX, self.channel, float(bw))
            if code != 0:
                _raise_soapy(f"setBandwidth({bw})", code)
            self.bandwidth = float(bw)
            return self.get_bandwidth()

    def get_bandwidth(self) -> float:
        return float(self._l.SoapySDRDevice_getBandwidth(self._dev, RX, self.channel))

    def set_antenna(self, name: str) -> str:
        with self._lock:
            code = self._l.SoapySDRDevice_setAntenna(
                self._dev, RX, self.channel, name.encode()
            )
            if code != 0:
                _raise_soapy(f"setAntenna({name})", code)
            return self.get_antenna()

    def get_antenna(self) -> str:
        return (self._l.SoapySDRDevice_getAntenna(self._dev, RX, self.channel) or b"").decode()

    def has_gain_mode(self) -> bool:
        return bool(self._l.SoapySDRDevice_hasGainMode(self._dev, RX, self.channel))

    def set_gain_mode(self, automatic: bool) -> None:
        with self._lock:
            if self._l.SoapySDRDevice_hasGainMode(self._dev, RX, self.channel):
                self._l.SoapySDRDevice_setGainMode(
                    self._dev, RX, self.channel, bool(automatic)
                )

    def get_gain_mode(self) -> bool:
        return bool(self._l.SoapySDRDevice_getGainMode(self._dev, RX, self.channel))

    def set_gain(self, gain: float, element: Optional[str] = None) -> None:
        with self._lock:
            if element:
                code = self._l.SoapySDRDevice_setGainElement(
                    self._dev, RX, self.channel, element.encode(), float(gain)
                )
            else:
                code = self._l.SoapySDRDevice_setGain(
                    self._dev, RX, self.channel, float(gain)
                )
            if code != 0:
                _raise_soapy(f"setGain({gain})", code)

    def get_gain(self) -> float:
        return float(self._l.SoapySDRDevice_getGain(self._dev, RX, self.channel))

    def has_frequency_correction(self) -> bool:
        """True when the driver can apply a frequency (ppm) correction."""
        with self._lock:
            return bool(
                self._l.SoapySDRDevice_hasFrequencyCorrection(self._dev, RX, self.channel)
            )

    def get_frequency_correction(self) -> float:
        with self._lock:
            return float(
                self._l.SoapySDRDevice_getFrequencyCorrection(self._dev, RX, self.channel)
            )

    def _apply_ppm_locked(self) -> None:
        """Write the stored ppm to the driver again (caller holds the lock)."""
        ppm = getattr(self, "frequency_correction", 0.0)
        if not ppm:
            return
        if not self._l.SoapySDRDevice_hasFrequencyCorrection(self._dev, RX, self.channel):
            return
        code = self._l.SoapySDRDevice_setFrequencyCorrection(
            self._dev, RX, self.channel, float(ppm)
        )
        if code != 0:
            _raise_soapy(f"setFrequencyCorrection({ppm})", code)

    def set_frequency_correction(self, ppm: float) -> bool:
        """Apply a crystal correction in ppm; returns False if unsupported.

        ``ppm`` is the *error* of the reference crystal (positive = the radio
        tunes high), so the driver moves the LO to ``f / (1 + ppm * 1e-6)``.
        Measured on the RSP1 at 17.81 MHz: +100 ppm raises the apparent
        frequency of every carrier by 1784 Hz (theory: 1781 Hz).  Turn it up
        until a known carrier sits on its nominal frequency.
        """
        with self._lock:
            if not self._l.SoapySDRDevice_hasFrequencyCorrection(
                self._dev, RX, self.channel
            ):
                return False
            code = self._l.SoapySDRDevice_setFrequencyCorrection(
                self._dev, RX, self.channel, float(ppm)
            )
            if code != 0:
                _raise_soapy(f"setFrequencyCorrection({ppm})", code)
            self.frequency_correction = float(ppm)
            return True

    def write_setting(self, key: str, value: str) -> None:
        with self._lock:
            code = self._l.SoapySDRDevice_writeSetting(
                self._dev, key.encode(), str(value).encode()
            )
            if code != 0:
                _raise_soapy(f"writeSetting({key}={value})", code)

    def read_setting(self, key: str) -> Optional[str]:
        v = self._l.SoapySDRDevice_readSetting(self._dev, key.encode())
        return v.decode() if v else None

    def close(self) -> None:
        # never block forever here: a hardware thread may still be inside a
        # blocking readStream() (e.g. during shutdown)
        acquired = self._lock.acquire(timeout=2.0)
        try:
            self._close_stream()
        finally:
            if acquired:
                self._lock.release()
            if self._dev:
                self._l.SoapySDRDevice_unmake(self._dev)
                self._dev = None

    def __enter__(self) -> "SoapyRx":
        return self

    def __exit__(self, *exc) -> None:
        self.close()
