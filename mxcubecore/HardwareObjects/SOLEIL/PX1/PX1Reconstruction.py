"""The 3D model of the mounted sample, computed as the centring turns it.

Every 360° turn of omega is given to add(); the model (reconstruction.py) is
computed by a process of its own, the centring does not wait for it. Between
the turns, and after the last one, it goes through all the frames again until
they tell nothing more. The model is kept in Redis under one key, for the
Virtual reconstruction tab; `reconstructionChanged` tells of a new version.

Without this object, or without Redis, the centring is the same.

Example xml::

    <object class="SOLEIL.PX1.PX1Reconstruction">
      <redis_host>195.221.8.84</redis_host>  <!-- default: localhost -->
      <zooms>3 4 5</zooms>  <!-- an extra turn at each; none by default -->
      <velocity>20</velocity>  <!-- omega, degrees/s, for the extra turns -->
    </object>
"""

import logging
import os

import gevent

from mxcubecore.BaseHardwareObjects import HardwareObject
from mxcubecore.HardwareObjects.SOLEIL.PX1.dataviewer.pool import WorkerPool

log = logging.getLogger("HWR")

WORKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "reconstruction_worker.py")


class PX1Reconstruction(HardwareObject):
    quiet = 20  # s without a turn before the old ones are gone through again
    rounds = 3  # times at most

    def __init__(self, name):
        super().__init__(name)
        self.pool = self.redis = self.velocity = self.told = None
        self.zooms = []
        self._sample = 0  # its number
        self._refining = None

    def init(self):
        super().init()
        self.zooms = [int(zoom) for zoom in str(self.get_property("zooms") or "").split()]
        self.velocity = float(self.get_property("velocity", 20))
        self.redis = {
            "host": self.get_property("redis_host", "localhost"),
            "port": int(self.get_property("redis_port", 6379)),
            "key": self.get_property("redis_key", "mxcube:px1:reconstruction"),
            "expire": int(self.get_property("expire", 86400)),
        }
        # Going through a turn with all its frames takes longer than adding it
        self.pool = WorkerPool(size=1, timeout=180, script=WORKER)

    def start(self, name=""):
        """Another sample: an empty model."""
        self._sample += 1
        self.told = self._refining = None
        gevent.spawn(self._start, self._sample, name)

    def _start(self, sample, name):
        try:
            self.pool.call("start", "", self.redis, name)
        except Exception as error:
            log.warning("[3D] starting an empty model: %s", error)
        self.emit("reconstructionChanged", {"version": 0, "sample": name})

    def add(self, frames, omegas, pixels_per_mm, beam, at, zoom):
        """Give the model one more turn (reconstruction.Turn). Returns a
        greenlet: get() waits for what the model tells, None if it failed."""
        self._refining = None
        return gevent.spawn(self._add, self._sample, frames, omegas, pixels_per_mm, beam, at, zoom)

    def _add(self, sample, *turn):
        try:
            told = self.pool.call("add", "", self.redis, *turn)
        except Exception as error:
            log.warning("[3D] zoom %s adds nothing to the model: %s", turn[-1], error)
            return None
        if sample != self._sample:
            return None
        figures = told["figures"][-1]
        log.info("[3D] zoom %s: %s", turn[-1], ", ".join(
            "%s %s" % (name, round(value, 2) if isinstance(value, float) else value) for name, value in figures.items()))
        self._tell(told)
        self._refining = gevent.spawn_later(self.quiet, self._refine, sample)
        return told

    def _tell(self, told):
        if told.get("redis_error"):
            log.warning("[3D] the model is not shown, Redis: %s", told["redis_error"])
        self.told = told
        self.emit("reconstructionChanged", {"version": told["version"], "sample": told["sample"]})

    def _refine(self, sample):
        """Go through the turns again until they tell nothing more. Another
        turn, or sample, ends it after the one it is at."""
        me = gevent.getcurrent()
        for _ in range(self.rounds):
            total = 0
            for i in range(len(self.told["figures"])):
                if self._refining is not me or sample != self._sample:
                    return
                try:
                    gained, told = self.pool.call("refine", "", self.redis, i)
                except Exception:
                    log.exception("[3D] refining stopped")
                    return
                if sample != self._sample:
                    return
                total += gained
                self._tell(told)
            bits = sum(figures["bits_per_voxel"] * figures["voxels"] for figures in self.told["figures"])
            log.info("[3D] all the frames again: %.0f bits gained, %.0f left unknown", total, bits)
            if total < 0.01 * bits:
                return

    def model(self):
        """(header, voxels) as bytes, see reconstruction_worker.pack; None
        when there is no model. Raises when Redis cannot be reached."""
        import redis

        client = redis.Redis(host=self.redis["host"], port=self.redis["port"], socket_timeout=5, socket_connect_timeout=2)
        header, voxels = client.hmget(self.redis["key"], "header", "voxels")
        return (header, voxels) if header else None
