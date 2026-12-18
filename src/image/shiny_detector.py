"""Detect complete shiny badges in native minimap and field views."""

from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache

from ok import Box

from src.image.shiny_appearance import candidates
from src.image.shiny_views import ShinyLayout

MINIMAP_CONFIDENCE = 0.08
FIELD_CONFIDENCE = 0.15


@dataclass(frozen=True)
class ShinyBadge:
    """Full badge bounds in the 960 × 540 coordinate space."""

    x: float
    y: float
    width: float
    height: float
    confidence: float
    minimap: bool

    def right_ear(self) -> tuple[int, int]:
        ear_x, ear_y = (0.64, 0.30) if self.minimap else (0.67, 0.25)
        return round(self.x + ear_x * self.width), round(self.y + ear_y * self.height)

    @property
    def on_minimap(self) -> bool:
        return self.minimap


class ShinyDetector:
    """Expose only complete detections to routes, patrols and the legacy box API."""

    requires_full_frame = True

    def __init__(self, *, label: str = "shiny"):
        self.label = label
        self._released = False

    def _centres(self, image, minimap):
        return candidates(image, minimap)

    def boxes(self, image, minimap: bool, *, preserve_overlaps=False):
        """Return full xyxy boxes and correlation scores in native view coordinates."""
        if self._released:
            return []
        peaks = (
            candidates(image, minimap, preserve_overlaps=True) if preserve_overlaps else self._centres(image, minimap)
        )
        return [(*p.bounds(minimap), min(p.similarity, 0.999)) for p in peaks]

    def _scan(self, layout, image, minimap, threshold, *, preserve_overlaps=False):
        sx, sy, ox, oy = layout.to_reference(minimap)
        boxes = self.boxes(image, minimap, preserve_overlaps=preserve_overlaps)
        return [
            ShinyBadge(x1 * sx + ox, y1 * sy + oy, (x2 - x1) * sx, (y2 - y1) * sy, score, minimap)
            for x1, y1, x2, y2, score in boxes
            if score >= threshold
        ]

    def badges(
        self,
        frame,
        minimap_confidence=MINIMAP_CONFIDENCE,
        field_confidence=FIELD_CONFIDENCE,
        *,
        preserve_overlaps=False,
    ) -> Iterator[ShinyBadge]:
        if frame is None or not frame.size:
            return
        layout = ShinyLayout(frame.shape[1], frame.shape[0])
        yield from self._scan(layout, layout.minimap_view(frame), True, minimap_confidence)
        yield from self._scan(
            layout, layout.field_view(frame), False, field_confidence, preserve_overlaps=preserve_overlaps
        )

    def detect(self, image, threshold=None, label=-1):
        """Compatibility interface for existing tasks, in source-image coordinates."""
        if label not in (-1, 0) or image is None or not image.size:
            return []
        h, w = image.shape[:2]
        badges = self.badges(image) if threshold is None else self.badges(image, threshold, threshold)
        return [
            Box(
                b.x * w / 960,
                b.y * h / 540,
                b.width * w / 960,
                b.height * h / 540,
                confidence=b.confidence,
                name=self.label,
            )
            for b in badges
        ]

    def release(self):
        self._released = True


@lru_cache(maxsize=1)
def shiny_detector() -> ShinyDetector:
    return ShinyDetector()


def patrol_badges(frame):
    """Return all complete field peaks for the patrol distance reader only."""
    return shiny_detector().badges(frame, preserve_overlaps=True)
