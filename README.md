# browSDR

A small, self-hosted web SDR (spectrum + waterfall + audio) that talks to
**SoapySDR hardware directly** and does all DSP in numpy/scipy.

```
 SoapySDR  ──CS16/CF32──►  hardware thread  ──►  ring buffer (complex64)
 (SDRplay, RTL-SDR,                        │
  Airspy, HackRF, ...)                     ├─► FFT / waterfall  ─► gzip+SLIP ─► canvas
                                           └─► demodulator      ─► MP3       ─► <audio>
```

## What changed in this version

* **Direct SoapySDR support** via a small `ctypes` binding (`soapy.py`) to
  `libSoapySDR`.  No rtl_tcp subprocess and no 8-bit sample path: the native
  stream format is negotiated (`CS16` – 16 bit – or `CF32`) so a 12/14-bit
  SDR like the RSP1 keeps its dynamic range.  Any SoapySDR device works
  (SDRplay, RTL-SDR, Airspy, HackRF, Lime, UHD, ...).  The old rtl_tcp source
  is still available for remote dongles.
* **Every demodulator was rewritten** (they were mathematically wrong):
  * phase-continuous local oscillator (the old code restarted the mixing ramp
    on every block, which added a click/whistle at ~50 Hz),
  * correct SSB/CW product detection (the old USB/LSB code shifted the audio
    band by `bw/4`, so audio was pitched/shifted and only half the bandwidth
    was usable),
  * AM with carrier removal and AGC, plus **SAM** (synchronous AM): the
    carrier is *acquired* as the strongest spectral line near the tuned
    frequency and then tracked feed-forward (a narrow complex low pass of the
    de-rotated signal measures its phase and frequency every block, no
    accumulating loop to run away).  The audio is the in-phase component, so it
    is free of envelope rectification on overmodulation and of detuning beats;
    if no carrier can be tracked it degrades gracefully back to the envelope.
  * NFM with proper deviation scaling, audio filtering and de-emphasis,
  * **WFM with de-emphasis and pilot-locked stereo** (~-50 dB channel
    separation in tests).  The 38 kHz subcarrier is derived coherently from
    the 19 kHz pilot (no PLL to drift), and the anti-alias filter is
    linear phase so the pilot is not phase-modulated by group-delay ripple.
* **Performance**
  * ring buffer with absolute sample indices (the old code moved 32 MB per
    hardware read),
  * per-mode polyphase FIR or IIR decimation, chosen by estimated cost,
  * vectorised SLIP framing, delta encoding and sample conversion,
  * DSP on a thread pool instead of a process pool (no multi-MB pickling per
    frame),
  * hardware commands are applied in the hardware thread, so a blocking
    `readStream` never stalls the event loop,
  * waterfall uses a double-buffered canvas (no full-canvas readback).

Measured on a Raspberry Pi 4B (2.048 MSps, 1024-bin FFT at 20 fps,
48 kHz stereo MP3), CPU of one core:

| mode | idle (no client) | one streaming client |
|------|------------------|----------------------|
| AM 9 kHz | 12 % | ~55 % |
| USB 2.7 kHz | 12 % | ~50 % |
| NFM 12.5 kHz | 12 % | ~55 % |
| WFM stereo | 12 % | ~75-90 % |

## Requirements

Debian / Raspberry Pi OS:

```bash
sudo apt install libsoapysdr0.8 soapysdr0.8-module-all soapysdr-tools
# SDRplay hardware additionally needs the vendor API + SoapySDRPlay3 module:
#   SDRplay_RSP_API-*.run  &&  build/install SoapySDRPlay3
```

Python 3.10+ with `numpy scipy fastapi uvicorn soundfile` (and optionally
`pyfftw` for a faster FFT).  The venv in `.venv` already has them; with uv:

```bash
uv sync
```

Verify the hardware is visible:

```bash
SoapySDRUtil --find
.venv/bin/python -c "import soapy; print(soapy.list_devices())"
```

## Run

```bash
.venv/bin/python main.py            # or:
.venv/bin/python -m uvicorn main:app --host 0.0.0.0 --port 8001
```

Then open <http://localhost:8001/>, press **START AUDIO** (browsers need the
click before playing).

### Running as a systemd service

`deploy/browsdr.service` runs the app as the login user (the one that owns the
SDRplay udev/group access) and starts after the SDRplay API daemon:

```
cp deploy/browsdr.service /etc/systemd/system/    # as root
systemctl daemon-reload
systemctl disable --now openwebrx                 # the RSP1 can only be open once
systemctl enable --now browsdr
systemctl status browsdr                          # or: journalctl -u browsdr -f
```

Notes on the unit:

* `After=`/`Wants=sdrplay.service` - the SDRplay API daemon must be up first;
* `SupplementaryGroups=plugdev audio` - device access;
* `Restart=always` + `StartLimitIntervalSec=0` - keeps retrying forever, so a
  USB reset/replug (or a USB/IP client stealing the RSP1) recovers by itself;
* `--timeout-graceful-shutdown 5` - the spectrum/MP3 responses are infinite
  streams, so without it `systemctl restart` waits for the clients to leave.

To go back to OpenWebRX: disable/stop `browsdr`, then enable/start
`openwebrx` again.


## config.json

```json
{
    "source": "soapy",                  // "soapy" | "rtl_tcp"
    "soapy_device": "driver=sdrplay",   // Soapy markup, "" = first device
    "soapy_settings": {},               // extra writeSetting() calls, e.g.
                                        //   {"if_mode": "450kHz"} for RSP1
    "stream_format": "CS16",            // CS16 (recommended) or CF32
    "sample_rate": 2048000,
    "center_freq": 100000000,
    "gain": 30,                         // null/-1 = hardware AGC
    "auto_gain": false,
    "antenna": "",                      // "" = driver default
    "bandwidth": 0,                     // 0 = driver default
    "frequency_correction": 0,          // ppm
    "buffer_seconds": 1.5,              // ring buffer depth
    "dsp_threads": 3,                   // audio worker threads
    "fft_threads": 2,                   // spectrum worker threads (separate pool)
    "auto_retune": true,                // recentre the hardware when the filter
                                        // no longer fits the analog bandwidth
    "auto_retune_offset": 0.125,        // where the channel lands after a retune,
                                        // as a fraction of the bandwidth off the LO
    "denoise": false,                   // server-side Wiener denoiser
    "denoise_strength": 1.0,            // 0 = off, 1 = full
    "rtl_tcp_host": "127.0.0.1",        // only for source = "rtl_tcp"
    "rtl_tcp_port": 1234
}
```

The old keys (`sdr_enabled`, `sdr_command`, `sdr_args`, `sdr_host`,
`sdr_port`) still work: when `sdr_command` is set and `source` is absent, the
rtl_tcp source is used.

## Crystal (ppm) correction

The sidebar **Source** section has a *Freq. Correction* slider (±200 ppm,
0.5 ppm steps, **Zero** button).  `ppm` is the error of the reference crystal:
positive means the radio tunes high, so the LO is moved to
`f / (1 + ppm*1e-6)` and carriers appear higher by `f * ppm * 1e-6`
(~17.8 Hz/ppm at 17.81 MHz).  Move it until a known carrier (time station,
broadcast on a nominal frequency) sits exactly on its frequency.

The value is applied on the hardware thread, re-applied after every retune
(the SDRplay driver forgets it when the LO is reprogrammed), reported in
`/api/status` as `frequency_correction` and persisted in `config.json`.

## Waterfall / spectrum controls

| gesture | action |
|---|---|
| tap / click | tune the demodulator to that frequency |
| **pinch mostly horizontally** (2 fingers) | zoom **and** pan frequency in one continuous gesture: the finger spread sets the span, the moving midpoint drags the view, so the frequency under your fingers stays under them |
| **pinch mostly vertically** (2 fingers) | zoom **and** pan the dB axis: the vertical spread magnifies the level range (~5 % dead zone against jitter) and the moving midpoint slides the dB window |
| **drag horizontally** (1 finger / left button) | pan the view centre inside the captured band |
| **drag vertically** (1 finger / left button) | pan the dB window (level axis) |
| mouse wheel / trackpad | zoom around the cursor |
| shift + wheel | change the dB range |

Which axis a gesture drives is decided **once, at a strict 45° split**: the
finger separation (pinch) or the drag direction (single finger) closer to
horizontal drives frequency, closer to vertical drives the dB axis.  The other
axis is left untouched, so zooming and level adjustments never interfere.

Because a pinch always applies both zoom and pan on its axis, you can zoom in
on a signal and slide it into place without lifting your fingers.  Maximum zoom
is calculated dynamically to target about **5 Hz per displayed bin** (bounded
by the server's 2,097,152-sample FFT frame budget).  At 2.048 MSps and a
1024-pixel canvas that is roughly x400 (about 5 kHz span).  The view centre is
clamped inside the hardware passband.  The zoomed FFT decimates only half way
to the display rate and crops the middle bins, so the anti-alias filter
passband is twice the viewport wide and the spectrum stays flat right to the
screen edges.  The **FFT FPS** selector in the Display section sets the frame
rate from 5 to 60 fps.  Gesture parameters are coalesced to at most 20
requests/s.

Two details keep the picture readable while zooming:

* **Height smoothing** - the spectrum trace is drawn with a fast-attack,
  slow-decay filter (rises on the frame a peak appears, falls gently), so the
  noise grass stops flickering from frame to frame.  The waterfall always uses
  the raw bins.
* **Zoom amplitude compensation** - a displayed bin covers
  `sample_rate / (zoom * width)` of the band, so each bin collects `1/zoom` as
  much noise power: the noise floor of the FFT sinks by `10*log10(zoom)` while
  coherent carriers stay put.  The level window is shifted down by exactly that
  amount whenever the zoom changes, so the trace keeps its height on screen and
  only the dB range (axis labels and the min/max fields) moves.  The bin values
  themselves are never rescaled - it is a display range offset, not a gain.

## Quick tune panel (bottom right)

The round button in the bottom-right corner expands a compact panel for tuning
without the sidebar:

* **12 digit dial** - the demodulator frequency is shown as
  `000,100,000,000 Hz`; clicking the **upper half** of a digit adds
  `10^place` Hz, the **lower half** subtracts it (carry/borrow as usual).
  Hold to auto-repeat (~10 steps/s), or use the mouse wheel over a digit.
  The value is clamped to the hardware frequency range, and if you walk out of
  the captured band the hardware centre follows so the signal stays audible.
* **mode buttons** (AM/USB/LSB/CW/NFM/WFM).  The **AM** button doubles as the
  synchronous AM switch: click it while AM is active to switch to SAM (the
  button then reads `SAM` in amber), click again to go back.
* a **bandwidth stepper** `< 9k >` that walks the presets of the current mode
  (`2.7k`, `250`, `180k`, ...), wrapping at both ends.
* **AUDIO** starts and stops the audio stream (it reads `STOP` and lights up
  while playing; the sidebar button mirrors it), and **AUTO** fits the level
  window to the live spectrum - the same auto scale as the sidebar button.
  While audio plays the page holds a **Screen Wake Lock** so the display does
  not sleep, and it re-takes the lock whenever the tab becomes visible again
  (the browser drops it while the page is hidden).  Wake locks need a secure
  context, so this is active on `https://` or `localhost` and a no-op over
  plain `http://` on the LAN.
* the header shows the hardware centre frequency and the current span.

## Audio denoise

Demodulated audio can be cleaned with a streaming Wiener filter before it is
encoded.  It uses a decision-directed a-priori SNR estimate and a minimum
statistics noise floor (a rolling low percentile of the power spectrum plus a
short median filter across frequency, so steady CW carriers and tones are not
mistaken for noise).  Stereo uses one shared gain mask to preserve the stereo
image; RAW IQ is never denoised.

Enable it per session with the **Wiener denoise** checkbox and **Denoise
strength** slider in the sidebar's Audio section, with
`POST /control/{session}` `{"denoise": true, "denoise_strength": 0.8}`, or
by setting the defaults in `config.json` (`denoise`, `denoise_strength`).
Strength 0 is bypass, 1 is the full Wiener gain.  The strength is applied in
the dB domain (`gain ** strength`), so the slider is useful over its whole
range instead of only near 100 %.  The filter adds about 11 ms of latency
(512 samples at 48 kHz).

## Sticky tuning

The sidebar's **Tuning step** selector sets the step used by tap-to-tune, the
frequency scale wheel and the tune-dial background wheel.  **Sticky tuning**
(on by default, remembered in the browser) changes that step automatically
when the mode changes or when AM/SAM tuning crosses the medium-wave boundary:

| mode | default tuning step |
|---|---|
| AM / SAM | 5 kHz (9 kHz inside 530-1710 kHz MW) |
| USB / LSB / CW | 1 kHz |
| WFM | 100 kHz |
| NFM | 12.5 kHz |
| RAW | 1 kHz |

The filter bandwidth is a separate control and is never changed by sticky
tuning.  Turn the checkbox off to keep a manually selected step.  A manual
step change sticks within the current band; the default is re-applied on the
next mode change or MW boundary crossing.

## Band plan overlay

The frequency scale is overlaid with the allocations that intersect the
current view, coloured by allocation type and drawn semi-transparently behind
the ticks and labels.  Allocation names are drawn inside the segments when
they fit.  Hover anywhere on the scale for the allocation name, type and
frequency range; click to tune to that frequency.

The data lives in `static/bandplan.js`.  It deliberately includes allocations
beyond the current SDR's tuning range - 2.4 GHz, 5/6 GHz, 10 GHz, 24/47/60 GHz
and the 122/245 GHz ISM slots - so the plan also works with future hardware.

## Interface

* **Header** (one line at every width): panels button, connection chip, tuning
  dial, mode buttons (from 1100 px up), the AUDIO button and a **⋮ menu** on the
  right.  The menu holds filter bandwidth, auto-scale, gain, volume, the level
  meter, "save frequency" and the shortcut list; below 1100 px it also holds the
  mode buttons.  On phones the dial, modes and filter open from the floating
  button instead.
* **Side panel** (`S` hides it): *Tune*, *Memory* (bookmarks, most used, recent) and
  *Quick bands* are open by default; *Display*, *Audio* and *Hardware* (rarely
  changed) are collapsed.  Open/closed state is remembered.
* **Memory**: `B` saves the current frequency with its mode and filter.  A
  frequency you stay on for 3 s becomes *recent* and counts towards *most used*.
  Bookmarks can be exported/imported as JSON.  Everything is stored in the browser.
* **Band ribbon** above the frequency scale: allocations are packed into lanes
  (nothing overprints), hover lists every allocation at the cursor, click tunes
  (and, with "Band click sets mode", selects the mode the band normally uses),
  double-click zooms to the band.  Data and layout code: `static/bandplan.js`.
* **Keys**: arrows tune, `[` `]` filter, `1`-`6` mode, `Space` audio, `M` mute,
  `A` auto-scale, `B` bookmark, `F` type a frequency, `?` help.

## Hot plug

The device does not have to be present when the server starts, and it may
disappear at any time.  A supervisor task reopens it whenever it (re)appears:

* **Start without a device**: the web UI works, `/api/status` reports
  `"state": "searching"`, and the device is opened as soon as it is plugged in
  (polled every 1 s, backing off to 5 s; identical errors are logged once).
* **Unplug**: the hardware thread declares the device lost after
  10 consecutive stream errors, or 5 s without samples (a driver that just
  times out forever).  The device is closed (never blocking forever on a dead
  driver) and `state` becomes `"lost"`.
* **Replug**: the device is reopened with the settings it had when it
  vanished (centre, sample rate, gain, antenna, bandwidth, ppm) rather than
  those in `config.json`; sessions are rebound and audio/spectrum streams
  resume without a page reload.  `/api/status` shows `connected`, `state` and
  `reconnects`.
* `POST /api/settings` with a restart key (`source`, `soapy_device`, ...) while
  the device is absent returns an error but keeps the new configuration; the
  device is opened with it when it appears.

The SDRplay API daemon (`sdrplay.service`) must stay up for the RSP1 to be
re-detected.

## Automatic recentring

When the demodulator's filter would leave the analog bandwidth of the
hardware, the server moves the hardware centre.  The analog bandwidth is the
`bandwidth` setting (or what the driver reports when it is 0), never more than
the sample rate; devices without an analog filter (rtl_tcp) use the sample
rate.  The filter edges are `f +/- bw/2` for AM/SAM/NFM/WFM/CW/RAW,
`f .. f+bw` for USB and `f-bw .. f` for LSB.

* The filter has to fit **completely** inside `centre +/- bandwidth/2`;
  otherwise the LO moves so that it does.
* The channel is placed `auto_retune_offset` x bandwidth away from the LO, on
  the side it came from: it stays off the DC spike and there is room to keep
  tuning in the same direction before the next retune.
* A filter wider than the bandwidth is centred.  The result is clamped to the
  device's tuning range.
* Triggered by a change of frequency, mode or filter bandwidth.  An explicit
  `center_freq` in the same request always wins.  Set `"auto_retune": false`
  to disable.
* All sessions share one hardware centre: moving it for one client moves it
  for every client (views are clamped back into the new band).

## HTTP API

| endpoint | description |
|---|---|
| `GET /` | web UI |
| `GET /register` | new session id + hardware centre/rate |
| `POST /control/{session}` | demod settings: `demod_freq`, `demod_mode` (`AM SAM USB LSB CW NFM WFM RAW`), `demod_bw`, `denoise` (bool), `denoise_strength` (0..1), `view_center_freq`, `zoom`, `canvas_width`, `fft_enabled`, `fft_fps` (1..60), `center_freq` (retunes hardware), `gain`, `gain_mode`, `antenna`, `bandwidth`, `sample_rate` |
| `GET /api/status` | device capabilities, current rate/gain/bandwidth, streaming state, `state` (`connected`/`lost`/`searching`), `connected`, `reconnects`, `analog_bandwidth`, error |
| `GET /api/session/{session}` | demodulator state (mode, channel rate, stereo lock, pilot level, AGC, denoise, FFT fps) |
| `GET /api/devices` | SoapySDR enumeration |
| `GET /api/config` | current config.json |
| `POST /api/settings` | hardware settings (same keys as above); `source`/`soapy_device` restart the device |
| `GET /stream/fft_bin/{session}` | gzip'ed SLIP stream: `<dddff` header (hw centre, view centre, sample rate, zoom, span) + delta-encoded int16 dB·10 bins |
| `GET /stream/fft/{session}` | legacy SSE spectrum (base64) |
| `GET /audio/{session}.mp3` | live MP3 (48 kHz stereo) for MSE playback |
| `GET /stream/audio/{session}` | SSE keep-alive (legacy) |

## Code map

| file | purpose |
|---|---|
| `soapy.py` | ctypes binding for the SoapySDR C API + `SoapyRx` device helper |
| `dsp.py` | NCO, FIR/IIR decimators, AGC, DC blocker, resampler, demodulators, FFT, wire encoding |
| `sdr_worker.py` | ring buffer, hardware thread, per-session DSP, hardware command queue |
| `main.py` | FastAPI app: streams, settings, status |
| `static/` | UI (canvas waterfall/panadapter, MSE audio player) |
| `static/bandplan.js` | band-plan allocations + type colours for the ribbon |
| `deploy/browsdr.service` | systemd unit (runs after the SDRplay API daemon) |
| `config.json` | source/device configuration |

## Tests

The test suite lives in `tests/` in the working tree but is *not* tracked by
git (see `.gitignore`) - it is development material only.

```bash
# offline DSP tests, synthetic signals (no hardware needed)
.venv/bin/python tests/test_dsp.py

# worker: hot plug, session keep-alive, auto recentring (fake device)
.venv/bin/python tests/test_worker.py

# band plan data + ribbon layout
node tests/test_bandplan.js

# real browser against a synthetic radio (pip install playwright; playwright install chromium)
.venv/bin/python tests/ui_e2e.py

# headless check of the waterfall zoom/pinch/dB-range gesture math (needs node)
node tests/test_gestures.js

# end-to-end against a running server (needs hardware)
.venv/bin/python -m uvicorn main:app --port 8001 &
.venv/bin/python tests/test_live.py
```

`tests/test_dsp.py` checks AM, USB, LSB, CW, NFM, WFM (mono + stereo),
sideband rejection, FM stereo separation, the zoom FFT, the delta encoder and
the SLIP framing.  `tests/test_gestures.js` stubs the DOM and drives real
pointer/wheel events through `static/app.js` to verify zoom anchoring, the dB
range gesture and tap-to-tune.

## Notes

* Multiple browser sessions can tune independently: each session has its own
  demodulator and analyser, all fed from one shared ring buffer.  Retuning
  within the hardware bandwidth costs nothing; changing the hardware centre
  frequency moves every session.
* WFM always emits 2 channels so a running MP3 stream never has to change its
  channel count; mono modes are duplicated to stereo.
* If the browser tab is closed the DSP coroutine stops; idle sessions are
  forgotten after 15 minutes (see `SDRWorker.drop_idle_clients`).
