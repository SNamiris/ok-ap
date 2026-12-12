"""World X/Z from the live minimap and image-based feedback for flight checkpoints."""

import math
from dataclasses import dataclass
from functools import lru_cache

import cv2
import numpy as np

from src.data.game_map import MapArea
from src.image.team_portraits import read_team_hud


def _terrain(image):
    smooth = cv2.GaussianBlur(image.astype(np.float32), (0, 0), 1.4)
    detail = smooth - cv2.GaussianBlur(smooth, (0, 0), 5)
    return np.clip(detail / np.sqrt(cv2.GaussianBlur(detail * detail, (0, 0), 7) + 1), -2, 2)


@lru_cache(maxsize=1)
def _minimap_chevrons():
    angles = np.radians(np.arange(0, 360, 2))[:, None, None]
    dy, dx = np.mgrid[-9:10, -9:10]
    forward = dx * np.sin(angles) - dy * np.cos(angles)
    side = abs(dx * np.cos(angles) + dy * np.sin(angles))
    return (forward <= 8.0 - 2.2 * side) & (forward >= -1.1 - 0.75 * side)


@lru_cache(maxsize=1)
def _cone_edge_samples():
    angles = np.radians(np.arange(360, dtype=np.float32))[:, None]
    radii = np.arange(14, 53, dtype=np.float32)
    sine, cosine = np.sin(angles), np.cos(angles)
    x, y = 68 + radii * sine, 68 - radii * cosine
    return np.hstack((x + 2 * cosine, x - 2 * cosine)), np.hstack((y + 2 * sine, y - 2 * sine))


def minimap_heading(frame, *, camera=False):
    """Clockwise from map north. The view cone follows the camera even while the body is still."""
    h, w = frame.shape[:2]
    if camera:
        crop = frame[round(55 * h / 1080) : round(192 * h / 1080), round(77 * w / 1920) : round(214 * w / 1920), :3]
        if not crop.size:
            return None
        gray = cv2.cvtColor(cv2.resize(crop, (137, 137)), cv2.COLOR_BGR2GRAY)
        samples = cv2.remap(gray, *_cone_edge_samples(), cv2.INTER_LINEAR)
        clockwise, counterclockwise = np.hsplit(samples, 2)
        edges = np.median(clockwise.astype(np.int16) - counterclockwise, axis=1)
        # Both edges of the translucent 98° cone must brighten towards its interior.
        # A single terrain edge or a competing pair cannot establish camera yaw.
        scores = np.minimum(np.roll(edges, 49), np.roll(-edges, -49))
        best = int(scores.argmax())
        if scores[best] < 8 or scores[best] - np.roll(scores, -best)[13:-12].max() < 4:
            return None
        return float(best)
    crop = frame[round(105 * h / 1080) : round(142 * h / 1080), round(127 * w / 1920) : round(164 * w / 1920), :3]
    if not crop.size:
        return None
    hsv = cv2.cvtColor(cv2.resize(crop, (37, 37)), cv2.COLOR_BGR2HSV)
    ink = cv2.inRange(hsv, np.array((8, 76, 203), dtype=np.uint8), np.array((29, 255, 255), dtype=np.uint8))
    _, labels, stats, centers = cv2.connectedComponentsWithStats(ink)
    candidates = [i for i in range(1, len(stats)) if 28 <= stats[i, 4] <= 90 and math.dist(centers[i], (18, 18)) < 4]
    if len(candidates) != 1:
        return None
    i = candidates[0]
    x, y = np.rint(centers[i]).astype(int)
    body = labels[y - 9 : y + 10, x - 9 : x + 10] == i
    shapes = _minimap_chevrons()
    intersection = (shapes & body).sum(axis=(1, 2))
    scores = intersection / (shapes.sum(axis=(1, 2)) + body.sum() - intersection)
    # The small isolated gold dot in the white tail resolves the silhouette at low resolution.
    for j in range(1, len(stats)):
        if stats[j, 4] <= 7 and 3 <= math.dist(centers[i], centers[j]) <= 7:
            dx, dy = centers[i] - centers[j]
            bearing = math.degrees(math.atan2(dx, -dy))
            scores += 0.10 * np.cos(np.radians(np.arange(0, 360, 2) - bearing))
    best = int(scores.argmax())
    if scores[best] < 0.57:
        return None
    return float(2 * best)


def party_and_minimap_visible(frame: np.ndarray | None) -> bool:
    """Confirm the world HUD from a party slot and the minimap player arrow."""
    return any(read_team_hud(frame)) and minimap_heading(frame) is not None


@lru_cache(maxsize=4)
def _atlas(area):
    reference = cv2.imread(str(area.reference), cv2.IMREAD_GRAYSCALE)
    if reference is None:
        raise FileNotFoundError(area.reference)
    return reference


class MinimapLocator:
    """Local terrain registration, with an absolute atlas fix on every observation."""

    grid_y, grid_x = np.mgrid[-68:69, -68:69].astype(np.float32)
    radius2 = grid_x**2 + grid_y**2
    mask = ((radius2 < 67**2) & (radius2 > 21**2)).astype(np.uint8)

    def __init__(self, area: MapArea, origin):
        self.area = area
        self.position = origin
        self.reference = _atlas(area)
        self.ratio = self.reference.shape[1] / area.projection.width
        self.scale = None  # atlas JPEG pixels per pixel in the normalized 1080p HUD

    def locate(self, frame, *, radius=24):
        if frame is None:
            return None
        h, w = frame.shape[:2]
        # Center of the minimap in the 1920x1080 client, with the player and outer HUD masked.
        region = frame[round(55 * h / 1080) : round(192 * h / 1080), round(77 * w / 1920) : round(214 * w / 1920)]
        if not region.size:
            return None
        query = _terrain(cv2.resize(cv2.cvtColor(region[:, :, :3], cv2.COLOR_BGR2GRAY), (137, 137)))
        if (query[self.mask != 0] ** 2).mean() < 0.10:
            return None
        default = 0.58 * self.area.projection.scale * self.ratio
        scales = [self.scale] if self.scale else default * np.geomspace(0.64, 1.55, 19)
        center = np.array(self.area.projection.world_to_pixel(*self.position)) * self.ratio - 0.5
        r = 68 + radius
        yy, xx = np.mgrid[-r : r + 1, -r : r + 1].astype(np.float32)
        best = None
        for scale in scales:
            scale = np.float32(scale)
            tile = cv2.remap(
                self.reference, xx * scale + np.float32(center[0]), yy * scale + np.float32(center[1]), cv2.INTER_LINEAR
            )
            scores = cv2.matchTemplate(_terrain(tile), query, cv2.TM_CCORR_NORMED, mask=self.mask)
            scores[~np.isfinite(scores)] = -1
            _, score, _, (x, y) = cv2.minMaxLoc(scores)
            if score < 0.36 or (best and score <= best[0]):
                continue
            # Reject ambiguous parallel roads, repeated textures and moving HUD decorations.
            other = scores.copy()
            other[max(0, y - 6) : y + 7, max(0, x - 6) : x + 7] = -1
            if score - other.max() < 0.065:
                continue
            shift = np.array([x - radius, y - radius], dtype=float)
            if 0 < x < 2 * radius and 0 < y < 2 * radius:
                for axis, (lo, hi) in enumerate(
                    ((scores[y, x - 1], scores[y, x + 1]), (scores[y - 1, x], scores[y + 1, x]))
                ):
                    curvature = 2 * score - lo - hi
                    if curvature > 1e-5:
                        shift[axis] += np.clip((hi - lo) / (2 * curvature), -0.5, 0.5)
            native = (center + shift * scale + 0.5) / self.ratio
            best = score, float(scale), tuple(map(float, self.area.projection.pixel_to_world(*native)))
        if best:
            _, self.scale, self.position = best
            return self.position
        return None


def scene_image(frame):
    # The player, companions, HUD, distance labels along the edges and UID cannot be landmarks.
    scene = cv2.resize(cv2.cvtColor(frame[:, :, :3], cv2.COLOR_BGR2GRAY), (480, 270), interpolation=cv2.INTER_AREA)
    scene[:44] = scene[232:] = 0
    scene[:, :85] = scene[:, 410:] = 0
    scene[105:, 183:297] = 0
    return scene


def encode_scene(scene):
    return cv2.imencode(".jpg", scene, [cv2.IMWRITE_JPEG_QUALITY, 85])[1].tobytes()


class Scenery:
    """Matched static landmarks measured independently of the mount or the player's input."""

    def __init__(self, image):
        self.image = image
        mask = cv2.erode((image > 0).astype(np.uint8), np.ones((9, 9), np.uint8))
        detector = cv2.SIFT.create(nfeatures=500, contrastThreshold=0.014)
        points, self.descriptors = detector.detectAndCompute(image, mask)
        self.xy = np.asarray([p.pt for p in points], dtype=np.float32).reshape(-1, 2)

    @classmethod
    def decode(cls, data):
        image = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_GRAYSCALE)
        if image is None or image.shape != (270, 480):
            raise ValueError("Invalid flight checkpoint image")
        return cls(image)

    def match(self, current):
        if min(len(self.xy), len(current.xy)) < 10:
            return None
        pairs = cv2.BFMatcher().knnMatch(self.descriptors, current.descriptors, k=2)
        hits = [m for m, n in pairs if m.distance < 0.76 * n.distance]
        # A unique landscape point gets one vote even if SIFT assigned multiple orientations.
        hits = {tuple(self.xy[m.queryIdx]): m for m in sorted(hits, key=lambda m: -m.distance)}
        hits = list(hits.values())
        if len(hits) < 9:
            return None
        ids = np.array([m.queryIdx for m in hits])
        observed = current.xy[[m.trainIdx for m in hits]]
        goal = self.xy[ids]
        _, mask = cv2.findHomography(observed, goal, cv2.RANSAC, 6.0)
        if mask is None:
            return None
        keep = mask.ravel().astype(bool)
        if keep.sum() < 9 or cv2.contourArea(cv2.convexHull(goal[keep])) < 850:
            return None
        return SceneMatch(ids[keep], goal[keep], observed[keep])


def _rotation_fields(points):
    # Small roll-free camera rotations produce these two image flow fields.
    x, y = ((points - [240, 135]) / 325.0).T
    return np.stack((np.column_stack((1 + x * x, x * y)), np.column_stack((x * y, 1 + y * y))), axis=2)


@dataclass
class SceneMatch:
    ids: np.ndarray
    goal: np.ndarray
    observed: np.ndarray

    def rotation_and_parallax(self):
        fields = _rotation_fields(self.observed)
        delta = self.goal - self.observed
        rotation = np.linalg.lstsq(fields.reshape(-1, 2), delta.ravel(), rcond=None)[0]
        residual = delta - fields @ rotation
        return rotation, float(np.quantile(np.linalg.norm(residual, axis=1), 0.70))

    def vertical_steps(self, after):
        """How many of the *observed* vertical probe displacements remain after it."""
        _, i, j = np.intersect1d(self.ids, after.ids, return_indices=True)
        if len(i) < 8:
            return None
        probe = after.observed[j] - self.observed[i]
        fields = _rotation_fields(after.observed[j]).reshape(-1, 2)

        # Project out pitch/yaw. Near and far scenery have different vertical parallax.
        def without_rotation(values):
            v = values.ravel()
            return v - fields @ np.linalg.lstsq(fields, v, rcond=None)[0]

        step = without_rotation(probe)
        target = without_rotation(after.goal[j] - after.observed[j])
        if np.linalg.norm(step) < 0.55 * math.sqrt(len(i)):
            return None
        fraction = float(step @ target / (step @ step))
        if np.median(abs(target - fraction * step)) > max(1.6, 0.65 * np.median(abs(target))):
            return None
        return fraction
