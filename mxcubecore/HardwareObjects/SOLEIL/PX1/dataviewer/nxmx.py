"""Read DECTRIS EIGER NXmx datasets (master file + data_NNNNNN containers).

Frames are numbered from 1, as in the detector and in dozor. Pixel values come
back as float32 with masked pixels (detector gaps, dead pixels) set to NaN, so
the viewer can colour them separately. Saturated pixels keep their value and
are recognised by comparing with ``meta.saturation``.
"""
from __future__ import annotations

import os
import threading
import warnings
from collections import OrderedDict
from dataclasses import asdict, dataclass

os.environ.setdefault("HDF5_USE_FILE_LOCKING", "FALSE")  # must be set before h5py loads

import h5py
import hdf5plugin  # noqa: F401  registers the bitshuffle/lz4 filters
import numpy as np

DET = "/entry/instrument/detector"
SPEC = f"{DET}/detectorSpecific"


@dataclass(frozen=True)
class Meta:
    path: str
    nx: int
    ny: int
    nframes: int
    frames_per_container: int
    dtype: str
    pixel_size: float  # mm
    beam_x: float  # pixels
    beam_y: float  # pixels
    distance: float  # mm
    wavelength: float  # Angstrom
    saturation: float  # counts at or above this are overloaded
    exposure: float | None  # s
    omega_start: float | None  # deg, first frame
    omega_step: float | None  # deg per frame
    detector: str | None

    def as_dict(self) -> dict:
        return asdict(self)


def _scalar(f: h5py.File, path: str, default=None):
    if path not in f:
        return default
    value = f[path][()]
    if isinstance(value, np.ndarray):
        value = value.flat[0] if value.size else default
    if isinstance(value, bytes):
        return value.decode(errors="replace")
    return value.item() if hasattr(value, "item") else value


class EigerDataset:
    """One open master file. Thread-safe for reads (one lock per dataset)."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._file = h5py.File(path, "r")
        f = self._file
        containers = sorted(k for k in f["/entry/data"].keys() if k.startswith("data_"))
        if not containers:
            raise ValueError(f"{path}: no /entry/data/data_NNNNNN containers")
        self._containers = containers
        first = f[f"/entry/data/{containers[0]}"]
        per_container, ny, nx = first.shape

        nimages = _scalar(f, f"{SPEC}/nimages")
        ntrigger = _scalar(f, f"{SPEC}/ntrigger", 1)
        if nimages is not None:
            nframes = int(nimages) * int(ntrigger or 1)
        else:
            nframes = sum(f[f"/entry/data/{c}"].shape[0] for c in containers)

        mask = f[f"{SPEC}/pixel_mask"][()] if f"{SPEC}/pixel_mask" in f else None
        self.mask = (mask > 0) if mask is not None else np.zeros((ny, nx), bool)

        pixel = _scalar(f, f"{DET}/x_pixel_size", 75e-6)
        omega = f["/entry/sample/goniometer/omega"][()] if "/entry/sample/goniometer/omega" in f else None
        omega_step = _scalar(f, "/entry/sample/goniometer/omega_range_average")
        saturation = _scalar(f, f"{SPEC}/countrate_correction_count_cutoff")
        if saturation is None:
            saturation = float(np.iinfo(first.dtype).max) if first.dtype.kind in "ui" else np.inf

        self.meta = Meta(
            path=path,
            nx=int(nx),
            ny=int(ny),
            nframes=int(nframes),
            frames_per_container=int(per_container),
            dtype=str(first.dtype),
            pixel_size=float(pixel) * 1000.0,
            beam_x=float(_scalar(f, f"{DET}/beam_center_x", nx / 2)),
            beam_y=float(_scalar(f, f"{DET}/beam_center_y", ny / 2)),
            distance=float(_scalar(f, f"{DET}/detector_distance", 0.1)) * 1000.0,
            wavelength=float(_scalar(f, "/entry/instrument/beam/incident_wavelength", 1.0)),
            saturation=float(saturation),
            exposure=_scalar(f, f"{DET}/frame_time"),
            omega_start=float(np.ravel(omega)[0]) if omega is not None and np.size(omega) else None,
            omega_step=float(omega_step) if omega_step is not None else None,
            detector=_scalar(f, f"{DET}/description"),
        )

    def close(self):
        with self._lock:
            self._file.close()

    def _check(self, frame: int):
        if not 1 <= frame <= self.meta.nframes:
            raise IndexError(f"frame {frame} outside 1..{self.meta.nframes}")

    def raw(self, frame: int) -> np.ndarray:
        """Detector counts for one frame (1-based), as stored."""
        self._check(frame)
        c, offset = divmod(frame - 1, self.meta.frames_per_container)
        with self._lock:
            return self._file[f"/entry/data/{self._containers[c]}"][offset]

    def frame(self, frame: int, count: int = 1) -> np.ndarray:
        """float32 counts of ``count`` frames summed from ``frame``; masked pixels NaN."""
        count = max(1, min(count, self.meta.nframes - frame + 1))
        total = None
        for k in range(frame, frame + count):
            img = self.raw(k).astype(np.float32)
            total = img if total is None else total + img
        sat = self.meta.saturation * count
        np.minimum(total, sat, out=total)
        total[self.mask] = np.nan
        return total


def bin_frame(img: np.ndarray, factor: int, mode: str = "max") -> np.ndarray:
    """Downsample by an integer factor. ``max`` keeps single-pixel spots visible."""
    if factor <= 1:
        return img
    ny, nx = img.shape
    ny2, nx2 = ny // factor * factor, nx // factor * factor
    blocks = img[:ny2, :nx2].reshape(ny2 // factor, factor, nx2 // factor, factor)
    with warnings.catch_warnings():  # all-NaN blocks (module gaps) are expected
        warnings.simplefilter("ignore", RuntimeWarning)
        if mode == "mean":
            out = np.nanmean(blocks, axis=(1, 3))
        else:
            out = np.nanmax(blocks, axis=(1, 3))
    return out.astype(np.float32)


def bin_padded(img: np.ndarray, factor: int) -> np.ndarray:
    """Max-bin by ``factor`` into ceil(n / factor) cells (edges padded with NaN).

    For power-of-two factors these are exactly the layer sizes of h5web's tiled
    heatmap (each layer is the previous one halved, rounding up).
    """
    if factor <= 1:
        return img
    ny, nx = img.shape
    py, px = -ny % factor, -nx % factor
    if py or px:
        img = np.pad(img, ((0, py), (0, px)), constant_values=np.nan)
    return bin_frame(img, factor, "max")


def roi(img: np.ndarray, x: int, y: int, w: int, h: int) -> np.ndarray:
    """Full-resolution window, clipped to the detector."""
    ny, nx = img.shape
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(nx, x + w), min(ny, y + h)
    if x1 <= x0 or y1 <= y0:
        raise ValueError("ROI outside the detector")
    return np.ascontiguousarray(img[y0:y1, x0:x1]), (x0, y0)


def histogram(img: np.ndarray, bins: int = 128) -> dict:
    """Log-spaced histogram of valid, non-zero pixels plus percentile limits."""
    v = img[np.isfinite(img)]
    v = v[v > 0]
    if v.size == 0:
        return {"edges": [], "counts": [], "p": {}}
    lo, hi = float(v.min()), float(v.max())
    edges = np.geomspace(max(lo, 1.0), max(hi, 2.0), bins + 1)
    counts, _ = np.histogram(v, edges)
    pct = np.percentile(v, [50, 90, 99, 99.9])
    return {
        "edges": edges.tolist(),
        "counts": counts.tolist(),
        "p": {"p50": float(pct[0]), "p90": float(pct[1]), "p99": float(pct[2]), "p999": float(pct[3])},
        "max": hi,
    }


class DatasetCache:
    """Keep a few masters open and decoded frames / zoom layers within a memory budget.

    Entries are keyed by the master's mtime, so a rewritten master is reopened.
    During a collection the master can gain data files without the mtime showing
    it yet (NFS attribute caching), so a frame the open master does not know is
    retried once on a freshly read master.
    An EIGER 16M frame is ~73 MB as float32, so the budget is in bytes, not frames.
    """

    def __init__(self, max_datasets: int = 8, max_bytes: int = 600 * 2**20):
        self._datasets: OrderedDict[str, tuple[float, EigerDataset]] = OrderedDict()
        self._frames: OrderedDict[tuple, np.ndarray] = OrderedDict()
        self._max_d, self._max_bytes = max_datasets, max_bytes
        self._lock = threading.Lock()

    def _store(self, key: tuple, img: np.ndarray) -> None:
        with self._lock:
            self._frames[key] = img
            total = sum(a.nbytes for a in self._frames.values())
            while total > self._max_bytes and len(self._frames) > 1:
                _, old = self._frames.popitem(last=False)
                total -= old.nbytes

    def dataset(self, path: str, reopen: bool = False) -> EigerDataset:
        mtime = os.path.getmtime(path)
        with self._lock:
            hit = self._datasets.get(path)
            if hit and hit[0] == mtime and not reopen:
                self._datasets.move_to_end(path)
                return hit[1]
        ds = EigerDataset(path)
        with self._lock:
            old = self._datasets.pop(path, None)
            self._datasets[path] = (mtime, ds)
            while len(self._datasets) > self._max_d:
                _, (_, evicted) = self._datasets.popitem(last=False)
                evicted.close()
        if old:
            old[1].close()
        return ds

    def layer(self, path: str, frame: int, count: int, factor: int) -> np.ndarray:
        """Frame binned for one zoom level, cached like the frames themselves."""
        if factor <= 1:
            return self.frame(path, frame, count)[1]
        key = (path, os.path.getmtime(path), frame, count, "layer", factor)
        with self._lock:
            img = self._frames.get(key)
            if img is not None:
                self._frames.move_to_end(key)
                return img
        img = bin_padded(self.frame(path, frame, count)[1], factor)
        self._store(key, img)
        return img

    def frame(self, path: str, frame: int, count: int = 1) -> tuple[EigerDataset, np.ndarray]:
        ds = self.dataset(path)
        key = (path, os.path.getmtime(path), frame, count)
        with self._lock:
            img = self._frames.get(key)
            if img is not None:
                self._frames.move_to_end(key)
                return ds, img
        try:
            img = ds.frame(frame, count)
        except (IndexError, KeyError):  # beyond the master as opened, or link not resolvable
            ds = self.dataset(path, reopen=True)
            img = ds.frame(frame, count)
        self._store(key, img)
        return ds, img
