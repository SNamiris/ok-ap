"""牵绊提升弹窗的单帧识别，坐标基于 1920×1080 客户区。"""

import cv2
import numpy as np

from src.image.combat_hud import hud_crop
from src.image.team_portraits import valid_frame


def bond_level_up_visible(frame: np.ndarray | None) -> bool:
    if not valid_frame(frame):
        return False

    # 蓝色等级条约高 40 像素。保留上下边界，排除大片同色背景。
    bar = hud_crop(frame, 900, 396, 1434, 456)
    hsv = cv2.cvtColor(bar, cv2.COLOR_BGR2HSV)
    blue = cv2.inRange(hsv, np.array([91, 60, 130], np.uint8), np.array([108, 180, 250], np.uint8))
    rows = np.count_nonzero(blue, axis=1) >= bar.shape[1] * 0.6
    if not rows[30] or not 30 <= np.count_nonzero(rows) <= 49:
        return False

    # 只看右侧的旧等级、双箭头和新等级，避开会随区服变化的标题、标签和按钮。
    white = (hsv[14:46, :, 1] <= 55) & (hsv[14:46, :, 2] >= 217)
    if not all(0.03 <= white[:, left:right].mean() <= 0.30 for left, right in ((304, 388), (388, 422), (422, 508))):
        return False

    # 底部关闭提示在不同版本中会略微上下移动。用局部亮度差保留缩放后的细字，
    # 只要求一行亮色笔画横跨中心，不依赖提示的语言或长度。
    prompt = hud_crop(frame, 876, 888, 1044, 956)
    gray = cv2.cvtColor(prompt, cv2.COLOR_BGR2GRAY)
    contrast = cv2.morphologyEx(gray, cv2.MORPH_TOPHAT, np.ones((7, 7), np.uint8))
    strokes = (gray >= 165) & (contrast >= 18)
    middle = strokes[12:56]
    rows = np.count_nonzero(middle, axis=1) >= 8
    return (
        8 <= np.count_nonzero(rows) <= 33
        and np.count_nonzero(middle) >= 0.8 * np.count_nonzero(strokes)
        and all(np.count_nonzero(side) >= 55 for side in np.hsplit(middle, 2))
    )
