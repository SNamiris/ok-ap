"""One immutable GUI snapshot per update. Only the executor writes the track and report."""

import json
import math
from dataclasses import asdict, dataclass
from datetime import datetime
from io import BytesIO
from pathlib import Path
from uuid import uuid4

from PIL import Image, ImageDraw, ImageFont, ImageOps

from src.core.user_data import REPORTS_DIR
from src.data.game_map import map_catalog
from src.data.map_images import cached_map
from src.patrol.store import Patrol
from src.workshop.store import atomic_write

DONE = "#40e39c"
CURRENT = "#ffad39"
PENDING = "#c9e2ff"
PLAYER = "#12dfff"
SHINY = "#ffe04d"
SIGHTING = "#ff94da"
INK = "#112234"


@dataclass(frozen=True)
class Discovery:
    xz: tuple[float, float]
    source: str
    segment: int
    seconds: float
    area_id: int | None = None
    subroute: int = 0


@dataclass(frozen=True)
class Progress:
    plan: Patrol
    state: str
    segment: int | None
    completed: frozenset[int]
    position: tuple[float, float] | None
    discoveries: tuple[Discovery, ...]
    remaining: float | None
    report: Path | None = None
    error: str = ""
    subroute: int | None = None


def marker_position(locator, x, y):
    # Detector coordinates are the right ear in a 960x540 view. The HUD registration
    # uses a 137px square centered at (145,123) in a 1920x1080 client.
    dx, dy = 2 * (x - 2.6) - 145, 2 * (y + 1.3) - 123
    if math.hypot(dx, dy) > 68 or not locator.scale:
        return locator.position, "sighting"
    projection = locator.area.projection
    px, py = projection.world_to_pixel(*locator.position)
    scale = locator.scale / locator.ratio
    x, y = px + dx * scale, py + dy * scale
    if not (0 <= x < projection.width and 0 <= y < projection.height):
        return locator.position, "sighting"
    return projection.pixel_to_world(x, y), "minimap"


class Discoveries:
    def __init__(self):
        self.items = []
        self.last_seen = {}

    def add(self, xz, source, segment, seconds, *, area_id=None, subroute=0):
        """Merge repeated HUD frames and refine a recent field sighting when its map icon appears."""
        nearest = None
        for index, item in enumerate(self.items):
            if item.area_id != area_id:
                continue
            distance = math.dist(item.xz, xz)
            recent = seconds - self.last_seen[index] < 4
            if item.source == source == "minimap":
                match = distance <= 7
            elif item.source == source:
                match = distance <= 10 or recent
            else:
                match = recent and distance < 65
            if match and (nearest is None or distance < nearest[0]):
                nearest = distance, index
        found = Discovery(tuple(xz), source, segment, round(seconds, 2), area_id, subroute)
        if nearest is None:
            self.last_seen[len(self.items)] = seconds
            self.items.append(found)
            return found
        index = nearest[1]
        self.last_seen[index] = seconds
        if source == "minimap" and self.items[index].source == "sighting":
            self.items[index] = found
            return found
        return None


def terrain(area):
    with Image.open(area.reference) as reference:
        return ImageOps.colorize(reference.convert("L"), "#142d40", "#e7e8bb", "#587d6a")


def _active_area_id(plan, progress):
    if not progress:
        return None
    if progress.subroute is not None and 0 <= progress.subroute < len(plan.subroutes):
        return plan.subroutes[progress.subroute].area_id
    if progress.segment is not None and 0 <= progress.segment < len(plan.points):
        sub_index, _ = plan.subroute_of(progress.segment)
        return plan.subroutes[sub_index].area_id
    return plan.area_id


def area_map_image(plan, area_id, *, progress=None, tracks=(), size=(1920, 1080)):
    """Render all subroutes, tracks and discoveries belonging to one map area."""
    area = map_catalog()[area_id]
    projection = area.projection
    discoveries = progress.discoveries if progress else ()
    area_subs = []
    offset = 0
    for sub_index, sub in enumerate(plan.subroutes):
        if sub.area_id == area_id:
            area_subs.append((sub_index, offset, sub))
        offset += len(sub.points)
    area_tracks = [pts for a_id, pts in tracks if a_id == area_id and pts]
    area_discoveries = [(i, d) for i, d in enumerate(discoveries, 1) if d.area_id in (None, area_id)]
    extent = [
        *(pt for _, _, sub in area_subs for pt in sub.path),
        *(pt for pts in area_tracks for pt in pts),
        *(d.xz for _, d in area_discoveries),
    ]
    if progress and progress.position and _active_area_id(plan, progress) == area_id:
        extent.append(progress.position)
    xs, ys = zip(*(projection.world_to_pixel(*p) for p in extent), strict=True)
    width, height = size
    margin_x = min(140, max(48, width // 6))
    margin_y = min(140, max(48, height // 5))
    scale = max(
        (max(xs) - min(xs)) / max(1, width - margin_x),
        (max(ys) - min(ys)) / max(1, height - margin_y),
        45 * projection.scale / height,
    )
    left = (min(xs) + max(xs) - width * scale) / 2
    top = (min(ys) + max(ys) - height * scale) / 2

    def screen(xz):
        x, y = projection.world_to_pixel(*xz)
        return round((x - left) / scale), round((y - top) / scale)

    base = cached_map(area) or terrain(area)
    sx, sy = base.width / projection.width, base.height / projection.height
    image = base.transform(
        size,
        Image.Transform.AFFINE,
        (sx * scale, 0, sx * left, 0, sy * scale, sy * top),
        Image.Resampling.BICUBIC,
        fillcolor=INK,
    )
    draw = ImageDraw.Draw(image)
    k = max(0.55, min(1.0, width / 1920, height / 1080))
    font = ImageFont.load_default(size=max(12, round(22 * k)))
    outline_w = max(5, round(10 * k))
    line_w = max(3, round(6 * k))
    dot_r = max(11, round(18 * k))
    track_w = max(2, round(3 * k))
    multi = len(plan.subroutes) > 1
    for _, base_offset, sub in area_subs:
        coords = list(map(screen, sub.path))
        for local_i, end in enumerate(coords[1:]):
            global_i = base_offset + local_i
            color = PENDING
            if progress:
                if global_i in progress.completed:
                    color = DONE
                elif global_i == progress.segment:
                    color = CURRENT
            draw.line([coords[local_i], end], INK, width=outline_w)
            draw.line([coords[local_i], end], color, width=line_w)
    for pts in area_tracks:
        if len(pts) > 1:
            draw.line(list(map(screen, pts)), PLAYER, width=track_w)
    for sub_index, base_offset, sub in area_subs:
        coords = list(map(screen, sub.path))
        start_label = f"S{sub_index + 1}" if multi else "S"
        draw.circle(coords[0], dot_r, fill=DONE, outline=INK, width=2)
        draw.text(coords[0], start_label, font=font, anchor="mm", fill=INK)
        for local_i, xy in enumerate(coords[1:]):
            draw.circle(xy, dot_r, fill="white", outline=INK, width=2)
            draw.text(xy, str(base_offset + local_i + 1), font=font, anchor="mm", fill=INK)
    if progress and progress.position and _active_area_id(plan, progress) == area_id:
        draw.circle(screen(progress.position), max(5, round(8 * k)), fill=PLAYER, outline=INK, width=2)
    outer_r, inner_r = max(12, round(21 * k)), max(6, round(10 * k))
    label_offset = max(11, round(18 * k))
    for i, item in area_discoveries:
        x, y = screen(item.xz)
        color = SHINY if item.source == "minimap" else SIGHTING
        star = []
        for j in range(10):
            radius = outer_r if j % 2 == 0 else inner_r
            star.append((x + math.sin(j * math.pi / 5) * radius, y - math.cos(j * math.pi / 5) * radius))
        draw.polygon(star, fill=color, outline=INK, width=2)
        draw.text((x + label_offset, y - label_offset), str(i), font=font, fill=color, stroke_width=3, stroke_fill=INK)
    return image


def map_image(plan, *, progress=None, track=(), tracks=None, size=(1920, 1080)):
    """Fit the plan, actual flight and numbered discoveries in one portable map."""
    all_tracks = list(tracks) if tracks is not None else ([(plan.area_id, list(track))] if track else [])
    areas = plan.areas
    if len(areas) == 1:
        return area_map_image(plan, areas[0], progress=progress, tracks=all_tracks, size=size)
    cols = math.ceil(math.sqrt(len(areas)))
    rows = math.ceil(len(areas) / cols)
    gap = 4
    width, height = size
    tile_w = (width - gap * (cols - 1)) // cols
    tile_h = (height - gap * (rows - 1)) // rows
    canvas = Image.new("RGB", size, INK)
    for index, area_id in enumerate(areas):
        row, col = divmod(index, cols)
        tile = area_map_image(plan, area_id, progress=progress, tracks=all_tracks, size=(tile_w, tile_h))
        canvas.paste(tile, (col * (tile_w + gap), row * (tile_h + gap)))
    return canvas


def save_report(progress, started, seconds, track, *, tracks=None, root=REPORTS_DIR / "patrol"):
    folder = root / f"{started:%Y%m%d-%H%M%S}-{uuid4().hex[:8]}"
    all_tracks = list(tracks) if tracks is not None else ([(progress.plan.area_id, list(track))] if track else [])
    doc = {
        "patrol": progress.plan.document(),
        "started": started.isoformat(),
        "finished": datetime.now().astimezone().isoformat(),
        "active_seconds": round(seconds, 2),
        "status": progress.state,
        "error": progress.error,
        "position": progress.position,
        "completed_segments": [i + 1 for i in sorted(progress.completed)],
        "current_segment": None if progress.segment is None else progress.segment + 1,
        "discoveries": [asdict(d) for d in progress.discoveries],
        "track": track,
        "map": "map.png",
    }
    if tracks is not None and len(progress.plan.subroutes) > 1:
        doc["tracks"] = [{"area": area_id, "points": pts} for area_id, pts in all_tracks]
    output = BytesIO()
    map_image(progress.plan, progress=progress, tracks=all_tracks).save(output, format="PNG")
    atomic_write(folder / "map.png", output.getvalue())
    if len(progress.plan.areas) > 1:
        maps = {}
        for area_id in progress.plan.areas:
            name = f"map_{area_id}.png"
            buf = BytesIO()
            area_map_image(progress.plan, area_id, progress=progress, tracks=all_tracks).save(buf, format="PNG")
            atomic_write(folder / name, buf.getvalue())
            maps[str(area_id)] = name
        doc["maps"] = maps
    atomic_write(folder / "report.json", json.dumps(doc, indent=2, ensure_ascii=False, allow_nan=False).encode())
    return folder
