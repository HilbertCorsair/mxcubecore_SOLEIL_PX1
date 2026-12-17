"""The process that computes the 3D model (reconstruction.py), see
PX1Reconstruction.py. It writes the model to Redis itself: the server only
passes it on to the browsers."""

import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, *[os.pardir] * 4))  # this mxcubecore
sys.path.insert(0, os.path.join(HERE, "dataviewer"))

import numpy as np  # noqa: E402
import worker  # noqa: E402
from redis import Redis  # noqa: E402

from mxcubecore.HardwareObjects.SOLEIL.PX1 import reconstruction as rec  # noqa: E402

model, sample, version = rec.Reconstruction(), None, 0


def start(_route, redis, name):
    """Forget the last sample."""
    global model, sample
    model, sample = rec.Reconstruction(), name
    _client(redis).delete(redis["key"])


def add(_route, redis, frames, omegas, pixels_per_mm, beam, at, zoom):
    """One more turn. Returns what the goniometer needs: see _told."""
    t0 = time.time()
    try:
        model.add(rec.Turn(frames, np.asarray(omegas), pixels_per_mm, beam, at, zoom))
    except Exception:
        # A turn without a level must not stay
        del model.turns[len(model.levels):]
        raise
    model.figures[-1]["seconds"] = time.time() - t0
    return _told(redis)


def refine(_route, redis, i):
    """Turn i again. Returns (bits gained, what add returns)."""
    gained = model.refine(i)
    return gained, _told(redis)


def _told(redis):
    global version
    version += 1
    found, turn = model.crystal(), model.turns[-1]
    told = {
        "version": version,
        "sample": sample,
        "crystal": found and {"centre": found[0].tolist(), "error": found[1]},
        "reference": turn.reference.tolist(),
        "figures": model.figures,
    }
    try:
        publish(redis, told, turn)
    except Exception as error:  # noqa: BLE001  the centring goes on without
        told["redis_error"] = f"{type(error).__name__}: {error}"
    return told


def pack(told, turn):
    """(json, bytes) for the browser. The bytes: for each voxel drawn its
    place, int16 x 3 in units of `unit` mm, then class, probability (0-255),
    grey and level, uint8 x 4, then its normal, int8 x 4 (the last is 0)."""
    drawn = model.surface()
    sizes = [level.size for level in model.levels]
    place, unit = drawn["place"], 1e-4
    header = dict(
        told, unit=unit, count=len(place), sizes=sizes, classes=rec.CLASSES, time=time.time(),
        zoom=turn.zoom, view=[turn.frames.shape[2] / turn.pixels_per_mm, turn.frames.shape[1] / turn.pixels_per_mm],
        beam=[turn.beam[0] / turn.frames.shape[2], turn.beam[1] / turn.frames.shape[1]])
    level = np.searchsorted(-np.array(sizes), -drawn["size"])
    look = np.stack([drawn["class"], (255 * drawn["probability"].astype(float)).round(), drawn["grey"], level], axis=1)
    limit = np.iinfo(np.int16).max
    body = np.rint(place / unit).clip(-limit, limit).astype("<i2").tobytes() + look.astype(np.uint8).tobytes()
    body += np.pad(np.rint(127 * drawn["normal"]), ((0, 0), (0, 1))).astype(np.int8).tobytes()
    return json.dumps(header), body


def _client(redis):
    return Redis(host=redis["host"], port=redis["port"], socket_timeout=5, socket_connect_timeout=2)


def publish(redis, told, turn):
    """The model as one Redis hash, header and voxels together."""
    header, body = pack(told, turn)
    with _client(redis).pipeline(transaction=True) as pipe:
        pipe.hset(redis["key"], mapping={"header": header, "voxels": body, "version": told["version"]})
        pipe.expire(redis["key"], redis["expire"])
        pipe.execute()


if __name__ == "__main__":
    worker.serve({"start": start, "add": add, "refine": refine})
