"""Recognize occupied homestead production rows and split their gold counts."""

import cv2
import numpy as np

from src.image.home_items import crop
from src.image.numeric_ocr import is_slash, number_crop

_GOLD_MIN = np.array((0, 51, 153), dtype=np.uint8)
_GOLD_MAX = np.array((42, 255, 255), dtype=np.uint8)


def duration_strip(frame, *, forge=False):
    """Extract the active time beside the clock without the struck-through base time."""
    if frame is None:
        return None
    x1, y1, x2, y2 = (1470, 960, 1583, 991) if forge else (1310, 879, 1473, 920)
    area = crop(frame, x1 / 1920, y1 / 1080, x2 / 1920, y2 / 1080)
    if area.size == 0:
        return None
    # Use the active text color for bounds only. Keep the original pixels for OCR.
    if forge:
        # The gray base time sits on the same line, just right of the white total.
        active = area[:, :, :3].min(axis=2) >= 215
    else:
        # The yellow total moves up when a gray base time appears below it.
        blue, green, red = cv2.split(area[:, :, :3])
        active = (green >= 165) & (red >= 160) & (cv2.subtract(green, blue) >= 20)
    ys, xs = np.nonzero(active)
    if not len(xs):
        return None
    left, right = int(xs.min()), int(xs.max()) + 1
    top, bottom = int(ys.min()), int(ys.max()) + 1
    scale = frame.shape[0] / 1080
    if not 10 * scale <= bottom - top <= 25 * scale or right - left < 12 * scale:
        return None
    pad = max(1, round(3 * scale))
    return area[max(0, top - pad) : bottom + pad, max(0, left - pad) : right + pad, :3].copy()


def has_queue_action(field: np.ndarray) -> bool:
    """An occupied row has a white cancel cross or collection basket at its right edge."""
    white = (field.min(axis=2) >= 165).astype(np.uint8)
    height, width = white.shape
    _, _, components, _ = cv2.connectedComponentsWithStats(white)
    return any(
        0.20 * height <= h <= 0.80 * height
        and 0.70 * h <= w <= 1.60 * h
        and 0.15 * w * h <= area <= 0.80 * w * h
        and abs(x + w / 2 - width / 2) < width * 0.20
        and abs(y + h / 2 - height / 2) < height * 0.20
        for x, y, w, h, area in components[1:]
    )


def split_queue_count(field: np.ndarray):
    """Return two number crops with their digit counts, or None if the divider is unclear."""
    gold = cv2.inRange(cv2.cvtColor(field, cv2.COLOR_BGR2HSV), _GOLD_MIN, _GOLD_MAX)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(gold)
    height = field.shape[0]
    glyphs = sorted(
        (x, y, w, h, i)
        for i, (x, y, w, h, _) in enumerate(stats[1:].tolist(), 1)
        if 0.23 * height <= h <= 0.67 * height and 0.36 * height <= y + h / 2 <= 0.65 * height
    )
    # The completed count is larger than both the slash and the total. A "1"
    # can be as narrow as the slash, but its top does not lean to the right.
    for index, glyph in enumerate(glyphs[1:-1], 1):
        h = glyph[3]
        if h > height * 0.46 or glyphs[index - 1][3] < 1.2 * h:
            continue
        if is_slash(labels, glyph):
            return number_crop(field, glyphs[:index]), number_crop(field, glyphs[index + 1 :])
    return None
