# encoding: utf-8
#
#  Project name: MXCuBE
#  https://github.com/mxcube
#
#  This file is part of MXCuBE software.
#
#  MXCuBE is free software: you can redistribute it and/or modify
#  it under the terms of the GNU Lesser General Public License as published by
#  the Free Software Foundation, either version 3 of the License, or
#  (at your option) any later version.
#
#  MXCuBE is distributed in the hope that it will be useful,
#  but WITHOUT ANY WARRANTY; without even the implied warranty of
#  MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#  GNU Lesser General Public License for more details.
#
#  You should have received a copy of the GNU Lesser General Public License
#  along with MXCuBE. If not, see <http://www.gnu.org/licenses/>.
"""Display-only spot picking: local maxima well above the local background.

This is no spot finder for processing (no scoring, no resolution estimate).
It gives the viewer spot positions to draw and to open in the 3D peak view.
"""

import numpy as np

__copyright__ = """Copyright The MXCuBE Collaboration"""
__license__ = "LGPLv3+"


def _max3(img: np.ndarray) -> np.ndarray:
    """3x3 maximum filter with NaN treated as -inf."""
    a = np.where(np.isfinite(img), img, -np.inf)
    p = np.pad(a, 1, constant_values=-np.inf)
    out = p[1:-1, 1:-1].copy()
    for dy in (0, 1, 2):
        for dx in (0, 1, 2):
            np.maximum(out, p[dy : dy + a.shape[0], dx : dx + a.shape[1]], out=out)
    return out


def find_spots(
    img: np.ndarray, sigma: float = 6.0, min_counts: float = 20.0, limit: int = 500
) -> list[dict]:
    """Return up to ``limit`` peaks, strongest first, as {x, y, counts, snr}."""
    valid = np.isfinite(img)
    if not valid.any():
        return []
    # robust background per 64x64 tile: median and MAD
    ny, nx = img.shape
    t = 64
    bg = np.empty_like(img)
    noise = np.empty_like(img)
    for y0 in range(0, ny, t):
        for x0 in range(0, nx, t):
            tile = img[y0 : y0 + t, x0 : x0 + t]
            v = tile[np.isfinite(tile)]
            med = float(np.median(v)) if v.size else 0.0
            mad = float(np.median(np.abs(v - med))) * 1.4826 if v.size else 1.0
            bg[y0 : y0 + t, x0 : x0 + t] = med
            noise[y0 : y0 + t, x0 : x0 + t] = max(mad, np.sqrt(max(med, 1.0)))
    with np.errstate(invalid="ignore"):
        snr = (img - bg) / noise
        peaks = valid & (img >= _max3(img)) & (snr > sigma) & (img - bg > min_counts)
    ys, xs = np.nonzero(peaks)
    order = np.argsort(img[ys, xs])[::-1][:limit]
    return [
        {
            "x": int(xs[i]),
            "y": int(ys[i]),
            "counts": float(img[ys[i], xs[i]]),
            "snr": float(snr[ys[i], xs[i]]),
        }
        for i in order
    ]
