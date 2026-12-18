"""browSDR web app: FastAPI endpoints for spectrum + audio.

Wire format for the spectrum stream is unchanged (gzip + SLIP + delta encoded
int16 dB*10) but the encoding itself is now vectorised.
"""

import asyncio
import re
import json
import os
import platform
import struct
import threading
import time
import uuid
import zlib

import numpy as np
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

import dsp
import opus_webm
from decoders.common import dsp_backend_summary, filter_design_summary
from sdr_worker import SDRWorker, WorkerManager, list_devices

app = FastAPI(title="browSDR")
manager: WorkerManager | None = None
sdr_worker: SDRWorker | None = None  # default worker (compat)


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


class TrafficCounter:
    """Count response body bytes per stream so the UI can show send rate."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        kind = _traffic_kind(scope.get("path", ""))

        async def counting_send(message):
            if message.get("type") == "http.response.body":
                _traffic_add(kind, len(message.get("body", b"")))
            await send(message)

        await self.app(scope, receive, counting_send)


app.add_middleware(QuietShutdown)
app.add_middleware(TrafficCounter)

app.mount("/static", StaticFiles(directory="static"), name="static")

#: target waterfall/panadapter frame rate
FFT_FPS = 20.0

_TRAFFIC_KINDS = ("audio", "fft", "decoder", "events", "other")
_TRAFFIC_TOTALS = {kind: 0 for kind in _TRAFFIC_KINDS}
_TRAFFIC_PREV = {
    "mono": None,
    "totals": {kind: 0 for kind in _TRAFFIC_KINDS},
    "rates": {kind: 0.0 for kind in _TRAFFIC_KINDS},
}


def _traffic_kind(path: str) -> str:
    if path.startswith("/audio/"):
        return "audio"
    if path.startswith("/stream/fft"):
        return "fft"
    if path.startswith("/stream/decoder"):
        return "decoder"
    if path.startswith("/stream/events"):
        return "events"
    return "other"


def _traffic_add(kind: str, n: int) -> None:
    if n > 0:
        _TRAFFIC_TOTALS[kind] += n


def _traffic_snapshot() -> dict:
    now = time.monotonic()
    prev = _TRAFFIC_PREV
    totals = dict(_TRAFFIC_TOTALS)
    if prev["mono"] is None:
        prev["mono"] = now
        prev["totals"] = totals
    else:
        dt = now - prev["mono"]
        if dt >= 0.2:
            prev["rates"] = {
                kind: max(0.0, (totals[kind] - prev["totals"].get(kind, 0)) / dt)
                for kind in _TRAFFIC_KINDS
            }
            prev["mono"] = now
            prev["totals"] = totals
    rates = {kind: round(prev["rates"][kind], 1) for kind in _TRAFFIC_KINDS}
    total = round(sum(rates.values()), 1)
    return {
        "bytes_per_second": total,
        "kbit_per_second": round(total * 8.0 / 1000.0, 1),
        **{f"{kind}_bytes_per_second": rates[kind] for kind in _TRAFFIC_KINDS},
        "total_bytes": sum(totals.values()),
    }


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


def _write_config(config: dict) -> None:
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


def save_config(updates: dict, device_id: str | None = None) -> None:
    """Persist the given keys in config.json (the file is read at startup)."""
    if not updates:
        return
    config = load_config()
    devices = config.get("devices")
    if device_id and isinstance(devices, list):
        for entry in devices:
            if isinstance(entry, dict) and str(entry.get("id") or "") == device_id:
                changed = {k: v for k, v in updates.items() if entry.get(k) != v}
                if not changed:
                    return
                entry.update(changed)
                _write_config(config)
                return
    changed = {k: v for k, v in updates.items() if config.get(k) != v}
    if not changed:
        return
    config.update(changed)
    _write_config(config)


def _backend_ready() -> bool:
    return manager is not None or sdr_worker is not None


def _resolve_worker(device_id: str | None = None,
                    session_id: str | None = None) -> SDRWorker | None:
    if manager is None:
        return sdr_worker
    if device_id:
        return manager.workers.get(device_id) or manager.get_worker(None)
    if session_id:
        return manager.worker_for(session_id) or manager.get_worker(None)
    return manager.get_worker(None)


def _resolve_session(session_id: str) -> tuple[SDRWorker | None, object | None]:
    """Return ``(worker, client)`` only when ``session_id`` currently exists."""
    if manager is not None:
        w = manager.worker_for(session_id)
        return (w, w.clients.get(session_id)) if w is not None else (None, None)
    if sdr_worker is not None:
        c = sdr_worker.clients.get(session_id)
        return (sdr_worker, c) if c is not None else (None, None)
    return None, None


_PROCESS_START = time.monotonic()
_SYS_LOCK = threading.Lock()
_SYS_PREV = {
    "mono": None,
    "cpu": None,
    "proc_cpu": None,
    "samples": None,
    "audio_samples": None,
    "cpu_pct": 0.0,
    "app_cpu_pct": 0.0,
    "sps": 0.0,
    "mbps": 0.0,
    "audio_sps": 0.0,
}


def _read_cpu_ticks():
    try:
        with open("/proc/stat", "r", encoding="ascii") as fh:
            fields = fh.readline().split()[1:]
        values = [int(v) for v in fields]
        idle = values[3] + (values[4] if len(values) > 4 else 0)
        return sum(values), sum(values) - idle
    except (OSError, ValueError, IndexError):
        return None


def _read_meminfo():
    try:
        info = {}
        with open("/proc/meminfo", "r", encoding="ascii") as fh:
            for line in fh:
                key, _, rest = line.partition(":")
                info[key] = int(rest.split()[0]) * 1024
        total = info.get("MemTotal", 0)
        available = info.get(
            "MemAvailable",
            info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0),
        )
        swap_total = info.get("SwapTotal", 0)
        swap_free = info.get("SwapFree", 0)
        used = max(0, total - available)
        return {
            "total": total,
            "available": available,
            "used": used,
            "percent": round(100.0 * used / total, 1) if total else 0.0,
            "swap_total": swap_total,
            "swap_used": max(0, swap_total - swap_free),
        }
    except (OSError, ValueError):
        try:
            page = os.sysconf("SC_PAGE_SIZE")
            total = page * os.sysconf("SC_PHYS_PAGES")
            available = page * os.sysconf("SC_AVPHYS_PAGES")
        except (OSError, ValueError, AttributeError):
            return {"total": 0, "available": 0, "used": 0, "percent": 0.0,
                    "swap_total": 0, "swap_used": 0}
        used = max(0, total - available)
        return {"total": total, "available": available, "used": used,
                "percent": round(100.0 * used / total, 1) if total else 0.0,
                "swap_total": 0, "swap_used": 0}


def _read_os_pretty() -> str:
    try:
        with open("/etc/os-release", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"\'')
    except OSError:
        pass
    return platform.platform()


def _read_uptime() -> float | None:
    try:
        with open("/proc/uptime", "r", encoding="ascii") as fh:
            return float(fh.read().split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _read_process_rss() -> int:
    try:
        with open("/proc/self/statm", "r", encoding="ascii") as fh:
            pages = int(fh.read().split()[1])
        return pages * os.sysconf("SC_PAGE_SIZE")
    except (OSError, ValueError, IndexError, AttributeError):
        return 0


def _system_payload(workers: list[SDRWorker], session_id: str | None = None) -> dict:
    now = time.monotonic()
    total_samples = sum(int(getattr(w, "samples_seen", 0) or 0) for w in workers)
    total_audio_samples = sum(int(getattr(w, "audio_samples_seen", 0) or 0) for w in workers)
    proc_cpu = os.times()
    current_proc_cpu = proc_cpu.user + proc_cpu.system
    cpu_ticks = _read_cpu_ticks()
    cpu_pct = 0.0
    app_cpu_pct = 0.0
    sps = 0.0
    mbps = 0.0
    audio_sps = 0.0

    with _SYS_LOCK:
        prev = _SYS_PREV
        dt = now - prev["mono"] if prev["mono"] is not None else 0.0
        if dt >= 0.15:
            if cpu_ticks is not None and prev["cpu"] is not None:
                d_total = cpu_ticks[0] - prev["cpu"][0]
                d_busy = cpu_ticks[1] - prev["cpu"][1]
                if d_total > 0:
                    cpu_pct = 100.0 * d_busy / d_total
                    prev["cpu_pct"] = cpu_pct
            if prev["proc_cpu"] is not None and dt > 0:
                app_cpu_pct = max(0.0, 100.0 * (current_proc_cpu - prev["proc_cpu"]) / dt)
                prev["app_cpu_pct"] = app_cpu_pct
            if prev["samples"] is not None and dt > 0:
                d_samples = total_samples - prev["samples"]
                if d_samples >= 0:
                    sps = d_samples / dt
                    mbps = sps * 8.0 / 1e6
                    prev["sps"] = sps
                    prev["mbps"] = mbps
            if prev["audio_samples"] is not None and dt > 0:
                d_audio = total_audio_samples - prev["audio_samples"]
                if d_audio >= 0:
                    audio_sps = d_audio / dt
                    prev["audio_sps"] = audio_sps
        else:
            cpu_pct = prev["cpu_pct"]
            app_cpu_pct = prev["app_cpu_pct"]
            sps = prev["sps"]
            mbps = prev["mbps"]
            audio_sps = prev["audio_sps"]

        prev["mono"] = now
        prev["cpu"] = cpu_ticks
        prev["proc_cpu"] = current_proc_cpu
        prev["samples"] = total_samples
        prev["audio_samples"] = total_audio_samples

    filter_chain = ()
    if session_id:
        for w in workers:
            client = (getattr(w, "clients", None) or {}).get(session_id)
            if client is not None and not getattr(client, "closed", False):
                demod = getattr(client, "demod", None)
                filter_chain = getattr(demod, "filter_chain", None) or ()
                break
    filter_value = (
        filter_design_summary([filter_chain]) if filter_chain else "idle"
    )
    worker_rows = []
    clients = 0
    for w in workers:
        client_map = getattr(w, "clients", {}) or {}
        n = len(client_map)
        clients += n
        worker_rows.append({
            "id": w.device_id,
            "name": w.name or w.device_id,
            "clients": n,
            "state": w.state,
            "sample_rate": w.sample_rate,
            "center_freq": w.center_freq,
        })

    try:
        load = list(os.getloadavg())
    except (AttributeError, OSError):
        load = [0.0, 0.0, 0.0]
    threads = threading.active_count()
    try:
        threads = len(os.listdir(f"/proc/{os.getpid()}/task"))
    except OSError:
        pass

    return {
        "os": {
            "name": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "pretty": _read_os_pretty(),
            "uptime_s": _read_uptime(),
        },
        "cpu": {
            "percent": round(cpu_pct, 1),
            "cores": os.cpu_count() or 1,
            "load": [round(v, 2) for v in load],
        },
        "memory": _read_meminfo(),
        "clients": clients,
        "worker_count": len(workers),
        "workers": worker_rows,
        "throughput": {
            "samples_per_second": round(sps, 1),
            "bytes_per_second": round(sps * 8.0, 1),
            "mb_per_second": round(mbps, 2),
            "total_samples": total_samples,
        },
        "audio": {
            "samples_per_second": round(audio_sps, 1),
            "total_samples": total_audio_samples,
        },
        "network": _traffic_snapshot(),
        "process": {
            "pid": os.getpid(),
            "uptime_s": round(time.monotonic() - _PROCESS_START, 1),
            "threads": threads,
            "cpu_percent": round(app_cpu_pct, 1),
            "rss": _read_process_rss(),
        },
        "dsp": {
            "filter": filter_value,
            "backend": dsp_backend_summary(),
        },
    }


def _status_payload(worker: SDRWorker) -> dict:
    st = worker.status()
    st["audio_codecs"] = ["opus", "mp3"] if opus_webm.available() else ["mp3"]
    st["devices"] = manager.summaries() if manager is not None else [
        {
            "id": worker.device_id,
            "name": worker.name or worker.device_id,
            "source": st.get("source"),
            "state": st.get("state"),
            "connected": st.get("connected"),
            "streaming": st.get("streaming"),
            "center_freq": st.get("center_freq"),
            "sample_rate": st.get("sample_rate"),
            "clients": st.get("clients"),
            "error": st.get("error"),
        }
    ]
    return st


@app.on_event("startup")
async def startup_event() -> None:
    global manager, sdr_worker
    manager = WorkerManager(config=load_config())
    await manager.start_all()
    sdr_worker = manager.get_worker()


@app.on_event("shutdown")
async def shutdown_event() -> None:
    if manager is not None:
        await manager.shutdown_all()
    elif sdr_worker is not None:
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
async def register(device_id: str | None = None) -> dict:
    session_id = str(uuid.uuid4())
    if manager is None and sdr_worker is None:
        return {"session_id": session_id, "device_id": "default", "center_freq": 100e6,
                "sample_rate": 2.048e6, "status": {}, "devices": []}
    if manager is not None:
        worker, client = manager.register(session_id, device_id=device_id)
    else:
        worker = sdr_worker
        assert worker is not None
        client = worker.update_client(session_id)
        client.audio_ptr = worker.ring.total
    st = _status_payload(worker)
    return {
        "session_id": session_id,
        "device_id": worker.device_id,
        "center_freq": worker.center_freq,
        "sample_rate": worker.sample_rate,
        "demod_freq": client.demod_freq,
        "status": st,
        "devices": st.get("devices", []),
    }


@app.post("/control/{session_id}")
async def control(session_id: str, request: Request):
    if not _backend_ready():
        return {"status": "error", "detail": "worker not ready"}
    worker, client = _resolve_session(session_id)
    if worker is None or client is None:
        return JSONResponse({"status": "error", "detail": "unknown session"}, 404)
    try:
        data = await request.json()
    except ValueError:
        return JSONResponse({"status": "error", "detail": "invalid JSON"}, 400)
    if not isinstance(data, dict):
        return JSONResponse({"status": "error", "detail": "expected an object"}, 400)
    if "device_id" in data and manager is not None:
        target_id = str(data.pop("device_id") or "")
        if target_id and target_id != worker.device_id:
            try:
                worker, _ = manager.switch_device(session_id, target_id)
            except KeyError as exc:
                return JSONResponse({"status": "error", "detail": str(exc)}, 404)
    # "center_freq" retunes the *hardware*, the frontend sends view_center_freq
    # for the display and demod_freq for the channel.
    try:
        if data:
            worker.update_client(session_id, **data)
        else:
            client.touch()
    except (TypeError, ValueError) as exc:
        return JSONResponse({"status": "error", "detail": str(exc)}, 400)
    return {"status": "ok", "device_id": worker.device_id}


@app.post("/unregister/{session_id}")
@app.delete("/api/session/{session_id}")
async def unregister(session_id: str) -> dict:
    return {"status": "ok", "dropped": _forget_client(session_id)}


@app.post("/api/session/{session_id}/ping")
async def api_ping_session(session_id: str) -> JSONResponse:
    if not _backend_ready():
        return JSONResponse({"status": "error", "detail": "worker not ready"}, 503)
    _worker, client = _resolve_session(session_id)
    if client is None:
        return JSONResponse({"status": "error", "detail": "unknown session"}, 404)
    client.touch()
    return JSONResponse({"status": "ok"})


@app.post("/api/session/{session_id}/device")
async def api_switch_device(session_id: str, request: Request) -> JSONResponse:
    if manager is None:
        return JSONResponse({"status": "error", "detail": "worker not ready"}, 503)
    if manager.worker_for(session_id) is None:
        return JSONResponse({"status": "error", "detail": "unknown session"}, 404)
    try:
        data = await request.json()
    except ValueError:
        return JSONResponse({"status": "error", "detail": "invalid JSON"}, 400)
    device_id = str((data or {}).get("device_id") or "")
    if not device_id:
        return JSONResponse({"status": "error", "detail": "device_id required"}, 400)
    try:
        worker, client = manager.switch_device(session_id, device_id)
    except KeyError as exc:
        return JSONResponse({"status": "error", "detail": str(exc)}, 404)
    return JSONResponse({
        "status": "ok",
        "device_id": worker.device_id,
        "center_freq": worker.center_freq,
        "sample_rate": worker.sample_rate,
        "demod_freq": client.demod_freq,
        "status_detail": _status_payload(worker),
    })


# ---------------------------------------------------------------------------
# status / hardware control
# ---------------------------------------------------------------------------


@app.get("/api/status")
async def api_status(device_id: str | None = None,
                     session_id: str | None = None) -> dict:
    if manager is not None:
        manager.drop_idle_clients()
    elif sdr_worker is not None:
        sdr_worker.drop_idle_clients()
    worker = _resolve_worker(device_id=device_id, session_id=session_id)
    if worker is None:
        return {"source": None, "error": "worker not ready", "devices": []}
    return _status_payload(worker)


@app.get("/api/system")
async def api_system(session_id: str | None = None) -> dict:
    if manager is not None:
        workers = list(manager.workers.values())
    elif sdr_worker is not None:
        workers = [sdr_worker]
    else:
        workers = []
    return _system_payload(workers, session_id=session_id)


@app.get("/api/devices")
async def api_devices() -> dict:
    return {
        "devices": list_devices(),
        "workers": manager.summaries() if manager is not None else [],
    }


@app.post("/api/devices/add")
async def api_add_device(request: Request) -> JSONResponse:
    if manager is None:
        return JSONResponse({"status": "error", "detail": "worker not ready"}, 503)
    try:
        data = await request.json()
    except ValueError:
        return JSONResponse({"status": "error", "detail": "invalid JSON"}, 400)
    if not isinstance(data, dict):
        return JSONResponse({"status": "error", "detail": "expected an object"}, 400)
    persist = bool(data.pop("persist", False))
    worker = await manager.add_worker(data)
    if persist:
        cfg = load_config()
        if not isinstance(cfg.get("devices"), list):
            first = {k: v for k, v in cfg.items() if k not in ("devices", "default_device")}
            first["id"] = manager.default_id
            first["name"] = manager.get_worker(manager.default_id).name or manager.default_id
            cfg["devices"] = [first]
        entry = dict(data)
        entry["id"] = worker.device_id
        entry["name"] = worker.name
        cfg["devices"].append(entry)
        _write_config(cfg)
    return JSONResponse({
        "status": "ok",
        "device_id": worker.device_id,
        "workers": manager.summaries(),
    })


@app.delete("/api/devices/{device_id}")
async def api_remove_device(device_id: str) -> JSONResponse:
    if manager is None:
        return JSONResponse({"status": "error", "detail": "worker not ready"}, 503)
    try:
        await manager.remove_worker(device_id)
    except KeyError as exc:
        return JSONResponse({"status": "error", "detail": str(exc)}, 404)
    except ValueError as exc:
        return JSONResponse({"status": "error", "detail": str(exc)}, 400)
    return JSONResponse({"status": "ok", "workers": manager.summaries()})


def _session_payload(worker: SDRWorker, client) -> dict:
    demod = client.demod
    return {
        "device_id": worker.device_id,
        "mode": getattr(client, "demod_mode", demod.mode),
        "bw": float(getattr(client, "demod_bw", demod.bw)),
        "demod_freq": client.demod_freq,
        "offset": client.demod_freq - worker.center_freq,
        "channel_rate": demod.ch_rate,
        "audio_fs": getattr(demod, "out_fs", demod.audio_fs),
        "fft_fps": float(getattr(client, "fft_fps", FFT_FPS)),
        "denoise": bool(getattr(client, "denoise", False)),
        "denoise_strength": float(getattr(client, "denoise_strength", 1.0)),
        "squelch": bool(getattr(client, "squelch", False)),
        "squelch_db": float(getattr(client, "squelch_db", -70.0)),
        "squelch_open": bool(getattr(demod, "squelch_open", False)),
        "squelch_level": getattr(demod, "squelch_level_db", None),
        "stereo": bool(getattr(demod, "stereo", False)),
        "pilot": float(getattr(demod, "_pilot_amp", 0.0)),
        "agc": float(getattr(demod.audio_agc, "gain", 1.0) or 1.0)
        if getattr(demod, "audio_agc", None) else 1.0,
        "audio_ptr_lag": worker.ring.total - client.audio_ptr,
    }


@app.get("/api/session/{session_id}")
async def api_session(session_id: str) -> JSONResponse:
    if not _backend_ready():
        return JSONResponse({"detail": "worker not ready"}, 503)
    worker, client = _resolve_session(session_id)
    if worker is None or client is None:
        return JSONResponse({"detail": "unknown session"}, 404)
    return JSONResponse(_session_payload(worker, client))


@app.get("/api/config")
async def api_config() -> dict:
    return {"config": load_config()}


@app.post("/api/settings")
async def api_settings(request: Request) -> JSONResponse:
    """Apply hardware settings (gain, antenna, bandwidth, sample rate, ...)."""
    data = await request.json()
    device_id = data.pop("device_id", None) if isinstance(data, dict) else None
    session_id = data.pop("session_id", None) if isinstance(data, dict) else None
    worker = _resolve_worker(device_id=device_id, session_id=session_id)
    if worker is None:
        return JSONResponse({"status": "error", "detail": "worker not ready"}, 503)

    restart_keys = ("source", "soapy_device", "soapy_settings", "stream_format",
                    "rtl_tcp_host", "rtl_tcp_port")
    if any(k in data for k in restart_keys):
        config = dict(worker.config)
        config.update({k: v for k, v in data.items() if k in restart_keys})
        config.update({k: v for k, v in data.items()
                       if k in ("sample_rate", "center_freq", "gain", "auto_gain",
                                "antenna", "bandwidth", "frequency_correction")})
        ok = await worker.restart(config)
        return JSONResponse(
            {"status": "ok" if ok else "error", "status_detail": _status_payload(worker)},
            200 if ok else 500,
        )

    if "sample_rate" in data and data["sample_rate"]:
        payload = {k: v for k, v in data.items()
                   if k in ("center_freq", "gain", "auto_gain", "antenna",
                            "bandwidth", "frequency_correction")}
        payload["sample_rate"] = float(data["sample_rate"])
        worker.set_hardware(**payload)
        # poll briefly so the reply reflects the new rate (a driver may need to
        # tear down and recreate the stream, which can take a moment)
        for _ in range(60):
            await asyncio.sleep(0.05)
            if abs(worker.sample_rate - float(data["sample_rate"])) < 1:
                break
    else:
        worker.set_hardware(**data)
        await asyncio.sleep(0.15)
    hw_updates = {}
    if "sample_rate" in data and data["sample_rate"]:
        hw_updates["sample_rate"] = int(round(float(data["sample_rate"])))
    if "gain" in data and data["gain"] not in (None, "", -1):
        hw_updates["gain"] = float(data["gain"])
        hw_updates["auto_gain"] = bool(data.get("auto_gain", False))
    elif "auto_gain" in data and data["auto_gain"] is not None:
        hw_updates["auto_gain"] = bool(data["auto_gain"])
    if "antenna" in data and data["antenna"]:
        hw_updates["antenna"] = str(data["antenna"])
    if "bandwidth" in data and data["bandwidth"] is not None:
        hw_updates["bandwidth"] = int(round(float(data["bandwidth"] or 0)))
    if "frequency_correction" in data and data["frequency_correction"] is not None:
        ppm = float(data["frequency_correction"])
        hw_updates["frequency_correction"] = int(ppm) if ppm.is_integer() else ppm
    if hw_updates:
        save_config(hw_updates, device_id=worker.device_id)
    return JSONResponse({"status": "ok", "status_detail": _status_payload(worker)})


# ---------------------------------------------------------------------------
# spectrum streams
# ---------------------------------------------------------------------------


STREAM_KEEPALIVE_SEC = 5.0
SYSTEM_PUSH_SEC = 2.0
_session_streams: dict[str, set[object]] = {}


def _acquire_stream(session_id: str) -> object:
    token = object()
    _session_streams.setdefault(session_id, set()).add(token)
    return token


def _release_stream(session_id: str, token: object, *, drop_always: bool = False) -> None:
    tokens = _session_streams.get(session_id)
    if tokens is not None:
        tokens.discard(token)
        if not tokens:
            _session_streams.pop(session_id, None)
    if drop_always or not _session_streams.get(session_id):
        _forget_client(session_id)


class _SafeStreamingResponse(StreamingResponse):
    """Ensure ``body_iterator.aclose()`` runs even when ``stream_response`` exits on cancel/OSError."""

    async def stream_response(self, send) -> None:
        try:
            await super().stream_response(send)
        finally:
            aclose = getattr(self.body_iterator, "aclose", None)
            if aclose is not None:
                try:
                    await aclose()
                except BaseException:  # noqa: BLE001
                    pass


def _frame(payload: bytes) -> bytes:
    return dsp.slip_frame(payload)


async def _stream_guard(source, on_close=None):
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
    finally:
        aclose = getattr(source, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except BaseException:  # noqa: BLE001
                pass
        if on_close is not None:
            try:
                on_close()
            except Exception:  # noqa: BLE001
                pass


async def fft_bin_stream(session_id: str):
    """gzip + SLIP framed binary spectrum stream."""
    try:
        async for chunk in _fft_bin_stream_body(session_id):
            yield chunk
    finally:
        _forget_client(session_id)


async def _fft_bin_stream_body(session_id: str):
    compressor = zlib.compressobj(level=1, wbits=31)  # gzip container
    yield compressor.compress(b"")
    yield compressor.flush(zlib.Z_SYNC_FLUSH)

    last_total = -1
    last_dev = None
    last_emit = time.monotonic()
    while True:
        started = time.monotonic()
        if not _backend_ready():
            await asyncio.sleep(0.1)
            continue
        worker, client = _resolve_session(session_id)
        if worker is None or client is None:
            return
        if worker.device_id != last_dev:
            last_dev = worker.device_id
            last_total = -1

        fps = float(getattr(client, "fft_fps", FFT_FPS))
        period = 1.0 / max(1.0, min(60.0, fps))

        res = await worker.get_fft(session_id)
        if res and res.get("data") and worker.ring.total != last_total:
            last_total = worker.ring.total
            last_emit = time.monotonic()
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
        elif started - last_emit >= STREAM_KEEPALIVE_SEC:
            last_emit = started
            # Empty SLIP frame (ignored by PacketParser) probes dead sockets
            # even when FFT is disabled or the device is offline.
            chunk = compressor.compress(_frame(b""))
            flush = compressor.flush(zlib.Z_SYNC_FLUSH)
            pkt = chunk + flush
            if pkt:
                yield pkt

        elapsed = time.monotonic() - started
        await asyncio.sleep(max(0.0, period - elapsed))


@app.get("/stream/fft_bin/{session_id}")
async def get_fft_bin_stream(session_id: str) -> Response:
    if _backend_ready() and _resolve_session(session_id) == (None, None):
        return JSONResponse({"detail": "unknown session"}, 404)
    token = _acquire_stream(session_id)
    return _SafeStreamingResponse(
        _stream_guard(
            fft_bin_stream(session_id),
            on_close=lambda: _release_stream(session_id, token, drop_always=True),
        ),
        media_type="application/octet-stream",
        headers={
            "Content-Encoding": "gzip",
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


async def fft_stream(session_id: str):
    """Legacy SSE spectrum stream (base64 payload)."""
    try:
        async for chunk in _fft_stream_body(session_id):
            yield chunk
    finally:
        _forget_client(session_id)


async def _fft_stream_body(session_id: str):
    import base64

    last_emit = time.monotonic()
    while True:
        started = time.monotonic()
        if not _backend_ready():
            await asyncio.sleep(0.1)
            continue
        worker, client = _resolve_session(session_id)
        if worker is None or client is None:
            return
        fps = float(getattr(client, "fft_fps", FFT_FPS))
        period = 1.0 / max(1.0, min(60.0, fps))
        res = await worker.get_fft(session_id)
        if res:
            last_emit = time.monotonic()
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
        elif started - last_emit >= STREAM_KEEPALIVE_SEC:
            last_emit = started
            yield ": keepalive\n\n"
        elapsed = time.monotonic() - started
        await asyncio.sleep(max(0.0, period - elapsed))


@app.get("/stream/fft/{session_id}")
async def get_fft_stream(session_id: str) -> Response:
    if _backend_ready() and _resolve_session(session_id) == (None, None):
        return JSONResponse({"detail": "unknown session"}, 404)
    token = _acquire_stream(session_id)
    return _SafeStreamingResponse(
        _stream_guard(
            fft_stream(session_id),
            on_close=lambda: _release_stream(session_id, token, drop_always=True),
        ),
        media_type="text/event-stream",
    )


def _forget_client(session_id: str) -> bool:
    """Drop a session as soon as its stream ends.

    The browser closing a tab only closes the TCP connection; the Client object
    and its DSP keep running until the idle sweep notices, which used to take
    15 minutes. Ending the stream is the one reliable signal we get.
    """
    _session_streams.pop(session_id, None)
    try:
        if manager is not None:
            return manager.drop_client(session_id)
        if sdr_worker is not None:
            return sdr_worker.drop_client(session_id)
    except Exception:  # noqa: BLE001 - cleanup must never break the response
        pass
    return False


def _state_fingerprint(st: dict, sess: dict) -> str:
    st_cmp = {k: v for k, v in st.items() if k != "samples_seen"}
    sess_cmp = {
        k: v for k, v in sess.items()
        if k not in ("audio_ptr_lag", "pilot", "agc", "demod_freq", "offset",
                     "squelch_level")
    }
    return json.dumps(
        {"status": st_cmp, "session": sess_cmp},
        sort_keys=True,
        separators=(",", ":"),
    )


async def events_stream(session_id: str):
    """Push status + session changes over SSE instead of client polling."""
    while not _backend_ready():
        await asyncio.sleep(0.1)

    hub = manager if manager is not None else sdr_worker
    assert hub is not None
    token = hub.subscribe_state()
    _, ev = token
    last_fp: str | None = None
    try:
        while True:
            worker, client = _resolve_session(session_id)
            if worker is None or client is None:
                yield 'event: reset\ndata: {"reason":"unknown_session"}\n\n'
                return

            ev.clear()
            st = _status_payload(worker)
            sess = _session_payload(worker, client)
            fp = _state_fingerprint(st, sess)
            if fp != last_fp:
                last_fp = fp
                payload = json.dumps(
                    {"status": st, "session": sess}, separators=(",", ":")
                )
                yield f"event: state\ndata: {payload}\n\n"
                client.touch()

            try:
                await asyncio.wait_for(ev.wait(), timeout=STREAM_KEEPALIVE_SEC)
                await asyncio.sleep(0.03)
            except asyncio.TimeoutError:
                yield ": keepalive\n\n"
    finally:
        hub.unsubscribe_state(token)


@app.get("/stream/events/{session_id}")
async def get_events_stream(session_id: str) -> StreamingResponse:
    token = _acquire_stream(session_id)
    return _SafeStreamingResponse(
        _stream_guard(
            events_stream(session_id),
            on_close=lambda: _release_stream(session_id, token, drop_always=False),
        ),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


async def decoder_stream(session_id: str):
    """On-demand gzip + SLIP binary stream of decoder telemetry widgets."""
    while manager is None and sdr_worker is None:
        await asyncio.sleep(0.1)

    compressor = zlib.compressobj(level=1, wbits=31)
    yield compressor.compress(b"")
    yield compressor.flush(zlib.Z_SYNC_FLUSH)

    def send(raw: bytes) -> bytes:
        c = compressor.compress(raw)
        f = compressor.flush(zlib.Z_SYNC_FLUSH)
        return c + f

    last_seq = -1
    last_schema_uid: int | None = None
    last_idle_key = None
    last_dev = None
    last_demod = None
    prev_scalars: dict[int, dict] = {}
    last_emit = time.monotonic()
    try:
        while True:
            worker, client = _resolve_session(session_id)
            if worker is None or client is None:
                pkt = send(_frame(b"\x03"))
                if pkt:
                    yield pkt
                return

            if worker.device_id != last_dev:
                last_dev = worker.device_id
                last_seq = -1
                last_schema_uid = None
                last_idle_key = None
                prev_scalars.clear()

            if last_demod is not None and last_demod is not client.demod:
                last_demod.disable_diagnostics()
            last_demod = client.demod

            snap = worker.get_decoder_status(session_id, enable_ttl=1.5)
            now = time.monotonic()
            if snap is not None:
                seq = int(snap.get("seq", 0))
                active = bool(snap.get("active", False))
                schema_uid = int(snap.get("schema_uid", 0))
                idle_key = (snap.get("mode"), active, schema_uid) if not active else None
                schema_changed = schema_uid != last_schema_uid
                data_changed = (
                    schema_changed
                    or (active and seq != last_seq)
                    or (not active and idle_key != last_idle_key)
                )

                raw_chunk = bytearray()
                if schema_changed and snap.get("schema") is not None:
                    last_schema_uid = schema_uid
                    prev_scalars.clear()
                    raw_chunk += _frame(dsp.encode_decoder_schema(snap))
                if data_changed and snap.get("data") is not None:
                    last_seq = seq
                    last_idle_key = idle_key
                    raw_chunk += _frame(
                        dsp.encode_decoder_data(snap, prev_scalars, send_full=schema_changed)
                    )

                if raw_chunk:
                    last_emit = now
                    pkt = send(bytes(raw_chunk))
                    if pkt:
                        yield pkt
                elif now - last_emit >= 15.0:
                    last_emit = now
                    pkt = send(_frame(b"\x00"))
                    if pkt:
                        yield pkt

            await asyncio.sleep(0.1)
    finally:
        if last_demod is not None:
            last_demod.disable_diagnostics()


async def system_stream(session_id: str | None = None):
    """Push host/system stats to the System panel without client polling."""
    while True:
        if manager is not None:
            workers = list(manager.workers.values())
        elif sdr_worker is not None:
            workers = [sdr_worker]
        else:
            workers = []
        payload = _system_payload(workers, session_id=session_id)
        yield f"event: system\ndata: {json.dumps(payload, separators=(',', ':'))}\n\n"
        await asyncio.sleep(SYSTEM_PUSH_SEC)


@app.get("/stream/system")
async def get_system_stream(session_id: str | None = None) -> Response:
    return _SafeStreamingResponse(
        _stream_guard(system_stream(session_id)),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
    )


@app.get("/stream/decoder/{session_id}")
async def get_decoder_stream(session_id: str) -> Response:
    if _backend_ready() and _resolve_session(session_id) == (None, None):
        return JSONResponse({"detail": "unknown session"}, 404)
    return _SafeStreamingResponse(
        _stream_guard(decoder_stream(session_id)),
        media_type="application/octet-stream",
        headers={
            "Content-Encoding": "gzip",
            "Cache-Control": "no-store",
            "X-Accel-Buffering": "no",
        },
    )


@app.get("/api/decoder/{session_id}")
async def api_decoder(session_id: str) -> JSONResponse:
    if not _backend_ready():
        return JSONResponse({"detail": "worker not ready"}, 503)
    worker, _client = _resolve_session(session_id)
    if worker is None:
        return JSONResponse({"detail": "unknown session"}, 404)
    snap = worker.get_decoder_status(session_id, enable_ttl=2.0)
    if snap is None:
        return JSONResponse({"detail": "unknown session"}, 404)
    return JSONResponse({
        "schema_id": snap["schema_id"],
        "mode": snap["mode"],
        "title": snap["schema"]["title"],
        "active": snap["active"],
        "seq": snap["seq"],
        "widgets": dsp.decoder_widgets_for_json(snap["widgets"]),
    })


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


def _to_stereo_f32(samples: np.ndarray, clip: bool = False) -> np.ndarray:
    channels = 2
    arr = np.asarray(samples, dtype=np.float32)
    if clip:
        np.clip(arr, -1.0, 1.0, out=arr)
    if arr.ndim == 1:
        return np.repeat(arr[:, None], channels, axis=1)
    if arr.shape[1] != channels:
        if arr.shape[1] > channels:
            return arr[:, :channels]
        return np.repeat(arr[:, :1], channels, axis=1)
    return arr


def _wav_stream_header(sample_rate: int, channels: int = 2) -> bytes:
    """44-byte streaming s16 (PCM_16) WAV header (unknown length = 0xFFFFFFFF)."""
    bits = 16
    byte_rate = sample_rate * channels * (bits // 8)
    block_align = channels * (bits // 8)
    return struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF",
        0xFFFFFFFF,
        b"WAVE",
        b"fmt ",
        16,
        1,              # WAVE_FORMAT_PCM (s16le)
        channels,
        sample_rate,
        byte_rate,
        block_align,
        bits,
        b"data",
        0xFFFFFFFF,
    )


def _session_output_rate(session_id: str) -> int:
    worker, client = _resolve_session(session_id)
    if worker is not None and client is not None:
        return dsp.Demodulator.output_rate(
            client.demod_mode, client.demod_bw, worker.sample_rate
        )
    return dsp.AUDIO_FS


@app.get("/audio/{session_id}.mp3")
async def audio_mp3_view(session_id: str) -> Response:
    if _backend_ready() and _resolve_session(session_id) == (None, None):
        return JSONResponse({"detail": "unknown session"}, 404)
    return _SafeStreamingResponse(
        _stream_guard(mp3_generator(session_id)),
        media_type="audio/mpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/audio/{session_id}.webm")
async def audio_webm_view(session_id: str) -> Response:
    if _backend_ready() and _resolve_session(session_id) == (None, None):
        return JSONResponse({"detail": "unknown session"}, 404)
    if not opus_webm.available():
        return Response(status_code=501, content=b"opus encoder unavailable")
    return _SafeStreamingResponse(
        _stream_guard(webm_opus_generator(session_id)),
        media_type='audio/webm; codecs="opus"',
        headers={"Cache-Control": "no-store"},
    )


@app.get("/audio/{session_id}.pcm")
async def audio_pcm_view(session_id: str) -> Response:
    """Lossless raw stereo s16le stream (I=L, Q=R in RAW mode)."""
    if _backend_ready() and _resolve_session(session_id) == (None, None):
        return JSONResponse({"detail": "unknown session"}, 404)
    rate = _session_output_rate(session_id)
    return _SafeStreamingResponse(
        _stream_guard(pcm_generator(session_id, wav_header=False)),
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store",
            "X-Audio-Sample-Rate": str(rate),
            "X-Audio-Channels": "2",
            "X-Audio-Format": "s16le",
        },
    )


@app.get("/audio/{session_id}.wav")
async def audio_wav_view(session_id: str) -> Response:
    """Lossless streaming s16le WAV (stereo, I=L, Q=R in RAW)."""
    if _backend_ready() and _resolve_session(session_id) == (None, None):
        return JSONResponse({"detail": "unknown session"}, 404)
    rate = _session_output_rate(session_id)
    return _SafeStreamingResponse(
        _stream_guard(pcm_generator(session_id, wav_header=True)),
        media_type="audio/wav",
        headers={
            "Cache-Control": "no-store",
            "X-Audio-Sample-Rate": str(rate),
            "X-Audio-Channels": "2",
            "X-Audio-Format": "s16le",
        },
    )


async def pcm_generator(session_id: str, wav_header: bool = False):
    header_sent = not wav_header
    stream_fs: int | None = None
    snapped_dev: str | None = None
    try:
        while True:
            if not _backend_ready():
                await asyncio.sleep(0.1)
                continue
            worker, client = _resolve_session(session_id)
            if worker is None or client is None:
                return
            if snapped_dev != worker.device_id:
                snapped_dev = worker.device_id
                worker.snap_audio_live(session_id)

            res = await worker.demodulate_audio(session_id)
            if not res:
                streaming = (time.time() - worker.last_sample_time) < 1.0
                await asyncio.sleep(0.005 if streaming else 0.05)
                continue

            samples, _agc, audio_fs = res
            arr = _to_stereo_f32(samples, clip=False)
            if not arr.size:
                continue
            fs_int = int(audio_fs)
            if stream_fs is None:
                stream_fs = fs_int
            elif fs_int != stream_fs:
                break
            if not header_sent:
                header_sent = True
                yield _wav_stream_header(stream_fs, channels=2)
            s16 = np.rint(np.clip(arr * 32768.0, -32768.0, 32767.0)).astype("<i2")
            yield np.ascontiguousarray(s16).tobytes()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"PCM stream error: {type(exc).__name__}: {exc}")


async def mp3_generator(session_id: str):
    import soundfile as sf

    stream = _ByteStream()
    sf_file = None
    channels = 2  # fixed for the lifetime of the stream (MP3 is not mid-stream
    # reconfigurable); mono blocks are simply duplicated
    snapped_dev: str | None = None

    try:
        while True:
            if not _backend_ready():
                await asyncio.sleep(0.1)
                continue
            worker, client = _resolve_session(session_id)
            if worker is None or client is None:
                return
            if snapped_dev != worker.device_id:
                snapped_dev = worker.device_id
                worker.snap_audio_live(session_id)

            res = await worker.demodulate_audio(session_id)
            if not res:
                streaming = (time.time() - worker.last_sample_time) < 1.0
                await asyncio.sleep(0.005 if streaming else 0.05)
                continue

            samples, _agc, audio_fs = res
            samples = _to_stereo_f32(samples, clip=True)
            if not samples.size:
                continue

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


async def webm_opus_generator(session_id: str):
    enc = None
    mux = None
    snapped_dev: str | None = None

    try:
        while True:
            if not _backend_ready():
                await asyncio.sleep(0.1)
                continue
            worker, client = _resolve_session(session_id)
            if worker is None or client is None:
                return
            if snapped_dev != worker.device_id:
                snapped_dev = worker.device_id
                worker.snap_audio_live(session_id)

            res = await worker.demodulate_audio(session_id)
            if not res:
                streaming = (time.time() - worker.last_sample_time) < 1.0
                await asyncio.sleep(0.005 if streaming else 0.05)
                continue

            samples, _agc, audio_fs = res
            samples = _to_stereo_f32(samples, clip=True)
            if not samples.size:
                continue

            if enc is None:
                enc = opus_webm.OpusEncoder(sample_rate=int(audio_fs), channels=2)
                if not enc.ready:
                    return
                mux = opus_webm.WebmOpusMuxer(
                    sample_rate=enc.sample_rate,
                    channels=2,
                    pre_skip=enc.pre_skip,
                )

            out = bytearray()
            for pkt in enc.encode(samples):
                out += mux.write_packet(pkt, duration_ms=20)
            if out:
                yield bytes(out)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        print(f"WebM/Opus stream error: {type(exc).__name__}: {exc}")
    finally:
        if enc is not None:
            enc.close()


if __name__ == "__main__":
    import argparse

    import uvicorn

    parser = argparse.ArgumentParser(description="browSDR web SDR server")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8073)
    parser.add_argument("--iir", action="store_true",
                        help="use IIR decimation for phase-insensitive modes (AM, NFM, WFM)")
    parser.add_argument("--iir-min-fs", type=float, default=None,
                        help="minimum sample rate in Hz for --iir (default: 20000000)")
    parser.add_argument("--eye-fps", type=float, default=None,
                        help="eye-diagram telemetry rate in fps (default: 2)")
    args = parser.parse_args()
    if args.iir:
        os.environ["BROWSDR_IIR"] = "1"
    if args.iir_min_fs is not None:
        os.environ["BROWSDR_IIR_MIN_FS"] = str(args.iir_min_fs)
    if args.eye_fps is not None:
        os.environ["BROWSDR_EYE_FPS"] = str(args.eye_fps)
    uvicorn.run(app, host=args.host, port=args.port)
