#!/usr/bin/env python3
"""从更新 CDN 提取灰度定位地图与传送点。用法见 --help。"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import NotRequired, TypedDict

from PIL import Image, ImageDraw, ImageFont

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.data.game_map import MapProjection
from tools.game_assets import LrgbRow, PackageAsset, TableArchive, UnityPyModule, configure_unitypy, decode_texture2d
from tools.game_cdn import GameResources, add_cdn_arguments, package_language

REFERENCE_MAX_SIDE = 1536
MINIMAP_ASSET_PREFIX = "Assets/ResourcesAssets/"
PLACEHOLDER_MINIMAP_BASENAME = "tex_miniMap_General.png"

# World city types representing playable overworld / home maps (EWorldType)
PLAYABLE_WORLD_CITY_TYPES = frozenset({1, 3})  # 1=World, 3=Home
HOME_WORLD_CITY_TYPE = 3
HOME_ROADSIGN_INTERACT_ID = 73

# MapManager._canTelePortNode + PageBigMap.ExecuteNodeFunction (markType == 201)
TELEPORT_POS_MARK_TYPES = frozenset({2, 10, 15, 19, 41, 44, 201})
TELEPORT_BOSS_MARK_TYPES = frozenset({11, 96})

CATEGORY_BY_MARK_TYPE: dict[int, str] = {
    2: "transfer_node",
    44: "sub_transfer_node",
    19: "commission",
    201: "abyss_tower",
    11: "boss",
    96: "mythical_boss",
    10: "dungeon",
    15: "boss_dungeon",
    41: "kibo_duel_center",
}

CATEGORY_SORT_ORDER: dict[str, int] = {
    "transfer_node": 0,
    "sub_transfer_node": 1,
    "cross_map_transfer": 2,
    "home_roadsign": 3,
    "commission": 4,
    "abyss_tower": 5,
    "boss": 6,
    "mythical_boss": 7,
    "dungeon": 8,
    "boss_dungeon": 9,
}

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_OUTPUT_DIR = REPO_ROOT / "assets" / "map"


class TeleportEntry(TypedDict):
    id: int
    name: str
    category: str
    mark_type: int
    mark_type_name: str
    worldmap_id: int
    pos_id: int
    pixel: list[float]
    pixel_int: list[int]
    world_pos: list[float]
    icon: str
    target_scene_id: NotRequired[int]
    spawn_pixel: NotRequired[list[float]]
    spawn_pixel_int: NotRequired[list[int]]
    spawn_world_pos: NotRequired[list[float]]


class MapSummary(TypedDict):
    folder: str
    area_id: int
    scene_id: int
    name: str
    art_scene: str
    width: int
    height: int
    reference_bytes: int
    teleport_count: int


def parse_pipe_floats(value: str) -> list[float]:
    return [float(part.strip()) for part in value.split("|") if part.strip()]


def parse_pipe_ints(value: str) -> list[int]:
    return [int(part.strip()) for part in value.split("|") if part.strip()]


# ---------------------------------------------------------------------------
# Texture decoding & tile stitching
# ---------------------------------------------------------------------------


def grayscale_reference(image: Image.Image, size: tuple[int, int]) -> Image.Image:
    """Composite transparent terrain onto a neutral background before downsampling."""
    grey = image.convert("L")
    if "A" in image.getbands():
        background = Image.new("L", image.size, 55)
        background.paste(grey, mask=image.getchannel("A"))
        grey = background
    return grey.resize(size, Image.Resampling.LANCZOS)


def reference_size(width: int, height: int) -> tuple[int, int]:
    scale = min(1.0, REFERENCE_MAX_SIDE / max(width, height))
    return max(1, round(width * scale)), max(1, round(height * scale))


def extract_map_reference(
    unitypy: UnityPyModule,
    resources: GameResources,
    minimap_assets: dict[str, PackageAsset],
    area_id: int,
    area_map_rel: str,
    cell_info: str,
) -> tuple[Image.Image, tuple[int, int], list[int] | None]:
    """Decode a single tile at a time. Only the reduced luminance atlas is assembled."""

    def read_texture(path: str) -> Image.Image:
        asset = minimap_assets.get(path)
        if asset is None:
            raise FileNotFoundError(f"找不到地图纹理资源: {path}")
        raw = resources.read_bundle(asset)
        return decode_texture2d(unitypy, raw, path)

    if not cell_info.strip():
        path = f"{MINIMAP_ASSET_PREFIX}{area_map_rel.lstrip('/')}"
        with read_texture(path) as image:
            return grayscale_reference(image, reference_size(*image.size)), image.size, None

    rows, cols, tile_size = parse_pipe_ints(cell_info)
    original = (cols * tile_size, rows * tile_size)
    width, height = reference_size(*original)
    canvas = Image.new("L", (width, height))
    for row in range(rows):
        top, bottom = round(row * height / rows), round((row + 1) * height / rows)
        for col in range(cols):
            left, right = round(col * width / cols), round((col + 1) * width / cols)
            path = f"{MINIMAP_ASSET_PREFIX}UI/Texture/MiniMap/{area_id}/tex_miniMap_{area_id}_{row}_{col}.png"
            with read_texture(path) as tile:
                if tile.size != (tile_size, tile_size):
                    raise ValueError(f"瓦片尺寸异常: {path} {tile.size}")
                canvas.paste(grayscale_reference(tile, (right - left, bottom - top)), (left, top))
    return canvas, original, [rows, cols, tile_size]


# ---------------------------------------------------------------------------
# Teleport point extraction
# ---------------------------------------------------------------------------


def _extract_home_roadsigns(
    scene_id: int,
    wm_rows: list[LrgbRow],
    borth_by_id: dict[int, tuple[LrgbRow, str]],
    proj: MapProjection,
) -> list[TeleportEntry]:
    """Extract fast-travel roadsign teleports inside Home scenes (e.g. scene 701)."""
    roadsigns: list[tuple[LrgbRow, set[int]]] = []
    all_target_ids: set[int] = set()
    for row in wm_rows:
        opts = [x.strip() for x in str(row.get("interactOptions", "")).split("|") if x.strip()]
        if str(HOME_ROADSIGN_INTERACT_ID) not in opts:
            continue
        targets: set[int] = set()
        for part in str(row.get("interactOverrideParams", "")).split("|"):
            prefix = f"{HOME_ROADSIGN_INTERACT_ID}#"
            if part.startswith(prefix):
                val = part[len(prefix) :].strip()
                if val.isdigit():
                    targets.add(int(val))
        if targets:
            roadsigns.append((row, targets))
            all_target_ids |= targets

    if not roadsigns:
        return []

    results: list[TeleportEntry] = []
    for wm_row, targets in roadsigns:
        pos_vals = parse_pipe_floats(str(wm_row.get("position", "")))
        if len(pos_vals) < 3:
            continue
        wx, wy, wz = pos_vals[:3]

        # Identify which borthpos belongs to this roadsign:
        # prefer the missing ID in all_target_ids, validated/broken by nearest 3D distance.
        candidates = all_target_ids - targets
        best_bid: int | None = None
        best_dist = float("inf")
        search_pool = candidates if candidates else all_target_ids
        for bid in search_pool:
            bentry = borth_by_id.get(bid)
            if bentry is None:
                continue
            brow, _bnm = bentry
            if int(brow.get("cityId", -1)) != scene_id:
                continue
            bvals = parse_pipe_floats(str(brow.get("borthPoint", "")))
            if len(bvals) < 3:
                continue
            dist = math.hypot(bvals[0] - wx, bvals[2] - wz)
            if dist < best_dist:
                best_dist = dist
                best_bid = bid

        if best_bid is None:
            continue

        brow, bname = borth_by_id[best_bid]
        bvals = parse_pipe_floats(str(brow.get("borthPoint", "")))
        px, py = proj.world_to_pixel(wx, wz)
        spx, spy = proj.world_to_pixel(bvals[0], bvals[2])
        results.append(
            {
                "id": best_bid,
                "name": bname or f"home_roadsign_{best_bid}",
                "category": "home_roadsign",
                "mark_type": 100,
                "mark_type_name": "家园路牌传送",
                "worldmap_id": int(wm_row["id"]),
                "pos_id": best_bid,
                "pixel": [round(px, 2), round(py, 2)],
                "pixel_int": [round(px), round(py)],
                "world_pos": [round(wx, 4), round(wy, 4), round(wz, 4)],
                "spawn_pixel": [round(spx, 2), round(spy, 2)],
                "spawn_pixel_int": [round(spx), round(spy)],
                "spawn_world_pos": [round(bvals[0], 4), round(bvals[1], 4), round(bvals[2], 4)],
                "icon": "UI/Icon/MapNode/tex_icon_mapnode_homejump.png",
            }
        )
    return results


def extract_scene_teleports(
    archive: TableArchive,
    lang: str,
    scene_id: int,
    city_type: int,
    proj: MapProjection,
    *,
    include_hidden: bool = False,
) -> list[TeleportEntry]:
    """Extract all teleport waypoints and their pixel coordinates for *scene_id*."""
    filter_tbl = archive.get_table("world_filter")
    filter_lmap = archive.get_lang_map("world_filter", lang)
    filter_names = {
        int(r["id"]): archive.get_localized_field(filter_tbl, filter_lmap, r, "name") for r in filter_tbl.rows
    }

    borth_tbl = archive.get_table("world_borthpos")
    borth_lmap = archive.get_lang_map("world_borthpos", lang)
    borth_by_id: dict[int, tuple[LrgbRow, str]] = {
        int(r["id"]): (r, archive.get_localized_field(borth_tbl, borth_lmap, r, "name")) for r in borth_tbl.rows
    }

    wm_table_name = f"worldmap_{scene_id}"
    wm_rows = archive.get_table(wm_table_name).rows if archive.has_table(wm_table_name) else []
    wm_by_id = {int(r["id"]): r for r in wm_rows}

    mark_tbl = archive.get_table("world_filter_mark")
    mark_lmap = archive.get_lang_map("world_filter_mark", lang)

    teleports: list[TeleportEntry] = []
    for row in mark_tbl.rows:
        if int(row["worldId"]) != scene_id:
            continue
        if not include_hidden and int(row.get("showIf", 0)) != 0:
            continue

        mark_type = int(row["markType"])
        pos_id = int(row.get("posId", 0))
        boss_pos_id = int(row.get("bossPosId", 0))

        if mark_type in TELEPORT_POS_MARK_TYPES and pos_id > 0:
            effective_pos_id = pos_id
        elif mark_type in TELEPORT_BOSS_MARK_TYPES and boss_pos_id > 0:
            effective_pos_id = boss_pos_id
        else:
            continue

        wm_id = int(row.get("worldmapId", 0))
        wm_row = wm_by_id.get(wm_id)
        if wm_row is None:
            continue
        wpos = parse_pipe_floats(str(wm_row.get("position", "")))
        if len(wpos) < 3:
            continue
        wx, wy, wz = wpos[:3]
        px, py = proj.world_to_pixel(wx, wz)

        category = CATEGORY_BY_MARK_TYPE.get(mark_type, f"type_{mark_type}")
        entry: TeleportEntry = {
            "id": int(row["id"]),
            "name": archive.get_localized_field(mark_tbl, mark_lmap, row, "name"),
            "category": category,
            "mark_type": mark_type,
            "mark_type_name": filter_names.get(mark_type, ""),
            "worldmap_id": wm_id,
            "pos_id": effective_pos_id,
            "pixel": [round(px, 2), round(py, 2)],
            "pixel_int": [round(px), round(py)],
            "world_pos": [round(wx, 4), round(wy, 4), round(wz, 4)],
            "icon": str(row.get("icon", "")),
        }

        bentry = borth_by_id.get(effective_pos_id)
        if bentry is not None:
            brow, _ = bentry
            target_scene_id = int(brow.get("cityId", scene_id))
            bvals = parse_pipe_floats(str(brow.get("borthPoint", "")))
            if target_scene_id != scene_id:
                entry["category"] = "cross_map_transfer"
                entry["target_scene_id"] = target_scene_id
            if len(bvals) >= 3:
                entry["spawn_world_pos"] = [round(bvals[0], 4), round(bvals[1], 4), round(bvals[2], 4)]
                if target_scene_id == scene_id:
                    spx, spy = proj.world_to_pixel(bvals[0], bvals[2])
                    entry["spawn_pixel"] = [round(spx, 2), round(spy, 2)]
                    entry["spawn_pixel_int"] = [round(spx), round(spy)]

        teleports.append(entry)

    if city_type == HOME_WORLD_CITY_TYPE:
        teleports.extend(_extract_home_roadsigns(scene_id, wm_rows, borth_by_id, proj))

    teleports.sort(key=lambda t: (CATEGORY_SORT_ORDER.get(t["category"], 99), t["id"]))
    return teleports


# ---------------------------------------------------------------------------
# Candidate area selection & verification overlay
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class AreaCandidate:
    area_id: int
    scene_id: int
    city_type: int
    art_scene: str
    name: str
    area_map: str
    cell_info: str
    projection: MapProjection
    teleports: list[TeleportEntry]


def collect_target_areas(
    archive: TableArchive,
    lang: str,
    minimap_assets: dict[str, PackageAsset],
    *,
    include_all_areas: bool = False,
    include_hidden: bool = False,
    area_ids: set[int] | None = None,
) -> list[AreaCandidate]:
    """Select areas to extract from ``world_area`` joined with ``world_city``."""
    area_tbl = archive.get_table("world_area")
    area_lmap = archive.get_lang_map("world_area", lang)
    city_tbl = archive.get_table("world_city")
    city_by_id = {int(r["id"]): r for r in city_tbl.rows}

    raw_candidates: list[AreaCandidate] = []
    for row in area_tbl.rows:
        area_id = int(row["id"])
        if area_ids is not None and area_id not in area_ids:
            continue

        area_map = str(row.get("areaMap", "")).strip()
        if not area_map or area_map.endswith(PLACEHOLDER_MINIMAP_BASENAME):
            continue

        scene_id = int(row["sceneId"])
        city_row = city_by_id.get(scene_id, {})
        city_type = int(city_row.get("type", 0))
        art_scene = str(city_row.get("artScene", "")).strip()
        name = archive.get_localized_field(area_tbl, area_lmap, row, "name")
        cell_info = str(row.get("cellInfo", "")).strip()

        # Verify texture asset actually exists in default_package
        if cell_info:
            first_tile = f"{MINIMAP_ASSET_PREFIX}UI/Texture/MiniMap/{area_id}/tex_miniMap_{area_id}_0_0.png"
            if first_tile not in minimap_assets:
                continue
        else:
            tex_asset = f"{MINIMAP_ASSET_PREFIX}{area_map.lstrip('/')}"
            if tex_asset not in minimap_assets:
                continue

        map_size = parse_pipe_floats(str(row.get("mapSize", "")))
        scene_size = parse_pipe_floats(str(row.get("sceneSize", "")))
        map_offset = parse_pipe_floats(str(row.get("mapOffset", "")))
        if len(map_size) < 2 or len(scene_size) < 2 or len(map_offset) < 2:
            continue
        if scene_size[0] <= 0 or scene_size[1] <= 0:
            continue

        if not include_all_areas and area_ids is None:
            if int(row.get("mainArea", 0)) != 0:
                continue
            if not name:
                continue
            if city_type not in PLAYABLE_WORLD_CITY_TYPES:
                continue

        proj = MapProjection(
            width=round(map_size[0]),
            height=round(map_size[1]),
            scene_width=scene_size[0],
            scene_height=scene_size[1],
            offset_x=map_offset[0],
            offset_z=map_offset[1],
            rotation_deg=float(row.get("mapRotation", 0.0)),
        )
        teleports = extract_scene_teleports(archive, lang, scene_id, city_type, proj, include_hidden=include_hidden)

        # In default mode, keep overworld/city/home big maps (tiled or containing teleports)
        if not include_all_areas and area_ids is None and not cell_info and not teleports:
            continue

        raw_candidates.append(
            AreaCandidate(
                area_id=area_id,
                scene_id=scene_id,
                city_type=city_type,
                art_scene=art_scene,
                name=name or str(area_id),
                area_map=area_map,
                cell_info=cell_info,
                projection=proj,
                teleports=teleports,
            )
        )

    # Deduplicate mirror scenes sharing identical areaMap texture (e.g. 200000 vs 201000)
    if area_ids is None:
        best_by_tex: dict[str, AreaCandidate] = {}
        for cand in raw_candidates:
            key = f"tiled:{cand.area_id}" if cand.cell_info else cand.area_map
            prev = best_by_tex.get(key)
            if prev is None or (len(cand.teleports), -cand.scene_id) > (len(prev.teleports), -prev.scene_id):
                best_by_tex[key] = cand
        candidates = list(best_by_tex.values())
    else:
        candidates = raw_candidates

    candidates.sort(key=lambda c: c.area_id)
    return candidates


def render_verification_overlay(
    image: Image.Image, original_size: tuple[int, int], teleports: list[TeleportEntry], out_path: Path
) -> None:
    """Save a downsampled visual QA image with plotted teleport crosshairs."""
    preview = image.convert("RGB")
    sx, sy = image.width / original_size[0], image.height / original_size[1]
    draw = ImageDraw.Draw(preview)
    try:
        font = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", 22)
    except OSError:
        font = ImageFont.load_default()

    palette = {
        "transfer_node": (255, 50, 50),
        "sub_transfer_node": (0, 225, 255),
        "cross_map_transfer": (255, 110, 180),
        "home_roadsign": (255, 60, 60),
        "commission": (255, 220, 0),
        "abyss_tower": (240, 80, 255),
        "boss": (255, 140, 0),
        "mythical_boss": (185, 80, 255),
    }

    for idx, tp in enumerate(teleports):
        px, py = tp["pixel"]
        x, y = px * sx, py * sy
        color = palette.get(tp["category"], (255, 255, 255))
        draw.ellipse((x - 14, y - 14, x + 14, y + 14), outline=color, width=4)
        draw.line((x - 22, y, x + 22, y), fill=color, width=3)
        draw.line((x, y - 22, x, y + 22), fill=color, width=3)
        label = f"{idx}:{tp['name']}"
        bbox = draw.textbbox((x + 18, y - 14), label, font=font)
        draw.rectangle((bbox[0] - 2, bbox[1] - 2, bbox[2] + 4, bbox[3] + 2), fill=(0, 0, 0))
        draw.text((x + 18, y - 14), label, fill=color, font=font)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    preview.save(out_path, format="PNG")


# ---------------------------------------------------------------------------
# End-to-end extraction pipeline
# ---------------------------------------------------------------------------


def extract_maps(
    resources: GameResources,
    output_dir: Path,
    *,
    lang: str | None = None,
    include_all_areas: bool = False,
    include_hidden: bool = False,
    area_ids: set[int] | None = None,
    verify_overlay_dir: Path | None = None,
) -> list[MapSummary]:
    """Extract compact grayscale references and native teleport coordinates from the CDN into *output_dir*."""
    t0 = time.perf_counter()
    unitypy = configure_unitypy()
    archive = resources.archive
    chosen_lang = package_language(resources.server, archive, lang)

    minimap_assets = resources.assets_by_prefix(f"{MINIMAP_ASSET_PREFIX}UI/Texture/MiniMap/")
    candidates = collect_target_areas(
        archive,
        chosen_lang,
        minimap_assets,
        include_all_areas=include_all_areas,
        include_hidden=include_hidden,
        area_ids=area_ids,
    )
    if not candidates:
        raise RuntimeError("未找到符合条件的地图区域")

    output_dir.mkdir(parents=True, exist_ok=True)
    summaries: list[MapSummary] = []

    print(f"数据源: {resources.source} (lang={chosen_lang})")
    print(f"目标目录: {output_dir}")
    print(f"待提取地图数: {len(candidates)}")

    for cand in candidates:
        t_map = time.perf_counter()
        folder_name = str(cand.area_id)
        map_dir = output_dir / folder_name
        map_dir.mkdir(parents=True, exist_ok=True)

        image, original, tile_grid = extract_map_reference(
            unitypy,
            resources,
            minimap_assets,
            cand.area_id,
            cand.area_map,
            cand.cell_info,
        )

        # All stored geometry uses native texture dimensions, independently of the reference size.
        if original != (cand.projection.width, cand.projection.height):
            proj = MapProjection(
                width=original[0],
                height=original[1],
                scene_width=cand.projection.scene_width,
                scene_height=cand.projection.scene_height,
                offset_x=cand.projection.offset_x,
                offset_z=cand.projection.offset_z,
                rotation_deg=cand.projection.rotation_deg,
            )
            teleports = extract_scene_teleports(
                archive, chosen_lang, cand.scene_id, cand.city_type, proj, include_hidden=include_hidden
            )
        else:
            proj = cand.projection
            teleports = cand.teleports

        reference_path = map_dir / "reference.jpg"
        image.save(reference_path, format="JPEG", quality=82, optimize=True)

        meta = {
            "area_id": cand.area_id,
            "scene_id": cand.scene_id,
            "name": cand.name,
            "art_scene": cand.art_scene,
            "width": original[0],
            "height": original[1],
            "reference_size": list(image.size),
            "is_home": cand.city_type == HOME_WORLD_CITY_TYPE,
            "tiled": tile_grid is not None,
            "tile_grid": tile_grid,
            "map_offset": [proj.offset_x, proj.offset_z],
            "map_rotation": proj.rotation_deg,
            "scene_size": [proj.scene_width, proj.scene_height],
            "coordinate_origin": "top_left",
            "teleports": teleports,
        }
        json_path = map_dir / "map.json"
        json_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        if verify_overlay_dir is not None:
            render_verification_overlay(image, original, teleports, verify_overlay_dir / f"verify_{cand.area_id}.png")

        reference_mb = reference_path.stat().st_size / (1024 * 1024)
        elapsed_map = time.perf_counter() - t_map
        print(
            f"  [OK] {folder_name} ({cand.name}, scene={cand.scene_id}): "
            f"{image.width}x{image.height} {image.mode} ({reference_mb:.2f} MB), "
            f"{len(teleports)} 个传送点 ({elapsed_map:.1f}s)"
        )
        summaries.append(
            {
                "folder": str(map_dir),
                "area_id": cand.area_id,
                "scene_id": cand.scene_id,
                "name": cand.name,
                "art_scene": cand.art_scene,
                "width": original[0],
                "height": original[1],
                "reference_bytes": reference_path.stat().st_size,
                "teleport_count": len(teleports),
            }
        )

    print(f"全部完成，共提取 {len(summaries)} 张地图，耗时 {time.perf_counter() - t0:.1f}s。")
    return summaries


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    add_cdn_arguments(parser)
    parser.add_argument(
        "--output",
        type=Path,
        help="地图根目录，台服默认在对应版本的缓存目录下，国服和日服沿用 assets/map",
    )
    parser.add_argument(
        "--lang",
        default=None,
        help="覆盖表数据本地化语言代码（如 chs / jp / cht），默认使用对应区服的语言",
    )
    parser.add_argument(
        "--include-all-areas",
        action="store_true",
        help="同时提取室内小地图、序章地图与未命名地下子区域",
    )
    parser.add_argument(
        "--include-hidden",
        action="store_true",
        help="包含 showIf != 0 的隐藏/特殊任务传送标记",
    )
    parser.add_argument(
        "--area-ids",
        type=int,
        nargs="+",
        default=None,
        help="仅提取指定的 world_area ID 列表（如 --area-ids 100000 101000）",
    )
    parser.add_argument(
        "--verify-overlay",
        type=Path,
        default=None,
        help="可选：将带传送点十字标注的缩放检查图输出到此目录，用于人工核对坐标",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    resources = GameResources.from_args(args)
    output = args.output or (resources.directory / "map" if resources.server == "tw" else DEFAULT_OUTPUT_DIR)
    extract_maps(
        resources,
        output,
        lang=args.lang,
        include_all_areas=args.include_all_areas,
        include_hidden=args.include_hidden,
        area_ids=set(args.area_ids) if args.area_ids else None,
        verify_overlay_dir=args.verify_overlay,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
