"""原分辨率帧上的特殊奇波画面浮标测距读数与贴边/内区判定。"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum

import cv2
import numpy as np

from src.image.shiny_detector import ShinyBadge

# HUD_SCREEN_WIDTH/HEIGHT_RANGE_RATIO = 0.65，归一化后椭圆半轴相同。
HUD_RADIUS = 0.325
DEFAULT_INNER_MARGIN = 0.10

# 距离合法范围（米）：过滤 0m 及明显 OCR 乱码。
MIN_DISTANCE_M = 1
MAX_DISTANCE_M = 3000
MIN_OCR_CONFIDENCE = 0.65

_DISTANCE_RE = re.compile(r"^\s*(\d{1,4})\s*[mM]\s*$")
_OCR_DIGIT_FIX = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "|": "1", "S": "5", "B": "8"})

# 贴边指示亮绿小箭头的 HSV 范围（高饱和荧光绿，避免误判麦田/草地绿叶）。
_ARROW_GREEN_LOWER = np.array((52, 155, 185), dtype=np.uint8)
_ARROW_GREEN_UPPER = np.array((84, 255, 255), dtype=np.uint8)


class BadgePlacement(StrEnum):
    INNER = "inner"
    EDGE_LEFT = "edge_left"
    EDGE_RIGHT = "edge_right"
    EDGE_TOP = "edge_top"
    EDGE_BOTTOM = "edge_bottom"


@dataclass(frozen=True)
class FieldBadgeReading:
    """单个野外浮标的几何位置、贴边分类与下方米数读数。"""

    badge: ShinyBadge
    center_ref: tuple[float, float]  # 960x540 参考坐标中心
    center_norm: tuple[float, float]  # [0, 1] x [0, 1] 归一化中心
    placement: BadgePlacement
    has_edge_arrow: bool
    distance_m: int | None
    distance_confidence: float
    raw_text: str
    ambiguous: bool = False  # 与其他徽章文字区域重叠时置 True，禁止串读

    @property
    def is_inner(self) -> bool:
        return self.placement is BadgePlacement.INNER


def badge_to_raw_rect(badge: ShinyBadge, frame_width: int, frame_height: int) -> tuple[float, float, float, float]:
    """将 960×540 参考坐标下的 ShinyBadge 映射回原分辨率帧像素 (x1, y1, x2, y2)。"""
    sx = frame_width / 960.0
    sy = frame_height / 540.0
    return (
        badge.x * sx,
        badge.y * sy,
        (badge.x + badge.width) * sx,
        (badge.y + badge.height) * sy,
    )


def distance_text_roi_ref(
    badge: ShinyBadge,
    *,
    half_w_ref: float = 14.5,
    scale_with_badge: bool = True,
) -> tuple[float, float, float, float]:
    """返回 960×540 参考坐标下浮标正下方米数文字的裁切包围盒 (x1, y1, x2, y2)。"""
    cx = badge.x + badge.width * 0.5
    half_w = max(half_w_ref, badge.width * 0.72) if scale_with_badge else half_w_ref
    top = badge.y + badge.height * 0.88
    bottom = badge.y + badge.height * 1.92
    return (
        max(0.0, cx - half_w),
        max(0.0, top),
        min(960.0, cx + half_w),
        min(540.0, bottom),
    )


def _rects_overlap(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float], pad: float = 0.0
) -> bool:
    return not (a[2] + pad <= b[0] or b[2] + pad <= a[0] or a[3] + pad <= b[1] or b[3] + pad <= a[1])


def find_overlapping_distance_badges(badges: Sequence[ShinyBadge], *, core_half_w_ref: float = 9.5) -> set[int]:
    """检测核心文字区域互相重叠的野外浮标下标，防止 OCR 把同一串米数分配给两只徽章。"""
    rois = [distance_text_roi_ref(badge, half_w_ref=core_half_w_ref, scale_with_badge=False) for badge in badges]
    ambiguous: set[int] = set()
    for i in range(len(badges)):
        for j in range(i + 1, len(badges)):
            if _rects_overlap(rois[i], rois[j], pad=0.0):
                ambiguous.add(i)
                ambiguous.add(j)
    return ambiguous


def detect_edge_arrow(frame: np.ndarray, badge: ShinyBadge) -> bool:
    """检查浮标周边（尤其下方米数左右两侧）是否存在贴边指示用的亮绿色小箭头。"""
    if frame is None or not frame.size:
        return False
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = badge_to_raw_rect(badge, w, h)
    bw = max(1.0, x2 - x1)
    bh = max(1.0, y2 - y1)
    rx1 = max(0, round(x1 - bw * 1.25))
    ry1 = max(0, round(y1 - bh * 0.45))
    rx2 = min(w, round(x2 + bw * 1.25))
    ry2 = min(h, round(y2 + bh * 1.55))
    if rx2 <= rx1 or ry2 <= ry1:
        return False
    patch = frame[ry1:ry2, rx1:rx2, :3]
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, _ARROW_GREEN_LOWER, _ARROW_GREEN_UPPER)
    # 屏蔽徽章主体区域本身，只检查周边箭头环带。
    ix1 = max(0, round(x1) - rx1)
    iy1 = max(0, round(y1) - ry1)
    ix2 = min(patch.shape[1], round(x2) - rx1)
    iy2 = min(patch.shape[0], round(y2) - ry1)
    mask[iy1:iy2, ix1:ix2] = 0
    scale = min(w / 1920.0, h / 1080.0)
    min_pixels = max(6, round(12 * scale * scale))
    num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(mask)
    max_pixels = max(min_pixels + 4, round(260 * scale * scale))
    for i in range(1, num_labels):
        area = int(stats[i, cv2.CC_STAT_AREA])
        cw = int(stats[i, cv2.CC_STAT_WIDTH])
        ch = int(stats[i, cv2.CC_STAT_HEIGHT])
        if min_pixels <= area <= max_pixels and max(cw, ch) <= max(18, round(26 * scale)):
            comp = hsv[labels == i]
            if float(comp[:, 1].mean()) >= 170.0 and float(comp[:, 2].mean()) >= 210.0:
                return True
    return False


def classify_badge_placement(
    badge: ShinyBadge,
    frame: np.ndarray | None = None,
    *,
    inner_margin: float = DEFAULT_INNER_MARGIN,
) -> tuple[BadgePlacement, bool]:
    """按归一化椭圆半径和极角分类。inner_margin 是相对半径的留白。"""
    cx = (badge.x + badge.width * 0.5) / 960.0 - 0.5
    cy = (badge.y + badge.height * 0.5) / 540.0 - 0.5
    has_arrow = detect_edge_arrow(frame, badge) if frame is not None else False

    rho = math.hypot(cx / HUD_RADIUS, cy / HUD_RADIUS)
    if rho < 1.0 - inner_margin and not has_arrow:
        return BadgePlacement.INNER, False
    angle = math.atan2(cy, cx)
    sides = (BadgePlacement.EDGE_RIGHT, BadgePlacement.EDGE_BOTTOM, BadgePlacement.EDGE_LEFT, BadgePlacement.EDGE_TOP)
    return sides[math.floor(angle / (math.pi / 2) + 0.5) % 4], has_arrow


def parse_distance_text(text: str) -> int | None:
    """严格解析 '72m' / '695m' 类距离文本，非法格式或越界返回 None。"""
    cleaned = text.strip()
    if not cleaned:
        return None
    match = _DISTANCE_RE.match(cleaned)
    if match is None and cleaned[-1] in ("m", "M") and len(cleaned) >= 2:
        # 仅在末尾确为 m/M 时对数字部分做常见混淆字符纠错。
        fixed = cleaned[:-1].strip().translate(_OCR_DIGIT_FIX) + "m"
        match = _DISTANCE_RE.match(fixed)
    if match is None:
        return None
    value = int(match.group(1))
    if MIN_DISTANCE_M <= value <= MAX_DISTANCE_M:
        return value
    return None


def consensus_distance(samples: Sequence[int], *, min_agree: int = 2, max_spread_m: int = 5) -> int | None:
    """静止多帧距离共识：至少 min_agree 帧彼此差值 <= max_spread_m 时返回中位数，滤除异常误读。"""
    if len(samples) < min_agree:
        return None
    ordered = sorted(samples)
    best_cluster: list[int] = []
    for i in range(len(ordered)):
        cluster = [ordered[j] for j in range(i, len(ordered)) if ordered[j] - ordered[i] <= max_spread_m]
        if len(cluster) > len(best_cluster):
            best_cluster = cluster
    if len(best_cluster) < min_agree:
        return None
    return best_cluster[len(best_cluster) // 2]


def crop_distance_patch(frame: np.ndarray, badge: ShinyBadge) -> np.ndarray | None:
    """按原分辨率裁切浮标正下方的距离文字区域。"""
    if frame is None or not frame.size:
        return None
    h, w = frame.shape[:2]
    rx1, ry1, rx2, ry2 = distance_text_roi_ref(badge)
    x1 = max(0, round(rx1 * w / 960.0))
    y1 = max(0, round(ry1 * h / 540.0))
    x2 = min(w, round(rx2 * w / 960.0))
    y2 = min(h, round(ry2 * h / 540.0))
    if x2 - x1 < 8 or y2 - y1 < 6:
        return None
    return np.ascontiguousarray(frame[y1:y2, x1:x2, :3])


def mask_edge_arrow(patch: np.ndarray) -> np.ndarray:
    """去除紧贴 m 的荧光箭头和抗锯齿边缘，保留白字及原来的深色描边。"""
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    mask = cv2.inRange(hsv, np.array((52, 105, 185), dtype=np.uint8), _ARROW_GREEN_UPPER)
    if not cv2.countNonZero(mask):
        return patch
    cleaned = patch.copy()
    cleaned[mask != 0] = 110
    return cleaned


def preprocess_distance_patch(patch: np.ndarray) -> np.ndarray:
    """提取白色高亮距离字并统一放到适当高度，供轻量单行识别器使用。"""
    patch = mask_edge_arrow(patch)
    hsv = cv2.cvtColor(patch, cv2.COLOR_BGR2HSV)
    # 游戏距离字为高亮度低饱和白字，带深色外描边。
    white = cv2.inRange(hsv, np.array((0, 0, 175), dtype=np.uint8), np.array((180, 75, 255), dtype=np.uint8))
    if cv2.countNonZero(white) < 12:
        return patch
    canvas = np.where(white > 0, 0, 255).astype(np.uint8)
    canvas = cv2.copyMakeBorder(canvas, 6, 6, 8, 8, cv2.BORDER_CONSTANT, value=255)
    target_h = 48
    if canvas.shape[0] < target_h:
        scale = target_h / canvas.shape[0]
        canvas = cv2.resize(canvas, (max(1, round(canvas.shape[1] * scale)), target_h), interpolation=cv2.INTER_CUBIC)
    return cv2.cvtColor(canvas, cv2.COLOR_GRAY2BGR)


def _distance_candidates(patch: np.ndarray):
    # 原图保留描边。贴边箭头干扰 m 时，屏蔽箭头并裁去字行下方的空白后复读。
    yield patch
    cleaned = mask_edge_arrow(patch)
    if cleaned is not patch:
        yield cleaned[: round(len(cleaned) * 0.58)]
    yield preprocess_distance_patch(cleaned)


def make_ocr_recognizer(executor) -> Callable[[np.ndarray], tuple[str, float]]:
    """构造与 Ruby 弹药读取同风格的轻量单行 OCR 识别函数（det=False, cls=False）。"""

    def _recognize(image: np.ndarray) -> tuple[str, float]:
        ocr_factory = getattr(executor, "ocr_lib", None)
        if not callable(ocr_factory):
            return ("", 0.0)
        try:
            ocr = ocr_factory()
            if ocr is None:
                return ("", 0.0)
            result = ocr.ocr(image, det=False, cls=False)
            if not result or not result[0]:
                return ("", 0.0)
            text, confidence = result[0][0]
            return (str(text), float(confidence))
        except (ValueError, TypeError, IndexError, cv2.error):
            return ("", 0.0)

    return _recognize


def read_field_badge_readings(
    frame: np.ndarray | None,
    badges: Sequence[ShinyBadge],
    recognize: Callable[[np.ndarray], tuple[str, float]] | None = None,
    *,
    read_distance: bool = True,
    inner_margin: float = DEFAULT_INNER_MARGIN,
    min_confidence: float = MIN_OCR_CONFIDENCE,
) -> tuple[FieldBadgeReading, ...]:
    """批量解析当前帧全部野外浮标的贴边状态与米数（自动拦截重叠防串读）。"""
    field_badges = [badge for badge in badges if not badge.minimap]
    if not field_badges:
        return ()
    ambiguous_indices = find_overlapping_distance_badges(field_badges)
    readings: list[FieldBadgeReading] = []
    for idx, badge in enumerate(field_badges):
        cx_ref = badge.x + badge.width * 0.5
        cy_ref = badge.y + badge.height * 0.5
        placement, has_arrow = classify_badge_placement(badge, frame, inner_margin=inner_margin)
        ambiguous = idx in ambiguous_indices
        distance_m: int | None = None
        confidence = 0.0
        raw_text = ""

        if read_distance and not ambiguous and frame is not None and recognize is not None:
            patch = crop_distance_patch(frame, badge)
            if patch is not None:
                for candidate in _distance_candidates(patch):
                    text, conf = recognize(candidate)
                    parsed = parse_distance_text(text)
                    if parsed is not None and conf >= min_confidence:
                        distance_m = parsed
                        confidence = conf
                        raw_text = text.strip()
                        break
                    if text and not raw_text:
                        raw_text = text.strip()
                        confidence = conf

        readings.append(
            FieldBadgeReading(
                badge=badge,
                center_ref=(cx_ref, cy_ref),
                center_norm=(cx_ref / 960.0, cy_ref / 540.0),
                placement=placement,
                has_edge_arrow=has_arrow,
                distance_m=distance_m,
                distance_confidence=confidence,
                raw_text=raw_text,
                ambiguous=ambiguous,
            )
        )
    return tuple(readings)
