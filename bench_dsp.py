#!/usr/bin/env python3
"""Offline DSP benchmark for browSDR.

Run with the project venv, e.g.::

    .venv/bin/python bench_dsp.py
    .venv/bin/python bench_dsp.py --quick
    .venv/bin/python bench_dsp.py --json > dsp.json

It measures the CPU-side paths only; no radio hardware is opened.
"""
from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import platform
import statistics
import time

import numpy as np

import dsp


DEMOD_RATES = (250e3, 1.024e6, 2.048e6, 2.56e6, 2.88e6, 3.2e6, 5e6, 8e6,
               10e6, 20e6, 30.72e6, 40e6, 61.44e6, 80e6)


class _Ring:
    """Minimal ring buffer with the interface SpectrumAnalyzer expects."""

    def __init__(self, capacity: int):
        self.cap = int(capacity)
        self.buf = np.zeros(self.cap, np.complex64)
        self.total = 0
        self.oldest = 0

    def write(self, data: np.ndarray) -> None:
        n = min(int(data.size), self.cap)
        if n <= 0:
            return
        idx = (self.total + np.arange(n)) % self.cap
        self.buf[idx] = data[-n:]
        self.total += n
        self.oldest = max(0, self.total - self.cap)

    def read(self, start: int, n: int):
        start = max(int(start), self.oldest)
        n = max(0, min(int(n), self.total - start))
        if n == 0:
            return np.zeros(0, np.complex64), 0
        return self.buf[(start + np.arange(n)) % self.cap], 0

    def latest(self, n: int):
        n = max(0, min(int(n), self.total))
        return self.read(self.total - n, n)


def _time_calls(fn, target: float, max_reps: int = 5000) -> list[float]:
    for _ in range(3):                     # warm-up: JIT, filters, FFTW plans
        fn()
    times: list[float] = []
    deadline = time.perf_counter() + target
    while len(times) < max_reps and time.perf_counter() < deadline:
        started = time.perf_counter()
        fn()
        times.append(time.perf_counter() - started)
    return times


def _median_ms(times: list[float]) -> float:
    return statistics.median(times) * 1e3


def _fmt(value: float, digits: int = 2) -> str:
    if value >= 1000:
        return f"{value:,.0f}"
    return f"{value:.{digits}f}"


def _rate_label(rate: float) -> str:
    return f"{rate / 1e6:g}M" if rate >= 1e6 else f"{rate / 1e3:g}k"


def _add(results: list[dict], section: str, name: str, ms: float, **extra) -> None:
    row = {"section": section, "name": name, "ms": round(ms, 4)}
    row.update({k: round(v, 4) if isinstance(v, float) else v for k, v in extra.items()})
    results.append(row)


def bench_fft(results: list[dict], quick: bool) -> None:
    rng = np.random.default_rng(1234)
    target = 0.12 if quick else 0.35
    print("\nFFT")
    print(f"  {'size':>9}  {'ms/call':>10}  {'Msamp/s':>10}")
    for size in (4096, 16384, 65536, 262144):
        x = (rng.standard_normal(size) + 1j * rng.standard_normal(size)).astype(np.complex64)
        times = _time_calls(lambda: dsp.fft_1d(x), target, max_reps=2000)
        ms = _median_ms(times)
        msps = size / ms / 1e3
        print(f"  {size:9d}  {ms:10.3f}  {_fmt(msps):>10}")
        _add(results, "fft", f"{size}", ms, msps=msps, size=size)


def bench_spectrum(results: list[dict], quick: bool) -> None:
    fs = 2.048e6
    width = 1024
    rng = np.random.default_rng(2345)
    target = 0.15 if quick else 0.4

    print(f"\nSpectrum - stateless (fs={fs / 1e6:.3f} MS/s, width={width})")
    print(f"  {'zoom':>6}  {'ms/frame':>10}  {'frames/s':>10}")
    for zoom in (1.0, 4.0, 16.0):
        n_in = dsp.SpectrumAnalyzer.input_size(width, zoom)
        seg = (rng.standard_normal(n_in) + 1j * rng.standard_normal(n_in)).astype(np.complex64)
        sa = dsp.SpectrumAnalyzer(fs)
        times = _time_calls(lambda: sa.compute(seg, width, zoom, 0.0), target, max_reps=3000)
        ms = _median_ms(times)
        fps = 1e3 / ms
        print(f"  {zoom:6.0f}  {ms:10.3f}  {_fmt(fps):>10}")
        _add(results, "spectrum-stateless", f"zoom={zoom:g}", ms, fps=fps, width=width)

    print(f"\nSpectrum - incremental ring (fs={fs / 1e6:.3f} MS/s, width={width})")
    print(f"  {'zoom':>6}  {'new/block':>10}  {'ms/frame':>10}  {'frames/s':>10}")
    for zoom in (4.0, 16.0):
        n_in = dsp.SpectrumAnalyzer.input_size(width, zoom)
        cap = max(n_in * 4, 1 << 17)
        ring = _Ring(cap)
        ring.write((rng.standard_normal(cap) + 1j * rng.standard_normal(cap)).astype(np.complex64))
        sa = dsp.SpectrumAnalyzer(fs)
        sa.compute_from_ring(ring, width, zoom, 0.0)          # prime incremental state
        chunk = max(256, n_in // 8)

        def step() -> None:
            ring.write((rng.standard_normal(chunk) + 1j * rng.standard_normal(chunk)).astype(np.complex64))
            sa.compute_from_ring(ring, width, zoom, 0.0)

        times = _time_calls(step, target, max_reps=3000)
        ms = _median_ms(times)
        fps = 1e3 / ms
        print(f"  {zoom:6.0f}  {chunk:10d}  {ms:10.3f}  {_fmt(fps):>10}")
        _add(results, "spectrum-ring", f"zoom={zoom:g}", ms, fps=fps,
             width=width, chunk=chunk)


def bench_demod(results: list[dict], quick: bool, rates: list[float]) -> None:
    rng = np.random.default_rng(3456)
    target = 0.1 if quick else 0.25
    block_seconds = 0.02
    modes = (
        ("AM", 10_000.0),
        ("NFM", 12_500.0),
        ("WFM", 200_000.0),
        ("USB", 3_000.0),
        ("LSB", 3_000.0),
        ("CW", 500.0),
    )
    samples: dict[tuple[str, float], tuple[float, float, float]] = {}

    for fs in rates:
        block = max(1024, int(fs * block_seconds))
        t = np.arange(block) / fs
        x = (0.35 * np.exp(2j * np.pi * 1e3 * t)
             + 0.02 * (rng.standard_normal(block) + 1j * rng.standard_normal(block))).astype(np.complex64)
        for mode, bw in modes:
            dem = dsp.Demodulator(fs)
            try:
                dem.configure(mode, bw, 0.0)
                times = _time_calls(lambda: dem.process(x), target, max_reps=1000)
                ms = _median_ms(times)
                msps = block / ms / 1e3
                realtime = msps * 1e6 / fs
            finally:
                dem.close()
            samples[(mode, fs)] = (ms, msps, realtime)
            _add(results, "demod", mode, ms, msps=msps, realtime=realtime,
                 bw=bw, rate=fs, block=block)

    print(f"\nDemodulator realtime (block={block_seconds * 1e3:.0f} ms)")
    for start in range(0, len(rates), 7):
        chunk = rates[start:start + 7]
        print("  mode  " + "".join(f"{_rate_label(fs):>10}" for fs in chunk))
        for mode, _ in modes:
            cells = []
            for fs in chunk:
                rt = samples[(mode, fs)][2]
                cells.append(f"{rt:9.2f}x")
            print(f"  {mode:>5} " + "".join(cells))
        if start + 7 < len(rates):
            print()

    print(f"\nDemodulator time per {block_seconds * 1e3:.0f} ms block (ms)")
    for start in range(0, len(rates), 7):
        chunk = rates[start:start + 7]
        print("  mode  " + "".join(f"{_rate_label(fs):>10}" for fs in chunk))
        for mode, _ in modes:
            cells = []
            for fs in chunk:
                ms = samples[(mode, fs)][0]
                cells.append(f"{ms:10.3f}")
            print(f"  {mode:>5} " + "".join(cells))
        if start + 7 < len(rates):
            print()


def bench_denoise(results: list[dict], quick: bool) -> None:
    rng = np.random.default_rng(4567)
    fs = 48_000
    block = int(fs * 0.1)
    x = (0.05 * rng.standard_normal(block)).astype(np.float32)
    den = dsp.WienerDenoiser(fs)
    target = 0.2 if quick else 0.5
    times = _time_calls(lambda: den.process(x), target, max_reps=3000)
    ms = _median_ms(times)
    msps = block / ms / 1e3
    realtime = msps * 1e6 / fs
    print(f"\nWiener denoiser (fs={fs / 1e3:.0f} kHz, block={block / fs * 1e3:.0f} ms)")
    print(f"  {'ms/block':>10}  {'Msamp/s':>10}  {'x realtime':>11}")
    print(f"  {ms:10.3f}  {_fmt(msps):>10}  {realtime:10.2f}x")
    _add(results, "denoise", "mono", ms, msps=msps, realtime=realtime)


def _header(rates: list[float], wfm_iir: bool) -> None:
    print("browSDR DSP benchmark")
    print(f"  Python   : {platform.python_version()}")
    print(f"  NumPy    : {np.__version__}")
    print(f"  FFTW     : {'yes' if dsp.FFTW_AVAILABLE else 'no'}")
    print(f"  CPU      : {os.cpu_count()} logical cores")
    print(f"  demod    : {', '.join(_rate_label(fs) for fs in rates)}")
    print(f"  WFM IIR  : {'on' if wfm_iir else 'off'}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Benchmark browSDR offline DSP paths.")
    parser.add_argument("--quick", action="store_true", help="shorter, less stable run")
    parser.add_argument("--sample-rate", type=float, default=None,
                        help="benchmark only this demod rate (default: all built-in rates)")
    parser.add_argument("--json", action="store_true", help="emit JSON instead of tables")
    parser.add_argument("--wfm-iir", action="store_true",
                        help="benchmark the opt-in IIR WFM decimator")
    parser.add_argument("--wfm-iir-min-fs", type=float, default=20e6,
                        help="minimum sample rate for --wfm-iir (default: 20000000)")
    args = parser.parse_args()

    if args.wfm_iir:
        os.environ["BROWSDR_WFM_IIR"] = "1"
    os.environ["BROWSDR_WFM_IIR_MIN_FS"] = str(args.wfm_iir_min_fs)

    rates = [args.sample_rate] if args.sample_rate else list(DEMOD_RATES)
    results: list[dict] = []
    if not args.json:
        _header(rates, args.wfm_iir)

    sink = contextlib.redirect_stdout(io.StringIO()) if args.json else contextlib.nullcontext()
    with sink:
        bench_fft(results, args.quick)
        bench_spectrum(results, args.quick)
        bench_demod(results, args.quick, rates)
        bench_denoise(results, args.quick)

    if args.json:
        print(json.dumps({"demod_rates": rates, "quick": args.quick,
                          "wfm_iir": args.wfm_iir, "results": results}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
