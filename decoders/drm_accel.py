"""DRM-specific Numba kernels with transparent NumPy fallbacks.

The DRM receiver is dominated by three pure-Python/numpy hot spots: the soft
Viterbi decoder of the convolutional code, the convolutional *encoder* that is
used to measure the BER, and the blind QAM classification of the MSC cells.
All three are trivially data parallel, so the kernels here are JIT compiled when
Numba is available and fall back to the original vectorised NumPy code (or a
plain loop) otherwise.
"""

from __future__ import annotations

import math
from functools import lru_cache
from typing import List, Optional, Sequence, Tuple

import numpy as np

from ._accel import NUMBA_AVAILABLE, _njit

__all__ = [
    "NUMBA_AVAILABLE",
    "viterbi_decode",
    "conv_encode_steps",
    "step_layout",
    "interleaver_table",
    "prbs",
    "qam_log_likelihood",
    "qam_best_ll",
]


# ---------------------------------------------------------------------------
# Viterbi decoder (butterfly on 64 states, 4 soft bits per step)
# ---------------------------------------------------------------------------


def _viterbi_py(
    steps: np.ndarray,
    sign0: np.ndarray,
    sign1: np.ndarray,
    p0: np.ndarray,
    p1: np.ndarray,
) -> Tuple[np.ndarray, float]:
    """Reference implementation (also the NumPy fallback)."""
    n_steps = steps.shape[0]
    bm0 = steps @ sign0.T                     # (n_steps, 64)
    bm1 = steps @ sign1.T
    pm = np.full(64, -1e18)
    pm[0] = 0.0
    dec = np.zeros((n_steps, 64), dtype=np.uint8)
    for i in range(n_steps):
        c0 = pm[p0] + bm0[i]
        c1 = pm[p1] + bm1[i]
        take1 = c1 > c0
        pm = np.where(take1, c1, c0)
        dec[i] = take1
    bits = np.zeros(n_steps, dtype=np.uint8)
    state = 0
    for i in range(n_steps - 1, -1, -1):
        b = int(dec[i, state])
        bits[i] = state & 1
        state = (state >> 1) | (b << 5)
    return bits, float(pm[0] / max(np.abs(steps).sum(), 1e-12))


if NUMBA_AVAILABLE:

    @_njit
    def _viterbi_nb(
        steps: np.ndarray,
        sign0: np.ndarray,
        sign1: np.ndarray,
        p0: np.ndarray,
        p1: np.ndarray,
    ) -> Tuple[np.ndarray, float]:
        n_steps = steps.shape[0]
        n_states = sign0.shape[0]
        dec = np.zeros((n_steps, n_states), dtype=np.uint8)
        pm = np.empty(n_states, dtype=np.float64)
        newpm = np.empty(n_states, dtype=np.float64)
        for s in range(n_states):
            pm[s] = -1e18
        pm[0] = 0.0
        for i in range(n_steps):
            v0 = steps[i, 0]
            v1 = steps[i, 1]
            v2 = steps[i, 2]
            v3 = steps[i, 3]
            for s in range(n_states):
                bm0 = sign0[s, 0] * v0 + sign0[s, 1] * v1 + sign0[s, 2] * v2 + sign0[s, 3] * v3
                bm1 = sign1[s, 0] * v0 + sign1[s, 1] * v1 + sign1[s, 2] * v2 + sign1[s, 3] * v3
                c0 = pm[p0[s]] + bm0
                c1 = pm[p1[s]] + bm1
                if c1 > c0:
                    newpm[s] = c1
                    dec[i, s] = 1
                else:
                    newpm[s] = c0
                    dec[i, s] = 0
            for s in range(n_states):
                pm[s] = newpm[s]
        total = 0.0
        for i in range(n_steps):
            for j in range(4):
                total += abs(steps[i, j])
        bits = np.zeros(n_steps, dtype=np.uint8)
        state = 0
        for i in range(n_steps - 1, -1, -1):
            b = int(dec[i, state])
            bits[i] = state & 1
            state = (state >> 1) | (b << 5)
        return bits, float(pm[0] / max(total, 1e-12))


def viterbi_decode(
    steps: np.ndarray,
    sign0: np.ndarray,
    sign1: np.ndarray,
    p0: np.ndarray,
    p1: np.ndarray,
) -> Tuple[np.ndarray, float]:
    """Soft Viterbi over a depunctured ``(n_steps, 4)`` matrix, tail-biting to state 0."""
    if NUMBA_AVAILABLE:
        return _viterbi_nb(
            np.ascontiguousarray(steps, dtype=np.float64), sign0, sign1, p0, p1
        )
    return _viterbi_py(steps, sign0, sign1, p0, p1)


# ---------------------------------------------------------------------------
# Convolutional encoder (punctured) used for the BER estimate
# ---------------------------------------------------------------------------


@lru_cache(maxsize=32)
def step_layout(types: Tuple[int, ...], pp_out: Tuple[Tuple[int, ...], ...]) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Flatten ``types`` into ``(out_index, step_start, step_len)`` arrays."""
    idx: List[int] = []
    starts: List[int] = []
    lens: List[int] = []
    for i, t in enumerate(types):
        starts.append(len(idx))
        outs = pp_out[t]
        lens.append(len(outs))
        idx.extend(outs)
    return (
        np.asarray(idx, dtype=np.int64),
        np.asarray(starts, dtype=np.int64),
        np.asarray(lens, dtype=np.int64),
    )


def _conv_encode_py(
    data: np.ndarray, gen: np.ndarray, parity: np.ndarray, out_j: np.ndarray,
    starts: np.ndarray, lens: np.ndarray,
) -> np.ndarray:
    out = np.empty(out_j.size, dtype=np.uint8)
    sr = 0
    pos = 0
    for i in range(starts.size):
        sr = ((sr << 1) | int(data[i])) & 0x7F
        for k in range(starts[i], starts[i] + lens[i]):
            out[pos] = parity[sr & gen[out_j[k]]]
            pos += 1
    return out


if NUMBA_AVAILABLE:

    @_njit
    def _conv_encode_nb(
        data: np.ndarray, gen: np.ndarray, parity: np.ndarray, out_j: np.ndarray,
        starts: np.ndarray, lens: np.ndarray,
    ) -> np.ndarray:
        out = np.empty(out_j.size, dtype=np.uint8)
        sr = 0
        pos = 0
        for i in range(starts.size):
            sr = ((sr << 1) | data[i]) & 0x7F
            for k in range(starts[i], starts[i] + lens[i]):
                out[pos] = parity[sr & gen[out_j[k]]]
                pos += 1
        return out


def conv_encode_steps(
    data: np.ndarray, gen: np.ndarray, parity: np.ndarray, out_j: np.ndarray,
    starts: np.ndarray, lens: np.ndarray,
) -> np.ndarray:
    """Punctured convolutional encoding of ``data`` following the flattened layout."""
    if NUMBA_AVAILABLE:
        return _conv_encode_nb(
            np.ascontiguousarray(data, dtype=np.uint8), gen, parity, out_j, starts, lens
        )
    return _conv_encode_py(data, gen, parity, out_j, starts, lens)


# ---------------------------------------------------------------------------
# Bit interleaver and energy-dispersal PRBS (built once per size)
# ---------------------------------------------------------------------------


def _interleaver_py(n: int, t0: int) -> np.ndarray:
    s = 1 << int(np.floor(np.log2(n)) + 1)
    q = s // 4 - 1
    pi = np.zeros(n, dtype=np.int64)
    for i in range(1, n):
        v = (t0 * pi[i - 1] + q) % s
        while v >= n:
            v = (t0 * v + q) % s
        pi[i] = v
    return pi


if NUMBA_AVAILABLE:

    @_njit
    def _interleaver_nb(n: int, t0: int) -> np.ndarray:
        s = 1 << (int(np.floor(np.log2(n))) + 1)
        q = s // 4 - 1
        pi = np.zeros(n, dtype=np.int64)
        for i in range(1, n):
            v = (t0 * pi[i - 1] + q) % s
            while v >= n:
                v = (t0 * v + q) % s
            pi[i] = v
        return pi


@lru_cache(maxsize=64)
def interleaver_table(n: int, t0: int) -> np.ndarray:
    """Block interleaver permutation, memoised (it only depends on ``(n, t0)``)."""
    pi = _interleaver_nb(n, t0) if NUMBA_AVAILABLE else _interleaver_py(n, t0)
    pi.flags.writeable = False
    return pi


def _prbs_py(n: int) -> np.ndarray:
    reg = 0x1FF
    out = np.empty(n, dtype=np.uint8)
    for i in range(n):
        bit = ((reg >> 4) ^ (reg >> 8)) & 1
        reg = ((reg << 1) | bit) & 0x1FF
        out[i] = bit
    return out


if NUMBA_AVAILABLE:

    @_njit
    def _prbs_nb(n: int) -> np.ndarray:
        reg = 0x1FF
        out = np.empty(n, dtype=np.uint8)
        for i in range(n):
            bit = ((reg >> 4) ^ (reg >> 8)) & 1
            reg = ((reg << 1) | bit) & 0x1FF
            out[i] = bit
        return out


@lru_cache(maxsize=64)
def prbs(n: int) -> np.ndarray:
    """Energy-dispersal sequence of length ``n``, memoised and read-only."""
    out = _prbs_nb(n) if NUMBA_AVAILABLE else _prbs_py(n)
    out.flags.writeable = False
    return out


# ---------------------------------------------------------------------------
# Blind QAM classification (mean log-likelihood of a square grid)
# ---------------------------------------------------------------------------


def _qam_ll_py(re: np.ndarray, im: np.ndarray, levels: np.ndarray, var: float) -> float:
    """Mean log-likelihood of the square grid ``levels x levels`` at variance ``var``."""
    dr = (re[:, None] - levels[None, :]) ** 2
    di = (im[:, None] - levels[None, :]) ** 2
    # exp(-(a+b)/v) factorises, so the 2-D mean is the product of the two 1-D means
    lr = np.log(np.exp(-dr / var).mean(axis=1) + 1e-300)
    li = np.log(np.exp(-di / var).mean(axis=1) + 1e-300)
    return float(np.mean(lr + li)) - math.log(math.pi * var)


if NUMBA_AVAILABLE:

    @_njit
    def _qam_ll_nb(re: np.ndarray, im: np.ndarray, levels: np.ndarray, var: float) -> float:
        n = re.size
        nl = levels.size
        inv = 1.0 / var
        acc = 0.0
        for i in range(n):
            mr = -1e18
            for j in range(nl):
                d = re[i] - levels[j]
                t = -d * d * inv
                if t > mr:
                    mr = t
            sr = 0.0
            for j in range(nl):
                d = re[i] - levels[j]
                sr += math.exp(-d * d * inv - mr)
            mi = -1e18
            for j in range(nl):
                d = im[i] - levels[j]
                t = -d * d * inv
                if t > mi:
                    mi = t
            si = 0.0
            for j in range(nl):
                d = im[i] - levels[j]
                si += math.exp(-d * d * inv - mi)
            acc += mr + math.log(sr / nl) + mi + math.log(si / nl)
        return acc / n - math.log(math.pi * var)


def qam_log_likelihood(re: np.ndarray, im: np.ndarray, levels: np.ndarray, var: float) -> float:
    """Mean log-likelihood of unit-power cells against a square QAM grid."""
    if NUMBA_AVAILABLE:
        return float(_qam_ll_nb(re, im, np.ascontiguousarray(levels, dtype=np.float64), float(var)))
    return _qam_ll_py(re, im, levels, var)


if NUMBA_AVAILABLE:

    @_njit
    def _qam_best_nb(
        re: np.ndarray, im: np.ndarray, levels: np.ndarray, variances: np.ndarray
    ) -> Tuple[float, float]:
        n = re.size
        nl = levels.size
        nv = variances.size
        best = -1e18
        best_var = variances[0]
        for k in range(nv):
            var = variances[k]
            inv = 1.0 / var
            acc = 0.0
            for i in range(n):
                mr = -1e18
                for j in range(nl):
                    d = re[i] - levels[j]
                    t = -d * d * inv
                    if t > mr:
                        mr = t
                sr = 0.0
                for j in range(nl):
                    d = re[i] - levels[j]
                    sr += math.exp(-d * d * inv - mr)
                mi = -1e18
                for j in range(nl):
                    d = im[i] - levels[j]
                    t = -d * d * inv
                    if t > mi:
                        mi = t
                si = 0.0
                for j in range(nl):
                    d = im[i] - levels[j]
                    si += math.exp(-d * d * inv - mi)
                acc += mr + math.log(sr / nl) + mi + math.log(si / nl)
            ll = acc / n - math.log(math.pi * var)
            if ll > best:
                best = ll
                best_var = var
        return best, best_var


def qam_best_ll(
    re: np.ndarray, im: np.ndarray, levels: np.ndarray, variances: np.ndarray
) -> Tuple[float, float]:
    """Best mean log-likelihood of the grid over the noise-variance candidates.

    The variance is found in two stages (a coarse sweep plus a local refinement)
    because the likelihood is smooth in ``log(var)``; that needs 14 kernel passes
    instead of 28 while giving the same maximum to within a fraction of a dB.
    """
    lv = np.ascontiguousarray(levels, dtype=np.float64)
    vars_all = np.ascontiguousarray(variances, dtype=np.float64)
    coarse = np.ascontiguousarray(vars_all[::3])
    best, best_var = _qam_grid_best(re, im, lv, coarse)
    n = vars_all.size
    if n > 1:
        i = int(np.searchsorted(vars_all, best_var))
        lo = vars_all[max(0, i - 3)]
        hi = vars_all[min(n - 1, i + 3)]
        if hi > lo:
            fine = np.geomspace(lo, hi, 5)
            ll2, var2 = _qam_grid_best(re, im, lv, np.ascontiguousarray(fine))
            if ll2 > best:
                best, best_var = ll2, var2
    return float(best), float(best_var)


def _qam_grid_best(
    re: np.ndarray, im: np.ndarray, levels: np.ndarray, variances: np.ndarray
) -> Tuple[float, float]:
    if NUMBA_AVAILABLE:
        return _qam_best_nb(re, im, levels, variances)
    best, best_var = -1e18, float(variances[0])
    for var in variances:
        ll = _qam_ll_py(re, im, levels, float(var))
        if ll > best:
            best, best_var = ll, float(var)
    return float(best), best_var
