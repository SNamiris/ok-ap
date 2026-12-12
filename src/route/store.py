"""Portable routes. Each numbered segment owns its destination and action options."""

import base64
import json
import math
import os
import re
import shutil
from dataclasses import dataclass, field, replace
from itertools import chain
from pathlib import Path, PureWindowsPath
from tempfile import NamedTemporaryFile
from threading import RLock
from uuid import uuid4

from PySide6.QtCore import QFile, QLockFile

from src.core.user_data import ROUTE_DIR, ROUTE_META_NAME, ROUTE_PLANS_FILE
from src.data.game_map import map_catalog
from src.workshop import store as workshop

POINT_RADIUS = 14.0
ROUTE_VERSION = 3
MAX_CYCLE_TIME_MS = 2_147_483_647
MAP_DIFFICULTY_KEYS = {100000: "新芽山谷难度", 101000: "弗利斯城邦难度"}
DIFFICULTIES = (
    "保持当前",
    "I · 初之星溯",
    "II · 启之星泉",
    "III · 跃之星涌",
    "IV · 莹之星洄",
    "V · 灵之星流",
    "VI · 幽之星洋",
    "VII · 恒之星渊",
)
SUBROUTES_DIR = "subroutes"
DEFAULT_META = Path(__file__).with_name("default_meta.py")


def _options(value):
    if not isinstance(value, dict):
        raise ValueError("Route options must be a JSON object")
    return value


def _type_id(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Missing route type")
    return value


def _subroute_id(value):
    if (
        not isinstance(value, str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", value)
        or PureWindowsPath(value).is_reserved()
    ):
        raise ValueError(f"Invalid subroute id: {value!r}")
    return value


def _subroute_name(value):
    if not isinstance(value, str):
        raise ValueError("Invalid subroute name")
    return value.strip()


class DisconnectedSegment(ValueError):
    """A replacement would leave the following segment out of reach."""


def _xz(values):
    if (
        not isinstance(values, (list, tuple))
        or len(values) != 2
        or not all(type(v) in (int, float) and math.isfinite(v) for v in values)
    ):
        raise ValueError("Invalid world coordinates")
    return float(values[0]), float(values[1])


def _origin(area, waypoint, values):
    origin = _xz(values)
    if (
        waypoint.spawn_xz is None
        or waypoint.target_scene_id != area.scene_id
        or math.dist(origin, waypoint.spawn_xz) > POINT_RADIUS
    ):
        raise ValueError("Invalid route origin")
    return origin


@dataclass(frozen=True)
class RoutePose:
    xz: tuple[float, float]
    flying: bool
    jump: bool = False
    scene: bytes = b""
    lift: int = 0
    lift_seconds: float | None = None

    def _validate_recording(self):
        if type(self.lift) is not int or self.lift not in (-1, 0, 1):
            raise ValueError("Invalid vertical direction")
        if type(self.flying) is not bool or type(self.jump) is not bool:
            raise ValueError("Invalid movement mode")
        if self.flying and not self.scene:
            raise ValueError("Missing flight observation")
        if self.lift_seconds is not None and (
            not self.flying
            or not self.lift
            or type(self.lift_seconds) not in (int, float)
            or not 0 <= self.lift_seconds <= 4
        ):
            raise ValueError("Invalid flight input duration")

    def dump(self):
        self._validate_recording()
        row = [_xz(self.xz), self.flying, self.jump, base64.b64encode(self.scene).decode("ascii"), self.lift]
        if self.lift_seconds is not None:
            row.append(self.lift_seconds)
        return row

    @classmethod
    def load(cls, row):
        if not isinstance(row, list) or len(row) not in (5, 6) or (len(row) == 6 and type(row[5]) not in (int, float)):
            raise ValueError("Expected five fields and an optional lift duration in route observation")
        xz, flying, jump, scene, lift, *duration = row
        if not isinstance(scene, str):
            raise ValueError("Invalid flight observation")
        pose = cls(_xz(xz), flying, jump, base64.b64decode(scene, validate=True), lift, *duration)
        pose._validate_recording()
        return pose


@dataclass(frozen=True)
class RoutePoint:
    xz: tuple[float, float]
    options: dict = field(default_factory=dict)


def _read_header(stream):
    header = json.loads(stream.readline())
    if not isinstance(header, dict) or header.keys() != {"start", "end", "options"}:
        raise ValueError(f"Invalid route segment header in {stream.name}")
    return _xz(header["start"]), RoutePoint(_xz(header["end"]), _options(header["options"]))


@dataclass(frozen=True)
class SubRoute:
    directory: Path
    id: str
    name: str
    area_id: int
    waypoint_id: int
    origin: tuple[float, float]
    points: tuple[RoutePoint, ...] = ()
    options: dict = field(default_factory=dict)

    def start(self, index):
        return self.points[index - 1].xz if index else self.origin

    def can_start(self, index, position):
        if math.dist(position, self.start(index)) > POINT_RADIUS:
            return False
        if index == 0:
            # Each lap teleports here, even after the first leg has been re-recorded.
            spawn = map_catalog()[self.area_id].waypoint(self.waypoint_id).spawn_xz
            return spawn is not None and math.dist(position, spawn) <= POINT_RADIUS
        return True

    def segment(self, index) -> tuple[RoutePose, ...]:
        if not 0 <= index < len(self.points):
            raise IndexError(index)
        with (self.directory / f"{index + 1:04}.jsonl").open(encoding="utf-8") as stream:
            start, end = _read_header(stream)
            path = tuple(RoutePose.load(json.loads(line)) for line in stream)
        if (
            len(path) < 2
            or path[0].xz != start
            or path[-1].xz != end.xz
            or end != self.points[index]
            or not self.can_start(index, start)
        ):
            raise ValueError(f"Invalid route segment {index + 1}")
        return path

    def manifest_entry(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "area": self.area_id,
            "waypoint": self.waypoint_id,
            "origin": self.origin,
            "options": self.options,
        }


@dataclass(frozen=True)
class Route:
    directory: Path
    name: str
    area_id: int
    waypoint_id: int
    origin: tuple[float, float]
    type_id: str
    points: tuple[RoutePoint, ...] = ()
    options: dict = field(default_factory=dict)
    _subroutes: tuple[SubRoute, ...] | None = field(default=None, repr=False)

    def __post_init__(self):
        if self._subroutes is not None:
            if not self._subroutes:
                raise ValueError("Route needs at least one subroute")
            first = self._subroutes[0]
            object.__setattr__(self, "area_id", first.area_id)
            object.__setattr__(self, "waypoint_id", first.waypoint_id)
            object.__setattr__(self, "origin", first.origin)
            object.__setattr__(self, "points", tuple(p for sub in self._subroutes for p in sub.points))

    @classmethod
    def of(cls, directory, name, type_id, subroutes, options=None):
        subs = tuple(subroutes)
        if not subs:
            raise ValueError("Route needs at least one subroute")
        first = subs[0]
        return cls(
            directory,
            name,
            first.area_id,
            first.waypoint_id,
            first.origin,
            type_id,
            (),
            {} if options is None else options,
            _subroutes=subs,
        )

    @property
    def is_multi(self) -> bool:
        return self._subroutes is not None

    @property
    def subroutes(self) -> tuple[SubRoute, ...]:
        if self._subroutes is not None:
            return self._subroutes
        return (SubRoute(self.directory, "", "", self.area_id, self.waypoint_id, self.origin, self.points, {}),)

    @property
    def runnable(self) -> bool:
        return bool(self.subroutes) and all(sub.points for sub in self.subroutes)

    @property
    def areas(self) -> tuple[int, ...]:
        return tuple(dict.fromkeys(sub.area_id for sub in self.subroutes))

    @property
    def meta_file(self) -> Path:
        return self.directory / ROUTE_META_NAME

    def subroute_of(self, index: int) -> tuple[int, int]:
        if index < 0:
            raise IndexError(index)
        offset = 0
        for sub_index, sub in enumerate(self.subroutes):
            if index < offset + len(sub.points):
                return sub_index, index - offset
            offset += len(sub.points)
        raise IndexError(index)

    def subroute_offset(self, subroute: int) -> int:
        if not 0 <= subroute < len(self.subroutes):
            raise IndexError(subroute)
        return sum(len(sub.points) for sub in self.subroutes[:subroute])

    def start(self, index, *, subroute: int | None = None):
        if subroute is not None:
            return self.subroutes[subroute].start(index)
        if len(self.subroutes) == 1:
            return self.subroutes[0].start(index)
        sub_index, local_index = self.subroute_of(index)
        return self.subroutes[sub_index].start(local_index)

    def can_start(self, index, position, *, subroute: int | None = None):
        if subroute is not None:
            return self.subroutes[subroute].can_start(index, position)
        if len(self.subroutes) == 1:
            return self.subroutes[0].can_start(index, position)
        sub_index, local_index = self.subroute_of(index)
        return self.subroutes[sub_index].can_start(local_index, position)

    def segment(self, index, *, subroute: int | None = None) -> tuple[RoutePose, ...]:
        if subroute is not None:
            return self.subroutes[subroute].segment(index)
        sub_index, local_index = self.subroute_of(index)
        return self.subroutes[sub_index].segment(local_index)


def _write_lines(file, records):
    tmp = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=file.parent, delete=False) as stream:
            tmp = Path(stream.name)
            for record in records:
                json.dump(record, stream, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                stream.write("\n")
        os.replace(tmp, file)
    finally:
        if tmp:
            tmp.unlink(missing_ok=True)


def _read_plans(path):
    try:
        plans = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    if not isinstance(plans, dict) or any(not name.strip() or name != name.strip() for name in plans):
        raise ValueError("Invalid route plan names")
    return plans


def route_plan_names(*, path=None):
    return sorted(_read_plans(path or ROUTE_PLANS_FILE), key=str.casefold)


def _valid_route_key(key):
    return isinstance(key, str) and bool(key.strip()) and key not in (".", "..") and Path(key).name == key


def difficulty_options(area_id):
    # The first available level in the city is II, even when it is the first row.
    return [DIFFICULTIES[0], *DIFFICULTIES[2 if area_id == 101000 else 1 :]]


def configured_difficulties(config):
    """Only explicitly requested levels are pending at the start of a queue."""
    levels = {}
    for area_id, key in MAP_DIFFICULTY_KEYS.items():
        value = config.get(key, DIFFICULTIES[0])
        if value not in difficulty_options(area_id):
            raise ValueError(f"Invalid difficulty for {area_id}: {value!r}")
        if value != DIFFICULTIES[0]:
            levels[area_id] = DIFFICULTIES.index(value)
    return levels


def _validate_plan(plan):
    if not isinstance(plan, dict) or not isinstance(plan.get("repeat"), bool):
        raise ValueError("Invalid route plan")
    queue = plan.get("queue")
    if not isinstance(queue, list) or not queue or not all(_valid_route_key(key) for key in queue):
        raise ValueError("Invalid route queue")
    min_cycle_ms = plan.get("min_cycle_ms", 0)
    if type(min_cycle_ms) is not int or not 0 <= min_cycle_ms <= MAX_CYCLE_TIME_MS:
        raise ValueError("Invalid minimum route cycle time")
    levels = plan.get("map_difficulties", {})
    if not isinstance(levels, dict) or not levels.keys() <= {str(area) for area in MAP_DIFFICULTY_KEYS}:
        raise ValueError("Invalid route difficulty maps")
    for area, level in levels.items():
        if (
            type(level) is not int
            or not 1 <= level < len(DIFFICULTIES)
            or DIFFICULTIES[level] not in difficulty_options(int(area))
        ):
            raise ValueError("Invalid route difficulty level")


def load_route_settings(name, *, path=None):
    plan = _read_plans(path or ROUTE_PLANS_FILE)[name]
    _validate_plan(plan)
    return plan


def load_route_plan(name, *, path=None, include_cycle_time=False):
    plan = load_route_settings(name, path=path)
    if include_cycle_time:
        return plan["queue"], plan["repeat"], plan.get("min_cycle_ms", 0)
    return plan["queue"], plan["repeat"]


def save_route_plan(name, queue, repeat, *, overwrite=False, path=None, min_cycle_ms=None, map_difficulties=None):
    """Return False when replacing an existing plan needs confirmation."""
    name = name.strip()
    if not name:
        raise ValueError("Missing route plan name")
    plan = {"queue": queue, "repeat": repeat}
    if min_cycle_ms is not None:
        plan["min_cycle_ms"] = min_cycle_ms
    if map_difficulties:
        plan["map_difficulties"] = {str(area): level for area, level in map_difficulties.items()}
    _validate_plan(plan)
    path = path or ROUTE_PLANS_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    lock = QLockFile(str(path) + ".lock")
    if not lock.tryLock(0):
        raise OSError(str(lock.error()))
    try:
        plans = _read_plans(path)
        if name in plans and not overwrite:
            return False
        plans[name] = plan
        _write_lines(path, [plans])
        return True
    finally:
        lock.unlock()


def _ensure_meta(folder):
    target = folder / ROUTE_META_NAME
    if target.exists():
        return
    if workshop.managed(folder):
        raise FileNotFoundError(target)
    contents = DEFAULT_META.read_bytes()
    try:
        with target.open("xb") as stream:
            stream.write(contents)
    except FileExistsError:
        pass


def _read_segment_headers(folder: Path, area, waypoint, origin):
    points = []
    if not folder.exists():
        return origin, ()
    if folder.is_symlink() or folder.is_junction() or not folder.is_dir():
        raise ValueError(f"Invalid route segment directory: {folder}")
    files = sorted(folder.glob("*.jsonl"), key=lambda p: int(p.stem))
    for i, file in enumerate(files, 1):
        if file.name != f"{i:04}.jsonl":
            raise ValueError(f"Missing route segment {i}")
        with file.open(encoding="utf-8") as stream:
            start, end = _read_header(stream)
        if i == 1:
            origin = _origin(area, waypoint, start)
        points.append(end)
    return origin, tuple(points)


def _next_subroute_id(folder: Path, used: set[str]) -> str:
    existing = set(used)
    root = folder / SUBROUTES_DIR
    if root.is_dir():
        existing.update(child.name.casefold() for child in root.iterdir())
    numeric = [int(name) for name in existing if name.isdigit()]
    candidate = max(numeric, default=0) + 1
    while f"{candidate:04}".casefold() in existing:
        candidate += 1
    return f"{candidate:04}"


def _copy_segments(src_dir: Path, dst_dir: Path, count: int) -> None:
    dst_dir.mkdir(parents=True, exist_ok=True)
    for i in range(1, count + 1):
        name = f"{i:04}.jsonl"
        data = (src_dir / name).read_bytes()
        workshop.atomic_write(dst_dir / name, data)


def _multi_manifest(route: Route, entries: list[dict], *, name: str | None = None) -> dict:
    return {
        "version": ROUTE_VERSION,
        "type": route.type_id,
        "name": route.name if name is None else name,
        "options": route.options,
        "subroutes": entries,
    }


class RouteStore:
    _lock = RLock()

    def __init__(self, directory=ROUTE_DIR):
        self.directory = Path(directory)

    def create(self, name, area, waypoint, origin, *, type_id, options=None):
        type_id = _type_id(type_id)
        options = _options({} if options is None else options)
        if not name.strip():
            raise ValueError("Missing route name")
        origin = _origin(area, waypoint, origin)
        key = str(uuid4())
        # Windows creates TemporaryDirectory with an owner-only ACL. A normal directory
        # inherits user_data permissions, so Explorer can copy a route recorded under UAC.
        folder = self.directory / key
        with self._lock:
            self.directory.mkdir(parents=True, exist_ok=True)
            folder.mkdir()
            try:
                _ensure_meta(folder)
                _write_lines(
                    folder / "route.json",
                    [
                        {
                            "version": ROUTE_VERSION,
                            "type": type_id,
                            "name": name.strip(),
                            "area": area.id,
                            "waypoint": waypoint.id,
                            "origin": origin,
                            "options": options,
                        }
                    ],
                )
            except BaseException:
                (folder / ROUTE_META_NAME).unlink(missing_ok=True)
                folder.rmdir()
                raise
        return self.load(key)

    def _folder(self, key):
        if not _valid_route_key(key):
            raise ValueError("Invalid route directory")
        folder = self.directory / key
        if folder.is_symlink() or folder.is_junction():
            raise ValueError("Invalid route directory")
        return folder

    def load(self, key):
        # Accept renamed directories when a user copies a route between installations.
        folder = self._folder(key)
        with self._lock:
            data = json.loads((folder / "route.json").read_text(encoding="utf-8"))
            version = data.get("version") if isinstance(data, dict) else None
            if type(version) is not int or version != ROUTE_VERSION:
                raise ValueError(f"Unsupported route version {version!r} in {key}, expected {ROUTE_VERSION}")
            if not isinstance(data.get("name"), str) or not data["name"].strip():
                raise ValueError(f"Invalid route manifest in {key}")
            type_id = _type_id(data.get("type"))
            options = _options(data.get("options"))
            if "subroutes" in data:
                if data.keys() != {"version", "type", "name", "options", "subroutes"}:
                    raise ValueError(f"Invalid route manifest in {key}")
                raw_subs = data["subroutes"]
                if not isinstance(raw_subs, list) or not raw_subs:
                    raise ValueError(f"Invalid route subroutes in {key}")
                if any(folder.glob("*.jsonl")):
                    raise ValueError(f"Unexpected root segments in multi-subroute route {key}")
                subs_root = folder / SUBROUTES_DIR
                if subs_root.is_symlink() or subs_root.is_junction():
                    raise ValueError(f"Invalid subroutes directory in {key}")
                seen_ids = set()
                subs = []
                allowed = {"id", "name", "area", "waypoint", "origin", "options"}
                required = {"id", "area", "waypoint", "origin"}
                for entry in raw_subs:
                    if (
                        not isinstance(entry, dict)
                        or not required <= set(entry) <= allowed
                        or type(entry["area"]) is not int
                        or type(entry["waypoint"]) is not int
                    ):
                        raise ValueError(f"Invalid subroute manifest in {key}")
                    sub_id = _subroute_id(entry["id"])
                    if sub_id.casefold() in seen_ids:
                        raise ValueError(f"Duplicate subroute id {sub_id!r} in {key}")
                    seen_ids.add(sub_id.casefold())
                    sub_name = _subroute_name(entry.get("name", ""))
                    sub_options = _options(entry.get("options", {}))
                    area = map_catalog()[entry["area"]]
                    waypoint = area.waypoint(entry["waypoint"])
                    origin = _origin(area, waypoint, entry["origin"])
                    sub_dir = subs_root / sub_id
                    origin, points = _read_segment_headers(sub_dir, area, waypoint, origin)
                    subs.append(SubRoute(sub_dir, sub_id, sub_name, area.id, waypoint.id, origin, points, sub_options))
                _ensure_meta(folder)
                return Route.of(folder, data["name"], type_id, subs, options)

            if (
                data.keys() != {"version", "type", "name", "area", "waypoint", "origin", "options"}
                or type(data["area"]) is not int
                or type(data["waypoint"]) is not int
            ):
                raise ValueError(f"Invalid route manifest in {key}")
            area = map_catalog()[data["area"]]
            waypoint = area.waypoint(data["waypoint"])
            origin = _origin(area, waypoint, data["origin"])
            # Read only headers in the editor. Playback validates observations and continuity.
            origin, points = _read_segment_headers(folder, area, waypoint, origin)
            _ensure_meta(folder)
            return Route(folder, data["name"], area.id, waypoint.id, origin, type_id, points, options)

    def folders(self):
        with self._lock:
            return sorted(file.parent.name for file in self.directory.glob("*/route.json"))

    def set_type(self, route: Route, type_id: str) -> Route:
        """Switch behavior without rewriting recordings or discarding custom options."""
        type_id = _type_id(type_id)
        with workshop.editing(route.directory), self._lock:
            current = self.load(route.directory.name)
            if current != route:
                raise ValueError("Route changed while editing")
            if current.type_id == type_id:
                return current
            manifest = current.directory / "route.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["type"] = type_id
            _write_lines(manifest, [data])
            return replace(current, type_id=type_id)

    def rename(self, route: Route, name: str) -> Route:
        name = name.strip()
        if not name:
            raise ValueError("Missing route name")
        with workshop.editing(route.directory), self._lock:
            current = self.load(route.directory.name)
            if current != route:
                raise ValueError("Route changed while editing")
            if current.name == name:
                return current
            manifest = current.directory / "route.json"
            data = json.loads(manifest.read_text(encoding="utf-8"))
            data["name"] = name
            _write_lines(manifest, [data])
            return replace(current, name=name)

    def _prepare_multi(self, current: Route) -> tuple[list[dict], list[Path], list[Path]]:
        """Return (manifest entries, created dirs to clean on error, root jsonls to remove after commit)."""
        if current.is_multi:
            return [sub.manifest_entry() for sub in current.subroutes], [], []
        first = current.subroutes[0]
        first_id = _next_subroute_id(current.directory, set())
        first_dir = current.directory / SUBROUTES_DIR / first_id
        _copy_segments(current.directory, first_dir, len(first.points))
        entry = {
            "id": first_id,
            "name": first.name,
            "area": first.area_id,
            "waypoint": first.waypoint_id,
            "origin": first.origin,
            "options": first.options,
        }
        old_files = [current.directory / f"{i:04}.jsonl" for i in range(1, len(first.points) + 1)]
        return [entry], [first_dir], old_files

    def add_subroute(self, route: Route, area, waypoint, origin, *, name: str = "", options=None) -> Route:
        name = _subroute_name(name)
        options = _options({} if options is None else options)
        origin = _origin(area, waypoint, origin)
        with workshop.editing(route.directory), self._lock:
            current = self.load(route.directory.name)
            if current != route:
                raise ValueError("Route changed while editing")
            created: list[Path] = []
            try:
                entries, created, old_files = self._prepare_multi(current)
                used = {entry["id"].casefold() for entry in entries}
                new_id = _next_subroute_id(current.directory, used)
                new_dir = current.directory / SUBROUTES_DIR / new_id
                new_dir.mkdir(parents=True, exist_ok=True)
                created.append(new_dir)
                entries.append(
                    {
                        "id": new_id,
                        "name": name,
                        "area": area.id,
                        "waypoint": waypoint.id,
                        "origin": origin,
                        "options": options,
                    }
                )
                _write_lines(current.directory / "route.json", [_multi_manifest(current, entries)])
            except BaseException:
                for path in reversed(created):
                    shutil.rmtree(path, ignore_errors=True)
                raise
            for old in old_files:
                old.unlink(missing_ok=True)
            return self.load(current.directory.name)

    def _validated_subroutes(self, source_keys):
        if not source_keys:
            raise ValueError("Select at least one route")
        collected = []
        for key in source_keys:
            source = self.load(key)
            if not source.runnable:
                raise ValueError(f"Route {source.name!r} has an empty subroute")
            for sub in source.subroutes:
                for i in range(len(sub.points)):
                    sub.segment(i)
                collected.append((sub, sub.name or source.name, {**source.options, **sub.options}))
        return collected

    def import_subroutes(self, route: Route, source_keys) -> Route:
        with workshop.editing(route.directory), self._lock:
            current = self.load(route.directory.name)
            if current != route:
                raise ValueError("Route changed while editing")
            collected = self._validated_subroutes(source_keys)
            created: list[Path] = []
            try:
                entries, created, old_files = self._prepare_multi(current)
                used = {entry["id"].casefold() for entry in entries}
                for sub, sub_name, sub_options in collected:
                    new_id = _next_subroute_id(current.directory, used)
                    used.add(new_id.casefold())
                    new_dir = current.directory / SUBROUTES_DIR / new_id
                    _copy_segments(sub.directory, new_dir, len(sub.points))
                    created.append(new_dir)
                    entries.append(
                        {
                            "id": new_id,
                            "name": sub_name,
                            "area": sub.area_id,
                            "waypoint": sub.waypoint_id,
                            "origin": sub.origin,
                            "options": sub_options,
                        }
                    )
                _write_lines(current.directory / "route.json", [_multi_manifest(current, entries)])
            except BaseException:
                for path in reversed(created):
                    shutil.rmtree(path, ignore_errors=True)
                raise
            for old in old_files:
                old.unlink(missing_ok=True)
            return self.load(current.directory.name)

    def merge(self, name: str, source_keys, *, type_id: str, options=None) -> Route:
        name = name.strip()
        if not name:
            raise ValueError("Missing route name")
        type_id = _type_id(type_id)
        options = _options({} if options is None else options)
        with self._lock:
            collected = self._validated_subroutes(source_keys)
            key = str(uuid4())
            folder = self.directory / key
            self.directory.mkdir(parents=True, exist_ok=True)
            folder.mkdir()
            try:
                _ensure_meta(folder)
                entries = []
                for index, (sub, sub_name, sub_options) in enumerate(collected, 1):
                    sub_id = f"{index:04}"
                    _copy_segments(sub.directory, folder / SUBROUTES_DIR / sub_id, len(sub.points))
                    entries.append(
                        {
                            "id": sub_id,
                            "name": sub_name,
                            "area": sub.area_id,
                            "waypoint": sub.waypoint_id,
                            "origin": sub.origin,
                            "options": sub_options,
                        }
                    )
                _write_lines(
                    folder / "route.json",
                    [
                        {
                            "version": ROUTE_VERSION,
                            "type": type_id,
                            "name": name,
                            "options": options,
                            "subroutes": entries,
                        }
                    ],
                )
            except BaseException:
                shutil.rmtree(folder, ignore_errors=True)
                raise
            return self.load(key)

    def rename_subroute(self, route: Route, subroute: int, name: str) -> Route:
        name = _subroute_name(name)
        with workshop.editing(route.directory), self._lock:
            current = self.load(route.directory.name)
            if current != route or not 0 <= subroute < len(current.subroutes):
                raise ValueError("Route changed while editing")
            if current.subroutes[subroute].name == name:
                return current
            created: list[Path] = []
            try:
                entries, created, old_files = self._prepare_multi(current)
                entries[subroute]["name"] = name
                _write_lines(current.directory / "route.json", [_multi_manifest(current, entries)])
            except BaseException:
                for path in reversed(created):
                    shutil.rmtree(path, ignore_errors=True)
                raise
            for old in old_files:
                old.unlink(missing_ok=True)
            return self.load(current.directory.name)

    def reorder_subroutes(self, route: Route, order) -> Route:
        order = list(order)
        with workshop.editing(route.directory), self._lock:
            current = self.load(route.directory.name)
            if current != route:
                raise ValueError("Route changed while editing")
            if sorted(order) != list(range(len(current.subroutes))):
                raise ValueError("Invalid subroute order")
            if order == list(range(len(current.subroutes))):
                return current
            entries = [current.subroutes[i].manifest_entry() for i in order]
            _write_lines(current.directory / "route.json", [_multi_manifest(current, entries)])
            return self.load(current.directory.name)

    def remove_subroute(self, route: Route, subroute: int) -> Route:
        with workshop.editing(route.directory), self._lock:
            current = self.load(route.directory.name)
            if current != route or not 0 <= subroute < len(current.subroutes):
                raise ValueError("Route changed while editing")
            if len(current.subroutes) <= 1:
                raise ValueError("Cannot remove the only subroute")
            removed = current.subroutes[subroute]
            entries = [sub.manifest_entry() for i, sub in enumerate(current.subroutes) if i != subroute]
            _write_lines(current.directory / "route.json", [_multi_manifest(current, entries)])
            if removed.id:
                shutil.rmtree(removed.directory, ignore_errors=True)
            return self.load(current.directory.name)

    def delete(self, key):
        with self._lock:
            root = self.directory.resolve(strict=True)
            folder = self._folder(key).resolve(strict=True)
            if folder.parent != root or folder != root / key or not (folder / "route.json").is_file():
                raise ValueError("Invalid route directory")
            if workshop.managed(folder):
                raise workshop.error(workshop.UNINSTALL)
            # Move the whole folder in one operation, including recordings copied from another installation.
            directory = QFile(str(folder))
            if not directory.moveToTrash():
                raise OSError(directory.errorString())

    def save_segment(self, route, index, path, *, options=None, subroute: int = 0):
        with workshop.editing(route.directory), self._lock:
            current = self.load(route.directory.name)
            if current != route or not 0 <= subroute < len(current.subroutes):
                raise ValueError("Route changed during recording")
            sub = current.subroutes[subroute]
            if not 0 <= index <= len(sub.points):
                raise ValueError("Route changed during recording")
            if len(path) < 2:
                raise ValueError("Missing route observations")
            start, end = _xz(path[0].xz), _xz(path[-1].xz)
            if not sub.can_start(index, start):
                raise ValueError("Recording does not connect to the route origin")
            if index + 1 < len(sub.points):
                with (sub.directory / f"{index + 2:04}.jsonl").open(encoding="utf-8") as stream:
                    following, _ = _read_header(stream)
                if math.dist(end, following) > POINT_RADIUS:
                    raise DisconnectedSegment("Recording does not connect to the next segment")
            if options is None:
                options = sub.points[index].options if index < len(sub.points) else {}
            point = RoutePoint(end, _options(options))
            sub.directory.mkdir(parents=True, exist_ok=True)
            _write_lines(
                sub.directory / f"{index + 1:04}.jsonl",
                chain([{"start": start, "end": end, "options": options}], (p.dump() for p in path)),
            )
            points = (*sub.points[:index], point, *sub.points[index + 1 :])
            if not current.is_multi:
                return replace(current, origin=start if index == 0 else current.origin, points=points)
            updated_sub = replace(sub, origin=start if index == 0 else sub.origin, points=points)
            subroutes = (*current.subroutes[:subroute], updated_sub, *current.subroutes[subroute + 1 :])
            return Route.of(current.directory, current.name, current.type_id, subroutes, current.options)


route_store = RouteStore()
