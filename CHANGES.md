# Changes

## Round 2
- **Hot plug** (`sdr_worker.py`, `soapy.py`): works without a device at start, detects
  unplug (10 stream errors or 5 s without samples), closes the device safely,
  reopens on replug with the last-used settings, rebinds sessions. One stop
  event per hardware thread so a thread stuck in a dead driver never resumes.
  `/api/status` gains `state`, `connected`, `reconnects`.
- **Auto recentring**: if the demod filter (USB `f..f+bw`, LSB `f-bw..f`, others
  `f+-bw/2`) is not completely inside `centre +/- analog_bw/2` the hardware
  centre moves; channel lands off the DC spike on the side it came from.
  Config: `auto_retune`, `auto_retune_offset`. The frontend's old
  `0.45 * sample_rate` rule was removed (server owns it); the centre input
  follows server retunes.
- Port in `main.py` back to **8073** (README/service still pass 8001 on the
  uvicorn command line).
- Hardware thread re-reads `_hw_buf` after a sample-rate change; client
  rebinding iterates over a copy of the dict (race noted in review).
- SoapySource reports the rate/centre the driver actually granted.
- Tests: hot plug + retune in `tests/test_worker.py`; gesture test updated.

# Round 1 (review fixes)

## Bug fixes
- **Session expiry while listening**: audio/FFT streams now refresh `last_seen`
  (`SDRWorker.get_fft` / `demodulate_audio`), so an active listener is no longer
  dropped after 15 min without touching a control. The MP3 loop no longer spins
  at 5 ms for an unknown session.
- **`/api/status` no longer touches the driver lock**: `SoapySource.describe()`
  returns a cached description, refreshed in the hardware thread after each
  applied command. No event-loop stalls, no per-poll leak from `describe()`.
- **`/control` hardened**: only known session settings are accepted, values are
  type-checked and clamped, mode is validated against `dsp.MODES`. Previously
  any attribute (`demod`, `lock`, `audio_ptr`, ...) could be overwritten, and a
  `"session_id"` key raised a TypeError (500). Bad JSON / non-object / bad
  numbers now return 400.
- **IIR `Decimator` rate drift**: `y[::factor]` restarted the decimation phase on
  every block, adding an extra sample per block boundary (output rate was off by
  ~0.2 % for wide channels). The phase is now carried across blocks.
- **RAW mode**: returned flat interleaved IQ (played as mono by the MP3 stream)
  at the un-resampled channel rate. It now applies the bandwidth filter,
  resamples exactly to 48 kHz and returns an `(n, 2)` block.
- `main.py` `__main__` port 8073 -> 8001 (matches README / service).

## Tests
- `tests/test_dsp.py`: fixed stale `out_rate` / `stereo` assertions; the whole
  suite (it was aborting at `test_raw_iq`) now runs and passes.
- `tests/test_worker.py` (new): whitelist/coercion and session keep-alive with a
  fake source, no hardware needed.

## Not done yet (from the review)
Auth for hardware/settings endpoints, session cap, SoapySDR memory frees,
spectrum
time-table cache, lifespan handlers, un-ignoring `tests/` in `.gitignore`.
