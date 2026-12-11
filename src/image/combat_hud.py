"""战斗 HUD。所有坐标均为 1920×1080 游戏客户区的逻辑坐标。"""

from dataclasses import dataclass

import cv2
import numpy as np

from src.image.team_portraits import read_team_hud, slot_portrait, valid_frame

BOSS_BAR_WIDTH = 610
# HSV 色相区间及最低亮度。实机木徽也有黄绿色。暖色徽与水徽在同色背景上用更亮的圆底再分割一次。
_ELEMENT_COLORS = (
    (0, 8, 145),
    (8, 36, 145),
    (38, 50, 145),
    (63, 86, 145),
    (82, 108, 145),
    (106, 142, 145),
    (170, 179, 145),
    (8, 36, 205),
    (91, 106, 215),
)


def _in_range(image: np.ndarray, lower: tuple[int, int, int], upper: tuple[int, int, int]) -> np.ndarray:
    return cv2.inRange(image, np.array(lower, dtype=np.uint8), np.array(upper, dtype=np.uint8))


def hud_crop(frame, left, top, right, bottom):
    height, width = frame.shape[:2]
    region = frame[
        round(top * height / 1080) : round(bottom * height / 1080),
        round(left * width / 1920) : round(right * width / 1920),
        :3,
    ]
    size = (right - left, bottom - top)
    if region.shape[:2] == size[::-1]:
        return region
    return cv2.resize(region, size, interpolation=cv2.INTER_LINEAR)


def party_member_downed(frame) -> bool:
    """Check for a dim portrait with both empty bars beside a living party member."""
    if not valid_frame(frame):
        return False
    slots = [index for index, contrast in enumerate(read_team_hud(frame)) if contrast]
    if len(slots) < 2:
        return False
    health = [hud_crop(frame, 1689, 264 + i * 85, 1756, 267 + i * 85) for i in slots]
    if not any(bar.max() > 140 for bar in health):
        return False
    for index, hp in zip(slots, health, strict=True):
        if hp.max() > 58:
            continue
        offset = index * 85
        energy = hud_crop(frame, 1729, 271 + offset, 1760, 274 + offset)
        if energy.max() > 56 or np.percentile(slot_portrait(frame, index)[5:50, 5:50], 90) > 135:
            continue
        above = hud_crop(frame, 1689, 258 + offset, 1756, 262 + offset)
        below = hud_crop(frame, 1729, 276 + offset, 1760, 279 + offset)
        # Require the two dark tracks to be distinct from the surrounding scene.
        if np.median(above) - np.median(hp) >= 8 and np.median(below) - np.median(energy) >= 8:
            return True
    return False


def _has_challenge_timer(frame):
    # MM:SS 的四个白色数字，同一基线，中央留出冒号。左侧文字随游戏语言变化。
    timer = hud_crop(frame, 835, 146, 1085, 197)
    white = _in_range(cv2.cvtColor(timer, cv2.COLOR_BGR2HSV), (0, 0, 177), (180, 62, 255))
    stats = cv2.connectedComponentsWithStats(white)[2][1:]
    digits = sorted(
        (x, x + w) for x, y, w, h, area in stats if 14 <= y <= 21 and 3 <= w <= 14 and 13 <= h <= 20 and area >= 16
    )
    for a, b, c, d in zip(digits, digits[1:], digits[2:], digits[3:], strict=False):
        if 1 <= b[0] - a[1] <= 8 and 7 <= c[0] - b[1] <= 17 and 1 <= d[0] - c[1] <= 8:
            return True
    return False


def _has_health_gradient(strip, threshold=0.55):
    # 小怪血条上沿浅红、下沿深红，两条色带横贯同一段。
    # 小玉挥扇的粉色弧光和扇缘都能形成红色横线，但没有这对色带。
    b, g, r = cv2.split(strip.astype(np.int16))
    red = (abs(g - b) < 25) & (r - g > 65)
    light = red & (r > 214) & (g >= 105)
    dark = red & (r > 182) & (g < 105) & (r - g > 116)
    light_rows = np.flatnonzero(light.mean(axis=1) > threshold)
    dark_rows = np.flatnonzero(dark.mean(axis=1) > threshold)
    if light_rows.size and dark_rows.size and light_rows[0] < dark_rows[-1]:
        return True
    # 镜头随攻击倾斜时，两条色带不再水平。此时要求几乎每列都上浅下深。
    paired = np.logical_or.accumulate(light, axis=0) & dark
    return bool(paired.any(axis=0).mean() > 0.90)


def _has_enemy_element(frame, left, top, right):
    # 单、双属性圆徽从血条左端附近排向右。只在该候选血条上方找彩色圆底与浅色内纹。
    search_left = max(0, left - 18)
    search_top = max(0, top - 60)
    search_right = min(right + 8, left + 60)
    if top - search_top < 8 or search_right - search_left < 8:
        return False
    badge_row = hud_crop(frame, search_left, search_top, search_right, top)
    hue, saturation, value = cv2.split(cv2.cvtColor(badge_row, cv2.COLOR_BGR2HSV))
    saturated = saturation >= 58
    kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3))
    for low, high, min_value in _ELEMENT_COLORS:
        mask = (saturated & (value >= min_value) & (low <= hue) & (hue <= high)).astype(np.uint8)
        closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
        contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            diameter = max(w, h)
            if not 8 <= diameter <= 46 or min(w, h) < 0.68 * diameter:
                continue
            if not 0.49 <= cv2.contourArea(contour) / (w * h) <= 0.91:
                continue
            gap = badge_row.shape[0] - (y + h)
            if not 1 <= gap <= 1.15 * diameter:
                continue
            center = np.s_[y + h // 4 : y + h - h // 4, x + w // 4 : x + w - w // 4]
            glyph = (value[center] >= 174) & (saturation[center] < 85)
            if glyph.mean() >= 0.16:
                return True
    return False


def _enemy_bar_end(region, right, top, bottom):
    # 残血时沿红条右端核对空槽。槽顶灰亮边和下方暗色必须横贯同一段。
    track_end = right + 52
    if track_end > region.shape[1]:
        return right
    track = region[max(0, top - 2) : bottom + 4, right:track_end]
    neutral = track.min(axis=2).astype(np.int16)
    bright, dark = neutral[:-3], neutral[3:]
    # 缩放会压低半透明空槽的亮暗差，仍要求接缝四列及后续同一行连续可见。
    edge = (bright >= 112) & (bright - dark >= 32)
    if np.any(edge[:, :4].all(axis=1) & (edge[:, 4:].mean(axis=1) >= 0.80)):
        return track_end
    return right


def _has_enemy_bar(frame, threshold=0.55, red_threshold=1.0):
    # 小怪头顶、首领画面上方的红色血条。横向开运算去掉角色、伤害数字和粒子。
    origin_x, origin_y = 120, 50
    region = hud_crop(frame, origin_x, origin_y, 1800, 900)
    small = cv2.resize(region, (840, 425), interpolation=cv2.INTER_AREA)
    b, g, r = cv2.split(small.astype(np.int16))
    red = ((r > 177) & (r - g > 98 * red_threshold) & (r - b > 95 * red_threshold) & (abs(g - b) < 34)).astype(np.uint8)
    # 保留轻微倾斜的细血条和残血短条，短条另需验证邻接空槽。
    bars = cv2.morphologyEx(red, cv2.MORPH_OPEN, np.ones((1, 3), np.uint8))
    for x, y, w, h, _ in cv2.connectedComponentsWithStats(bars)[2][1:]:
        short = w < max(24, 5 * h)
        if short and (w < 4 or h > 5 or w < h):
            continue
        # 在缩小前的区域核对颜色，保留远处血条仅一像素的亮边。
        left, top, right, bottom = 2 * x, 2 * y, 2 * (x + w), 2 * (y + h)
        # 首领血条固定在画面顶部，金红色填充的绿色分量高于蓝色。
        if not short and 90 <= origin_y + top <= 108 and 640 <= origin_x + left <= 1265:
            tint = g[y : y + h, x : x + w] - b[y : y + h, x : x + w]
            if np.median(tint) > 10:
                return True
        strip = region[max(0, top - 2) : bottom + 2, left:right]
        if not _has_health_gradient(strip, threshold=threshold):
            continue
        badge_right = _enemy_bar_end(region, right, top, bottom) if short else right
        if short and badge_right == right:
            continue
        if _has_enemy_element(frame, origin_x + left, origin_y + top, origin_x + badge_right):
            return True
    return False


def battle_visible(frame, bar_threshold=0.55, red_threshold=1.0, detect_timer=True):
    # 残血首领的红条可能只剩几个像素，扣血闪光还会把它完全盖住。此时外框仍然可见。
    if not valid_frame(frame):
        return False
    return (
        _boss_bar(frame) is not None
        or (detect_timer and _has_challenge_timer(frame))
        or _has_enemy_bar(frame, bar_threshold, red_threshold)
    )


def on_foot_attack_visible(frame):
    """步行普攻下方的鼠标图标。左键和底部为白色，右键为蓝色。"""
    if not valid_frame(frame):
        return False
    icon = hud_crop(frame, 1444, 1035, 1458, 1050)
    white = icon.min(axis=2)
    blue, green, red = icon[2:7, 8:12].mean(axis=(0, 1))
    return bool(
        white[3:10, 2:5].mean() > 185
        and white[10:13, 3:11].mean() > 185
        and blue > 175
        and blue - red > 45
        and green > red + 20
    )


@dataclass(frozen=True)
class BossState:
    fury: bool = False
    can_break_shield: bool = False
    broken: bool = False
    present: bool = False


def _shield_prompt(frame):
    # 金色盾徽下有一个圆形键帽。F 的两条横笔和竖笔须同时比键帽底色亮。
    icon = hud_crop(frame, 1033, 420, 1093, 480)
    gold = _in_range(cv2.cvtColor(icon, cv2.COLOR_BGR2HSV), (2, 65, 83), (34, 255, 255))
    if np.mean(icon.min(axis=2) > 194) < 0.20 or np.count_nonzero(gold) < 0.23 * gold.size:
        return False
    key = hud_crop(frame, 1052, 500, 1076, 519).min(axis=2)
    strokes = min(key[3:7, 10:15].mean(axis=1).max(), key[8:12, 10:14].mean(axis=1).max(), key[6:16, 8:10].mean())
    backdrop = (key[7:9, 11:15].mean() + key[12:16, 11:15].mean()) / 2
    return bool(strokes > 177 and strokes - backdrop > 14)


def _bar_edge_coverage(rim, inside, contrast):
    # 整条边使用同一对扫描行。逐列挑亮暗像素会把草地等细碎纹理拼成横线。
    bright = rim[rim.mean(axis=1).argmax()]
    dark = inside[inside.mean(axis=1).argmin()]
    return np.mean(bright - dark > contrast)


def _boss_bar(frame):
    if not valid_frame(frame):
        return None
    bar = hud_crop(frame, 655, 75, 655 + BOSS_BAR_WIDTH, 150)
    # 血条外框的上下亮线横贯画面，残血、扣血白条和背后的火焰都不改变它们的位置。
    gray = cv2.cvtColor(bar, cv2.COLOR_BGR2GRAY).astype(np.int16)
    if _bar_edge_coverage(gray[13:16], gray[16:18], 10) < 0.42:
        return None
    b, g, r = bar[22, :60].astype(np.int16).T
    red_fill = np.mean((r > 180) & (r - g > 80) & (r - b > 90)) > 0.70
    if not red_fill and _bar_edge_coverage(gray[31:34], gray[28:31], 12) < 0.64:
        return None
    return bar


def boss_health_width(frame):
    """首领血条中仍为红色的宽度（逻辑像素），遮挡或无法辨认时返回 None。"""
    bar = _boss_bar(frame)
    if bar is None:
        return None
    b, g, r = cv2.split(bar[20:26].astype(np.int16))
    filled = (r > 180) & (r - g > 80) & (r - b > 90)
    return int(np.count_nonzero(filled.mean(axis=0) > 0.5)) or None


def read_boss_state(frame) -> BossState:
    bar = _boss_bar(frame)
    if bar is None:
        return BossState()

    hue = cv2.cvtColor(bar, cv2.COLOR_BGR2HSV)
    orange = _in_range(hue, (0, 94, 151), (32, 255, 255))
    # FURY 是架势条下的斜体橙字，血条两端上方同时燃起火焰。
    word = orange[55:72, 280:337]
    fury = all(np.count_nonzero(section) > 0.18 * section.size for section in np.array_split(word, 4, axis=1)) and all(
        np.mean(end > 0) > 0.13 for end in (orange[:15, :155], orange[:15, -155:])
    )

    # BREAK 的五个金色大写字母位于架势条正中。入场缩放和扫光可使个别笔画相连。
    badge = _in_range(hue[38:49, 270:341], (2, 95, 162), (32, 255, 255))
    glyphs = cv2.connectedComponentsWithStats(badge)[2][1:]
    letters = [(x, x + w) for x, y, w, h, area in glyphs if y <= 2 and 4 <= w <= 20 and h >= 7 and 16 <= area <= 145]
    broken = len(letters) >= 3 and max(right for _, right in letters) - min(left for left, _ in letters) >= 34
    return BossState(
        fury=fury, can_break_shield=not broken and _shield_prompt(frame), broken=bool(broken), present=True
    )


_RING_ANGLES = np.linspace(0, 2 * np.pi, 32, endpoint=False)
_RING_X = np.rint(40 + 36.5 * np.cos(_RING_ANGLES)).astype(int)
_RING_Y = np.rint(40 + 36.5 * np.sin(_RING_ANGLES)).astype(int)
_DIGIT_KERNEL = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
_SKILL_E_TIMER_BOX = (1719, 968, 1766, 1005)


def skill_e_cooldown_crop(frame):
    """仅在星鸣技图标上发现倒计时笔画时返回 OCR 裁图。"""
    if not valid_frame(frame) or skill_ready(frame, "e"):
        return None
    return hud_crop(frame, *_SKILL_E_TIMER_BOX)


def skill_ready(frame, key):
    if not valid_frame(frame):
        return False
    if key in ("r", "q"):
        # 能量满时整圈发白光；积蓄中的蓝色弧线和冷却数字都不会点亮整圈。
        x = 1840 if key == "r" else 1644
        ring = hud_crop(frame, x - 40, 946, x + 41, 1027)
        return np.count_nonzero(ring[_RING_Y, _RING_X].min(axis=1) > 166) >= 23

    # E 没有充能环。白顶帽提取深色描边内的细笔画，读到个位数时也能与明亮的技能图案分开。
    brightness = hud_crop(frame, *_SKILL_E_TIMER_BOX).min(axis=2)
    strokes = cv2.morphologyEx(brightness, cv2.MORPH_TOPHAT, _DIGIT_KERNEL)
    # 小尺寸客户区重新采样后细笔画对比度下降，保留更亮的笔画中心。
    contrast, white = (40, 175) if frame.shape[0] < 1080 else (60, 155)
    digits = ((strokes > contrast) & (brightness > white)).astype(np.uint8)
    return not any(
        9 <= x <= 25 and 9 <= y <= 14 and 3 <= w <= 14 and 13 <= h <= 19
        for x, y, w, h, _ in cv2.connectedComponentsWithStats(digits)[2][1:]
    )
