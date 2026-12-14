"""SDR worker: hardware source, ring buffer and per-client DSP.

Data flow::

    [hardware thread]  SoapySDR readStream (CS16/CF32)
        -> convert to complex64 (numpy, vectorised)
        -> RingBuffer.write()

    [thread pool]      /stream/fft   : RingBuffer.read -> SpectrumAnalyzer
                       /audio        : RingBuffer.read -> Demodulator

Hardware settings (tune/gain/rate/...) are applied *in the hardware thread* so
a blocking readStream can never stall the asyncio event loop.
"""

from __future__ import annotations

import asyncio
import socket
import struct
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from typing import Callable, Dict, List, Optional, Set, Tuple

import numpy as np

import soapy
from dsp import (
    AUDIO_FS,
    MODES,
    Demodulator,
    SpectrumAnalyzer,
    WienerDenoiser,
    encode_spectrum_db,
)

#: upper bound for one FFT frame (samples pulled out of the ring buffer)
# How long an unread client may keep its DSP running before we skip it.
IDLE_DSP_GRACE = 3.0
#: how long a completely quiet session survives before the idle sweep drops it
IDLE_CLIENT_MAX_AGE = 30.0
MAX_FFT_INPUT = 1 << 21
#: audio block size in seconds (also the input burst per audio request)
AUDIO_BLOCK_SECONDS = 0.04
#: if a client falls further behind than this, jump to the live edge
MAX_AUDIO_LAG_SECONDS = 1.0
#: no samples for this long (or this many consecutive stream errors) means the
#: device is gone: the supervisor closes it and polls until it comes back
NO_DATA_TIMEOUT = 5.0
MAX_STREAM_ERRORS = 10
#: reconnect polling: first retry after RECONNECT_MIN s, backing off to _MAX
RECONNECT_MIN = 1.0
RECONNECT_MAX = 5.0


# ---------------------------------------------------------------------------
# ring buffer
# ---------------------------------------------------------------------------


class RingBuffer:
    """Single-writer circular buffer of complex64 samples.

    Samples are addressed by *absolute* index (total samples ever written), so
    readers can ask for "the block that follows sample N" without worrying
    about wrap-around.
    """

    def __init__(self, capacity: int):
        self.cap = max(4096, int(capacity))
        self.buf = np.zeros(self.cap, dtype=np.complex64)
        self._w = 0
        self._total = 0
        self._lock = threading.RLock()

    @property
    def total(self) -> int:
        return self._total

    @property
    def oldest(self) -> int:
        return max(0, self._total - self.cap)

    def clear(self) -> None:
        with self._lock:
            self._w = 0
            self._total = 0

    def write(self, data: np.ndarray) -> None:
        n = int(data.size)
        if n <= 0:
            return
        with self._lock:
            if n >= self.cap:
                self.buf[:] = data[-self.cap:]
                self._w = 0
                self._total += n
                return
            end = self._w + n
            if end <= self.cap:
                self.buf[self._w:end] = data
            else:
                k = self.cap - self._w
                self.buf[self._w:] = data[:k]
                self.buf[: end - self.cap] = data[k:]
            self._w = end % self.cap
            self._total += n

    # -- zero-copy-ish input converters ---------------------------------
    # The ring stores interleaved complex64 = (I,Q) float32 pairs, so integer
    # hardware samples can be scaled *straight into* the ring, skipping the
    # intermediate complex buffer entirely.

    def _dest_f32(self, n: int):
        """Yield (destination float32 views, sample count) handling wrapping."""
        if n >= self.cap:
            n = self.cap
            self._w = 0
        end = self._w + n
        dst = self.buf.view(np.float32)
        if end <= self.cap:
            yield dst[2 * self._w: 2 * end], n
        else:
            k = self.cap - self._w
            yield dst[2 * self._w:], k
            yield dst[: 2 * (end - self.cap)], n - k
        self._w = end % self.cap
        self._total += n

    def write_cs16(self, iq: np.ndarray, scale: float) -> None:
        """Convert interleaved int16 IQ into the ring at full speed."""
        n = int(iq.size) // 2
        if n <= 0:
            return
        with self._lock:
            if n >= self.cap:
                src = iq[-2 * self.cap:]
                dst = self.buf.view(np.float32)
                np.multiply(src, scale, out=dst, dtype=np.float32)
                self._w = 0
                self._total += self.cap
                return
            end = self._w + n
            dst = self.buf.view(np.float32)
            if end <= self.cap:
                np.multiply(iq[: 2 * n], scale, out=dst[2 * self._w: 2 * end], dtype=np.float32)
                self._w = 0 if end == self.cap else end
            else:
                k = self.cap - self._w
                np.multiply(iq[: 2 * k], scale, out=dst[2 * self._w:], dtype=np.float32)
                np.multiply(iq[2 * k: 2 * n], scale, out=dst[: 2 * (n - k)], dtype=np.float32)
                self._w = end - self.cap
            self._total += n

    def write_cf32(self, iq: np.ndarray) -> None:
        n = int(iq.size) // 2
        if n <= 0:
            return
        with self._lock:
            if n >= self.cap:
                self.buf.view(np.float32)[:] = iq[-2 * self.cap:]
                self._w = 0
                self._total += self.cap
                return
            end = self._w + n
            dst = self.buf.view(np.float32)
            if end <= self.cap:
                dst[2 * self._w: 2 * end] = iq[: 2 * n]
                self._w = 0 if end == self.cap else end
            else:
                k = self.cap - self._w
                dst[2 * self._w:] = iq[: 2 * k]
                dst[: 2 * (n - k)] = iq[2 * k: 2 * n]
                self._w = end - self.cap
            self._total += n

    def write_cu8(self, iq: np.ndarray, scale: float = 1.0 / 127.5) -> None:
        n = int(iq.size) // 2
        if n <= 0:
            return
        with self._lock:
            if n >= self.cap:
                dst = self.buf.view(np.float32)
                np.multiply(iq[-2 * self.cap:], scale, out=dst, dtype=np.float32)
                np.subtract(dst, 1.0, out=dst)
                self._w = 0
                self._total += self.cap
                return
            end = self._w + n
            dst = self.buf.view(np.float32)
            if end <= self.cap:
                out_view = dst[2 * self._w: 2 * end]
                np.multiply(iq[: 2 * n], scale, out=out_view, dtype=np.float32)
                np.subtract(out_view, 1.0, out=out_view)
                self._w = 0 if end == self.cap else end
            else:
                k = self.cap - self._w
                v1 = dst[2 * self._w:]
                v2 = dst[: 2 * (n - k)]
                np.multiply(iq[: 2 * k], scale, out=v1, dtype=np.float32)
                np.subtract(v1, 1.0, out=v1)
                np.multiply(iq[2 * k: 2 * n], scale, out=v2, dtype=np.float32)
                np.subtract(v2, 1.0, out=v2)
                self._w = end - self.cap
            self._total += n

    def read(self, start: int, n: int) -> Tuple[np.ndarray, int]:
        """Copy ``n`` samples starting at absolute index ``start`` without stalling the writer."""
        for _ in range(3):
            with self._lock:
                total = self._total
                oldest = self.oldest
                if start < oldest:
                    start = oldest
                want = min(int(n), total - start)
                if want <= 0:
                    return np.empty(0, dtype=np.complex64), start
                i0 = (self._w - (total - start)) % self.cap
                # Hold the lock only when the reader is already close to the
                # overwrite edge; otherwise copy outside the lock so the
                # hardware thread is never blocked on a multi-MB memcpy.
                if (total - start) > (self.cap // 2):
                    return self._copy_span(i0, want), start
            out = self._copy_span(i0, want)
            with self._lock:
                if self.oldest <= start and self._total >= start + want:
                    return out, start
        with self._lock:
            total = self._total
            if start < self.oldest:
                start = self.oldest
            want = min(int(n), total - start)
            if want <= 0:
                return np.empty(0, dtype=np.complex64), start
            i0 = (self._w - (total - start)) % self.cap
            return self._copy_span(i0, want), start

    def _copy_span(self, i0: int, n: int) -> np.ndarray:
        if i0 + n <= self.cap:
            return self.buf[i0:i0 + n].copy()
        k = self.cap - i0
        out = np.empty(n, dtype=np.complex64)
        out[:k] = self.buf[i0:]
        out[k:] = self.buf[: n - k]
        return out

    def read_slices(self, start: int, n: int) -> Tuple[Tuple[np.ndarray, ...], int, int, bool]:
        """Return zero-copy views into ``buf`` when safe, else copy."""
        with self._lock:
            total = self._total
            oldest = self.oldest
            if start < oldest:
                start = oldest
            want = min(int(n), total - start)
            if want <= 0:
                return (), start, 0, False
            i0 = (self._w - (total - start)) % self.cap
            if (total - start) <= (self.cap // 2):
                if i0 + want <= self.cap:
                    return (self.buf[i0:i0 + want],), start, want, True
                k = self.cap - i0
                return (self.buf[i0:], self.buf[: want - k]), start, want, True
            return (self._copy_span(i0, want),), start, want, False

    def latest(self, n: int) -> Tuple[np.ndarray, int]:
        with self._lock:
            total = self._total
            n = min(int(n), total)
            return self.read(total - n, n)


# ---------------------------------------------------------------------------
# hardware sources
# ---------------------------------------------------------------------------


class Source:
    kind = "none"
    format = "none"
    mtu = 4096

    def read(self, buffer: np.ndarray) -> int:  # pragma: no cover - interface
        raise NotImplementedError

    def describe(self) -> Dict[str, object]:
        return {"driver": self.kind}

    def close(self) -> None:  # pragma: no cover - interface
        pass


class SoapySource(Source):
    """Direct libSoapySDR device (no rtl_tcp, full CS16/CF32 resolution)."""

    kind = "soapy"

    def __init__(self, cfg: Dict[str, object]):
        kwargs = dict(
            device_args=str(cfg.get("soapy_device", "") or ""),
            sample_rate=float(cfg.get("sample_rate", 2_048_000)),
            center_freq=float(cfg.get("center_freq", 100e6)),
            bandwidth=float(cfg.get("bandwidth", 0) or 0),
            antenna=str(cfg.get("antenna", "") or ""),
            gain=None if cfg.get("gain") in (None, "", -1) else float(cfg["gain"]),
            auto_gain=bool(cfg.get("auto_gain", not cfg.get("gain"))),
            frequency_correction=float(cfg.get("frequency_correction", 0) or 0),
            stream_format=str(cfg.get("stream_format", "CS16")),
            settings=cfg.get("soapy_settings") or {},
        )
        self.dev = soapy.SoapyRx(**kwargs)
        self.format = self.dev.stream_format
        self.mtu = int(self.dev.mtu)
        self._desc: Dict[str, object] = {}
        self.refresh_description()

    @property
    def sample_rate(self) -> float:
        return float(self.dev.sample_rate)

    @property
    def center_freq(self) -> float:
        return float(self.dev.center_freq)

    def read(self, buffer: np.ndarray) -> int:
        return self.dev.read(buffer)

    def refresh_description(self) -> None:
        """Re-query the driver (takes the device lock: hardware thread only)."""
        try:
            self._desc = self.dev.describe()
        except Exception as exc:  # noqa: BLE001
            print(f"SoapySource: describe failed: {exc}")

    def describe(self) -> Dict[str, object]:
        # cached: describe() hits the driver and would block on the device
        # lock held by readStream; /api/status must never do that
        return self._desc or {"driver": self.kind}

    # settings are applied from the hardware thread only
    def set_center_freq(self, freq: float) -> None:
        self.dev.set_frequency(freq)

    def set_sample_rate(self, rate: float) -> None:
        self.dev.set_sample_rate(rate)

    def set_gain(self, gain: float) -> None:
        self.dev.set_gain(gain)

    def set_gain_mode(self, automatic: bool) -> None:
        self.dev.set_gain_mode(automatic)

    def set_antenna(self, name: str) -> None:
        self.dev.set_antenna(name)

    def set_bandwidth(self, bw: float) -> None:
        self.dev.set_bandwidth(bw)

    def set_frequency_correction(self, ppm: float) -> None:
        self.dev.set_frequency_correction(ppm)

    def pause(self) -> None:
        self.dev.pause_stream()

    def resume(self) -> None:
        self.dev.resume_stream()

    def close(self) -> None:
        self.dev.close()


class RtlTcpSource(Source):
    """Legacy rtl_tcp source (8 bit, kept for remote dongles)."""

    kind = "rtl_tcp"
    format = "CU8"

    # rtl_tcp command ids
    CMD_FREQ = 1
    CMD_RATE = 2
    CMD_GAIN_MODE = 3
    CMD_GAIN = 4
    CMD_PPM = 5
    CMD_BIAS_TEE = 12

    def __init__(self, cfg: Dict[str, object]):
        host = str(cfg.get("rtl_tcp_host", cfg.get("sdr_host", "127.0.0.1")))
        port = int(cfg.get("rtl_tcp_port", cfg.get("sdr_port", 1234)))
        self.sock = socket.create_connection((host, port), timeout=5.0)
        self.sock.settimeout(5.0)
        self.host, self.port = host, port
        self.info = self._recv_exact(12)
        self.sample_rate = 0.0
        self.center_freq = 0.0
        self.mtu = 8192
        self.set_sample_rate(float(cfg.get("sample_rate", 2_048_000)))
        self.set_center_freq(float(cfg.get("center_freq", 100e6)))
        if cfg.get("gain") not in (None, "", -1):
            self.set_gain_mode(False)
            self.set_gain(float(cfg["gain"]))
        else:
            self.set_gain_mode(True)

    def _recv_exact(self, n: int) -> bytes:
        out = b""
        while len(out) < n:
            chunk = self.sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("rtl_tcp closed during handshake")
            out += chunk
        return out

    def _cmd(self, cmd: int, arg: int) -> None:
        try:
            self.sock.sendall(struct.pack(">BI", cmd, int(arg) & 0xFFFFFFFF))
        except OSError as exc:  # pragma: no cover
            print(f"rtl_tcp command {cmd} failed: {exc}")

    def read(self, buffer: np.ndarray) -> int:
        view = memoryview(buffer).cast("B")
        want = view.nbytes
        got = 0
        while got < want:
            try:
                k = self.sock.recv_into(view[got:])
            except socket.timeout:
                break
            except OSError:
                break
            if k <= 0:
                break
            got += k
            if got >= 512 and (got & 1) == 0:
                break
        return got // 2

    def set_center_freq(self, freq: float) -> None:
        self.center_freq = float(freq)
        self._cmd(self.CMD_FREQ, int(freq))

    def set_sample_rate(self, rate: float) -> None:
        self.sample_rate = float(rate)
        self._cmd(self.CMD_RATE, int(rate))

    def set_gain(self, gain: float) -> None:
        self._cmd(self.CMD_GAIN, int(round(gain)))

    def set_gain_mode(self, automatic: bool) -> None:
        self._cmd(self.CMD_GAIN_MODE, 0 if automatic else 1)

    def set_antenna(self, name: str) -> None:
        pass

    def set_bandwidth(self, bw: float) -> None:
        pass

    def set_frequency_correction(self, ppm: float) -> None:
        self._cmd(self.CMD_PPM, int(ppm))

    def describe(self) -> Dict[str, object]:
        magic, tuner, gain_count = struct.unpack(">4sII", self.info)
        return {
            "driver": "rtl_tcp",
            "hardware": f"{self.host}:{self.port}",
            "label": f"rtl_tcp {self.host}:{self.port}",
            "tuner": tuner,
            "gain_steps": gain_count,
            "formats": ["CU8"],
            "stream_format": "CU8",
            "sample_rate": self.sample_rate,
            "center_freq": self.center_freq,
            "gain": {"min": 0, "max": 500, "step": 1, "value": 0, "auto": True},
            "antennas": [],
            "bandwidths": [],
        }

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


def make_source(cfg: Dict[str, object]) -> Source:
    source = str(cfg.get("source") or "").lower()
    if not source:
        source = "rtl_tcp" if cfg.get("sdr_command") else "soapy"
    if source in ("soapy", "soapysdr"):
        return SoapySource(cfg)
    if source in ("rtl_tcp", "rtltcp"):
        return RtlTcpSource(cfg)
    raise ValueError(f"unknown source '{source}' (use 'soapy' or 'rtl_tcp')")


def list_devices(args: str = "") -> List[Dict[str, str]]:
    try:
        return soapy.list_devices(args)
    except Exception as exc:  # noqa: BLE001
        print(f"device enumeration failed: {exc}")
        return []


# ---------------------------------------------------------------------------
# clients
# ---------------------------------------------------------------------------


class Client:
    """Per browser session state (one demodulator + one analyser)."""

    def __init__(self, session_id: str, fs: float, center_freq: float):
        self.session_id = session_id
        self.demod = Demodulator(fs)
        self.spectrum = SpectrumAnalyzer(fs)
        self.lock = threading.Lock()
        self.fft_lock = threading.Lock()

        self.canvas_width = 1024
        self.zoom = 1.0
        self.view_center_freq = center_freq
        self.demod_freq = center_freq
        self.demod_mode = "AM"
        self.demod_bw = 9000.0
        self.fft_enabled = True
        self.fft_fps = 20.0
        #: last time a reader asked for a frame; drives IDLE_DSP_GRACE
        self.poll_seen = time.time()
        #: server-side audio post-processing
        self.denoise = False
        self.denoise_strength = 1.0
        #: server-side squelch (channel power gate); never used in RAW
        self.squelch = False
        self.squelch_db = -70.0
        self._denoiser: Optional[WienerDenoiser] = None   # built on first use
        self.audio_ptr = 0
        self.last_seen = time.time()
        self.audio_fs = AUDIO_FS
        self.closed = False

    _MODES = MODES

    def close(self) -> None:
        self.closed = True
        with self.lock:
            self.demod.close()
            self._denoiser = None

    @property
    def denoiser(self) -> WienerDenoiser:
        if self._denoiser is None:
            self._denoiser = WienerDenoiser(AUDIO_FS)
        return self._denoiser

    def reset_denoiser(self) -> None:
        if self._denoiser is not None:
            self._denoiser.reset()

    def update(self, **kwargs) -> None:
        """Apply session settings; unknown keys and bad values are ignored."""
        # legacy aliases used by older frontends
        if "bw" in kwargs:
            kwargs.setdefault("demod_bw", kwargs["bw"])
        if "center_freq" in kwargs:
            kwargs.setdefault("view_center_freq", kwargs["center_freq"])
        if "mode" in kwargs:
            kwargs.setdefault("demod_mode", kwargs["mode"])
        if "denoise" in kwargs and bool(kwargs["denoise"]) != self.denoise:
            # stale noise statistics must not leak into the new state
            self.reset_denoiser()
        for key, raw in kwargs.items():
            conv = self._SETTINGS.get(key)
            if conv is None:
                continue  # not a session setting (never setattr arbitrary names)
            try:
                value = conv(raw)
            except (TypeError, ValueError):
                continue
            if value is None:
                continue
            setattr(self, key, value)
        self.last_seen = time.time()

    def touch(self) -> None:
        self.last_seen = time.time()


def _finite(lo: float, hi: float):
    def conv(v):
        f = float(v)
        if not np.isfinite(f):
            return None
        return float(min(max(f, lo), hi))
    return conv


def _mode(v):
    m = str(v).upper()
    return m if m in Client._MODES else None


Client._SETTINGS = {
    "canvas_width": lambda v: int(min(max(int(v), 64), 8192)),
    "zoom": _finite(1.0, 1e6),
    "view_center_freq": _finite(0.0, 1e12),
    "demod_freq": _finite(0.0, 1e12),
    "demod_mode": _mode,
    "demod_bw": _finite(10.0, 5e6),
    "fft_enabled": bool,
    "fft_fps": _finite(1.0, 60.0),
    "denoise": bool,
    "denoise_strength": _finite(0.0, 1.0),
    "squelch": bool,
    "squelch_db": _finite(-120.0, 0.0),
}


# ---------------------------------------------------------------------------
# worker
# ---------------------------------------------------------------------------


class SDRWorker:
    def __init__(self, config: Optional[Dict[str, object]] = None,
                 device_id: str = "default", name: str = ""):
        self.config = dict(config or {})
        self.device_id = str(device_id or "default")
        self.name = str(name or self.config.get("name") or "")
        self.source: Optional[Source] = None
        self.error: Optional[str] = None

        self.sample_rate = float(self.config.get("sample_rate", 2_048_000))
        self.center_freq = float(self.config.get("center_freq", 100e6))
        self.gain = self.config.get("gain")
        self.auto_gain = bool(self.config.get("auto_gain", self.gain in (None, "", -1)))
        self.antenna = str(self.config.get("antenna", "") or "")
        self.bandwidth = float(self.config.get("bandwidth", 0) or 0)
        self.ppm = float(self.config.get("frequency_correction", 0) or 0)

        buffer_seconds = float(self.config.get("buffer_seconds", 1.5))
        self.ring = RingBuffer(int(self.sample_rate * buffer_seconds))

        self.clients: Dict[str, Client] = {}
        self._cmds: List[Tuple[object, tuple]] = []
        self._cmd_lock = threading.Lock()
        self._stop = threading.Event()
        self._hw_thread: Optional[threading.Thread] = None
        self._executor = self._new_executor("dsp", "dsp_threads", 3)
        self._fft_executor = self._new_executor("fft", "fft_threads", 2)
        self._hw_buf: Optional[np.ndarray] = None
        self.samples_seen = 0
        self.audio_samples_seen = 0
        self.audio_bytes_seen = 0
        self.last_sample_time = 0.0

        # hot plug
        self.state = "searching"         # "connected" | "lost" | "searching"
        self.reconnects = 0
        self._had_device = False        # a device was open at least once
        self._closing = False
        self._busy = False               # restart()/reconnect in progress
        self._lost = threading.Event()   # set by the hardware thread
        self._wake_hw = threading.Event()
        self._standby = False
        self.idle_standby = bool(self.config.get("idle_standby", True))
        self.idle_standby_seconds = float(self.config.get("idle_standby_seconds", 5.0))
        self._sup_task: Optional[asyncio.Task] = None
        self._next_try = 0.0
        self._next_gc = 0.0
        self._retry_delay = RECONNECT_MIN
        self._last_open_error: Optional[str] = None
        self._last_streaming = False

        # push notifications for SSE state streams (thread-safe)
        self._state_waiters: Set[Tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._waiters_lock = threading.Lock()
        self._on_state_change: Optional[Callable[[], None]] = None
        self._on_client_drop: Optional[Callable[[str], None]] = None

        # automatic hardware recentring (filter vs analog bandwidth)
        self.auto_retune = bool(self.config.get("auto_retune", True))
        #: where the passband lands after a retune, as a fraction of the usable
        #: bandwidth away from the LO (keeps it off the DC spike)
        self.retune_offset = float(self.config.get("auto_retune_offset", 0.125))

    # -- state change push -------------------------------------------------
    def notify_state(self) -> None:
        cb = self._on_state_change
        if cb is not None:
            try:
                cb()
            except Exception:  # noqa: BLE001
                pass
        with self._waiters_lock:
            waiters = list(self._state_waiters)
        for loop, ev in waiters:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def subscribe_state(self) -> Tuple[asyncio.AbstractEventLoop, asyncio.Event]:
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        with self._waiters_lock:
            self._state_waiters.add((loop, ev))
        return loop, ev

    def unsubscribe_state(self, token: Tuple[asyncio.AbstractEventLoop, asyncio.Event]) -> None:
        with self._waiters_lock:
            self._state_waiters.discard(token)

    # -- lifecycle --------------------------------------------------------
    def _new_executor(self, name: str, key: str, default: int) -> ThreadPoolExecutor:
        """Audio (real time) and spectrum frames get separate pools so a busy
        waterfall can never delay the audio of any client."""
        return ThreadPoolExecutor(
            max_workers=max(1, int(self.config.get(key, default))),
            thread_name_prefix=name,
        )

    def _runtime_config(self) -> Dict[str, object]:
        """config.json merged with what the user changed at run time.

        A re-opened device must come back exactly as it was left (centre,
        rate, gain, antenna, ppm), not as config.json says.
        """
        cfg = dict(self.config)
        cfg.update(
            sample_rate=self.sample_rate,
            center_freq=self.center_freq,
            antenna=self.antenna,
            bandwidth=self.bandwidth,
            frequency_correction=self.ppm,
            auto_gain=self.auto_gain,
            gain=self.gain,
        )
        return cfg

    async def start(self, cfg: Optional[Dict[str, object]] = None,
                    quiet: bool = False) -> bool:
        """Open the source and start the hardware thread.

        ``quiet`` suppresses repeated identical failure messages (used by the
        reconnect poller, which would otherwise log every attempt).
        """
        loop = asyncio.get_running_loop()
        try:
            source = await loop.run_in_executor(
                None, make_source, cfg if cfg is not None else self.config
            )
        except Exception as exc:  # noqa: BLE001
            msg = f"{type(exc).__name__}: {exc}"
            self.error = msg
            if not quiet or msg != self._last_open_error:
                print(f"SDRWorker: cannot open source: {msg}")
            self._last_open_error = msg
            if self.state != "lost":
                self.state = "searching"
            self.notify_state()
            return False
        self._last_open_error = None
        self.source = source

        self.sample_rate = float(getattr(source, "sample_rate", self.sample_rate))
        self.center_freq = float(getattr(source, "center_freq", self.center_freq))
        self.ring = RingBuffer(
            int(self.sample_rate * float(self.config.get("buffer_seconds", 1.5)))
        )
        self._hw_buf = np.zeros(
            self._hw_read_size(source) * 2,
            dtype=np.int16 if source.format == "CS16" else
            np.float32 if source.format == "CF32" else np.uint8,
        )

        # one stop event per thread: a thread that is still stuck inside a
        # dead driver call must never wake up and resume against the new device
        self._stop = threading.Event()
        self._lost.clear()
        self._wake_hw.clear()
        self._standby = False
        self._hw_thread = threading.Thread(
            target=self._hw_loop, args=(source, self._stop),
            name="sdr-hw", daemon=True,
        )
        self._hw_thread.start()
        self.error = None
        self.state = "connected"
        self._had_device = True
        print(
            f"SDRWorker: {source.kind} source ready, "
            f"{self.sample_rate/1e6:.3f} MSps, {self.center_freq/1e6:.4f} MHz, "
            f"format {source.format}, mtu {source.mtu}"
        )
        self.notify_state()
        return True

    async def _release_source(self) -> None:
        """Stop the hardware thread and close the device (never blocks forever)."""
        self._stop.set()
        self._wake_hw.set()
        thread, self._hw_thread = self._hw_thread, None
        loop = asyncio.get_running_loop()
        if thread is not None:
            await loop.run_in_executor(None, thread.join, 3.0)
            if thread.is_alive():
                # a driver call is wedged: do not touch the device handle from
                # here (close() would block on the same lock) - leaking it is
                # fine, the stop event keeps the old thread from ever resuming
                print("SDRWorker: hardware thread did not stop; leaving device open")
                self.source = None
        src, self.source = self.source, None
        if src is not None:
            def _close() -> None:
                try:
                    src.close()
                except Exception:  # noqa: BLE001
                    pass
            try:
                await asyncio.wait_for(loop.run_in_executor(None, _close), 5.0)
            except asyncio.TimeoutError:
                print("SDRWorker: closing the device timed out; abandoned")

    async def stop(self) -> None:
        await self._release_source()
        self._executor.shutdown(wait=False, cancel_futures=True)
        self._fft_executor.shutdown(wait=False, cancel_futures=True)

    async def shutdown(self) -> None:
        """Final stop at application exit (also ends the reconnect poller)."""
        self._closing = True
        task, self._sup_task = self._sup_task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        for sid, client in list(self.clients.items()):
            self.clients.pop(sid, None)
            self._retire_client(client)
            if self._on_client_drop is not None:
                try:
                    self._on_client_drop(sid)
                except Exception:  # noqa: BLE001
                    pass
        await self.stop()

    async def restart(self, config: Optional[Dict[str, object]] = None) -> bool:
        while self._busy:               # never overlap with a reconnect attempt
            await asyncio.sleep(0.05)
        self._busy = True
        try:
            await self.stop()
            if config is not None:
                self.config = dict(config)
            self._executor = self._new_executor("dsp", "dsp_threads", 3)
            self._fft_executor = self._new_executor("fft", "fft_threads", 2)
            self._lost.clear()
            ok = await self.start()
            if ok:
                for client in list(self.clients.values()):
                    self._rebind_client(client)
            else:
                # not plugged in (yet): the poller keeps trying with the new
                # configuration, so plugging the device in later just works
                self._next_try = time.monotonic() + self._retry_delay
            return ok
        finally:
            self._busy = False

    # -- hot plug ---------------------------------------------------------
    def start_supervisor(self) -> None:
        """Watch the device: reopen it when it is (re)plugged in."""
        if self._sup_task is None:
            self._sup_task = asyncio.get_running_loop().create_task(
                self._supervise(), name="sdr-supervisor"
            )

    async def _supervise(self) -> None:
        while not self._closing:
            try:
                await asyncio.sleep(0.5)
                now = time.monotonic()
                if now >= self._next_gc:
                    self._next_gc = now + 10.0
                    self.drop_idle_clients()
                if self._busy or self._closing:
                    continue
                if self.source is not None and not self._lost.is_set():
                    if self._standby:
                        continue
                    streaming = (time.time() - self.last_sample_time) < 1.0
                    if streaming != self._last_streaming:
                        self._last_streaming = streaming
                        self.notify_state()
                    continue                       # healthy
                if self.source is not None:        # the hardware thread gave up
                    self._busy = True
                    try:
                        await self._release_source()
                    finally:
                        self._busy = False
                    self._retry_delay = RECONNECT_MIN
                    self._next_try = time.monotonic() + RECONNECT_MIN
                    self.state = "lost"
                    self._last_streaming = False
                    self.notify_state()
                if time.monotonic() < self._next_try:
                    continue
                self._busy = True
                try:
                    had = self._had_device
                    ok = await self.start(self._runtime_config(), quiet=True)
                    if ok:
                        for client in list(self.clients.values()):
                            self._rebind_client(client)
                        self._retry_delay = RECONNECT_MIN
                        if had:
                            self.reconnects += 1
                            print(f"SDRWorker: device back (reconnect #{self.reconnects})")
                            self.notify_state()
                        else:
                            print("SDRWorker: device connected")
                    else:
                        self._retry_delay = min(self._retry_delay * 1.5, RECONNECT_MAX)
                        self._next_try = time.monotonic() + self._retry_delay
                finally:
                    self._busy = False
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self._busy = False
                print(f"SDRWorker: supervisor error: {type(exc).__name__}: {exc}")

    # -- hardware thread --------------------------------------------------
    def _queue(self, fn, *args) -> None:
        with self._cmd_lock:
            self._cmds.append((fn, args))
        self._wake_hw.set()

    def _apply_commands(self) -> bool:
        with self._cmd_lock:
            cmds, self._cmds = self._cmds, []
        for fn, args in cmds:
            try:
                fn(*args)
            except Exception as exc:  # noqa: BLE001
                self.error = f"{type(exc).__name__}: {exc}"
                print(f"SDRWorker: hardware command failed: {self.error}")
        refresh = getattr(self.source, "refresh_description", None)
        if cmds:
            if refresh is not None:
                refresh()
            self.notify_state()
        return bool(cmds)

    def _hw_loop(self, src: Source, stop: threading.Event) -> None:
        fmt = src.format
        scale = 1.0 / 32768.0
        last_ok = time.monotonic()
        errors = 0
        empty_since: Optional[float] = None
        can_pause = self.idle_standby and hasattr(src, "pause") and hasattr(src, "resume")

        def lost(reason: str) -> None:
            self.error = f"device lost: {reason}"
            self.state = "lost"
            self._standby = False
            self._last_streaming = False
            print(f"SDRWorker: {self.error}")
            self._lost.set()
            self.notify_state()

        while not stop.is_set():
            if self._apply_commands():
                last_ok = time.monotonic()   # a retune/rate change may stall reads
            if stop.is_set():
                break
            if not self.clients:
                now_mono = time.monotonic()
                if empty_since is None:
                    empty_since = now_mono
                elif can_pause and (now_mono - empty_since) >= self.idle_standby_seconds:
                    try:
                        src.pause()
                    except Exception as exc:  # noqa: BLE001
                        lost(f"pause failed: {type(exc).__name__}: {exc}")
                        return
                    self._standby = True
                    self._last_streaming = False
                    self.notify_state()
                    while not stop.is_set() and not self.clients:
                        self._wake_hw.clear()
                        if self._apply_commands():
                            last_ok = time.monotonic()
                        if stop.is_set() or self.clients:
                            break
                        self._wake_hw.wait(0.25)
                    if stop.is_set():
                        break
                    try:
                        src.resume()
                    except Exception as exc:  # noqa: BLE001
                        lost(f"resume failed: {type(exc).__name__}: {exc}")
                        return
                    self._standby = False
                    empty_since = None
                    errors = 0
                    last_ok = time.monotonic()
            else:
                empty_since = None

            hw_buf = self._hw_buf            # replaced by a sample-rate change
            t_read = time.monotonic()
            try:
                n = src.read(hw_buf)
            except Exception as exc:  # noqa: BLE001
                errors += 1
                self.error = f"read failed: {type(exc).__name__}: {exc}"
                if errors == 1:
                    print(f"SDRWorker: {self.error}")
                    self.notify_state()
                if errors >= MAX_STREAM_ERRORS:
                    lost(f"{errors} consecutive stream errors")
                    return
                time.sleep(0.1)
                continue
            if stop.is_set():
                break                        # do not feed a ring that moved on
            if n <= 0:
                if time.monotonic() - last_ok > NO_DATA_TIMEOUT:
                    lost(f"no samples for {NO_DATA_TIMEOUT:.0f} s")
                    return
                if time.monotonic() - t_read < 0.001:
                    time.sleep(0.002)
                continue
            if errors:
                errors = 0
                self.error = None
                self.notify_state()
            last_ok = time.monotonic()
            if self.clients:
                view = hw_buf[: 2 * n]
                if fmt == "CS16":
                    self.ring.write_cs16(view, scale)
                elif fmt == "CF32":
                    self.ring.write_cf32(view)
                else:  # CU8 (rtl_tcp)
                    self.ring.write_cu8(view)
            self.samples_seen += n
            self.last_sample_time = time.time()
            if not self._last_streaming:
                self._last_streaming = True
                self.notify_state()

    # -- clients ----------------------------------------------------------
    def _retire_client(self, client: Client) -> None:
        client.closed = True
        if client.lock.acquire(blocking=False):
            try:
                client.demod.close()
                client._denoiser = None
            finally:
                client.lock.release()
            return
        try:
            self._executor.submit(client.close)
        except RuntimeError:
            client.close()

    def _rebind_client(self, client: Client) -> None:
        with client.lock:
            old_demod = client.demod
            client.demod = Demodulator(self.sample_rate)
            client.spectrum = SpectrumAnalyzer(self.sample_rate)
            client.reset_denoiser()
            client.audio_ptr = self.ring.total
            old_demod.close()

    def update_client(self, session_id: str, /, **kwargs) -> Client:
        client = self.clients.get(session_id)
        created = client is None
        if client is None:
            client = Client(session_id, self.sample_rate, self.center_freq)
            client.denoise = bool(self.config.get("denoise", False))
            client.denoise_strength = float(
                self.config.get("denoise_strength", 1.0)
            )
            client.squelch = bool(self.config.get("squelch", False))
            client.squelch_db = float(self.config.get("squelch_db", -70.0))
            client.fft_fps = float(self.config.get("fft_fps", 20.0))
            client.audio_ptr = self.ring.total
            self.clients[session_id] = client
            self._wake_hw.set()
        client.update(**kwargs)
        self._apply_hardware(**kwargs)
        self._auto_retune(client, kwargs)
        if created or any(k not in ("view_center_freq", "zoom", "canvas_width") for k in kwargs):
            self.notify_state()
        return client

    # -- automatic recentring ---------------------------------------------
    def analog_bandwidth(self) -> float:
        """Usable bandwidth around the LO in Hz.

        The analog filter setting (explicit, else what the driver reports),
        never wider than the sample rate; the sample rate itself when the
        device has no analog bandwidth control (rtl_tcp).
        """
        fs = float(self.sample_rate)
        abw = float(self.bandwidth or 0.0)
        if abw <= 0 and self.source is not None:
            try:
                abw = float(self.source.describe().get("bandwidth") or 0.0)
            except Exception:  # noqa: BLE001
                abw = 0.0
        return min(abw, fs) if abw > 0 else fs

    @staticmethod
    def passband(mode: str, freq: float, bw: float) -> Tuple[float, float]:
        """RF edges (Hz) of the demodulator filter."""
        mode = str(mode).upper()
        if mode in ("USB", "SAM-U"):
            return freq, freq + bw
        if mode in ("LSB", "SAM-L"):
            return freq - bw, freq
        return freq - 0.5 * bw, freq + 0.5 * bw

    def _frequency_limits(self) -> Tuple[float, float]:
        lo, hi = 0.0, 1e12
        try:
            ranges = self.source.describe().get("frequency_range") or []
            if ranges:
                lo = min(float(r["minimum"]) for r in ranges)
                hi = max(float(r["maximum"]) for r in ranges)
        except Exception:  # noqa: BLE001
            pass
        return lo, hi

    def _auto_retune(self, client: Client, kwargs: Dict[str, object]) -> None:
        """Move the hardware centre when the filter no longer fits the analog band.

        Triggered by a change of the client's frequency, mode or filter
        bandwidth.  While the passband lies inside ``centre +/- analog_bw/2``
        nothing happens.  Otherwise the LO moves so the passband fits again,
        leaving it on the side it came from (more room in the direction of
        travel, and away from the DC spike).  An explicit ``center_freq`` from
        the client always wins.
        """
        if not self.auto_retune or self.source is None:
            return
        if "center_freq" in kwargs:
            return
        if not any(k in kwargs for k in ("demod_freq", "demod_mode", "demod_bw",
                                         "mode", "bw")):
            return
        lo, hi = self.passband(client.demod_mode, client.demod_freq, client.demod_bw)
        usable = self.analog_bandwidth()
        half = 0.5 * usable
        c = self.center_freq
        if lo >= c - half - 0.5 and hi <= c + half + 0.5:
            return                                      # fits: nothing to do

        width = hi - lo
        mid = 0.5 * (lo + hi)
        off = max(0.0, min(self.retune_offset * usable, 0.5 * (usable - width)))
        if lo < c - half and hi > c + half:
            off = 0.0                                   # wider than the band
        elif hi > c + half:
            new = mid + off                             # left through the top
        else:
            new = mid - off                             # left through the bottom
        if off == 0.0:
            new = mid
        fmin, fmax = self._frequency_limits()
        new = float(round(min(max(new, fmin), fmax)))
        if new == c:
            return
        print(f"SDRWorker: filter {lo/1e6:.4f}-{hi/1e6:.4f} MHz leaves the "
              f"{usable/1e6:.3f} MHz analog band, retuning {c/1e6:.4f} -> "
              f"{new/1e6:.4f} MHz")
        self._apply_hardware(center_freq=new)
        # the requesting client keeps looking at its channel
        client.view_center_freq = float(round(mid))
        self._clamp_views()

    def _clamp_views(self) -> None:
        """Keep every client's spectrum view inside the captured band."""
        c, fs = self.center_freq, self.sample_rate
        for cl in list(self.clients.values()):
            span = fs / max(1.0, float(cl.zoom))
            lo, hi = c - fs / 2 + span / 2, c + fs / 2 - span / 2
            v = float(cl.view_center_freq)
            cl.view_center_freq = min(hi, max(lo, v)) if lo <= hi else c

    def set_hardware(self, **kwargs) -> None:
        """Apply hardware settings without creating a session."""
        self._apply_hardware(**kwargs)
        self.notify_state()

    def _apply_hardware(self, **kwargs) -> None:
        if "center_freq" in kwargs:
            freq = float(kwargs["center_freq"])
            if freq != self.center_freq:
                self.center_freq = freq
                self._queue(self._hw_set_center_freq, freq)
        if "gain" in kwargs and kwargs["gain"] not in (None, "", -1):
            gain = float(kwargs["gain"])
            self.gain = gain
            self.auto_gain = False
            self._queue(self._hw_set_gain, gain)
        if "auto_gain" in kwargs and kwargs["auto_gain"] is not None:
            self.auto_gain = bool(kwargs["auto_gain"])
            self._queue(self._hw_set_gain_mode, self.auto_gain)
            if not self.auto_gain and self.gain not in (None, "", -1):
                self._queue(self._hw_set_gain, float(self.gain))
        elif "gain_mode" in kwargs:
            self.auto_gain = str(kwargs["gain_mode"]).lower() in ("auto", "true", "1")
            self._queue(self._hw_set_gain_mode, self.auto_gain)
        if "antenna" in kwargs and kwargs["antenna"]:
            self.antenna = str(kwargs["antenna"])
            self._queue(self._hw_set_antenna, self.antenna)
        if "bandwidth" in kwargs:
            self.bandwidth = float(kwargs["bandwidth"] or 0)
            if self.bandwidth > 0:
                self._queue(self._hw_set_bandwidth, self.bandwidth)
        if "sample_rate" in kwargs and kwargs["sample_rate"]:
            rate = float(kwargs["sample_rate"])
            if abs(rate - self.sample_rate) > 1:
                self._queue(self._hw_set_sample_rate, rate)
        if "frequency_correction" in kwargs:
            ppm = float(kwargs["frequency_correction"] or 0)
            self.ppm = ppm
            self._queue(self._hw_set_ppm, ppm)

    def _hw_set_center_freq(self, freq: float) -> None:
        assert self.source is not None
        self.source.set_center_freq(freq)
        self.center_freq = freq

    def _hw_set_gain(self, gain: float) -> None:
        assert self.source is not None
        self.source.set_gain_mode(False)
        self.source.set_gain(gain)

    def _hw_set_gain_mode(self, automatic: bool) -> None:
        assert self.source is not None
        self.source.set_gain_mode(automatic)

    def _hw_set_antenna(self, name: str) -> None:
        assert self.source is not None
        self.source.set_antenna(name)

    def _hw_set_bandwidth(self, bw: float) -> None:
        assert self.source is not None
        self.source.set_bandwidth(bw)

    def _hw_set_ppm(self, ppm: float) -> None:
        assert self.source is not None
        set_ppm = getattr(self.source, "set_frequency_correction", None)
        if set_ppm is None:
            print(f"SDRWorker: {self.source.kind} has no ppm correction")
            return
        if set_ppm(ppm) is False:
            print(f"SDRWorker: {self.source.kind} driver does not support ppm correction")

    def _hw_read_size(self, source: Source) -> int:
        """Per-read sample count: ~8.3 ms at low rates so FFT keeps 60 fps, full MTU at high rates."""
        target = max(1024, int(self.sample_rate / 120.0))
        return max(1, min(int(source.mtu), target))

    def _hw_set_sample_rate(self, rate: float) -> None:
        assert self.source is not None
        self.source.set_sample_rate(rate)
        self.sample_rate = float(rate)
        self.ring = RingBuffer(
            int(self.sample_rate * float(self.config.get("buffer_seconds", 1.5)))
        )
        self._hw_buf = np.zeros(
            self._hw_read_size(self.source) * 2,
            dtype=np.int16 if self.source.format == "CS16" else
            np.float32 if self.source.format == "CF32" else np.uint8,
        )
        for client in list(self.clients.values()):
            self._rebind_client(client)

    # -- status -----------------------------------------------------------
    def status(self) -> Dict[str, object]:
        streaming = (time.time() - self.last_sample_time) < 1.0
        device = {}
        if self.source is not None:
            try:
                device = self.source.describe()
            except Exception:  # noqa: BLE001
                device = {"driver": self.source.kind}
        return {
            "device_id": self.device_id,
            "name": self.name or device.get("hardware") or device.get("driver") or self.device_id,
            "source": self.source.kind if self.source else None,
            "device": device,
            "sample_rate": self.sample_rate,
            "center_freq": self.center_freq,
            "gain": self.gain,
            "gain_mode": "auto" if self.auto_gain else "manual",
            "antenna": self.antenna,
            "bandwidth": self.bandwidth,
            "frequency_correction": self.ppm,
            "formats": [self.source.format] if self.source else [],
            "clients": len(self.clients),
            "streaming": streaming and not self._standby,
            "standby": self._standby,
            "state": self.state,
            "connected": self.source is not None and not self._lost.is_set(),
            "reconnects": self.reconnects,
            "analog_bandwidth": self.analog_bandwidth(),
            "auto_retune": self.auto_retune,
            "samples_seen": self.samples_seen,
            "error": self.error,
        }

    # -- DSP entry points (called from the event loop) --------------------
    async def get_fft(self, session_id: str) -> Optional[Dict[str, object]]:
        client = self.clients.get(session_id)
        if client is None or client.closed or not client.fft_enabled or self.ring.total < 16:
            return None
        client.touch()
        client.poll_seen = time.time()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._fft_executor, self._compute_fft, client)

    def _compute_fft(self, client: Client) -> Optional[Dict[str, object]]:
        # A client nobody is reading from must not keep costing an FFT per
        # frame: the browser may have closed the tab, or stopped scrolling.
        if client.closed or time.time() - getattr(client, "poll_seen", 0.0) > IDLE_DSP_GRACE:
            return None
        width = int(max(64, min(client.canvas_width, 8192)))
        zoom = max(1.0, float(client.zoom))
        if self.ring.total < 16:
            return None
        f_offset = float(client.view_center_freq) - self.center_freq
        try:
            with client.fft_lock:
                if client.closed:
                    return None
                db, span = client.spectrum.compute_from_ring(
                    self.ring, width, zoom, f_offset, MAX_FFT_INPUT
                )
            data = encode_spectrum_db(db)
        except Exception as exc:  # noqa: BLE001
            print(f"FFT error: {type(exc).__name__}: {exc}")
            traceback.print_exc()
            return None
        return {
            "data": data,
            "width": width,
            "center_freq": client.view_center_freq,
            "hw_center": self.center_freq,
            "sample_rate": self.sample_rate,
            "zoom": zoom,
            "actual_span": span,
            "offset": f_offset,
        }

    async def demodulate_audio(
        self, session_id: str
    ) -> Optional[Tuple[np.ndarray, float, int]]:
        client = self.clients.get(session_id)
        if client is None or client.closed:
            return None
        n_in = max(1024, int(self.sample_rate * AUDIO_BLOCK_SECONDS))
        avail = self.ring.total - client.audio_ptr
        if 0 <= avail < n_in:
            return None
        client.touch()
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._compute_audio, client)

    def snap_audio_live(self, session_id: str, lead_seconds: float = 0.08) -> None:
        client = self.clients.get(session_id)
        if client is not None:
            client.audio_ptr = max(0, self.ring.total - int(self.sample_rate * lead_seconds))

    def _compute_audio(
        self, client: Client
    ) -> Optional[Tuple[np.ndarray, float, int]]:
        if client.closed:
            return None
        n_in = max(1024, int(self.sample_rate * AUDIO_BLOCK_SECONDS))
        lag_limit = min(int(self.sample_rate * MAX_AUDIO_LAG_SECONDS), int(self.ring.cap * 0.8))

        ring = self.ring
        total = ring.total
        if client.audio_ptr > total or total - client.audio_ptr > lag_limit:
            # client fell behind, ring wrapped/reset, or just tuned: jump to the live edge
            client.audio_ptr = max(0, total - int(self.sample_rate * 0.08))

        if total - client.audio_ptr < n_in:
            return None

        slices, start, got, zero_copy = ring.read_slices(client.audio_ptr, n_in)
        if got < n_in:
            return None

        try:
            with client.lock:
                if client.closed:
                    return None
                client.demod.center_freq = self.center_freq
                client.demod.usable_bw = self.analog_bandwidth()
                rebuilt = client.demod.configure(
                    client.demod_mode,
                    float(client.demod_bw),
                    float(client.demod_freq) - self.center_freq,
                    fs=self.sample_rate,
                )
                if rebuilt:
                    client.reset_denoiser()
                client.demod.configure_squelch(
                    client.squelch, float(client.squelch_db)
                )
                audio = client.demod.process_chunks(slices)
                if zero_copy and (ring.oldest > start or ring.total < start + got):
                    client.audio_ptr = max(0, ring.total - int(self.sample_rate * 0.08))
                    return None
                if (client.denoise and client.demod.mode != "RAW"
                        and not client.demod.decoder.data_only):
                    audio = client.denoiser.process(
                        audio, strength=client.denoise_strength
                    )
                client.audio_fs = getattr(client.demod, "out_fs", client.demod.audio_fs)
                agc = float(getattr(client.demod.audio_agc, "gain", 1.0) or 1.0)
                stereo = bool(client.demod.stereo)
                if audio.size:
                    frames = int(audio.shape[0]) if audio.ndim > 1 else int(audio.size)
                    self.audio_samples_seen += frames
                    self.audio_bytes_seen += int(audio.size) * 4   # float32 values
        except Exception as exc:  # noqa: BLE001
            print(f"demod error: {type(exc).__name__}: {exc}")
            traceback.print_exc()
            return None

        client.audio_ptr = start + got
        client.stereo = stereo
        return audio, agc, client.audio_fs

    def get_decoder_status(
        self, session_id: str, enable_ttl: float = 2.0
    ) -> Optional[Dict[str, object]]:
        client = self.clients.get(session_id)
        if client is None or client.closed:
            return None
        if enable_ttl > 0:
            client.demod.enable_diagnostics(enable_ttl)
        return client.demod.diagnostics(
            mode=getattr(client, "demod_mode", None),
            bw=getattr(client, "demod_bw", None),
        )

    # -- control ----------------------------------------------------------
    def tune(self, session_id: str, freq: float) -> None:
        client = self.clients.get(session_id)
        if client is not None:
            client.demod_freq = float(freq)
            client.update(demod_freq=float(freq))

    def drop_client(self, session_id: str) -> bool:
        """Forget one session now. Called when its SSE/FFT stream ends."""
        client = self.clients.pop(session_id, None)
        if client is None:
            return False
        self._retire_client(client)
        if self._on_client_drop is not None:
            try:
                self._on_client_drop(session_id)
            except Exception:  # noqa: BLE001
                pass
        self.notify_state()
        return True

    def drop_idle_clients(self, max_age: float = IDLE_CLIENT_MAX_AGE) -> int:
        """Forget sessions that have not talked to the server for a while.

        A closed browser tab leaves its Client behind: the SSE stream ends, but
        nothing told us, so every idle client would keep its own FFT and
        demodulator running. 15 minutes of that multiplied the DSP load by the
        number of tabs ever opened. The keep-alive is 5 s, so 30 s is generous.
        """
        cutoff = time.time() - max_age
        stale = [sid for sid, c in list(self.clients.items()) if c.last_seen < cutoff]
        for sid in stale:
            client = self.clients.pop(sid, None)
            if client is not None:
                self._retire_client(client)
            if self._on_client_drop is not None:
                try:
                    self._on_client_drop(sid)
                except Exception:  # noqa: BLE001
                    pass
        if stale:
            self.notify_state()
        return len(stale)


# ---------------------------------------------------------------------------
# multi-device manager
# ---------------------------------------------------------------------------


_MANAGER_ONLY_KEYS = ("devices", "default_device")


class WorkerManager:
    """Run one or more ``SDRWorker`` instances simultaneously and route sessions."""

    def __init__(self, config: Optional[Dict[str, object]] = None):
        self.config = dict(config or {})
        self.workers: Dict[str, SDRWorker] = {}
        self.session_device: Dict[str, str] = {}
        self._state_waiters: Set[Tuple[asyncio.AbstractEventLoop, asyncio.Event]] = set()
        self._waiters_lock = threading.Lock()

        shared = {k: v for k, v in self.config.items() if k not in _MANAGER_ONLY_KEYS}
        entries = self.config.get("devices")
        if isinstance(entries, list) and len(entries) > 0:
            for idx, raw in enumerate(entries):
                if not isinstance(raw, dict):
                    continue
                merged = dict(shared)
                merged.update(raw)
                dev_id = self._unique_id(str(raw.get("id") or f"dev-{idx + 1}"))
                name = str(
                    raw.get("name")
                    or raw.get("soapy_device")
                    or (f"{raw.get('rtl_tcp_host')}:{raw.get('rtl_tcp_port', 1234)}"
                        if raw.get("source") == "rtl_tcp" and raw.get("rtl_tcp_host") else "")
                    or dev_id
                )
                w = SDRWorker(merged, device_id=dev_id, name=name)
                w._on_state_change = self.notify_state
                w._on_client_drop = self._forget_session_mapping
                self.workers[dev_id] = w
        if not self.workers:
            name = str(
                self.config.get("name")
                or self.config.get("soapy_device")
                or "Default SDR"
            )
            dev_id = str(self.config.get("device_id") or "default")
            w = SDRWorker(shared, device_id=dev_id, name=name)
            w._on_state_change = self.notify_state
            w._on_client_drop = self._forget_session_mapping
            self.workers[dev_id] = w

        req_default = str(self.config.get("default_device") or "")
        self.default_id = req_default if req_default in self.workers else next(iter(self.workers))

    def notify_state(self) -> None:
        with self._waiters_lock:
            waiters = list(self._state_waiters)
        for loop, ev in waiters:
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError:
                pass

    def subscribe_state(self) -> Tuple[asyncio.AbstractEventLoop, asyncio.Event]:
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        with self._waiters_lock:
            self._state_waiters.add((loop, ev))
        return loop, ev

    def unsubscribe_state(self, token: Tuple[asyncio.AbstractEventLoop, asyncio.Event]) -> None:
        with self._waiters_lock:
            self._state_waiters.discard(token)

    def _unique_id(self, base: str) -> str:
        clean = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in base).strip("-") or "dev"
        cand = clean
        n = 2
        while cand in self.workers:
            cand = f"{clean}-{n}"
            n += 1
        return cand

    async def start_all(self) -> List[bool]:
        results = await asyncio.gather(*(w.start() for w in self.workers.values()))
        for w, ok in zip(self.workers.values(), results):
            if not ok:
                print(f"SDRWorker[{w.device_id}] started without a device: waiting for it to be plugged in")
            w.start_supervisor()
        return list(results)

    async def shutdown_all(self) -> None:
        await asyncio.gather(*(w.shutdown() for w in self.workers.values()))

    def get_worker(self, device_id: Optional[str] = None) -> SDRWorker:
        if device_id and device_id in self.workers:
            return self.workers[device_id]
        return self.workers[self.default_id]

    def worker_for(self, session_id: str) -> Optional[SDRWorker]:
        dev_id = self.session_device.get(session_id)
        if dev_id and dev_id in self.workers:
            w = self.workers[dev_id]
            if session_id in w.clients:
                return w
        for w in self.workers.values():
            if session_id in w.clients:
                self.session_device[session_id] = w.device_id
                return w
        return None

    def _forget_session_mapping(self, session_id: str) -> None:
        self.session_device.pop(session_id, None)

    def drop_client(self, session_id: str) -> bool:
        """Drop a session from whichever worker owns it and clean routing."""
        dev_id = self.session_device.pop(session_id, None)
        if dev_id and dev_id in self.workers:
            if self.workers[dev_id].drop_client(session_id):
                return True
        dropped = False
        for w in self.workers.values():
            if w.drop_client(session_id):
                dropped = True
        return dropped

    def register(self, session_id: str, device_id: Optional[str] = None) -> Tuple[SDRWorker, Client]:
        w = self.get_worker(device_id)
        self.session_device[session_id] = w.device_id
        client = w.update_client(session_id)
        client.audio_ptr = w.ring.total
        return w, client

    def switch_device(self, session_id: str, device_id: str) -> Tuple[SDRWorker, Client]:
        if device_id not in self.workers:
            raise KeyError(f"unknown device '{device_id}'")
        new_w = self.workers[device_id]
        old_w = self.worker_for(session_id)
        if old_w is new_w and session_id in new_w.clients:
            return new_w, new_w.clients[session_id]

        prefs: Dict[str, object] = {}
        if old_w is not None:
            old_client = old_w.clients.pop(session_id, None)
            if old_client is not None:
                prefs = {
                    "canvas_width": old_client.canvas_width,
                    "fft_enabled": old_client.fft_enabled,
                    "fft_fps": old_client.fft_fps,
                    "denoise": old_client.denoise,
                    "denoise_strength": old_client.denoise_strength,
                    "demod_mode": old_client.demod_mode,
                    "demod_bw": old_client.demod_bw,
                }
                old_w._retire_client(old_client)

        self.session_device[session_id] = new_w.device_id
        prefs["view_center_freq"] = new_w.center_freq
        prefs["demod_freq"] = new_w.center_freq
        prefs["zoom"] = 1.0
        client = new_w.update_client(session_id, **prefs)
        client.audio_ptr = new_w.ring.total
        self.notify_state()
        return new_w, client

    def summaries(self) -> List[Dict[str, object]]:
        out: List[Dict[str, object]] = []
        for w in self.workers.values():
            desc: Dict[str, object] = {}
            if w.source is not None:
                try:
                    desc = w.source.describe()
                except Exception:  # noqa: BLE001
                    desc = {}
            out.append({
                "id": w.device_id,
                "name": w.name or desc.get("hardware") or desc.get("driver") or w.device_id,
                "source": w.source.kind if w.source else w.config.get("source", "soapy"),
                "soapy_device": w.config.get("soapy_device", ""),
                "driver": desc.get("driver", ""),
                "hardware": desc.get("hardware", ""),
                "state": w.state,
                "connected": w.source is not None and not w._lost.is_set(),
                "streaming": (time.time() - w.last_sample_time) < 1.0 and not w._standby,
                "standby": w._standby,
                "center_freq": w.center_freq,
                "sample_rate": w.sample_rate,
                "clients": len(w.clients),
                "error": w.error,
            })
        return out

    async def add_worker(self, cfg: Dict[str, object]) -> SDRWorker:
        shared = {k: v for k, v in self.config.items() if k not in _MANAGER_ONLY_KEYS}
        merged = dict(shared)
        merged.update(cfg)
        dev_id = self._unique_id(str(cfg.get("id") or cfg.get("name") or cfg.get("soapy_device") or "dev"))
        name = str(cfg.get("name") or cfg.get("soapy_device") or dev_id)
        w = SDRWorker(merged, device_id=dev_id, name=name)
        w._on_state_change = self.notify_state
        w._on_client_drop = self._forget_session_mapping
        self.workers[dev_id] = w
        await w.start()
        w.start_supervisor()
        self.notify_state()
        return w

    async def remove_worker(self, device_id: str) -> None:
        if device_id not in self.workers:
            raise KeyError(f"unknown device '{device_id}'")
        if len(self.workers) <= 1:
            raise ValueError("cannot remove the last device")
        w = self.workers.pop(device_id)
        if self.default_id == device_id:
            self.default_id = next(iter(self.workers))
        for sid in list(w.clients.keys()):
            self.switch_device(sid, self.default_id)
        await w.shutdown()
        self.notify_state()

    def drop_idle_clients(self, max_age: float = IDLE_CLIENT_MAX_AGE) -> int:
        removed = 0
        for w in self.workers.values():
            removed += w.drop_idle_clients(max_age)
        active = {sid for w in self.workers.values() for sid in w.clients}
        for sid in [s for s in self.session_device if s not in active]:
            del self.session_device[sid]
        return removed

