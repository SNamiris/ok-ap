"""Text recognition and parsing shared across home views."""

import re
import unicodedata

from opencc import OpenCC

_SIMPLIFY = OpenCC("t2s")


class HomeReadError(RuntimeError):
    """A game view could not be verified well enough to change the order or queue."""


def clean(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def item_name(text):
    # The OCR can alternate between simplified and traditional glyphs for the same label.
    return _SIMPLIFY.convert(clean(text))


def ratio(text):
    match = re.fullmatch(r"([\d,.]+[KkMm万萬]?)\/(\d+)", clean(text))
    if match and int(match[2]) > 0:
        return match[1], int(match[2])
    return None


def recognize(task, strips):
    """The locations are known, so skip the text detector and batch the recognizer."""
    if not strips:
        return []
    engine = task.executor.ocr_lib()
    if hasattr(engine, "text_recognizer"):
        return [clean(text) if score >= 0.80 else "" for text, score in engine.text_recognizer(strips)]
    return [clean("".join(box.name for box in task.ocr(0, 0, 1, 1, frame=strip))) for strip in strips]
