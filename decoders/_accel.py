"""Optional Numba JIT kernels with transparent NumPy/SciPy fallbacks."""

from __future__ import annotations

import os
from typing import Optional, Tuple

import numpy as np
from scipy import signal

_DISABLE = os.environ.get("BROWSDR_NO_NUMBA", "").strip().lower() in ("1", "true", "yes")

try:  # pragma: no cover - depends on host environment
    if _DISABLE:
        raise ImportError("disabled by BROWSDR_NO_NUMBA")
    import numba as _nb

    NUMBA_AVAILABLE = True
except Exception:  # noqa: BLE001
    _nb = None
    NUMBA_AVAILABLE = False


def _njit(fn=None, *, cache: bool = True, fastmath: bool = True):
    """Apply ``numba.njit`` when available, otherwise return ``fn`` unchanged."""
    if not NUMBA_AVAILABLE:
        return fn if fn is not None else (lambda f: f)

    def wrap(func):
        try:
            return _nb.njit(cache=cache, fastmath=fastmath)(func)
        except Exception:  # noqa: BLE001 - e.g. read-only cache dir
            return _nb.njit(cache=False, fastmath=fastmath)(func)

    return wrap(fn) if fn is not None else wrap


if NUMBA_AVAILABLE:

    @_njit
    def _fir_decim_c64_nb(
        hist: np.ndarray,
        x: np.ndarray,
        taps_rev: np.ndarray,
        decim: int,
        i_first: int,
        n_out: int,
        hist_len: int,
    ) -> np.ndarray:
        nt = taps_rev.size
        out = np.empty(n_out, dtype=np.complex64)
        for k in range(n_out):
            idx = i_first * decim + k * decim
            base = idx - nt + 1
            re = np.float32(0.0)
            im = np.float32(0.0)
            if base >= hist_len:
                x_base = base - hist_len
                for j in range(nt):
                    v = x[x_base + j]
                    t = taps_rev[j]
                    re += v.real * t
                    im += v.imag * t
            else:
                for j in range(nt):
                    p = base + j
                    v = hist[p] if p < hist_len else x[p - hist_len]
                    t = taps_rev[j]
                    re += v.real * t
                    im += v.imag * t
            out[k] = np.complex64(re + 1j * im)
        return out

    @_njit
    def _sosfilt_f32_nb(sos: np.ndarray, x: np.ndarray, zi: np.ndarray) -> np.ndarray:
        n_sec = sos.shape[0]
        n = x.size
        y = np.empty(n, dtype=np.float32)
        for i in range(n):
            v = np.float32(x[i])
            for s in range(n_sec):
                b0 = sos[s, 0]
                b1 = sos[s, 1]
                b2 = sos[s, 2]
                a1 = sos[s, 4]
                a2 = sos[s, 5]
                out_s = b0 * v + zi[s, 0]
                zi[s, 0] = b1 * v - a1 * out_s + zi[s, 1]
                zi[s, 1] = b2 * v - a2 * out_s
                v = out_s
            y[i] = v
        return y

    @_njit
    def _sosfilt_c64_nb(sos: np.ndarray, x: np.ndarray, zi: np.ndarray) -> np.ndarray:
        n_sec = sos.shape[0]
        n = x.size
        y = np.empty(n, dtype=np.complex64)
        for i in range(n):
            vr = x[i].real
            vi = x[i].imag
            for s in range(n_sec):
                b0 = sos[s, 0]
                b1 = sos[s, 1]
                b2 = sos[s, 2]
                a1 = sos[s, 4]
                a2 = sos[s, 5]
                z0r = zi[s, 0].real
                z0i = zi[s, 0].imag
                z1r = zi[s, 1].real
                z1i = zi[s, 1].imag
                or_ = b0 * vr + z0r
                oi_ = b0 * vi + z0i
                n0r = b1 * vr - a1 * or_ + z1r
                n0i = b1 * vi - a1 * oi_ + z1i
                n1r = b2 * vr - a2 * or_
                n1i = b2 * vi - a2 * oi_
                zi[s, 0] = np.complex64(n0r + 1j * n0i)
                zi[s, 1] = np.complex64(n1r + 1j * n1i)
                vr = or_
                vi = oi_
            y[i] = np.complex64(vr + 1j * vi)
        return y

    @_njit
    def _nco_mul_c64_nb(
        x: np.ndarray, table: np.ndarray, state: np.complex64
    ) -> np.ndarray:
        n = x.size
        out = np.empty(n, dtype=np.complex64)
        sr = state.real
        si = state.imag
        for i in range(n):
            xr = x[i].real
            xi = x[i].imag
            tr = table[i].real
            ti = table[i].imag
            cr = tr * sr - ti * si
            ci = tr * si + ti * sr
            out[i] = np.complex64((xr * cr - xi * ci) + 1j * (xr * ci + xi * cr))
        return out

    @_njit
    def _nco_mul_r2c_nb(
        x: np.ndarray, table: np.ndarray, state: np.complex64
    ) -> np.ndarray:
        n = x.size
        out = np.empty(n, dtype=np.complex64)
        sr = state.real
        si = state.imag
        for i in range(n):
            xv = np.float32(x[i])
            tr = table[i].real
            ti = table[i].imag
            cr = tr * sr - ti * si
            ci = tr * si + ti * sr
            out[i] = np.complex64((xv * cr) + 1j * (xv * ci))
        return out

    @_njit
    def _nco_mul_tiled_c64_nb(
        x: np.ndarray, tile: np.ndarray, state: np.complex64, tile_step: np.complex64
    ) -> np.ndarray:
        n = x.size
        out = np.empty(n, dtype=np.complex64)
        tl = tile.size
        sr = np.float32(state.real)
        si = np.float32(state.imag)
        tsr = np.float32(tile_step.real)
        tsi = np.float32(tile_step.imag)
        pos = 0
        while pos < n:
            end = pos + tl
            if end > n:
                end = n
            cnt = end - pos
            for j in range(cnt):
                v = x[pos + j]
                t = tile[j]
                cr = t.real * sr - t.imag * si
                ci = t.real * si + t.imag * sr
                out[pos + j] = np.complex64((v.real * cr - v.imag * ci) + 1j * (v.real * ci + v.imag * cr))
            pos = end
            if pos < n:
                nsr = sr * tsr - si * tsi
                nsi = sr * tsi + si * tsr
                inv_mag = np.float32(1.0) / np.sqrt(nsr * nsr + nsi * nsi)
                sr = nsr * inv_mag
                si = nsi * inv_mag
        return out

    @_njit
    def _nco_mul_tiled_r2c_nb(
        x: np.ndarray, tile: np.ndarray, state: np.complex64, tile_step: np.complex64
    ) -> np.ndarray:
        n = x.size
        out = np.empty(n, dtype=np.complex64)
        tl = tile.size
        sr = np.float32(state.real)
        si = np.float32(state.imag)
        tsr = np.float32(tile_step.real)
        tsi = np.float32(tile_step.imag)
        pos = 0
        while pos < n:
            end = pos + tl
            if end > n:
                end = n
            cnt = end - pos
            for j in range(cnt):
                xv = np.float32(x[pos + j])
                t = tile[j]
                cr = t.real * sr - t.imag * si
                ci = t.real * si + t.imag * sr
                out[pos + j] = np.complex64((xv * cr) + 1j * (xv * ci))
            pos = end
            if pos < n:
                nsr = sr * tsr - si * tsi
                nsi = sr * tsi + si * tsr
                inv_mag = np.float32(1.0) / np.sqrt(nsr * nsr + nsi * nsi)
                sr = nsr * inv_mag
                si = nsi * inv_mag
        return out

    @_njit
    def _bp_fir_decim_c64_nb(
        hist: np.ndarray,
        x: np.ndarray,
        taps_r: np.ndarray,
        taps_i: np.ndarray,
        decim: int,
        i_first: int,
        n_out: int,
        hist_len: int,
        tile: np.ndarray,
        state: np.complex64,
        tile_step: np.complex64,
    ) -> np.ndarray:
        nt = taps_r.size
        out = np.empty(n_out, dtype=np.complex64)
        tl = tile.size
        sr = np.float32(state.real)
        si = np.float32(state.imag)
        tsr = np.float32(tile_step.real)
        tsi = np.float32(tile_step.imag)

        # Split border outputs (reading hist+x) from interior outputs (pure x).
        start_idx = i_first * decim - nt + 1
        if start_idx >= hist_len:
            k_split = 0
        else:
            need = hist_len - start_idx
            k_split = (need + decim - 1) // decim
            if k_split > n_out:
                k_split = n_out

        ti_idx = 0
        for k in range(k_split):
            base = start_idx + k * decim
            re = np.float32(0.0)
            im = np.float32(0.0)
            for j in range(nt):
                p = base + j
                v = hist[p] if p < hist_len else x[p - hist_len]
                a = taps_r[j]
                b = taps_i[j]
                re += v.real * a - v.imag * b
                im += v.real * b + v.imag * a
            t = tile[ti_idx]
            cr = t.real * sr - t.imag * si
            ci = t.real * si + t.imag * sr
            out[k] = np.complex64((re * cr - im * ci) + 1j * (re * ci + im * cr))
            ti_idx += 1
            if ti_idx == tl:
                ti_idx = 0
                nsr = sr * tsr - si * tsi
                nsi = sr * tsi + si * tsr
                inv_mag = np.float32(1.0) / np.sqrt(nsr * nsr + nsi * nsi)
                sr = nsr * inv_mag
                si = nsi * inv_mag

        k = k_split
        x_off = start_idx - hist_len
        while k < n_out:
            rem_tile = tl - ti_idx
            end = k + rem_tile
            if end > n_out:
                end = n_out
            t_pos = ti_idx
            for kk in range(k, end):
                x_base = x_off + kk * decim
                re = np.float32(0.0)
                im = np.float32(0.0)
                for j in range(nt):
                    v = x[x_base + j]
                    a = taps_r[j]
                    b = taps_i[j]
                    re += v.real * a - v.imag * b
                    im += v.real * b + v.imag * a
                t = tile[t_pos]
                cr = t.real * sr - t.imag * si
                ci = t.real * si + t.imag * sr
                out[kk] = np.complex64((re * cr - im * ci) + 1j * (re * ci + im * cr))
                t_pos += 1
            k = end
            ti_idx = t_pos
            if ti_idx == tl:
                ti_idx = 0
                nsr = sr * tsr - si * tsi
                nsi = sr * tsi + si * tsr
                inv_mag = np.float32(1.0) / np.sqrt(nsr * nsr + nsi * nsi)
                sr = nsr * inv_mag
                si = nsi * inv_mag
        return out

    @_njit
    def _fm_disc_dc_nb(
        y: np.ndarray,
        last_sample: np.complex64,
        have_last: bool,
        scale: np.float32,
        dc_a: np.float32,
        dc_zi: np.float32,
    ) -> Tuple[np.ndarray, np.complex64, np.float32]:
        n = y.size
        if n == 0:
            return np.zeros(0, dtype=np.float32), last_sample, dc_zi
        if have_last:
            out = np.empty(n, dtype=np.float32)
            pr = last_sample.real
            pi = last_sample.imag
            zi = dc_zi
            for i in range(n):
                yr = y[i].real
                yi = y[i].imag
                re = yr * pr + yi * pi
                im = yi * pr - yr * pi
                v = np.arctan2(im, re) * scale
                # DF-II transposed equivalent of lfilter([1, -1], [1, -dc_a])
                yn = v + zi
                zi = -v + dc_a * yn
                out[i] = yn
                pr = yr
                pi = yi
            return out, y[n - 1], zi
        else:
            m = max(0, n - 1)
            out = np.empty(m, dtype=np.float32)
            pr = y[0].real
            pi = y[0].imag
            zi = dc_zi
            for i in range(1, n):
                yr = y[i].real
                yi = y[i].imag
                re = yr * pr + yi * pi
                im = yi * pr - yr * pi
                v = np.arctan2(im, re) * scale
                yn = v + zi
                zi = -v + dc_a * yn
                out[i - 1] = yn
                pr = yr
                pi = yi
            return out, y[n - 1], zi

    @_njit
    def _wfm_lmr_mix_nb(
        mpx: np.ndarray,
        p_lp: np.ndarray,
        tbl_sub: np.ndarray,
        state_sub: np.complex64,
        inv_p2: np.float32,
    ) -> np.ndarray:
        n = mpx.size
        out = np.empty(n, dtype=np.float32)
        sr = state_sub.real
        si = state_sub.imag
        for i in range(n):
            pr = p_lp[i].real
            pi = p_lp[i].imag
            # 1j * (pr + j*pi)^2 = -2*pr*pi + j*(pr^2 - pi^2)
            qr = -np.float32(2.0) * pr * pi
            qi = pr * pr - pi * pi
            tr = tbl_sub[i].real
            ti = tbl_sub[i].imag
            cr = tr * sr - ti * si
            ci = tr * si + ti * sr
            p38_re = qr * cr - qi * ci
            out[i] = mpx[i] * p38_re * inv_p2
        return out

    @_njit
    def _linear_resample_f32_nb(
        buf: np.ndarray, base: int, j0: int, n_out: int, p: int, q: int
    ) -> np.ndarray:
        out = np.empty(n_out, dtype=np.float32)
        inv_q = np.float32(1.0 / q)
        for k in range(n_out):
            pos = (j0 + k) * p
            i0 = pos // q - base
            frac = np.float32(pos % q) * inv_q
            b0 = buf[i0]
            b1 = buf[i0 + 1]
            out[k] = b0 + (b1 - b0) * frac
        return out

    @_njit
    def _bpsk_loop_nb(
        buf: np.ndarray,
        mu: float,
        omega: float,
        mid_flag: bool,
        s_mid: np.complex128,
        s_prev: np.complex128,
        omega_min: float,
        omega_max: float,
        ted_kp: float,
        ted_ki: float,
        phi: float,
        freq: float,
        kp: float,
        ki: float,
        max_df: float,
        i_pow: float,
        q_pow: float,
    ):
        n_buf = buf.size
        max_syms = (n_buf // 4) + 2
        syms = np.empty(max_syms, dtype=np.complex64)
        n_out = 0
        two_pi = 2.0 * np.pi
        while mu < n_buf - 2:
            i = int(mu)
            f = mu - i
            s = buf[i] * (1.0 - f) + buf[i + 1] * f
            if mid_flag:
                s_mid = s
                mid_flag = False
            else:
                diff = s - s_prev
                ted = float(diff.real * s_mid.real + diff.imag * s_mid.imag)
                if ted > 2.0:
                    ted = 2.0
                elif ted < -2.0:
                    ted = -2.0
                omega = omega - ted_ki * ted
                if omega < omega_min:
                    omega = omega_min
                elif omega > omega_max:
                    omega = omega_max
                mu -= ted_kp * ted
                s_prev = s
                mid_flag = True

                cr = np.cos(phi)
                ci = -np.sin(phi)
                sr = float(s.real)
                si = float(s.imag)
                zr = sr * cr - si * ci
                zi = sr * ci + si * cr
                err = (zr * zi) / (zr * zr + zi * zi + 0.05)
                phi = (phi + freq + kp * err) % two_pi
                freq = freq + ki * err
                if freq > max_df:
                    freq = max_df
                elif freq < -max_df:
                    freq = -max_df
                i_pow = 0.98 * i_pow + 0.02 * (zr * zr)
                q_pow = 0.98 * q_pow + 0.02 * (zi * zi)
                syms[n_out] = np.complex64(zr + 1j * zi)
                n_out += 1
            mu += omega
        return (
            syms[:n_out],
            float(mu),
            float(omega),
            bool(mid_flag),
            complex(s_mid),
            complex(s_prev),
            float(phi),
            float(freq),
            float(i_pow),
            float(q_pow),
        )


def sosfilt_fast(
    sos: np.ndarray, x: np.ndarray, zi: np.ndarray, complex_zi: bool = False
) -> Tuple[np.ndarray, np.ndarray]:
    """Drop-in replacement for ``scipy.signal.sosfilt(sos, x, zi=zi)``."""
    if NUMBA_AVAILABLE and x.ndim == 1 and x.size > 0:
        if complex_zi or np.iscomplexobj(x):
            xc = np.ascontiguousarray(x, dtype=np.complex64)
            zic = np.ascontiguousarray(zi, dtype=np.complex64)
            y = _sosfilt_c64_nb(sos, xc, zic)
            return y, zic
        xf = np.ascontiguousarray(x, dtype=np.float32)
        zif = np.ascontiguousarray(zi, dtype=np.float32)
        y = _sosfilt_f32_nb(sos, xf, zif)
        return y, zif
    return signal.sosfilt(sos, x, zi=zi)


def nco_mul_fast(x: np.ndarray, table: np.ndarray, state: np.complex64) -> np.ndarray:
    if NUMBA_AVAILABLE and x.ndim == 1:
        st = np.complex64(state)
        if np.iscomplexobj(x):
            return _nco_mul_c64_nb(np.ascontiguousarray(x, dtype=np.complex64), table, st)
        return _nco_mul_r2c_nb(np.ascontiguousarray(x, dtype=np.float32), table, st)
    return x * (table * state)


def nco_mul_tiled_fast(
    x: np.ndarray, tile: np.ndarray, state: np.complex64, tile_step: np.complex64
) -> np.ndarray:
    n = x.shape[-1]
    if n == 0:
        return x.astype(np.complex64, copy=False)
    if NUMBA_AVAILABLE and x.ndim == 1:
        st = np.complex64(state)
        ts = np.complex64(tile_step)
        if np.iscomplexobj(x):
            return _nco_mul_tiled_c64_nb(np.ascontiguousarray(x, dtype=np.complex64), tile, st, ts)
        return _nco_mul_tiled_r2c_nb(np.ascontiguousarray(x, dtype=np.float32), tile, st, ts)
    out = np.empty(n, dtype=np.complex64)
    tl = tile.size
    cur = np.complex128(state)
    step = np.complex128(tile_step)
    pos = 0
    while pos < n:
        end = min(n, pos + tl)
        out[pos:end] = x[pos:end] * (tile[:end - pos] * np.complex64(cur))
        cur *= step
        pos = end
    return out


def bp_fir_decim_fast(
    hist: np.ndarray,
    x: np.ndarray,
    ctaps: np.ndarray,
    taps_r: np.ndarray,
    taps_i: np.ndarray,
    decim: int,
    i_first: int,
    n_out: int,
    tile: np.ndarray,
    state: np.complex64,
    tile_step: np.complex64,
) -> np.ndarray:
    if NUMBA_AVAILABLE and x.ndim == 1:
        xc = np.ascontiguousarray(x, dtype=np.complex64)
        return _bp_fir_decim_c64_nb(
            hist, xc, taps_r, taps_i, decim, i_first, n_out, hist.size,
            tile, np.complex64(state), np.complex64(tile_step),
        )
    buf = np.concatenate((hist, x))
    if buf.dtype != np.complex64:
        buf = buf.astype(np.complex64)
    conv = signal.upfirdn(ctaps, buf, 1, decim)[i_first:i_first + n_out]
    return nco_mul_tiled_fast(conv, tile, state, tile_step)


def fir_decim_fast(
    hist: np.ndarray,
    x: np.ndarray,
    taps: np.ndarray,
    taps_rev: np.ndarray,
    decim: int,
    i_first: int,
    n_out: int,
) -> np.ndarray:
    if NUMBA_AVAILABLE and x.ndim == 1:
        xc = np.ascontiguousarray(x, dtype=np.complex64)
        return _fir_decim_c64_nb(hist, xc, taps_rev, decim, i_first, n_out, hist.size)
    buf = np.concatenate((hist, x))
    if buf.dtype != np.complex64:
        buf = buf.astype(np.complex64)
    conv = signal.upfirdn(taps, buf, 1, decim)
    return conv[i_first:i_first + n_out]


def fm_disc_dc_fast(
    y: np.ndarray,
    last_sample: np.complex64,
    have_last: bool,
    scale: float,
    dc_a: float,
    dc_zi: np.ndarray,
) -> Tuple[np.ndarray, np.complex64, np.ndarray]:
    if NUMBA_AVAILABLE and y.ndim == 1 and y.size > 0:
        yc = np.ascontiguousarray(y, dtype=np.complex64)
        zi0 = np.float32(dc_zi[0])
        mpx, last_out, zi_out = _fm_disc_dc_nb(
            yc, np.complex64(last_sample), bool(have_last),
            np.float32(scale), np.float32(dc_a), zi0,
        )
        return mpx, np.complex64(last_out), np.asarray([zi_out], dtype=np.float32)

    if have_last:
        prev = np.empty(y.size + 1, dtype=np.complex64)
        prev[0] = last_sample
        prev[1:] = y
    else:
        prev = y
    disc = np.angle(prev[1:] * np.conj(prev[:-1])) * np.float32(scale)
    b = np.asarray([1.0, -1.0], dtype=np.float32)
    a = np.asarray([1.0, -dc_a], dtype=np.float32)
    mpx, zi_next = signal.lfilter(b, a, disc.astype(np.float32, copy=False), zi=dc_zi)
    return mpx.astype(np.float32, copy=False), np.complex64(y[-1]), zi_next


def wfm_lmr_mix_fast(
    mpx: np.ndarray,
    p_lp: np.ndarray,
    tbl_sub: Optional[np.ndarray],
    state_sub: np.complex64,
    inv_p2: float,
) -> np.ndarray:
    if NUMBA_AVAILABLE and tbl_sub is not None and mpx.ndim == 1:
        return _wfm_lmr_mix_nb(
            np.ascontiguousarray(mpx, dtype=np.float32),
            np.ascontiguousarray(p_lp, dtype=np.complex64),
            tbl_sub,
            np.complex64(state_sub),
            np.float32(inv_p2),
        )
    return None  # caller uses fallback path


def linear_resample_f32_fast(
    buf: np.ndarray, base: int, j0: int, n_out: int, p: int, q: int
) -> np.ndarray:
    if NUMBA_AVAILABLE and buf.ndim == 1:
        return _linear_resample_f32_nb(
            np.ascontiguousarray(buf, dtype=np.float32), int(base), int(j0), int(n_out), int(p), int(q)
        )
    pos = np.arange(j0, j0 + n_out, dtype=np.int64) * p
    i0 = pos // q - base
    frac = (pos % q).astype(np.float32) / q
    return (buf[i0] * (1.0 - frac) + buf[i0 + 1] * frac).astype(np.float32, copy=False)


def bpsk_loop_fast(
    buf: np.ndarray,
    mu: float,
    omega: float,
    mid_flag: bool,
    s_mid: complex,
    s_prev: complex,
    omega_min: float,
    omega_max: float,
    ted_kp: float,
    ted_ki: float,
    phi: float,
    freq: float,
    kp: float,
    ki: float,
    max_df: float,
    i_pow: float,
    q_pow: float,
):
    if NUMBA_AVAILABLE:
        return _bpsk_loop_nb(
            np.ascontiguousarray(buf, dtype=np.complex64),
            float(mu), float(omega), bool(mid_flag),
            complex(s_mid), complex(s_prev),
            float(omega_min), float(omega_max), float(ted_kp), float(ted_ki),
            float(phi), float(freq), float(kp), float(ki), float(max_df),
            float(i_pow), float(q_pow),
        )

    n_buf = int(buf.size)
    two_pi = 2.0 * np.pi
    syms = []
    while mu < n_buf - 2:
        i = int(mu)
        f = mu - i
        s = complex(buf[i]) * (1.0 - f) + complex(buf[i + 1]) * f
        if mid_flag:
            s_mid = s
            mid_flag = False
        else:
            ted = float(np.real((s - s_prev) * np.conj(s_mid)))
            if ted > 2.0:
                ted = 2.0
            elif ted < -2.0:
                ted = -2.0
            omega = min(omega_max, max(omega_min, omega - ted_ki * ted))
            mu -= ted_kp * ted
            s_prev = s
            mid_flag = True

            z_rot = s * np.exp(-1j * phi)
            zr = z_rot.real
            zi = z_rot.imag
            err = (zr * zi) / (zr * zr + zi * zi + 0.05)
            phi = (phi + freq + kp * err) % two_pi
            freq = min(max_df, max(-max_df, freq + ki * err))
            i_pow = 0.98 * i_pow + 0.02 * (zr * zr)
            q_pow = 0.98 * q_pow + 0.02 * (zi * zi)
            syms.append(z_rot)
        mu += omega

    out = np.asarray(syms, dtype=np.complex64) if syms else np.zeros(0, dtype=np.complex64)
    return out, float(mu), float(omega), bool(mid_flag), s_mid, s_prev, float(phi), float(freq), float(i_pow), float(q_pow)
