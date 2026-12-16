"""Find the sample on PX1 camera frames by image processing alone.

The frames show a uniform grey background with the pin coming in from the
left, along the horizontal goniometer axis. Anything that differs from the
background, in grey level or by an edge, is the pin. Whatever the pin is
like (a fine stem, a pen-nib base, the dark support at the left), the loop is
at its tip: the ellipse through the loop's top and bottom, where it is
widest, and the tip. A column stays the same column at every omega, the axis
being horizontal, so the frames of one centring agree on the loop's column.
A crystal shows up as straight edges inside the loop.

Sizes of the sample are in mm, converted with the zoom's calibration, so a
loop is the same loop at every zoom. Only the sizes that belong to the camera
(noise smoothing) are in pixels.
"""

from typing import NamedTuple

import cv2
import numpy as np

# Nothing found: the frame is empty, background noise on a smooth light. (A
# frame taken without light, see unlit, tells nothing at all.) The pin is
# then most likely still left of the view: centring on the left margin moves
# it in. What follows is up to mxcubecore: look again, then turn omega by up
# to 3 x 60 degrees, then unmount and go on to the next sample.
EMPTY_CLICK = (0.0, 0.5)
# The pin runs past the right edge: the click is on that edge, x = RIGHT_EDGE,
# in the middle of the pin there. Centring it moves the pin half a frame left;
# mxcubecore repeats that until the tip is in view.
RIGHT_EDGE = 1.0


class End(NamedTuple):
    """The far end of the pin in a view, in pixels of the frame."""

    x: float
    y: float
    cut: bool  # the pin leaves the view there: not its tip


class Finding(NamedTuple):
    """Where the sample is, in fractions of the image width and height."""

    click: tuple  # (x, y): the point to bring to the image centre
    ellipse: tuple | None  # ((x, y), (a, b)): the loop's centre and semi-axes
    box: tuple | None  # (x1, y1, x2, y2): the ellipse's box, the grid to draw
    sharpness: float  # variance of the Laplacian in the box: higher is sharper
    crystal: tuple | None  # (x, y) of the straight edges inside the loop


def _off_background(values, k):
    """Pixels more than k robust deviations (MAD) away from the median."""
    sample = values[::4, ::4]  # plenty for the statistics, 16 times faster
    median = np.median(sample)
    spread = 1.4826 * np.median(np.abs(sample - median)) + 1e-6
    return np.abs(values - median) > k * spread


def unlit(grey, min_light=25):
    """The light is off: no part of the view is bright. A dark view with a
    bright part is the pin: its support, or its thick stem, fills the view."""
    tenth, hundredth = np.percentile(grey[::4, ::4], [90, 99])
    return tenth < min_light and hundredth < 2 * min_light


def pin_mask(grey, pixels_per_mm, k=6.0, gap=0.02, min_area=0.05**2, min_light=25, noise=2):
    """The pin as a 0/1 mask with the inside of the loop filled; empty if none.

    Args:
        min_light: the grey level (0-255) under which a frame is dark: unlit,
            the mask is empty; lit, the pin's base fills the view.
        gap: gaps in the outline narrower than this (mm) are closed.
        min_area: the smallest pin (mm²): anything smaller is dust or noise.
        noise: the camera noise is smoothed over this many pixels.
    """
    # Lit but mostly dark: the pin is all of the view (it runs past the right
    # edge).
    if unlit(grey, min_light):
        return np.zeros(grey.shape, np.uint8)
    if np.median(grey[::4, ::4]) < min_light:
        return np.ones(grey.shape, np.uint8)
    blur = cv2.GaussianBlur(grey.astype(np.float32), (0, 0), noise)
    edges = cv2.magnitude(cv2.Sobel(blur, cv2.CV_32F, 1, 0), cv2.Sobel(blur, cv2.CV_32F, 0, 1))
    mask = (_off_background(blur, k) | _off_background(edges, k)).astype(np.uint8)
    size = 2 * int(gap * pixels_per_mm / 2) + 1
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, np.ones((size, size), np.uint8))
    # Dust and noise are small. A loop far out of focus can come apart from
    # its stem, so all large parts are kept, not just the largest.
    count, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    large = np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= min_area * pixels_per_mm**2)
    mask = np.isin(labels, 1 + large).astype(np.uint8)
    # Fill what the outside cannot reach: the inside of the loop
    outside = cv2.copyMakeBorder(mask, 1, 1, 1, 1, cv2.BORDER_CONSTANT, value=0)
    cv2.floodFill(outside, None, (0, 0), 1)
    return mask | (1 - outside[1:-1, 1:-1])


def empty_view(frames):
    """The view without the pin, from the frames of a turn of omega.

    Only the pin moves, and it is darker than the light behind it: nearly the
    brightest each pixel gets is the background, with its vignetting.
    """
    some = np.asarray(frames)[:: max(1, len(frames) // 30)]
    return cv2.GaussianBlur(np.percentile(some, 90, axis=0).astype(np.float32), (0, 0), 1)


def far_end(grey, pixels_per_mm, empty=None, contrast=0.06, noise=0.5, min_area=0.05**2):
    """The End of the pin in a view, None when no pin is seen.

    pin_mask tells the pin from the view's own statistics: it misses one far
    out of focus, which a pin far from the axis is. With empty (empty_view),
    what is darker than it by more than contrast is the pin too.
    """
    mask = pin_mask(grey, pixels_per_mm, noise=noise)
    height, width = grey.shape
    if empty is not None:
        blur = cv2.GaussianBlur(grey.astype(np.float32), (0, 0), 1)
        # The lamp's level: the pin only darkens, the brighter part is free.
        # What is brighter than empty is where the pin was during the turn
        level = np.percentile(blur[::4, ::4] / np.maximum(empty[::4, ::4], 1), 80)
        differs = level * empty - blur > np.maximum(contrast * empty, 4)
        _, labels, stats, _ = cv2.connectedComponentsWithStats(differs.astype(np.uint8))
        large = np.flatnonzero(stats[1:, cv2.CC_STAT_AREA] >= min_area * pixels_per_mm**2)
        mask = mask | np.isin(labels, 1 + large)
    columns = np.flatnonzero(mask.any(axis=0))
    if not columns.size:
        return None
    tip, near = columns[-1], int(0.05 * pixels_per_mm)
    if tip == width - 1:
        return End(tip, float(np.flatnonzero(mask[:, tip]).mean()), True)
    last = mask[:, max(0, tip - near) : tip + 1].any(axis=1)
    for row in (0, height - 1):  # leaves by the top or the bottom
        if last[row]:
            return End(tip, row, True)
    return End(tip, float(np.flatnonzero(last).mean()), False)


def _crystal(grey, mask, centre, axes, min_edge):
    """The middle of the long straight edges inside the ellipse, or None."""
    height, width = grey.shape
    inside = np.zeros_like(mask)
    cv2.ellipse(inside, centre, axes, 0, 0, 360, 1, -1)
    inside &= mask
    # Only the box around the ellipse is searched
    x0, y0 = max(0, centre[0] - axes[0]), max(0, centre[1] - axes[1])
    box = grey[y0 : centre[1] + axes[1] + 1, x0 : centre[0] + axes[0] + 1]
    segments = cv2.createLineSegmentDetector().detect(box)[0] if box.size else None
    if segments is None:
        return None
    ends = np.rint(segments.reshape(-1, 4)).astype(int) + [x0, y0, x0, y0]
    x_a, y_a, x_b, y_b = ends.clip(0, [width - 1, height - 1] * 2).T
    lengths = np.hypot(x_b - x_a, y_b - y_a)
    keep = (inside[y_a, x_a] & inside[y_b, x_b]).astype(bool) & (lengths >= min_edge)
    if not keep.any():
        return None
    middles = np.array([(x_a + x_b) / 2 / width, (y_a + y_b) / 2 / height])[:, keep]
    return tuple(np.average(middles, axis=1, weights=lengths[keep]))


def ellipse_scores(top, bottom, tip):
    """How well the ellipse centred on each column traces the pin's outline.

    The pin spans rows top[u] to bottom[u] in column u and ends at column tip.
    The ellipse centred on column c has the pin's top and bottom there and its
    right end on the tip. The loop's widest column gives the ellipse that
    follows the outline; a column of the stem or of a wide base gives a long
    ellipse the pin does not fill.

    Returns:
        For each column, the mean overlap (0 to 1) of its ellipse with the
        pin, column by column; 0 where there is no such ellipse.
    """
    width = top.size
    top, bottom = top[: tip + 1], bottom[: tip + 1]  # nothing beyond the tip
    u = np.arange(tip + 1)
    c = u[:, None]
    a = np.maximum(tip - c, 1)
    y = (top + bottom)[:, None] / 2
    b = np.maximum(bottom - top, 0)[:, None] / 2
    half = b * np.sqrt(np.clip(1 - ((u - c) / a) ** 2, 0, None))
    overlap = np.minimum(y + half, bottom) - np.maximum(y - half, top)
    union = np.maximum(y + half, bottom) - np.minimum(y - half, top)
    on_ellipse = (u >= c - a) & (u <= tip)
    scores = np.where(on_ellipse, overlap.clip(0) / np.maximum(union, 1), 0).sum(axis=1)
    scores /= np.maximum(on_ellipse.sum(axis=1), 1)
    scores[(u >= tip) | (b[:, 0] == 0)] = 0
    return np.pad(scores, (0, width - tip - 1))


def find(images, pixels_per_mm, fit=0.7, max_aspect=3.0, rim=0.4, min_edge=0.15, shrink=4, noise=2, columns=None):
    """Find the loop on the frames of one centring, omega turned between them.

    Args:
        images: the camera frames, grey or RGB: one, or several of the same
            pin, not moved between them but turned around the goniometer axis.
        pixels_per_mm: the calibration of the zoom the frames were taken at.
        fit: the least mean overlap (0 to 1) of the loop ellipse with the pin.
            Below it the loop cannot be told apart from the pin (a pen-nib
            base at zoom 1): the click is then on the tip itself.
        max_aspect: a loop is roughly round: no ellipse longer than this
            many times its height in the frame where it is tallest, the
            frame that sees the loop face on.
        rim: crystal edges lie inside the loop ellipse shrunk by this
            fraction: the rim has long edges too.
        min_edge: the shortest crystal edge, as a fraction of the loop height.
        shrink: the loop is searched for on frames this many times smaller,
            for speed; its sharpness and crystal are measured at full size.
        noise: the camera noise is smoothed over this many pixels of images.
        columns: (first, last) column of images the loop's centre is between,
            when known from a lower zoom.

    Returns:
        One Finding per frame. The loop's column is the same on all of them.
    """
    greys = [im if im.ndim == 2 else cv2.cvtColor(im, cv2.COLOR_RGB2GRAY) for im in images]
    smalls = [cv2.resize(grey, None, fx=1 / shrink, fy=1 / shrink, interpolation=cv2.INTER_AREA) for grey in greys]
    height, width = smalls[0].shape
    masks = [pin_mask(small, pixels_per_mm / shrink, noise=noise / shrink) for small in smalls]
    rows = np.arange(height)[:, None]
    tops = [np.where(mask, rows, height).min(axis=0) for mask in masks]
    bottoms = [np.where(mask, rows, -1).max(axis=0) for mask in masks]
    tips = [np.flatnonzero(mask.any(axis=0))[-1] if mask.any() else None for mask in masks]
    seen = [i for i, tip in enumerate(tips) if tip is not None]
    # The frames agree on the loop's column: the best ellipse on all of them
    scores = sum(ellipse_scores(tops[i], bottoms[i], tips[i]) for i in seen)
    scores = scores / max(len(seen), 1) if seen else np.zeros(width)
    if seen:
        tallest = np.max([bottoms[i] - tops[i] for i in seen], axis=0)
        scores[max(tips[i] for i in seen) - np.arange(width) > max_aspect * tallest / 2] = 0
    if columns:
        u = np.arange(width) * shrink
        scores[(u < columns[0]) | (u > columns[1])] = 0
    c = int(scores.argmax())

    findings = []
    for grey, mask, top, bottom, tip in zip(greys, masks, tops, bottoms, tips):
        if tip is None:
            findings.append(Finding(EMPTY_CLICK, None, None, 0.0, None))
        elif tip == width - 1:
            findings.append(Finding((RIGHT_EDGE, (top[tip] + bottom[tip]) / 2 / height), None, None, 0.0, None))
        elif scores[c] < fit or c >= tip or bottom[c] < top[c]:
            click = (tip / width, (top[tip] + bottom[tip]) / 2 / height)
            findings.append(Finding(click, None, None, 0.0, None))
        else:
            y, a, b = (top[c] + bottom[c]) / 2, tip - c, (bottom[c] - top[c]) / 2
            # The box holds all the pin over the loop's columns: a crystal
            # may stick out of the loop
            x1 = max(0, c - a)
            y1, y2 = top[x1 : tip + 1].min(), bottom[x1 : tip + 1].max()
            # At full size: (x1, y1) to (tip, y2) is the box
            s = shrink
            sharpness = float(cv2.Laplacian(grey[s * y1 : s * (y2 + 1), s * x1 : s * (tip + 1)], cv2.CV_64F).var())
            mask = cv2.resize(mask, grey.shape[::-1], interpolation=cv2.INTER_NEAREST)
            axes = (int((1 - rim) * a * s), int((1 - rim) * b * s))
            crystal = _crystal(grey, mask, (c * s, int(y * s)), axes, min_edge * 2 * b * s)
            centre = (c / width, y / height)
            box = (x1 / width, y1 / height, tip / width, y2 / height)
            findings.append(Finding(centre, (centre, (a / width, b / height)), box, sharpness, crystal))
    return findings


def draw(image, finding):
    """A BGR copy of image with the finding on it: loop box, click, crystal."""
    code = cv2.COLOR_GRAY2BGR if image.ndim == 2 else cv2.COLOR_RGB2BGR
    drawing = cv2.cvtColor(image, code)
    height, width = image.shape[:2]

    def pixel(x, y):
        return int(x * width), int(y * height)

    if finding.box:
        cv2.rectangle(drawing, pixel(*finding.box[:2]), pixel(*finding.box[2:]), (255, 0, 0), 2)
        cv2.ellipse(drawing, pixel(*finding.ellipse[0]), pixel(*finding.ellipse[1]), 0, 0, 360, (255, 0, 255), 2)
    cv2.circle(drawing, pixel(*finding.click), 6, (0, 255, 255), -1)
    if finding.crystal:
        cv2.drawMarker(drawing, pixel(*finding.crystal), (0, 200, 0), cv2.MARKER_CROSS, 20, 2)
    text = "sharpness %.0f" % finding.sharpness if finding.box else "no loop"
    cv2.putText(drawing, text, (10, height - 10), cv2.FONT_HERSHEY_SIMPLEX, 0.7, (0, 0, 255), 2)
    return drawing
