# browSDR Network Wire Protocol

This document specifies the HTTP endpoints, framing, compression, and binary wire encodings used between the browSDR server (`main.py`, `dsp.py`) and clients (`static/app.js`).

---

## 1. Session & Control Endpoints

| Method & Path | Purpose |
| --- | --- |
| `GET /register` | Create a new listener session (`?device_id=...` optional). Returns `session_id`, `device_id`, `center_freq`, `sample_rate`, `demod_freq`, `status`, and `devices`. |
| `POST /control/{session_id}` | Update per-session parameters (`demod_freq`, `demod_mode`, `demod_bw`, `view_center_freq`, `zoom`, `canvas_width`, `fft_enabled`, `fft_fps`, `denoise`, `denoise_strength`, `device_id`, `center_freq`). |
| `POST /api/session/{session_id}/device` | Switch the session to another active radio (`{"device_id": "..."}`). |
| `GET /api/status` | Snapshot of active device status and `devices` summary (`?device_id=...` or `?session_id=...`). |
| `GET /api/system` | Host/system snapshot: OS, CPU/load, memory, clients, radio count, SDR input throughput, audio sample rate and actual audio send bytes, network send rate/stream breakdown and process info. |
| `GET /stream/system` | Server-Sent Events push stream of the same system snapshot for the System panel. |
| `GET /api/session/{session_id}` | Snapshot of session demodulator settings and lag counters. |
| `GET /api/devices` | Enumerated SoapySDR devices and active worker summaries. |
| `POST /api/devices/add` | Open and start an additional radio worker. |
| `DELETE /api/devices/{device_id}` | Stop and remove a radio worker. |
| `POST /api/settings` | Apply hardware parameters (`center_freq`, `sample_rate`, `gain`, `gain_mode`, `antenna`, `bandwidth`, `frequency_correction`) and persist to `config.json`. |
| `GET /api/decoder/{session_id}` | One-shot JSON snapshot of the active decoder's schema and expanded widget values (debug/inspection). |

---

## 2. Shared Framing & Compression Primitives

High-rate binary streams (`/stream/fft_bin/{session_id}` and `/stream/decoder/{session_id}`) share three building blocks:

### 2.1 HTTP Streaming Gzip (`Z_SYNC_FLUSH`)

- Response headers:
  - `Content-Type: application/octet-stream`
  - `Content-Encoding: gzip`
  - `Cache-Control: no-store`
  - `X-Accel-Buffering: no` (disables reverse-proxy buffering)
- Server initializes `zlib.compressobj(level=1, wbits=31)` and flushes the gzip header immediately.
- Every frame (or batch of frames) is compressed and flushed with `zlib.Z_SYNC_FLUSH` so the browser's native HTTP decompression + `ReadableStream` delivers each frame without waiting for stream end, while retaining the LZ77 dictionary across frames.

### 2.2 SLIP Byte Stuffing (`dsp.slip_frame` / `PacketParser`)

Each packet inside the gzip stream is terminated by `0x7E` and byte-stuffed:

| Raw Byte | Escaped Sequence | Meaning |
| --- | --- | --- |
| `0x7E` | `0x7D 0x5E` | Frame delimiter (`END`, `0x7E ^ 0x20 = 0x5E`) |
| `0x7D` | `0x7D 0x5D` | Escape byte (`ESC`, `0x7D ^ 0x20 = 0x5D`) |

Empty frames (consecutive `0x7E` bytes) are ignored by `PacketParser`.

### 2.3 Delta/Varint Spectrum Encoding (`dsp.encode_spectrum_db`)

Used by both the waterfall spectrum stream and `spectrum` decoder telemetry widgets to encode a 1D dB array in **0.1 dB** integer units:

1. Input `db` is scaled by `10.0`, clamped to `[-20000, 20000]`, and rounded to `int32`.
2. **First bin**: big-endian signed `int16` (`>h`, 2 bytes, clamped to `[-32768, 32767]`), representing `bin[0] * 10`.
3. **Subsequent bins** (`delta = val[i] - val[i-1]`, clamped to `[-16383, 16383]`):
   - **Short delta** (`-64 <= delta <= 63`, bit 7 = `0`): **1 byte** `delta & 0x7F` (7-bit two's complement).
   - **Long delta** (`bit 7 = 1`): **2 bytes** `[0x80 | ((delta >> 8) & 0x7F), delta & 0xFF]` (15-bit two's complement big-endian).

On decode (`decodeSpectrumDb` in `static/app.js`), `prev` starts at `view.getInt16(0, false)` and each subsequent varint adds `delta` to `prev`, outputting `prev / 10.0`.

---

## 3. Spectrum Stream (`GET /stream/fft_bin/{session_id}`)

- **Transport**: HTTP chunked `gzip` + `SLIP` (`application/octet-stream`).
- **Rate**: Client-configured `fft_fps` (`1`–`60` fps, default `20`), only sent when `fft_enabled` is true and the ring buffer has advanced (`worker.ring.total != last_total`).

### Packet Layout (un-SLIPped)

| Offset | Size | Type | Endian | Field |
| --- | --- | --- | --- | --- |
| `0` | `8` | `float64` | Little | `hw_center` (Hz) |
| `8` | `8` | `float64` | Little | `view_center` (Hz) |
| `16` | `8` | `float64` | Little | `sample_rate` (Hz) |
| `24` | `4` | `float32` | Little | `zoom` |
| `28` | `4` | `float32` | Little | `actual_span` (Hz) |
| `32` | `N` | varint | Big (`>h` + varint) | `encode_spectrum_db(db)` |

Struct format for header: `<dddff` (32 bytes).

---

## 4. Decoder Telemetry Stream (`GET /stream/decoder/{session_id}`)

- **Transport**: On-demand HTTP chunked `gzip` + `SLIP` (`application/octet-stream`).
- **Lifecycle**: Connected only while the client has the **Decoder** panel visible. Opening the stream enables diagnostic capture on the session's `Demodulator` (`DIAG_INTERVAL = 0.08` s, max ~12.5 Hz); closing the stream disables diagnostics immediately (with a `1.5` s TTL failsafe).
- **Bandwidth model**: Static UI definitions (**schema**) are sent once per connect or schema change (`0x01`); per-frame updates (`0x02`) carry **only** slot-indexed pure binary records, skipping unchanged scalar widgets.

### 4.1 Frame Types (Byte 0)

| `frame_type` | Name | Payload (after byte 0) |
| --- | --- | --- |
| `0x00` | Keepalive | None (`1` byte packet, sent every `15` s when idle). |
| `0x01` | Schema | `[schema_uid: uint32 LE][UTF-8 JSON schema]` |
| `0x02` | Data | `[schema_uid: uint32 LE][slot record 0][slot record 1]...` |
| `0x03` | Reset | None (`1` byte packet; unknown/expired session). |

### 4.2 Schema Packet (`0x01`)

- `schema_uid`: `uint32 LE` (`zlib.crc32` over canonical schema JSON).
- JSON object fields:
  - `schema_uid`: unsigned 32-bit integer
  - `schema_id`: string `"<MODE>:<active_int>:<uid_hex>"`
  - `mode`: active mode string (e.g. `"SAM"`, `"WFM"`, `"RAW"`)
  - `title`: display title (e.g. `"SAM · Synchronous AM"`)
  - `active`: boolean (`false` when audio is stopped / idle)
  - `widgets`: ordered array (up to 256 entries), each assigned a sequential `slot` (`0..255`):
    - Common: `slot` (`0..255`), `id` (string), `type` (`"badge" | "metric" | "text" | "mltext_inc" | "meter" | "constellation" | "spectrum"`), `label` (string)
    - `metric`: `unit` (string)
    - `text`: `mono` (optional bool)
    - `mltext_inc`: `mono` (optional bool), `max_lines` (optional int)
    - `meter`: `min` (float), `max` (float)
    - `constellation`: `axes` (`[string, string]`), `ref` (optional `[[x, y], ...]` ideal grid)
    - `spectrum`: `x_min`, `x_max`, `x_unit`, `y_min`, `y_max`, `y_unit`, `markers` (optional `[{x, label, color?}]`)

### 4.3 Binary Data Packet (`0x02`)

After `[0x02][schema_uid: uint32 LE]`, the remainder of the packet is a sequence of variable-length slot records. Each record begins with `slot: uint8` (`0..255`), whose widget `type` is known from the active `0x01` schema. Unchanged `badge`, `metric`, `text`, and `meter` slots are omitted after the first frame of a schema.

#### Tone Enum (`uint8`)

| ID | Tone |
| --- | --- |
| `0` | `neutral` |
| `1` | `ok` |
| `2` | `warn` |
| `3` | `bad` |
| `4` | `info` |

#### Per-Type Binary Record Layouts (all multi-byte header fields Little-Endian)

- **`badge` / `metric`**:
  `[slot: u8][tone: u8][len: u8][value: UTF-8 (len bytes, max 255)]`
- **`text`** (and fallback for unknown types):
  `[slot: u8][len: u16 LE][value: UTF-8 (len bytes, max 65535)]`
- **`mltext_inc`** (incremental multiline text log; omitted when neither `clear` nor new delta text is pending):
  `[slot: u8][flags: u8][len: u16 LE][delta: UTF-8 (len bytes, max 65535)]`
  - `flags & 0x01 == 0`: append `delta` to the widget log (capped at `max_lines` / `16384` chars).
  - `flags & 0x01 == 1`: replace/reset the widget log with `delta` (sent on initial snapshot after `0x01` or explicit clear).
- **`meter`**:
  `[slot: u8][tone: u8][value: float32 LE][disp_len: u8][display: UTF-8 (disp_len bytes, max 255)]`
- **`constellation`**:
  `[slot: u8][scale: float32 LE][n_pts: uint16 LE][n_pts × (i: int8, q: int8)][grid: uint8][grid² × density: uint8]`
  - Each `(i, q)` pair is quantized as `round(clip((sample / scale) * 127, -127, 127))`.
  - Client reconstructs `I = i * (scale / 127.0)`, `Q = q * (scale / 127.0)`.
  - When input point count exceeds `2000`, the server fits a `grid × grid` 2D PDF (`grid = 32`, `uint8` `sqrt(pdf / peak) * 255`, row-major `gx * grid + gy`) and sends `200` representative points sampled from the PDF; otherwise `grid = 0` and no density bytes follow.
- **`spectrum`**:
  `[slot: u8][enc_len: uint16 LE][encode_spectrum_db(vals) (enc_len bytes)]`
  - Reuses the Section 2.3 varint dB encoder/decoder directly.
- **`eye`** (incremental, delta-coded):
  `[slot: u8][mode: u8][traces: uint16 LE][points: uint16 LE][payload]`
  - `mode 0`: full raw `traces × points` `int8` samples.
  - `mode 1`: full delta rows; each row is `[flags: u8][points × int8]`. `flags & 0x80` means raw row; otherwise bits `0..1` select the ideal ±85 square-wave levels and the bytes are residuals.
  - `mode 2`: incremental raw: `[shift: u8][n_new: u8][n_patch: u8]`, then `n_new` raw rows, then `n_patch × ([row: u8] + raw row)`. The client shifts old rows left by `shift`, appends new rows, then replaces patched rows.
  - `mode 3`: same incremental header, but new and patched rows use the delta-row encoding from mode 1.
  - Unchanged eye widgets are omitted entirely. Full mode is used on schema/stream start; the server chooses the smallest zlib-compressed candidate per update.
  - Eye records are throttled to **2 fps** by default (`BROWSDR_EYE_FPS`, 0.5–20). Other decoder widgets keep their normal update rate.

---

## 5. Push Streams

### 5.1 System (`GET /stream/system`)

- **Transport**: Server-Sent Events (`text/event-stream`, `Cache-Control: no-store`, `X-Accel-Buffering: no`).
- **Behavior**: Pushes `event: system` with the `/api/system` payload every `2` seconds while the System panel is open. The browser opens this stream only when the panel is visible and closes it when the panel is hidden, so there is no client-side polling.

### 5.2 State & control (`GET /stream/events/{session_id}`)

- **Transport**: Server-Sent Events (`text/event-stream`, `Cache-Control: no-store`, `X-Accel-Buffering: no`).
- **Behavior**: Replaces status/session polling. Pushes an `event: state` JSON payload whenever the non-volatile state fingerprint changes (`SDRWorker.notify_state()` / `WorkerManager.notify_state()`), coalescing bursts over `30` ms and sending a `: keepalive` SSE comment every `15` s (which also refreshes `client.touch()`).
- **Events**:
  - `event: state` — `{"status": <device status dict>, "session": <session dict>}`
    - Fingerprint ignores volatile counters (`samples_seen`, `audio_ptr_lag`, `pilot`, `agc`, `demod_freq`, `offset`) so steady streaming does not emit spurious events.
  - `event: reset` — `{"reason":"unknown_session"}` when the session is missing/expired; client re-registers via `GET /register` and re-establishes streams.

---

## 6. Audio & Lossless IQ Streams

All audio endpoints stream live blocks produced by `Demodulator.process()` (and optional `WienerDenoiser`), snapping `audio_ptr` to the live edge (`0.08` s behind `ring.total`) on connect or device switch.

| Endpoint | Content-Type | Format |
| --- | --- | --- |
| `GET /audio/{session_id}.mp3` | `audio/mpeg` | 48 kHz 2-channel MP3 encoded via `libsndfile` (`mono` modes duplicate L=R). |
| `GET /audio/{session_id}.pcm` | `application/octet-stream` | Raw interleaved `s16le` (`int16` little-endian), 2 channels (`I=L`, `Q=R` in `RAW` mode). Rate advertised in `X-Audio-Sample-Rate`, `X-Audio-Channels: 2`, `X-Audio-Format: s16le`. |
| `GET /audio/{session_id}.wav` | `audio/wav` | Identical to `.pcm` preceded by a 44-byte streaming `RIFF`/`WAVE` header (`<4sI4s4sIHHIIHH4sI`) with `0xFFFFFFFF` chunk/data sizes. |
