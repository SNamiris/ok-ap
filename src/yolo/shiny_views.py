"""Shared pixel geometry for shiny badge training, validation and game inference."""

from __future__ import annotations

from dataclasses import dataclass

import cv2
import numpy as np

MAP_SIZE = 256
FIELD_SIZE = 960
PAD_COLOR = 114
RECT_STRIDE = 32


@dataclass(frozen=True)
class ShinyLayout:
    width: int
    height: int

    @property
    def minimap_rect(self) -> tuple[int, int, int, int]:
        # The HUD is anchored at the top left. The map centre at 1080p is (145, 123).
        scale = min(self.width / 1920, self.height / 1080)
        side = max(1, round(MAP_SIZE * scale))
        left = round((145 - MAP_SIZE / 2) * scale)
        return left, 0, left + side, side

    @property
    def field_size(self) -> tuple[int, int]:
        scale = FIELD_SIZE / max(self.width, self.height)
        return max(1, round(self.width * scale)), max(1, round(self.height * scale))

    def minimap_view(self, frame: np.ndarray) -> np.ndarray:
        x1, y1, x2, y2 = self.minimap_rect
        crop = frame[y1:y2, x1:x2]
        if crop.shape[:2] != (MAP_SIZE, MAP_SIZE):
            crop = cv2.resize(crop, (MAP_SIZE, MAP_SIZE), interpolation=cv2.INTER_LINEAR)
        return crop if crop.shape[2] == 3 else cv2.cvtColor(crop, cv2.COLOR_BGRA2BGR)

    def field_view(self, frame: np.ndarray) -> np.ndarray:
        w, h = self.field_size
        if (w, h) == (self.width, self.height):
            field = frame.copy() if frame.shape[2] == 3 else cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
        else:
            method = cv2.INTER_AREA if self.width > w or self.height > h else cv2.INTER_LINEAR
            field = cv2.resize(frame, (w, h), interpolation=method)
            if field.shape[2] == 4:
                field = cv2.cvtColor(field, cv2.COLOR_BGRA2BGR)
        x1, y1, x2, y2 = self.minimap_rect
        field[
            round(y1 * h / self.height) : round(y2 * h / self.height),
            round(x1 * w / self.width) : round(x2 * w / self.width),
        ] = PAD_COLOR
        return field

    def to_reference(self, minimap: bool) -> tuple[float, float, float, float]:
        """Return x/y gains and offsets from the unpadded view to 960 × 540."""
        if minimap:
            x1, y1, x2, y2 = self.minimap_rect
            sx, sy = 960 / self.width, 540 / self.height
            return (x2 - x1) * sx / MAP_SIZE, (y2 - y1) * sy / MAP_SIZE, x1 * sx, y1 * sy
        w, h = self.field_size
        return 960 / w, 540 / h, 0.0, 0.0


def rect_size(width: int, height: int) -> tuple[int, int]:
    """Ultralytics rect=True, batch 1, minimum padding to the deployment stride."""
    return width + (-width % RECT_STRIDE), height + (-height % RECT_STRIDE)
