"""野外闪光标记与锁定星标。识别坐标以 960×540 为基准。"""

from collections.abc import Iterable, Iterator

import cv2
import numpy as np

from src.yolo.shiny_detector import FIELD_CONFIDENCE, MINIMAP_CONFIDENCE, ShinyBadge, shiny_detector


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


def draw_shiny_badges(frame: np.ndarray, badges: Iterable[ShinyBadge]) -> np.ndarray:
    """Draw the detected boxes on a copy of the original game frame."""
    annotated = frame[:, :, :3].copy()
    height, width = annotated.shape[:2]
    sx, sy = width / 960, height / 540
    thickness = max(1, round(sy))
    for badge in badges:
        cv2.rectangle(
            annotated,
            (round(badge.x * sx), round(badge.y * sy)),
            (round((badge.x + badge.width) * sx), round((badge.y + badge.height) * sy)),
            (60, 255, 60),
            thickness,
        )
    return annotated


def special_kibo_badges(
    frame: np.ndarray | None,
    *,
    minimap_confidence: float = MINIMAP_CONFIDENCE,
    field_confidence: float = FIELD_CONFIDENCE,
) -> Iterator[ShinyBadge]:
    """Yield the detected badge boxes, minimap first."""
    yield from shiny_detector().badges(frame, minimap_confidence, field_confidence)


def special_kibo_markers(frame):
    """Yield shiny right ears, minimap first, in 960 × 540 coordinates."""
    for badge in special_kibo_badges(frame):
        yield badge.right_ear()


def confirmed_markers(frame, map_hud=None, map_text=None):
    """Accept the callbacks used by older route meta.py files without invoking OCR."""
    yield from special_kibo_markers(frame)
