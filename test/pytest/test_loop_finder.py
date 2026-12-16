"""The classical loop finder on synthetic PX1 centring frames.

A centring takes three frames, omega turned by 120° between them. A frame is
a grey, noisy background with the pin coming in from the left. The loop is
flat: its height on the image follows |cos omega|. The stem, a pen-nib base
or a lump of ice are round: they look the same at every omega.
"""

import time

import cv2
import numpy as np
import pytest

from mxcubecore.HardwareObjects.SOLEIL.PX1 import loop_finder

WIDTH, HEIGHT = 640, 512
ZOOM1, ZOOM2 = 658, 1269  # pixels per mm, from soleil_px1/zoom.xml
LOOP, CRYSTAL = (380, 256), (395, 250)
FACE_ON = np.abs(np.cos(np.radians([20, 140, 260])))  # 0.94, 0.77, 0.17


# As on PX1: the light is brightest low left of the centre and falls to
# about half in the far corner, and a dust spot sits in the optics.
y, x = np.mgrid[0:HEIGHT, 0:WIDTH]
VIGNETTE = 1 - 0.5 * ((x - 0.33 * WIDTH) ** 2 + (y - 0.78 * HEIGHT) ** 2) / WIDTH**2
cv2.circle(VIGNETTE, (560, 300), 5, 0.6, -1)


def frames(pin=None, blur=0, light=None):
    """The three frames of a centring; pin(image, face_on) draws the pin."""
    rng = np.random.default_rng(0)
    for face_on in FACE_ON:
        image = np.full((HEIGHT, WIDTH), 128.0)
        if pin:
            pin(image, face_on)
        if blur:
            image = cv2.GaussianBlur(image, (0, 0), blur)
        if light is not None:
            image *= light
        image += rng.normal(0, 3, image.shape)
        yield np.clip(image, 0, 255).astype(np.uint8)


def loop(image, face_on, centre=LOOP, axes=(75, 60), film=120):
    axes = (axes[0], max(3, int(axes[1] * face_on)))
    cv2.ellipse(image, centre, axes, 0, 0, 360, film, -1)
    cv2.ellipse(image, centre, axes, 0, 0, 360, 70, 6)


def fine_pin(image, face_on, stem=18):
    cv2.rectangle(image, (0, 256 - stem // 2), (305, 256 + stem // 2), 60, -1)
    loop(image, face_on)
    if face_on > 0.5:
        box = cv2.boxPoints((CRYSTAL, (34, 20 * face_on), 25)).astype(np.int32)
        cv2.fillPoly(image, [box], 85)


def nib_pin(image, face_on, with_loop=True):
    cv2.rectangle(image, (0, 120), (90, 390), 40, -1)  # support
    nib = np.array([(90, 170), (90, 340), (430, 259), (430, 253)], np.int32)
    cv2.fillPoly(image, [nib], 60)
    if with_loop:
        loop(image, face_on, (455, 256), (25, 25), film=70)
    cv2.circle(image, (600, 100), 4, 60, -1)  # dust, right of the tip


def pixels(point):
    return np.array(point) * (WIDTH, HEIGHT)


def clicks(findings):
    return np.array([pixels(finding.click) for finding in findings])


def test_empty_frames_click_the_left_margin():
    empty = loop_finder.Finding(loop_finder.EMPTY_CLICK, None, None, 0.0, None)
    assert loop_finder.find(list(frames()), ZOOM2) == [empty] * 3


def test_dark_frames_are_nothing_found():
    dark = [(frame * 0.1).astype(np.uint8) for frame in frames(fine_pin)]
    clicks = [finding.click for finding in loop_finder.find(dark, ZOOM2)]
    assert clicks == [loop_finder.EMPTY_CLICK] * 3


def test_vignetted_empty_frames_are_nothing_found():
    clicks = [finding.click for finding in loop_finder.find(list(frames(light=VIGNETTE)), ZOOM2)]
    assert clicks == [loop_finder.EMPTY_CLICK] * 3


def test_pin_past_the_right_edge_clicks_that_edge():
    def long_pin(image, face_on):  # the loop is out of view, right of the frame
        cv2.rectangle(image, (0, 300), (WIDTH, 360), 60, -1)

    for finding in loop_finder.find(list(frames(long_pin)), ZOOM1):
        assert finding.click[0] == loop_finder.RIGHT_EDGE
        assert pixels(finding.click)[1] == pytest.approx(330, abs=10)
        assert finding.box is None


def test_a_pin_base_filling_the_view_clicks_the_right_edge():
    def base(image, face_on):  # dark, over 60 % of the frame, lit around it
        cv2.rectangle(image, (0, int(0.2 * HEIGHT)), (WIDTH, int(0.85 * HEIGHT)), 15, -1)

    for finding in loop_finder.find(list(frames(base)), ZOOM1):
        assert finding.click[0] == loop_finder.RIGHT_EDGE


def test_loop_and_crystal_are_found():
    rgb = [cv2.cvtColor(frame, cv2.COLOR_GRAY2RGB) for frame in frames(fine_pin)]
    findings = loop_finder.find(rgb, ZOOM2)
    assert np.abs(clicks(findings) - LOOP).max() < 10
    face_on = findings[0]
    x1, y1, x2, y2 = pixels(face_on.box[:2]).tolist() + pixels(face_on.box[2:]).tolist()
    # The ellipse's box: the rim's outer edge, give or take the edge halo of
    # one pixel of the shrunk frame
    assert (x1, x2) == (pytest.approx(302, abs=8), pytest.approx(458, abs=6))
    assert (y1, y2) == (pytest.approx(197, abs=10), pytest.approx(315, abs=10))
    assert np.hypot(*(pixels(face_on.crystal) - CRYSTAL)) < 8


@pytest.mark.parametrize("stem", [18, 150], ids=["fine stem", "stem wider than the loop"])
def test_loop_at_the_tip_whatever_the_stem(stem):
    def pin(image, face_on):
        fine_pin(image, face_on, stem)
        cv2.circle(image, (455, 256), 12, 60, -1)  # a lump of ice at the tip

    x = clicks(loop_finder.find(list(frames(pin)), ZOOM2))[:, 0]
    assert np.abs(x - LOOP[0]).max() < 10


def test_out_of_focus_loop_is_found_but_less_sharp():
    sharp, blurred = (loop_finder.find(list(frames(fine_pin, blur)), ZOOM2)[0] for blur in (0, 6))
    assert np.hypot(*(pixels(blurred.click) - LOOP)) < 15
    assert blurred.sharpness < sharp.sharpness / 2


def test_zoom1_nib_pin_clicks_its_tip_loop():
    findings = loop_finder.find(list(frames(nib_pin)), ZOOM1)
    assert np.abs(clicks(findings) - (455, 256)).max() < 12


def test_zoom1_nib_pin_without_loop_clicks_its_tip():
    def pin(image, face_on):
        nib_pin(image, face_on, with_loop=False)

    # Zoom 1 only has to bring the tip into the zoom 2 view, 1 mm wide
    findings = loop_finder.find(list(frames(pin)), ZOOM1)
    assert np.abs(clicks(findings) - (430, 256)).max() < 0.1 * ZOOM1


def test_a_centring_takes_less_than_a_tenth_of_a_second():
    camera = [cv2.resize(frame, (1360, 1024)) for frame in frames(fine_pin)]
    loop_finder.find(camera, ZOOM2)  # warm up
    start = time.perf_counter()
    loop_finder.find(camera, ZOOM2)
    assert time.perf_counter() - start < 0.1


def test_a_pin_far_out_of_focus_shows_against_the_empty_view():
    """Seen on the beamline's frames: vignetting hides a blurred pin."""
    rng = np.random.default_rng(4)
    y, x = np.mgrid[-1:1:256j, -1:1:340j]
    light = 190 * np.exp(-1.2 * (x**2 + y**2))
    frames = []
    for row in range(40, 220, 6):  # it moves as omega turns
        through = np.ones((256, 340), np.float32)
        through[row - 8 : row + 8, :150] = 0.5
        through = cv2.GaussianBlur(through, (0, 0), 14)
        frames.append((light * through + rng.normal(0, 1, light.shape)).clip(0, 255).astype(np.uint8))
    nothing = (light + rng.normal(0, 1, light.shape)).astype(np.uint8)
    empty = loop_finder.empty_view(frames)
    assert loop_finder.far_end(nothing, 658 / 4, empty) is None
    assert loop_finder.far_end(nothing, 658 / 4) is None
    end = loop_finder.far_end(frames[14], 658 / 4, empty)
    assert not end.cut and (end.x, end.y) == (pytest.approx(155, abs=20), pytest.approx(124, abs=8))
    empty[100:150, 200:] = 60  # the pin was there for most of the turn
    assert loop_finder.far_end(nothing, 658 / 4, empty) is None


@pytest.mark.parametrize(("box", "cut"), [
    ((120, 136, 0, 340), True), ((0, 60, 180, 200), True), ((200, 256, 180, 200), True), ((120, 136, 0, 200), False)])
def test_the_far_end_tells_a_tip_from_a_pin_leaving_the_view(box, cut):
    y0, y1, x0, x1 = box
    grey = np.random.default_rng(5).normal(180, 2, (256, 340))
    grey[y0:y1, x0:x1] = 40
    end = loop_finder.far_end(grey.astype(np.uint8), 658 / 4)
    assert end.cut == cut and end.x == pytest.approx(x1 - 1, abs=4)


def test_a_base_filling_the_view_is_not_a_light_turned_off():
    grey = np.full((256, 340), 12, np.uint8)
    assert loop_finder.unlit(grey) and loop_finder.far_end(grey, 658 / 4) is None
    grey[:30, 300:] = 170  # a bright corner is left
    assert not loop_finder.unlit(grey)
    assert loop_finder.far_end(grey, 658 / 4).cut
