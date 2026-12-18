"""Find complete shiny badges. The two views share a single shape classifier."""

from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import cv2
import numpy as np

from src.image.shiny_views import MAP_SIZE

_DATA = Path(__file__).resolve().parents[2] / "assets/data"
VERIFIER = _DATA / "shiny_verifier.npz"
_OPPONENT = np.array([[1, -1, 0], [1, 0, -1], [0.5, 0, 0]], dtype=np.float32)
_WINDOW = np.ones((7, 7), np.uint8)
_PURPLE = np.array([[108, 18, 155], [150, 174, 255]], dtype=np.uint8)
_GOLD = np.array([[4, 22, 145], [40, 240, 255]], dtype=np.uint8)


@dataclass(frozen=True)
class Candidate:
    x: int
    y: int
    similarity: float
    scale: float = 1.0

    def bounds(self, minimap):
        width, height = (25, 27) if minimap else (19, 21)
        x, y = self.x + 0.5, self.y + 0.5
        dx, dy = width * self.scale / 2, height * self.scale / 2
        return x - dx, y - dy, x + dx, y + dy


def _opponent(image):
    return cv2.transform(image.astype(np.float32), _OPPONENT)


@lru_cache(maxsize=2)
def _profile(minimap):
    with np.load(_DATA / "shiny_profiles.npz", allow_pickle=False) as data:
        badge = data["minimap" if minimap else "field"]
    # Locate by the interior. Background and distance text must not move the peak.
    core = badge[4:-4, 5:-5] if minimap else badge[3:-3, 4:-4]
    model = _opponent(core)
    bg, br, _ = model.transpose(2, 0, 1)
    blue = (br > 55) & (bg > 38)
    pink = (bg - br > 15) & (br < 46) & (br > -24)
    foot = (br < -45) & (np.arange(len(br))[:, None] >= len(br) * 2 // 3)
    masks = np.array([part / part.sum() for part in (blue, pink, foot)], dtype=np.float32)
    return model, masks


def _regions(image):
    """Find patches with a blue-purple body and warm pixels below it at half resolution."""
    h, w = image.shape[:2]
    small = cv2.resize(image, ((w + 1) // 2, (h + 1) // 2), interpolation=cv2.INTER_AREA)
    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    purple = cv2.inRange(hsv, _PURPLE[0], _PURPLE[1])
    gold = cv2.inRange(hsv, _GOLD[0], _GOLD[1])
    # The foot can be only one pixel high after downsampling.
    warm = cv2.dilate(gold, _WINDOW, anchor=(3, 0))
    density = cv2.boxFilter(purple, cv2.CV_16U, (6, 6), normalize=False, borderType=cv2.BORDER_CONSTANT)
    mask = (density >= 8 * 255).astype(np.uint8) & warm
    for contour in cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)[0]:
        yield tuple(n * 2 for n in cv2.boundingRect(contour))


def _inside_map(image, x, y):
    return image.shape[:2] != (MAP_SIZE, MAP_SIZE) or (x - 128) ** 2 + (y - 123) ** 2 <= 94**2


def colour_peaks(image, minimap, cutoff):
    """Return core peaks in native view coordinates, including hard negatives when mining."""
    model, _ = _profile(minimap)
    h, w = model.shape[:2]
    ry, rx = h // 2, w // 2
    seen = set()
    for x, y, width, height in _regions(image):
        left, top = max(0, x - rx - 4), max(0, y - ry - 4)
        patch = image[top : y + height + ry + 4, left : x + width + rx + 4]
        if patch.shape[0] < h or patch.shape[1] < w:
            continue
        response = cv2.matchTemplate(_opponent(patch), model, cv2.TM_CCOEFF_NORMED)
        if cv2.minMaxLoc(response)[1] < cutoff:
            continue
        peaks = (response >= cutoff) & (response == cv2.dilate(response, _WINDOW))
        for i, j in zip(*np.nonzero(peaks), strict=True):
            cx, cy = left + int(j) + rx, top + int(i) + ry
            if minimap and not _inside_map(image, cx, cy):
                continue
            if (cx, cy) not in seen:
                seen.add((cx, cy))
                yield Candidate(cx, cy, float(response[i, j]))


def chip_at(image, peak):
    side = round(33 * peak.scale) | 1
    crop = cv2.getRectSubPix(image, (side, side), (peak.x, peak.y))
    return crop if side == 33 else cv2.resize(crop, (33, 33), interpolation=cv2.INTER_AREA)


@lru_cache(maxsize=2)
def _larger_cores(minimap):
    core = _profile(minimap)[0]
    h, w = core.shape[:2]
    scales = (1.25,) if minimap else (1.25, 1.5, 1.75)
    return [(scale, cv2.resize(core, (round(w * scale) | 1, round(h * scale) | 1))) for scale in scales]


def _align(image, peak, minimap):
    """Choose one size for the same centre before checking the whole badge."""
    if peak.similarity >= 0.86:
        return peak
    patch = _opponent(chip_at(image, peak))
    best = peak
    for scale, core in _larger_cores(minimap):
        response = cv2.matchTemplate(patch, core, cv2.TM_CCOEFF_NORMED)
        _, score, _, (u, v) = cv2.minMaxLoc(response)
        if score < max(0.90, peak.similarity + 0.08, best.similarity):
            continue
        dx, dy = u - response.shape[1] // 2, v - response.shape[0] // 2
        if max(abs(dx), abs(dy)) <= 4:
            best = Candidate(peak.x + dx, peak.y + dy, score, scale)
    return best


def descriptors(chips, minimap):
    """Share signed colour gradients in badge coordinates across both resolutions."""
    w, h = (8, 10) if minimap else (6, 8)
    patches = chips[:, 16 - h : 17 + h, 16 - w : 17 + w]
    pixels = np.stack([cv2.resize(p, (13, 17), interpolation=cv2.INTER_AREA) for p in patches])
    b, g, r = pixels.astype(np.float32).transpose(3, 0, 1, 2)
    values = np.stack((b - g, b - r, 0.65 * (b - 160)), axis=-1)
    values = np.clip(values / 85, -1.2, 1.2)
    dx = values[:, 1:-1, 2:] - values[:, 1:-1, :-2]
    dy = values[:, 2:, 1:-1] - values[:, :-2, 1:-1]
    # Limit the influence of background edges while retaining their polarity.
    interior = values[:, 1:-1, 1:-1]
    return np.concatenate(
        [a.reshape(len(chips), -1) for a in (interior, np.clip(dx, -1, 1), np.clip(dy, -1, 1))], axis=1
    )


@lru_cache(maxsize=1)
def _verifier():
    with np.load(VERIFIER, allow_pickle=False) as data:
        return data["weights"], float(data["bias"])


def _complete(chips, minimap, verifier=None):
    """All parts must be present at the same alignment. No partial or alternate matches."""
    model, masks = _profile(minimap)
    h, w = model.shape[:2]
    core = chips[:, 16 - h // 2 : 17 + h // 2, 16 - w // 2 : 17 + w // 2].astype(np.float32)
    b, g, r = core.transpose(3, 0, 1, 2)
    # Test the location of the colours pixel by pixel. A gold ring around a
    # purple dot can match all three mean colours despite covering both ears.
    delta = np.stack((b - g, b - r, b * 0.5), axis=-1) - model
    if minimap:
        # A pulse can tint the whole map icon. Correct only a small uniform
        # cast, leaving local changes from the moving ring in the residual.
        delta -= np.clip(delta.mean(axis=(1, 2), keepdims=True), -16, 16)
    support = np.exp(-np.square(delta).sum(axis=3) / (2 * 40**2))
    blue, pink, foot = np.einsum("nhw,khw->kn", support, masks)
    separation = np.einsum("nhw,hw->n", b - r, masks[0] - masks[1])
    # Channel differences alone also match dark patches of a similar hue.
    body_light = np.einsum("nhw,hw->n", b, masks[0])
    foot_light = np.einsum("nhw,hw->n", r, masks[2])
    weights, bias = _verifier() if verifier is None else verifier
    margin = descriptors(chips, minimap) @ weights + bias
    # The narrow foot varies more than the two broad patches after resampling.
    parts = (blue >= 0.40) & (pink >= 0.40) & (foot >= 0.20)
    parts &= (body_light >= 190) & (foot_light >= 160)
    if minimap:
        # Check the actual left ear before tint correction. A ring can leave
        # the blue centre intact while replacing the top of the ear with gold.
        parts &= (b - r)[:, :5, :6].mean(axis=(1, 2)) >= 12
    return parts & (support.mean(axis=(1, 2)) >= 0.50) & (separation >= 24) & (margin >= 0.5)


def candidates(image, minimap, *, verifier=None, preserve_overlaps=False):
    height, width = image.shape[:2]
    peaks = []
    for peak in colour_peaks(image, minimap, cutoff=0.80 if minimap else 0.72):
        p = _align(image, peak, minimap)
        if minimap and not _inside_map(image, p.x, p.y):
            continue
        left, top, right, bottom = p.bounds(minimap)
        if left >= 0 and top >= 0 and right <= width and bottom <= height:
            peaks.append(p)
    if not peaks:
        return []
    chips = np.stack([chip_at(image, peak) for peak in peaks])
    complete = _complete(chips, minimap, verifier)
    if preserve_overlaps and not minimap:
        # Patrol OCR must reject text shared by overlapping badges. Suppressing
        # the weaker peak would make an ambiguous distance look trustworthy.
        return [peaks[i] for i in np.flatnonzero(complete)]
    # One response per footprint. Never search for secondary parts inside it.
    hits, occupied = [], []
    for i in sorted(np.flatnonzero(complete), key=lambda i: -peaks[i].similarity):
        p = peaks[i]
        left, top, right, bottom = p.bounds(minimap)
        if all(right <= x1 or bottom <= y1 or left >= x2 or top >= y2 for x1, y1, x2, y2 in occupied):
            hits.append(p)
            occupied.append((left, top, right, bottom))
    return hits
