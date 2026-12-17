"""PX1Reconstruction with its real process and a Redis server of its own."""

import json
import os
import shutil
import socket
import subprocess
import sys
import time

import gevent
import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_reconstruction as phantom

from mxcubecore.HardwareObjects.SOLEIL.PX1.PX1Reconstruction import PX1Reconstruction

pytest.importorskip("redis")
CENTRED = {"phiy": 0.0, "sampx": 0.0, "sampy": 0.0}


@pytest.fixture(scope="module")
def turns():
    sample = phantom.cloud()
    return [phantom.see(sample, zoom, CENTRED, step=6) for zoom in (1, 2)]


@pytest.fixture
def redis_port(tmp_path):
    if not shutil.which("redis-server"):
        pytest.skip("no redis-server")
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    server = subprocess.Popen(
        ["redis-server", "--port", str(port), "--bind", "127.0.0.1", "--save", "", "--dir", str(tmp_path)],
        stdout=subprocess.DEVNULL)
    time.sleep(0.5)
    yield port
    server.terminate()
    server.wait()


def hwobj(port, **properties):
    model = PX1Reconstruction("reconstruction")
    for name, value in {"redis_port": port, "zooms": "3 4 5", **properties}.items():
        model.set_property(name, value)
    model.init()
    model.versions = []
    model.emit = lambda signal, told: model.versions.append(told["version"])
    return model


def give(model, turn):
    return model.add(*turn[:2], turn.pixels_per_mm, turn.beam, turn.at, turn.zoom).get(timeout=100)


def test_the_model_is_kept_for_the_browsers(redis_port, turns):
    model = hwobj(redis_port)
    try:
        assert model.zooms == [3, 4, 5]
        model.start("A1-01")
        for turn in turns:
            told = give(model, turn)
        assert told["crystal"]["centre"] == pytest.approx(phantom.CENTRE, abs=0.008)
        header, voxels = model.model()
        header = json.loads(header)
        count = header["count"]
        assert (header["sample"], header["version"], header["zoom"]) == ("A1-01", 2, 2)
        assert len(voxels) == 14 * count < 6e6
        place = np.frombuffer(voxels, "<i2", 3 * count).reshape(-1, 3) * header["unit"]
        look = np.frombuffer(voxels, np.uint8, 4 * count, 6 * count).reshape(-1, 4)
        crystal = place[look[:, 0] == header["classes"].index("crystal")]
        assert np.median(crystal, axis=0) == pytest.approx(phantom.CENTRE, abs=0.015)
        assert look[:, 3].max() == len(header["sizes"]) - 1
        # Another sample: nothing is left of the last one
        model.start("A1-02")
        gevent.sleep(1)
        assert model.model() is None
        assert model.versions == [0, 1, 2, 0]
    finally:
        model.pool.close()


def test_it_refines_on_its_own_then_stops(redis_port, turns):
    model = hwobj(redis_port)
    model.quiet = 0.1
    try:
        model.start()
        give(model, turns[1])
        with gevent.Timeout(100):
            while not model._refining.ready():
                gevent.sleep(0.2)
        assert 1 < model.versions[-1] <= 1 + model.rounds
    finally:
        model.pool.close()


def test_without_redis_the_goniometer_is_still_told(turns):
    model = hwobj(1)  # nobody there
    try:
        model.start()
        told = give(model, turns[1])
        assert told["crystal"] and "redis_error" in told
        # A turn that shows nothing: told so, and the next one is as before
        empty = turns[1]._replace(frames=np.full_like(turns[1].frames, 180))
        assert give(model, empty) is None
        assert len(give(model, turns[1])["figures"]) == 2
    finally:
        model.pool.close()
