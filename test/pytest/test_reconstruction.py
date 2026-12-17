"""The 3D model on a synthetic sample that has one of everything.

A cloud of absorbing points on the canvas (X along the omega axis, U, V), mm,
each with the class it belongs to: the base, the stem, the loop's translucent
wire (it absorbs on its surface only), the frozen liquid, a crystal (its faces
show), ice. It is seen as the camera does, at any zoom: blurred by the optics,
more so out of focus. A glare shows at a few angles.
"""

import cv2
import numpy as np
import pytest

from mxcubecore.HardwareObjects.SOLEIL.PX1 import reconstruction as rec

PPM = {1: 658 / 2, 2: 1269 / 2, 3: 1894 / 2, 4: 2632 / 2, 5: 3335 / 2}  # half size frames
WIDTH, HEIGHT, AXIS, BEAM = 680, 512, 258.0, (345.0, 250.0)
PLANE = np.radians(30)  # the loop's plane, from U
CRYSTAL = np.array([0.02, 0.015, 0.0])  # (x, along the plane, across), mm
SIZE = np.array([0.06, 0.05, 0.03])


def cloud():
    """(points [n, 3], absorbance of each, class of each)."""
    rng = np.random.default_rng(1)
    parts = []

    def add(name, points, per_mm3, volume):
        parts.append((points, np.full(len(points), per_mm3 * volume / len(points)), name))

    def rod(x0, x1, r0, r1, n):
        x = rng.uniform(x0, x1, n)
        r = (r0 + (x - x0) / (x1 - x0) * (r1 - r0)) * np.sqrt(rng.uniform(0, 1, n))
        w = rng.uniform(0, 2 * np.pi, n)
        return np.stack([x, r * np.cos(w), r * np.sin(w)], axis=1)

    add("base", rod(-1.2, -0.6, 0.25, 0.12, 80000), 15, 0.066)
    add("stem", rod(-0.6, -0.13, 0.03, 0.02, 40000), 40, 0.00095)
    # The wire: a tube of 16 µm, round a ring of 0.13 mm, that absorbs at its surface
    t, s = rng.uniform(0, 2 * np.pi, (2, 60000))
    r = 0.13 + 0.008 * np.cos(s)
    add("wire", np.stack([r * np.cos(t), r * np.sin(t), 0.008 * np.sin(s)], axis=1), 30, 0.000165)
    disc = rng.uniform(-1, 1, (60000, 3)) * (0.122, 0.122, 0.006)
    add("liquid", disc[np.hypot(disc[:, 0], disc[:, 1]) < 0.122], 2, 0.00056)
    box = rng.uniform(-0.5, 0.5, (60000, 3))
    face = rng.integers(0, 3, 40000)
    box[np.arange(40000), face] = np.sign(box[np.arange(40000), face]) / 2
    add("crystal", box * SIZE + CRYSTAL, 25, 0.00009)
    ice = rng.normal(0, 0.008, (15000, 3)) + (0.07, -0.17, 0)
    ice += 0.006 * np.sign(np.sin(ice * 900))
    add("ice", ice, 40, 0.00002)
    points = np.concatenate([p for p, _, _ in parts])
    along, across = points[:, 1].copy(), points[:, 2].copy()
    points[:, 1] = along * np.cos(PLANE) - across * np.sin(PLANE)
    points[:, 2] = along * np.sin(PLANE) + across * np.cos(PLANE)
    return points, np.concatenate([a for _, a, _ in parts]), np.concatenate([np.full(len(p), n) for p, _, n in parts])


def see(sample, zoom, at, step=2, start=0.0, way=1, lag=0.0, glare=(100, 110), psf=0.002):
    """The Turn the camera records."""
    points, absorbance, _ = sample
    ppm, rng = PPM[zoom], np.random.default_rng(zoom)
    omegas = start + way * np.arange(0, 360, step)
    coarse = max(1, int(ppm * 0.0015 + 0.5))  # rendered no finer than the optics
    w, h, p = WIDTH // coarse, HEIGHT // coarse, ppm / coarse
    x = points[:, 0] + at["phiy"]
    u, v = points[:, 1] - at["sampy"], points[:, 2] + at["sampx"]
    frames = []
    y_, x_ = np.mgrid[-1:1:HEIGHT * 1j, -1:1:WIDTH * 1j]
    light = 190 * np.exp(-0.15 * (x_**2 + y_**2))
    for omega in omegas:
        a = np.radians(omega - lag * way)
        row, depth = u * np.cos(a) - v * np.sin(a), np.abs(u * np.sin(a) + v * np.cos(a))
        image = np.zeros((h, w), np.float32)
        for near, far in ((0, 0.025), (0.025, 0.06), (0.06, 0.12), (0.12, 9)):
            here = (depth >= near) & (depth < far)
            i = np.rint((AXIS + row[here] * ppm) / coarse).astype(int)
            j = np.rint((BEAM[0] + x[here] * ppm) / coarse).astype(int)
            ok = (i >= 0) & (i < h) & (j >= 0) & (j < w)
            seen = np.bincount(i[ok] * w + j[ok], absorbance[here][ok], h * w).reshape(h, w).astype(np.float32)
            blur = np.hypot(psf, 0.08 * near) * p
            image += cv2.GaussianBlur(seen, (0, 0), blur) * p**2
        image = cv2.resize(image, (WIDTH, HEIGHT), interpolation=cv2.INTER_LINEAR)
        frame = light * np.exp(-image)
        if glare[0] <= omega % 360 < glare[1]:
            cv2.circle(frame, (int(BEAM[0] - 0.05 * ppm), int(AXIS + 0.04 * ppm)), int(0.01 * ppm), 255, -1)
        frames.append(np.clip(frame + rng.normal(0, 2, frame.shape), 0, 255).astype(np.uint8))
    return rec.Turn(np.array(frames), omegas.astype(float), ppm, BEAM, at, zoom)


def truth(level, sample):
    """The class number of each voxel of a level that holds points of one, -1
    elsewhere; a crystal in the liquid is a crystal."""
    points, _, names = sample
    out = np.full(level.p.shape[1:], -1)
    for name in ("liquid", "wire", "stem", "base", "ice", "crystal"):
        voxels = np.rint(level.index(points[names == name])).astype(int)
        ok = ((voxels >= 0) & (voxels < out.shape)).all(axis=1)
        out[tuple(voxels[ok].T)] = rec.CLASSES.index(name)
    return out


def right(level, sample, name):
    """The fraction of the voxels of a class that are called so."""
    ours = truth(level, sample) == rec.CLASSES.index(name)
    return (level.p.argmax(axis=0)[ours] == rec.CLASSES.index(name)).mean()


# Off the axis at zoom 1, then centred; each turn the other way, the camera late
ATS = {1: {"phiy": 0.05, "sampx": 0.04, "sampy": -0.03}}
CENTRE = np.array([CRYSTAL[0], CRYSTAL[1] * np.cos(PLANE), CRYSTAL[1] * np.sin(PLANE)])
LAG = 1.5


@pytest.fixture(scope="module")
def sample():
    return cloud()


@pytest.fixture(scope="module")
def turns(sample):
    centred = {"phiy": 0.0, "sampx": 0.0, "sampy": 0.0}
    return {
        zoom: see(sample, zoom, ATS.get(zoom, centred), step=4, way=way, lag=LAG * (zoom > 1))
        for zoom, way in ((1, 1), (2, -1), (4, 1))
    }


@pytest.fixture(scope="module")
def model(turns):
    model = rec.Reconstruction()
    for turn in turns.values():
        model.add(turn)
    return model


def test_the_crystal_is_found_where_it_is_on_the_canvas(model):
    centre, error = model.crystal()
    assert centre == pytest.approx(CENTRE, abs=0.004)  # 4 µm
    assert 0.002 <= error < 0.004
    assert model.figures[-1]["circle_um"] == pytest.approx(15, abs=3)


def test_the_canvas_does_not_move_with_the_goniometer(model):
    # The goniometer was elsewhere at zoom 1: the crystal was not
    first, last = (model.crystal(level)[0] for level in (model.levels[0], model.levels[-1]))
    assert first == pytest.approx(last, abs=0.016)  # 2 voxels of zoom 1


def test_the_camera_late_on_omega_is_found(model):
    assert [fit.lag for fit in model.fits] == pytest.approx([0, LAG, -LAG], abs=0.4)


def test_each_thing_is_what_it_is(model, sample):
    first, last = model.levels[0], model.levels[-1]
    assert right(first, sample, "base") > 0.9
    assert right(first, sample, "stem") > 0.9
    assert right(first, sample, "ice") > 0.6
    assert right(last, sample, "crystal") > 0.9
    assert right(last, sample, "wire") > 0.9  # its inside is as pale as the light
    assert right(last, sample, "liquid") > 0.6


def test_a_blurred_edge_is_part_of_what_it_is_the_edge_of(turns):
    model = rec.Reconstruction()
    for zoom in (1, 2):
        model.add(turns[zoom])
    level = model.levels[-1]
    called = level.p.argmax(axis=0)
    place = level.origin + level.size * np.argwhere(called > 0)
    names = np.array(rec.CLASSES)[called[called > 0]]
    across = place[:, 1] * np.cos(PLANE) + place[:, 2] * np.sin(PLANE)
    assert (names[place[:, 0] < -0.16] == "wire").mean() < 0.02  # the stem
    assert (names[np.hypot(place[:, 0], across) < 0.1] == "ice").mean() < 0.01


def test_a_probability_means_what_it_says(model, sample):
    for level in model.levels:
        known = truth(level, sample)
        p = level.p[:, known >= 0].astype(float)
        hit, told = p.argmax(axis=0) == known[known >= 0], p.max(axis=0)
        for low, high in ((0.7, 1.01), (0.9, 1.01)):
            some = (told >= low) & (told < high)
            assert hit[some].mean() > told[some].mean() - 0.12


def test_each_zoom_is_finer_and_tells_more(model):
    assert [level.size for level in model.levels] == sorted([level.size for level in model.levels], reverse=True)
    assert all(figures["bits_gained"] > 0 for figures in model.figures)
    assert model.figures[-1]["sharpness_um"] < model.figures[0]["sharpness_um"]


def test_a_glare_is_not_a_crystal(sample):
    names = sample[2]
    without = tuple(a[names != "crystal"] for a in sample)
    model = rec.Reconstruction()
    model.add(see(without, 2, {"phiy": 0.0, "sampx": 0.0, "sampy": 0.0}, step=4))
    found = model.crystal(sure=0.8)
    glare = np.array([-0.05, 0.04 * np.cos(np.radians(105)), -0.04 * np.sin(np.radians(105))])
    assert found is None or np.abs(found[0] - glare).max() > 0.02


def test_refining_again_ends(turns):
    model = rec.Reconstruction()
    model.add(turns[2])
    assert abs(model.refine(0)) < 0.2 * rec.entropy(model.levels[0].p).sum()


def test_an_empty_view_is_an_error():
    empty = np.full((30, HEIGHT, WIDTH), 180, np.uint8) + np.random.default_rng(0).integers(0, 4, (30, HEIGHT, WIDTH), np.uint8)
    turn = rec.Turn(empty, np.arange(0, 360, 12.0), PPM[2], BEAM, {"phiy": 0, "sampx": 0, "sampy": 0}, 2)
    with pytest.raises(ValueError, match="not in view"):
        rec.Reconstruction().add(turn)


def test_what_is_drawn_is_each_place_once(model):
    drawn = model.surface()
    count = len(drawn["place"])
    assert 10000 < count < 400000
    assert {len(values) for values in drawn.values()} == {count}
    assert set(np.unique(drawn["class"])) >= {rec.CLASSES.index(name) for name in ("base", "stem", "wire", "crystal")}
    finest = model.levels[-1]
    assert not finest.covers(drawn["place"][drawn["size"] > finest.size + 1e-6]).any()
