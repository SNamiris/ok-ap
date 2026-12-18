"""野外闪光标记与锁定星标。识别坐标以 960×540 为基准。"""

import math
import time
import weakref
from collections.abc import Iterable, Iterator
from itertools import product

import cv2
import numpy as np
from ok import Logger

from src.image.frame_processes import uid_rect
from src.image.shiny_detector import FIELD_CONFIDENCE, MINIMAP_CONFIDENCE, ShinyBadge, shiny_detector

logger = Logger.get_logger(__name__)


def hunt_view(frame):
    return cv2.resize(frame[:, :, :3], (960, 540), interpolation=cv2.INTER_AREA)


def _in_range(image: np.ndarray, lower: tuple[int, int, int], upper: tuple[int, int, int]) -> np.ndarray:
    return cv2.inRange(image, np.array(lower, dtype=np.uint8), np.array(upper, dtype=np.uint8))


_LOCK_Y, _LOCK_X = np.ogrid[-11:12, -11:12]
_LOCK_RADIUS2 = _LOCK_X**2 + _LOCK_Y**2
_LOCK_HALO = (_LOCK_RADIUS2 >= 9) & (_LOCK_RADIUS2 <= 49)
_LOCK_OUTSIDE = _LOCK_RADIUS2 >= 100


def _has_star_rays(green):
    # 锁定星标的四条白色尖角比两侧红晕亮。允许一角被特效遮住，
    # 同时排除小玉花瓣、衣饰上的圆形高光。中心取三列以容忍取整偏移。
    rays = 0
    for turns in range(4):
        tip = np.rot90(green, turns)[6:9]
        center = tip[:, 10:13].max(axis=1)
        sides = np.maximum(tip[:, 8:10].mean(axis=1), tip[:, 13:15].mean(axis=1))
        if np.mean(center - sides) > 20:
            rays += 1
    return rays >= 3


def has_kibo_target_lock(frame):
    """The white lock-on star has a red glow even on a neutral Kibo with no health bar."""
    if frame is None:
        return False
    view = hunt_view(frame)
    field = view[:465, 108:850]
    white = _in_range(field, (189, 205, 245), (255, 255, 255))
    # Flying targets can reach the top edge. Exclude the flanking HUD icons there.
    white[:48, : 215 - 108] = 0
    white[:48, 605 - 108 :] = 0
    _, _, stats, centers = cv2.connectedComponentsWithStats(white)
    for (_, _, w, h, area), (cx, cy) in zip(stats[1:], centers[1:], strict=True):
        if not (3 <= w <= 10 and 3 <= h <= 10 and 7 <= area <= 42):
            continue
        x, y = round(cx) + 108, round(cy)
        patch = view[max(y - 11, 0) : y + 12, x - 11 : x + 12]
        if y < 11:
            patch = cv2.copyMakeBorder(patch, 11 - y, 0, 0, 0, cv2.BORDER_REPLICATE)
        b, g, r = patch.astype(np.int16).transpose(2, 0, 1)
        # A blue-purple body can tint the halo while its red light still peaks at the star.
        red = r - np.maximum((b + g) // 2, g)
        halo = red[_LOCK_HALO]
        if np.mean(halo > 22) < 0.70 or np.median((g - b)[_LOCK_HALO]) > 26:
            continue
        if np.median(halo) - np.median(red[_LOCK_OUTSIDE]) > 24 and _has_star_rays(g):
            return True
    return False


type _PixelBox = tuple[int, int, int, int]
_OUTER, _INNER, _MASKED = 1, 2, 3


def _stroke_spans(lines: np.ndarray, *, axis: int) -> Iterator[slice]:
    """Keep one unchanged row or column on each side of a run of strokes."""
    edges = np.flatnonzero(np.diff(lines.any(axis=axis), prepend=False, append=False))
    for start, end in edges.reshape(-1, 2):
        yield slice(max(0, start - 1), end + 1)


def _transform_strokes(pixels: np.ndarray, lines: np.ndarray, *, restore: bool) -> None:
    stroke = (lines == _OUTER) | (lines == _INNER)
    if not stroke.any() or lines.all():
        return  # No stroke or no usable reference pixel.
    # OpenCV labels each untouched pixel in scan order starting at 1. The nearest
    # such pixel is the same on both passes, even where several borders intersect.
    _, labels = cv2.distanceTransformWithLabels(lines, cv2.DIST_L2, 5, labelType=cv2.DIST_LABEL_PIXEL)
    reference = pixels[lines == 0][labels[stroke] - 1]
    inner = (lines[stroke] == _INNER)[:, None]
    values = pixels[stroke].astype(np.int16)

    # Zigzag maps signed byte differences 0, -1, +1, ... to 0, 1, 2, ...
    # Small differences give a dark outer line and a bright inverted inner line.
    if restore:
        code = np.where(inner, 255 - values, values)
        delta = np.where(code % 2 == 0, code // 2, -1 - code // 2)
        pixels[stroke] = (reference + delta) % 256
    else:
        delta = (values - reference + 128) % 256 - 128
        code = np.where(delta >= 0, 2 * delta, -2 * delta - 1)
        pixels[stroke] = np.where(inner, 255 - code, code)


def _shiny_borders(frame: np.ndarray, badges: Iterable[ShinyBadge | _PixelBox], *, restore: bool) -> np.ndarray:
    image = frame[:, :, :3].copy()
    height, width = image.shape[:2]
    boxes = [
        (
            round(b.x * width / 960),
            round(b.y * height / 540),
            round((b.x + b.width) * width / 960),
            round((b.y + b.height) * height / 540),
        )
        if isinstance(b, ShinyBadge)
        else b
        for b in badges
    ]
    if not boxes:
        return image
    if not restore:
        logger.info(f"Shiny badge borders {width}x{height} {boxes}")

    # Paint outer lines first so the light inner line wins at intersections.
    thickness = max(1, round(height / 540))
    lines = np.zeros((height, width), np.uint8)
    for offset in reversed(range(2 * thickness)):
        line = _INNER if offset < thickness else _OUTER
        for left, top, right, bottom in boxes:
            cv2.rectangle(lines, (left - offset, top - offset), (right + offset, bottom + offset), line)

    # Screenshots redact the UID after drawing. Never mark or predict from those pixels.
    x, y, w, h = uid_rect(width, height)
    lines[y : y + h, x : x + w] = _MASKED

    # Avoid a full-frame distance transform when map and field hits are far apart.
    for rows in _stroke_spans(lines, axis=1):
        for cols in _stroke_spans(lines[rows], axis=0):
            _transform_strokes(image[rows, cols], lines[rows, cols], restore=restore)
    return image


def draw_shiny_badges(frame: np.ndarray, badges: Iterable[ShinyBadge]) -> np.ndarray:
    """Draw reversible light and dark borders on a BGR copy of the detection frame."""
    return _shiny_borders(frame, badges, restore=False)


def restore_shiny_badges(frame: np.ndarray, badges: Iterable[ShinyBadge | _PixelBox]) -> np.ndarray:
    """Restore a lossless screenshot with the original badges or logged pixel (left, top, right, bottom) boxes."""
    return _shiny_borders(frame, badges, restore=True)


def special_kibo_badges(
    frame: np.ndarray | None,
    *,
    minimap_confidence: float = MINIMAP_CONFIDENCE,
    field_confidence: float = FIELD_CONFIDENCE,
) -> Iterator[ShinyBadge]:
    """Yield the detected badge boxes, minimap first."""
    yield from shiny_detector().badges(frame, minimap_confidence, field_confidence)


class ShinyConfirmation:
    """Confirm each view independently using the current and two preceding distinct scans."""

    max_age = 0.65
    max_distance = 48  # Right-ear coordinates in the 960 x 540 reference space.
    minimap_max_distance = 16  # A map pin is about 13 px wide. The map radius is only 47 px.
    ear_tolerance = 6  # Same localisation tolerance as the labelled replays.

    def __init__(self, *, consecutive=False):
        self._consecutive = consecutive
        self._fingerprint = None
        self._last_frame = None
        self._last_time = None
        self._last_stream_frame = (None, None)
        self._previous: list[tuple[ShinyBadge, float]] = []

    @property
    def pending(self):
        return bool(self._previous)

    def scan(self, frame, method) -> tuple[ShinyBadge, ...]:
        # WGC can return the same capture in two different arrays.
        stamp = getattr(method, "frame_timestamp", None)
        stamped = isinstance(stamp, (int, float)) and math.isfinite(stamp)
        now = stamp if stamped else time.perf_counter()
        stream_frame = getattr(method, "stream_frame_id", None)
        if not isinstance(stream_frame, tuple) or len(stream_frame) != 2:
            stream_frame = (None, None)
        if self._consecutive and stream_frame[0] is None:
            stream_frame = (id(method), stream_frame[1])
        badges = tuple(special_kibo_badges(frame))
        # Some capture backends have no frame ID or timestamp. Re-reading one
        # image cannot supply the second sighting before a route attacks.
        if self._consecutive and badges and not stamped and stream_frame[1] is None:
            fingerprint = hash(frame[::4, ::4, :3].tobytes())
            if self._fingerprint == fingerprint and stream_frame[0] == self._last_stream_frame[0]:
                return ()
            self._fingerprint = fingerprint
        else:
            self._fingerprint = None
        return self.update(frame, badges, now, stream_frame=stream_frame)

    def update(
        self, frame, badges: Iterable[ShinyBadge], now: float, *, stream_frame=(None, None)
    ) -> tuple[ShinyBadge, ...]:
        badges = tuple(badges)
        source, stamp = stream_frame
        if source != self._last_stream_frame[0]:
            # A new video track has no temporal continuity with the previous one.
            self._previous.clear()
        elif (
            self._last_time == now
            or (self._last_frame is not None and self._last_frame() is frame)
            or (stamp is not None and stream_frame == self._last_stream_frame)
        ):
            return ()
        self._last_stream_frame = stream_frame
        self._last_frame = weakref.ref(frame)

        # Never match a field sighting to a minimap pin or an expired observation.
        current = [b.right_ear() for b in badges]
        pairs = sorted(
            (distance, i, j)
            for i, ear in enumerate(current)
            for j, (old, seen) in enumerate(self._previous)
            if badges[i].minimap == old.minimap
            and 0 < now - seen <= self.max_age
            and (distance := math.dist(ear, old.right_ear()))
            <= (self.minimap_max_distance if old.minimap else self.max_distance)
        )
        matched, used = set(), set()
        moving = []
        for distance, i, j in pairs:
            if i not in matched and j not in used:
                matched.add(i)
                used.add(j)
                if distance > self.ear_tolerance and self._previous[j][1] == self._last_time:
                    moving.append((i, j))

        if moving and len(matched) < min(len(current), len(self._previous)):
            self._recover_moving_pairs(current, pairs, moving, matched, used)

        # Carry an unmatched box for at most one missed scan.
        missed = (
            []
            if self._consecutive
            else [item for j, item in enumerate(self._previous) if j not in used and item[1] == self._last_time]
        )
        self._previous = [(badge, now) for badge in badges] + missed
        self._last_time = now
        return tuple(b for i, b in enumerate(badges) if i in matched)

    def _recover_moving_pairs(self, current, pairs, moving, matched, used):
        # A pan can put the new left badge closest to the old right badge. Only
        # exchange that match if both neighbours moved together in the same scan.
        # Never displace a stationary match or combine two different capture times.
        for i, j in moving:
            neighbours = [k for _, k, old in pairs if old == j and k not in matched]
            spares = [
                k for _, new, k in pairs if new == i and k not in used and self._previous[k][1] == self._last_time
            ]
            x, y = self._previous[j][0].right_ear()
            for other, spare in product(neighbours, spares):
                sx, sy = self._previous[spare][0].right_ear()
                dx, dy = current[other][0] - x, current[other][1] - y
                if math.dist(current[i], (sx + dx, sy + dy)) <= self.ear_tolerance:
                    matched.add(other)
                    used.add(spare)
                    break


def special_kibo_markers(frame):
    """Yield shiny right ears, minimap first, in 960 × 540 coordinates."""
    for badge in special_kibo_badges(frame):
        yield badge.right_ear()


def confirmed_markers(frame, map_hud=None, map_text=None):
    """Accept the callbacks used by older route meta.py files without invoking OCR."""
    yield from special_kibo_markers(frame)
