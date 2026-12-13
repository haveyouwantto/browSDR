# browSDR

A lightweight, self-hosted web SDR server designed for **low-bandwidth and remote connections**.

Instead of forwarding megabytes per second of raw IQ to the browser, browSDR runs DSP on the server and sends only what your screen and ears need:

- **Tiny spectrum stream**: server-side zoom FFT at your canvas width, delta-encoded and gzip-compressed. Lower the FFT frame rate (down to 5 fps) or pause it altogether on slow cellular/VPN links.
- **Compressed audio by default, lossless IQ when needed**: demodulates AM, SAM, USB, LSB, CW, NFM, and stereo WFM on the server and streams 48 kHz MP3 (~128 kbps). Switch to **RAW** mode for an uncompressed lossless `s16` stereo IQ stream (`/audio/{session}.pcm` or `.wav`, 48–384 kS/s).
- **Multi-radio & multi-listener**: run multiple SoapySDR or `rtl_tcp` receivers simultaneously, switch radios from the UI, and let multiple listeners tune independently inside each receiver's passband.
- **Built for remote boxes**: direct `libSoapySDR` access (full 12/14/16-bit dynamic range for SDRplay, Airspy, HackRF, RTL-SDR, etc.), automatic USB hot-plug recovery, server-side Wiener noise reduction, and automatic hardware recentring when tuning beyond the analog passband.

## Requirements

- Python 3.10+ (`numpy`, `scipy`, `fastapi`, `uvicorn`, `soundfile`; optional `pyfftw` for faster FFTs)
- `libSoapySDR` and the driver module(s) for your radio

On Debian / Raspberry Pi OS:

```bash
sudo apt install libsoapysdr0.8 soapysdr0.8-module-all soapysdr-tools
# SDRplay devices also require the SDRplay API and SoapySDRPlay3
```

Install Python dependencies (with [uv](https://docs.astral.sh/uv/)):

```bash
uv sync
```

Check that your radio is detected:

```bash
SoapySDRUtil --find
```

## Quick start

```bash
.venv/bin/python main.py
# or with custom port / workers:
.venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port 8073
```

Open <http://localhost:8073/> and click **AUDIO** to start playback.

### High-rate IIR decimation

AM, NFM and WFM normally use linear-phase FIR decimation. At very high sample
rates the optional IIR path is much cheaper, but it has non-linear phase. It is
off by default and can be enabled at launch:

```bash
.venv/bin/python main.py --iir
.venv/bin/python main.py --iir --iir-min-fs 40000000
```

Only phase-insensitive modes (AM, NFM, WFM) use the IIR path. PSK/RTTY/NAVTEX/
WWV/DRM and other symbol/OFDM modes stay on FIR.

For `uvicorn main:app`, set `BROWSDR_IIR=1` (and optionally
`BROWSDR_IIR_MIN_FS=40000000`) in the environment.

Decoder eye diagrams are throttled to 2 fps. Adjust with
`--eye-fps` or `BROWSDR_EYE_FPS` (0.5–20).

## Configuration (`config.json`)

### Single radio

```json
{
    "source": "soapy",
    "soapy_device": "driver=sdrplay",
    "soapy_settings": {},
    "stream_format": "CS16",
    "sample_rate": 2048000,
    "center_freq": 100000000,
    "gain": 30,
    "auto_gain": false,
    "antenna": "",
    "bandwidth": 0,
    "frequency_correction": 0,
    "buffer_seconds": 1.5,
    "dsp_threads": 3,
    "fft_threads": 2,
    "auto_retune": true,
    "auto_retune_offset": 0.125,
    "denoise": false,
    "denoise_strength": 1.0,
    "rtl_tcp_host": "127.0.0.1",
    "rtl_tcp_port": 1234
}
```

### Multiple simultaneous radios

Add a `"devices"` array to run multiple receivers at the same time. Top-level keys act as defaults for any field omitted in a device entry. Listeners can switch between running radios from the top bar or the **Hardware** panel, and additional local SoapySDR devices can also be scanned and added at runtime from the **Hardware** panel.

```json
{
    "buffer_seconds": 1.5,
    "auto_retune": true,
    "default_device": "rsp1",
    "devices": [
        {
            "id": "rsp1",
            "name": "SDRplay RSP1 (HF/FM)",
            "source": "soapy",
            "soapy_device": "driver=sdrplay",
            "sample_rate": 2048000,
            "center_freq": 7100000,
            "gain": 30,
            "auto_gain": false
        },
        {
            "id": "rtlsdr",
            "name": "RTL-SDR (2m/Airband)",
            "source": "soapy",
            "soapy_device": "driver=rtlsdr,serial=00000001",
            "sample_rate": 2048000,
            "center_freq": 145000000,
            "auto_gain": true
        }
    ]
}
```

### Key options

| key | description |
|---|---|
| `source` | `"soapy"` (direct `libSoapySDR`) or `"rtl_tcp"` |
| `soapy_device` | SoapySDR device args (e.g. `"driver=sdrplay"`, `""` for first available) |
| `stream_format` | `"CS16"` (recommended) or `"CF32"` |
| `gain` / `auto_gain` | RF gain in dB, or `auto_gain: true` for hardware AGC |
| `frequency_correction` | Crystal error in ppm (persisted when adjusted from the UI) |
| `auto_retune` | Automatically shift the hardware LO when the demod filter leaves the analog passband |
| `denoise` / `denoise_strength` | Default server-side Wiener noise reduction state (`0.0`–`1.0`) |

## Using the interface

### Waterfall & spectrum gestures

| input | action |
|---|---|
| Click / tap | Tune demodulator to cursor frequency (snapped to current step) |
| Horizontal drag | Pan view centre within the captured band |
| Vertical drag | Pan dB display window |
| Pinch (horizontal) | Zoom and pan frequency around the pinch midpoint |
| Pinch (vertical) | Zoom and pan the dB axis |
| Mouse wheel | Zoom frequency around cursor (`Shift + wheel` adjusts dB range) |

### Controls & panels

- **Top bar**: sidebar toggle (`S`), active radio selector (when multiple radios are running), connection status chip, 12-digit tuning dial (on desktop), mode buttons (wide screens), and **AUDIO** (`Space`).
- **Bottom-right control panel**: single unified quick-control sheet containing the tuning dial (mobile), mode buttons (`AM`/`SAM`, `USB`, `LSB`, `CW`, `NFM`, `WFM`, `RAW`), filter bandwidth stepper (`[` / `]`), **Auto scale** (`A`), **Gain**, **Volume** / mute (`M`), **Denoise** toggle & strength, passband **Level** meter, **Save frequency** (`B`), and **Shortcuts** (`?`).
- **Side panel**: ordered along the signal chain — **Hardware** (switch/add/remove radios, sample rate, analog bandwidth, antenna, hardware centre, ppm calibration), **Tune** (exact frequency, mode & filter, sticky tuning step, band-click auto-mode), **Audio** (start/stop, buffer status, Wiener denoise), **Display** (enable FFT, **FFT rate** 5–60 fps, dB range, zoom), **Quick bands**, and **Memory** (bookmarks—also shown as clickable markers on the spectrum—most used, recent, JSON import/export).
- **Band ribbon**: hover for overlapping allocations, click to tune (and optionally set the band's mode), double-click to zoom to the band.

### Keyboard shortcuts

| key | action |
|---|---|
| `←` / `→` | Tune down/up by step (`Shift` ×10, `Alt` ×100) |
| `↑` / `↓` | Increase/decrease tuning step |
| `[` / `]` | Narrower/wider filter bandwidth |
| `1`–`7` | Switch mode (`AM`, `USB`, `LSB`, `CW`, `NFM`, `WFM`, `RAW`) |
| `Space` | Start / stop audio |
| `M` | Mute / unmute |
| `A` | Auto-scale spectrum |
| `B` | Bookmark current frequency |
| `F` | Enter frequency (`7.1`, `909k`, `1.42g`) |
| `S` | Show / hide side panel |
| `?` | Show shortcuts help |

## Running as a systemd service

Use `deploy/browsdr.service` to run browSDR unattended with automatic restart on USB resets or reconnects:

```bash
sudo cp deploy/browsdr.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now browsdr
sudo systemctl status browsdr
```

Keep `--timeout-graceful-shutdown 5` in the service command so restarts do not wait on open audio/FFT streams.

## HTTP API

See [PROTOCOL.md](PROTOCOL.md) for the complete wire-format specification (gzipped SLIP binary spectrum & decoder telemetry frames, SSE events, and audio/IQ streams).

| endpoint | description |
|---|---|
| `GET /` | Web UI |
| `GET /register` | Create session (optional `?device_id=...`) |
| `POST /control/{session}` | Update session/demod settings (`demod_freq`, `demod_mode`, `demod_bw`, `denoise`, `denoise_strength`, `fft_fps`, `fft_enabled`, `zoom`, `view_center_freq`, `device_id`, `center_freq`) |
| `POST /api/session/{session}/device` | Switch session to another running radio (`{"device_id": "..."}`) |
| `GET /api/status` | Active device status + `devices` summary list |
| `GET /api/devices` | Enumerated SoapySDR hardware and running workers |
| `POST /api/devices/add` | Open and start an additional radio worker |
| `DELETE /api/devices/{id}` | Stop and remove a radio worker |
| `POST /api/settings` | Apply hardware settings (pass `device_id` to target a specific radio) |
| `GET /stream/events/{session}` | SSE push stream for hardware status and session state changes |
| `GET /stream/fft_bin/{session}` | Gzipped SLIP binary spectrum stream |
| `GET /stream/decoder/{session}` | On-demand gzipped SLIP binary decoder telemetry stream (`0x01` schema + `0x02` slot records) |
| `GET /api/decoder/{session}` | One-shot JSON snapshot of the active decoder telemetry |
| `GET /audio/{session}.mp3` | Live 48 kHz MP3 stream (demodulated modes) |
| `GET /audio/{session}.pcm` | Lossless raw stereo `s16le` stream (I=L, Q=R in `RAW` mode, rate matches selected bandwidth) |
| `GET /audio/{session}.wav` | Lossless streaming `s16le` WAV (stereo I=L, Q=R) |

## Debug dumps

xHE-AAC and AAC audio are decoded when the system provides the Fraunhofer FDK AAC library: the plugin looks for `libfdk-aac` with `ctypes.util.find_library` (or the path in `BROWSDR_DRM_FDK`) and stays silent when it is absent, so no extra dependency is required. On Debian/Ubuntu `apt install libfdk-aac2` (non-free) is enough; the audio badge shows e.g. `xHE-AAC · mono · 32 kHz` or `AAC · mono · 12 kHz` when active and `· no decoder` otherwise. The decoder parses the super frame directory, conceals damaged super frames and resamples the result. Opus services are decoded through the system `libopus` (or the path in `BROWSDR_OPUS_LIB`) and fall back to `av` when that library is not directly loadable.

Damaged super frames are detected by their fixed header CRC (annexe D of the specification), not by an error rate: every super frame with an intact header is decoded and only the ones that lost the header or that the decoder rejects are concealed, so the audio never turns into noise.

The DRM decoder can write what it actually decodes to a folder, for offline analysis with Dream, ffmpeg or a custom decoder:

```bash
BROWSDR_DRM_DUMP=1 .venv/bin/python main.py          # -> ./drm_dump
BROWSDR_DRM_DUMP=/tmp/drmout .venv/bin/python main.py
```

Per audio service it writes `audio_<sid>.bin` (the raw coded MSC stream — exactly the bytes an AAC/Opus decoder consumes), `index.jsonl` (one line per 400 ms frame: file offset, byte count, BER, erased fraction and the 12-bit audio frame borders) and `meta.json` (service label, audio coding/mode/sample rate/SBR, multiplex protection levels and stream lengths). Dumping is best effort: an unwritable path silently disables it, and a byte budget stops runaway files. Unset the variable (or set it to `0`) to turn it off.

## Tests

```bash
.venv/bin/python tests/test_dsp.py      # DSP & demodulator checks
.venv/bin/python tests/test_worker.py   # Worker, hot-plug, multi-device & auto-retune
node tests/test_bandplan.js             # Band-plan data & lane layout
node tests/test_gestures.js             # Waterfall gestures, dial & audio toggle
```

## DSP benchmark

```bash
.venv/bin/python bench_dsp.py          # full run
.venv/bin/python bench_dsp.py --quick  # shorter run
.venv/bin/python bench_dsp.py --json   # machine-readable output
.venv/bin/python bench_dsp.py --iir     # benchmark opt-in IIR (AM/NFM/WFM)
```

Benchmarks FFTs, the stateless and incremental spectrum paths, the main
demodulators and the Wiener denoiser. It does not open radio hardware.
