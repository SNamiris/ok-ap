"""帧稳定性度量：imagehash(phash/dhash) 与 skimage(ssim) 的 numpy/cv2 等价实现。

仅依赖 numpy 与 opencv，避免为单一功能引入 scipy/scikit-image 传递依赖树
（scipy+pywavelets+networkx 等，安装体积约 160MB）。

- perceptual_hash: 对应 imagehash.phash / imagehash.dhash
- hamming_distance: 对应 ImageHash.__sub__（不同比特数）
- ssim_score: 对应 skimage.metrics.structural_similarity（灰度图，高斯窗）
"""

from typing import Union

import cv2
import numpy as np

ArrayLike = Union[np.ndarray, "cv2.Mat"]


def _to_gray(img: ArrayLike) -> np.ndarray:
    if img.ndim == 3:
        if img.shape[2] == 4:
            img = cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
        return cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)
    return img


def _bits_to_int(bits: np.ndarray) -> int:
    value = 0
    for bit in bits.flatten():
        value = (value << 1) | int(bit)
    return value


def _dct_hash(gray_small: np.ndarray, hash_size: int) -> int:
    """DCT 低频块中值二值化（phash 核心）。"""
    dct = np.asarray(cv2.dct(gray_small.astype(np.float32)), dtype=np.float32)
    low_freq = dct[:hash_size, :hash_size].flatten()
    median = np.median(low_freq)
    return _bits_to_int(low_freq > median)


def perceptual_hash(img: ArrayLike, method: str = "phash", hash_size: int = 8) -> int:
    """计算感知哈希整数。

    method="phash": 32x32 DCT 左上 8x8 中值哈希（与 imagehash.phash 一致）。
    method="dhash": 相邻像素梯度哈希（与 imagehash.dhash 一致）。
    """
    gray = _to_gray(img)
    if method == "phash":
        size = hash_size * 4
        small = cv2.resize(gray, (size, size), interpolation=cv2.INTER_AREA)
        return _dct_hash(small, hash_size)
    if method == "dhash":
        small = cv2.resize(gray, (hash_size + 1, hash_size), interpolation=cv2.INTER_AREA)
        diff = small[:, 1:] > small[:, :-1]
        return _bits_to_int(diff.astype(np.uint8))
    raise ValueError(f"Unknown method {method}")


def hamming_distance(h1: int, h2: int) -> int:
    """两个哈希整数的汉明距离。"""
    return (h1 ^ h2).bit_count()


def stability_sample(img: ArrayLike, *, target_side: int = 80) -> np.ndarray:
    """按比例下采样供帧稳定性比对，忽略透明通道并兼容不同分辨率。"""
    h, w = img.shape[:2]
    if h == 0 or w == 0:
        return np.empty((0, 0), dtype=np.uint8)
    step = max(1, min(h, w) // max(1, target_side))
    sampled = img[::step, ::step, :3] if img.ndim == 3 and img.shape[2] >= 3 else img[::step, ::step]
    # 截图后端可能复用缓冲区，步长为 1 时也要保留当时的像素。
    return sampled.copy()


def changed_pixel_ratio(a: ArrayLike, b: ArrayLike, *, pixel_threshold: float = 8.0) -> float:
    """两帧区域中单像素通道均值差超过阈值的像素占比（0~1）。

    相比整图均值差和 pHash，能同时忽略视频压缩微噪与局部角色/建筑动效，
    对整页列表 1~2 px 以上的滚动或弹性回弹位移仍保持高区分度。
    """
    if a.shape != b.shape:
        return 1.0
    if a.size == 0:
        return 0.0
    diff = cv2.absdiff(a, b)
    per_pixel = diff.mean(axis=2) if diff.ndim == 3 else diff
    return float((per_pixel > pixel_threshold).mean())


class RegionSettle:
    """跟踪滚轮后列表区域的停稳状态与触边弹性回弹。

    - 相对固定基准持续 ``settle_seconds`` 未再变化才视为停稳；
    - 尚未观测到明显位移时至少等待 ``min_wait``，防止云游戏或慢帧延迟被误判为静止；
    - 过程帧相对滚前大幅偏离、停稳后又大幅弹回原位时判定为弹性回弹，可证明滚轮未被吞。
    """

    def __init__(
        self,
        before: ArrayLike,
        started_at: float,
        *,
        settle_seconds: float = 0.18,
        min_wait: float = 0.36,
        max_settle_ratio: float = 0.02,
        min_bounce_ratio: float = 0.12,
        max_settle_mean: float | None = None,
    ) -> None:
        self.before = np.ascontiguousarray(before)
        self.started_at = started_at
        self.settle_seconds = settle_seconds
        self.min_wait = min_wait
        self.max_settle_ratio = max_settle_ratio
        self.min_bounce_ratio = min_bounce_ratio
        self.max_settle_mean = max_settle_mean
        self._baseline: np.ndarray | None = None
        self._stable_since = started_at
        self._peak: np.ndarray | None = None
        self._peak_delta = 0.0

    def reset_baseline(self) -> None:
        """空帧或离开目标页后重置停稳计时，避免跨遮挡间隔误判静止。"""
        self._baseline = None

    def update(self, sample: ArrayLike, now: float) -> bool:
        """喂入一帧区域样本；停稳返回 True，否则返回 False。"""
        delta = changed_pixel_ratio(self.before, sample)
        if delta > self._peak_delta:
            self._peak_delta = delta
            self._peak = np.ascontiguousarray(sample)
        if self._baseline is None or self._baseline.shape != sample.shape:
            unstable = True
        elif self.max_settle_mean is not None:
            unstable = float(cv2.absdiff(self._baseline, sample).mean()) >= self.max_settle_mean
        else:
            unstable = changed_pixel_ratio(self._baseline, sample) >= self.max_settle_ratio
        if unstable:
            self._baseline = np.ascontiguousarray(sample)
            self._stable_since = now
            return False
        if now - self._stable_since < self.settle_seconds:
            return False
        return self._peak_delta >= self.min_bounce_ratio or now - self.started_at >= self.min_wait

    def bounced(self, settled: ArrayLike) -> bool:
        """滚后曾偏离滚前画面且停稳后弹回滚前位置，排除单向渐入、悬停高亮与正常翻页。"""
        if self._peak is None or self._peak_delta < self.min_bounce_ratio:
            return False
        settled_delta = changed_pixel_ratio(self.before, settled)
        return (
            settled_delta < self.min_bounce_ratio
            and self._peak_delta - settled_delta >= self.min_bounce_ratio
            and changed_pixel_ratio(self._peak, settled) >= self.min_bounce_ratio
        )


def _gaussian_blur(img: np.ndarray, sigma: float) -> np.ndarray:
    ksize = int(2 * round(3 * sigma) + 1)
    return cv2.GaussianBlur(img, (ksize, ksize), sigmaX=sigma, borderType=cv2.BORDER_REPLICATE)


def ssim_score(img1: ArrayLike, img2: ArrayLike) -> float:
    """灰度图 SSIM（Wang et al. 高斯窗 σ=1.5, K1=0.01, K2=0.03）。

    与 skimage.metrics.structural_similarity 默认参数（均匀 7x7 窗）略有差异，
    但对「界面是否稳定」的判定语义一致。
    """
    a = _to_gray(img1).astype(np.float64)
    b = _to_gray(img2).astype(np.float64)
    if a.shape != b.shape:
        raise ValueError("ssim inputs must have the same shape")

    C1 = (0.01 * 255) ** 2
    C2 = (0.03 * 255) ** 2

    mu_a = _gaussian_blur(a, 1.5)
    mu_b = _gaussian_blur(b, 1.5)
    mu_aa, mu_bb, mu_ab = mu_a * mu_a, mu_b * mu_b, mu_a * mu_b

    sigma_aa = _gaussian_blur(a * a, 1.5) - mu_aa
    sigma_bb = _gaussian_blur(b * b, 1.5) - mu_bb
    sigma_ab = _gaussian_blur(a * b, 1.5) - mu_ab

    num = (2 * mu_ab + C1) * (2 * sigma_ab + C2)
    den = (mu_aa + mu_bb + C1) * (sigma_aa + sigma_bb + C2)
    return float(np.mean(num / den))
