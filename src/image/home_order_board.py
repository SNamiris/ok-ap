"""Language-independent geometry of the four-column home order board."""

from dataclasses import dataclass

import cv2
import numpy as np

from src.data.home_orders import BACKPACK_ITEMS, ORDER_DEMANDS
from src.image.home_items import detail_area, item_score


@dataclass(frozen=True, slots=True)
class Card:
    x: int
    y: int
    tier: int
    ready: bool

    @property
    def button(self):
        return self.x / 1920, (self.y + 264) / 1080

    def quantity(self, frame):
        return frame[self.y + 162 : self.y + 193, self.x - 60 : self.x + 60]

    def identify(self, frame, total):
        # Demand disambiguates lookalike products. Never guess from a number alone.
        area = detail_area(frame, (self.x, self.y + 141, 54))
        scores = sorted(
            ((item_score(area, BACKPACK_ITEMS[i].icon), i) for i in ORDER_DEMANDS.get((self.tier, total), ())),
            reverse=True,
        )
        if scores and scores[0][0] >= 0.48 and (len(scores) == 1 or scores[0][0] - scores[1][0] >= 0.07):
            return scores[0][1]
        return None


def board_row(frame):
    """Find the one row whose badges and buttons are both fully in view."""
    cards = []
    for x in (793, 1095, 1398, 1700):
        strip = frame[155:649, x - 41 : x + 29]
        hue, saturation, value = cv2.split(cv2.cvtColor(strip, cv2.COLOR_BGR2HSV))
        for tier, low, high, minimum in ((1, 106, 116, 65), (2, 124, 134, 55), (3, 13, 22, 135)):
            mask = (hue >= low) & (hue <= high) & (saturation >= minimum) & (value > 110)
            lines = np.flatnonzero(mask.mean(axis=1) > 0.34)
            for run in np.split(lines, np.flatnonzero(np.diff(lines) > 4) + 1):
                if len(run) < 15 or run[-1] - run[0] > 32:
                    continue
                y = 155 + int(run[0] + run[-1]) // 2
                button = frame[y + 254 : y + 274, x - 89 : x - 54]
                h, s, v = cv2.split(cv2.cvtColor(button, cv2.COLOR_BGR2HSV))
                ready = ((h > 12) & (h < 37) & (s > 82) & (v > 175)).mean() > 0.55
                cards.append(Card(x, y, tier, bool(ready)))
    return cards
