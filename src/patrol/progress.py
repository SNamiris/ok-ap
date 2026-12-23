"""One immutable GUI snapshot per update. Only the executor writes the track and report."""

import json
import math
from dataclasses import asdict, dataclass, replace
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
FIELD = "#19f1c2"
SIGHTING = "#ff94da"
INK = "#112234"


def discovery_color(source):
    return {"minimap": SHINY, "field": FIELD}.get(source, SIGHTING)


@dataclass(frozen=True)
class Discovery:
    xz: tuple[float, float]
    source: str
    segment: int
    seconds: float
    area_id: int | None = None
    subroute: int = 0
    bearing: float | None = None  # Clockwise from map north at the original sighting.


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
    # One-based numbers. None means the failure is retryable, () a failed atomic package.
    failed_subroutes: tuple[tuple[int, str], ...] | None = None


def _marker_offset(x, y):
    # Detector coordinates are the right ear in a 960x540 view. The HUD registration
    # uses a 137px square centered at (145,123) in a 1920x1080 client.
    return 2 * (x - 2.6) - 145, 2 * (y + 1.3) - 123


def marker_bearing(x, y):
    dx, dy = _marker_offset(x, y)
    return math.degrees(math.atan2(dx, -dy)) % 360


def marker_position(locator, x, y):
    dx, dy = _marker_offset(x, y)
    # Distant badges stay pinned at the rim. On a flight past one target the
    # rounded ear coordinates give radii of 65 to 69 px even as the player moves.
    # Leave room for box jitter and refine the sighting only once it moves inward.
    if math.hypot(dx, dy) >= 63 or not locator.scale:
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
        self.last_bearing = {}
        # IDs are local to an area. Only legacy/workshop records participate in last_seen matching.
        self._target_indices: dict[tuple[int, int], int] = {}

    def export_slot_state(self):
        return self._target_indices.copy()

    def restore_slot_state(self, items, indices):
        self.items = list(items)
        self._target_indices = indices.copy()
        tracked = set(indices.values())
        self.last_seen = {i: -math.inf for i in range(len(items)) if i not in tracked}
        self.last_bearing.clear()

    def upsert_target(self, target, segment, seconds, *, subroute=0, report=True, bearing=None):
        """Keep one numbered star per target. A quiet refinement only moves an existing star."""
        key = target.area_id, target.target_id
        index = self._target_indices.get(key)
        if not report and index is None:
            return None
        item = Discovery(target.xz, str(target.source), segment, round(seconds, 2), target.area_id, subroute, bearing)
        if index is None:
            self._target_indices[key] = len(self.items)
            self.items.append(item)
        else:
            previous = self.items[index]
            if previous.source == "minimap" and item.source != "minimap":
                return None
            if previous.source == item.source:
                item = replace(previous, xz=item.xz)
            self.items[index] = item
        return item if report else None

    def add(self, xz, source, segment, seconds, *, area_id=None, subroute=0, bearing=None, matched=None):
        """Each view may match a discovery once per scan. Both views can share it."""
        nearest = None
        for index, item in enumerate(self.items):
            if index not in self.last_seen or item.area_id != area_id or (matched is not None and index in matched):
                continue
            distance = math.dist(item.xz, xz)
            recent = seconds - self.last_seen[index] < 4
            if item.source == source == "minimap":
                match = distance <= 7
            elif item.source == source:
                match = distance <= 10 or recent
            else:
                match = recent and distance < 65
            if not match:
                continue
            # Two pins can share a player position and later move within the
            # same 7 m radius. Follow their directions through both transitions.
            angle = math.inf
            if bearing is not None and index in self.last_bearing:
                angle = abs(math.remainder(bearing - self.last_bearing[index], 360))
            rank = (angle, distance)
            if nearest is None or rank < nearest[0]:
                nearest = rank, index
        index = len(self.items) if nearest is None else nearest[1]
        if matched is not None:
            matched.add(index)
        if bearing is not None:
            self.last_bearing[index] = bearing
        self.last_seen[index] = seconds
        found = Discovery(
            tuple(xz), source, segment, round(seconds, 2), area_id, subroute, bearing if source == "sighting" else None
        )
        if nearest is None:
            self.items.append(found)
            return found
        if source == "minimap" and self.items[index].source == "sighting":
            self.items[index] = found
            return found
        return None


def discovery_markers(discoveries, area_id):
    """Show all report numbers when several sightings share the player's position."""
    markers = {}
    for number, item in enumerate(discoveries, 1):
        if item.area_id in (None, area_id):
            markers.setdefault((item.xz, item.source), []).append(number)
    return markers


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
    area_discoveries = discovery_markers(discoveries, area_id)
    extent = [
        *(pt for _, _, sub in area_subs for pt in sub.path),
        *(pt for pts in area_tracks for pt in pts),
        *(xz for xz, _ in area_discoveries),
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
    for (xz, source), numbers in area_discoveries.items():
        x, y = screen(xz)
        color = discovery_color(source)
        star = []
        for j in range(10):
            radius = outer_r if j % 2 == 0 else inner_r
            star.append((x + math.sin(j * math.pi / 5) * radius, y - math.cos(j * math.pi / 5) * radius))
        draw.polygon(star, fill=color, outline=INK, width=2)
        label = ", ".join(map(str, numbers))
        draw.text((x + label_offset, y - label_offset), label, font=font, fill=color, stroke_width=3, stroke_fill=INK)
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


def save_report(progress, started, seconds, track, *, tracks=None, root=REPORTS_DIR / "patrol", session_targets=None):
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
    if session_targets:
        doc["session_targets"] = session_targets
    if progress.failed_subroutes:
        doc["failed_subroutes"] = [{"subroute": number, "error": error} for number, error in progress.failed_subroutes]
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
