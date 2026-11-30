"""browSDR web app: FastAPI endpoints for spectrum + audio.

Wire format for the spectrum stream is unchanged (gzip + SLIP + delta encoded
int16 dB*10) but the encoding itself is now vectorised.
"""

import asyncio
import re
import json
import os
import struct
import time
import uuid
import zlib

import numpy as np
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import dsp
from sdr_worker import SDRWorker, list_devices

app = FastAPI(title="browSDR")
sdr_worker: SDRWorker | None = None


class QuietShutdown:
    """Swallow the cancellation uvicorn applies to open streams at shutdown.

    The spectrum/MP3 responses never end on their own, so uvicorn cancels them
    after --timeout-graceful-shutdown.  The cancellation surfaces inside
    starlette.responses (while sending) and would be logged as
    "Exception in ASGI application"; here it ends the request silently.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        try:
            await self.app(scope, receive, send)
        except asyncio.CancelledError:
            return


app.add_middleware(QuietShutdown)

app.mount("/static", StaticFiles(directory="static"), name="static")

#: target waterfall/panadapter frame rate
FFT_FPS = 20.0


def load_config() -> dict:
    if os.path.exists("config.json"):
        try:
            with open("config.json", "r", encoding="utf-8") as fh:
                print("Loaded config.json")
                return json.load(fh)
        except Exception as exc:  # noqa: BLE001
            print(f"Error loading config.json: {exc}")
    print("config.json not found, using defaults")
    return {}


def save_config(updates: dict) -> None:
    """Persist the given keys in config.json (the file is read at startup)."""
    if not updates:
        return
    config = load_config()
    changed = {k: v for k, v in updates.items() if config.get(k) != v}
    if not changed:
        return
    config.update(changed)
    tmp = "config.json.tmp"
    try:
        mode = os.stat("config.json").st_mode if os.path.exists("config.json") else 0o644
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(config, fh, indent=4)
            fh.write("\n")
        os.chmod(tmp, mode)
        os.replace(tmp, "config.json")
    except Exception as exc:  # noqa: BLE001
        print(f"cannot write config.json: {exc}")


@app.on_event("startup")
async def startup_event() -> None:
    global sdr_worker
    sdr_worker = SDRWorker(config=load_config())
    ok = await sdr_worker.start()
    if not ok:
        print("SDRWorker started without a device: waiting for it to be plugged in")
    # hot plug: reopen the device whenever it (re)appears
    sdr_worker.start_supervisor()


@app.on_event("shutdown")
async def shutdown_event() -> None:
    if sdr_worker is not None:
        await sdr_worker.shutdown()


# ---------------------------------------------------------------------------
# pages / session
# ---------------------------------------------------------------------------


_index_cache: dict = {"stamp": None, "html": ""}


def _static_stamp() -> int:
    """Newest modification time (ms) of anything under static/."""
    newest = 0
    for name in os.listdir("static"):
        try:
            newest = max(newest, int(os.stat(os.path.join("static", name)).st_mtime * 1000))
        except OSError:
            pass
    return newest


@app.get("/")
async def get_index() -> Response:
    """index.html, cached; ``?v=...`` on assets follows the files' mtime so a
    changed script or stylesheet is never served stale (no manual version bump)."""
    stamp = _static_stamp()
    if _index_cache["stamp"] != stamp:
        with open("static/index.html", "r", encoding="utf-8") as fh:
            html = fh.read()
        _index_cache["html"] = re.sub(r"\?v=[\w.-]+", f"?v={stamp}", html)
        _index_cache["stamp"] = stamp
    return Response(content=_index_cache["html"], media_type="text/html",
                    headers={"Cache-Control": "no-cache"})


@app.get("/register")
async def register() -> dict:
    session_id = str(uuid.uuid4())
    if sdr_worker is None:
        return {"session_id": session_id, "center_freq": 100e6,
                "sample_rate": 2.048e6, "status": {}}
    client = sdr_worker.update_client(session_id)
    client.audio_ptr = sdr_worker.ring.total
    return {
        "session_id": session_id,
        "center_freq": sdr_worker.center_freq,
        "sample_rate": sdr_worker.sample_rate,
        "demod_freq": client.demod_freq,
        "status": sdr_worker.status(),
    }


@app.post("/control/{session_id}")
async def control(session_id: str, request: Request):
    if sdr_worker is None:
        return {"status": "error", "detail": "worker not ready"}
    try:
        data = await request.json()
    except ValueError:
        return JSONResponse({"status": "error", "detail": "invalid JSON"}, 400)
    if not isinstance(data, dict):
        return JSONResponse({"status": "error", "detail": "expected an object"}, 400)
    # "center_freq" retunes the *hardware*, the frontend sends view_center_freq
    # for the display and demod_freq for the channel.
    try:
        sdr_worker.update_client(session_id, **data)
    except (TypeError, ValueError) as exc:
        return JSONResponse({"status": "error", "detail": str(exc)}, 400)
    return {"status": "ok"}


# ---------------------------------------------------------------------------
# status / hardware control
# ---------------------------------------------------------------------------


@app.get("/api/status")
async def api_status() -> dict:
    if sdr_worker is None:
        return {"source": None, "error": "worker not ready"}
    sdr_worker.drop_idle_clients()
    return sdr_worker.status()


@app.get("/api/devices")
async def api_devices() -> dict:
    return {"devices": list_devices()}


@app.get("/api/session/{session_id}")
async def api_session(session_id: str) -> JSONResponse:
    if sdr_worker is None:
        return JSONResponse({"detail": "worker not ready"}, 503)
    client = sdr_worker.clients.get(session_id)
    if client is None:
        return JSONResponse({"detail": "unknown session"}, 404)
    demod = client.demod
    return JSONResponse({
        "mode": demod.mode,
        "bw": demod.bw,
        "demod_freq": client.demod_freq,
        "offset": client.demod_freq - sdr_worker.center_freq,
        "channel_rate": demod.ch_rate,
        "audio_fs": demod.audio_fs,
        "fft_fps": float(getattr(client, "fft_fps", FFT_FPS)),
        "denoise": bool(getattr(client, "denoise", False)),
        "denoise_strength": float(getattr(client, "denoise_strength", 1.0)),
        "stereo": bool(getattr(demod, "stereo", False)),
        "pilot": float(getattr(demod, "_pilot_amp", 0.0)),
        "agc": float(getattr(demod.audio_agc, "gain", 1.0) or 1.0)
        if getattr(demod, "audio_agc", None) else 1.0,
        "audio_ptr_lag": sdr_worker.ring.total - client.audio_ptr,
    })


@app.get("/api/config")
async def api_config() -> dict:
    return {"config": load_config()}


@app.post("/api/settings")
async def api_settings(request: Request) -> JSONResponse:
    """Apply hardware settings (gain, antenna, bandwidth, sample rate, ...)."""
    if sdr_worker is None:
        return JSONResponse({"status": "error", "detail": "worker not ready"}, 503)
    data = await request.json()

    restart_keys = ("source", "soapy_device", "soapy_settings", "stream_format",
                    "rtl_tcp_host", "rtl_tcp_port")
    if any(k in data for k in restart_keys):
        config = dict(sdr_worker.config)
        config.update({k: v for k, v in data.items() if k in restart_keys})
        config.update({k: v for k, v in data.items()
                       if k in ("sample_rate", "center_freq", "gain", "auto_gain",
                                "antenna", "bandwidth", "frequency_correction")})
        ok = await sdr_worker.restart(config)
        return JSONResponse(
            {"status": "ok" if ok else "error", "status_detail": sdr_worker.status()},
            200 if ok else 500,
        )

    if "sample_rate" in data and data["sample_rate"]:
        payload = {k: v for k, v in data.items()
                   if k in ("center_freq", "gain", "auto_gain", "antenna",
                            "bandwidth", "frequency_correction")}
        payload["sample_rate"] = float(data["sample_rate"])
        sdr_worker.set_hardware(**payload)
        # poll briefly so the reply reflects the new rate (a driver may need to
        # tear down and recreate the stream, which can take a moment)
        for _ in range(60):
            await asyncio.sleep(0.05)
            if abs(sdr_worker.sample_rate - float(data["sample_rate"])) < 1:
                break
    else:
        sdr_worker.set_hardware(**data)
        await asyncio.sleep(0.15)
    if "frequency_correction" in data and data["frequency_correction"] is not None:
        ppm = float(data["frequency_correction"])
        save_config({"frequency_correction": int(ppm) if ppm.is_integer() else ppm})
    return JSONResponse({"status": "ok", "status_detail": sdr_worker.status()})


# ---------------------------------------------------------------------------
# spectrum streams
# ---------------------------------------------------------------------------


def _frame(payload: bytes) -> bytes:
    return dsp.slip_frame(payload)


async def _stream_guard(source):
    """End a streaming response quietly when the server shuts down.

    uvicorn cancels stream tasks after ``--timeout-graceful-shutdown``; without
    this the cancellation surfaces through the ASGI stack as an
    "Exception in ASGI application" traceback in the journal.
    """
    try:
        async for chunk in source:
            yield chunk
    except asyncio.CancelledError:
        return


async def fft_bin_stream(session_id: str):
    """gzip + SLIP framed binary spectrum stream."""
    compressor = zlib.compressobj(level=1, wbits=31)  # gzip container
    yield compressor.compress(b"")
    yield compressor.flush(zlib.Z_SYNC_FLUSH)

    last_total = -1
    while True:
        started = time.monotonic()
        if sdr_worker is None:
            await asyncio.sleep(0.1)
            continue

        client = sdr_worker.clients.get(session_id)
        fps = float(getattr(client, "fft_fps", FFT_FPS)) if client else FFT_FPS
        period = 1.0 / max(1.0, min(60.0, fps))

        res = await sdr_worker.get_fft(session_id)
        if res and res.get("data") and sdr_worker.ring.total != last_total:
            last_total = sdr_worker.ring.total
            header = struct.pack(
                "<dddff",
                float(res["hw_center"]),
                float(res["center_freq"]),
                float(res["sample_rate"]),
                float(res["zoom"]),
                float(res["actual_span"]),
            )
            framed = _frame(header + res["data"])
            chunk = compressor.compress(framed)
            if chunk:
                yield chunk
            flush = compressor.flush(zlib.Z_SYNC_FLUSH)
            if flush:
                yield flush

        elapsed = time.monotonic() - started
        await asyncio.sleep(max(0.0, period - elapsed))


@app.get("/stream/fft_bin/{session_id}")
async def get_fft_bin_stream(session_id: str) -> StreamingResponse:
    return StreamingResponse(
        _stream_guard(fft_bin_stream(session_id)),
        media_type="application/octet-stream",
        headers={"Content-Encoding": "gzip", "Cache-Control": "no-store"},
    )


async def fft_stream(session_id: str):
    """Legacy SSE spectrum stream (base64 payload)."""
    import base64

    while True:
        started = time.monotonic()
        if sdr_worker is None:
            await asyncio.sleep(0.1)
            continue
        client = sdr_worker.clients.get(session_id)
        fps = float(getattr(client, "fft_fps", FFT_FPS)) if client else FFT_FPS
        period = 1.0 / max(1.0, min(60.0, fps))
        res = await sdr_worker.get_fft(session_id)
        if res:
            payload = {
                "data": base64.b64encode(res["data"]).decode("utf-8"),
                "center_freq": res["center_freq"],
                "hw_center": res["hw_center"],
                "sample_rate": res["sample_rate"],
                "zoom": res["zoom"],
                "actual_span": res["actual_span"],
                "width": res.get("width", 1024),
            }
            yield f"data: {json.dumps(payload)}\n\n"
        elapsed = time.monotonic() - started
        await asyncio.sleep(max(0.0, period - elapsed))


@app.get("/stream/fft/{session_id}")
async def get_fft_stream(session_id: str) -> StreamingResponse:
    return StreamingResponse(
        _stream_guard(fft_stream(session_id)), media_type="text/event-stream"
    )


async def audio_status_stream(session_id: str):
    while True:
        await asyncio.sleep(1.0)
        yield 'data: {"ping":true}\n\n'


@app.get("/stream/audio/{session_id}")
async def get_audio_stream(session_id: str) -> StreamingResponse:
    return StreamingResponse(
        _stream_guard(audio_status_stream(session_id)),
        media_type="text/event-stream",
    )


# ---------------------------------------------------------------------------
# audio
# ---------------------------------------------------------------------------


class _ByteStream:
    """Minimal write-only file object for libsndfile (no seeking needed)."""

    __slots__ = ("buf",)

    def __init__(self) -> None:
        self.buf = bytearray()

    def write(self, data) -> int:
        self.buf.extend(data)
        return len(data)

    def flush(self) -> None:
        pass

    def tell(self) -> int:
        return len(self.buf)

    def seek(self, offset: int, whence: int = 0) -> int:
        return 0


@app.get("/audio/{session_id}.mp3")
async def audio_mp3_view(session_id: str) -> StreamingResponse:
    return StreamingResponse(
        _stream_guard(mp3_generator(session_id)),
        media_type="audio/mpeg",
        headers={"Cache-Control": "no-store"},
    )


async def mp3_generator(session_id: str):
    import soundfile as sf

    stream = _ByteStream()
    sf_file = None
    channels = 2  # fixed for the lifetime of the stream (MP3 is not mid-stream
    # reconfigurable); mono blocks are simply duplicated

    try:
        while True:
            if sdr_worker is None:
                await asyncio.sleep(0.1)
                continue

            res = await sdr_worker.demodulate_audio(session_id)
            if not res:
                # unknown session: do not spin; known session: wait for samples
                known = session_id in sdr_worker.clients
                await asyncio.sleep(0.005 if known else 0.25)
                continue

            samples, _agc, audio_fs = res
            samples = np.asarray(samples, dtype=np.float32)
            np.clip(samples, -1.0, 1.0, out=samples)
            if samples.ndim == 1:
                samples = np.repeat(samples[:, None], channels, axis=1)
            elif samples.shape[1] != channels:
                if samples.shape[1] > channels:
                    samples = samples[:, :channels]
                else:
                    samples = np.repeat(samples[:, :1], channels, axis=1)

            if sf_file is None:
                sf_file = sf.SoundFile(
                    stream,
                    mode="w",
                    samplerate=int(audio_fs),
                    channels=channels,
                    format="MP3",
                )

            sf_file.write(samples)
            if stream.buf:
                out = bytes(stream.buf)
                stream.buf.clear()
                yield out
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"MP3 stream error: {type(exc).__name__}: {exc}")
    finally:
        if sf_file is not None:
            try:
                sf_file.close()
            except Exception:  # noqa: BLE001
                pass


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8073)
