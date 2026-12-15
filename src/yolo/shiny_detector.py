"""Single-pass minimap and field badge detection in the game's reference coordinates."""

from collections.abc import Iterator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from threading import Lock

import cv2
import numpy as np
from ok import Box

from src.yolo.models import SHINY_MODEL_KEY, YOLO_MODELS
from src.yolo.openvino_detector import OpenVinoYolo8Detect
from src.yolo.shiny_views import MAP_SIZE, PAD_COLOR, ShinyLayout, rect_size

# Scores are from the corresponding YOLO26n head, before spatial verification.
MINIMAP_CONFIDENCE = 0.20
FIELD_CONFIDENCE = 0.15

_SEARCH_RADIUS = 18
_ALIGNMENT = 4
_MINIMAP_MAX_COST = 45**2
_FIELD_MAX_COST = 40**2
_PAIR_COST = 38**2
_LOCAL_WINDOW = np.ones((2 * _ALIGNMENT + 1, 2 * _ALIGNMENT + 1), np.uint8)


def _appearance(bgr):
    """Keep differences between channels while reducing sensitivity to scene brightness."""
    values = bgr.astype(np.float32)
    return values - 0.6 * values.mean(axis=2, keepdims=True)


@lru_cache(maxsize=2)
def _profile(minimap):
    path = Path(__file__).resolve().parents[2] / "assets/data/shiny_profiles.npz"
    with np.load(path, allow_pickle=False) as profiles:
        return _appearance(profiles["minimap" if minimap else "field"])


def _local_centres(image, box, profile, min_gap, max_cost):
    """Match a native-scale core near a proposal. A lone offset match cannot create a detection."""
    left, top, right, bottom, _ = box
    cx, cy = round((left + right) / 2), round((top + bottom) / 2)
    height, width = profile.shape[:2]
    r = _SEARCH_RADIUS
    # YOLO coordinates refer to pixel boundaries. OpenCV samples pixel centres.
    patch = cv2.getRectSubPix(image, (width + 2 * r, height + 2 * r), (cx - 0.5, cy - 0.5))
    cost = cv2.matchTemplate(_appearance(patch), profile, cv2.TM_SQDIFF) / (width * height)
    band = slice(r - _ALIGNMENT, r + _ALIGNMENT + 1)
    error, _, (x, y), _ = cv2.minMaxLoc(cost[band, band])
    if error > max_cost:
        return
    x, y = x - _ALIGNMENT, y - _ALIGNMENT
    yield cx + x, cy + y

    # Only resolve a merged proposal when both cores independently meet the stricter limit.
    if error > _PAIR_COST:
        return
    minima = (cost == cv2.erode(cost, _LOCAL_WINDOW)) & (cost <= _PAIR_COST)
    if not minima[r + y, r + x] or np.count_nonzero(minima) != 2:
        return
    minima[r + y, r + x] = False
    row, col = np.unravel_index(minima.argmax(), minima.shape)
    dx, dy = int(col) - r, int(row) - r
    if min_gap**2 <= (x - dx) ** 2 + (y - dy) ** 2 <= r**2:
        yield cx + dx, cy + dy


def _badge_boxes(image, boxes, minimap):
    """Merge proposals that agree on a centre, preserving neighbours with high box IoU."""
    if not boxes:
        return []
    profile = _profile(minimap)
    min_gap = 10 if minimap else 6
    max_cost = _MINIMAP_MAX_COST if minimap else _FIELD_MAX_COST
    default = MINIMAP_CONFIDENCE if minimap else FIELD_CONFIDENCE
    primary, secondary, extra = [], [], []
    for box in sorted(boxes, key=lambda b: b[4], reverse=True):
        for index, (x, y) in enumerate(_local_centres(image, box, profile, min_gap, max_cost)):
            if box[4] < default:
                # Lower thresholds can add centres, never take one from a verified split.
                extra.append((x, y, box))
            else:
                (secondary if index else primary).append((x, y, box))

    # Prefer an independent network score over a second core in a shared proposal.
    hits = []
    for x, y, box in primary + secondary + extra:
        if all((x - u) ** 2 + (y - v) ** 2 >= min_gap**2 for u, v, _ in hits):
            hits.append((x, y, box))

    # Median annotated extents in each view. Split boxes share their proposal's score.
    h, w = image.shape[:2]
    half_w, half_h = (12.5, 13.5) if minimap else (9.5, 10.5)
    single = sum(box[4] >= default for _, _, box in hits) == 1
    result = []
    for x, y, box in hits:
        if single and box[4] >= default:
            # Keep the original single-badge bounds even when replay asks for weaker proposals.
            result.append(box)
        else:
            result.append((max(0, x - half_w), max(0, y - half_h), min(w, x + half_w), min(h, y + half_h), box[4]))
    return result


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


class _BadgeNetwork(OpenVinoYolo8Detect):
    def _preprocess(self, img):
        h, w = img.shape[:2]
        dh, dw = self.input_height - h, self.input_width - w
        top, left = dh // 2, dw // 2
        if dh or dw:
            img = cv2.copyMakeBorder(img, top, dh - top, left, dw - left, cv2.BORDER_CONSTANT, value=(PAD_COLOR,) * 3)
        return cv2.dnn.blobFromImage(img, scalefactor=1 / 255, swapRB=True), (top, left)

    def boxes(self, image, threshold):
        # The owner serializes inference and release. YOLO26 returns xyxy, confidence and class.
        result = self._infer(image)
        if result is None:
            return []
        output, (top, left) = result
        rows = output[0]
        h, w = image.shape[:2]
        boxes = []
        for x1, y1, x2, y2, score, _ in rows[rows[:, 4] >= threshold].tolist():
            x1, x2 = max(0, x1 - left), min(w, x2 - left)
            y1, y2 = max(0, y1 - top), min(h, y2 - top)
            if x2 > x1 and y2 > y1:
                boxes.append((x1, y1, x2, y2, score))
        return boxes


class ShinyDetector:
    """Keep one session per view and recompile the field only when its rectangular input changes."""

    requires_full_frame = True

    def __init__(self, minimap_path, field_path, label="shiny"):
        self.paths = {True: minimap_path, False: field_path}
        self.label = label
        self._networks = {}
        self._lock = Lock()
        self._released = False

    def _scan(self, layout, image, minimap, threshold):
        size = (MAP_SIZE, MAP_SIZE) if minimap else rect_size(*layout.field_size)
        with self._lock:
            if self._released:
                return []
            network = self._networks.get(minimap)
            if network is None or (network.input_width, network.input_height) != size:
                if network is not None:
                    network.release()
                network = _BadgeNetwork(weights=str(self.paths[minimap]), input_size=size, cpu_threads=3)
                self._networks[minimap] = network
            # A stricter caller cutoff must not discard an independent score before splitting.
            default = MINIMAP_CONFIDENCE if minimap else FIELD_CONFIDENCE
            boxes = network.boxes(image, min(default, threshold))
        sx, sy, ox, oy = layout.to_reference(minimap)
        badges = []
        boxes = _badge_boxes(image, boxes, minimap)
        for x1, y1, x2, y2, score in boxes:
            if score < threshold:
                continue
            badges.append(ShinyBadge(x1 * sx + ox, y1 * sy + oy, (x2 - x1) * sx, (y2 - y1) * sy, score, minimap))
        return badges

    def badges(
        self, frame, minimap_confidence=MINIMAP_CONFIDENCE, field_confidence=FIELD_CONFIDENCE
    ) -> Iterator[ShinyBadge]:
        if frame is None or not frame.size:
            return
        layout = ShinyLayout(frame.shape[1], frame.shape[0])
        yield from self._scan(layout, layout.minimap_view(frame), True, minimap_confidence)
        yield from self._scan(layout, layout.field_view(frame), False, field_confidence)

    def detect(self, image, threshold=None, label=-1):
        """Box interface used by the generic task YOLO loader, in source-image coordinates."""
        if label not in (-1, 0):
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
        with self._lock:
            self._released = True
            for network in self._networks.values():
                network.release()
            self._networks.clear()


@lru_cache(maxsize=1)
def shiny_detector():
    spec = YOLO_MODELS[SHINY_MODEL_KEY]
    root = Path(__file__).resolve().parents[2]
    return ShinyDetector(root / spec["minimap_path"], root / spec["model_path"])
