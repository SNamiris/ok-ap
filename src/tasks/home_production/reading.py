"""Read per-slot counts and material labels for legacy production plans."""

import re
from dataclasses import dataclass
from enum import Enum, auto
from typing import TYPE_CHECKING

import numpy as np

from src.home.production import QUEUE_SLOT_CENTERS, QUEUE_SLOT_SHIFTS, production_quantity, slot_digits
from src.home.reading import HomeReadError, clean
from src.image.home_items import crop
from src.image.numeric_ocr import decode_digit_pair, recognize_crops
from src.image.production_queue import has_queue_action

if TYPE_CHECKING:
    from src.core.base_game_task import BaseGameTask
else:
    BaseGameTask = object

_INTEGER = r"(?:\d{1,3}(?:,\d{3})+|\d+)"
_STOCK = re.compile(rf"({_INTEGER}(?:\.\d+)?[KkMm万萬]|{_INTEGER})(?:[/⁄∕]({_INTEGER}))?")


def parse_stock(text: str) -> tuple[str, int | None] | None:
    """Keep the displayed unit so abbreviated stock cannot authorize spending."""
    match = _STOCK.fullmatch(clean(text))
    if not match:
        return None
    needed = int(match[2].replace(",", "")) if match[2] else None
    if needed == 0:
        return None
    return match[1].replace(",", ""), needed


def ratio(text: str) -> tuple[str, int] | None:
    stock = parse_stock(text)
    if stock and stock[1] is not None:
        return stock[0], stock[1]
    return None


def _level(frame, x, y):
    return np.median(crop(frame, x - 0.002, y - 0.002, x + 0.002, y + 0.002))


def is_detail(frame):
    return (
        _level(frame, 0.300, 0.325) < 90
        and _level(frame, 0.720, 0.321) > 228
        and 194 < _level(frame, 0.500, 0.669) < 228
    )


def is_workshop(frame):
    return (
        _level(frame, 0.687, 0.840) < 105
        and _level(frame, 0.827, 0.852) < 110
        and _level(frame, 0.625, 0.165) > 170
        and _level(frame, 0.636, 0.736) > 155
        and _level(frame, 0.720, 0.774) > 166
    )


QUEUE_INDICES = range(len(QUEUE_SLOT_CENTERS))


class SlotState(Enum):
    """Rows without a readable count. A readable occupied row is a QueueSlot."""

    IDLE = auto()
    OCCUPIED = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class QueueSlot:
    y: float
    done: int
    total: int


class ProductionReader(BaseGameTask):
    def _words(self, frame, region):
        h, w = frame.shape[:2]
        return [(b.name, b.center()[0] / w, b.center()[1] / h) for b in self.ocr(*region, frame=frame, threshold=0.55)]

    def _text(self, frame, region):
        words = sorted(self._words(frame, region), key=lambda word: word[1])
        return clean("".join(word for word, _, _ in words))

    def _matches(self, key, text):
        for matcher in self.lang.home_order.matchers_for_all_locales(key):
            if isinstance(matcher, str):
                if clean(matcher).casefold() == clean(text).casefold():
                    return True
            elif matcher.search(text):
                return True
        return False

    def _wait_view(self, check, label, timeout=5):
        reason = None
        for frame in self.loop(timeout, raise_if_time_out=False):
            if frame is None:
                continue
            try:
                if check(frame):
                    return frame
            except HomeReadError as exc:
                reason = exc
            self.sleep(0.10)
        raise HomeReadError(f"Timed out waiting for {label}") from reason

    def _quantity(self, frame):
        return production_quantity(frame, self._text)

    @staticmethod
    def _slot_occupied(frame, index):
        # Require both product artwork and the action button.
        y = QUEUE_SLOT_CENTERS[index]
        shift = QUEUE_SLOT_SHIFTS[index]
        action = crop(frame, 0.2175 + shift, y - 0.032, 0.2375 + shift, y + 0.005)
        if not has_queue_action(action):
            return False
        icon = crop(frame, 0.119 + shift, y - 0.007, 0.144 + shift, y + 0.037)
        return bool((icon.max(axis=2) > 115).mean() > 0.05)

    def _queue_rows(self, frame, indices=QUEUE_INDICES, *, read_counts=True):
        """Preserve every requested index, even if another row is clearly idle."""
        rows: dict[int, QueueSlot | SlotState] = {}
        fields = []
        images = []
        for index in indices:
            rows[index] = SlotState.UNKNOWN
            y = QUEUE_SLOT_CENTERS[index]
            shift = QUEUE_SLOT_SHIFTS[index]
            left, right = 0.154 + shift, 0.222 + shift
            pair = slot_digits(frame, index) if read_counts else None
            if pair is None:
                if self._slot_occupied(frame, index):
                    rows[index] = SlotState.OCCUPIED
                    continue
                images.append(crop(frame, left, y - 0.008, right, y + 0.031))
            else:
                images.extend(image for image, _ in pair)
            fields.append((index, pair))

        if not images:
            return rows
        results = recognize_crops(self.executor.ocr_lib(), images)
        if results is None:
            raise HomeReadError("Could not read the building queue")
        readings = iter(results)
        for index, pair in fields:
            if pair is None:
                label, confidence = next(readings)
                if confidence >= 0.55 and self._matches("queue_idle", label):
                    rows[index] = SlotState.IDLE
                continue
            counts = decode_digit_pair(pair, (next(readings), next(readings)))
            if counts is not None and counts[0] <= counts[1]:
                rows[index] = QueueSlot(QUEUE_SLOT_CENTERS[index], *counts)
            elif self._slot_occupied(frame, index):
                rows[index] = SlotState.OCCUPIED
        return rows

    def _collection_point(self, slot):
        return 0.132, slot.y + 0.012
