"""Queue plans and per-member scheduling times."""

import json
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path

from src.core import queue_plans
from src.core.user_data import PRODUCTION_PLANS_FILE, QUEUE_PLANS_FILE, QUEUE_TIMING_FILE, queue_selection_file
from src.super_queue.model import Member, Plan, digest, number
from src.super_queue.scheduler import History


def plan_revision(plan: Plan) -> str:
    """Digest the parsed plan so GUI and remote edits compare the same version."""
    return digest(asdict(plan))


def _timing_key(plan: Plan, member: Member, account_id: str):
    # Labels, row order, lateness tolerance and hidden dialog fields do not change the trigger.
    rule = member.schedule.timing_rule(plan.offset) if member.schedule else None
    target = "" if member.kind == "group" else member.target
    return digest([plan.id, account_id, member.id, member.kind, target, rule])


def read_timing(path: Path) -> dict:
    try:
        records = json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}
    if not isinstance(records, dict):
        raise ValueError("Invalid queue timing file")
    return records


def timing_history(plan: Plan, member: Member, records: dict, *, account_id: str = "") -> History:
    key = _timing_key(plan, member, account_id)
    return _history(records[key]) if key in records else History()


def _history(data) -> History:
    if (
        not isinstance(data, dict)
        or not number(data.get("last_slot"), -1)
        or any(data.get(name) is not None and not number(data[name]) for name in ("start", "end"))
    ):
        raise ValueError("Invalid queue timing entry")
    return History(last_slot=data["last_slot"], start=data.get("start"), end=data.get("end"))


class TimingStore:
    """Keep the latest timestamps for timed rows and rows with a cooldown."""

    def __init__(self, plan: Plan, *, account_id: str = ""):
        self.keys = {
            m.id: _timing_key(plan, m, account_id) for m in plan.members if m.enabled and (m.schedule or m.cooldown)
        }
        self.records = read_timing(QUEUE_TIMING_FILE) if self.keys else {}

    def load(self) -> dict[str, History]:
        return {uid: _history(self.records[key]) for uid, key in self.keys.items() if key in self.records}

    def save(self, history: dict[str, History]):
        changed = {}
        for uid, key in self.keys.items():
            h = history[uid]
            if h.last_slot < 0 and h.start is None:
                continue
            times = {"last_slot": h.last_slot, "start": h.start, "end": h.end}
            if self.records.get(key) != times:
                changed[key] = times
        if not changed:
            return
        from src.workshop.store import atomic_write

        # Never dispatch a second executor's stale claim, or overwrite another plan's history.
        with queue_plans.write_lock(QUEUE_TIMING_FILE):
            records = read_timing(QUEUE_TIMING_FILE)
            if any(records.get(key) != self.records.get(key) for key in changed):
                raise ValueError("Queue timing changed during execution")
            records.update(changed)
            atomic_write(QUEUE_TIMING_FILE, json.dumps(records, separators=(",", ":"), allow_nan=False).encode())
            self.records.update(changed)


def plan_names(path=QUEUE_PLANS_FILE):
    return queue_plans.plan_names(path)


def saved_plans(path=QUEUE_PLANS_FILE):
    """Do not let one malformed plan hide all other saved plans."""
    for name, raw in queue_plans.read_plans(path).items():
        try:
            plan = Plan.parse(raw)
            # json.loads accepts NaN and Infinity, which cannot be versioned or saved.
            json.dumps(raw, allow_nan=False)
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            continue
        yield name, plan


def saved_groups(path=QUEUE_PLANS_FILE):
    """List reusable groups."""
    for name, plan in saved_plans(path):
        for index, row in enumerate(plan.members, 1):
            if row.kind == "group":
                yield name, index, row


def save_plan(name, plan, path=QUEUE_PLANS_FILE, *, overwrite=False, expected_revision=None):
    def matches(current):
        try:
            return current is not None and plan_revision(Plan.parse(current)) == expected_revision
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError):
            return False

    return queue_plans.save_plan(
        path, name, asdict(plan), overwrite=overwrite, matches=matches if expected_revision is not None else None
    )


def load_plan(name, path=QUEUE_PLANS_FILE):
    return Plan.parse(queue_plans.read_plans(path)[name])


def select_plan(name: str, path=QUEUE_PLANS_FILE):
    from src.workshop.store import atomic_write

    atomic_write(queue_selection_file(path), json.dumps({"plan": name}, ensure_ascii=False).encode())


def selected_plan(path=QUEUE_PLANS_FILE) -> str:
    try:
        data = json.loads(queue_selection_file(path).read_bytes())
    except FileNotFoundError:
        return ""
    if not isinstance(data, dict) or not isinstance(data.get("plan"), str):
        raise ValueError("Invalid queue selection")
    return data["plan"]


def snapshot_production(plan, *, trial=False, tr=str):
    """Resolve named production rows once per launch, after expanding account-specific daily steps."""
    saved = None

    def resolve(options, name):
        from src.tasks.home_production.models import production_entries

        nonlocal saved
        if "queue" in options:
            rows = options["queue"]
        else:
            if saved is None:
                saved = queue_plans.read_plans(PRODUCTION_PLANS_FILE)
            source = saved.get(name) if isinstance(name, str) and name.strip() else None
            if not isinstance(source, dict):
                raise ValueError(tr("请选择有效的生产方案。"))
            rows = source.get("queue")
        production_entries(rows, tr)
        return {**options, "queue": deepcopy(rows)}

    def bind(member):
        if not member.enabled:
            return member
        options = member.options
        if member.kind == "group":
            if not trial and "replenish" in options:
                settings = options["replenish"]
                if not isinstance(settings, dict):
                    raise ValueError(tr("请选择有效的生产方案。"))
                options = {**options, "replenish": resolve(settings, settings.get("plan"))}
            return replace(member, options=options, children=tuple(bind(step) for step in member.children))
        if member.kind == "replenish":
            return replace(member, options=resolve(options, member.target))
        if member.kind == "daily_step" and member.target == "replenish":
            return replace(member, options=resolve(options, options.get("name")))
        return member

    return replace(plan, members=tuple(bind(row) for row in plan.members))
