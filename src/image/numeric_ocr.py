"""Small digit crops shared by fixed-layout game counters."""

import cv2
import numpy as np


def number_crop(field, glyphs):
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


def is_slash(labels, glyph):
    x, y, w, h, label = glyph
    if w > h * 0.5:
        return False
    rows, cols = np.nonzero(labels[y : y + h, x : x + w] == label)
    return cols[rows < h / 3].mean() - cols[rows >= 2 * h / 3].mean() > 0.10 * h


def split_power_count(field: np.ndarray):
    """Separate the equal-height white numbers on the commission board and chest."""
    # The board has a translucent backdrop, the chest a dark one.
    light = field.min(axis=2)
    white = light > (np.median(light) + light.max()) / 2
    _, labels, stats, _ = cv2.connectedComponentsWithStats(white.astype(np.uint8))
    height = field.shape[0]
    glyphs = sorted(
        (x, y, w, h, i)
        for i, (x, y, w, h, _) in enumerate(stats[1:].tolist(), 1)
        if x > 0 and 0.25 * height <= h <= 0.65 * height and 0.35 * height <= y + h / 2 <= 0.65 * height
    )
    dividers = [i for i, glyph in enumerate(glyphs[1:-1], 1) if is_slash(labels, glyph)]
    if len(dividers) != 1:
        return None
    index = dividers[0]
    return number_crop(field, glyphs[:index]), number_crop(field, glyphs[index + 1 :])


def recognize_crops(reader, images):
    """Keep batch positions aligned when text detection is disabled."""
    results = reader.ocr(images, det=False, cls=False) if reader is not None else None
    if not results or not results[0] or len(results[0]) != len(images):
        return None
    return results[0]


def decode_digit_pair(pair, readings):
    """Check both sides against their visible glyph counts. Zero is valid on the left."""
    values = []
    for (_, digits), (text, confidence) in zip(pair, readings, strict=True):
        if not (confidence >= 0.85 and len(text) == digits and text.isascii() and text.isdecimal()):
            return None
        values.append(int(text))
    return (values[0], values[1]) if values[1] > 0 else None
