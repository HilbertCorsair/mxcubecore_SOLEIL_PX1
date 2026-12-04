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
"""Write small synthetic NXmx datasets for tests and for trying the viewer.

The layout follows a DECTRIS master file: /entry/data/data_NNNNNN are external
links to separate data files compressed with bitshuffle/LZ4, plus the
detectorSpecific group (pixel mask, nimages, count cutoff) and the geometry.
Frames hold a Poisson background with a few Gaussian Bragg spots and an ice
ring, so contrast, rings, spots and the 3D peak view have something to show.
"""

import os

import h5py
import hdf5plugin
import numpy as np

from .nxmx import DET, SPEC

__copyright__ = """Copyright The MXCuBE Collaboration"""
__license__ = "LGPLv3+"


def make_dataset(
    directory: str,
    prefix: str = "synth_1",
    nx: int = 1028,
    ny: int = 1062,
    nframes: int = 6,
    per_container: int = 4,
    nspots: int = 60,
    seed: int = 7,
    dtype=np.uint32,
) -> str:
    """Create ``<prefix>_master.h5`` and its data files; return the master path."""
    rng = np.random.default_rng(seed)
    os.makedirs(directory, exist_ok=True)
    cutoff = 60000
    beam_x, beam_y = nx * 0.52, ny * 0.47

    mask = np.zeros((ny, nx), np.uint32)
    gap_rows = [ny // 3, 2 * ny // 3]
    for r in gap_rows:
        mask[r : r + 10, :] = 1  # module gaps
    mask[:, nx // 2 : nx // 2 + 6] = 1
    mask[rng.integers(0, ny, 40), rng.integers(0, nx, 40)] = 2  # dead pixels

    yy, xx = np.mgrid[0:ny, 0:nx]
    r = np.hypot(xx - beam_x, yy - beam_y)
    background = (
        2.0
        + 30.0 * np.exp(-r / 120.0)
        + 6.0 * np.exp(-((r - 0.62 * min(nx, ny) / 2) ** 2) / 18.0)
    )

    spots = [
        (
            rng.uniform(40, nx - 40),
            rng.uniform(40, ny - 40),
            rng.uniform(1.0, 2.2),
            rng.uniform(300, 9000),
        )
        for _ in range(nspots)
    ]

    def make_frame(k: int) -> np.ndarray:
        img = rng.poisson(background).astype(np.float64)
        phase = k / max(1, nframes - 1)
        for i, (sx, sy, sig, amp) in enumerate(spots):
            # each spot rocks through its own frame window
            peak = np.exp(-(((phase - (i % 7) / 6.0) / 0.35) ** 2))
            a = amp * peak
            if a < 5:
                continue
            x0, x1 = int(sx - 6 * sig), int(sx + 6 * sig) + 1
            y0, y1 = int(sy - 6 * sig), int(sy + 6 * sig) + 1
            gx, gy = np.meshgrid(np.arange(x0, x1), np.arange(y0, y1))
            img[y0:y1, x0:x1] += a * np.exp(
                -((gx - sx) ** 2 + (gy - sy) ** 2) / (2 * sig**2)
            )
        img = np.minimum(img, cutoff + 10)
        out = img.astype(dtype)
        out[mask > 0] = np.iinfo(dtype).max  # what the detector writes in gaps
        return out

    master = os.path.join(directory, f"{prefix}_master.h5")
    ncont = -(-nframes // per_container)
    with h5py.File(master, "w") as f:
        det = f.create_group(DET)
        spec = f.create_group(SPEC)
        det["beam_center_x"] = beam_x
        det["beam_center_y"] = beam_y
        det["detector_distance"] = 0.18  # m
        det["x_pixel_size"] = 75e-6
        det["y_pixel_size"] = 75e-6
        det["frame_time"] = 0.01
        det["description"] = b"Synthetic EIGER (mxcubecore data viewer)"
        spec["x_pixels_in_detector"] = nx
        spec["y_pixels_in_detector"] = ny
        spec["nimages"] = nframes
        spec["ntrigger"] = 1
        spec["countrate_correction_count_cutoff"] = cutoff
        spec.create_dataset("pixel_mask", data=mask, **hdf5plugin.Bitshuffle())
        f["/entry/instrument/beam/incident_wavelength"] = 0.9801
        f["/entry/sample/goniometer/omega"] = np.arange(nframes) * 0.1
        f["/entry/sample/goniometer/omega_range_average"] = 0.1
        f.create_group("/entry/data")
        for c in range(ncont):
            name = f"data_{c + 1:06d}"
            fname = f"{prefix}_{name}.h5"
            n = min(per_container, nframes - c * per_container)
            with h5py.File(os.path.join(directory, fname), "w") as d:
                data = d.create_dataset(
                    "/entry/data/data",
                    data=np.stack(
                        [make_frame(c * per_container + i) for i in range(n)]
                    ),
                    chunks=(1, ny, nx),
                    **hdf5plugin.Bitshuffle(),
                )
                # as the DECTRIS file writer: the image numbers this file holds
                data.attrs["image_nr_low"] = np.int32(c * per_container + 1)
                data.attrs["image_nr_high"] = np.int32(c * per_container + n)
            f[f"/entry/data/{name}"] = h5py.ExternalLink(fname, "/entry/data/data")
    return master


if __name__ == "__main__":
    # python -m mxcubecore.HardwareObjects.dataviewer.synth <directory>
    import sys

    print(make_dataset(sys.argv[1] if len(sys.argv) > 1 else "sample-data"))
