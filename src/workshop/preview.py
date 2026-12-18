"""Validate recorded segments and render a map preview from their world coordinates."""

import math
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageOps

from src.core.strategies import builtin_strategy
from src.data.game_map import MapArea, map_catalog
from src.data.map_images import cached_map
from src.route.store import SUBROUTES_DIR, RouteStore


def patrol_summary(files, *, draw_cover=False):
    from src.patrol.store import Patrol

    if "patrol.json" not in files or "route.json" in files:
        raise ValueError("Expected patrol.json for a patrol")
    plan = Patrol.parse(Path("."), files["patrol.json"], builtin="meta.py" not in files)
    if not plan.runnable:
        raise ValueError("Every subroute in a shared patrol needs at least one point")
    catalog = map_catalog()
    area_names = list(dict.fromkeys(catalog[area_id].name for area_id in plan.areas))
    first = plan.subroutes[0]
    waypoint = first.area.waypoint(first.waypoint_id)
    summary: dict = {
        "area": first.area_id,
        "area_name": "、".join(area_names),
        "waypoint": waypoint.id,
        "waypoint_name": waypoint.name,
        "segments": len(plan.points),
        "length_m": round(plan.distance),
        "flying": True,
        "type": "patrol",
    }
    if len(plan.subroutes) > 1:
        summary["subroutes"] = [
            {
                "name": sub.name or sub.area.waypoint(sub.waypoint_id).name,
                "area": sub.area_id,
                "area_name": sub.area.name,
                "waypoint": sub.waypoint_id,
                "waypoint_name": sub.area.waypoint(sub.waypoint_id).name,
                "segments": len(sub.points),
                "length_m": round(sub.distance),
                "flying": True,
            }
            for sub in plan.subroutes
        ]
    if not draw_cover:
        return summary, None
    from src.patrol.progress import map_image

    output = BytesIO()
    map_image(plan, size=(960, 540)).save(output, format="WEBP", quality=87)
    return summary, output.getvalue()


def route_summary(folder: Path, *, draw_cover: bool = False) -> tuple[dict, bytes | None]:
    try:
        route = RouteStore(folder.parent).load(folder.name, initialize_meta=False)
    except KeyError as exc:
        raise ValueError(f"Unknown route area or missing field: {exc}") from exc
    if not route.meta_file.exists():
        builtin_strategy("route", route.type_id)
    if not route.runnable:
        raise ValueError("Every subroute in a shared route needs at least one segment")
    if route.is_multi:
        expected = {
            f"{SUBROUTES_DIR}/{sub.id}/{i + 1:04}.jsonl" for sub in route.subroutes for i in range(len(sub.points))
        }
    else:
        expected = {f"{i + 1:04}.jsonl" for i in range(len(route.points))}
    actual = {p.relative_to(folder).as_posix() for p in folder.rglob("*.jsonl", case_sensitive=False)}
    if actual != expected:
        raise ValueError("Unexpected or missing route segment files")
    catalog = map_catalog()
    total_distance = 0.0
    total_flying = False
    sub_summaries = []
    tracks_by_area: dict[int, list[tuple[list[tuple[float, float]], list[tuple[float, float]]]]] = {}
    for sub in route.subroutes:
        area = catalog[sub.area_id]
        waypoint = area.waypoint(sub.waypoint_id)
        sub_distance = 0.0
        sub_flying = False
        previous = sub.origin
        points = []
        for index in range(len(sub.points)):
            for pose in sub.segment(index):
                if pose.scene:
                    with Image.open(BytesIO(pose.scene), formats=("JPEG", "PNG", "WEBP")) as image:
                        if image.size != (480, 270):
                            raise ValueError(f"Invalid flight reference in segment {index + 1}")
                        image.load()
                sub_distance += math.dist(previous, pose.xz)
                previous = pose.xz
                sub_flying |= pose.flying
                if draw_cover:
                    points.append(area.projection.world_to_pixel(*pose.xz))
        if not math.isfinite(sub_distance):
            raise ValueError("Invalid route distance")
        total_distance += sub_distance
        total_flying |= sub_flying
        sub_summaries.append(
            {
                "name": sub.name or waypoint.name,
                "area": area.id,
                "area_name": area.name,
                "waypoint": waypoint.id,
                "waypoint_name": waypoint.name,
                "segments": len(sub.points),
                "length_m": round(sub_distance),
                "flying": sub_flying,
            }
        )
        if draw_cover:
            stops = [area.projection.world_to_pixel(*point.xz) for point in sub.points]
            tracks_by_area.setdefault(area.id, []).append((points, stops))

    if not math.isfinite(total_distance):
        raise ValueError("Invalid route distance")
    area_names = list(dict.fromkeys(catalog[area_id].name for area_id in route.areas))
    first = sub_summaries[0]
    summary: dict = {
        "area": first["area"],
        "area_name": "、".join(area_names),
        "waypoint": first["waypoint"],
        "waypoint_name": first["waypoint_name"],
        "segments": len(route.points),
        "length_m": round(total_distance),
        "flying": total_flying,
        "type": route.type_id,
    }
    if len(sub_summaries) > 1:
        summary["subroutes"] = sub_summaries
    if not draw_cover:
        return summary, None
    return summary, _render_route_cover(route.areas, tracks_by_area)


def _render_route_panel(area: MapArea, tracks, size: tuple[int, int]) -> Image.Image:
    # The locator image is downsampled. Fit the track in the original map coordinate system.
    all_points = [pt for points, _ in tracks for pt in points]
    xs, ys = zip(*all_points, strict=True)
    width, height = size
    margin_x = min(220, max(64, width // 6))
    margin_y = min(180, max(54, height // 5))
    scale = max((max(xs) - min(xs)) / max(1, width - margin_x), (max(ys) - min(ys)) / max(1, height - margin_y), 0.25)
    left = (min(xs) + max(xs) - width * scale) / 2
    top = (min(ys) + max(ys) - height * scale) / 2

    def position(point):
        return round((point[0] - left) / scale), round((point[1] - top) / scale)

    base = cached_map(area)
    if base is None:
        with Image.open(area.reference) as reference:
            base = reference.convert("L")
    sx, sy = base.width / area.projection.width, base.height / area.projection.height
    transform = (sx * scale, 0, sx * left, 0, sy * scale, sy * top)
    image = base.transform(
        size,
        Image.Transform.AFFINE,
        transform,
        Image.Resampling.BICUBIC,
        fillcolor=0 if base.mode == "L" else "#142d40",
    )
    if image.mode == "L":
        image = ImageOps.colorize(image, "#142d40", "#e7e8bb", "#587d6a")
    draw = ImageDraw.Draw(image)
    k = max(0.55, min(1.0, width / 1920, height / 1080))
    outline_w = max(10, round(22 * k))
    line_w = max(6, round(12 * k))
    stop_r = max(8, round(14 * k))
    end_r = max(14, round(26 * k))
    start_r = max(12, round(22 * k))
    stroke = max(3, round(5 * k))
    for points, stops in tracks:
        path = [position(point) for point in points]
        draw.line(path, "#102033", width=outline_w, joint="curve")
        draw.line(path, "#65f7f2", width=line_w, joint="curve")
        for stop in stops:
            draw.circle(position(stop), stop_r, fill="white", outline="#102033", width=stroke)
        draw.circle(path[-1], end_r, fill="#ffb34c", outline="#102033", width=stroke)
        draw.circle(path[0], start_r, fill="#56ff9b", outline="#102033", width=stroke)
    return image


def _render_route_cover(area_ids: tuple[int, ...], tracks_by_area) -> bytes:
    catalog = map_catalog()
    width, height = 1920, 1080
    if len(area_ids) == 1:
        image = _render_route_panel(catalog[area_ids[0]], tracks_by_area[area_ids[0]], (width, height))
    else:
        cols = math.ceil(math.sqrt(len(area_ids)))
        rows = math.ceil(len(area_ids) / cols)
        gap = 8
        tile_w = (width - gap * (cols - 1)) // cols
        tile_h = (height - gap * (rows - 1)) // rows
        image = Image.new("RGB", (width, height), "#102033")
        for index, area_id in enumerate(area_ids):
            row, col = divmod(index, cols)
            tile = _render_route_panel(catalog[area_id], tracks_by_area[area_id], (tile_w, tile_h))
            image.paste(tile, (col * (tile_w + gap), row * (tile_h + gap)))
    output = BytesIO()
    image.resize((960, 540), Image.Resampling.LANCZOS).save(output, format="WEBP", quality=87)
    return output.getvalue()


def _map_cover(area: MapArea, points, stops) -> bytes:
    return _render_route_cover((area.id,), {area.id: [(points, stops)]})
