"""栗栗花小铺和种子仓库的卡片与控件。坐标以 1920×1080 的游戏客户区为基准。"""

import cv2
import numpy as np
from ok import Box

from src.image.button_detector import ButtonThresholds
from src.image.numeric_ocr import recognize_crops

# 每格以图标下方的限购条中心为原点。售罄后其余卡片会向前补位。
SLOTS = tuple((x, y) for y in (409, 643, 878) for x in (179, 358, 537, 716))
BUY_BUTTON = ButtonThresholds.for_button(
    text_hsv=((0, 0, 0), (180, 255, 120)),
    backdrop_hsv=((15, 80, 190), (35, 255, 255)),
    center_x_range=(0.08, 0.92),
    min_backdrop_ratio=0.60,
)


def region(frame, left, top, right, bottom):
    h, w = frame.shape[:2]
    return Box(
        round(left * w / 1920), round(top * h / 1080), to_x=round(right * w / 1920), to_y=round(bottom * h / 1080)
    )


def _crop(frame, *coords):
    return region(frame, *coords).crop_frame(frame)[:, :, :3]


def batch_enabled(frame) -> bool | None:
    """左右两档只有选中的一档有白色底。两边都不明确时不点击。"""

    def lit(x):
        return bool(np.mean(_crop(frame, x - 30, 991, x + 30, 1012).min(axis=2) > 220) > 0.45)

    left, right = lit(666), lit(748)
    return left if left != right else None


def cards_loaded(frame) -> bool:
    # 标题、开关和空列表可先于商品出现。首格的深色价格栏在售罄后仍保留。
    above = _crop(frame, 111, 423, 137, 434).mean()
    price = _crop(frame, 111, 444, 137, 463).mean()
    return bool(price < 85 and above - price > 40)


def daily_card(frame, slot) -> bool:
    # 只认亮蓝限购条。免费金麦与付费金麦共用图标，云棉本身也几乎没有饱和度。
    x, y = slot
    hsv = cv2.cvtColor(_crop(frame, x - 52, y - 10, x + 52, y + 10), cv2.COLOR_BGR2HSV)
    blue = cv2.inRange(hsv, np.array([90, 100, 180]), np.array([110, 255, 255]))
    return bool(np.count_nonzero(blue) > 0.18 * blue.size)


def icon_box(frame, slot):
    x, y = slot
    return region(frame, x - 21, y - 82, x + 71, y - 6)


def selection_box(frame, slot):
    x, y = slot
    return region(frame, x - 86, y - 157, x - 39, y - 110)


def quantity_mark(frame, slot):
    """保留选中卡片右上角的白色数字，结算前检查之前设好的数量有没有变化。"""
    x, y = slot
    digits = _crop(frame, x + 33, y - 141, x + 71, y - 112).min(axis=2) > 210
    return digits if digits.mean() > 0.025 else None


def same_quantity(frame, slot, previous) -> bool:
    current = quantity_mark(frame, slot)
    if current is None or current.shape != previous.shape:
        return False
    # 半透明底色和抗锯齿会让少量边缘像素跨过阈值。
    return bool(np.count_nonzero(current ^ previous) <= 0.08 * np.count_nonzero(previous))


def at_maximum(frame) -> bool:
    # 加号可用时为白色，达到上限后变灰。调用方先匹配加号形状，避免把空白当作置灰。
    plus = _crop(frame, 1678, 906, 1697, 925).min(axis=2)
    return bool(130 < np.percentile(plus, 95) < 215)


STORAGE_SLOTS = tuple((x, y) for y in (513, 674) for x in (568, 724, 880, 1036, 1192, 1348))


def storage_counts(frame, reader) -> tuple[int, ...] | None:
    """按行读两排种子。只有空槽记 0，任意一格存疑就丢弃整帧。"""
    counts = [0] * len(STORAGE_SLOTS)
    labels = {}
    for index, (x, y) in enumerate(STORAGE_SLOTS):
        field = _crop(frame, x - 25, y - 8, x + 25, y + 9)
        # 「待添加」的笔画会伸入数量框上沿。下半框必须仍是浅色纸面，
        # 同时限制全框的暗色面积，不能把遮挡或漏读的棕色数量牌当成空格。
        dark = field.max(axis=2) < 205
        coverage = dark.mean()
        if coverage < 0.20 and dark[len(dark) // 2 :].mean() < 0.10 and field.min(axis=2).mean() > 185:
            continue
        if coverage < 0.55:
            return None
        labels[index] = field
    if not labels:
        return tuple(counts)

    readings = recognize_crops(reader, list(labels.values()))
    if readings is None:
        return None
    scale = frame.shape[1] / 1920
    margin = max(1, round(2 * frame.shape[0] / 1080))
    for (index, field), (text, confidence) in zip(labels.items(), readings, strict=True):
        if not (confidence >= 0.8 and text.isascii() and text.isdecimal() and not text.startswith("0")):
            return None
        # 过滤把多位数截成一位的高置信度误读。上下边缘可能混入数量牌的浅色描边。
        columns = np.flatnonzero((field[margin:-margin].min(axis=2) > 178).any(axis=0))
        if not columns.size or not 8 * (len(text) - 1) < (np.ptp(columns) + 1) / scale <= 11 * len(text) + 1:
            return None
        counts[index] = int(text)
    return tuple(counts)


def has_bag_seeds(frame) -> bool:
    """背包卡片从左向右补位，首张左侧为浅色卡面，下方为深灰数量栏。"""
    edge = _crop(frame, 309, 911, 318, 992)
    bar = _crop(frame, 310, 1009, 400, 1025)
    return bool(edge.mean() > 180 and np.mean(bar.max(axis=2) < 125) > 0.65)
