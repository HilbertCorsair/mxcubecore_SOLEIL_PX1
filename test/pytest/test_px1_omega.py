"""The omega moves of the automatic centring, and of what follows it.

The real PX1MiniDiff centring runs on a simulated goniometer and camera: the
sample of test_sample_scan.py, moved by the goniometer's axes as on PX1.
"""

import glob
import importlib
import math
import os
import sys
import time
import types
from contextlib import contextmanager

import cv2
import gevent
import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(__file__))
import test_sample_scan as sample

for name in ("redis_camera", "zmq", "zmq.green"):  # not installed everywhere
    try:
        importlib.import_module(name)
    except ImportError:
        sys.modules[name] = types.ModuleType(name)
        sys.modules[name].camera = None

from mxcubecore.HardwareObjects import sample_centring
from mxcubecore.HardwareObjects.SOLEIL.PX1 import PX1MiniDiff as minidiff
from mxcubecore.HardwareObjects.SOLEIL.PX1.px1_wait import nearest

WIDTH, HEIGHT = 1360, 1024
PPM = {"zoom1": 658.0, "zoom2": 1269.0}
SPEED = 180  # degrees per second


@pytest.mark.parametrize("angle, current, expected", [(-40, 680, 680), (0, 1040, 1080), (200, -40, -160), (-40, 100, -40)])
def test_nearest_is_the_same_angle_within_half_a_turn(angle, current, expected):
    assert nearest(angle, current) == expected


class Smargon:
    """Four axes; omega takes its time, every omega move is written down."""

    def __init__(self):
        self.at = {"xOffset": 0.0, "yOffset": 0.0, "zOffset": 0.0}
        self.held = {}  # axis: the lowest it gets to
        self.start, self.target, self.t0 = -40.0, -40.0, 0.0
        self.turns, self.translations = [], []

    def get_position(self, axis):
        if axis != "omega":
            return self.at[axis]
        way = self.target - self.start
        done = min(abs(way), max(0, time.time() - self.t0) * SPEED)
        return self.start + math.copysign(done, way)

    def move_motors(self, targets, wait=False):
        self.wait_settled()
        targets = dict(targets)
        omega = targets.pop("omega", self.target)
        if abs(omega - self.target) > 0.01:
            self.turns.append(omega - self.target)
        if targets:
            self.translations.append(len(self.turns))
        self.at.update({axis: max(value, self.held.get(axis, value)) for axis, value in targets.items()})
        self.start, self.target, self.t0 = self.target, omega, time.time()
        if wait:
            self.wait_settled()

    @contextmanager
    def procedure(self, name):
        yield self

    def move_motors_relative(self, deltas, wait=False):
        self.move_motors({axis: self.at[axis] + delta for axis, delta in deltas.items()}, wait)

    def wait_settled(self, timeout=None):
        while self.get_position("omega") != self.target:
            gevent.sleep(0.002)


class Axis:
    reference_position = None

    def __init__(self, smargon, motor_name):
        self.smargon, self.motor_name, self.motor = smargon, motor_name, self

    def get_position(self):
        return self.smargon.get_position(self.motor_name)

    def get_limits(self):
        return -20, 20

    def sync_move(self, position, wait=True):
        self.smargon.move_motors({self.motor_name: position}, wait)

    def wait_ready(self):
        self.smargon.wait_settled()


class Beamline:
    """PX1MiniDiff on the simulated goniometer and camera."""

    def __init__(self, frames, monkeypatch, tmp_path):
        self.frames, self.zoom, self.smargon = frames, "zoom1", Smargon()
        # Rendered 4 times smaller, for speed. Brighter in the middle
        y, x = np.mgrid[-1 : 1 : HEIGHT // 4 * 1j, -1 : 1 : WIDTH // 4 * 1j]
        self.light = (190 * np.exp(-0.5 * (x**2 + y**2))).astype(np.float32)
        self.noise = np.random.default_rng(0).normal(0, 1, y.shape).astype(np.float32)
        self.pin, self.lag = True, 0  # lag, s: the camera's
        self.drift = lambda: 0  # camera pixels the sample is still off by
        self.md = md = minidiff.PX1MiniDiff.__new__(minidiff.PX1MiniDiff)
        md.smargon, md.finder, md.pictures, md.scan = self.smargon, "classical", str(tmp_path), None
        md.light_arm = types.SimpleNamespace(_adjust_light_level=lambda: None)
        # As after a start of the server: the calibration was never read, and
        # the zoom, at zoom 1 already, will not move
        md.beam_position = [700, 500]
        md.beam_x = md.beam_y = None
        md.pixels_per_mm_x = md.pixels_per_mm_y = 0
        md.emit = lambda *args: None
        positions = {zoom: {"calibrationData": {
            "pixelsPerMmY": ppm, "pixelsPerMmZ": ppm, "beamPositionX": 700, "beamPositionY": 500}}
            for zoom, ppm in PPM.items()}
        zoom = types.SimpleNamespace(
            positions=positions, get_value=lambda: self.zoom, get_properties=lambda: positions[self.zoom])
        md.get_object_by_role = {"zoom": zoom}.get
        roles = {"phi": "omega", "phiy": "xOffset", "sampx": "zOffset", "sampy": "yOffset"}
        self.axes = {role: Axis(self.smargon, axis) for role, axis in roles.items()}
        md.motor_hwobj_dict = {**self.axes, "zoom": zoom}
        md.get_omega_position = self.axes["phi"].get_position
        md._zoom_member, md._zoom_at = str, lambda member: member == self.zoom
        md.emit_progress_message = lambda message: None
        md.wait_fresh_frame = lambda *args, **kwargs: gevent.sleep(0.005)
        md.takePictureAnalysis = lambda *args, **kwargs: (self.get_rgbimage(), str(tmp_path / "img.jpg"))
        monkeypatch.setattr(minidiff, "camera", lambda: self)
        monkeypatch.setattr(sample_centring, "SAVED_INITIAL_POSITIONS", {}, raising=False)

    def get_image_id(self):
        return int(time.time() * 300)

    def see(self, x, y):
        """The camera pixel of the phantom's pixel (x, y), the pin's at omega."""
        scale, at, w = PPM[self.zoom] / sample.PPM, self.smargon.at, math.radians(self.smargon.get_position("omega"))
        across = math.cos(w) * at["yOffset"] + math.sin(w) * at["zOffset"]
        ppm = PPM[self.zoom]
        return (scale * (x - 170) + 680 + at["xOffset"] * ppm + self.drift(),
                scale * (y - sample.AXIS) + 500 - across * ppm)

    def get_rgbimage(self):
        seen = self.light + self.noise
        if self.pin:
            t0 = self.smargon.t0
            self.smargon.t0 += self.lag  # omega as it was then
            omega = self.smargon.get_position("omega")
            (x0, y0), (x1, _) = self.see(0, 0), self.see(1, 0)
            scale, left = (x1 - x0) / 4, 2000  # the stem goes on to the left
            frame = self.frames[round(omega - 7) % 360]
            frame = cv2.copyMakeBorder(frame, 0, 0, left, 0, cv2.BORDER_REPLICATE)
            to_camera = np.float32([[scale, 0, (x0 - 1.5) / 4 - left * scale], [0, scale, (y0 - 1.5) / 4]])
            through = cv2.warpAffine(
                frame, to_camera, seen.shape[::-1], borderValue=180) / np.float32(180)
            # Out of focus as it is far from the axis
            at, w = self.smargon.at, math.radians(omega)
            depth = abs(math.cos(w) * at["zOffset"] - math.sin(w) * at["yOffset"])
            if depth > 0.05:
                through = cv2.GaussianBlur(through, (0, 0), 5 * depth * PPM[self.zoom] / 658)
            seen = self.light * through + self.noise
            self.smargon.t0 = t0
        seen = cv2.resize(seen.clip(0, 255).astype(np.uint8), (WIDTH, HEIGHT), interpolation=cv2.INTER_NEAREST)
        return cv2.cvtColor(seen, cv2.COLOR_GRAY2RGB)

    def off_beam(self, point):
        """Where a point of the sample is seen from the beam, mm."""
        x, u, v = sample.where(point)
        w = math.radians(self.smargon.get_position("omega"))
        seen = self.see(x, sample.AXIS + u * math.cos(w) - v * math.sin(w))
        return np.subtract(seen, (700, 500)) / PPM[self.zoom]

    def centre(self, zoom):
        self.zoom, ppm = zoom, PPM[zoom]
        axes = [self.axes[role] for role in ("phi", "phiy", "sampy", "sampx", "sampy")]
        return self.md._px1_center(*axes, ppm, ppm, 700, 500, 0, 3, 120, "LOOP", automatic=True)


@pytest.fixture(scope="module")
def frames():
    return list(sample.frames(sample.cloud(), sample.OMEGAS))


@pytest.fixture
def beamline(frames, monkeypatch, tmp_path):
    return Beamline(frames, monkeypatch, tmp_path)


TIP = (sample.LOOP_X + 35, 0)
# (right, up, deep), mm
MOUNTS = [(0, 0, 0.5), (0, 0.9, 0.9), (0, 1.1, -1.1), (1.2, -1.2, 0.3), (2.5, 1.1, 1.1), (4.5, 0, 0.3),
          (-1.3, 0.9, 0.9), (-2.2, 0, 0), (-2.2, 1.1, -1.1)]


def mounted(beamline, right, up=0.0, deep=0.0):
    beamline.smargon.at.update(xOffset=right, yOffset=up, zOffset=deep)


def lit(beamline):
    beamline.zoom = "zoom1"


@pytest.mark.parametrize(("right", "up", "deep"), MOUNTS)
def test_a_sample_mounted_anywhere_ends_centred(beamline, right, up, deep):
    mounted(beamline, right, up, deep)
    lit(beamline)
    beamline.md.position()
    assert np.abs(beamline.off_beam(TIP)).max() < 0.1
    beamline.axes["phi"].sync_move(beamline.smargon.target + 90)  # at any omega
    assert np.abs(beamline.off_beam(TIP)).max() < 0.1
    assert beamline.centre("zoom1")
    assert np.abs(beamline.off_beam((sample.LOOP_X, 0))).max() < 0.04
    assert beamline.centre("zoom2")
    assert beamline.md.scan[0].kind == "crystal"
    assert np.abs(beamline.off_beam(sample.CRYSTAL)).max() < 0.015
    # No scan went the same way as the one before
    assert [turn for turn in beamline.smargon.turns if abs(turn) == 360] in ([360, -360], [-360, 360])


@pytest.mark.parametrize("lag", [0.05, 0.1])
def test_a_camera_late_on_omega_does_not_lose_the_sample(beamline, lag):
    beamline.lag = lag  # 9° and 18° late while omega turns
    mounted(beamline, 2.5, 0.9, 0.9)
    lit(beamline)
    beamline.md.position()
    assert beamline.centre("zoom1")
    assert beamline.centre("zoom2")
    assert np.abs(beamline.off_beam(sample.CRYSTAL)).max() < 0.03


@pytest.mark.parametrize("speed", [90, 180])
@pytest.mark.parametrize("fps", [8, 12, 16, 25])
def test_a_slow_camera_does_not_lose_the_sample(beamline, monkeypatch, fps, speed):
    monkeypatch.setitem(globals(), "SPEED", speed)
    beamline.get_image_id = lambda: int(time.time() * fps)
    mounted(beamline, 2.5, 1.1, 1.1)
    lit(beamline)
    beamline.md.position()
    assert np.abs(beamline.off_beam(TIP)).max() < 0.1


def test_a_thick_stem_is_followed_after_a_search(beamline):
    half, end = int(0.3 * sample.PPM), int(sample.LOOP_X - 0.5 * sample.PPM)
    beamline.frames = [frame.copy() for frame in beamline.frames]
    for frame in beamline.frames:
        frame[int(sample.AXIS) - half : int(sample.AXIS) + half, :end] = 50
    mounted(beamline, 2.4, 1.35, 0)
    lit(beamline)
    beamline.smargon.start = beamline.smargon.target = 0.0
    beamline.md.position()
    assert len(beamline.smargon.turns) > 1  # it was searched for
    assert np.abs(beamline.off_beam(TIP)).max() < 0.1


def test_a_dark_view_is_lit_again_and_never_taken_for_an_empty_one(beamline):
    lit(beamline)
    light, beamline.light = beamline.light, beamline.light * 0.04
    with pytest.raises(minidiff.DarkView) as error:
        beamline.md.position()
    assert error.value.abort_queue
    assert not beamline.smargon.turns and not beamline.smargon.translations
    beamline.md.light_arm._adjust_light_level = lambda: setattr(beamline, "light", light)
    beamline.md.position()
    assert np.abs(beamline.off_beam(TIP)).max() < 0.1


def test_a_good_mount_takes_a_quarter_turn_and_two_scans(beamline):
    lit(beamline)
    beamline.md.position()
    assert beamline.smargon.turns == [-90]
    beamline.centre("zoom1")
    assert beamline.smargon.turns == [-90, 360]
    beamline.centre("zoom2")
    assert beamline.smargon.turns[:3] == [-90, 360, -360]
    assert len(beamline.smargon.turns) == 4 and abs(beamline.smargon.turns[3]) <= 91
    assert abs((beamline.smargon.target - 330 + 90) % 180 - 90) <= 6  # the loop face on


def test_an_empty_goniometer_is_given_up(beamline):
    beamline.pin = False
    lit(beamline)
    with pytest.raises(RuntimeError, match="no sample"):
        beamline.md.position()
    assert beamline.smargon.turns == [-90] * 4 + [90] * 4 + [-90] * 4
    assert beamline.smargon.translations == [4, 8]
    assert beamline.smargon.at["xOffset"] == pytest.approx(2 * 700 / 658, abs=0.01)


def test_an_axis_at_its_limit_or_stuck_is_told(beamline):
    mounted(beamline, 4.5)
    lit(beamline)
    beamline.axes["phiy"].get_limits = lambda: (2, 20)
    with pytest.raises(RuntimeError, match="phiy would go to .* limits"):
        beamline.md.position()
    assert beamline.smargon.at["xOffset"] > 2
    del beamline.axes["phiy"].get_limits
    beamline.smargon.held = {"xOffset": 1.5}
    with pytest.raises(RuntimeError, match="phiy stopped at 1.500"):
        beamline.md.position()


def test_the_report_pictures_come_from_the_scan(beamline):
    beamline.centre("zoom1"), beamline.centre("zoom2")
    omega = beamline.smargon.target
    pictures = [beamline.md.scan_picture(omega + turn) for turn in (0, 120, 240)]
    assert beamline.smargon.target == omega
    for turn, picture in zip((0, 120, 240), pictures):
        beamline.axes["phi"].sync_move(omega + turn)
        live, box = beamline.get_rgbimage(), np.s_[350:650, 550:850]  # around the beam
        assert picture.shape == live.shape
        assert np.corrcoef(picture[box].ravel(), live[box].ravel())[0, 1] > 0.9


def test_nothing_is_sent_while_the_pin_still_moves(beamline):
    arrival = time.time() + 1
    beamline.drift = lambda: -400 * max(0, arrival - time.time())
    move, sent = beamline.smargon.move_motors, []
    beamline.smargon.move_motors = lambda *args, **kwargs: (sent.append(time.time()), move(*args, **kwargs))
    assert beamline.centre("zoom1")
    assert sent[0] > arrival - 0.1


def test_the_loop_is_turned_face_on_for_a_grid_at_zoom1(beamline):
    assert beamline.centre("zoom1")
    beamline.md.turn_face_on()
    assert abs((beamline.smargon.target - beamline.md.scan[0].omega + 90) % 180 - 90) <= 1
    turns = len(beamline.smargon.turns)
    beamline.md.turn_face_on()
    assert len(beamline.smargon.turns) == turns
    assert beamline.md.estimate_click(beamline.get_rgbimage())[0] > 0


def test_a_scan_is_not_used_once_the_sample_has_moved(beamline, monkeypatch):
    assert beamline.centre("zoom1")
    monkeypatch.setattr(beamline.md, "_scan_grid", lambda *args: "the scan's", raising=False)
    assert beamline.md.estimate_click(beamline.get_rgbimage()) == "the scan's"
    beamline.smargon.at["xOffset"] += 0.1
    turns = len(beamline.smargon.turns)
    assert beamline.md.estimate_click(beamline.get_rgbimage()) != "the scan's"
    assert beamline.md.scan_picture(0) is None
    beamline.md.turn_face_on()
    assert len(beamline.smargon.turns) == turns


@pytest.mark.parametrize("size", [0, float("nan")])
def test_no_grid_is_drawn_on_nothing(size):
    xray = pytest.importorskip("mxcubecore.HardwareObjects.SOLEIL.PX1.PX1XrayCentring")
    centring = xray.PX1XrayCentring.__new__(xray.PX1XrayCentring)
    calibration = {"calibrationData": {"pixelsPerMmY": 1269, "pixelsPerMmZ": 1269}}
    md = types.SimpleNamespace(
        takePictureAnalysis=lambda: (np.zeros((HEIGHT, WIDTH, 3), np.uint8), "img.jpg"),
        estimate_click=lambda *args, **kwargs: (size, size, 0.5, 0.5),
        zoom=types.SimpleNamespace(get_value=lambda: "zoom2", positions={"zoom2": calibration}))
    with pytest.raises(RuntimeError, match="no loop and no crystal"):
        centring.generateGridFromAnalysis(md)


def test_the_murko_centring_does_without_the_positioning():
    xray = pytest.importorskip("mxcubecore.HardwareObjects.SOLEIL.PX1.PX1XrayCentring")
    centring, prepared = xray.PX1XrayCentring.__new__(xray.PX1XrayCentring), []
    centring._prepare_optical = lambda zoom, timeout: prepared.append(zoom)
    centring.minidiff = types.SimpleNamespace(finder="murko")  # no position()
    assert centring.run_positioning() and prepared == ["zoom1"]


def test_a_failed_scan_at_zoom1_is_made_again_the_other_way(beamline, monkeypatch):
    analyse, calls = minidiff.sample_scan.analyse, []

    def fails_once(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise ValueError("the loop is not in view all along the turn")
        return analyse(*args, **kwargs)

    monkeypatch.setattr(minidiff.sample_scan, "analyse", fails_once)
    assert beamline.centre("zoom1")
    assert beamline.smargon.turns == [-90, 360, -90, 360]
    monkeypatch.setattr(minidiff.sample_scan, "analyse", lambda *args, **kwargs: 1 / 0)
    with pytest.raises((RuntimeError, ZeroDivisionError)):
        beamline.centre("zoom1")


def test_a_failed_scan_at_zoom2_takes_the_loop_of_zoom1(beamline, monkeypatch):
    beamline.centre("zoom1")
    monkeypatch.setattr(minidiff.sample_scan, "analyse", lambda *args, **kwargs: 1 / 0)
    assert beamline.centre("zoom2")
    assert np.abs(beamline.off_beam((sample.LOOP_X, 0))).max() < 0.04
    assert abs((beamline.smargon.target - 330 + 90) % 180 - 90) <= 10  # face on
    width, height, y, x = beamline.md.estimate_click(beamline.get_rgbimage())
    assert 0.15 < width < 0.35 and (x * WIDTH, y * HEIGHT) == pytest.approx((700, 500), abs=40)


def test_both_scans_failed_is_a_failed_centring(beamline, monkeypatch):
    monkeypatch.setattr(minidiff.sample_scan, "analyse", lambda *args, **kwargs: 1 / 0)
    with pytest.raises((RuntimeError, ZeroDivisionError)):
        beamline.centre("zoom1")
    with pytest.raises((RuntimeError, ZeroDivisionError)):
        beamline.centre("zoom2")


def test_a_sample_lost_after_zoom1_is_not_centred(beamline):
    beamline.centre("zoom1")
    beamline.pin = False
    with pytest.raises((RuntimeError, ZeroDivisionError)):
        beamline.centre("zoom2")


def test_drawing_and_scanning_the_grid_do_not_turn_omega():
    xray = pytest.importorskip("mxcubecore.HardwareObjects.SOLEIL.PX1.PX1XrayCentring")
    centring = xray.PX1XrayCentring.__new__(xray.PX1XrayCentring)
    centring.omega_relative, centring.omega_saved, centring.snapshot_files = 120, 330, []
    centring.get_prefix = lambda: "x"
    centring.save_snapshot = lambda filename: None
    asked = []
    centring.minidiff = types.SimpleNamespace(scan_picture=asked.append)  # no scan: None
    centring.collect_snapshots("/nowhere")  # and no omega motor to turn
    assert asked == [450, 570]
    assert centring.snapshot_files == ["/nowhere/x_snapshot_0.jpg", None, None]


def test_no_move_after_the_grid_turns_more_than_half_a_turn():
    omega = saved = -40 + 2 * 360  # the grid is drawn here
    moves = []

    def go(target):
        nonlocal omega
        moves.append(target - omega)
        omega = target

    go(nearest(saved, omega))  # mesh start
    for line in (1, 2):  # line scans
        go(nearest(saved + 120 * line, omega))
    go(nearest(saved, omega))  # finalize: the centred position
    go(nearest(0, omega))  # collect start
    go(omega + 360)  # the collect itself
    go(nearest(-40, omega))  # back to the mount angle
    assert moves[0] == 0
    assert max(abs(move) for move in moves[:-2] + moves[-1:]) <= 180
    assert sum(abs(move) for move in moves) == 120 * 3 + 40 + 360 + 40
    assert omega % 360 == -40 % 360


class Model:
    """The 3D model, as told: the crystal off the reference by each of offs."""

    velocity, zooms = 360, [2]

    def __init__(self, *offs, error=0.002):
        self.offs, self.error, self.turns = list(offs), error, []

    def start(self, name=""):
        self.turns = []

    def add(self, frames, omegas, pixels_per_mm, beam, at, zoom):
        self.turns.append((frames.shape, pixels_per_mm, zoom))
        reference = np.array([-at["phiy"], at["sampy"], -at["sampx"]])
        off = self.offs.pop(0) if len(self.turns) > 2 and self.offs else (0, 0, 0)
        told = off and {"crystal": {"centre": (reference + off).tolist(), "error": self.error}, "reference": reference.tolist()}
        return types.SimpleNamespace(get=lambda timeout=None: told)


@pytest.fixture
def modelled(beamline):
    """A sample centred at zoom 1 and 2, with a model; speeds are written down."""
    beamline.speeds, smargon = [], beamline.smargon
    smargon.at["velocity"] = 100.0
    smargon.move = lambda name, value, wait=False: (beamline.speeds.append(value), smargon.at.update({name: value}))
    beamline.md.reconstruction = Model()
    beamline.md.position()
    beamline.centre("zoom1")
    beamline.centre("zoom2")
    return beamline


def test_the_model_gets_the_turns_of_the_centring(modelled):
    (one, two) = modelled.md.reconstruction.turns
    assert one[0][1:] == two[0][1:] == (HEIGHT // 2, WIDTH // 2)
    assert (one[1:], two[1:]) == ((329.0, 1), (634.5, 2))
    assert modelled.md.scan[1].half is None  # not kept twice


def test_a_saved_turn_has_what_it_takes_to_be_replayed(modelled):
    md = modelled.md
    gevent.sleep(1.1)  # the files are named to the second
    turn = md._turn(360)
    md._to_model(turn)
    gevent.get_hub().threadpool.join()
    saved = np.load(max(glob.glob(os.path.join(md.pictures, "scan_*.npz"))))
    assert (saved["frames"] == turn.half).all() and (saved["omegas"] == turn.omegas).all()
    assert (saved["frames"].shape, float(saved["pixels_per_mm"]), int(saved["zoom"])) == md.reconstruction.turns[-1]
    assert saved["beam"] == pytest.approx([(md.beam_x - 0.5) / 2, (md.beam_y - 0.5) / 2])
    assert {axis: float(saved[axis]) for axis in ("phiy", "sampx", "sampy")} == pytest.approx(turn.at)


def test_the_crystal_goes_to_the_axis_when_it_is_off_it(modelled):
    md, at = modelled.md, dict(modelled.smargon.at)
    md.reconstruction.offs = [(0.02, 0.015, -0.01)]
    box, seen = np.array(md.scan[0].box), np.array(md.scan[0].target)
    md.reconstruct()
    moved = {axis: modelled.smargon.at[axis] - at[axis] for axis in ("xOffset", "yOffset", "zOffset")}
    assert moved == pytest.approx({"xOffset": -0.02, "yOffset": 0.015, "zOffset": 0.01})
    # The grid is still around the same things
    assert md._is_placed()
    x, u, v = (np.array(md.scan[0].target) - seen) / md.scan[1].pixels_per_mm
    assert (x, u, v) == pytest.approx((0.02, 0.015, -0.01))
    w = math.radians(md.scan[0].omega)
    off = np.array([0.02, 0.015 * math.cos(w) + 0.01 * math.sin(w)])
    assert np.array(md.scan[0].box) == pytest.approx(box - np.tile(off, 2))
    assert modelled.speeds == [360, 100.0]


@pytest.mark.parametrize("off, error", [((0.002, 0.003, 0), 0.002), ((0.01, 0.01, 0), 0.02), (None, 0.002)])
def test_nothing_moves_for_less_than_is_known(modelled, off, error):
    md, at = modelled.md, dict(modelled.smargon.at)
    md.reconstruction.offs, md.reconstruction.error = [off], error
    md.reconstruct()
    assert modelled.smargon.at == at


def test_a_wild_model_or_a_failed_turn_leaves_the_sample(modelled, monkeypatch):
    md, at = modelled.md, dict(modelled.smargon.at)
    md.reconstruction.offs = [(0.3, 0, 0)]
    with pytest.raises(RuntimeError, match="from where the scan put it"):
        md.reconstruct()

    def stuck(*args):
        raise RuntimeError("omega did not turn")

    monkeypatch.setattr(md, "_turn", stuck)
    with pytest.raises(RuntimeError, match="did not turn"):
        md.reconstruct()
    assert modelled.smargon.at == at and md._is_placed()
    assert modelled.speeds == [360, 100.0] * 2  # always set back
