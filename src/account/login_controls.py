"""切号所需的单帧判据。逻辑像素来自仓库中的 1920×1080 整图。"""

import cv2
import numpy as np
from ok import Box

from src.image.combat_hud import hud_crop
from src.image.team_portraits import valid_frame


def _shape(part, width, height, area):
    _, _, w, h, pixels = part
    return width[0] <= w <= width[1] and height[0] <= h <= height[1] and area[0] <= pixels <= area[1]


def toolbar_button(frame, *, menu: bool) -> Box | None:
    """只返回本帧识别到的电源图标或登录 SDK 图标。"""
    if not valid_frame(frame):
        return None
    # screenshot_20261127_221520 的菜单左上第 5 项。两张标题页原图
    # login_start_journey、screenshot_20261201_194738 分别显示 MJ 和人形。
    region = (540, 90, 602, 142) if menu else (1818, 771, 1870, 818)
    pixels = hud_crop(frame, *region)
    white = (pixels.min(axis=2) >= 190).astype(np.uint8)
    stats = cv2.connectedComponentsWithStats(white)[2][1:]
    parts = sorted((tuple(map(int, row)) for row in stats if row[4] >= 20), key=lambda row: (row[1], row[0]))
    if len(parts) != 2:
        return None
    if not menu and abs(parts[0][1] - parts[1][1]) <= 2:
        parts.sort()  # MJ 的两字母按横向位置排序。
    first, second = parts
    x, y, w, h, _ = first
    u, v, a, b, _ = second
    aligned = abs((x + w / 2) - (u + a / 2)) <= 2
    if menu:
        # 一竖正对开口环，区别于旧版菜单同一区域的星形装饰。
        matched = (
            aligned
            and 1 <= v - y <= 6
            and _shape(first, (2, 6), (12, 17), (28, 75))
            and _shape(second, (22, 29), (20, 27), (135, 270))
        )
    else:
        person = (
            aligned
            and 1 <= v - y - h <= 6
            and _shape(first, (9, 14), (9, 14), (65, 130))
            and _shape(second, (20, 27), (8, 14), (145, 245))
        )
        mj = (
            abs(v - y) <= 2
            and 1 <= u - x - w <= 6
            and _shape(first, (11, 17), (15, 21), (135, 225))
            and _shape(second, (4, 9), (15, 21), (45, 100))
        )
        matched = person or mj
    if not matched:
        return None
    left, top = min(x, u), min(y, v)
    width, height = max(x + w, u + a) - left, max(y + h, v + b) - top
    sx, sy = frame.shape[1] / 1920, frame.shape[0] / 1080
    return Box(round((region[0] + left) * sx), round((region[1] + top) * sy), round(width * sx), round(height * sy))


def records_panel_visible(frame) -> bool:
    """下拉列表遮住登录键时，仍须看到登录记录白色面板及其标题和右上标志。"""
    if not valid_frame(frame):
        return False
    # screenshot_20260916_022346。仅检查列表上方不随账号内容变化的部分。
    header = hud_crop(frame, 630, 245, 1290, 421).min(axis=2)
    return bool(
        (header[95:] >= 235).mean() >= 0.95
        and (header[:65, 195:500] >= 235).mean() >= 0.95
        and 0.04 <= (header[:65, 30:190] < 120).mean() <= 0.4
        and 0.07 <= (header[:65, 507:] < 120).mean() <= 0.4
    )
