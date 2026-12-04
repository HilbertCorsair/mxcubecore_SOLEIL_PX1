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
"""Read NXmx HDF5 datasets: a master file plus data_NNNNNN containers.

This is the layout the DECTRIS file writer produces (EIGER, EIGER2, PILATUS4).

Frames are numbered from 1, as in the detector. Pixel values come
back as float32 with masked pixels (detector gaps, dead pixels) set to NaN, so
the viewer can colour them separately. Saturated pixels keep their value and
are recognised by comparing with ``meta.saturation``.
"""

import os
import struct
import tempfile
import threading
import zlib
from collections import OrderedDict
from concurrent.futures import ProcessPoolExecutor
from dataclasses import asdict, dataclass

os.environ.setdefault("HDF5_USE_FILE_LOCKING", "FALSE")  # must be set before h5py loads

import h5py
import hdf5plugin  # noqa: F401  registers the bitshuffle/lz4 filters
import numpy as np

__copyright__ = """Copyright The MXCuBE Collaboration"""
__license__ = "LGPLv3+"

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
        omega = (
            f["/entry/sample/goniometer/omega"][()]
            if "/entry/sample/goniometer/omega" in f
            else None
        )
        omega_step = _scalar(f, "/entry/sample/goniometer/omega_range_average")
        saturation = _scalar(f, f"{SPEC}/countrate_correction_count_cutoff")
        if saturation is None:
            saturation = (
                float(np.iinfo(first.dtype).max) if first.dtype.kind in "ui" else np.inf
            )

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
            wavelength=float(
                _scalar(f, "/entry/instrument/beam/incident_wavelength", 1.0)
            ),
            saturation=float(saturation),
            exposure=_scalar(f, f"{DET}/frame_time"),
            omega_start=float(np.ravel(omega)[0])
            if omega is not None and np.size(omega)
            else None,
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

    def frames(self, first: int, count: int):
        """Frame numbers of a sum: ``count`` clamped to the dataset, frames checked."""
        count = max(1, min(count, self.meta.nframes - first + 1))
        self._check(first)
        self._check(first + count - 1)
        return range(first, first + count)

    def counts(self, frame: int, count: int = 1, parts=None) -> np.ndarray:
        """Integer sum of ``count`` frames from ``frame``, capped at the overload level.

        ``parts(path, frames, dtype, shape)`` yields partial sums of the frames (a
        parallel decoder); by default each frame read here is a part. Masked
        pixels are not set apart.
        """
        frames = self.frames(frame, count)
        dtype = np.dtype(self.meta.dtype)
        if dtype.kind == "f":
            acc = np.dtype(np.float64)
        else:  # 16-bit counts fit a uint32 sum of up to 65537 frames
            acc = np.dtype(
                np.uint32 if dtype.itemsize <= 2 and len(frames) <= 65537 else np.uint64
            )
        if parts is None:
            partial = map(self.raw, frames)
        else:
            partial = parts(self.path, frames, acc, (self.meta.ny, self.meta.nx))
        total = None
        for img in partial:
            if total is None:
                total = img.astype(acc)
            else:
                np.add(total, img, out=total, casting="unsafe")
        # leave the top uint32 value free: it marks masked pixels in packed images
        top = min(self.meta.saturation * len(frames), PACKED_MASKED - 1)
        if acc.kind == "f":
            np.clip(total, 0, top, out=total)
        else:  # a whole-number limit: numpy 2 refuses to clip integers to a float
            np.minimum(total, acc.type(int(top)), out=total)
        return total

    def frame(self, frame: int, count: int = 1) -> np.ndarray:
        """float32 sum of ``count`` frames from ``frame``; masked pixels are NaN."""
        return as_float(self.counts(frame, count), self.mask)


PACKED_MASKED = 0xFFFFFFFF  # value of a masked pixel in a packed image


def as_float(counts: np.ndarray, mask: np.ndarray) -> np.ndarray:
    img = counts.astype(np.float32)
    img[mask] = np.nan
    return img


def pack(counts: np.ndarray, mask: np.ndarray, pieces: int = 8) -> bytes:
    """The whole image for the browser, as a gzip stream (HTTP Content-Encoding).

    Pixels are uint32 little-endian with masked pixels 0xFFFFFFFF, stored by
    byte significance: all lowest bytes first, then the next ones... The high
    bytes are almost all zero and compress to nothing: a 16M sum of 10 frames
    is ~7 MB instead of 73 MB as float32. The planes are cut into pieces that
    threads regroup and deflate in parallel; the pieces are flushed to byte
    boundaries so that their deflate streams join into one (as pigz does).
    """
    u = counts.astype("<u4").ravel()
    np.putmask(u, mask.ravel(), PACKED_MASKED)
    spans = [(u.size * j // pieces, u.size * (j + 1) // pieces) for j in range(pieces)]
    jobs = [(plane, a, b) for plane in range(4) for a, b in spans]

    done = [None] * len(jobs)

    def deflate(i):
        plane, a, b = jobs[i]
        data = (u[a:b] >> (8 * plane)).astype(np.uint8).tobytes()
        z = zlib.compressobj(1, zlib.DEFLATED, -15)  # raw deflate, joined below
        last = i == len(jobs) - 1
        done[i] = (
            data,
            z.compress(data) + z.flush(zlib.Z_FINISH if last else zlib.Z_FULL_FLUSH),
        )

    # plain threads (no concurrent.futures: its queue deadlocks with real threads
    # in a gevent-patched process); zlib and numpy release the GIL
    n = min(pieces, os.cpu_count() or 1)
    _in_threads(lambda t: [deflate(i) for i in range(t, len(jobs), n)], n)
    crc = 0
    for data, _ in done:
        crc = zlib.crc32(data, crc)
    header = (
        b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff"  # gzip, deflate, no name or time
    )
    trailer = struct.pack("<II", crc, (u.size * 4) & 0xFFFFFFFF)
    return b"".join([header] + [z for _, z in done] + [trailer])


def _in_threads(work, n: int) -> None:
    """Run ``work(0)`` .. ``work(n - 1)`` in parallel threads; re-raise an error."""
    errors = []

    def run(t):
        try:
            work(t)
        except Exception as ex:  # noqa: BLE001  raised again below
            errors.append(ex)

    threads = [threading.Thread(target=run, args=(t,)) for t in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if errors:
        raise errors[0]


def roi(img: np.ndarray, x: int, y: int, w: int, h: int) -> np.ndarray:
    """Full-resolution window, clipped to the detector."""
    ny, nx = img.shape
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(nx, x + w), min(ny, y + h)
    if x1 <= x0 or y1 <= y0:
        raise ValueError("ROI outside the detector")
    return np.ascontiguousarray(img[y0:y1, x0:x1]), (x0, y0)


def histogram(counts: np.ndarray, mask: np.ndarray, bins: int = 128) -> dict:
    """Log-spaced histogram of valid, non-zero pixels plus percentile limits.

    Sums of detector counts are integers: one bincount gives both the histogram
    and exact percentiles (as numpy's, linear) in a fraction of the time a
    percentile pass over 18 M floats takes.
    """
    if counts.dtype.kind == "f" or counts.max() > 1e8:
        v = counts[~mask]
        v = v[v > 0]
        if v.size == 0:
            return {"edges": [], "counts": [], "p": {}}
        lo, hi = float(v.min()), float(v.max())
        edges = np.geomspace(max(lo, 1.0), max(hi, 2.0), bins + 1)
        tally, _ = np.histogram(v, edges)
        pct = np.percentile(v, [50, 90, 99, 99.9])
    else:
        per_value = np.bincount(
            np.where(mask, 0, counts).ravel().astype(np.int64, copy=False)
        )
        per_value[0] = 0  # zero and masked pixels are left out
        seen = np.flatnonzero(per_value)
        if seen.size == 0:
            return {"edges": [], "counts": [], "p": {}}
        lo, hi = float(seen[0]), float(seen[-1])
        edges = np.geomspace(max(lo, 1.0), max(hi, 2.0), bins + 1)
        tally, _ = np.histogram(np.arange(per_value.size), edges, weights=per_value)
        tally = tally.astype(np.int64)
        below = np.cumsum(per_value) - 1  # sorted position of the last pixel <= k
        rank = np.array([50, 90, 99, 99.9]) / 100 * (below[-1])
        lower = np.searchsorted(below, np.floor(rank))
        upper = np.searchsorted(below, np.ceil(rank))
        pct = lower + (upper - lower) * (rank - np.floor(rank))
    return {
        "edges": edges.tolist(),
        "counts": tally.tolist(),
        "p": {
            "p50": float(pct[0]),
            "p90": float(pct[1]),
            "p99": float(pct[2]),
            "p999": float(pct[3]),
        },
        "max": hi,
    }


# ---- parallel decoding -----------------------------------------------------
# h5py decompresses one frame at a time under the GIL, so the frames of a sum
# are decoded and summed by a few child processes, each with its own open masters.

_child_cache = None


def _watch_parent(parent: int) -> None:
    import time

    while os.getppid() == parent:
        time.sleep(2)
    os._exit(0)  # the worker was killed: do not linger


def _child_init(parent: int) -> None:
    global _child_cache
    _child_cache = DatasetCache(max_datasets=4)
    threading.Thread(target=_watch_parent, args=(parent,), daemon=True).start()


def _child_sum(
    path: str, frames: list, out: str, slot: int, dtype: str, shape: tuple
) -> None:
    """Sum ``frames`` into slot ``slot`` of the shared array in file ``out``."""
    size = int(np.prod(shape))
    dest = np.memmap(
        out, dtype, "r+", offset=slot * size * np.dtype(dtype).itemsize, shape=shape
    )
    ds = _child_cache.dataset(path)
    for i, k in enumerate(frames):
        try:
            raw = ds.raw(k)
        except (IndexError, KeyError):
            # a data file newer than the master this child opened
            ds = _child_cache.dataset(path, reopen=True)
            raw = ds.raw(k)
        if i == 0:
            dest[...] = raw
        else:
            np.add(dest, raw, out=dest, casting="unsafe")
    dest.flush()
    del dest


class DatasetCache:
    """Keep a few masters open, and decoded sums and packed images within a budget.

    Entries are keyed by the master's mtime, so a rewritten master is reopened.
    During a collection the master can gain data files without the mtime showing
    it yet (NFS attribute caching), so a frame the open master does not know is
    retried once on a freshly read master.
    An EIGER 16M frame is ~73 MB as float32, so the budget is in bytes, not frames.
    With ``decode_processes`` > 1, the frames of a sum are decoded in that many
    child processes, started on first use.
    """

    def __init__(
        self,
        max_datasets: int = 8,
        max_bytes: int = 600 * 2**20,
        decode_processes: int = 0,
    ):
        self._datasets: OrderedDict[str, tuple[float, EigerDataset]] = OrderedDict()
        self._frames: OrderedDict[tuple, np.ndarray] = OrderedDict()
        self._max_d, self._max_bytes = max_datasets, max_bytes
        self._lock = threading.Lock()
        self._processes = decode_processes
        self._executor = None
        # histograms are small: kept for many more sums
        self._hists: OrderedDict[tuple, dict] = OrderedDict()

    def _partial_sums(self, path, frames, dtype, shape):
        """The frames split between the child processes, each summing its share
        into a slot of an array in shared memory (no frame crosses a pipe)."""
        if self._executor is None:
            import multiprocessing

            self._executor = ProcessPoolExecutor(
                self._processes,
                # spawn: no fork of open HDF5 files
                mp_context=multiprocessing.get_context("spawn"),
                initializer=_child_init,
                initargs=(os.getpid(),),
            )
        shares = [
            list(c)
            for c in np.array_split(
                np.asarray(frames), min(self._processes, len(frames))
            )
        ]
        fd, out = tempfile.mkstemp(
            ".dataviewer",
            # shared memory: the decode processes write their partial sums here
            dir="/dev/shm" if os.path.isdir("/dev/shm") else None,  # noqa: S108
        )
        os.close(fd)
        try:
            slots = np.memmap(out, dtype, "w+", shape=(len(shares), *shape))
            list(
                self._executor.map(
                    _child_sum,
                    [path] * len(shares),
                    [[int(k) for k in c] for c in shares],
                    [out] * len(shares),
                    range(len(shares)),
                    [dtype.str] * len(shares),
                    [shape] * len(shares),
                )
            )
            yield from slots
            del slots
        finally:
            os.unlink(out)

    def _store(self, key: tuple, img: np.ndarray) -> None:
        with self._lock:
            self._frames[key] = img
            total = sum(a.nbytes for a in self._frames.values())
            while total > self._max_bytes and len(self._frames) > 1:
                _, old = self._frames.popitem(last=False)
                total -= old.nbytes

    def _cached(self, key: tuple):
        with self._lock:
            img = self._frames.get(key)
            if img is not None:
                self._frames.move_to_end(key)
            return img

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

    def _build(self, path: str, frame: int, count: int):
        """Decode a sum once and cache its float32 image, packed form and histogram."""
        ds = self.dataset(path)
        parts = self._partial_sums if self._processes > 1 and count > 1 else None
        try:
            counts = ds.counts(frame, count, parts)
        except (IndexError, KeyError):
            # beyond the master as opened, or link not resolvable: reread it
            ds = self.dataset(path, reopen=True)
            counts = ds.counts(frame, count, parts)
        key = (path, os.path.getmtime(path), frame, count)
        out = {}

        def work(t):  # numpy lets the histogram run beside the packing
            if t:
                out["hist"] = histogram(counts, ds.mask)
            else:
                out["packed"] = np.frombuffer(pack(counts, ds.mask), np.uint8)
                out["img"] = as_float(counts, ds.mask)

        _in_threads(work, 2)
        packed, img, hist = out["packed"], out["img"], out["hist"]
        self._store(key + ("packed",), packed)
        self._store(key, img)
        with self._lock:
            self._hists[key] = hist
            while len(self._hists) > 256:
                self._hists.popitem(last=False)
        return ds, img, packed, hist

    def frame(
        self, path: str, frame: int, count: int = 1
    ) -> tuple[EigerDataset, np.ndarray]:
        ds = self.dataset(path)
        key = (path, os.path.getmtime(path), frame, count)
        img = self._cached(key)
        if img is None:
            ds, img, _, _ = self._build(path, frame, count)
        return ds, img

    def packed(
        self, path: str, frame: int, count: int = 1
    ) -> tuple[EigerDataset, bytes]:
        """The sum as :func:`pack` encodes it, for the browser."""
        ds = self.dataset(path)
        key = (path, os.path.getmtime(path), frame, count, "packed")
        data = self._cached(key)
        if data is None:
            ds, _, data, _ = self._build(path, frame, count)
        return ds, data.tobytes()

    def histogram(self, path: str, frame: int, count: int = 1) -> dict:
        key = (path, os.path.getmtime(path), frame, count)
        with self._lock:
            hist = self._hists.get(key)
        if hist is None:
            hist = self._build(path, frame, count)[3]
        return hist
