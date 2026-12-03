"""Data viewer worker process: decodes EIGER frames off the MXCuBE server process.

h5py holds the GIL while it decompresses, so reading a 16M frame inside the
gevent server would freeze every client for ~0.3 s. The server instead keeps a
few of these processes running (see pool.py) and sends them requests.

Protocol on stdin/stdout: each message is a 4-byte big-endian length followed
by a pickle. Requests are ``(function_name, args)``; replies are
``(True, result)`` or ``(False, "ExceptionType: message")``. Anything a library
prints goes to stderr, so stdout carries only replies.

Run as a script (``python worker.py``) so that importing it does not pull in
the whole mxcubecore package.
"""
from __future__ import annotations

import os
import pickle
import struct
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import numpy as np  # noqa: E402

import nxmx  # noqa: E402
import spots as spot_picker  # noqa: E402

cache = nxmx.DatasetCache()


def meta(path):
    return cache.dataset(path).meta.as_dict()


def _pixels(arr: np.ndarray, origin, factor=1):
    return {
        "data": np.ascontiguousarray(arr, dtype="<f4").tobytes(),
        "shape": arr.shape,
        "origin": origin,
        "factor": factor,
    }


def tile(path, frame, count, factor, x, y, w, h):
    """Window of the frame max-binned by ``factor`` (a power of two)."""
    if factor < 1 or factor & (factor - 1):
        raise ValueError("factor must be a power of two")
    img = cache.layer(path, frame, count, factor)
    out, origin = nxmx.roi(img, x, y, w, h)
    return _pixels(out, origin, factor)


def roi(path, frame, count, x, y, w, h):
    _, img = cache.frame(path, frame, count)
    out, origin = nxmx.roi(img, x, y, w, h)
    return _pixels(out, origin)


def histogram(path, frame, count):
    _, img = cache.frame(path, frame, count)
    return nxmx.histogram(img)


def spots(path, frame, count):
    _, img = cache.frame(path, frame, count)
    return spot_picker.find_spots(img)


def data_file_range(path):
    """First and last image numbers held by one EIGER data file."""
    import h5py

    with h5py.File(path, "r") as f:
        d = f["/entry/data/data"]
        low = int(d.attrs.get("image_nr_low", 1))
        high = int(d.attrs.get("image_nr_high", low + d.shape[0] - 1))
    return low, high


def ping(*_routing):
    """Process id of the worker that answered (arguments only steer the routing)."""
    return os.getpid()


FUNCTIONS = {f.__name__: f for f in (meta, tile, roi, histogram, spots, data_file_range, ping)}


def _read_exact(stream, n):
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            return None
        buf += chunk
    return buf


def main():
    # keep the real stdout for replies; send everything else printed to stderr
    replies = os.fdopen(os.dup(1), "wb", buffering=0)
    os.dup2(2, 1)
    requests = sys.stdin.buffer
    while True:
        header = _read_exact(requests, 4)
        if header is None:
            return  # server closed the pipe
        name, args = pickle.loads(_read_exact(requests, struct.unpack(">I", header)[0]))
        try:
            reply = (True, FUNCTIONS[name](*args))
        except Exception as ex:  # noqa: BLE001  reported back to the caller
            reply = (False, f"{type(ex).__name__}: {ex}")
        payload = pickle.dumps(reply, protocol=pickle.HIGHEST_PROTOCOL)
        replies.write(struct.pack(">I", len(payload)) + payload)


if __name__ == "__main__":
    main()
