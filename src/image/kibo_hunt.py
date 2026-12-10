"""野外闪光标记与锁定星标。识别坐标以 960×540 为基准。"""

from functools import cache
from pathlib import Path

import cv2
import numpy as np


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


# Both HUD sizes use the right ear as the patrol projection anchor.
_MODEL = Path(__file__).resolve().parents[2] / "assets" / "models" / "cnn" / "shiny.onnx"
_STRIDE = 4
# Conservative raw logits calibrated on validation for clearly visible badges.
# Every candidate peak must pass multi-scale, multi-phase verification (no direct bypass).
_MAP_CANDIDATE = 1.00
_MAP_MEDIAN = 1.80
_FIELD_CANDIDATE = 1.20
_FIELD_MEDIAN = 2.00


@cache
def _badge_model():
    from openvino import Core

    return Core().compile_model(
        str(_MODEL),
        "CPU",
        {"PERFORMANCE_HINT": "LATENCY", "INFERENCE_NUM_THREADS": 3, "INFERENCE_PRECISION_HINT": "f32"},
    )


def _heatmap(image):
    blob = cv2.dnn.blobFromImage(image, scalefactor=1 / 127.5, mean=(127.5,) * 3)
    # Each caller owns its inference request and shares the compiled graph.
    return _badge_model().infer_new_request(blob)[0][0, 0]


def _verification_score(image, x, y):
    # The stride-four grid can give a single high response to an edge. Recheck
    # nearby sampling phases and sizes in one tiled pass through the same CNN.
    tiles = []
    for scale in (0.88, 1.0, 1.14):
        row = []
        for dx, dy in ((0, 0), (2, 1), (1, 3)):
            transform = np.array([[scale, 0, 32 + dx - x * scale], [0, scale, 32 + dy - y * scale]], dtype=np.float32)
            row.append(cv2.warpAffine(image, transform, (64, 64), borderMode=cv2.BORDER_REPLICATE))
        tiles.append(np.hstack(row))
    logits = _heatmap(np.vstack(tiles))
    # Each 64 px tile produces a 16 x 16 grid. Center cells 7..9 (px 28..36) keep
    # the full 55 x 55 px receptive field (radius 27 px) inside their own tile.
    peaks = logits.reshape(3, 16, 3, 16)[:, 7:10, :, 7:10].max(axis=(1, 3))
    return float(np.median(peaks))


def _badge_peaks(image, *, minimap):
    logits = _heatmap(image)
    threshold = _MAP_CANDIDATE if minimap else _FIELD_CANDIDATE
    median = _MAP_MEDIAN if minimap else _FIELD_MEDIAN
    maxima = cv2.dilate(logits, np.ones((3, 3), np.uint8))
    rows, cols = np.nonzero((logits >= threshold) & (logits == maxima))
    accepted = []
    for i in np.argsort(-logits[rows, cols]):
        x, y = int(cols[i]), int(rows[i])
        if _verification_score(image, x * _STRIDE, y * _STRIDE) < median:
            continue
        # Refine the four-pixel grid before projecting a map marker to world coordinates.
        left, top = max(x - 1, 0), max(y - 1, 0)
        weights = np.exp(logits[top : y + 2, left : x + 2] - logits[y, x])
        mass = cv2.moments(weights)
        px = _STRIDE * (left + mass["m10"] / mass["m00"])
        py = _STRIDE * (top + mass["m01"] / mass["m00"])
        # A bright halo can produce a second peak on the other side of the same badge.
        if all((px - u) ** 2 + (py - v) ** 2 > 12**2 for u, v in accepted):
            accepted.append((px, py))
            yield px, py


def _on_minimap(x, y):
    # The right ear sits slightly above and to the right of the badge center.
    # Allow the rim, but exclude nearby HUD buttons outside the circular map.
    return (x - 2.6 - 72.5) ** 2 + (y + 1.3 - 61.5) ** 2 <= 47**2


def special_kibo_markers(frame):
    """Yield shiny right ears, minimap first, in 960 x 540 coordinates."""
    if frame is None or not frame.size:
        return
    height, width = frame.shape[:2]
    # Read the minimap before downsampling the field to preserve small ear edges.
    corner = frame[: max(1, round(height * 116 / 540)), : max(1, round(width * 128 / 960)), :3]
    minimap = cv2.resize(corner, (256, 232), interpolation=cv2.INTER_LINEAR)
    for x, y in _badge_peaks(minimap, minimap=True):
        if _on_minimap(x / 2, y / 2):
            yield round(x / 2), round(y / 2)
    for x, y in _badge_peaks(hunt_view(frame), minimap=False):
        if not _on_minimap(x, y):
            yield round(x), round(y)


def confirmed_markers(frame, map_hud=None, map_text=None):
    """Accept the callbacks used by older route meta.py files without invoking OCR."""
    yield from special_kibo_markers(frame)
