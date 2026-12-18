"""孵化桩的五列蛋架、选中状态与右页预览。以 1920×1080 客户区为基准。"""

from dataclasses import dataclass

import cv2
import numpy as np

from src.image.home_items import reference_frame


def _channels(crop: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray] | None:
    if crop.ndim != 3 or crop.shape[2] != 3 or min(crop.shape[:2]) < 6 or crop.dtype != np.uint8:
        return None
    blue, green, red = crop.astype(np.int16).transpose(2, 0, 1)
    return blue, green, red


def _paper(blue: np.ndarray, green: np.ndarray, red: np.ndarray) -> np.ndarray:
    return (
        (blue >= 140)
        & (red <= 247)
        & (red - blue >= -7)
        & (red - blue <= 35)
        & (green - blue >= -7)
        & (green - blue <= 30)
    )


def _pastel_color(blue: np.ndarray, green: np.ndarray, red: np.ndarray) -> np.ndarray:
    return (blue - red > 9) | (blue - green > 12) | (green - red > 18)


def egg_corner_clear(crop: np.ndarray) -> bool:
    """Confirm the grid cell's upper-right corner shows its neutral paper backing."""
    channels = _channels(crop)
    return bool(channels is not None and _paper(*channels).mean() >= 0.78 and _pastel_color(*channels).mean() <= 0.01)


def egg_selection_visible(crop: np.ndarray) -> bool:
    """Check for the gold selection glow just above the egg's center."""
    channels = _channels(crop)
    if channels is None:
        return False
    blue, green, red = channels
    glow = (red >= 225) & (green >= 210) & (red - blue >= 35) & (green - blue >= 24)
    row_coverage = glow.mean(axis=1)
    return bool(glow.mean() >= 0.16 and row_coverage.max() >= 0.78 and (row_coverage >= 0.60).mean() >= 0.12)


def egg_trait_rows(crop: np.ndarray) -> list[tuple[int, int]] | None:
    """Return colored badge spans in the detail panel, or None for an ambiguous crop."""
    channels = _channels(crop)
    if channels is None:
        return None
    color = _pastel_color(*channels)
    if color.mean() <= 0.01:
        return [] if _paper(*channels).mean() >= 0.72 else None

    # Each rounded badge has a broad colored center. Leave room for its tapered ends.
    broad = color.mean(axis=1) >= 0.28
    edges = np.flatnonzero(np.diff(np.pad(broad, 1)))
    rows = [(int(top), int(bottom)) for top, bottom in edges.reshape(-1, 2)]
    height, width = color.shape
    extra = max(2, round(width * 0.07))
    uncovered = color.copy()
    for top, bottom in rows:
        if top == 0 or bottom == height or not width * 0.13 <= bottom - top <= width * 0.60:
            return None
        uncovered[max(0, top - extra) : min(height, bottom + extra)] = False
    return rows if rows and uncovered.mean() <= 0.015 else None


_COLUMNS = (586, 713, 840, 967, 1094)


@dataclass(frozen=True, slots=True)
class Egg:
    x: int
    y: int
    special: bool
    busy: bool
    selected: bool


def _straw(frame, x):
    # 巢右下方伸出的两根麦秆不受蛋壳颜色、选中光效和状态条遮挡。
    b, g, r = cv2.split(frame[:, x + 32 : x + 45].astype(np.int16))
    return ((r > 185) & (g > 135) & (b < 160) & (r - b > 75)).sum(axis=1)


def _read_egg(frame, x, y):
    # 右上角的星彩标志含蓝紫色尖角。也排除角上出现其他图案的蛋。
    corner = frame[y - 52 : y - 29, x + 19 : x + 45]
    blue = cv2.subtract(corner[:, :, 0], corner[:, :, 2])
    special = np.count_nonzero(blue > 10) > 15 or corner.std() > 16

    # 本桩才显示绿色「孵化中」、橙色「队列中」和左上角完成勾。
    band = cv2.cvtColor(frame[y + 23 : y + 39, x - 35 : x + 33], cv2.COLOR_BGR2HSV)
    green = cv2.inRange(band, np.array([33, 100, 115]), np.array([57, 255, 220]))
    orange = cv2.inRange(band, np.array([10, 142, 225]), np.array([24, 255, 255]))
    tick = cv2.inRange(frame[y - 52 : y - 26, x - 47 : x - 22], np.array([75, 155, 0]), np.array([220, 240, 105]))
    busy = cv2.countNonZero(cv2.bitwise_or(green, orange)) > 350 or cv2.countNonZero(tick) > 12

    # 选中后蛋壳上缘外侧出现一圈金光。同种蛋可以相邻，不能靠右页大图判断点中了哪一格。
    halo = cv2.inRange(frame[y - 46 : y - 35, x - 14 : x + 14], np.array([0, 210, 240]), np.array([220, 255, 255]))
    return Egg(x, y, bool(special), busy, cv2.countNonZero(halo) > 22)


def visible_eggs(frame) -> list[Egg]:
    """从上到下、从左到右读取完整的格子。滚动距离不是整行，按第一列的巢重新定位。"""
    frame = reference_frame(frame)
    columns = [_straw(frame, x) for x in _COLUMNS]
    lines = np.flatnonzero(columns[0] > 4)
    eggs = []
    for pair in np.split(lines, np.flatnonzero(np.diff(lines) > 5) + 1):
        if len(pair) < 4:
            continue
        y = int(pair[-1]) - 52
        if not 230 <= y <= 860:
            continue
        for x, straw in zip(_COLUMNS, columns, strict=True):
            if straw[y + 41 : y + 55].sum() >= 24:
                eggs.append(_read_egg(frame, x, y))
    return eggs


def scroll_position(frame) -> int | None:
    """返回滑块上缘。没有滚动条时列表只有一屏。"""
    track = reference_frame(frame)[193:935, 1200:1203, 1]
    gray = track.mean(axis=1)
    thumb = np.flatnonzero((gray > 165) & (gray < 190))
    return int(thumb[0]) if len(thumb) > 8 else None


def has_card_cost(frame) -> bool:
    """其他桩占用的蛋没有星结卡切换图标和用量，右下角却仍有可点击的取消按钮。"""
    frame = reference_frame(frame)
    switch = frame[314:340, 1346:1372].max(axis=2)
    count = frame[382:402, 1292:1400].max(axis=2)
    return bool(230 < (switch < 160).sum() < 550 and 35 < (count < 175).sum() < 500)
