"""One 3D model of the sample, refined by every 360° turn of omega.

The canvas is fixed to the sample, in mm: a point keeps its place (X, U, V) on
it whatever the goniometer, omega and the zoom do. With the goniometer at
(phiy, sampx, sampy), it is seen (see sample_scan.py) on

    column  beam_x + (X + phiy) ppm,
    row     axis + (u cos ω − v sin ω) ppm,   u = U − sampy,  v = V + sampx.

The reference point is the point of the omega axis on the beam: (−phiy, sampy,
−sampx). Moving the goniometer moves it, not the voxels.

Each turn makes a Level: the voxels its view holds, finer at each zoom. For
every voxel, the probability of each class of ONTOLOGY:

1. starts from the level of the zoom before, or from where the voxel is;
2. is updated by Bayes' rule with what the voxel looks like, on the frames
   where it is in focus (features), the voxels the pin's outline leaves out
   on some frames being background;
3. is made to agree with its neighbours (TOUCHES), by a few mean-field passes:
   pale pixels between the two edges of a wire are wire.

Information is counted in bits: the entropy of the voxels' classes before the
turn less the entropy after it. The frames of neighbouring angles see the same
thing: they count as one look each `independent` degrees, or all the voxels
would look certain.
"""

import sys
from typing import NamedTuple

import cv2
import numpy as np
from scipy import ndimage, optimize

from mxcubecore.HardwareObjects.SOLEIL.PX1 import loop_finder, sample_scan

# What the features are, for a voxel of each class: P(yes). Glare is no class:
# it shows at a few angles, "steady" tells it.
#   dark      no angle sees through it
#   edge      it has edges when in focus
#   steady    at (nearly) all the angles it is in focus at
#   straight  they are lines, not a texture
#   paired    it is between two close parallel edges
#   enclosed  a closed contour inside the loop holds it
FEATURES = ("dark", "edge", "steady", "straight", "paired", "enclosed")
ONTOLOGY = {
    "background": (0.02, 0.10, 0.10, 0.40, 0.10, 0.05),
    "base":       (0.95, 0.30, 0.30, 0.60, 0.10, 0.05),
    "stem":       (0.70, 0.55, 0.55, 0.80, 0.25, 0.05),
    "wire":       (0.25, 0.70, 0.60, 0.80, 0.75, 0.10),
    "liquid":     (0.03, 0.15, 0.15, 0.45, 0.20, 0.15),
    "crystal":    (0.15, 0.65, 0.70, 0.65, 0.25, 0.85),
    "ice":        (0.25, 0.75, 0.60, 0.30, 0.45, 0.20),
}
CLASSES = tuple(ONTOLOGY)
# Where the classes are: P(class | region), for what is inside the outline
REGIONS = {  #   background base  stem  wire  liquid crystal ice
    "neck":     (0.05, 0.03, 0.85, 0.01, 0.02, 0.02, 0.02),
    "rim":      (0.05, 0.00, 0.02, 0.55, 0.15, 0.15, 0.08),
    "inside":   (0.04, 0.00, 0.00, 0.04, 0.70, 0.215, 0.005),
    "outside":  (0.30, 0.00, 0.02, 0.08, 0.10, 0.25, 0.25),
    "thick":    (0.05, 0.75, 0.15, 0.01, 0.01, 0.01, 0.02),  # the neck, wide
}
# Which classes touch, from -1 (never) to 1 (the same thing goes on)
TOUCHES = np.array([
    # background base stem wire liquid crystal ice
    [1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0],
    [0.0, 1.0, 0.2, -0.5, -0.5, -0.5, 0.0],
    [0.0, 0.2, 1.0, 0.2, 0.0, -0.3, 0.0],
    [0.0, -0.5, 0.2, 1.0, 0.1, 0.1, 0.0],
    [0.0, -0.5, 0.0, 0.1, 1.0, 0.1, -0.2],
    [0.0, -0.5, -0.3, 0.1, 0.1, 1.0, 0.0],
    [0.0, 0.0, 0.0, 0.0, -0.2, 0.0, 1.0],
])


class Turn(NamedTuple):
    """One turn of omega, the goniometer's axes not moved."""

    frames: np.ndarray  # grey
    omegas: np.ndarray  # degrees
    pixels_per_mm: float  # of the frames
    beam: tuple  # (x, y), pixels of the frames
    at: dict  # {"phiy", "sampx", "sampy"}, mm
    zoom: int = 0

    @property
    def reference(self):
        """The point of the omega axis on the beam, on the canvas."""
        return np.array([-self.at["phiy"], self.at["sampy"], -self.at["sampx"]])


class Fit(NamedTuple):
    """How a turn lies on the canvas, what the calibrations do not tell."""

    axis: float  # the omega axis' row, pixels of the frames
    along: float = 0.0  # mm, shift along the axis
    lag: float = 0.0  # degrees, the omega of the frames is late by
    error: float = 0.0  # mm, standard error of where the turn lies


class Loop(NamedTuple):
    """The loop, an ellipse seen face on at omega, on the canvas, mm."""

    centre: np.ndarray
    a: float
    b: float
    omega: float
    rim: float  # its wire and meniscus, from the outside in


class Level(NamedTuple):
    """The voxels of one turn: a box of the canvas, (X, U, V) ordered."""

    origin: np.ndarray  # mm, the centre of voxel (0, 0, 0)
    size: float  # mm, of a voxel
    p: np.ndarray  # float16 [class, X, U, V]
    grey: np.ndarray  # uint8 [X, U, V], as the camera sees it when in focus
    view: tuple  # (low, high, centre, radius): the box and the cylinder looked at

    def covers(self, points):
        """Which of points [n, 3] this level has looked at."""
        low, high, centre, radius = self.view
        return ((points >= low) & (points <= high)).all(axis=1) & (
            np.hypot(*(points[:, 1:] - centre[1:]).T) <= radius)

    def index(self, points):
        """The voxel (float) holding each of points [n, 3]."""
        return (points - self.origin) / self.size


def entropy(p, axis=0):
    """Bits."""
    p = np.asarray(p, np.float32)
    return -(p * np.log2(np.maximum(p, 1e-6))).sum(axis=axis)


def _rotation(omegas):
    w = np.radians(omegas)
    return np.stack([np.cos(w), -np.sin(w)], axis=1)  # @ (u, v) -> row


def _sigmoid(z):
    return 1 / (1 + np.exp(-np.clip(z, -30, 30)))


def _thinned(turn, count):
    """The turn with some count of its frames."""
    step = max(1, round(len(turn.frames) / count))
    return turn._replace(frames=turn.frames[::step], omegas=np.asarray(turn.omegas)[::step])


def outline(turn, shrink=2):
    """(masks, tops, bottoms, whole) of the pin, on frames shrunk `shrink`
    times: rows in pixels of the frames, whole where the column is not cut."""
    ppm = turn.pixels_per_mm / shrink
    small = [cv2.resize(f, None, fx=1 / shrink, fy=1 / shrink, interpolation=cv2.INTER_AREA) for f in turn.frames]
    masks = np.array([loop_finder.pin_mask(f, ppm, noise=0.5) for f in small], bool)
    h = masks.shape[1]
    rows = np.arange(h)[None, :, None]
    tops, bottoms = np.where(masks, rows, h).min(axis=1), np.where(masks, rows, -1).max(axis=1)
    whole = (bottoms >= 0) & (tops > 0) & (bottoms < h - 1)
    return masks, tops * shrink, (bottoms + 1) * shrink - 1, whole


def fit_axis(tops, bottoms, whole, omegas):
    """The omega axis' row: the middle of the outline of each column follows
    axis + u cos ω − v sin ω. Returns (row, its standard error)."""
    full = np.flatnonzero(whole.mean(axis=0) >= 0.9)
    if full.size < 3:
        raise ValueError("the pin is not in view all along the turn")
    terms = np.column_stack([np.ones(len(omegas)), _rotation(omegas)])
    weights = whole[:, full].astype(float)
    normal = np.einsum("ki,kj,kc->cij", terms, terms, weights)
    middle = weights * (tops + bottoms)[:, full] / 2
    rows = np.linalg.solve(normal, np.einsum("ki,kc->ci", terms, middle)[..., None])[:, 0, 0]
    spread = 1.4826 * np.median(np.abs(rows - np.median(rows)))
    return float(np.median(rows)), float(spread / np.sqrt(full.size))


class Reconstruction:
    """The model of one sample. Give it every turn (add), then refine it."""

    finest = 0.002  # mm, the smallest voxel: the optics see nothing smaller
    coarsest = 0.008
    across_view = 256  # voxels along the view
    depth_of_field = 0.05  # mm
    independent = 10.0  # degrees between two looks that count as two
    edge = 5.0  # edge energy, in the background's units, of an edge
    doubt = 0.03  # how wrong a look can be, whatever it says
    memory = 0.5  # how much the zoom before counts
    texture = 0.008  # mm, over which lines are straight or not
    trusted = 0.004  # mm, the biggest voxel whose look is taken as it is
    rim = 0.03  # mm, the thinnest rim of a loop: its wire and meniscus
    base = 0.15  # mm, a neck thicker than this is the base
    wires = (0.010, 0.016, 0.024)  # mm, the widths of a loop's wire
    fine = 0.0025  # mm: smaller voxels are only around the crystal,
    around = 0.04  # mm, this far
    quick = 180  # frames of a turn, for add
    coupling = 1.0  # how much the neighbours count
    passes = 4

    def __init__(self):
        self.turns, self.fits, self.levels, self.figures = [], [], [], []
        self.loop = None

    # ---- what the sample is ------------------------------------------------

    def add(self, turn):
        """Refine the model with one more turn. Returns its figures. Quick:
        the centring waits for it; refine() looks at all the frames."""
        self.turns.append(turn)
        turn = _thinned(turn, self.quick)
        seen = outline(turn)
        covered = seen[0].mean(axis=(1, 2))
        if ((covered > 0) & (covered < 1)).mean() < 0.8:
            raise ValueError("the pin is not in view all along the turn")
        try:
            axis, error = fit_axis(*seen[1:], turn.omegas)
        except ValueError:
            if not self.levels:
                raise
            axis, error = np.inf, 0.0
        if self.levels:
            # The sample may be bigger than the view: then its outline does
            # not tell, the axis is where it was, as far from the beam
            last, ppm = self.turns[-2], turn.pixels_per_mm
            same = turn.beam[1] + (self.fits[-1].axis - last.beam[1]) / last.pixels_per_mm * ppm
            axis = axis if abs(axis - same) < 0.02 * ppm else same
            fit = self._align(turn, seen, Fit(axis))
        else:
            fit = Fit(axis)
        self._find_loop(turn, seen, fit)
        level, figures = self._level(turn, seen, fit, self.levels[-1] if self.levels else None)
        self.fits.append(fit)
        self.levels.append(level)
        self.figures.append(dict(
            figures, zoom=turn.zoom, frames=len(self.turns[-1].frames), axis_error_um=1000 * error / turn.pixels_per_mm,
            lag=fit.lag, alignment_um=1000 * fit.error, sharpness_um=sharpness(turn), **self._circle(turn)))
        return self.figures[-1]

    def refine(self, i):
        """Go through turn i again with all its frames, aligned on the finished
        model instead of on what was known at its time. Returns the bits
        gained: when there are none left in any turn, the model says all that
        the frames tell."""
        turn, before = self.turns[i], float(entropy(self.levels[i].p).sum())
        seen = outline(turn)
        if i:  # the first one sets the canvas
            self.fits[i] = self._align(turn, seen, self.fits[i])
        self.levels[i], figures = self._level(turn, seen, self.fits[i], self.levels[i - 1] if i else None)
        del figures["bits_gained"]  # what the turn told is what it told at first
        self.figures[i].update(figures, lag=self.fits[i].lag, alignment_um=1000 * self.fits[i].error,
                               **self._circle(turn, self.levels[i]))
        return before - float(entropy(self.levels[i].p).sum())

    def _crystals(self, level, sure=0.5):
        """Which voxels are the crystals': the big ones, not specks."""
        p = level.p[CLASSES.index("crystal")].astype(np.float32)
        labels, count = ndimage.label(p > sure)
        if not count:
            return labels > 0
        mass = ndimage.sum(p, labels, np.arange(1, count + 1)) * level.size**3
        return np.isin(labels, 1 + np.flatnonzero(mass >= max(0.01**3, 0.1 * mass.max())))

    def crystal(self, level=None, sure=0.5):
        """(centre, uncertainty) of the crystals, all of them as one, on the
        canvas in mm; None when there is none."""
        level = level or self.levels[-1]
        inside = self._crystals(level, sure)
        if not inside.any():
            return None
        weights = level.p[CLASSES.index("crystal")][inside].astype(float)
        centre = level.origin + level.size * np.average(np.argwhere(inside), axis=0, weights=weights)
        error = self.fits[-1].error if self.fits else 0
        return centre, float(np.hypot(level.size, error))

    def _circle(self, turn, level=None):
        """The radius of the circle the crystal describes during the turn."""
        found = self.crystal(level) if level or self.levels else None
        if not found:
            return {"circle_um": None}
        return {"circle_um": 1000 * float(np.hypot(*(found[0] - turn.reference)[1:]))}

    def surface(self):
        """What to draw: the voxels that touch one of another class, of the
        finest level that has looked there. A dict of arrays: "place" [n, 3]
        in mm on the canvas, "size" mm, "class", "probability", "grey" and
        "normal" [n, 3], out of the thing the voxel is part of."""
        parts = []
        for i, level in enumerate(self.levels):
            called = np.pad(level.p.argmax(axis=0).astype(np.int8), 1)
            inner = called[1:-1, 1:-1, 1:-1]
            shown = np.zeros(inner.shape, bool)
            for axis in range(3):
                for way in (1, -1):
                    shown |= np.roll(called, way, axis)[1:-1, 1:-1, 1:-1] != inner
            index = np.argwhere(shown & (inner > 0))
            place = level.origin + level.size * index
            for finer in self.levels[i + 1 :]:
                keep = ~finer.covers(place)
                index, place = index[keep], place[keep]
            at = tuple(index.T)
            normal = np.zeros((len(place), 3), np.float32)
            for c in np.unique(inner[at]):
                ours = inner[at] == c
                smooth = ndimage.uniform_filter((inner == c).astype(np.float32), 5)
                for axis in range(3):
                    normal[ours, axis] = -np.gradient(smooth, axis=axis)[tuple(index[ours].T)]
            normal /= np.maximum(np.linalg.norm(normal, axis=1), 1e-6)[:, None]
            parts.append((place, np.full(len(place), level.size), inner[at], level.p.max(axis=0)[at], level.grey[at], normal))
        return dict(zip(("place", "size", "class", "probability", "grey", "normal"), map(np.concatenate, zip(*parts))))

    # ---- one turn ----------------------------------------------------------

    def _find_loop(self, turn, seen, fit):
        """The loop's ellipse, from the last turn that shows it whole."""
        small = [cv2.resize(f, None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA) for f in turn.frames]
        ppm = turn.pixels_per_mm / 2
        try:
            scan = sample_scan.analyse(small, turn.omegas, ppm, crystals=False, step=max(1, len(small) // 90))
        except (ValueError, IndexError):
            return
        if scan.box is None:
            return
        x, u, v = scan.target
        a = -scan.box[0]
        # Its height: the median over its middle columns, what sticks out of
        # the loop over a few of them does not make it bigger
        _, tops, bottoms, whole = seen
        face = np.abs((np.asarray(turn.omegas) - scan.omega + 90) % 180 - 90).argmin()
        near = np.arange(x - 0.3 * a * ppm, x + 0.3 * a * ppm + 1).round().astype(int).clip(0, tops.shape[1] - 1)
        span = np.sqrt(1 - ((near - x) / (a * ppm)).clip(-0.9, 0.9) ** 2)
        b = min(float(np.median((bottoms - tops)[face, near] / 2 / span)) / turn.pixels_per_mm, 1.15 * a)
        place = np.array([(x - (turn.beam[0] - 0.5) / 2) / ppm, u / ppm, v / ppm])
        # Its rim: the edges that go all the way round. A crystal has them
        # at some angles only, the median over them leaves it out
        frame, middle = small[face], (tops + bottoms)[face, int(round(x))] / 4
        energy = sample_scan._edges(frame, seen[0][face], 3)
        t = np.radians(np.arange(-140, 141, 4))[:, None]  # not at the stem
        r = np.linspace(0.3, 1, 60)
        around = cv2.remap(energy, (x + a * ppm * r * np.cos(t)).astype(np.float32),
                           (middle + b * ppm * r * np.sin(t)).astype(np.float32), cv2.INTER_LINEAR)
        ring = np.median(around, axis=0)
        wire = 30 + int(ring[30:].argmax())  # in the outer half
        calm = np.flatnonzero(ring[:wire] < self.edge)
        inner = r[calm[-1]] if calm.size else 1
        rim = float(np.clip((1 - inner) * min(a, b) + self.coarsest, self.rim, 0.4 * min(a, b)))
        loop = Loop(place + turn.reference - (fit.along, 0, 0), a, b, scan.omega + fit.lag, rim)
        # A view inside the loop can show another: it is the one known already
        if self.loop is None or (np.abs(loop.centre - self.loop.centre).max() < 0.05 and abs(a / self.loop.a - 1) < 0.25):
            self.loop = loop

    def _align(self, turn, seen, fit):
        """The Fit that lays the turn's outlines on the model's."""
        _, tops, bottoms, whole = seen
        level, ppm, shrink = self.levels[-1], turn.pixels_per_mm, 2
        solid = level.p[0] < 0.5
        shell = np.argwhere(solid & ~ndimage.binary_erosion(solid))  # sorted by X
        if not len(shell):
            return fit
        slices, starts = np.unique(shell[:, 0], return_index=True)
        across = (level.origin + level.size * shell - turn.reference)[:, 1:].T.astype(np.float32)
        x = level.origin[0] + level.size * slices - turn.reference[0]
        some = np.linspace(0, len(turn.omegas) - 1, 24).astype(int)
        columns = np.arange(tops.shape[1]) * shrink + (shrink - 1) / 2
        # A cut column is no sighting
        seen_top, seen_bottom = np.where(whole, tops, np.nan)[some], np.where(whole, bottoms, np.nan)[some]

        def wide(height):
            some = height[np.isfinite(height)]
            return np.median(some) if some.size else 0

        def residuals(params):
            along, axis, lag = params
            rows = (_rotation(turn.omegas[some] + lag).astype(np.float32) @ across) + axis
            top = np.minimum.reduceat(rows, starts, axis=1) - level.size / 2
            bottom = np.maximum.reduceat(rows, starts, axis=1) + level.size / 2
            at = (x + along) * ppm + turn.beam[0]
            first = np.array([np.interp(at, columns, t, np.nan, np.nan) for t in seen_top])
            last = np.array([np.interp(at, columns, b, np.nan, np.nan) for b in seen_bottom])
            off_top, off_bottom = top - (first - fit.axis) / ppm, bottom - (last - fit.axis) / ppm
            # An outline is drawn a little wide, the same at all angles: what
            # is left of its height tells the angle, its middle the place
            middle, height = (off_top + off_bottom) / 2, (off_bottom - off_top) / 2
            return np.nan_to_num(np.concatenate([middle, height - wide(height)]).ravel())

        # Far from the model it is not the outline: the view is inside the loop
        far = np.abs(residuals((fit.along, 0, fit.lag))).reshape(2, -1).max(axis=0) > 0.04
        all_residuals = residuals

        def residuals(params):
            return np.where(np.tile(far, 2), 0, all_residuals(params))

        # In units of what is plausible, from 10, for steps that mean something
        units = np.array([0.01, 0.01, 2.0])
        start = np.array([fit.along, 0, fit.lag])
        found = optimize.least_squares(
            lambda z: residuals(start + (z - 10) * units), (10, 10, 10), loss="soft_l1", f_scale=0.005,
            diff_step=0.005, bounds=(6, 14), max_nfev=25)
        along, axis, lag = found = start + (found.x - 10) * units
        middle = residuals(found).reshape(2, len(some), -1)[0]
        wobble = middle.sum(axis=1) / np.maximum((middle != 0).sum(axis=1), 1)  # at each angle
        return Fit(fit.axis + axis * ppm, float(along), float(lag),
                   float(np.sqrt(np.mean(wobble**2) / (len(some) - 3))))

    def _level(self, turn, seen, fit, before):
        """The Level of a turn, and its figures."""
        masks, ppm = seen[0], turn.pixels_per_mm
        n, h, w = turn.frames.shape
        size = float(np.clip(w / ppm / self.across_view, self.finest, self.coarsest))
        rotation = _rotation(np.asarray(turn.omegas) + fit.lag)
        looks = min(n, 360 / self.independent) / n  # what one frame counts

        # The view as strips: one pixel a voxel, one column a slice of the
        # canvas, the omega axis on the middle row
        cols, radius = int(w / ppm / size), int(min(fit.axis, h - 1 - fit.axis) / ppm / size)
        first = -turn.beam[0] / ppm  # mm from the beam, of the view's left
        x = first + size * (np.arange(cols) + 0.5)
        scale = size * ppm
        to_frame = np.float32([[scale, 0, x[0] * ppm + turn.beam[0]], [0, scale, fit.axis - radius * scale]])
        flags = cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP
        shape = (cols, 2 * radius + 1)

        def strip(image, m=to_frame):
            return cv2.warpAffine(image, m, shape, flags=flags, borderMode=cv2.BORDER_REPLICATE)

        small = to_frame / 2
        small[:, 2] -= 0.25
        inside = np.array([strip(m.astype(np.uint8), small) for m in masks], bool)
        centre = turn.reference - (fit.along, 0, 0)
        # The smallest voxels are for the crystal and what is next to it
        low, high = centre + (x[0], -np.inf, -np.inf), centre + (x[-1], np.inf, np.inf)
        if before is not None and size < self.fine:
            crystal = np.argwhere(self._crystals(before))
            if len(crystal):
                low = np.maximum(low, before.origin + before.size * crystal.min(axis=0) - self.around)
                high = np.minimum(high, before.origin + before.size * crystal.max(axis=0) + self.around)
        if before is not None:
            inside |= self._held(before, centre, size, x[0], radius, rotation, inside.shape)
        greys = np.array([strip(cv2.GaussianBlur(f, (0, 0), max(0.3, 0.4 * scale))) for f in turn.frames])

        # The voxels the outline holds: those left out on some look are not
        # the sample. Counted on all the cylinder in view
        reach = np.abs(np.nonzero(inside)[1] - radius)
        reach = int(reach.max()) + 1 if reach.size else 1
        side, some = 2 * reach + 1, range(n)

        # An outline can be drawn a little tight
        outside = [cv2.dilate(i.astype(np.uint8), np.ones((3, 3), np.uint8)) == 0 for i in inside]

        def left_out(ix, u, v, some):
            """On how many frames the outline leaves the voxels out: a
            flat loop is seen edge on, as thin as it is, on a few only."""
            missed = np.zeros(ix.size, np.float32)
            for k in some:
                row = np.rint(radius + u * rotation[k, 0] + v * rotation[k, 1]).astype(np.int32)
                missed += outside[k].ravel().take(row.clip(0, 2 * radius) * cols + ix)
            return missed

        grid = np.mgrid[0:cols:3, -reach : reach + 1 : 3, -reach : reach + 1 : 3].reshape(3, -1)
        (lowest, highest), step = np.array([low, high]) - centre, np.array([[x[0]], [0], [0]])
        place = step + size * grid
        near = ((place >= lowest[:, None] - 3 * size) & (place <= highest[:, None] + 3 * size)).all(axis=0)
        grid = grid[:, near & (grid[1] ** 2 + grid[2] ** 2 <= (radius + 2) ** 2)]
        # One voxel in 27, near which the outline may hold some
        rough = np.zeros((cols, side, side), bool)
        close = grid[:, left_out(*grid, some[::2]) < 6]
        rough[close[0], close[1] + reach, close[2] + reach] = True
        ix, iu, iv = np.nonzero(ndimage.maximum_filter(rough, 5))
        u, v = iu - reach, iv - reach
        missed = left_out(ix, u, v, some)
        keep = (missed < 3) & (u**2 + v**2 <= radius**2)
        if not keep.any():
            raise ValueError("no sample in the outlines")
        kept, missed = (ix[keep], iu[keep], iv[keep]), missed[keep]
        ix, across = kept[0], np.stack([u[keep], v[keep]]).astype(np.float32)

        look = self._features(turn, greys, inside, size, fit, ix, across, rotation)
        yes = np.array([look[name] for name in FEATURES], np.float32)
        table = np.array(list(ONTOLOGY.values()), np.float32).clip(0.01, 0.99)
        # Big voxels mix what touches: their looks say less
        log_p = (np.log(table) @ yes + np.log(1 - table) @ (1 - yes)) * min(1, self.trusted / size) ** 2
        # No look is sure: the edges blur into what is next to them
        log_p = np.log(np.exp(log_p - log_p.max(axis=0)) + self.doubt)
        # Out of some outlines: background, or an outline drawn too tight
        log_p[1:] += np.log(0.1 / 0.6) * missed
        log_p[0] += np.log(0.4) * 4  # behind something else on every other look

        place = np.stack([x[ix], size * across[0], size * across[1]], axis=1) + centre
        prior = self._region(place, size) if before is None else self._before(before, place, size)
        told = prior if before is None else prior**self.memory  # it saw the same thing
        log_p += np.log(told.clip(1e-4))

        corner = [int(i.min()) for i in kept]
        kept = tuple(i - c for i, c in zip(kept, corner))
        dense = np.zeros([len(CLASSES)] + [int(i.max()) + 1 for i in kept], np.float32)
        dense[0] = 1
        p = self._agree(log_p, dense, kept)
        dense[(slice(None),) + kept] = p
        grey = np.zeros(dense.shape[1:], np.uint8)
        grey[kept] = look["grey"]
        origin = centre + (x[corner[0]], size * (corner[1] - reach), size * (corner[2] - reach))
        level = Level(origin, size, dense.astype(np.float16), grey, (low, high, centre, radius * size))
        bits = entropy(prior).sum(), entropy(p).sum()
        return level, {
            "voxel_um": 1000 * size, "voxels": int(ix.size), "bits_gained": float(bits[0] - bits[1]),
            "bits_per_voxel": float(bits[1] / ix.size), "known": float((p.max(axis=0) > 0.9).mean()),
            "depth_of_field_um": look["depth_of_field"] and 1000 * look["depth_of_field"],
        }

    def _held(self, before, centre, size, first, radius, rotation, shape):
        """Where the zoom before has the sample, well inside its outline, on
        the strips of a turn: a closer view trims the outline, it does not
        make holes. Inside the loop all of it can look like background."""
        points = before.origin + before.size * np.argwhere(before.p[0] < 0.5) - centre
        column = np.rint((points[:, 0] - first) / size).astype(np.int32)
        here = (column >= 0) & (column < shape[2])
        column, across = column[here], (points[here, 1:].T / size).astype(np.float32)
        wide, reach = int(np.ceil(before.size / size)) | 1, int(np.ceil(1.5 * before.size / size))
        # Grown to close the gaps between its voxels, then cut to its inside
        grow, cut = np.ones((wide + 2,) * 2, np.uint8), np.ones((2 * reach + wide + 2,) * 2, np.uint8)
        out = np.zeros(shape, bool)
        for k in range(shape[0]):
            image = np.zeros(shape[1:], np.uint8)
            row = np.rint(radius + rotation[k].astype(np.float32) @ across).astype(np.int32)
            ok = (row >= 0) & (row < shape[1])
            image.ravel()[row[ok] * shape[2] + column[ok]] = 1
            out[k] = cv2.erode(cv2.dilate(image, grow), cut)
        return out

    def _features(self, turn, greys, inside, size, fit, ix, across, rotation):
        """How much of each feature every voxel has, 0 to 1."""
        n, rows, cols = greys.shape
        light = _light(greys, inside)
        depth = np.stack([-rotation[:, 1], rotation[:, 0]], axis=1).astype(np.float32) @ (across * size)
        names = ("energy", "steady", "straight", "paired", "enclosed", "grey")
        sums, total = np.zeros((ix.size, len(names)), np.float32), np.full(ix.size, 1e-6, np.float32)
        seen_dark = []
        bands, reaches = np.zeros((2, 12)), np.linspace(0, 0.2, 13)
        for k in range(0, n, max(1, round(n / 90))):
            row = np.rint((rows - 1) / 2 + rotation[k].astype(np.float32) @ across).astype(np.int32)
            pixel = row.clip(0, rows - 1) * cols + ix
            if k % 8 < max(1, round(n / 90)):
                seen_dark.append(np.log(light / np.maximum(greys[k], 1)).ravel().take(pixel).astype(np.float16))
            energy, straight, paired, enclosed = self._pixels(greys[k], inside[k], size)
            some = slice(k % 16, None, 16)  # plenty for the depth of field
            band, e = (np.abs(depth[k, some]) / reaches[1]).astype(int).clip(0, 12), energy.ravel().take(pixel[some])
            bands += [np.bincount(band, weights, 13)[:12] for weights in (e, np.ones_like(e))]
            # Only the voxels in focus count
            near = np.flatnonzero(np.abs(depth[k]) < 1.25 * self.depth_of_field)
            f = np.exp(-0.5 * (depth[k, near] / (self.depth_of_field / 2)) ** 2)
            pixels = np.stack([np.minimum(energy, 8 * self.edge), energy > self.edge, straight, paired, enclosed, greys[k]], axis=-1)
            sums[near] += f[:, None] * pixels.reshape(-1, len(names)).astype(np.float32).take(pixel[near], axis=0)
            total[near] += f
        look = {name: sums[:, i] / total for i, name in enumerate(names)}
        # Dark at nearly every angle: the fifth of them that see it palest
        seen_dark = np.array(seen_dark)
        dark = np.partition(seen_dark, len(seen_dark) // 5, axis=0)[len(seen_dark) // 5].astype(np.float32)
        look["dark"] = _sigmoid((dark - 0.5) / 0.1)
        look["edge"] = _sigmoid((look.pop("energy") - self.edge) / (0.25 * self.edge))
        look["steady"] = _sigmoid((look["steady"] - 0.8) / 0.06)
        look["paired"] = _sigmoid((look["paired"] - 0.4) / 0.1)
        look["enclosed"] = _sigmoid((look["enclosed"] - 0.6) / 0.1)
        look["grey"] = look["grey"].clip(0, 255).astype(np.uint8)
        look["depth_of_field"] = _depth_of_field(bands, reaches)
        return look

    def _pixels(self, grey, inside, size):
        """(edge energy, straightness, between paired edges, enclosed) of
        each pixel of a strip."""
        image = grey.astype(np.float32)
        energy = sample_scan._edges(image, inside, 3)
        gx, gy = cv2.Sobel(image, cv2.CV_32F, 1, 0) / 8, cv2.Sobel(image, cv2.CV_32F, 0, 1) / 8
        xx, yy, xy = (cv2.GaussianBlur(a, (0, 0), max(1.5, self.texture / size)) for a in (gx * gx, gy * gy, gx * gy))
        straight = np.sqrt((xx - yy) ** 2 + 4 * xy**2) / (xx + yy + 1)
        # Two edges of opposite slope, a wire's width apart, on both sides
        noise = 1.4826 * float(np.median(np.abs(gy[::4, ::4][~inside[::4, ::4]]))) if not inside.all() else 1
        strong, paired = 4 * max(noise, 0.5), np.zeros(image.shape, np.float32)
        for width in self.wires:
            d = max(1, int(round(width / size / 2)))
            for dx, dy in ((0, 1), (1, 0), (0.7, 0.7), (0.7, -0.7)):
                slope = gx * dx + gy * dy
                sx, sy = int(round(d * dx)), int(round(d * dy))
                one, other = np.roll(slope, (-sy, -sx), (0, 1)), np.roll(slope, (sy, sx), (0, 1))
                opposite = np.where(one * other < 0, np.minimum(np.abs(one), np.abs(other)), 0)
                paired = np.maximum(paired, opposite)
        paired = _sigmoid((paired / strong - 1) * 4)
        # Contours closed inside the loop, its own wire left out
        reach = max(1, int(round((self.loop.rim if self.loop else self.rim) / size)))
        core = cv2.erode(inside.astype(np.uint8), np.ones((2 * reach + 1,) * 2, np.uint8))
        lines = ((energy > self.edge) & (core > 0)).astype(np.uint8)
        lines = cv2.morphologyEx(lines, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
        return energy, straight, paired, ndimage.binary_fill_holes(lines).astype(np.float32)

    def _region(self, place, size):
        """P(class) of the voxels from where they are in the loop."""
        table = np.array(list(REGIONS.values()), np.float32)
        if self.loop is None:  # only a pin
            return np.repeat(table[:1].T, len(place), axis=1)
        centre, a, b, omega, rim = self.loop
        x, across = place[:, 0] - centre[0], (place[:, 1:] - centre[1:]) @ _rotation([omega])[0]
        r, band = np.hypot(x / a, across / b), rim / min(a, b)
        region = np.select([x < -a + rim, r > 1 + band / 2, r >= 1 - band], [0, 3, 1], 2)
        # How thick the neck is, column by column
        column = np.rint((x - x.min()) / size).astype(int)
        thick = np.bincount(column) * size**2 > np.pi * (self.base / 2) ** 2
        region[(region == 0) & thick[column]] = 4
        return table[region].T

    def _before(self, before, place, size):
        """P(class) of the voxels in the level of the zoom before, blurred by
        its voxels; from their region where it did not see them."""
        p = np.stack([
            ndimage.map_coordinates(before.p[c].astype(np.float32), before.index(place).T, order=1, cval=-1)
            for c in range(len(CLASSES))])
        out = p.min(axis=0) < 0
        if out.any():
            p[:, out] = self._region(place[out], size)
        p = 0.9 * p + 0.1 * self._region(place, size)
        return p / p.sum(axis=0)

    def _agree(self, log_p, dense, kept):
        """Mean field: each voxel's classes given its own look and its
        neighbours' classes."""
        def softmax(z):
            z = np.exp(z - z.max(axis=0))
            return z / z.sum(axis=0)

        p = softmax(log_p)
        for _ in range(self.passes):
            dense[(slice(None),) + kept] = p
            around = np.stack([ndimage.uniform_filter(c, 3)[kept] for c in dense])
            p = softmax(log_p + self.coupling * (TOUCHES.astype(np.float32) @ around))
        return p


def _light(greys, inside):
    """The light behind the sample: a smooth surface through the pixels the
    pin does not cover. Where the pin always is, no frame shows it."""
    rows, cols = greys.shape[1:]
    y, x = np.mgrid[-1 : 1 : rows * 1j, -1 : 1 : cols * 1j]
    terms = np.stack([np.ones_like(x), x, y, x * x, x * y, y * y], axis=-1)
    free = (~inside).sum(axis=0)
    mean = np.where(inside, 0, greys).sum(axis=0) / np.maximum(free, 1)
    some = free > 0
    if some.sum() < 50:
        return np.full((rows, cols), max(float(np.percentile(greys, 99)), 1), np.float32)
    surface = terms @ np.linalg.lstsq(terms[some], mean[some], rcond=None)[0]
    return np.maximum(surface, mean[some].min()).clip(1).astype(np.float32)


def _depth_of_field(bands, reaches):
    """mm, the full width at exp(-1/2) of the edges' energy against the
    distance to the plane of focus; None when they are as sharp everywhere."""
    energy, count = bands
    if (count[:3] == 0).any():
        return None
    mean = energy / np.maximum(count, 1)
    mean = np.where(count > 0, mean, np.nan)
    low = np.nanmin(mean)
    below = np.flatnonzero((mean - low) < np.exp(-0.5) * (mean[0] - low))
    return float(2 * reaches[below[0]]) if below.size and mean[0] > 1.2 * low else None


def sharpness(turn, count=12, contrast=40):
    """µm, the width (10 to 90 %) of the sharpest horizontal edges: the
    resolution of the optics, the camera and the motion together. None
    without edges."""
    widths = []
    for frame in turn.frames[:: max(1, len(turn.frames) // count)]:
        f = frame.astype(np.float32)
        slope = cv2.Sobel(cv2.GaussianBlur(f, (0, 0), 1), cv2.CV_32F, 0, 1)
        across = cv2.Sobel(cv2.GaussianBlur(f, (0, 0), 1), cv2.CV_32F, 1, 0)
        slope[np.abs(slope) < 4 * np.abs(across)] = 0
        slope[:12] = slope[-12:] = 0
        slope[:, :3] = slope[:, -3:] = 0
        strongest = np.argpartition(np.abs(slope).ravel(), -2000)[-2000::20]
        for y, x in zip(*np.unravel_index(strongest, slope.shape)):
            if not slope[y, x]:
                continue
            profile = f[y - 12 : y + 13, x - 2 : x + 3].mean(axis=1) * np.sign(slope[y, x])
            low, high = profile[:13].min(), profile[12:].max()
            if high - low < contrast:
                continue
            level = (profile - low) / (high - low)
            start, end = np.flatnonzero(level[:13] <= 0.1), np.flatnonzero(level[12:] >= 0.9)
            if start.size and end.size:
                widths.append(12 + end[0] - start[-1])
    return float(1000 * np.percentile(widths, 10) / turn.pixels_per_mm) if len(widths) > 10 else None


def replay(files):
    """The model of one sample from its saved turns, in the order they were
    made: how sharp, how deep, how late and how much each one tells."""
    model = Reconstruction()
    for name in files:
        saved = np.load(name)
        at = {axis: float(saved[axis]) for axis in ("phiy", "sampx", "sampy")}
        figures = model.add(Turn(saved["frames"], saved["omegas"], float(saved["pixels_per_mm"]),
                                 tuple(saved["beam"]), at, int(saved["zoom"])))
        step = np.median(np.abs(np.diff(saved["omegas"])))
        print(name, "degrees between frames: %.2f" % step, *("%s: %s" % item for item in figures.items()), sep="\n  ")
    return model


if __name__ == "__main__":
    replay(sys.argv[1:])
