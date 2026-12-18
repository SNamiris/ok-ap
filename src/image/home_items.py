"""Item icons and screen coordinates shared by home book, backpack and board."""

from functools import lru_cache

import cv2
import numpy as np

from src.data.home_buildings import ITEM_DIR


def reference_frame(frame):
    if frame.shape[:2] == (1080, 1920):
        return frame[:, :, :3]
    return cv2.resize(frame[:, :, :3], (1920, 1080), interpolation=cv2.INTER_AREA)


def crop(frame, left, top, right, bottom):
    h, w = frame.shape[:2]
    return frame[round(top * h) : round(bottom * h), round(left * w) : round(right * w)]


@lru_cache(maxsize=128)
def item_texture(path):
    image = cv2.imdecode(np.fromfile(path, np.uint8), cv2.IMREAD_UNCHANGED)
    if image is None or image.ndim != 3 or image.shape[2] != 4:
        raise ValueError(f"Invalid recipe texture: {path}")
    return image


@lru_cache(maxsize=384)
def item_template(path, side, *, gray=False, ignore_center=False):
    icon = cv2.resize(item_texture(path), (side, side), interpolation=cv2.INTER_AREA)
    mask = (icon[:, :, 3] > 230).astype(np.uint8)
    if ignore_center:
        # A padlock obscures the center of locked resonance cards.
        cv2.circle(mask, (side // 2, side // 2), round(side * 0.21), 0, -1)
    if not mask.any():
        raise ValueError(f"Empty opaque region in recipe texture: {path}")
    return (cv2.cvtColor(icon, cv2.COLOR_BGRA2GRAY) if gray else icon[:, :, :3].copy()), mask


def color_error(area, texture, mask, x, y):
    side = len(texture)
    region = area[y : y + side, x : x + side, :3]
    return cv2.norm(region, texture, cv2.NORM_L1, mask) / (3 * 255 * cv2.countNonZero(mask))


def detail_area(frame, placement):
    x, y, size = placement
    height, width = frame.shape[:2]
    cx, cy = round(x * width / 1920), round(y * height / 1080)
    radius = round((size // 2 + 8) * height / 1080)
    region = frame[cy - radius : cy + radius, cx - radius : cx + radius, :3]
    side = size // 2 + 8
    return cv2.resize(region, (side, side), interpolation=cv2.INTER_AREA)


def item_score(area, path):
    texture, mask = item_template(path, area.shape[0] - 8)
    scores = cv2.matchTemplate(area, texture, cv2.TM_CCOEFF_NORMED, mask=mask)
    # Masked normalization can produce NaN or infinity in flat areas.
    scores[~np.isfinite(scores) | (scores > 1.001)] = 0
    _, score, _, (x, y) = cv2.minMaxLoc(scores)
    return score - color_error(area, texture, mask, x, y)


def matches_collection_preview(frame, icon: str) -> bool:
    """The first item in the collection preview is fixed, unlike the harvest bubble."""
    return item_score(detail_area(frame, (350, 595, 80)), ITEM_DIR / icon) >= 0.70
