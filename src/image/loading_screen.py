"""识别加载页底部徽标两侧的装饰线，坐标基于 1920×1080 客户区。"""

import cv2
import numpy as np

from src.image.combat_hud import hud_crop
from src.image.frame_processes import local_contrast_map
from src.image.team_portraits import valid_frame

# 徽标随进度填色，两侧四段装饰线的端点位置固定。
_LINE_SPANS = ((305, 564), (584, 866), (1054, 1336), (1356, 1615))


def loading_screen_visible(frame: np.ndarray | None) -> bool:
    if not valid_frame(frame):
        return False

    band = hud_crop(frame, 0, 927, 1920, 971)
    # 用相邻像素的颜色差提取轮廓，亮线、暗线和变色的扫光均可识别。
    edges = (local_contrast_map(band) > 10).astype(np.uint8)
    components = cv2.connectedComponentsWithStats(edges)[2][1:]
    spans = [
        (x, x + width)
        for x, y, width, height, _ in components
        if width >= 220 and height <= 24 and abs(y + height / 2 - band.shape[0] / 2) <= 8
    ]
    # 允许扫光暂时遮住一段。其余三段仍须分布在徽标两侧、各自落在预期位置。
    matches = sum(
        any(abs(x - left) <= 12 and abs(end - right) <= 12 for x, end in spans) for left, right in _LINE_SPANS
    )
    return matches >= 3
