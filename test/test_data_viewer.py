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
"""Data viewer: NXmx reader, packed images, worker pool and live follow."""

import gzip
import json
import os

import gevent
import numpy as np
import pytest

h5py = pytest.importorskip("h5py")
pytest.importorskip("hdf5plugin")

from mxcubecore.HardwareObjects import DataViewer  # noqa: E402
from mxcubecore.HardwareObjects.dataviewer import nxmx, synth  # noqa: E402
from mxcubecore.HardwareObjects.dataviewer.pool import (  # noqa: E402
    WorkerError,
    WorkerPool,
)


@pytest.fixture(scope="module")
def master(tmp_path_factory):
    d = tmp_path_factory.mktemp("eiger")
    return synth.make_dataset(
        str(d), nx=200, ny=180, nframes=6, per_container=4, nspots=20
    )


@pytest.fixture
def pool():
    p = WorkerPool(size=2, timeout=30)
    yield p
    p.close()


def test_meta_and_frames_across_containers(master):
    ds = nxmx.EigerDataset(master)
    assert (ds.meta.nx, ds.meta.ny, ds.meta.nframes, ds.meta.frames_per_container) == (
        200,
        180,
        6,
        4,
    )
    with h5py.File(master, "r") as f:
        raw5 = f["/entry/data/data_000002"][
            0
        ]  # frame 5 is the first of the 2nd container
    assert np.array_equal(ds.raw(5), raw5)
    summed = ds.frame(1, 2)
    assert np.isnan(summed[ds.mask]).all()
    with pytest.raises(IndexError):
        ds.frame(7)


def unpack(data, shape):
    """What the browser does with a packed image (api.js)."""
    planes = np.frombuffer(gzip.decompress(data), np.uint8).reshape(4, -1)
    u = planes.T.copy().view("<u4").reshape(shape)
    return np.where(u == nxmx.PACKED_MASKED, np.nan, u.astype(np.float32))


def test_parallel_sum_equals_serial_sum(master):
    """Decode processes give the plain sum of the stored frames.

    They run in a worker, as in the server: a gevent-patched process (as this
    test process) cannot shut a multiprocessing pool down cleanly.
    """
    pool = WorkerPool(size=1, timeout=60, decode_processes=2)
    try:
        r = pool.call("roi", master, 2, 4, 0, 0, 200, 180)
    finally:
        pool.close()
    parallel = np.frombuffer(r["data"], "<f4").reshape(r["shape"])
    serial = nxmx.EigerDataset(master).frame(2, 4)
    assert np.array_equal(parallel, serial, equal_nan=True)
    ds = nxmx.EigerDataset(master)
    plain = sum(ds.raw(k).astype(np.float64) for k in range(2, 6))
    keep = ~ds.mask
    assert np.array_equal(serial[keep], np.minimum(plain, ds.meta.saturation * 4)[keep])


def test_cache_stays_within_budget(master):
    cache = nxmx.DatasetCache(max_bytes=200 * 180 * 4 * 2)  # two frames
    for k in range(1, 6):
        cache.frame(master, k)
    assert sum(a.nbytes for a in cache._frames.values()) <= 200 * 180 * 4 * 2


def test_pool_round_trip(pool, master):
    meta = pool.call("meta", master)
    assert meta["nframes"] == 6 and meta["nx"] == 200
    assert pool.call("warm", master, 1, 3) is None
    im = pool.call("image", master, 1, 3)
    assert im["shape"] == (180, 200)
    expected = nxmx.EigerDataset(master).frame(1, 3)
    assert np.array_equal(unpack(im["data"], im["shape"]), expected, equal_nan=True)
    r = pool.call("roi", master, 3, 1, 10, 20, 30, 40)
    expected = nxmx.EigerDataset(master).frame(3)[20:60, 10:40]
    got = np.frombuffer(r["data"], "<f4").reshape(r["shape"])
    assert r["origin"] == (10, 20)
    assert np.array_equal(np.nan_to_num(got, nan=-1), np.nan_to_num(expected, nan=-1))
    assert pool.call("data_file_range", master.replace("master", "data_000002")) == (
        5,
        6,
    )


def test_pool_routes_one_frame_to_one_worker(pool, master):
    pids = {
        pool.call("ping", master, 3, 1, k) for k in range(8)
    }  # e.g. 8 tiles of frame 3
    assert len(pids) == 1
    by_frame = {pool.call("ping", master, f, 1) for f in range(1, 7)}
    assert len(by_frame) == 2  # frames spread over both workers


def test_pool_errors_and_dead_workers(pool, master):
    import os
    import signal

    with pytest.raises(WorkerError, match="IndexError"):
        pool.call("roi", master, 99, 1, 0, 0, 10, 10)
    pid = pool.call("ping", master)
    os.kill(pid, signal.SIGKILL)
    with pytest.raises(EOFError):
        pool.call("ping", master)
    assert pool.call("ping", master) != pid  # replaced
    assert pool.call("meta", master)["nframes"] == 6


def test_hub_not_blocked_while_decoding(pool, tmp_path):
    big = synth.make_dataset(
        str(tmp_path),
        prefix="big_1",
        nx=2000,
        ny=2000,
        nframes=6,
        per_container=6,
        nspots=50,
    )
    ticks = []
    ticker = gevent.spawn(
        lambda: [ticks.append(1) or gevent.sleep(0.005) for _ in range(10000)]
    )
    pool.call("histogram", big, 1, 6)  # decode and sum six 4 Mpx frames
    ticker.kill()
    assert len(ticks) > 5


@pytest.fixture
def viewer(beamline, pool, master, monkeypatch):
    monkeypatch.setattr(DataViewer, "FILE_SETTLE_TIME", 0)
    monkeypatch.setattr(DataViewer, "COLLECT_POLL_TIME", 0.05)
    ho = beamline.data_viewer
    ho.pool = pool
    ho.data_roots = [os.path.dirname(master)]
    ho.seen = []
    ho.emit = lambda signal, value: ho.seen.append((signal, value))
    return ho


def test_live_announcement_from_redis(viewer, master):
    data_file = master.replace("master", "data_000002")
    viewer._redis_message(json.dumps({"master": master, "frame": data_file}).encode())
    viewer._redis_message(b"not json")
    viewer._redis_message(json.dumps({"master": master, "frame": "/nope.h5"}))
    live = {"master": master, "data_file": data_file, "first": 5, "last": 6}
    assert viewer.seen == [("liveFrame", live)]
    assert viewer.last_live == live
    # the sum the page asks for next: from the file's first frame, ending on #6
    assert viewer._to_warm == (master, 5)


def test_live_announcement_from_collect(viewer, master):
    """Each data file of the collection is announced once, in order."""
    directory = os.path.dirname(master)
    params = {"fileinfo": {"directory": directory, "prefix": "synth", "run_number": 1}}
    viewer._collect_started(None, None, None, None, params, None)
    gevent.sleep(0.3)  # both files are already complete: the older one goes first
    viewer._collect_ended(None, True, "done")
    viewer._collect_task.join(timeout=5)
    ranges = [(v["data_file"], v["first"], v["last"]) for _, v in viewer.seen]
    assert ranges == [
        (master.replace("master", "data_000001"), 1, 4),
        (master.replace("master", "data_000002"), 5, 6),
    ]


def test_resolve_and_listing(viewer, master, tmp_path):
    root = os.path.dirname(master)
    assert viewer.resolve(master) == master
    with pytest.raises(PermissionError):
        viewer.resolve("/etc/passwd")
    with pytest.raises(PermissionError):
        viewer.resolve(root + "_other/x_master.h5")
    assert viewer.resolve(str(tmp_path / "a_master.h5"), extra_roots=[str(tmp_path)])
    assert [d["name"] for d in viewer.datasets(root)] == ["synth_1"]


def test_master_reread_when_a_frame_is_new(tmp_path):
    """A live master that gains a data file is re-read, its mtime unchanged."""
    import shutil

    master = synth.make_dataset(
        str(tmp_path), nx=200, ny=180, nframes=6, per_container=4, nspots=3
    )
    complete = str(tmp_path / "complete_master.h5")
    shutil.copy(master, complete)
    stat = os.stat(master)
    with h5py.File(master, "r+") as f:  # as during the collection: first data file only
        f["/entry/instrument/detector/detectorSpecific/nimages"][()] = 4
        del f["/entry/data/data_000002"]
    os.utime(master, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    cache = nxmx.DatasetCache()
    assert cache.dataset(master).meta.nframes == 4

    # the detector writes the second data file; the mtime has not caught up
    os.replace(complete, master)
    os.utime(master, ns=(stat.st_atime_ns, stat.st_mtime_ns))

    ds, img = cache.frame(master, 5)
    assert ds.meta.nframes == 6 and img.shape == (180, 200)


def test_histogram_from_counts_matches_numpy(master):
    ds = nxmx.EigerDataset(master)
    counts = ds.counts(1, 3)
    hist = nxmx.histogram(counts, ds.mask)
    v = ds.frame(1, 3)
    v = v[np.isfinite(v) & (v > 0)]
    assert list(hist["p"].values()) == np.percentile(v, [50, 90, 99, 99.9]).tolist()
    assert hist["counts"] == np.histogram(v, np.array(hist["edges"]))[0].tolist()
    assert hist["max"] == v.max()
