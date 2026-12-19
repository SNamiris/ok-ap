"""Single-frame matching of animated building sprites on the management grid and in the open book."""

import hashlib
import struct
import zlib
from collections.abc import Sequence
from dataclasses import dataclass
from functools import cache

import cv2
import numpy as np
from ok.feature.Box import Box

from src.data.home_buildings import BUILDING_DIR, BuildingTemplate, HomeBuilding
from src.image.home_items import matches_collection_preview

# The UI stretches a 112 x 112 animation cell horizontally. Coordinates are at 1080p.
_WIDTH, _HEIGHT = 124, 112
_SIZE = (_WIDTH // 2, _HEIGHT // 2)
# Bump the version when the frame preparation or binary layout changes.
_VERSION = b"HBT1"
_HEADER = struct.Struct("<4sHHH16s")  # version, width, height, sample count, source digest
_COLUMNS = (241, 588, 935, 1282)
_ROW_PITCH = 307
_GRID_TOP, _GRID_BOTTOM = 136, 924
FIRST_ROW_CENTER = 312  # NO.1 label at y=202, sprite 110 px below it.
BUILDING_GRID = (0.0880, 0.1213, 0.7995, 0.8694)


def compile_building_template(sprites: Sequence[np.ndarray]) -> tuple[BuildingTemplate, bytes]:
    """Build once at extraction time. The first image is idle, followed by every valid animation cell."""
    # 257 * 255 fits exactly in uint16. Never silently wrap color sums.
    if not 1 <= len(sprites) <= 257:
        raise ValueError(f"Unsupported building sample count: {len(sprites)}")
    source = hashlib.sha256(_VERSION)
    source.update(struct.pack("<HH", *sprites[0].shape[:2]))
    for sprite in sprites:
        if sprite.dtype != np.uint8 or sprite.shape != sprites[0].shape or sprite.shape[2:] != (4,):
            raise ValueError("Expected equally sized BGRA building sprites")
        source.update(np.ascontiguousarray(sprite))
    digest = source.digest()[:16]
    frames = np.stack([cv2.resize(f, _SIZE, interpolation=cv2.INTER_AREA) for f in sprites])
    colors = frames[..., :3].astype(np.float32)
    sums = colors.sum(axis=0).astype("<u2")
    # Moving handles, sparks and flames have high temporal variance and carry little weight.
    stable = (frames[..., 3] > 200).mean(axis=0) >= 0.85
    mask = stable.astype(np.float32) / (1 + (colors.std(axis=0).mean(axis=2) / 20) ** 2)
    header = _HEADER.pack(_VERSION, *_SIZE, len(sprites), digest)
    payload = zlib.compress(sums.tobytes() + mask.astype("<f4").tobytes())
    return BuildingTemplate(f"{digest.hex()}.bin", len(sprites) - 1), header + payload


def _blur(image):
    return cv2.GaussianBlur(image, (9, 9), 2)


@dataclass
class _Template:
    color: np.ndarray
    gray: np.ndarray
    mask: np.ndarray
    coverage: np.ndarray
    edges: np.ndarray
    kernel: np.ndarray
    weights: np.ndarray

    def verify(self, patch):
        # Compare local contrast only over the visible sprite. Cap each pixel's
        # contribution so a bright harvest bubble or a worker cannot dominate.
        delta = cv2.cvtColor(patch, cv2.COLOR_BGR2GRAY) - self.gray
        edges = self.edges + delta - _blur(delta * self.mask) / self.coverage
        agreement = 2 * edges * self.edges / (edges * edges + self.edges * self.edges + 12**2)
        error = cv2.cvtColor(cv2.absdiff(patch, self.color), cv2.COLOR_BGR2GRAY)
        color = np.maximum(0, 1 - error.astype(np.float32) / 95)
        return float((self.weights * agreement * color).sum())


def decode_building_template(ref: BuildingTemplate, data: bytes) -> _Template:
    """Restore the exact mean colors and stability weights without decoding an animation."""
    if len(data) < _HEADER.size:
        raise ValueError(f"Truncated building template: {ref.name}")
    version, w, h, count, digest = _HEADER.unpack_from(data)
    if (
        version != _VERSION
        or (w, h) != _SIZE
        or not 1 <= count <= 257
        or count != ref.frames + 1
        or ref.name != f"{digest.hex()}.bin"
    ):
        raise ValueError(f"Incompatible building template: {ref.name}")
    size = w * h * 10  # three uint16 sums and one float32 weight per pixel
    decoder = zlib.decompressobj()
    try:
        raw = decoder.decompress(memoryview(data)[_HEADER.size :], size + 1)
    except zlib.error as exc:
        raise ValueError(f"Corrupt building template: {ref.name}") from exc
    if len(raw) != size or not decoder.eof or decoder.unused_data:
        raise ValueError(f"Invalid building template length: {ref.name}")
    sums = np.frombuffer(raw, "<u2", count=w * h * 3).reshape(h, w, 3)
    mask = np.frombuffer(raw, "<f4", offset=w * h * 6).reshape(h, w)
    if sums.max() > count * 255 or not (mask.min() >= 0 and mask.max() <= 1):
        raise ValueError(f"Invalid building template values: {ref.name}")
    color = sums.astype(np.float32) / np.float32(count)
    gray = cv2.cvtColor(color, cv2.COLOR_BGR2GRAY)
    coverage = np.maximum(_blur(mask), 1e-6)
    edges = gray - _blur(gray * mask) / coverage
    kernel = edges * mask
    weights = np.abs(kernel)
    if weights.sum() < 1:
        raise ValueError("No stable building texture")
    # A zero-sum filter ignores flat backgrounds. Scale its response to 1 on the reference.
    kernel -= mask * (kernel.sum() / mask.sum())
    kernel /= (kernel * gray).sum()
    return _Template(color.astype(np.uint8), gray, mask, coverage, edges, kernel, weights / weights.sum())


@cache
def _template(ref: BuildingTemplate) -> _Template:
    return decode_building_template(ref, (BUILDING_DIR / "templates" / ref.name).read_bytes())


@cache
def _collection_rivals(building: HomeBuilding):
    refs = {b.template for b in HomeBuilding if b.collection_layout and b.template}
    return tuple(_template(ref) for ref in refs if ref != building.template)


def _offset(line, index):
    # Fit a parabola around the half-size peak to recover the subpixel shift.
    if not 0 < index < len(line) - 1:
        return 0
    a, b, c = line[index - 1 : index + 2]
    return float((c - a) / max(2 * b - a - c, 1e-6))


def _matches(frame, building, left, top, right, bottom):
    height, width = frame.shape[:2]
    x0, y0 = round(left * width / 1920), round(top * height / 1080)
    area = frame[y0 : round(bottom * height / 1080), x0 : round(right * width / 1920)]
    if area.size == 0 or not building.template:
        return
    template = _template(building.template)
    sx, sy = area.shape[1] / (right - left), area.shape[0] / (bottom - top)
    size = round(_WIDTH * sx), round(_HEIGHT * sy)
    gray = cv2.resize(
        cv2.cvtColor(area, cv2.COLOR_BGR2GRAY), ((right - left) // 2, (bottom - top) // 2), interpolation=cv2.INTER_AREA
    ).astype(np.float32)
    peaks = cv2.matchTemplate(gray, template.kernel, cv2.TM_CCORR)
    for _ in range(3):
        _, score, _, (x, y) = cv2.minMaxLoc(peaks)
        if score < 0.24:
            break
        u = (2 * x + _offset(peaks[y], x) + _SIZE[0]) * sx
        v = (2 * y + _offset(peaks[:, x], y) + _SIZE[1]) * sy
        if height < 1080:
            # One resampling pass preserves fine lines on downscaled captures.
            matrix = np.array(
                [[2 * sx, 0, u - (_SIZE[0] - 1) * sx - 0.5], [0, 2 * sy, v - (_SIZE[1] - 1) * sy - 0.5]],
                dtype=np.float32,
            )
            patch = cv2.warpAffine(area, matrix, _SIZE, flags=cv2.INTER_CUBIC | cv2.WARP_INVERSE_MAP)[:, :, :3]
        else:
            patch = cv2.getRectSubPix(area[:, :, :3], size, (u - 0.5, v - 0.5))
            patch = cv2.resize(patch, _SIZE, interpolation=cv2.INTER_AREA)
        confidence = template.verify(patch)
        # A harvest bubble or impact flash can obscure most of a small resource
        # pile. For borderline matches compare only this patch to competing
        # silhouettes, so a shared effect cannot identify both mines.
        if confidence >= 0.34 or (
            confidence >= 0.25
            and building.collection_layout
            and all(confidence > rival.verify(patch) + 0.07 for rival in _collection_rivals(building))
        ):
            yield Box(
                x0 + round(u - size[0] / 2),
                y0 + round(v - size[1] / 2),
                *size,
                name=building.value,
                confidence=confidence,
            )
        peaks[max(0, y - _SIZE[1]) : y + _SIZE[1]] = 0


def building_grid_clear(frame) -> bool:
    """The tab reappears before the book has faded out of the gap between columns 2 and 3."""
    h, w = frame.shape[:2]
    # Compare against the exposed left margin to allow for capture brightness differences.
    paper = frame[round(0.21 * h) : round(0.72 * h) : 6, :, 1]
    margin = paper[:, round(0.066 * w) : round(0.078 * w) : 4]
    gap = paper[:, round(0.427 * w) : round(0.446 * w) : 4]
    return bool(gap.size and margin.size and abs(gap.mean() - margin.mean()) < 5 and gap.std() < 5)


def find_building_cards(frame, building: HomeBuilding) -> dict[tuple[int, int], Box]:
    """Find candidate cards in every visible row. Identical sprites need a detail check."""
    cells: dict[tuple[int, int], Box] = {}
    if frame is None or not building.template:
        return cells
    for column, x in enumerate(_COLUMNS):
        for box in _matches(frame, building, x - 8, _GRID_TOP, x + _WIDTH + 16, _GRID_BOTTOM):
            row = int((box.center()[1] * 1080 / frame.shape[0] - 145) // _ROW_PITCH)
            cells.setdefault((row, column), box)
    return cells


def building_grid_origin(frame, labels: Sequence[tuple[int, Box]]) -> float | None:
    """First row's sprite centre at 1080p, possibly above the viewport."""
    height, width = frame.shape[:2]
    origins = []
    for number, label in labels:
        row, col = divmod(number - 1, len(_COLUMNS))
        x, y = label.center()
        if abs(x * 1920 / width - (_COLUMNS[col] + 16)) > 48:
            return None
        # A product can cover the target label. Any other row locates the same grid.
        origins.append(y * 1080 / height + 110 - row * _ROW_PITCH)
    if not origins or max(origins) - min(origins) > 30:
        return None
    return sum(origins) / len(origins)


def building_scroll_direction(origin: float, number: int) -> bool | None:
    """True for down, False for up. A label may be visible before its whole sprite."""
    y = origin + (number - 1) // len(_COLUMNS) * _ROW_PITCH
    if y < _GRID_TOP + _HEIGHT / 2:
        return False
    if y > _GRID_BOTTOM - _HEIGHT / 2:
        return True
    return None


def building_card_number(frame, column: int, card: Box, labels: Sequence[tuple[int, Box]]) -> int | None:
    """Bind only a sprite aligned with the numbered rows of this frame."""
    origin = building_grid_origin(frame, labels)
    if origin is None:
        return None
    distance = card.center()[1] * 1080 / frame.shape[0] - origin
    row = round(distance / _ROW_PITCH)
    if abs(distance - row * _ROW_PITCH) > 30:
        return None
    result = row * len(_COLUMNS) + column + 1
    return result if 1 <= result <= 99 else None


def matches_building_detail(frame, building: HomeBuilding) -> bool:
    """The production, equipment and collection books place the sprite in different regions."""
    if frame is None or not building.template:
        return False
    if building.equipment_layout:
        return any(_matches(frame, building, 108, 440, 292, 602))
    if building.collection_layout:
        if not any(_matches(frame, building, 322, 278, 540, 454)):
            return False
        if icon := building.preview_icon:
            return matches_collection_preview(frame, icon)
        return True
    return any(_matches(frame, building, 224, 332, 416, 490))
