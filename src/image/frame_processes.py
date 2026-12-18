import cv2
import numpy as np


def white_icon_intensity(frame: np.ndarray) -> np.ndarray:
    """保留白色图标的抗锯齿边缘，压低暗部和彩色背景。只处理模板或对应的搜索区域。"""
    intensity = frame[:, :, :3].min(axis=2).astype(np.float32)
    return np.clip((intensity - 180) / 60, 0, 1)


def uid_rect(width: int, height: int) -> tuple[int, int, int, int]:
    """Bottom-anchored UID rectangle (x, y, width, height) shared by screenshots and annotations."""
    x1, y1, x2, y2 = 0.0849, 0.9750, 0.1553, 0.9972
    w, h = int((x2 - x1) * width), int((y2 - y1) * height)
    return int(x1 * width), height - h, w, h


def local_contrast_map(frame: np.ndarray) -> np.ndarray:
    """取 3×3 邻域内各颜色通道的最大极差，得到单通道花纹轮廓图。"""
    gradient = cv2.morphologyEx(frame[:, :, :3], cv2.MORPH_GRADIENT, np.ones((3, 3), np.uint8))
    return gradient.max(axis=2)


def isolate_by_hsv_ranges(frame, ranges, invert=True, kernel_size=2):
    """
    通用 HSV 颜色提取器

    :param frame: BGR 图像
    :param ranges: [
        ((h1,s1,v1), (h2,s2,v2)),
        ((...), (...)),
    ]
    :param invert: 是否反转（默认 True）
    :param kernel_size: 形态学核大小（默认 2）
    """

    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)

    combined_mask = np.zeros(hsv.shape[:2], dtype=np.uint8)

    for lower, upper in ranges:
        lower_np = np.array(lower, dtype=np.uint8)
        upper_np = np.array(upper, dtype=np.uint8)

        mask = cv2.inRange(hsv, lower_np, upper_np)

        combined_mask = cv2.bitwise_or(combined_mask, mask)

    # ===== 形态学 =====
    if kernel_size > 0:
        kernel = np.ones((kernel_size, kernel_size), np.uint8)
        combined_mask = cv2.morphologyEx(combined_mask, cv2.MORPH_CLOSE, kernel)

    # ===== 默认反转 =====
    if invert:
        combined_mask = cv2.bitwise_not(combined_mask)

    return cv2.cvtColor(combined_mask, cv2.COLOR_GRAY2BGR)


def make_hsv_isolator(ranges, invert=True, kernel_size=2):
    """返回一个可直接调用的 HSV 过滤函数"""
    return lambda frame: isolate_by_hsv_ranges(
        frame,
        ranges,
        invert=invert,
        kernel_size=kernel_size,
    )
