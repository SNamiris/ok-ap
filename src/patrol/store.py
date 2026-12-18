"""Editable world-space flight plans. No recording or Python execution is needed to browse them."""

import json
import math
from dataclasses import asdict, dataclass, field, replace
from itertools import pairwise
from pathlib import Path
from threading import RLock
from uuid import uuid4

from PySide6.QtCore import QFile

from src.core.strategies import uses_builtin
from src.core.user_data import PATROL_DIR
from src.data.game_map import map_catalog
from src.workshop import store as workshop

_POSITION_LIMIT = 1e9


def departures(area):
    return tuple(p for p in area.waypoints if p.spawn_xz is not None and p.target_scene_id == area.scene_id)


def _validate_options(options, *, builtin):
    if not isinstance(options, dict):
        raise ValueError("Patrol options must be a JSON object")
    interval = options.get("switch_interval", 0)
    if type(interval) not in (int, float) or not 0 <= interval <= 3600:
        raise ValueError("Invalid patrol switch interval")
    # Existing scripts are free to use their own calibration format and units.
    if not builtin:
        return options
    if "launch_height" in options:
        _validate_start_height(options["launch_height"], required=True)
    for key in ("ascent_speed", "descent_speed", "cruise_speed"):
        if key not in options:
            continue
        speed = options[key]
        # Reject even positive values that overflow a travel time or hold duration.
        try:
            if (
                type(speed) in (int, float)
                and speed > 0
                and math.isfinite(speed)
                and math.isfinite(_POSITION_LIMIT / speed)
            ):
                continue
        except OverflowError:
            pass
        raise ValueError(f"Invalid patrol speed: {key}")
    return options


def _validate_start_height(height, *, required=False):
    if height is None and not required:
        return None
    if type(height) not in (int, float) or not -1000 <= height <= 1000:
        raise ValueError("Invalid patrol start height")
    return height


@dataclass(frozen=True)
class PatrolPoint:
    x: float
    z: float
    height: float = 0
    options: dict = field(default_factory=dict)

    @property
    def xz(self):
        return self.x, self.z


@dataclass(frozen=True)
class PatrolSubroute:
    area_id: int
    waypoint_id: int
    points: tuple[PatrolPoint, ...] = ()
    name: str = ""
    options: dict = field(default_factory=dict)
    start_height: float | None = None

    @property
    def area(self):
        return map_catalog()[self.area_id]

    @property
    def origin(self):
        return self.area.waypoint(self.waypoint_id).spawn_xz

    @property
    def path(self):
        return (self.origin, *(p.xz for p in self.points))

    @property
    def distance(self):
        return sum(math.dist(a, b) for a, b in pairwise(self.path))

    def document(self):
        doc = {
            "name": self.name,
            "area": self.area_id,
            "waypoint": self.waypoint_id,
            "points": [asdict(p) for p in self.points],
            "options": self.options,
        }
        if self.start_height is not None:
            doc["start_height"] = self.start_height
        return doc


def _parse_subroute(doc, *, builtin, allow_name=True):
    if (
        not isinstance(doc, dict)
        or type(doc.get("area")) is not int
        or doc["area"] not in map_catalog()
        or type(doc.get("waypoint")) is not int
        or not isinstance(doc.get("points"), list)
    ):
        raise ValueError("Invalid patrol subroute")
    name = doc.get("name", "") if allow_name else ""
    if not isinstance(name, str):
        raise ValueError("Invalid patrol subroute name")
    options = _validate_options(doc.get("options", {}), builtin=builtin)
    start_height = _validate_start_height(doc.get("start_height")) if "start_height" in doc else None
    area = map_catalog()[doc["area"]]
    if area.waypoint(doc["waypoint"]) not in departures(area):
        raise ValueError("Patrol needs a local teleport with a known arrival position")
    projection = area.projection
    points = []
    for index, row in enumerate(doc["points"], 1):
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("options", {}), dict)
            or not all(
                type(n) in (int, float) and -_POSITION_LIMIT < n < _POSITION_LIMIT
                for n in (row.get("x"), row.get("z"), row.get("height", 0))
            )
        ):
            raise ValueError(f"Invalid patrol point {index}")
        point = PatrolPoint(row["x"], row["z"], row.get("height", 0), row.get("options", {}))
        x, y = projection.world_to_pixel(*point.xz)
        if not (0 <= x < projection.width and 0 <= y < projection.height and abs(point.height) <= 1000):
            raise ValueError(f"Patrol point {index} outside map or height range")
        points.append(point)
    return PatrolSubroute(area.id, doc["waypoint"], tuple(points), name.strip(), options, start_height)


@dataclass(frozen=True)
class Patrol:
    directory: Path
    name: str
    area_id: int
    waypoint_id: int
    points: tuple[PatrolPoint, ...] = ()
    options: dict = field(default_factory=dict)
    start_height: float | None = None
    _subroutes: tuple[PatrolSubroute, ...] | None = field(default=None, repr=False)
    # Selected by the loader from the verified package, never by a JSON flag.
    builtin: bool = field(default=True, repr=False, compare=False)

    def __post_init__(self):
        if self._subroutes is not None:
            if not self._subroutes:
                raise ValueError("Patrol needs at least one subroute")
            first = self._subroutes[0]
            if len(self._subroutes) == 1 and not first.name and not first.options:
                object.__setattr__(self, "area_id", first.area_id)
                object.__setattr__(self, "waypoint_id", first.waypoint_id)
                object.__setattr__(self, "points", first.points)
                object.__setattr__(self, "start_height", first.start_height)
                object.__setattr__(self, "_subroutes", None)
            else:
                object.__setattr__(self, "area_id", first.area_id)
                object.__setattr__(self, "waypoint_id", first.waypoint_id)
                object.__setattr__(self, "start_height", first.start_height)
                object.__setattr__(self, "points", tuple(p for sub in self._subroutes for p in sub.points))

    @classmethod
    def of(cls, directory, name, subroutes, options=None, *, builtin=True):
        subs = tuple(subroutes)
        if not subs:
            raise ValueError("Patrol needs at least one subroute")
        first = subs[0]
        return cls(
            directory,
            name,
            first.area_id,
            first.waypoint_id,
            (),
            {} if options is None else options,
            first.start_height,
            _subroutes=subs,
            builtin=builtin,
        )

    @property
    def is_multi(self):
        return self._subroutes is not None

    @property
    def subroutes(self) -> tuple[PatrolSubroute, ...]:
        if self._subroutes is not None:
            return self._subroutes
        return (PatrolSubroute(self.area_id, self.waypoint_id, self.points, "", {}, self.start_height),)

    @property
    def runnable(self):
        return bool(self.subroutes) and all(sub.points for sub in self.subroutes)

    @property
    def areas(self) -> tuple[int, ...]:
        return tuple(dict.fromkeys(sub.area_id for sub in self.subroutes))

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

    @property
    def area(self):
        return map_catalog()[self.area_id]

    @property
    def origin(self):
        return self.area.waypoint(self.waypoint_id).spawn_xz

    @property
    def path(self):
        return self.subroutes[0].path

    def document(self):
        if self._subroutes is None:
            doc = {
                "version": 1,
                "name": self.name,
                "area": self.area_id,
                "waypoint": self.waypoint_id,
                "points": [asdict(p) for p in self.points],
                "options": self.options,
            }
            if self.start_height is not None:
                doc["start_height"] = self.start_height
            return doc
        return {
            "version": 1,
            "name": self.name,
            "options": self.options,
            "subroutes": [sub.document() for sub in self.subroutes],
        }

    @classmethod
    def parse(cls, directory, data, *, builtin=True):
        doc = json.loads(data)
        if (
            not isinstance(doc, dict)
            or type(doc.get("version")) is not int
            or doc["version"] != 1
            or not isinstance(doc.get("name"), str)
            or not doc["name"].strip()
        ):
            raise ValueError("Invalid patrol.json")
        if "subroutes" in doc:
            options = _validate_options(doc.get("options", {}), builtin=builtin)
            if any(key in doc for key in ("area", "waypoint", "points", "start_height")):
                raise ValueError("Invalid patrol.json")
            raw_subs = doc["subroutes"]
            if not isinstance(raw_subs, list) or not raw_subs:
                raise ValueError("Invalid patrol subroutes")
            allowed = {"name", "area", "waypoint", "points", "options", "start_height"}
            subs = []
            for entry in raw_subs:
                if not isinstance(entry, dict) or not set(entry) <= allowed:
                    raise ValueError("Invalid patrol subroute")
                subs.append(_parse_subroute(entry, builtin=builtin))
            json.dumps(doc, allow_nan=False)
            return cls.of(directory, doc["name"], subs, options, builtin=builtin)
        sub = _parse_subroute(doc, builtin=builtin, allow_name=False)
        json.dumps(doc, allow_nan=False)
        return cls(
            directory,
            doc["name"],
            sub.area_id,
            sub.waypoint_id,
            sub.points,
            sub.options,
            sub.start_height,
            builtin=builtin,
        )

    @property
    def distance(self):
        return sum(sub.distance for sub in self.subroutes)


class PatrolStore:
    _lock = RLock()

    def __init__(self, directory=PATROL_DIR):
        self.directory = Path(directory)

    def folder(self, key):
        if not isinstance(key, str) or not key.strip() or key in (".", "..") or Path(key).name != key:
            raise ValueError("Invalid patrol directory")
        folder = self.directory / key
        if folder.is_symlink() or folder.is_junction():
            raise ValueError("Invalid patrol directory")
        return folder

    def folders(self):
        return sorted(p.parent.name for p in self.directory.glob("*/patrol.json"))

    def load(self, key, *, initialize_meta=True):
        """Read-only even for old callers passing initialize_meta=True."""
        folder = self.folder(key)
        with self._lock:
            return Patrol.parse(folder, (folder / "patrol.json").read_bytes(), builtin=uses_builtin("patrol", folder))

    def load_for_run(self, key):
        plan = self.load(key)
        if not plan.runnable:
            raise ValueError("Patrol needs at least one point in each subroute")
        workshop.check_execution(plan.directory)
        return plan

    def _write(self, plan):
        data = json.dumps(plan.document(), ensure_ascii=False, allow_nan=False, indent=2).encode()
        builtin = not plan.directory.exists() or uses_builtin("patrol", plan.directory)
        checked = Patrol.parse(plan.directory, data, builtin=builtin)
        workshop.atomic_write(plan.directory / "patrol.json", data)
        return checked

    def create(self, name, area_id, waypoint_id):
        folder = self.folder(str(uuid4()))
        with self._lock:
            self._write(Patrol(folder, name.strip(), area_id, waypoint_id))
            return self.load(folder.name)

    def update(self, plan, **changes):
        folder = self.folder(plan.directory.name)
        with workshop.editing(folder), self._lock:
            if self.load(folder.name) != plan:
                raise ValueError("Patrol changed while editing. Reload it before saving.")
            if "subroutes" in changes:
                subroutes = changes.pop("subroutes")
                name = changes.pop("name", plan.name)
                options = changes.pop("options", plan.options)
                if changes:
                    raise TypeError(f"Unexpected patrol update fields with subroutes: {', '.join(changes)}")
                updated = Patrol.of(plan.directory, name, subroutes, options)
            else:
                if plan.is_multi and any(
                    key in changes for key in ("area_id", "waypoint_id", "points", "start_height")
                ):
                    raise ValueError("Pass subroutes when editing a multi-subroute patrol")
                updated = replace(plan, **changes)
            return self._write(updated)

    def _collect_subroutes(self, source_keys):
        if not source_keys:
            raise ValueError("Select at least one patrol")
        collected = []
        for key in source_keys:
            source = self.load(key)
            if not source.runnable:
                raise ValueError(f"Patrol {source.name!r} has an empty subroute")
            for sub in source.subroutes:
                collected.append(
                    PatrolSubroute(
                        sub.area_id,
                        sub.waypoint_id,
                        sub.points,
                        sub.name or source.name,
                        {**source.options, **sub.options},
                        sub.start_height,
                    )
                )
        return tuple(collected)

    def merge(self, name, source_keys, *, options=None):
        name = name.strip()
        if not name:
            raise ValueError("Missing patrol name")
        with self._lock:
            subs = self._collect_subroutes(source_keys)
            folder = self.folder(str(uuid4()))
            self._write(Patrol.of(folder, name, subs, {} if options is None else options))
            return self.load(folder.name)

    def import_subroutes(self, plan, source_keys):
        folder = self.folder(plan.directory.name)
        with workshop.editing(folder), self._lock:
            if self.load(folder.name) != plan:
                raise ValueError("Patrol changed while editing. Reload it before saving.")
            imported = self._collect_subroutes(source_keys)
            return self._write(Patrol.of(plan.directory, plan.name, (*plan.subroutes, *imported), plan.options))

    def delete(self, plan):
        folder = self.folder(plan.directory.name)
        with self._lock:
            if workshop.managed(folder):
                raise workshop.error(workshop.UNINSTALL)
            if self.load(folder.name) != plan:
                raise ValueError("Patrol changed while editing")
            directory = QFile(str(folder.resolve(strict=True)))
            if not directory.moveToTrash():
                raise OSError(directory.errorString())


patrol_store = PatrolStore()
