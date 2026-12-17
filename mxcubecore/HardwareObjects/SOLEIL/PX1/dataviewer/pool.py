"""A few persistent worker.py processes, driven cooperatively from gevent.

Each worker answers one request at a time over its pipes; a greenlet that calls
``WorkerPool.call`` waits for its worker and then for the reply without
blocking the hub (gevent.subprocess pipes are cooperative). A worker that dies
or times out is replaced.

Requests are routed by their leading arguments (dataset path, frame, frames
summed): the image, histogram and crops of one frame go to the same worker,
which decodes the frame once and serves the rest from its cache, while
different frames decode in parallel on different workers.
"""
import hashlib
import logging
import os
import pickle
import struct
import sys

import gevent
from gevent import subprocess
from gevent.lock import Semaphore

log = logging.getLogger("HWR")

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker.py")

# leading arguments that identify the decoded data a request needs
AFFINITY_ARGS = 3


class WorkerError(Exception):
    """The worker ran the request and it raised (message from the worker)."""


class _Worker:
    def __init__(self, python, decode_processes, script):
        env = dict(
            os.environ,
            HDF5_USE_FILE_LOCKING="FALSE",
            DATAVIEWER_DECODE_PROCESSES=str(decode_processes),
        )
        self.proc = subprocess.Popen(
            [python, script], stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env
        )

    def call(self, name, args):
        payload = pickle.dumps((name, args), protocol=pickle.HIGHEST_PROTOCOL)
        self.proc.stdin.write(struct.pack(">I", len(payload)) + payload)
        self.proc.stdin.flush()
        header = self._read(4)
        ok, result = pickle.loads(self._read(struct.unpack(">I", header)[0]))
        if not ok:
            raise WorkerError(result)
        return result

    def _read(self, n):
        buf = b""
        while len(buf) < n:
            chunk = self.proc.stdout.read(n - len(buf))
            if not chunk:
                raise EOFError("data viewer worker exited")
            buf += chunk
        return buf

    def close(self):
        try:
            self.proc.kill()
            self.proc.wait()
        except OSError:
            pass


class WorkerPool:
    def __init__(self, size=2, python=None, timeout=60, decode_processes=0, script=WORKER):
        self.size = max(1, int(size))
        self.decode_processes = int(decode_processes)  # per worker, for sums
        self.python = python or sys.executable
        self.timeout = timeout
        self.script = script  # its protocol is worker.py's, see worker.serve
        self._workers = [None] * self.size
        self._locks = [Semaphore() for _ in range(self.size)]

    def _slot(self, args):
        key = repr(args[:AFFINITY_ARGS]).encode()
        return int.from_bytes(hashlib.blake2b(key, digest_size=4).digest(), "big") % self.size

    def call(self, name, *args):
        """Run ``worker.<name>(*args)`` in a worker; raises WorkerError on its errors."""
        slot = self._slot(args)
        with self._locks[slot]:
            if self._workers[slot] is None:
                self._workers[slot] = _Worker(self.python, self.decode_processes, self.script)
            worker = self._workers[slot]
            try:
                with gevent.Timeout(self.timeout):
                    return worker.call(name, args)
            except WorkerError:
                raise
            except BaseException:
                # dead, timed out or interrupted mid-message: its pipe is unusable
                worker.close()
                self._workers[slot] = None
                raise

    def close(self):
        for slot, worker in enumerate(self._workers):
            if worker is not None:
                worker.close()
                self._workers[slot] = None
