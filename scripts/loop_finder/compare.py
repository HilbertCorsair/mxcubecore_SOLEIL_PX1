"""Compare the classical loop finder with murko on saved centring frames.

PX1MiniDiff.takePictureAnalysis saves each centring's frames (img_*.jpg, one
per omega, seconds apart) and murko's annotated copies (img_*_analysis.jpg).
The frames of one centring (three, each within 6 s of the last) go to the
finder together. For each frame, writes murko's copy and the classical
finding side by side to OUT, and prints one CSV row, largest disagreement (in
µm) first. Murko's click is the yellow dot on its copy, or its red box centre
when the click hides under it. The zoom is not saved with the frames: give
its pixels per mm (zoom 2 by default), and N to take a random N centrings.

    python scripts/loop_finder/compare.py FRAMES_DIR OUT [PIXELS_PER_MM [N]]
"""

import csv
import datetime
import os
import random
import sys
from pathlib import Path

import cv2
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from mxcubecore.HardwareObjects.SOLEIL.PX1 import loop_finder  # noqa: E402


def murko_click(drawing):
    """Murko's click on its annotated copy, as fractions of the image."""
    b, g, r = np.moveaxis(drawing[:-40].astype(int), 2, 0)  # not the text
    for dot in ((b < 90) & (g > 200) & (r > 200), (b < 60) & (g < 60) & (r > 200)):
        ys, xs = np.nonzero(dot)
        if xs.size >= 5:
            return np.median(xs) / drawing.shape[1], np.median(ys) / drawing.shape[0]
    return None


def centrings(frames, gap=6):
    """The frames of each centring: three, each within gap seconds of the last."""
    paths = sorted(Path(frames).glob("img_*[0-9].jpg"))
    times = [datetime.datetime.strptime(p.stem[4:], "%Y%m%d-%H%M%S") for p in paths]
    groups = [[paths[0]]]
    for path, before, after in zip(paths[1:], times, times[1:]):
        if (after - before).total_seconds() <= gap:
            groups[-1].append(path)
        else:
            groups.append([path])
    analysed = [[p.with_stem(p.stem + "_analysis") for p in g] for g in groups]
    return [g for g, a in zip(groups, analysed) if len(g) == 3 and all(p.exists() for p in a)]


def main(frames, out, pixels_per_mm=1269, n=None):
    pixels_per_mm = float(pixels_per_mm)
    os.makedirs(out, exist_ok=True)
    groups = centrings(frames)
    if n:
        groups = sorted(random.Random(0).sample(groups, int(n)))
    rows = []
    for group in groups:
        images = [cv2.cvtColor(cv2.imread(str(path)), cv2.COLOR_BGR2RGB) for path in group]
        for path, image, finding in zip(group, images, loop_finder.find(images, pixels_per_mm)):
            murko = cv2.imread(str(path.with_stem(path.stem + "_analysis")))
            cv2.imwrite(os.path.join(out, path.name), np.hstack([murko, loop_finder.draw(image, finding)]))
            click = murko_click(murko)
            offset = np.subtract(finding.click, click or np.nan) * image.shape[1::-1]
            distance = 1000 * np.hypot(*offset) / pixels_per_mm
            rows.append((path.name, *(click or ("", "")), *finding.click, distance, finding.sharpness))

    rows.sort(key=lambda row: -np.nan_to_num(row[5], nan=-1))
    writer = csv.writer(sys.stdout)
    writer.writerow(["frame", "murko_x", "murko_y", "x", "y", "distance_um", "sharpness"])
    writer.writerows([round(v, 3) if isinstance(v, float) else v for v in row] for row in rows)


if __name__ == "__main__":
    main(*sys.argv[1:])
