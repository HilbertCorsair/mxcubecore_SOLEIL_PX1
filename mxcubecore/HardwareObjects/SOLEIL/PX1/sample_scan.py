"""Find the crystals in a loop from one 360° turn of omega.

The camera projects along its optical axis (a microscope: orthographic), and
the goniometer axis runs along the image rows. A point at column x and at
(u, v) across the axis is seen at column x, row

    y(ω) = axis + u cos ω − v sin ω,    at depth d(ω) = u sin ω + v cos ω

from the plane of focus, which holds the axis. Every column is a slice of the
sample seen from every angle: one turn is a tomography of all columns at once.

1. Axis and offsets: the middle of the pin's outline in a column follows
   y = axis + u cos ω − v sin ω, linear in (axis, u, v): one least-squares
   solve fits every column.
2. Visual hull: the voxels that the pin's mask covers in (nearly) every frame.
3. Focus-gated back-projection: every hull voxel collects the edge energy of
   the pixels it is seen on, weighted by exp(−d²/2σ²), σ the depth of field:
   only the frames where it was in focus count. A crystal's edges are there
   whenever it is in focus (consistent); a glare or a reflection only at a
   few angles; a voxel merely in line with a crystal only at the angles
   where it hides behind it.
4. Classes: naive Bayes. The region (the neck, the loop's rim, the loop's
   inside, outside the loop) gives the prior, edge energy and its consistency the likelihood.
5. Decision: every sure crystal, all of them together as one; else the
   likeliest one as a hint, its grid holding the loop too; else the loop.
   The grid is drawn with the loop face on, at the angle where it is sharp:
   out of focus it looks taller, and the tallest view may be a blurred one.

Sizes are in mm and converted with the zoom's calibration. Positions are in
pixels of the frames given, which are the camera frames shrunk for speed.
"""

from typing import NamedTuple

import cv2
import numpy as np
from scipy import ndimage

from mxcubecore.HardwareObjects.SOLEIL.PX1 import loop_finder

CLASSES = ("stem", "base", "wire", "inner", "crystal", "noise")
# P(features | class) for the features (edges, consistent): (yes, yes),
# (yes, no), (no, yes), (no, no). The film inside the loop has no edges;
# the wire and the stem have them as a crystal does; a glare is not
# consistent.
LIKELIHOOD = np.array([
    [0.30, 0.20, 0.20, 0.30],  # stem
    [0.30, 0.20, 0.20, 0.30],  # base
    [0.60, 0.20, 0.10, 0.10],  # wire
    [0.02, 0.10, 0.18, 0.70],  # inner
    [0.85, 0.05, 0.05, 0.05],  # crystal
    [0.10, 0.70, 0.05, 0.15],  # noise
])
# P(class | region), regions: the neck (left of the loop), the loop's rim,
# the loop's inside, outside the loop. A crystal stuck on the rim is less
# likely than inside; what the pin has outside the loop and its stem is a
# crystal sticking out of the loop, or ice.
PRIOR = np.array([
    [0.80, 0.05, 0.05, 0.00, 0.05, 0.05],
    [0.00, 0.00, 0.60, 0.05, 0.25, 0.10],
    [0.00, 0.00, 0.00, 0.70, 0.20, 0.10],
    [0.00, 0.00, 0.10, 0.00, 0.60, 0.30],
])


class Scan(NamedTuple):
    kind: str  # "crystal" (one or several), "hint" (not sure) or "loop"
    target: tuple  # (x, u, v): the point to bring to the beam
    axis: float  # the goniometer axis' row
    omega: float  # the angle to end at: the loop face on and sharp, to draw the grid
    box: tuple | None  # (x1, y1, x2, y2): the grid around the target at omega, mm
    probabilities: np.ndarray | None  # P[class, voxel] over the hull, for review


def centred(sightings, at, beam, pixels_per_mm, seen=0.08):
    """The goniometer position that puts a point of the sample on the beam.

    It does not depend on omega, the zoom, or where the goniometer is: every
    sighting of the point, at any of them, tells something about it. A
    sighting gives the place along the axis and one equation across it,

        Δsampx sin ω + Δsampy cos ω = (y − beam_y) / pixels_per_mm,

    solved by least squares. Sightings at one angle say nothing of the depth:
    it is left as it is (lstsq drops the directions weaker than seen).

    Args:
        sightings: (x, y, omega) of the point, pixels and degrees.
        at: {"phiy", "sampx", "sampy"}: the goniometer, mm, at the sightings.
    """
    x, y, omega = np.asarray(sightings, float).reshape(-1, 3).T
    w = np.radians(omega)
    across = np.stack([np.sin(w), np.cos(w)], axis=1)
    dx, dy = np.linalg.lstsq(across, (y - beam[1]) / pixels_per_mm, rcond=seen)[0]
    return {
        "phiy": at["phiy"] - (float(np.median(x)) - beam[0]) / pixels_per_mm,
        "sampx": at["sampx"] + float(dx),
        "sampy": at["sampy"] + float(dy),
    }


def _row(axis, u, v, omega):
    """The row a point at (u, v) across the axis is seen on at omega."""
    return axis + u * np.cos(np.radians(omega)) - v * np.sin(np.radians(omega))


def project(scan, omega):
    """(x, y): where the scan's target is seen at omega."""
    x, u, v = scan.target
    return x, _row(scan.axis, u, v, omega)


def _edges(frame, mask, size):
    """Edge energy around each pixel, in units of the background's."""
    blur = cv2.GaussianBlur(frame.astype(np.float32), (0, 0), 0.7)
    energy = cv2.dilate(np.abs(cv2.Laplacian(blur, cv2.CV_32F)), np.ones((size, size)))
    background = energy[::4, ::4][~mask[::4, ::4]]
    # A background without noise (saturated, uniform) must not divide by zero
    return energy / max(float(np.median(background)) if background.size else 1, 1e-3)


def sharpness(frame, centre, a, b):
    """(inside, rim): how sharp the ellipse at centre (x, y), of half sizes a
    and b, is: the mean squared Laplacian inside it, and around its outline."""
    (x, y), (height, width) = centre, frame.shape
    a, b = max(a, 3), max(b, 3)
    rows = slice(max(0, int(y - 1.2 * b) - 3), min(height, int(y + 1.2 * b) + 4))
    columns = slice(max(0, int(x - 1.2 * a) - 3), min(width, int(x + 1.2 * a) + 4))
    blur = cv2.GaussianBlur(frame[rows, columns].astype(np.float32), (0, 0), 0.7)
    energy = cv2.Laplacian(blur, cv2.CV_32F) ** 2
    v, u = np.ogrid[rows, columns]
    r = np.hypot((u - x) / a, (v - y) / b)
    return energy[r < 0.7].mean(), energy[(r >= 0.7) & (r < 1.15)].mean()


def _sharpest(frames, omegas, height, middle, c, a, tilt=15, sharp=0.9):
    """The frame that sees the loop face on and sharp.

    The loop is face on twice a turn, 180° apart, one side nearer the camera
    than the other. Of the frames within tilt degrees of the tallest view of
    either side, those nearly (sharp) as sharp as the sharpest are kept, and
    the tallest of them is the one. The inside of the loop, where the crystal
    is, counts twice; the rim tells for an empty loop.

    Args:
        height, middle: the loop's in each frame; no height, not to be used.
        c, a: the loop's centre column and half length.
    """
    def near(omega, within):
        return (np.abs((omegas - omega + 180) % 360 - 180) <= within) & (height > 0)

    tallest = omegas[height.argmax()]
    candidates = near(tallest, tilt)
    other = near(tallest + 180, 2 * tilt)
    if other.any():
        candidates |= near(omegas[np.where(other, height, 0).argmax()], tilt)
    chosen = np.flatnonzero(candidates)
    if not chosen.size:
        return int(height.argmax())
    # The median of 5 frames in a row: a glare lasts less
    around = (chosen[:, None] + np.arange(-2, 3)) % len(frames)
    measured = {k: sharpness(frames[k], (c, middle[k]), a, height[k] / 2) for k in np.unique(around)}
    score = np.median([[measured[k] for k in five] for five in around], axis=1)
    score = (score / np.maximum(score.max(axis=0), 1e-9)) @ (2, 1)
    chosen = chosen[score >= sharp * score.max()]
    return int(chosen[height[chosen].argmax()])


def _sigmoid(z):
    return 1 / (1 + np.exp(-z))


def analyse(frames, omegas, pixels_per_mm, crystals=True, known=None, step=4, depth_of_field=0.05,
            rim=0.04, min_crystal=0.01, sure=0.8, likely=0.5, edge=5.0, steady=0.85):
    """Find the loop and the crystals in it on the frames of one turn.

    Args:
        frames: grey frames of one turn of omega, in the order taken, either
            way round, the sample not moved.
        omegas: the omega of each frame, degrees.
        pixels_per_mm: the calibration of the frames (zoom and shrink).
        crystals: look for them. Otherwise (a low zoom) the target is the
            loop, or the pin's tip, without a box, when no loop can be told
            apart.
        known: (x, a), the loop's centre column and half length found at a
            lower zoom: it is looked for there and up to the tip, a smaller
            one may show at this zoom; when the outline shows none, it is
            taken as it was, from the tip.
        step: only every step-th frame is used: plenty of angles.
        depth_of_field: mm, the camera's at this zoom.
        rim: mm, the loop's wire and meniscus, with their blur and the
            halo their edges leave in the back-projection.
        min_crystal: mm, the smallest crystal.
        sure, likely: P(crystal) of a sure crystal, of a hint.
        edge: edge energy, in background units, that counts as an edge.
        steady: the fraction of the in-focus frames a crystal's edges are
            seen in: a voxel merely in line with an edge is seen on it in
            fewer.

    Raises:
        ValueError: the pin is not in view along the turn, or no loop.
    """
    end = omegas[-1]
    frames, omegas = np.asarray(frames)[::step], np.asarray(omegas, float)[::step]
    masks = np.array([loop_finder.pin_mask(f, pixels_per_mm, noise=0.5) for f in frames], bool)
    good = masks.any(axis=(1, 2)) & ~masks.all(axis=(1, 2))  # a few may be bad
    if good.mean() < 0.8:
        raise ValueError("the pin is not in view all along the turn")
    frames, omegas, masks = frames[good], omegas[good], masks[good]
    n, h, w = frames.shape
    cos, sin = np.cos(np.radians(omegas)), np.sin(np.radians(omegas))

    # 1. The axis and each column's offsets
    rows = np.arange(h)[:, None]
    tops, bottoms = np.where(masks, rows, h).min(axis=1), np.where(masks, rows, -1).max(axis=1)
    # Columns seen whole, not cut by the top or the bottom of the view, in
    # nearly every frame; the fit leaves the other frames out
    whole = (bottoms >= 0) & (tops > 0) & (bottoms < h - 1)
    full = np.flatnonzero(whole.mean(axis=0) >= 0.9)
    if full.size < 3:
        raise ValueError("the pin is not in view all along the turn")
    fit = np.stack([np.ones(n), cos, -sin], axis=1)
    weights = whole[:, full].astype(float)
    normal = np.einsum("ki,kj,kc->cij", fit, fit, weights)
    offsets = np.linalg.solve(
        normal, np.einsum("ki,kc->ci", fit, weights * (tops + bottoms)[:, full] / 2)[..., None])[..., 0].T
    axis = float(np.median(offsets[0]))

    # The loop: its column, the frame that sees it face on, its box there
    margin = 0.15 * pixels_per_mm
    around = known and (known[0] - margin, known[0] + max(margin, known[1]))
    findings = loop_finder.find(list(frames[:: max(1, n // 12)]), pixels_per_mm, shrink=1, noise=0.5, columns=around)
    ellipses = [finding.ellipse for finding in findings if finding.ellipse]
    if ellipses:
        c = int(round(ellipses[0][0][0] * w))
        a = int(round(np.median([axes[0] for _, axes in ellipses]) * w))
    elif known:
        a = int(round(known[1]))
        c = full[-1] - a
        if abs(c - known[0]) > margin:
            raise ValueError("the loop is not where it was")
    elif crystals:
        raise ValueError("no loop")
    else:
        c = full[-1]
    if full[-1] == w - 1 or c not in full:
        raise ValueError("the loop is not in view all along the turn")
    u, v = offsets[1:, np.searchsorted(full, c)]
    if not ellipses and not known:
        return Scan("loop", (c, u, v), axis, end, None, None)
    # Face on and sharp, on a frame that sees all of it uncut
    uncut = whole[:, max(0, c - a) : c + a // 2].mean(axis=1)
    height = np.pad((bottoms[:, c] - tops[:, c]) * whole[:, c], 3, mode="wrap")  # a turn: round
    height = np.convolve(height, np.ones(7) / 7, "valid") * (uncut == uncut.max())
    face = _sharpest(frames, omegas, height, (tops[:, c] + bottoms[:, c]) / 2, c, a)
    grid_omega = omegas[face]
    tip = int(np.flatnonzero(masks[face].any(axis=0))[-1])
    # All the pin over the loop's columns: a crystal may stick out of the loop
    columns = slice(max(0, c - a), tip + 1)
    dy = np.array([tops[face, columns].min(), bottoms[face, columns].max()]) - _row(axis, u, v, omegas[face])
    loop = Scan("loop", (c, u, v), axis, grid_omega,
                tuple(np.array([-a, dy[0], tip - c, dy[1]]) / pixels_per_mm), None)
    if not crystals:
        return loop

    # 2. The visual hull of the loop, around the axis
    x0, x1 = max(0, c - a), tip + 1
    radius = int(np.abs(np.nonzero(masks[:, :, x0:x1])[1] - axis).max()) + 2
    U, V = np.mgrid[-radius : radius + 1, -radius : radius + 1]
    count = np.zeros(U.shape + (x1 - x0,), np.uint8)
    some = range(0, n, max(1, n // 40))
    for k in some:
        p = np.rint(axis + U * cos[k] - V * sin[k]).astype(int)
        count += masks[k][p.clip(0, h - 1), x0:x1] & ((p >= 0) & (p < h))[..., None]
    iu, iv, ix = np.nonzero(count >= 0.9 * len(some))
    u_, v_, x_ = iu - radius, iv - radius, ix + x0

    # 3. Focus-gated back-projection of the edges on the hull
    size = max(3, int(min_crystal * pixels_per_mm)) | 1
    energy = np.array([_edges(f, m, size) for f, m in zip(frames, masks)], np.float32)
    across = np.stack([u_, v_]).astype(np.float32)
    p = np.rint(axis + np.stack([cos, -sin], axis=1).astype(np.float32) @ across).astype(np.int32)
    seen = (p >= 0) & (p < h)
    depth = np.stack([sin, cos], axis=1).astype(np.float32) @ across
    focus = np.exp(-0.5 * (depth / (depth_of_field * pixels_per_mm / 2)) ** 2) * seen + 1e-9
    f = energy[np.arange(n)[:, None], p.clip(0, h - 1), x_]
    strength = (focus * f).sum(axis=0) / focus.sum(axis=0)
    consistency = (focus * (f > edge)).sum(axis=0) / focus.sum(axis=0)

    # 4. Classes
    e, s = _sigmoid((strength - edge) / (0.25 * edge)), _sigmoid((consistency - steady) / 0.05)
    states = np.stack([e * s, e * (1 - s), (1 - e) * s, (1 - e) * (1 - s)])
    # The rim: near the edge of the loop's ellipse, seen face on. Its height
    # and middle are the medians over the loop's middle columns: a crystal
    # sticking out over a few of them does not make the loop bigger. A loop
    # is round, or longer along the pin: no taller than 1.15 times its length.
    near = np.arange(c - int(0.3 * a), c + int(0.3 * a) + 1).clip(0, w - 1)
    span = np.sqrt(1 - ((near - c) / a) ** 2)
    b = min(np.median((bottoms[face, near] - tops[face, near]) / 2 / span), 1.15 * a)
    # Its middle row: at its tip, the end of the ellipse, a crystal on its
    # middle columns does not move it
    centre = np.median((bottoms[face, tip - int(0.15 * a) : tip + 1] + tops[face, tip - int(0.15 * a) : tip + 1]) / 2)
    on_ellipse = np.hypot((x_ - c) / a, (_row(axis, u_, v_, omegas[face]) - centre) / b)
    # The stem's end, where the loop starts, has long edges too: the neck
    # reaches into the loop by two rims
    rim = rim * pixels_per_mm
    band = rim / min(a, b)
    region = np.select([x_ < c - a + 2 * rim, on_ellipse > 1 + band / 2, on_ellipse >= 1 - band], [0, 3, 1], 2)
    probabilities = PRIOR[region].T * (LIKELIHOOD @ states)
    probabilities /= probabilities.sum(axis=0)

    # 5. Crystals: all the sure ones as one, else the likeliest as a hint
    crystal = np.zeros(count.shape, np.float32)
    crystal[iu, iv, ix] = probabilities[CLASSES.index("crystal")]
    labels, found = ndimage.label(crystal > likely)
    index = np.arange(1, found + 1)
    mass = np.asarray(ndimage.sum(crystal, labels, index)).reshape(-1)
    peak = np.asarray(ndimage.maximum(crystal, labels, index)).reshape(-1)
    big = mass >= (min_crystal * pixels_per_mm) ** 3
    if (big & (peak >= sure)).any():
        kind, chosen = "crystal", index[big & (peak >= sure)]
    elif big.any():
        kind, chosen = "hint", index[[np.argmax(np.where(big, mass, 0))]]
    else:
        return loop._replace(probabilities=probabilities)
    p_crystal = probabilities[CLASSES.index("crystal")]
    voxels = np.isin(labels[iu, iv, ix], chosen)
    target = tuple(np.average(np.stack([x_, u_, v_])[:, voxels], axis=1, weights=p_crystal[voxels]))
    # The grid holds the sure voxels: the crystals' edges blur into the ones around
    voxels &= p_crystal >= (sure if kind == "crystal" else likely)
    x_seen = x_[voxels] - target[0]
    y_seen = _row(0, u_[voxels], v_[voxels], grid_omega) - _row(0, *target[1:], grid_omega)
    box = np.array([x_seen.min() - 0.5, y_seen.min() - 0.5, x_seen.max() + 0.5, y_seen.max() + 0.5])
    if kind == "hint" or (region[voxels] == 3).any():
        # Not sure, or sticking out of the loop: the grid holds the loop too
        shift = np.subtract(project(loop, grid_omega), (target[0], _row(axis, *target[1:], grid_omega)))
        around = np.array(loop.box) * pixels_per_mm + np.tile(shift, 2)
        box = np.r_[np.minimum(box[:2], around[:2]), np.maximum(box[2:], around[2:])]
    return Scan(kind, target, axis, grid_omega, tuple(box / pixels_per_mm), probabilities)
