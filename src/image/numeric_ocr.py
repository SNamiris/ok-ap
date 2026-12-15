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
