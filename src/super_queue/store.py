"""Queue plans and per-member scheduling times."""

import json
from copy import deepcopy
from dataclasses import asdict, replace
from pathlib import Path

from src.core import queue_plans
from src.core.user_data import (
    PATROL_PLANS_FILE,
    PRODUCTION_PLANS_FILE,
    QUEUE_PLANS_FILE,
    QUEUE_PLANS_V2_FILE,
    QUEUE_TIMING_FILE,
    ROUTE_PLANS_FILE,
)
from src.super_queue.model import Member, Plan, digest
from src.super_queue.scheduler import History
from src.workshop.store import atomic_write


def _timing_key(plan: Plan, member: Member):
    # Labels, row order, lateness tolerance and hidden dialog fields do not change the trigger.
    rule = None
    if s := member.schedule:
        rule = [plan.offset, s.mode, s.clock]
        if s.mode in ("once", "interval"):
            rule.append(s.day)
        if s.mode == "weekly":
            rule.append(s.weekday)
        if s.mode == "interval":
            rule.append(s.interval)
    target = "" if member.kind == "group" else member.target
    return digest([plan.id, plan.account, member.id, member.kind, target, rule])


class TimingStore:
    """Keep the latest timestamps for timed rows and rows with a cooldown."""

    def __init__(self, plan: Plan):
        self.keys = {m.id: _timing_key(plan, m) for m in plan.members if m.enabled and (m.schedule or m.cooldown)}
        self.records = {}
        if self.keys and QUEUE_TIMING_FILE.exists():
            self.records = json.loads(QUEUE_TIMING_FILE.read_bytes())

    def load(self) -> dict[str, History]:
        return {uid: History(**self.records[key]) for uid, key in self.keys.items() if key in self.records}

    def save(self, history: dict[str, History]):
        changed = False
        for uid, key in self.keys.items():
            h = history[uid]
            if h.last_slot < 0 and h.start is None:
                continue
            times = {"last_slot": h.last_slot, "start": h.start, "end": h.end}
            if self.records.get(key) != times:
                self.records[key] = times
                changed = True
        if changed:
            atomic_write(QUEUE_TIMING_FILE, json.dumps(self.records, separators=(",", ":")).encode())


def _writable(path):
    """Keep the installed v1 file available to older builds after a rollback."""
    return path.with_name(QUEUE_PLANS_V2_FILE.name) if path.name == QUEUE_PLANS_FILE.name else path


def _all_plans(path):
    data = queue_plans.read_plans(path)
    if (target := _writable(path)) != path:
        data.update(queue_plans.read_plans(target))
    return data


def plan_names(path=QUEUE_PLANS_FILE):
    return sorted(_all_plans(path), key=str.casefold)


def saved_groups(path=QUEUE_PLANS_FILE):
    """List reusable groups. One malformed plan must not hide all other presets."""
    for name, raw in _all_plans(path).items():
        try:
            plan = Plan.parse(raw)
        except (KeyError, TypeError, ValueError):
            continue
        for index, row in enumerate(plan.members, 1):
            if row.kind == "group":
                yield name, index, row


def save_plan(name, plan, path=QUEUE_PLANS_FILE, *, overwrite=False):
    target = _writable(path)
    if not overwrite and target != path and name.strip() in queue_plans.read_plans(path):
        return False
    return queue_plans.save_plan(target, name, asdict(plan), overwrite=overwrite)


def load_plan(name, path=QUEUE_PLANS_FILE):
    target = _writable(path)
    data = queue_plans.read_plans(target)
    if name not in data and target != path:
        data = queue_plans.read_plans(path)
    return Plan.parse(data[name])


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


def _legacy_file(path, skipped):
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise ValueError
        return raw
    except FileNotFoundError:
        return {}
    except (OSError, ValueError):
        skipped.append(path.name)
        return {}


def _legacy_sources(config_dir, route_file, patrol_file, skipped, production_file=None):
    sources = [
        ("route", route_file, "RunRouteTask", "路线队列", "路线"),
        ("patrol", patrol_file, "RunPatrolTask", "巡游队列", "巡游路线"),
    ]
    if production_file is not None:
        sources.append(("replenish", production_file, "HomeProductionQueueTask", "家园生产队列", ""))
    for kind, path, task, key, alias in sources:
        plans = _legacy_file(Path(path), skipped)
        config = Path(config_dir) / f"{task}.json"
        raw = _legacy_file(config, skipped)
        queue = raw.get(key, raw.get(alias))
        if alias and isinstance(queue, str):
            queue = [queue] if queue else []
        task_name = config.name
        while task_name in plans:
            task_name += " (1)"
        if queue:
            plans[task_name] = {"queue": queue}
        for name, legacy in plans.items():
            if (
                not name.strip()
                or name != name.strip()
                or not isinstance(legacy, dict)
                or not isinstance(legacy.get("queue"), list)
                or not legacy["queue"]
                or type(legacy.get("repeat", False)) is not bool
            ):
                skipped.append(f"{key} · {name}")
                continue
            yield kind, key, name, legacy, raw, name == task_name


def legacy_plans(config_dir, route_file=ROUTE_PLANS_FILE, patrol_file=PATROL_PLANS_FILE, *, skipped=None):
    """Compatibility view for consumers that display a flat list of folders."""
    if skipped is None:
        skipped = []
    for kind, key, name, legacy, _, _ in _legacy_sources(config_dir, route_file, patrol_file, skipped):
        members = []
        for i, target in enumerate(legacy["queue"]):
            try:
                members.append(Member(kind, target, id=digest([str(config_dir), kind, name, i, target])[:32]))
            except ValueError:
                skipped.append(f"{key} · {name} #{i + 1}")
        if members:
            yield f"{key} · {name}", Plan(tuple(members), id=digest([str(config_dir), kind, name])[:32])


def _identify_draft(plan, source):
    """The same source gets the same ids on reimport. Copies in an editor get new ids."""

    def identify(rows, parent):
        keys = {m.id: digest([parent, i, m.kind, m.target])[:32] for i, m in enumerate(rows)}
        return tuple(
            replace(
                m,
                id=keys[m.id],
                depends_on=tuple(keys[k] for k in m.depends_on),
                children=identify(m.children, keys[m.id]) if m.children else (),
            )
            for m in rows
        )

    key = digest(source)[:32]
    return replace(plan, id=key, members=identify(plan.members, key), production=False)


def legacy_presets(
    config_dir,
    route_file=ROUTE_PLANS_FILE,
    patrol_file=PATROL_PLANS_FILE,
    production_file=PRODUCTION_PLANS_FILE,
    *,
    skipped=None,
):
    """Compile complete drafts on explicit import, without opening the game or rewriting old plans."""
    from src.data.home_products import TARGET
    from src.patrol.queue_adapter import patrol_plan
    from src.route.queue_adapter import route_plan
    from src.tasks.home_production.models import production_entries
    from src.tasks.home_production.progress import ProductionProgress
    from src.tasks.home_production.queue_adapter import production_plan
    from src.tasks.onetime.claim_daily_task import ClaimDailyTask
    from src.tasks.onetime.commission_daily_task import CommissionDailyTask
    from src.tasks.onetime.daily_task import DailyTask
    from src.tasks.onetime.home_daily_task import HomeDailyTask

    if skipped is None:
        skipped = []
    sources = _legacy_sources(config_dir, route_file, patrol_file, skipped, production_file)
    for kind, key, name, legacy, config, current in sources:
        label = f"{key} · {name}"
        rows = legacy["queue"]
        try:
            if kind == "route":
                plan = route_plan({**config, key: rows} if current else {"repeat": False, **legacy})
                if replenish := plan.members[0].options.get("replenish"):
                    data = queue_plans.read_plans(Path(production_file))[replenish["plan"]]
                    production_entries(data.get("queue") if isinstance(data, dict) else None)
            elif kind == "patrol":
                plan = patrol_plan({key: rows, "超视距定位": config.get("超视距定位", False)})
            elif current:
                plan = production_plan(config)
                options = plan.members[0].options
                # An unnamed scope is resolved from the active account only at execution.
                scope = options.get("scope", "")
                if not isinstance(scope, str):
                    raise ValueError("进度标识")
                if options["mode"] == TARGET and scope.strip():
                    ProductionProgress(production_entries(rows), scope.strip(), str).restore()
            else:
                production_entries(rows)
                plan = Plan((Member("replenish", name, options={"queue": rows}),), repeat=False, production=False)
            draft = _identify_draft(plan, [str(config_dir), kind, name])
        except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
            skipped.append(f"{label} · {exc}")
            continue
        yield label, draft

    # The existing tasks own their switches and account overrides. Never copy the login list into a saved plan.
    for cls, label in (
        (DailyTask, "一键日常"),
        (HomeDailyTask, "家园每日"),
        (CommissionDailyTask, "委托每日"),
        (ClaimDailyTask, "每日收菜"),
    ):
        path = Path(config_dir) / f"{cls.__name__}.json"
        if _legacy_file(path, skipped):
            ref = Member("task", f"{cls.__module__}.{cls.__name__}")
            plan = Plan((ref,), production=False, repeat=False)
            yield f"{label} · {path.name}", _identify_draft(plan, [str(config_dir), "task", path.name])
