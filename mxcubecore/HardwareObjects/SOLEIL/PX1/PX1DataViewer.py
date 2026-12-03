"""Collected-data viewer backend: EIGER frames for the web Data tab, live frame feed.

Frames are decoded by a few worker processes (dataviewer/worker.py) so the
gevent server never stalls on HDF5 decompression. The detector publishes each
new data file on a Redis channel (the feed the beamline adxv script follows);
this object re-emits it as ``liveFrame`` with the frame numbers it covers.

Example xml::

    <object class="SOLEIL.PX1.PX1DataViewer">
      <data_roots>/data1-1/proxima1-soleil</data_roots>  <!-- comma separated -->
      <workers>3</workers>
      <decode_processes>3</decode_processes>  <!-- per worker, to decode a sum -->
      <redis_host>195.221.8.84</redis_host>
      <redis_channel>dectris-frames</redis_channel>
      <live>True</live>
    </object>
"""
import json
import logging
import os

import gevent
import gevent.event

from mxcubecore.BaseHardwareObjects import HardwareObject
from mxcubecore.HardwareObjects.SOLEIL.PX1.dataviewer.pool import WorkerPool

log = logging.getLogger("HWR")

# seconds to let the detector finish writing a data file before reading it
# (the beamline adxv script waits the same)
FILE_SETTLE_TIME = 1.0
# frames summed by the Data tab unless the user picks another sum
LIVE_SUM = 10


class PX1DataViewer(HardwareObject):
    def __init__(self, name):
        super().__init__(name)
        self.pool = None
        self.data_roots = []
        self.last_live = None
        self._listener = None
        # newest live sum to prepare; announcements that arrive while one is
        # prepared replace it, so a burst never queues work for stale frames
        self._to_warm = None
        self._warm_wanted = gevent.event.Event()

    def init(self):
        super().init()
        roots = self.get_property("data_roots", "") or ""
        self.data_roots = [os.path.realpath(r.strip()) for r in str(roots).split(",") if r.strip()]
        self.pool = WorkerPool(
            size=self.get_property("workers", 2),
            decode_processes=self.get_property("decode_processes", 3),
        )
        host = self.get_property("redis_host")
        if host and self.get_property("live", True):
            self._listener = gevent.spawn(
                self._listen, host, self.get_property("redis_channel", "dectris-frames")
            )
            gevent.spawn(self._warm_latest)

    # ---- frames ----------------------------------------------------------

    def resolve(self, path, extra_roots=()):
        """Real path of ``path`` if it lies under a data root, else PermissionError."""
        real = os.path.realpath(path)
        roots = list(self.data_roots) + [os.path.realpath(r) for r in extra_roots if r]
        if not any(real == r or real.startswith(r.rstrip("/") + "/") for r in roots):
            raise PermissionError(f"{path} is outside the data directories")
        return real

    def call(self, name, *args):
        """Run a worker function (meta, image, warm, roi, histogram, spots, data_file_range)."""
        return self.pool.call(name, *args)

    def datasets(self, directory, depth=3):
        """EIGER master files under ``directory``, newest first."""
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
                        {"path": path, "name": name[: -len("_master.h5")], "dir": root, "mtime": mtime}
                    )
            gevent.sleep(0)
        return sorted(found, key=lambda d: d["mtime"], reverse=True)

    # ---- live feed ---------------------------------------------------------

    def _listen(self, host, channel):
        import redis

        delay = 2
        while True:
            try:
                client = redis.StrictRedis(host=host, socket_connect_timeout=5)
                pubsub = client.pubsub(ignore_subscribe_messages=True)
                pubsub.subscribe(channel)
                log.info("PX1DataViewer: following %s on %s", channel, host)
                delay = 2
                while True:
                    message = pubsub.get_message(timeout=1.0)
                    if message and message.get("type") == "message":
                        gevent.spawn(self._announce, message["data"])
                    gevent.sleep(0)
            except Exception as ex:  # noqa: BLE001  Redis down or unreachable: retry
                log.warning("PX1DataViewer: live feed %s/%s unavailable (%s), retrying in %d s",
                            host, channel, ex, delay)
                gevent.sleep(delay)
                delay = min(delay * 2, 60)

    def _announce(self, raw):
        try:
            data = json.loads(raw.decode() if isinstance(raw, bytes) else raw)
            master, data_file = data["master"], data["frame"]
            gevent.sleep(FILE_SETTLE_TIME)
            first, last = self.call("data_file_range", data_file)
        except Exception as ex:  # noqa: BLE001  a bad message must not stop the feed
            log.debug("PX1DataViewer: ignored live message %r (%s)", raw, ex)
            return
        # the sum the browser will ask for when it follows: ready before it asks
        self._to_warm = (master, max(first, last - LIVE_SUM + 1))
        self._warm_wanted.set()
        self.last_live = {"master": master, "data_file": data_file, "first": first, "last": last}
        self.emit("liveFrame", self.last_live)

    def _warm_latest(self):
        while True:
            self._warm_wanted.wait()
            self._warm_wanted.clear()
            master, frame = self._to_warm
            try:
                self.call("warm", master, frame, LIVE_SUM)
            except Exception as ex:  # noqa: BLE001  only a head start
                log.debug("PX1DataViewer: could not prepare %s #%d (%s)", master, frame, ex)
