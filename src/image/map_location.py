"""Register visible terrain to the regional atlas and measure the player's gold arrow."""

import math
from dataclasses import dataclass
from functools import cache

import cv2
import numpy as np

from src.data.game_map import MapArea, map_catalog


@dataclass(frozen=True, slots=True)
class MapView:
    area: MapArea
    scale: float  # Native map pixels per screen pixel.
    left: float
    top: float
    inliers: int
    residual_px: float  # Median landmark error in screen pixels.

    def screen_to_map(self, x: float, y: float) -> tuple[float, float]:
        return self.left + x * self.scale, self.top + y * self.scale

    def map_to_screen(self, x: float, y: float) -> tuple[float, float]:
        return (x - self.left) / self.scale, (y - self.top) / self.scale


@dataclass(frozen=True, slots=True)
class PlayerPosition:
    area_id: int
    map_name: str
    x: float
    z: float
    pixel: tuple[float, float]
    heading_deg: float  # World yaw, +Z = 0, +X = 90.
    map_heading_deg: float  # Clockwise from the top of the displayed map.
    inliers: int
    residual_px: float


def _features(grey, limit, mask=None):
    detector = cv2.SIFT.create(nfeatures=limit, contrastThreshold=0.015, enable_precise_upscale=True)
    mask_array = np.empty(0, dtype=np.uint8) if mask is None else mask
    points, descriptors = detector.detectAndCompute(grey, mask_array)
    return np.asarray([point.pt for point in points], dtype=np.float32), descriptors


@cache
def _reference(area: MapArea):
    grey = cv2.imread(str(area.reference), cv2.IMREAD_GRAYSCALE)
    if grey is None:
        raise FileNotFoundError(area.reference)
    points, descriptors = _features(grey, 8000)
    # Keep the KD-tree in memory between frames. A cold install only needs the small JPEG.
    matcher = cv2.FlannBasedMatcher({"algorithm": 1, "trees": 4}, {"checks": 48})
    if descriptors is not None:
        matcher.add([descriptors])
        matcher.train()
    dimensions = np.array([area.projection.width, area.projection.height])
    points = (points.reshape(-1, 2) + 0.5) * dimensions / grey.shape[1::-1]
    return points, matcher


def _fit_view(area, query, descriptors, size, downsample):
    atlas, matcher = _reference(area)
    if len(atlas) < 2:
        return None
    pairs = matcher.knnMatch(descriptors, k=2)
    matches = [m for m, n in pairs if m.distance < 0.74 * n.distance]
    # Multiple SIFT orientations at one landmark must only cast one vote.
    unique = {
        tuple(atlas[m.trainIdx]): query[m.queryIdx] for m in sorted(matches, key=lambda m: m.distance, reverse=True)
    }
    if len(unique) < 12:
        return None
    source = np.asarray(list(unique.values()), dtype=np.float32)
    target = np.asarray(list(unique), dtype=np.float32)
    affine, mask = cv2.estimateAffinePartial2D(target, source, ransacReprojThreshold=1.8, maxIters=1500)
    if affine is None or mask is None:
        return None
    if affine[0, 0] <= 0 or abs(affine[1, 0]) > 0.012 * affine[0, 0]:
        return None  # The region view pans and zooms but does not rotate with the camera.
    keep = mask.ravel().astype(bool)
    source, target = source[keep], target[keep]
    if len(source) < 12 or cv2.contourArea(cv2.convexHull(source)) < 0.015 * size[0] * size[1]:
        return None
    # Refit just the three degrees of freedom the UI actually has.
    src = source.astype(np.float64) + 0.5
    dst = target.astype(np.float64)
    centered = src - src.mean(axis=0)
    scale = float(np.sum(centered * (dst - dst.mean(axis=0))) / np.sum(centered**2))
    offset = np.median(dst - src * scale, axis=0)
    err = float(np.median(np.linalg.norm((dst - offset) / scale - src, axis=1)))
    if err > 0.85:
        return None
    return MapView(area, scale * downsample, *map(float, offset), len(source), err / downsample)


def locate_map_view(frame, area: MapArea | None = None) -> MapView | None:
    """Estimate scale and translation from visible terrain, rejecting ambiguous or obscured views."""
    width = frame.shape[1]
    factor = min(1.0, 960 / width)
    grey = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    grey = cv2.resize(grey, None, fx=factor, fy=factor, interpolation=cv2.INTER_AREA)
    h, w = grey.shape
    mask = np.zeros_like(grey)
    mask[round(h * 0.07) : round(h * 0.91), round(w * 0.02) : round(w * 0.94)] = 255
    query, descriptors = _features(grey, 4000, mask)
    if descriptors is None:
        return None
    areas = [area] if area is not None else map_catalog().values()
    views = sorted(
        (v for a in areas if (v := _fit_view(a, query, descriptors, (w, h), factor))),
        key=lambda v: v.inliers,
        reverse=True,
    )
    if not views or (len(views) > 1 and views[0].inliers < 2 * views[1].inliers):
        return None
    return views[0]


@cache
def _arrow_shapes():
    # The bright core has two rear fins with a notch between them. The notch disambiguates yaw.
    angles = np.deg2rad(np.arange(360))
    dy, dx = np.mgrid[-19:20, -19:20]
    along = np.sin(angles)[:, None, None] * dx - np.cos(angles)[:, None, None] * dy
    across = abs(np.cos(angles)[:, None, None] * dx + np.sin(angles)[:, None, None] * dy)
    return (along <= 16 - 2.12 * across) & (along >= -2.2 - 0.64 * across) & (across <= 11.7)


def _on_recenter_button(value, x, y, unit):
    # Outside the viewport the same arrow is painted on a dark circular button.
    # Compare the disk with the terrain just beyond its rim around its circumference.
    h, w = value.shape
    margin = min(x, y, w - 1 - x, h - 1 - y)
    if not 47 * unit <= margin <= 155 * unit:
        return False
    angles = np.arange(32) * (2 * np.pi / 32)
    radii = np.array([27, 31, 44, 47])[:, None] * unit
    rows = np.rint(y + radii * np.sin(angles)).astype(int)
    cols = np.rint(x + radii * np.cos(angles)).astype(int)
    inner, outer = np.split(value[rows, cols].astype(np.float32), 2)
    return np.count_nonzero(outer.mean(axis=0) - inner.mean(axis=0) > 12) >= 23


def player_arrow(frame, *, offscreen=False) -> tuple[float, float, float] | None:
    """Locate the player's map arrow, or its edge button when offscreen is requested."""
    h, w = frame.shape[:2]
    unit = h / 1080
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    gold = cv2.inRange(hsv, np.array((12, 55, 234), dtype=np.uint8), np.array((28, 255, 255), dtype=np.uint8))
    count, labels, stats, centroids = cv2.connectedComponentsWithStats(gold)
    candidates = []
    shapes = _arrow_shapes()
    angles = np.deg2rad(np.arange(360))
    dark = cv2.erode(hsv[:, :, 2], np.ones((3, 3), np.uint8))
    for index in range(1, count):
        _, _, bw, bh, area = stats[index]
        if not (145 * unit**2 <= area <= 315 * unit**2 and 17 * unit <= min(bw, bh) <= max(bw, bh) <= 36 * unit):
            continue
        cx, cy = centroids[index]
        radius = round(19 * unit)
        x, y = round(cx), round(cy)
        if min(x, y) < radius or x + radius >= w or y + radius >= h:
            continue
        block = labels[y - radius : y + radius + 1, x - radius : x + radius + 1]
        component = cv2.resize((block == index).astype(np.uint8), (39, 39), interpolation=cv2.INTER_NEAREST).astype(
            bool
        )
        intersection = (shapes & component).sum(axis=(1, 2))
        scores = intersection / (shapes.sum(axis=(1, 2)) + component.sum() - intersection)
        # The dark diamond lies ten pixels behind the pivot. Use it to resolve nearly
        # equilateral silhouettes, including frames with the animated gold halo.
        tail_x = np.rint(cx - 10 * unit * np.sin(angles)).astype(int)
        tail_y = np.rint(cy + 10 * unit * np.cos(angles)).astype(int)
        scores[dark[tail_y, tail_x] > 195] = 0
        yaw = int(scores.argmax())
        if scores[yaw] < 0.60:
            continue
        theta = math.radians(yaw)
        sx, sy = round(cx - 10 * unit * math.sin(theta)), round(cy + 10 * unit * math.cos(theta))
        # Dark central diamond surrounded by pale pixels distinguishes the arrow from gold map icons.
        r = max(2, round(5 * unit))
        tail = hsv[sy - r : sy + r + 1, sx - r : sx + r + 1]
        if (
            not np.any(tail[:, :, 2] < 170)
            or np.count_nonzero((tail[:, :, 1] < 70) & (tail[:, :, 2] > 215)) < 3 * unit**2
        ):
            continue
        # The gold centroid sits one pixel forward and a third of a pixel right of the
        # pivot at 1080p (measured against clamped and centered maps at known spawns).
        px = cx + 0.5 - unit * (math.sin(theta) + 0.34 * math.cos(theta))
        py = cy + 0.5 + unit * (math.cos(theta) - 0.34 * math.sin(theta))
        if _on_recenter_button(hsv[:, :, 2], x, y, unit) == offscreen:
            candidates.append((float(px), float(py), float(yaw)))
    return candidates[0] if len(candidates) == 1 else None


def locate_player(frame, view: MapView | None = None, *, recentered: bool = False) -> PlayerPosition | None:
    arrow = player_arrow(frame)
    if arrow is None:
        return None
    if view is None:
        view = locate_map_view(frame)
    if view is None:
        return None
    sx, sy, yaw = arrow
    h, w = frame.shape[:2]
    if recentered and math.hypot(sx - w / 2, sy - h / 2) <= 0.6 * h / 1080:
        sx, sy = w / 2, h / 2
    pixel = view.screen_to_map(sx, sy)
    proj = view.area.projection
    if not (0 <= pixel[0] < proj.width and 0 <= pixel[1] < proj.height):
        return None
    x, z = proj.pixel_to_world(*pixel)
    return PlayerPosition(
        view.area.id, view.area.name, x, z, pixel, (yaw - proj.rotation_deg) % 360, yaw, view.inliers, view.residual_px
    )
