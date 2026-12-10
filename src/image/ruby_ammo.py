"""红宝石身侧的弹药 HUD 随角色投影移动。"""

from __future__ import annotations

from collections.abc import Callable

import cv2
import numpy as np

from src.image.combat_hud import hud_crop
from src.image.team_portraits import valid_frame

_WHITE_LOWER = np.array((0, 0, 211), dtype=np.uint8)
_WHITE_UPPER = np.array((180, 44, 255), dtype=np.uint8)
_AMMO_COUNTS = frozenset(map(str, range(1, 13)))


def read_ruby_ammo(
    frame: np.ndarray | None,
    recognize: Callable[[np.ndarray], tuple[str, float]],
) -> int | None:
    """读取角色身侧的 0 至 12 发弹药。HUD 遮挡或读数不清时返回 None。"""
    if not valid_frame(frame):
        return None
    region = hud_crop(frame, 1010, 545, 1350, 890)
    white = cv2.inRange(cv2.cvtColor(region, cv2.COLOR_BGR2HSV), _WHITE_LOWER, _WHITE_UPPER)
    _, labels, stats, _ = cv2.connectedComponentsWithStats(white)
    candidates = []
    for x, y, w, h, area in stats[1:]:
        # 数字右下方的白色齿轮、右侧星标和上方圆弧一起定位读数。
        if not (21 <= w <= 28 and 18 <= h <= 25 and 160 <= area <= 270):
            continue
        if x < 54 or y < 32 or x + 50 >= white.shape[1]:
            continue
        star = white[y - 5 : y + 9, x + 31 : x + 50]
        arc = white[y - 28 : y - 13, x + 5 : x + 30]
        if cv2.countNonZero(star) < 17 or cv2.countNonZero(arc) < 13:
            continue

        digits = [
            (index, dx, dy, dw, dh)
            for index, (dx, dy, dw, dh, pixels) in enumerate(stats[1:], 1)
            if x - 53 <= dx
            and dx + dw <= x + 3
            and y - 1 <= dy + dh <= y + 9
            and 5 <= dw <= 26
            and 25 <= dh <= 33
            and pixels >= (45 if dw <= 12 else 70)
        ]
        if len(digits) == 1:
            if x - 29 <= digits[0][1] <= x - 12:
                candidates.append(digits)
            continue
        if len(digits) != 2:
            continue
        digits.sort(key=lambda digit: digit[1])
        (_, left_x, left_y, left_w, _), (_, right_x, right_y, _, _) = digits
        if (
            left_w <= 15
            and abs(left_y - right_y) <= 4
            and 0 <= right_x - left_x - left_w <= 8
            and x - 25 <= right_x <= x - 2
        ):
            candidates.append(digits)

    if len(candidates) != 1:
        return None
    digits = candidates[0]
    left = min(dx for _, dx, _, _, _ in digits)
    top = min(dy for _, _, dy, _, _ in digits)
    right = max(dx + dw for _, dx, _, dw, _ in digits)
    bottom = max(dy + dh for _, _, dy, _, dh in digits)
    glyphs = labels[top:bottom, left:right]
    ink = np.isin(glyphs, [index for index, *_ in digits])
    if len(digits) == 1:
        contours, hierarchy = cv2.findContours(ink.astype(np.uint8), cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
        if hierarchy is not None:
            holes = [
                cv2.boundingRect(contour) for contour, node in zip(contours, hierarchy[0], strict=True) if node[3] >= 0
            ]
            height = bottom - top
            # 单字 0 的内孔贯穿中段，6、8、9 的内孔更短或偏向一端。
            if len(holes) == 1:
                _, hole_top, _, hole_height = holes[0]
                if (
                    hole_height >= height * 0.63
                    and hole_top <= height * 0.23
                    and hole_top + hole_height >= height * 0.77
                ):
                    return 0
    image = cv2.copyMakeBorder(np.where(ink, 0, 255).astype(np.uint8), 4, 4, 5, 5, cv2.BORDER_CONSTANT, value=255)
    text, confidence = recognize(cv2.cvtColor(image, cv2.COLOR_GRAY2BGR))
    if confidence >= 0.85 and len(text) == len(digits) and text in _AMMO_COUNTS:
        return int(text)
    return None
