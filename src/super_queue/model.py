"""Versioned plan data. Calendar triggers use civil time and intervals use epoch seconds."""

import json
import math
from copy import deepcopy
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from time import time as timestamp
from uuid import uuid4


def new_id():
    return uuid4().hex


def number(value, minimum=0):
    return type(value) in (int, float) and math.isfinite(value) and value >= minimum


def valid_id(value):
    return isinstance(value, str) and len(value) == 32 and all(ch in "0123456789abcdef" for ch in value)


def _valid_replenishment_interval(seconds):
    return type(seconds) is int and 60 <= seconds <= 86400


def digest(data):
    return sha256(json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Schedule:
    mode: str = "daily"
    clock: str = "08:00"
    day: str = ""  # first day for one-offs and anchored intervals
    weekday: int = 0
    interval: int = 3600
    grace: int = 600
    wake: bool = False
    wake_since: float = 0

    def __post_init__(self):
        if self.mode not in ("once", "daily", "weekly", "interval"):
            raise ValueError("Invalid schedule")
        if time.fromisoformat(self.clock).strftime("%H:%M") != self.clock:
            raise ValueError("Invalid time")
        if self.mode in ("once", "interval"):
            date.fromisoformat(self.day)
        if not (
            type(self.interval) is int
            and self.interval > 0
            and type(self.grace) is int
            and self.grace >= 0
            and type(self.weekday) is int
            and 0 <= self.weekday <= 6
            and type(self.wake) is bool
            and type(self.wake_since) in (int, float)
            and 0 <= self.wake_since < 253402300800
        ):
            raise ValueError("Invalid recurrence")

    def timing_rule(self, offset: int | None) -> list:
        """Only active calendar fields affect the formal timing key."""
        values = [offset, self.mode, self.clock]
        if self.mode in ("once", "interval"):
            values.append(self.day)
        if self.mode == "weekly":
            values.append(self.weekday)
        if self.mode == "interval":
            values.append(self.interval)
        return values

    def is_late(self, now: float, slot: float) -> bool:
        """The configured tolerance is in whole seconds, including the due second."""
        return math.floor(now - slot) > self.grace

    def window(self, now: float, offset: int | None = None) -> tuple[float | None, float | None]:
        """Latest due occurrence and next one. Never enumerate missed intervals."""
        zone = timezone(timedelta(minutes=offset)) if offset is not None else None
        clock = time.fromisoformat(self.clock)

        def at(day):
            local = datetime.combine(day, clock, tzinfo=zone)
            stamp = local.timestamp()
            # fold=0 chooses the first occurrence. Skip missing civil times.
            return stamp if datetime.fromtimestamp(stamp, zone) == local else None

        if self.mode in ("once", "interval"):
            anchor = at(date.fromisoformat(self.day))
            if anchor is None:
                return None, None
            if now < anchor:
                return None, anchor
            if self.mode == "once":
                return anchor, None
            last = anchor + math.floor((now - anchor) / self.interval) * self.interval
            return last, last + self.interval
        today = datetime.fromtimestamp(now, zone).date()
        step = 1
        if self.mode == "weekly":
            today -= timedelta(days=(today.weekday() - self.weekday) % 7)
            step = 7
        latest = None
        for shift in range(-2, 3):
            stamp = at(today + timedelta(days=shift * step))
            if stamp is not None:
                if stamp > now:
                    return latest, stamp
                latest = stamp
        return latest, None


@dataclass(frozen=True)
class Member:
    kind: str
    target: str
    id: str = field(default_factory=new_id)
    label: str = ""
    enabled: bool = True
    schedule: Schedule | None = None
    cooldown: int = 0
    from_start: bool = False
    retries: int = 2
    pause_on_failure: bool = False
    stall_timeout: int = 900
    options: dict = field(default_factory=dict)
    children: tuple["Member", ...] = ()
    min_cycle_ms: int = 0
    depends_on: tuple[str, ...] = ()
    retry_interval: int | None = None
    on_failure: str = "skip"

    def __post_init__(self):
        if (
            self.kind
            not in ("route", "patrol", "order", "task", "production", "group", "difficulty", "replenish", "daily_step")
            or not isinstance(self.target, str)
            or not self.target.strip()
            or (self.kind != "production" and not valid_id(self.id))
            or not isinstance(self.label, str)
            or not isinstance(self.options, dict)
            or not all(isinstance(key, str) for key in self.options)
            or not all(
                type(n) is int and 0 <= n <= 2147483647
                for n in (self.cooldown, self.retries, self.stall_timeout, self.min_cycle_ms)
            )
            or self.retries > 20
            or self.on_failure not in ("skip", "tail", "end_group", "stop")
            or (
                self.retry_interval is not None
                and (type(self.retry_interval) is not int or not 0 <= self.retry_interval <= 2147483647)
            )
            or not isinstance(self.children, tuple)
            or not isinstance(self.depends_on, tuple)
            or not all(valid_id(uid) for uid in self.depends_on)
            or not all(type(b) is bool for b in (self.enabled, self.from_start, self.pause_on_failure))
            or (self.schedule is not None and not isinstance(self.schedule, Schedule))
        ):
            raise ValueError("Invalid member")
        if self.kind == "group":
            self._validate_group()
        elif self.children or self.min_cycle_ms:
            raise ValueError("Only a group can have children or a minimum cycle time")
        if self.kind == "replenish":
            if self.target != "terminal":
                raise ValueError("Invalid replenishment target")
            if self.options and (
                self.options.keys() != {"route_group", "interval"}
                or not valid_id(self.options["route_group"])
                or not _valid_replenishment_interval(self.options["interval"])
            ):
                raise ValueError("Invalid terminal replenishment")
        if (
            self.kind == "daily_step"
            and self.target == "replenish"
            and (self.options.keys() - {"section"} or not isinstance(self.options.get("section", ""), str))
        ):
            raise ValueError("Invalid daily replenishment")
        if self.kind in ("group", "route") and "replenish" in self.options:
            rule = self.options["replenish"]
            if (
                not isinstance(rule, dict)
                or rule.keys() != {"interval"}
                or not _valid_replenishment_interval(rule["interval"])
            ):
                raise ValueError("Invalid route replenishment")
        if self.kind == "difficulty":
            level = self.options.get("level")
            minimum = {"100000": 1, "101000": 2}.get(self.target)
            if minimum is None or type(level) is not int or not minimum <= level <= 7:
                raise ValueError("Invalid map difficulty")
        if self.kind in ("route", "patrol") and (
            Path(self.target).name != self.target or self.target in (".", "..") or ":" in self.target
        ):
            raise ValueError("Invalid folder")
        if self.kind == "order":
            quantity = self.options.get("quantity", 1)
            if not self.target.isdecimal():
                from src.data.home_orders import FOOD_PRIORITIES

                if self.target not in map(str, FOOD_PRIORITIES):
                    raise ValueError("Invalid order")
            if (
                type(quantity) is not int
                or not 1 <= quantity <= 99999
                or type(self.options.get("kiln", False)) is not bool
            ):
                raise ValueError("Invalid order")

    @property
    def is_production_cycle(self) -> bool:
        return self.kind == "group" and self.options.get("production_cycle") is True

    def _validate_group(self):
        # A dependency can only refer to an earlier step. This also rules out cycles.
        seen = set()
        enabled = set()
        for step in self.children:
            if (
                not isinstance(step, Member)
                or step.kind in ("group", "production")
                or step.schedule is not None
                or step.cooldown
                or step.id == self.id
                or step.id in seen
                or not set(step.depends_on) <= (enabled if step.enabled else seen)
            ):
                raise ValueError("Invalid group step")
            seen.add(step.id)
            if step.enabled:
                enabled.add(step.id)
        if not enabled:
            raise ValueError("A group needs at least one enabled step")
        if "production_cycle" in self.options and (
            not self.is_production_cycle
            or len(self.options) != 1
            or len(self.children) != 1
            or self.children[0].kind != "replenish"
            or self.children[0].options
        ):
            raise ValueError("A production cycle can only repeat a single terminal round")

    def copy_row(self):
        """Give a new preset reference its own timing, checkpoints and dependency IDs."""
        ids = {step.id: new_id() for step in self.children}
        children = tuple(
            replace(
                step,
                id=ids[step.id],
                options=deepcopy(step.options),
                depends_on=tuple(ids[uid] for uid in step.depends_on),
            )
            for step in self.children
        )
        # Copies have new timing keys and must not arm a second unattended launch.
        schedule = replace(self.schedule, wake=False, wake_since=0) if self.schedule else None
        return replace(self, id=new_id(), schedule=schedule, options=deepcopy(self.options), children=children)

    @classmethod
    def parse(cls, row, *, child=False):
        if not isinstance(row, dict) or "id" not in row:
            raise ValueError("Invalid member")
        values = row.copy()
        schedule = values.pop("schedule", None)
        steps = values.pop("children", ())
        dependencies = values.pop("depends_on", ())
        if (
            not isinstance(steps, (list, tuple))
            or not isinstance(dependencies, (list, tuple))
            or (child and (steps or values.get("kind") == "group"))
        ):
            raise ValueError("Invalid group")
        return cls(
            **values,
            schedule=None if schedule is None else Schedule(**schedule),
            children=tuple(cls.parse(step, child=True) for step in steps),
            depends_on=tuple(dependencies),
        )


PRODUCTION = Member("production", "production", id="production")


def production_group(name: str) -> Member:
    """Only repeat production. An order in this group would keep registering new demand."""
    return Member(
        "group",
        name,
        options={"production_cycle": True},
        children=(Member("replenish", "terminal", retries=0),),
    )


@dataclass(frozen=True)
class Plan:
    """A reusable queue definition. Each launch supplies its own settings and timing history."""

    members: tuple[Member, ...] = ()
    id: str = field(default_factory=new_id)
    production: bool = True
    offset: int | None = None
    failure_limit: int = 3
    isolate_seconds: int = 1800
    version: int = 2
    repeat: bool = True
    shiny_policy: str = "stop"

    def __post_init__(self):
        if (
            type(self.version) is not int
            or self.version != 2
            or not valid_id(self.id)
            or type(self.production) is not bool
            or type(self.repeat) is not bool
            or self.shiny_policy not in ("stop", "risky", "map")
            or (self.offset is not None and (type(self.offset) is not int or not -720 <= self.offset <= 840))
            or not all(type(n) is int and 1 <= n <= 2147483647 for n in (self.failure_limit, self.isolate_seconds))
            or any(not isinstance(m, Member) or m.kind == "production" or m.depends_on for m in self.members)
        ):
            raise ValueError("Invalid queue plan")
        ids = []
        for row in self.members:
            for item in (row, *row.children):
                # Only the scheduler's ephemeral between-route visits carry group timing data.
                if item.kind == "replenish" and item.options:
                    raise ValueError("A plan cannot contain a runtime replenishment visit")
                ids.append(item.id)
        if len(ids) != len(set(ids)):
            raise ValueError("Duplicate queue member ID")

    @classmethod
    def parse(cls, raw):
        if not isinstance(raw, dict) or not {"id", "version", "members"} <= raw.keys():
            raise ValueError("Invalid plan header")
        data = raw.copy()
        data.pop("threshold", None)  # Older v2 plans allowed production to wait inside the visit.
        rows = data.pop("members")
        if not isinstance(rows, (list, tuple)):
            raise ValueError("Invalid queue members")
        return cls(tuple(Member.parse(row) for row in rows), **data)


def prepare_wakes(plan: Plan, previous: Plan | None, *, now: float | None = None) -> Plan:
    """Arm newly enabled wakeups from the next occurrence, never the previous grace window."""
    now = timestamp() if now is None else now
    prior = {}
    if previous is not None and plan.id == previous.id and plan.offset == previous.offset:
        prior = {row.id: row for row in previous.members}
    rows = []
    for row in plan.members:
        schedule = row.schedule
        if schedule is not None:
            since = 0
            if row.enabled and schedule.wake:
                old = prior.get(row.id)
                unchanged = (
                    old is not None
                    and old.enabled
                    and old.kind == row.kind
                    and (row.kind == "group" or old.target == row.target)
                    and old.schedule is not None
                    and old.schedule.wake
                    and old.options == row.options
                    and old.children == row.children
                    and old.schedule.timing_rule(plan.offset) == schedule.timing_rule(plan.offset)
                    and old.schedule.grace == schedule.grace
                )
                since = old.schedule.wake_since if unchanged else now
            if since != schedule.wake_since:
                row = replace(row, schedule=replace(schedule, wake_since=since))
        rows.append(row)
    return replace(plan, members=tuple(rows))
