"""2D PDF estimation and representative-point sampling for large constellations."""

from __future__ import annotations

from typing import Tuple

import numpy as np

#: Default grid size (grid x grid uint8 density bins)
GRID = 32
#: Input count above which the server sends a fitted PDF + sampled points
MAX_POINTS = 2000
#: Number of representative points sampled from the fitted PDF
SAMPLE_POINTS = 200

# Separable 5-tap Gaussian kernel (sigma ~ 0.55 grid cells) for a smooth 2D PDF
_KERNEL = np.array([0.02, 0.20, 0.56, 0.20, 0.02], dtype=np.float32)


def _smooth2d(hist: np.ndarray) -> np.ndarray:
    """Separable 2D Gaussian convolution with zero-padded boundaries."""
    k = _KERNEL
    pad_x = np.pad(hist, ((2, 2), (0, 0)), mode="constant")
    tmp = (
        k[0] * pad_x[:-4]
        + k[1] * pad_x[1:-3]
        + k[2] * pad_x[2:-2]
        + k[3] * pad_x[3:-1]
        + k[4] * pad_x[4:]
    )
    pad_y = np.pad(tmp, ((0, 0), (2, 2)), mode="constant")
    return (
        k[0] * pad_y[:, :-4]
        + k[1] * pad_y[:, 1:-3]
        + k[2] * pad_y[:, 2:-2]
        + k[3] * pad_y[:, 3:-1]
        + k[4] * pad_y[:, 4:]
    )


def summarize(
    q: np.ndarray,
    sample_points: int = SAMPLE_POINTS,
    grid: int = GRID,
) -> Tuple[np.ndarray, np.ndarray]:
    """Fit a continuous 2D PDF on ``grid x grid`` and sample ``sample_points`` points.

    Parameters
    ----------
    q:
        ``(N, 2)`` quantized int8 ``(I, Q)`` coordinates in ``[-127, 127]``.
    sample_points:
        Number of representative points to draw from the fitted PDF.
    grid:
        Grid resolution per axis (``1..255``).

    Returns
    -------
    (pts_int8, density_u8):
        ``pts_int8`` has shape ``(M, 2)`` (``int8``), and ``density_u8`` is a
        row-major ``grid * grid`` ``uint8`` array (index ``gx * grid + gy``)
        encoding ``sqrt(pdf / peak) * 255``.
    """
    q_arr = np.asarray(q, dtype=np.int8)
    n = int(q_arr.shape[0]) if q_arr.ndim == 2 else 0
    g = max(4, min(int(grid), 255))
    n_samp = max(1, int(sample_points))
    if n == 0:
        return np.zeros((0, 2), dtype=np.int8), np.zeros(g * g, dtype=np.uint8)

    # Map [-128, 127] uniformly into [0, g - 1]
    qi = q_arr[:, 0].astype(np.int32) + 128
    qq = q_arr[:, 1].astype(np.int32) + 128
    gx = np.clip((qi * g) >> 8, 0, g - 1)
    gy = np.clip((qq * g) >> 8, 0, g - 1)

    # Stratified selection of real points grouped by 2D PDF cell: every returned
    # point is an actual input point (no synthetic/jittered points), while bin
    # occupancy matches the empirical PDF without clumping.
    cell_id = gx * g + gy
    counts = np.bincount(cell_id, minlength=g * g).reshape(g, g).astype(np.float32)
    pdf = _smooth2d(counts)
    peak = float(pdf.max())
    if peak <= 0.0:
        return q_arr[:n_samp, :2].copy(), np.zeros(g * g, dtype=np.uint8)

    # Gamma-compressed (sqrt) density preserves tail structure inside uint8
    density = np.rint(np.sqrt(np.clip(pdf / peak, 0.0, 1.0)) * 255.0).astype(np.uint8).ravel()

    if n <= n_samp:
        return q_arr[:, :2].copy(), density

    order = np.argsort(cell_id, kind="stable")
    sel = np.clip(
        ((np.arange(n_samp, dtype=np.float64) + 0.5) * (n / n_samp)).astype(np.int64),
        0,
        n - 1,
    )
    pts = np.ascontiguousarray(q_arr[order[sel], :2], dtype=np.int8)
    return pts, density
