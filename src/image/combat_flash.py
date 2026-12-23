"""识别敌人招式的红黄十字，坐标统一到 960×540。"""

import cv2
import numpy as np

from src.image.team_portraits import valid_frame

_H_CLOSE = np.ones((1, 9), np.uint8)
_V_CLOSE = _H_CLOSE.T.copy()
_H_LONG = np.ones((1, 67), np.uint8)
_V_LONG = np.ones((65, 1), np.uint8)
_JOIN = np.ones((5, 5), np.uint8)
_MIN_ARM_BRIGHTNESS = 220
_MIN_RIDGE_CONTRAST = 18
_MAX_RIDGE_WIDTH = 10


def _has_clipped_yellow_cross(mask, x, y):
    row = mask[max(0, y - 2) : y + 3].max(axis=0)
    column = mask[:, max(0, x - 2) : x + 3].max(axis=1)
    arms = (row[:x][::-1], row[x + 1 :], column[:y][::-1], column[y + 1 :])
    short = [arm for arm in arms if arm[23:63].sum() < 28]
    if not short:
        return True
    if len(short) != 1:
        return False
    # 只有一条臂可以不足，且实际可见长度受屏幕边缘限制。
    arm = short[0]
    return len(arm) < 52 and (len(arm) < 8 or bool(arm[-4:].any()))


def _has_thin_arm(mask, x, y):
    # Near the core, bloom and other effects can swallow the thin line.
    # Look farther out and accept either arm along this axis.
    top = max(0, y - 12)
    bottom = y + 13
    width = mask.shape[1]
    arms = ((max(0, x - 63), max(0, x - 23)), (min(width, x + 24), min(width, x + 64)))
    for start, stop in arms:
        if stop <= start:
            continue
        strip = mask[top:bottom, start:stop]
        on_axis = strip[max(0, y - 2) - top : y + 3 - top].any(axis=0)
        if np.count_nonzero(on_axis & (strip.sum(axis=0) <= 10)) >= 12:
            return True
    return False


def _color_score(bgr, *, is_red):
    b, g, r = cv2.split(bgr.astype(np.int16))
    return (r - np.maximum(g, b)) if is_red else (np.minimum(r, g) - b)


def _has_ridge_arm(mask, brightness, bgr, x, y, *, is_red):
    # Near the core, bloom and other effects can swallow the thin line.
    # Require a bright, colour-contrasting thin ridge along either arm so flat
    # terrain, dull stripes and solid region edges cannot satisfy the cross,
    # while a sharp flash over same-colour ground or glow still passes.
    height, width = mask.shape
    top = max(0, y - 12)
    bottom = min(height, y + 13)
    on_y_start = max(0, y - 2)
    on_y_end = min(height, y + 3)
    on_start = on_y_start - top
    on_end = on_y_end - top
    has_top_flank = y - 8 >= 0
    has_bot_flank = y + 8 < height
    arms = ((max(0, x - 63), max(0, x - 23)), (min(width, x + 24), min(width, x + 64)))
    for start, stop in arms:
        if stop <= start:
            continue
        on_axis_m = mask[on_y_start:on_y_end, start:stop]
        has_on_axis = on_axis_m.any(axis=0)
        if np.count_nonzero(has_on_axis) < 12:
            continue
        strip_v = brightness[on_y_start:on_y_end, start:stop]
        axis_v = np.where(on_axis_m, strip_v, 0).max(axis=0)
        bright_on_axis = has_on_axis & (axis_v >= _MIN_ARM_BRIGHTNESS)
        if np.count_nonzero(bright_on_axis) < 12:
            continue
        score = _color_score(bgr[top:bottom, start:stop], is_red=is_red)
        axis_c = np.where(on_axis_m, score[on_start:on_end], -256).max(axis=0)
        if has_top_flank and has_bot_flank:
            f_top = np.median(score[: y - 7 - top], axis=0)
            f_bot = np.median(score[y + 8 - top :], axis=0)
            flank = np.maximum(f_top, f_bot)
        elif has_top_flank:
            flank = np.median(score[: y - 7 - top], axis=0)
        elif has_bot_flank:
            flank = np.median(score[y + 8 - top :], axis=0)
        else:
            continue
        dc = axis_c - flank
        half_height = flank + 0.5 * dc
        ridge_width = (score >= half_height).sum(axis=0)
        if np.count_nonzero(bright_on_axis & (dc >= _MIN_RIDGE_CONTRAST) & (ridge_width <= _MAX_RIDGE_WIDTH)) >= 12:
            return True
    return False


def _has_cross(mask, brightness, bgr, *, is_red, allow_clipped=False, center_bounds=None):
    horizontal = cv2.morphologyEx(cv2.morphologyEx(mask, cv2.MORPH_CLOSE, _H_CLOSE), cv2.MORPH_OPEN, _H_LONG)
    vertical = cv2.morphologyEx(cv2.morphologyEx(mask, cv2.MORPH_CLOSE, _V_CLOSE), cv2.MORPH_OPEN, _V_LONG)
    intersections = cv2.bitwise_and(cv2.dilate(horizontal, _JOIN), cv2.dilate(vertical, _JOIN))
    _, _, _, centers = cv2.connectedComponentsWithStats(intersections)
    for cx, cy in centers[1:]:
        x, y = round(cx), round(cy)
        if center_bounds is not None:
            x_min, x_max, y_min, y_max = center_bounds
            if not (x_min <= x < x_max and y_min <= y < y_max):
                continue
        if brightness[max(0, y - 8) : y + 9, max(0, x - 8) : x + 9].max() < 240:
            continue
        if 64 <= x < mask.shape[1] - 64 and 64 <= y < mask.shape[0] - 64:
            row = mask[y - 2 : y + 3, x - 64 : x + 64].max(axis=0)
            column = mask[y - 64 : y + 64, x - 2 : x + 3].max(axis=1)
            if min(row[:40].sum(), row[-40:].sum(), column[:40].sum(), column[-40:].sum()) < 28:
                continue
        elif not (allow_clipped and _has_clipped_yellow_cross(mask, x, y)):
            continue
        if _has_ridge_arm(mask, brightness, bgr, x, y, is_red=is_red) and _has_ridge_arm(
            mask.T, brightness.T, bgr.transpose(1, 0, 2), y, x, is_red=is_red
        ):
            return True
    return False


def read_combat_flash(frame, *, allow_red=True, allow_yellow=True):
    if not (allow_red or allow_yellow) or not valid_frame(frame):
        return None
    view = cv2.resize(frame[:, :, :3], (960, 540), interpolation=cv2.INTER_AREA)
    hue, saturation, brightness = cv2.split(cv2.cvtColor(view, cv2.COLOR_BGR2HSV))
    if allow_red:
        red = ((hue <= 12) | (hue >= 166)) & (saturation >= 58) & (brightness >= 150)
        if _has_cross(red.astype(np.uint8), brightness, view, is_red=True, center_bounds=(112, 851, 65, 485)):
            return "red"
    if allow_yellow:
        yellow = (hue >= 12) & (hue <= 39) & (saturation >= 30) & (brightness >= 151)
        if _has_cross(yellow.astype(np.uint8), brightness, view, is_red=False, allow_clipped=True):
            return "yellow"
    return None
