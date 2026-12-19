"""Text recognition and parsing shared across home views."""

import re
import unicodedata

import cv2
from opencc import OpenCC

from src.image.production_queue import duration_strip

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


_DURATION = re.compile(
    r"(?:(?P<h>[0-9]{1,2})(?:小时|时|时间|시간|hrs?|h))?"
    r"(?:(?P<m>[0-9]{1,2})(?:分钟|分|분|mins?|m))?"
    r"(?:(?P<s>[0-9]{1,2})(?:秒|초|secs?|s))?"
)


def parse_duration(text: str) -> int | None:
    """Decode the selected batch's total, never an inventory count or unit time."""
    value = item_name(text).casefold()
    match = _DURATION.fullmatch(value)
    if not match:
        return None
    hours, minutes, seconds = (int(n or 0) for n in match.groups())
    if hours >= 24 or minutes >= 60 or seconds >= 60:
        return None
    if match["h"] is not None:
        if not hours or match["m"] is None:
            return None
        # The game truncates h/m previews, so the actual end can be up
        # to 59 seconds later. Do not release the product too early.
        if match["s"] is None:
            seconds = 59
    elif match["m"] is not None and (not minutes or match["s"] is None):
        return None
    return hours * 3600 + minutes * 60 + seconds or None


def read_batch_duration(task, frame, *, forge=False) -> int | None:
    """Read two renderings of the same verified preview before committing input."""
    strip = duration_strip(frame, forge=forge)
    if strip is None:
        return None
    enlarged = cv2.resize(strip, None, fx=2, fy=2, interpolation=cv2.INTER_CUBIC)
    values = {parse_duration(s) for s in recognize(task, [strip, cv2.bitwise_not(enlarged)])}
    values.discard(None)
    return values.pop() if len(values) == 1 else None
