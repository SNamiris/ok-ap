"""识别全屏面板的关闭叉和标题栏，坐标以 1920×1080 为基准。"""

import cv2
import numpy as np

from src.image.combat_hud import hud_crop
from src.image.team_portraits import valid_frame

# 上游 8508017 的四瓣叉判据。中心留空，深浅两种配色的对比度方向相反。
_Y, _X = np.abs(np.mgrid[-17:18, -17:18])
_PETALS = (abs(_X - _Y) <= 3) & (_X + _Y > 6) & (_X + _Y < 32)
_CROSS = _PETALS.astype(np.float32)


def panel_close_visible(frame: np.ndarray | None) -> bool:
    if not valid_frame(frame):
        return False
    corner = hud_crop(frame, 1836, 17, 1900, 74)
    gray = cv2.cvtColor(corner, cv2.COLOR_BGR2GRAY).astype(np.float32)
    # 去除背景渐变，同时要求有实际明暗差，排除淡出后的残影。
    detail = gray - cv2.GaussianBlur(gray, (0, 0), 5)
    scores = cv2.matchTemplate(detail, _CROSS, cv2.TM_CCOEFF_NORMED)
    _, score, _, (x, y) = cv2.minMaxLoc(np.abs(scores))
    return score >= 0.68 and abs(float(detail[y : y + 35, x : x + 35][_PETALS].mean())) >= 12


def panel_header_visible(frame: np.ndarray | None) -> bool:
    """旧版面板左上角的深色标题栏，星标与水平细线不随区服文字改变。"""
    if not valid_frame(frame):
        return False
    title = cv2.cvtColor(hud_crop(frame, 45, 36, 114, 75), cv2.COLOR_BGR2GRAY)
    line = title[:, 37:].mean(axis=1)
    return bool(
        35 <= np.median(line) <= 80
        and line[16:22].max() - np.median(line) >= 12
        and 20 <= np.count_nonzero(title[14:25, 16:27] > 170) <= 65
        and np.count_nonzero(title > 170) <= 80
    )
