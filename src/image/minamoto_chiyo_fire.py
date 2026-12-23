"""源千代业火（夜火）弧形槽位识别。坐标基于 1920×1080 客户区逻辑坐标。

实机画面中，源千代右侧下方弧形排列 6 个槽位（自上而下依次充能）：
- 充能槽位（有业火）：暗靛紫近黑凹面四角菱形，外围带亮白薰衣草描边与向左拖尾。
- 空槽位（无业火）：中心高亮粉白小十字星，外围带品红光晕，无暗芯。
"""

from __future__ import annotations

import cv2
import numpy as np

from src.image.combat_hud import hud_crop
from src.image.team_portraits import valid_frame

_ROI_LEFT = 1000
_ROI_TOP = 640
_ROI_RIGHT = 1340
_ROI_BOTTOM = 980
# 6 个槽位相对第 0 槽（最上方）的 1080p 逻辑偏移量。
_SLOT_OFFSETS: tuple[tuple[int, int], ...] = (
    (0, 0),
    (-1, 24),
    (-7, 47),
    (-14, 69),
    (-25, 91),
    (-36, 111),
)
FIRE_SLOT_COUNT = len(_SLOT_OFFSETS)
_MATCH_RADIUS_SQ = 25.0
_PATCH_RADIUS = 13
_CARDINAL_DIRS: tuple[tuple[int, int], ...] = ((0, -1), (0, 1), (1, 0), (-1, 0))

_DARK_BGR_LOWER = np.array((35, 0, 15), dtype=np.uint8)
_DARK_BGR_UPPER = np.array((255, 65, 255), dtype=np.uint8)
_DARK_HSV_LOWER = np.array((115, 140, 0), dtype=np.uint8)
_DARK_HSV_UPPER = np.array((165, 255, 255), dtype=np.uint8)
_STAR_BGR_LOWER = np.array((220, 145, 210), dtype=np.uint8)
_STAR_BGR_UPPER = np.array((255, 255, 255), dtype=np.uint8)


def _build_ring_mask(r_min: int, r_max: int) -> np.ndarray:
    yy, xx = np.ogrid[-r_max : r_max + 1, -r_max : r_max + 1]
    dist_sq = xx * xx + yy * yy
    return (dist_sq >= r_min * r_min) & (dist_sq <= r_max * r_max)


_EMPTY_RING = _build_ring_mask(3, 8)
_EMPTY_OUTER_RING = _build_ring_mask(10, 13)
_FILLED_RIM_RING = _build_ring_mask(5, 13)


def _find_filled_candidates(region: np.ndarray, hsv: np.ndarray) -> list[tuple[int, int]]:
    # 先用 OpenCV C++ 区间过滤粗筛，再仅对连通域局部小块做精确差值与描边核对。
    dark_bgr = cv2.inRange(region, _DARK_BGR_LOWER, _DARK_BGR_UPPER)
    dark_hsv = cv2.inRange(hsv, _DARK_HSV_LOWER, _DARK_HSV_UPPER)
    dark_mask = cv2.bitwise_and(dark_bgr, dark_hsv)
    count, _, stats, centroids = cv2.connectedComponentsWithStats(dark_mask)
    if count <= 1:
        return []

    height, width = region.shape[:2]
    candidates: list[tuple[int, int]] = []
    for index in range(1, count):
        _, _, comp_w, comp_h, area = stats[index]
        if not (18 <= area <= 260 and 4 <= comp_w <= 34 and 4 <= comp_h <= 28):
            continue
        cx = round(float(centroids[index, 0]))
        cy = round(float(centroids[index, 1]))
        if not (_PATCH_RADIUS <= cx < width - _PATCH_RADIUS and _PATCH_RADIUS <= cy < height - _PATCH_RADIUS):
            continue

        center = region[cy, cx]
        cb, cg, cr = int(center[0]), int(center[1]), int(center[2])
        if cb - cg < 35 or cr - cg < 15:
            continue

        patch = region[cy - _PATCH_RADIUS : cy + _PATCH_RADIUS + 1, cx - _PATCH_RADIUS : cx + _PATCH_RADIUS + 1]
        rim = patch[_FILLED_RIM_RING]
        if float(((rim[:, 0] >= 175) & (rim[:, 2] >= 165) & (rim[:, 1] >= 105)).mean()) < 0.25:
            continue

        dirs_ok = 0
        for dx, dy in _CARDINAL_DIRS:
            peak = max(
                int(min(patch[_PATCH_RADIUS + dy * step, _PATCH_RADIUS + dx * step]))
                for step in range(5, _PATCH_RADIUS + 1)
            )
            if peak >= 110:
                dirs_ok += 1
        if dirs_ok >= 3:
            candidates.append((cx, cy))
    return candidates


def _find_empty_candidates(region: np.ndarray) -> list[tuple[int, int]]:
    star_mask = cv2.inRange(region, _STAR_BGR_LOWER, _STAR_BGR_UPPER)
    count, _, stats, centroids = cv2.connectedComponentsWithStats(star_mask)
    if count <= 1:
        return []

    height, width = region.shape[:2]
    candidates: list[tuple[int, int]] = []
    for index in range(1, count):
        _, _, comp_w, comp_h, area = stats[index]
        if not (6 <= area <= 110 and 2 <= comp_w <= 20 and 2 <= comp_h <= 20):
            continue
        cx = round(float(centroids[index, 0]))
        cy = round(float(centroids[index, 1]))
        if not (_PATCH_RADIUS <= cx < width - _PATCH_RADIUS and _PATCH_RADIUS <= cy < height - _PATCH_RADIUS):
            continue

        patch = region[cy - _PATCH_RADIUS : cy + _PATCH_RADIUS + 1, cx - _PATCH_RADIUS : cx + _PATCH_RADIUS + 1].astype(
            np.int16
        )
        c_slice = slice(_PATCH_RADIUS - 2, _PATCH_RADIUS + 3)
        center = patch[c_slice, c_slice]
        if int(center.max()) < 225:
            continue
        c_min = center.min(axis=2)
        # 空槽中心必须是连续的粉白亮星，不能含暗芯，也不能是中性灰白文字。
        if int(c_min.min()) < 60 or int(c_min.max()) < 190:
            continue
        if float((center[:, :, 0] - center[:, :, 1]).mean()) < 18.0:
            continue
        if float((center[:, :, 2] - center[:, :, 1]).mean()) < 15.0:
            continue

        r_slice = slice(_PATCH_RADIUS - 8, _PATCH_RADIUS + 9)
        ring = patch[r_slice, r_slice][_EMPTY_RING]
        rb, rg, rr = ring[:, 0], ring[:, 1], ring[:, 2]
        if float(((rb - rg >= 22) & (rr - rg >= 18) & (rb >= 100) & (rr >= 90)).mean()) < 0.60:
            continue

        outer_luma = float(patch[_EMPTY_OUTER_RING].min(axis=1).mean())
        if float(c_min.mean()) - outer_luma < 55.0:
            continue
        candidates.append((cx, cy))
    return candidates


def _match_slot_arc(
    filled: list[tuple[int, int]],
    empty: list[tuple[int, int]],
) -> int | None:
    if len(filled) + len(empty) < FIRE_SLOT_COUNT:
        return None

    all_slots: list[tuple[int, int, bool]] = [(x, y, True) for x, y in filled] + [(x, y, False) for x, y in empty]
    valid_counts: set[int] = set()
    best_match: tuple[float, int] | None = None

    for sx, sy, _ in all_slots:
        for ox, oy in _SLOT_OFFSETS:
            anchor_x = sx - ox
            anchor_y = sy - oy
            states: list[bool] = []
            total_err = 0.0
            ambiguous = False

            for jx, jy in _SLOT_OFFSETS:
                tx = anchor_x + jx
                ty = anchor_y + jy
                near_filled_sq: float | None = None
                near_empty_sq: float | None = None
                for px, py, is_filled in all_slots:
                    dx = px - tx
                    dy = py - ty
                    dist_sq = float(dx * dx + dy * dy)
                    if dist_sq > _MATCH_RADIUS_SQ:
                        continue
                    if is_filled:
                        if near_filled_sq is None or dist_sq < near_filled_sq:
                            near_filled_sq = dist_sq
                    elif near_empty_sq is None or dist_sq < near_empty_sq:
                        near_empty_sq = dist_sq

                if near_filled_sq is not None and near_empty_sq is not None:
                    # 同一槽位附近同时命中充能与空槽候选，视为模糊帧。
                    ambiguous = True
                    break
                if near_filled_sq is not None:
                    total_err += near_filled_sq
                    states.append(True)
                elif near_empty_sq is not None:
                    total_err += near_empty_sq
                    states.append(False)
                else:
                    break

            if ambiguous or len(states) != FIRE_SLOT_COUNT:
                continue

            filled_count = sum(states)
            # 正常状态下充能槽位必须是从最上方开始的连续前缀。
            if not (all(states[:filled_count]) and not any(states[filled_count:])):
                continue

            valid_counts.add(filled_count)
            if len(valid_counts) > 1:
                return None
            if best_match is None or total_err < best_match[0]:
                best_match = (total_err, filled_count)

    return None if best_match is None else int(best_match[1])


def read_minamoto_chiyo_fire(frame: np.ndarray) -> int | None:
    """读取源千代当前业火层数（0～6），无法可靠识别时返回 None。"""
    if not valid_frame(frame) or frame.size == 0:
        return None

    if frame.shape[:2] == (1080, 1920) and frame.shape[2] == 4:
        # 1080p BGRA 直接用 OpenCV 转为连续 BGR，避免 hud_crop 切片视图导致多次非连续扫描。
        region = cv2.cvtColor(frame[_ROI_TOP:_ROI_BOTTOM, _ROI_LEFT:_ROI_RIGHT], cv2.COLOR_BGRA2BGR)
    else:
        region = hud_crop(frame, _ROI_LEFT, _ROI_TOP, _ROI_RIGHT, _ROI_BOTTOM)
    if region.shape != (_ROI_BOTTOM - _ROI_TOP, _ROI_RIGHT - _ROI_LEFT, 3):
        return None

    hsv = cv2.cvtColor(region, cv2.COLOR_BGR2HSV)
    filled = _find_filled_candidates(region, hsv)
    empty = _find_empty_candidates(region)
    return _match_slot_arc(filled, empty)
