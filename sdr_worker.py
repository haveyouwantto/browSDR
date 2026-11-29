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
from typing import Dict, List, Optional, Tuple

import numpy as np

import soapy
from dsp import (
    AUDIO_FS,
    Demodulator,
    SpectrumAnalyzer,
    WienerDenoiser,
    encode_spectrum_db,
)

#: upper bound for one FFT frame (samples pulled out of the ring buffer)
MAX_FFT_INPUT = 1 << 21
#: audio block size in seconds (also the input burst per audio request)
AUDIO_BLOCK_SECONDS = 0.02
#: if a client falls further behind than this, jump to the live edge
MAX_AUDIO_LAG_SECONDS = 0.35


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
            src = iq[: 2 * min(n, self.cap)]
            if n > self.cap:
                src = iq[-2 * self.cap:]
            for dst, count in self._dest_f32(n):
                if count == n:
                    np.multiply(src, scale, out=dst, dtype=np.float32)
                else:
                    np.multiply(src[: 2 * count], scale, out=dst, dtype=np.float32)
                    src = src[2 * count:]

    def write_cf32(self, iq: np.ndarray) -> None:
        n = int(iq.size) // 2
        if n <= 0:
            return
        with self._lock:
            src = iq[: 2 * min(n, self.cap)]
            if n > self.cap:
                src = iq[-2 * self.cap:]
            for dst, count in self._dest_f32(n):
                dst[:] = src[: 2 * count]
                src = src[2 * count:]

    def write_cu8(self, iq: np.ndarray, scale: float = 1.0 / 127.5) -> None:
        n = int(iq.size) // 2
        if n <= 0:
            return
        with self._lock:
            src = iq[: 2 * min(n, self.cap)]
            if n > self.cap:
                src = iq[-2 * self.cap:]
            for dst, count in self._dest_f32(n):
                part = src[: 2 * count]
                np.multiply(part, scale, out=dst, dtype=np.float32)
                np.subtract(dst, 1.0, out=dst)
                src = src[2 * count:]

    def read(self, start: int, n: int) -> Tuple[np.ndarray, int]:
        """Copy ``n`` samples starting at absolute index ``start``."""
        with self._lock:
            total = self._total
            if start < self.oldest:
                start = self.oldest
            n = min(int(n), total - start)
            if n <= 0:
                return np.empty(0, dtype=np.complex64), start
            i0 = (self._w - (total - start)) % self.cap
            if i0 + n <= self.cap:
                out = self.buf[i0:i0 + n].copy()
            else:
                k = self.cap - i0
                out = np.empty(n, dtype=np.complex64)
                out[:k] = self.buf[i0:]
                out[k:] = self.buf[: n - k]
            return out, start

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

    def read(self, buffer: np.ndarray) -> int:
        return self.dev.read(buffer)

    def describe(self) -> Dict[str, object]:
        return self.dev.describe()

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
        #: server-side audio post-processing
        self.denoise = False
        self.denoise_strength = 1.0
        self.denoiser = WienerDenoiser(AUDIO_FS)
        self.audio_ptr = 0
        self.last_seen = time.time()
        self.audio_fs = AUDIO_FS

    def update(self, **kwargs) -> None:
        # legacy aliases used by older frontends
        if "bw" in kwargs:
            kwargs.setdefault("demod_bw", kwargs["bw"])
        if "center_freq" in kwargs:
            kwargs.setdefault("view_center_freq", kwargs["center_freq"])
        if "mode" in kwargs:
            kwargs.setdefault("demod_mode", kwargs["mode"])
        if "denoise" in kwargs and bool(kwargs["denoise"]) != self.denoise:
            # stale noise statistics must not leak into the new state
            self.denoiser.reset()
        for key, value in kwargs.items():
            if key == "denoise":
                value = bool(value)
            elif key == "denoise_strength":
                value = float(np.clip(float(value), 0.0, 1.0))
            elif key == "fft_fps":
                value = float(np.clip(float(value), 1.0, 60.0))
            if hasattr(self, key):
                setattr(self, key, value)
        self.last_seen = time.time()


# ---------------------------------------------------------------------------
# worker
# ---------------------------------------------------------------------------


class SDRWorker:
    def __init__(self, config: Optional[Dict[str, object]] = None):
        self.config = dict(config or {})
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
        self._executor = ThreadPoolExecutor(
            max_workers=int(self.config.get("dsp_threads", 3)),
            thread_name_prefix="dsp",
        )
        self._hw_buf: Optional[np.ndarray] = None
        self.samples_seen = 0
        self.last_sample_time = 0.0

    # -- lifecycle --------------------------------------------------------
    async def start(self) -> bool:
        loop = asyncio.get_running_loop()
        try:
            self.source = await loop.run_in_executor(None, make_source, self.config)
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"
            print(f"SDRWorker: cannot open source: {self.error}")
            return False

        self.sample_rate = float(getattr(self.source, "sample_rate", self.sample_rate))
        self.center_freq = float(
            getattr(self.source, "center_freq", self.center_freq)
        )
        self.ring = RingBuffer(
            int(self.sample_rate * float(self.config.get("buffer_seconds", 1.5)))
        )
        self._hw_buf = np.zeros(
            self.source.mtu * 2,
            dtype=np.int16 if self.source.format == "CS16" else
            np.float32 if self.source.format == "CF32" else np.uint8,
        )

        self._stop.clear()
        self._hw_thread = threading.Thread(
            target=self._hw_loop, name="sdr-hw", daemon=True
        )
        self._hw_thread.start()
        self.error = None
        print(
            f"SDRWorker: {self.source.kind} source ready, "
            f"{self.sample_rate/1e6:.3f} MSps, {self.center_freq/1e6:.4f} MHz, "
            f"format {self.source.format}, mtu {self.source.mtu}"
        )
        return True

    async def stop(self) -> None:
        self._stop.set()
        thread, self._hw_thread = self._hw_thread, None
        if thread is not None:
            await asyncio.get_running_loop().run_in_executor(None, thread.join, 3.0)
            if thread.is_alive():
                # a driver call is wedged: do not touch the device handle from
                # here (close() would block on the same lock) - leaking it is
                # fine, the process is going away
                print("SDRWorker: hardware thread did not stop; leaving device open")
                self.source = None
        src, self.source = self.source, None
        if src is not None:
            try:
                src.close()
            except Exception:  # noqa: BLE001
                pass
        self._executor.shutdown(wait=False, cancel_futures=True)

    async def restart(self, config: Optional[Dict[str, object]] = None) -> bool:
        await self.stop()
        if config is not None:
            self.config = dict(config)
        self._executor = ThreadPoolExecutor(
            max_workers=int(self.config.get("dsp_threads", 3)),
            thread_name_prefix="dsp",
        )
        ok = await self.start()
        if ok:
            for client in self.clients.values():
                self._rebind_client(client)
        return ok

    # -- hardware thread --------------------------------------------------
    def _queue(self, fn, *args) -> None:
        with self._cmd_lock:
            self._cmds.append((fn, args))

    def _apply_commands(self) -> None:
        with self._cmd_lock:
            cmds, self._cmds = self._cmds, []
        for fn, args in cmds:
            try:
                fn(*args)
            except Exception as exc:  # noqa: BLE001
                self.error = f"{type(exc).__name__}: {exc}"
                print(f"SDRWorker: hardware command failed: {self.error}")

    def _hw_loop(self) -> None:
        assert self.source is not None and self._hw_buf is not None
        fmt = self.source.format
        src = self.source
        hw_buf = self._hw_buf
        scale = 1.0 / 32768.0

        while not self._stop.is_set():
            self._apply_commands()
            if self._stop.is_set():
                break
            try:
                n = src.read(hw_buf)
            except Exception as exc:  # noqa: BLE001
                self.error = f"read failed: {type(exc).__name__}: {exc}"
                print(f"SDRWorker: {self.error}")
                time.sleep(0.2)
                continue
            if n <= 0:
                continue
            view = hw_buf[: 2 * n]
            if fmt == "CS16":
                self.ring.write_cs16(view, scale)
            elif fmt == "CF32":
                self.ring.write_cf32(view)
            else:  # CU8 (rtl_tcp)
                self.ring.write_cu8(view)
            self.samples_seen += n
            self.last_sample_time = time.time()

    # -- clients ----------------------------------------------------------
    def _rebind_client(self, client: Client) -> None:
        client.demod = Demodulator(self.sample_rate)
        client.spectrum = SpectrumAnalyzer(self.sample_rate)
        client.denoiser.reset()
        client.audio_ptr = self.ring.total

    def update_client(self, session_id: str, **kwargs) -> Client:
        client = self.clients.get(session_id)
        if client is None:
            client = Client(session_id, self.sample_rate, self.center_freq)
            client.denoise = bool(self.config.get("denoise", False))
            client.denoise_strength = float(
                self.config.get("denoise_strength", 1.0)
            )
            client.fft_fps = float(self.config.get("fft_fps", 20.0))
            client.audio_ptr = self.ring.total
            self.clients[session_id] = client
        client.update(**kwargs)
        self._apply_hardware(**kwargs)
        return client

    def set_hardware(self, **kwargs) -> None:
        """Apply hardware settings without creating a session."""
        self._apply_hardware(**kwargs)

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
        if "gain_mode" in kwargs:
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

    def _hw_set_sample_rate(self, rate: float) -> None:
        assert self.source is not None
        self.source.set_sample_rate(rate)
        self.sample_rate = float(rate)
        self.ring = RingBuffer(
            int(self.sample_rate * float(self.config.get("buffer_seconds", 1.5)))
        )
        self._hw_buf = np.zeros(
            self.source.mtu * 2,
            dtype=np.int16 if self.source.format == "CS16" else
            np.float32 if self.source.format == "CF32" else np.uint8,
        )
        for client in self.clients.values():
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
            "streaming": streaming,
            "samples_seen": self.samples_seen,
            "error": self.error,
        }

    # -- DSP entry points (called from the event loop) --------------------
    async def get_fft(self, session_id: str) -> Optional[Dict[str, object]]:
        client = self.clients.get(session_id)
        if client is None or not client.fft_enabled:
            return None
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._compute_fft, client)

    def _compute_fft(self, client: Client) -> Optional[Dict[str, object]]:
        width = int(max(64, min(client.canvas_width, 8192)))
        zoom = max(1.0, float(client.zoom))
        n_in = SpectrumAnalyzer.input_size(width, zoom, MAX_FFT_INPUT)
        segment, _ = self.ring.latest(n_in)
        if segment.size < 16:
            return None
        f_offset = float(client.view_center_freq) - self.center_freq
        try:
            with client.fft_lock:
                db, span = client.spectrum.compute(
                    segment, width, zoom, f_offset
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
        if client is None:
            return None
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(self._executor, self._compute_audio, client)

    def _compute_audio(
        self, client: Client
    ) -> Optional[Tuple[np.ndarray, float, int]]:
        n_in = max(1024, int(self.sample_rate * AUDIO_BLOCK_SECONDS))
        lag_limit = int(self.sample_rate * MAX_AUDIO_LAG_SECONDS)

        if self.ring.total - client.audio_ptr > lag_limit:
            # client fell behind (or just tuned): jump to the live edge
            client.audio_ptr = self.ring.total - int(self.sample_rate * 0.05)

        segment, start = self.ring.read(client.audio_ptr, n_in)
        if segment.size < n_in // 2:
            return None

        try:
            with client.lock:
                rebuilt = client.demod.configure(
                    client.demod_mode,
                    float(client.demod_bw),
                    float(client.demod_freq) - self.center_freq,
                    fs=self.sample_rate,
                )
                if rebuilt:
                    client.denoiser.reset()
                audio = client.demod.process(segment)
                if client.denoise and client.demod.mode != "RAW":
                    audio = client.denoiser.process(
                        audio, strength=client.denoise_strength
                    )
                client.audio_fs = client.demod.audio_fs
                agc = float(getattr(client.demod.audio_agc, "gain", 1.0) or 1.0)
                stereo = bool(client.demod.stereo)
        except Exception as exc:  # noqa: BLE001
            print(f"demod error: {type(exc).__name__}: {exc}")
            traceback.print_exc()
            return None

        client.audio_ptr = start + segment.size
        client.stereo = stereo
        return audio, agc, client.audio_fs

    # -- control ----------------------------------------------------------
    def tune(self, session_id: str, freq: float) -> None:
        client = self.clients.get(session_id)
        if client is not None:
            client.demod_freq = float(freq)
            client.update(demod_freq=float(freq))

    def drop_idle_clients(self, max_age: float = 900.0) -> int:
        """Forget sessions that have not talked to the server for a while."""
        cutoff = time.time() - max_age
        stale = [sid for sid, c in self.clients.items() if c.last_seen < cutoff]
        for sid in stale:
            del self.clients[sid]
        return len(stale)
