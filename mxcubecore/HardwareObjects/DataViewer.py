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
"""Collected-data viewer: diffraction frames for the web data tab, live follow.

Reads NXmx HDF5 datasets (a ``*_master.h5`` plus ``*_data_NNNNNN.h5`` files, as
the DECTRIS file writer produces them). Frames are decoded by a few worker
processes (``dataviewer/worker.py``), so the gevent server never stalls on HDF5
decompression.

While a collection runs, the viewer announces every data file once it is
written, as the ``liveFrame`` signal. It learns about them from the collect
hardware object (``follow_collect``), from a Redis channel the detector side
publishes on (``redis_host``), or from both.

Needs the optional dependencies: pip install "mxcubecore[dataviewer]".
How it works and how to configure it: docs/source/dev/data_viewer.md.

Example yaml configuration::

    class: mxcubecore.HardwareObjects.DataViewer.DataViewer
    configuration:
      data_roots:
        - /data/visitor
      workers: 2
      decode_processes: 3
      follow_collect: true
      redis_host: detector-control
      redis_channel: dectris-frames

Emits:
    liveFrame (dict): a data file was written,
        ``{"master", "data_file", "first", "last"}``, where first and last are
        the frame numbers the file holds.
"""

import glob
import json
import logging
import os
import time

import gevent
import gevent.event

from mxcubecore import HardwareRepository as HWR
from mxcubecore.BaseHardwareObjects import ConfiguredObject, HardwareObject
from mxcubecore.HardwareObjects.dataviewer.pool import WorkerPool

__copyright__ = """Copyright The MXCuBE Collaboration"""
__license__ = "LGPLv3+"

log = logging.getLogger("HWR")

# seconds a data file must stay unchanged before it is read as complete
FILE_SETTLE_TIME = 1.0
# seconds between looks at the data directory while a collection runs
COLLECT_POLL_TIME = 1.0


class DataViewer(HardwareObject):
    """Serves frames of collected datasets and follows running collections."""

    class HOConfig(ConfiguredObject.HOConfig):
        # directories whose datasets may be read (the session's image directory
        # is always allowed)
        data_roots: list[str] = []
        # decoding worker processes, each with its own cache of recent frames
        workers: int = 2
        # processes per worker that decode the frames of a sum in parallel
        # (0: decode in the worker itself)
        decode_processes: int = 3
        # frames summed into one image; the web tab opens with this sum
        default_sum: int = 10
        # follow the collect hardware object's collections
        follow_collect: bool = True
        # master file name of a collection, from the collect "fileinfo"
        master_file: str = "{prefix}_{run_number}_master.h5"
        # Redis server and channel announcing each written data file
        redis_host: str | None = None
        redis_port: int = 6379
        redis_channel: str = "dectris-frames"
        # keys of the master and data file paths in a Redis message (JSON)
        master_key: str = "master"
        data_file_key: str = "frame"

    def __init__(self, name):
        super().__init__(name)
        self.pool = None
        self.data_roots = []
        self.last_live = None
        # newest live sum to prepare; announcements that arrive while one is
        # prepared replace it, so a burst never queues work for stale frames
        self._to_warm = None
        self._warm_wanted = gevent.event.Event()
        self._collect_task = None
        self._collect_done = gevent.event.Event()

    def init(self):
        super().init()
        self.data_roots = [os.path.realpath(r) for r in self.config.data_roots if r]
        self.pool = WorkerPool(
            size=self.config.workers,
            decode_processes=self.config.decode_processes,
        )
        gevent.spawn(self._warm_latest)
        if self.config.redis_host:
            gevent.spawn(self._listen_redis)
        if self.config.follow_collect:
            gevent.spawn(self._connect_collect)

    def _connect_collect(self, attempts=60):
        """Follow the collect object, once the beamline has loaded it."""
        for _ in range(attempts):
            collect = getattr(HWR.beamline, "collect", None)
            if collect is not None:
                collect.connect("collectOscillationStarted", self._collect_started)
                collect.connect("collectOscillationFinished", self._collect_ended)
                collect.connect("collectOscillationFailed", self._collect_ended)
                log.info("DataViewer: following the collections of %s", collect.id)
                return
            gevent.sleep(1)
        log.info("DataViewer: no collect object to follow")

    # ---- frames ----------------------------------------------------------

    def resolve(self, path, extra_roots=()):
        """Real path of ``path`` if it lies under a data root, else PermissionError."""
        real = os.path.realpath(path)
        roots = list(self.data_roots) + [os.path.realpath(r) for r in extra_roots if r]
        if not any(real == r or real.startswith(r.rstrip("/") + "/") for r in roots):
            msg = f"{path} is outside the data directories"
            raise PermissionError(msg)
        return real

    def call(self, name, *args):
        """Run a worker function on a dataset.

        Args:
            name: meta, image, warm, roi, histogram, spots or data_file_range
                (see ``dataviewer/worker.py``).
            args: the dataset path, then the function's own arguments.

        Raises:
            WorkerError: the function raised in the worker.
        """
        return self.pool.call(name, *args)

    def datasets(self, directory, depth=3):
        """Master files under ``directory``, newest first."""
        found = []
        base = directory.rstrip("/").count("/")
        for root, dirs, files in os.walk(directory):
            if root.count("/") - base >= depth:
                dirs[:] = []
            dirs[:] = [d for d in dirs if not d.startswith(".")]
            for name in files:
                if name.endswith("_master.h5"):
                    path = os.path.join(root, name)
                    try:
                        mtime = os.path.getmtime(path)
                    except OSError:
                        continue
                    found.append(
                        {
                            "path": path,
                            "name": name[: -len("_master.h5")],
                            "dir": root,
                            "mtime": mtime,
                        }
                    )
            gevent.sleep(0)
        return sorted(found, key=lambda d: d["mtime"], reverse=True)

    # ---- live follow -------------------------------------------------------

    def announce(self, master, data_file):
        """Tell the clients that ``data_file`` of dataset ``master`` is written.

        Emits ``liveFrame`` with the frames the file holds, and prepares the
        newest sum, which a client that follows the collection asks for next.
        """
        try:
            first, last = self.call("data_file_range", data_file)
        except Exception as ex:  # noqa: BLE001  not readable (yet): skip it
            log.debug("DataViewer: cannot read %s (%s)", data_file, ex)
            return
        self._to_warm = (master, max(first, last - self.config.default_sum + 1))
        self._warm_wanted.set()
        self.last_live = {
            "master": master,
            "data_file": data_file,
            "first": first,
            "last": last,
        }
        self.emit("liveFrame", self.last_live)

    def _warm_latest(self):
        while True:
            self._warm_wanted.wait()
            self._warm_wanted.clear()
            master, frame = self._to_warm
            try:
                self.call("warm", master, frame, self.config.default_sum)
            except Exception as ex:  # noqa: BLE001  only a head start
                log.debug(
                    "DataViewer: could not prepare %s #%d (%s)", master, frame, ex
                )

    # Redis: the detector side publishes {master, frame=<data file>} per file

    def _listen_redis(self):
        import redis

        host, channel = self.config.redis_host, self.config.redis_channel
        delay = 2
        while True:
            try:
                client = redis.StrictRedis(
                    host=host, port=self.config.redis_port, socket_connect_timeout=5
                )
                pubsub = client.pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(channel)
                log.info("DataViewer: following %s on %s", channel, host)
                delay = 2
                while True:
                    message = pubsub.get_message(timeout=1.0)
                    if message and message.get("type") == "message":
                        gevent.spawn(self._redis_message, message["data"])
                    gevent.sleep(0)
            except Exception as ex:  # noqa: BLE001  Redis down or unreachable: retry
                log.warning(
                    "DataViewer: live feed %s on %s unavailable (%s), retry in %d s",
                    channel,
                    host,
                    ex,
                    delay,
                )
                gevent.sleep(delay)
                delay = min(delay * 2, 60)

    def _redis_message(self, raw):
        try:
            data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
            master = data[self.config.master_key]
            data_file = data[self.config.data_file_key]
        except Exception as ex:  # noqa: BLE001  a bad message must not stop the feed
            log.debug("DataViewer: ignored live message %r (%s)", raw, ex)
            return
        gevent.sleep(FILE_SETTLE_TIME)  # let the writer close the file
        self.announce(master, data_file)

    # collect: watch the collection's data files appear

    def _collect_started(self, *args):
        params = next(
            (a for a in args if isinstance(a, dict) and "fileinfo" in a), None
        )
        if params is None:
            return
        info = params["fileinfo"]
        try:
            name = self.config.master_file.format(**info)
        except (KeyError, IndexError, ValueError) as ex:
            log.debug("DataViewer: no master file name from %r (%s)", info, ex)
            return
        master = os.path.join(info.get("directory", ""), name)
        if self._collect_task is not None:
            self._collect_task.kill(block=False)
        self._collect_done.clear()
        self._collect_task = gevent.spawn(self._follow_collect, master)

    def _collect_ended(self, *_args):
        self._collect_done.set()

    def _follow_collect(self, master):
        """Announce each data file of ``master`` once the writer is done with it.

        A file is done when a newer one exists, when it has not changed for
        FILE_SETTLE_TIME, or when the collection has ended.
        """
        pattern = glob.escape(master[: -len("_master.h5")]) + "_data_*.h5"
        announced = set()
        seen = {}  # data file -> (size, mtime) at the previous look
        while True:
            ended = self._collect_done.wait(COLLECT_POLL_TIME)
            if ended:
                gevent.sleep(FILE_SETTLE_TIME)
            files = sorted(glob.glob(pattern))
            for i, data_file in enumerate(files):
                if data_file in announced:
                    continue
                try:
                    st = os.stat(data_file)
                except OSError:
                    continue
                state = (st.st_size, st.st_mtime)
                settled = (
                    seen.get(data_file) == state
                    and time.time() - st.st_mtime >= FILE_SETTLE_TIME
                )
                seen[data_file] = state
                if ended or i < len(files) - 1 or settled:
                    announced.add(data_file)
                    self.announce(master, data_file)
            if ended:
                return
