"""Locate the gold done/total glyphs on a single homestead production row."""

import cv2
import numpy as np

_GOLD_MIN = np.array((0, 51, 153), dtype=np.uint8)
_GOLD_MAX = np.array((42, 255, 255), dtype=np.uint8)


def _number_crop(field, glyphs):
    left = min(x for x, *_ in glyphs)
    top = min(y for _, y, *_ in glyphs)
    right = max(x + w for x, _, w, _, _ in glyphs)
    bottom = max(y + h for _, y, _, h, _ in glyphs)
    # Keep the digit edges without including the slash or neighbouring artwork.
    padding = round((bottom - top) * 0.15)
    image = cv2.copyMakeBorder(
        field[top:bottom, left:right], padding, padding, padding, padding, cv2.BORDER_CONSTANT, value=(55, 55, 55)
    )
    return image, len(glyphs)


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
    for index, (x, y, w, h, label) in enumerate(glyphs[1:-1], 1):
        if h > height * 0.46 or w > h * 0.5 or glyphs[index - 1][3] < 1.2 * h:
            continue
        rows, cols = np.nonzero(labels[y : y + h, x : x + w] == label)
        if cols[rows < h / 3].mean() - cols[rows >= 2 * h / 3].mean() > 0.10 * h:
            return _number_crop(field, glyphs[:index]), _number_crop(field, glyphs[index + 1 :])
    return None
