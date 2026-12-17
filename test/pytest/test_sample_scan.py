"""The 360° scan on a synthetic sample: a stem, a flat loop and crystals.

The sample is a cloud of absorbing points in (x, u, v), x along the axis,
turned and projected as the PX1 camera sees it: a point is seen on row
axis + u cos ω − v sin ω and blurred by its depth u sin ω + v cos ω.
Frames are the camera's shrunk 4 times, at zoom 2.
"""

import time

import cv2
import numpy as np
import pytest

from mxcubecore.HardwareObjects.SOLEIL.PX1 import sample_scan

HEIGHT, WIDTH, AXIS = 256, 340, 131.0
PPM = 1269 / 4  # zoom 2, frames shrunk 4 times
OFFSET = np.array([14.0, -9.0])  # (u, v) of the pin's axis: not centred yet
LOOP_X, LOOP_PLANE = 220, np.radians(30)  # the loop's plane is 30° from u
CRYSTAL = (226, -8)  # (x, along the loop's plane)


def cloud(crystals=(CRYSTAL,)):
    """Points (x, u, v) and their absorbance per pixel crossed."""
    rng = np.random.default_rng(1)

    def box(lo, hi, density, n):
        return rng.uniform(lo, hi, (n, 3)), np.full(n, density)

    parts = [box((0, -6, -6), (LOOP_X - 34, 6, 6), 0.4, 60000)]  # the stem
    # The loop: a flat disc (x, along the plane, across), a wire around it
    disc = rng.uniform((-35, -35, -1), (35, 35, 1), (60000, 3))
    r = np.hypot(disc[:, 0], disc[:, 1])
    disc, r = disc[r < 35], r[r < 35]
    parts.append((disc + (LOOP_X, 0, 0), np.where(r > 32, 0.5, 0.01)))
    for cx, cy, *size in crystals:  # the crystals: boxes 9 x 9 x 6 unless told
        sx, sy = size or (9, 9)
        parts.append(box((cx - sx / 2, cy - sy / 2, -3), (cx + sx / 2, cy + sy / 2, 3), 0.25, 8000))
    points, absorbance = map(np.concatenate, zip(*parts))
    x, along, across = points.T
    turn = np.array([[np.cos(LOOP_PLANE), -np.sin(LOOP_PLANE)], [np.sin(LOOP_PLANE), np.cos(LOOP_PLANE)]])
    u, v = turn @ np.stack([along, across]) + OFFSET[:, None]
    return x, u, v, absorbance * 0.25  # 4 points per voxel


def frames(points, omegas, glare=(100, 110), focus=0):
    """focus: the depth of the camera's focal plane, 0 on the axis."""
    x, u, v, absorbance = points
    rng = np.random.default_rng(2)
    for omega in omegas:
        w = np.radians(omega)
        y, depth = AXIS + u * np.cos(w) - v * np.sin(w), u * np.sin(w) + v * np.cos(w) - focus
        image = np.zeros((HEIGHT, WIDTH))
        for near, far in ((0, 6), (6, 15), (15, 99)):  # sharp in focus only
            here = (np.abs(depth) >= near) & (np.abs(depth) < far)
            pixel = np.rint(y[here]).astype(int) * WIDTH + np.rint(x[here]).astype(int)
            seen = np.bincount(pixel, absorbance[here], HEIGHT * WIDTH).astype(float)
            image += cv2.GaussianBlur(seen.reshape(HEIGHT, WIDTH), (0, 0), 0.3 + near / 6)
        image = 180 * np.exp(-image)
        if glare[0] <= omega % 360 < glare[1]:  # a reflection, at a few angles
            cv2.circle(image, (LOOP_X - 10, int(AXIS) + 15), 4, 255, -1)
        yield np.clip(image + rng.normal(0, 2, image.shape), 0, 255).astype(np.uint8)


def where(point):
    """(x, u, v) of a point of the loop's plane (x, along)."""
    along = np.array([np.cos(LOOP_PLANE), np.sin(LOOP_PLANE)]) * point[1]
    return np.r_[point[0], along + OFFSET]


OMEGAS = np.arange(0, 360, 1.0) + 7  # one frame per degree


@pytest.fixture(scope="module")
def one_crystal():
    return list(frames(cloud(), OMEGAS))


def test_a_crystal_is_found_and_centred(one_crystal):
    scan = sample_scan.analyse(one_crystal, OMEGAS, PPM)
    assert scan.kind == "crystal"
    assert scan.axis == pytest.approx(AXIS, abs=1)
    assert np.array(scan.target) == pytest.approx(where(CRYSTAL), abs=0.01 * PPM)  # 10 µm


@pytest.mark.parametrize("crystals", [(CRYSTAL,), ()])
@pytest.mark.parametrize("angle, sharp", [(75, 330), (240, 150)])
def test_the_grid_is_drawn_where_the_loop_is_sharp(monkeypatch, angle, sharp, crystals):
    # The pin 20 px off the axis, the focal plane 10 px in front of it: face
    # on, the loop is in focus on one side only, and taller on the other
    offset = 20 * np.array([np.cos(np.radians(angle)), np.sin(np.radians(angle))])
    monkeypatch.setitem(globals(), "OFFSET", offset)
    images = list(frames(cloud(crystals), OMEGAS, focus=10))
    scan = sample_scan.analyse(images, OMEGAS, PPM, crystals=False)
    assert abs((scan.omega - sharp + 180) % 360 - 180) <= 15
    assert size(scan)[1] <= 78  # a loop of 70; 80 and more on the blurred side


def size(scan):
    """The grid's (width, height), pixels."""
    x1, y1, x2, y2 = np.array(scan.box) * PPM
    return np.array([x2 - x1, y2 - y1])


def holds(scan, width, height, blur=8):
    """The grid holds an object this big, with a little blur around it."""
    return ((width, height) <= size(scan)).all() and (size(scan) <= (width + blur, height + blur)).all()


def test_the_grid_is_drawn_on_the_crystal_with_the_loop_face_on(one_crystal):
    scan = sample_scan.analyse(one_crystal, OMEGAS, PPM)
    # The loop's plane is seen face on at ω = −30° (mod 180)
    assert abs((scan.omega - 330 + 90) % 180 - 90) <= 15
    assert holds(scan, 9, 9)


def test_without_crystal_the_loop_is_the_target():
    # A glare shows at 10° of the turn: it is not a crystal
    scan = sample_scan.analyse(list(frames(cloud(crystals=()), OMEGAS)), OMEGAS, PPM)
    assert scan.kind == "loop"
    assert np.array(scan.target[1:]) == pytest.approx(OFFSET, abs=0.005 * PPM)  # 5 µm
    assert holds(scan, 70, 70, blur=15)  # the loop's outline blurs out of focus


def test_several_crystals_make_one_grid():
    crystals = (CRYSTAL, (210, 15))
    scan = sample_scan.analyse(list(frames(cloud(crystals), OMEGAS)), OMEGAS, PPM)
    assert scan.kind == "crystal"
    middle = (where(crystals[0]) + where(crystals[1])) / 2
    assert np.array(scan.target) == pytest.approx(middle, abs=0.01 * PPM)
    # Both, from x = 205.5 to 230.5 and along the loop from -12.5 to 19.5
    assert holds(scan, 25, 32)


def covers(scan, crystal):
    """The grid, around the target at its angle, holds the whole crystal."""
    x, along, width, length = crystal
    target = sample_scan.project(scan, scan.omega)
    corners = [where((x + dx, along + dy)) for dx in (-width / 2, width / 2) for dy in (-length / 2, length / 2)]
    seen = np.array([sample_scan.project(scan._replace(target=corner), scan.omega) for corner in corners]) - target
    x1, y1, x2, y2 = np.array(scan.box) * PPM
    return ((seen >= (x1 - 1, y1 - 1)) & (seen <= (x2 + 1, y2 + 1))).all()


@pytest.mark.parametrize("crystal", [(LOOP_X, 38, 9, 20), (LOOP_X - 15, -34, 9, 20)])
def test_a_crystal_sticking_out_of_the_loop_is_in_the_grid(crystal):
    # From inside the wire (radius 32 to 35) to 9 to 13 px outside the loop,
    # on its widest column or off it, on either side
    scan = sample_scan.analyse(list(frames(cloud((crystal,)), OMEGAS)), OMEGAS, PPM)
    assert scan.kind == "crystal"
    assert covers(scan, crystal)


def test_a_turn_backward_finds_the_same(one_crystal):
    scan = sample_scan.analyse(one_crystal[::-1], OMEGAS[::-1], PPM)
    assert scan.kind == "crystal"
    assert np.array(scan.target) == pytest.approx(where(CRYSTAL), abs=0.01 * PPM)
    assert abs((scan.omega - 330 + 90) % 180 - 90) <= 15  # face on


def test_an_unsure_crystal_has_the_loop_in_its_grid(one_crystal):
    scan = sample_scan.analyse(one_crystal, OMEGAS, PPM, sure=1.1)
    assert scan.kind == "hint"
    assert np.array(scan.target) == pytest.approx(where(CRYSTAL), abs=0.015 * PPM)
    assert covers(scan, (LOOP_X, 0, 60, 60))


def zoom1(images):
    """The frames at zoom 1: half the size, the pin still from the left."""
    scale = 658 / 1269
    to_zoom1 = np.float32([[scale, 0, 60], [0, scale, 60]])
    return [cv2.warpAffine(image, to_zoom1, (WIDTH, HEIGHT), borderMode=cv2.BORDER_REPLICATE) for image in images]


def test_at_zoom1_the_loop_is_the_target_with_its_box(one_crystal):
    scan = sample_scan.analyse(zoom1(one_crystal), OMEGAS, 658 / 4, crystals=False)
    assert scan.kind == "loop"
    assert abs((scan.omega - 330 + 90) % 180 - 90) <= 10  # face on
    assert 70 <= (scan.box[2] - scan.box[0]) * PPM <= 90  # a loop of 70
    assert scan.target[0] == pytest.approx(60 + LOOP_X * 658 / 1269, abs=6)
    assert np.array(scan.target[1:]) == pytest.approx(OFFSET * 658 / 1269, abs=2)


def test_the_loop_of_zoom1_is_looked_for_where_it_was(one_crystal):
    scan = sample_scan.analyse(one_crystal, OMEGAS, PPM, known=(LOOP_X + 10, 40))
    assert scan.kind == "crystal"
    assert np.array(scan.target) == pytest.approx(where(CRYSTAL), abs=0.01 * PPM)


@pytest.mark.parametrize("cut", [2, 3, 6])
def test_frames_cut_by_the_border_do_not_make_the_loop_face_on(one_crystal, cut):
    images, around = [image.copy() for image in one_crystal], np.s_[: int(AXIS), LOOP_X - 6 : LOOP_X + 6]
    for i in range(40, 40 + 4 * cut, 4):
        images[i][around] = 60
    clean, scan = (sample_scan.analyse(f, OMEGAS, PPM, crystals=False) for f in (one_crystal, images))
    assert abs((scan.omega - clean.omega + 90) % 180 - 90) <= 8
    assert scan.box == pytest.approx(clean.box, abs=0.02)


def test_bad_frames_are_left_out(one_crystal):
    bad = list(one_crystal)
    for i in range(0, 360, 20):  # a frame in five of those used, and dark ones
        bad[i] = np.full_like(bad[i], 180 if i % 40 else 5)
    for i in range(0, 360, 40):
        bad[i] = one_crystal[i]
    scan = sample_scan.analyse(bad, OMEGAS, PPM)
    assert scan.kind == "crystal"
    assert np.array(scan.target) == pytest.approx(where(CRYSTAL), abs=0.01 * PPM)


@pytest.mark.parametrize("omegas", [[30], [30, 75], list(range(0, 40, 2)), list(range(360))])
def test_the_goniometer_position_from_sightings(omegas):
    at, beam, ppm = {"phiy": 1.0, "sampx": 0.2, "sampy": -0.3}, (680, 512), 658.0
    du, dv = 0.4, -0.6  # what sampy and sampx are short of
    w = np.radians(omegas)
    y = beam[1] + ppm * (du * np.cos(w) + dv * np.sin(w))
    found = sample_scan.centred(np.stack([np.full(len(w), 900.0), y, omegas], axis=1), at, beam, ppm)
    assert found["phiy"] == pytest.approx(1 - 220 / ppm)
    if len(omegas) > 1:
        assert (found["sampx"], found["sampy"]) == pytest.approx((0.2 + dv, -0.3 + du))
    else:  # on the beam at this omega, the depth left as it was
        moved = np.array([found["sampx"] - 0.2, found["sampy"] + 0.3])
        assert moved @ (np.sin(w[0]), np.cos(w[0])) == pytest.approx((y[0] - 512) / ppm)
        assert moved @ (np.cos(w[0]), -np.sin(w[0])) == pytest.approx(0)


def test_at_zoom1_a_pin_without_loop_has_its_tip_as_the_target():
    images = []
    for omega in np.radians(OMEGAS):
        y = AXIS + 10 * np.cos(omega) + 5 * np.sin(omega)  # (u, v) = (10, -5)
        image = np.full((HEIGHT, WIDTH), 180.0)
        cv2.fillPoly(image, [np.array([(0, y - 60), (0, y + 60), (230, y + 2), (230, y - 2)], np.int32)], 50)
        images.append(np.clip(image + np.random.default_rng(3).normal(0, 2, image.shape), 0, 255).astype(np.uint8))
    scan = sample_scan.analyse(images, OMEGAS, 658 / 4, crystals=False)
    assert 230 - 12 <= scan.target[0] <= 230 + 4  # or the middle of its very end
    assert np.array(scan.target[1:]) == pytest.approx((10, -5), abs=1.5)


def test_a_turn_is_analysed_in_less_than_a_second(one_crystal):
    sample_scan.analyse(one_crystal, OMEGAS, PPM)
    start = time.perf_counter()
    sample_scan.analyse(one_crystal, OMEGAS, PPM)
    assert time.perf_counter() - start < 1
