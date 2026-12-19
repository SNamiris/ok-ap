"""Queue and timer operations exposed by the authenticated local bridge."""

from dataclasses import dataclass, replace
from functools import cache
from pathlib import Path
from time import time

from src.account.context import AccountScope
from src.account.session import session_account
from src.account.store import read_account_snapshot
from src.core.strategies import builtin_strategy, uses_builtin
from src.core.user_data import QUEUE_PLANS_FILE
from src.home.hatch_config import MODE, REFILL, is_hatch
from src.remote.events import account_tag, batch_identities, registry_names, safe_text
from src.super_queue import store
from src.super_queue.model import Member, Plan, Schedule, prepare_wakes, valid_id
from src.super_queue.store import plan_revision, save_plan, saved_plans
from src.super_queue.wake import scheduled_slots
from src.tasks.account_batch_store import load_batch, preview_batch, saved_batches
from src.tasks.account_session import QueueEnvironment
from src.tasks.queue_members import registered

_EDIT_ACTIONS = ("add", "enable", "disable", "delete", "wake_on", "wake_off")
_STEPS = {
    "harvest": "家园收菜",
    "add_seeds": "自动添加种子",
    "hatch": "自动孵化",
    "home_order": "一键家园订单",
    "commission": "委托",
    "mail": "领取邮件",
    "shop": "免费惊喜盒",
    "activity": "日周活跃",
    "monthly": "大月卡",
    "seed": "自动买种子",
    "replenish": "单轮制作",
}
_RISKS = {
    "order": "追加终端订单",
    "replenish": "单轮制作（含装备锻造）",
    "difficulty": "切换地图难度",
    "seed": "购买种子",
    "commission": "消耗体力",
    "mail": "可能删除已读邮件",
    "SeedShopTask": "购买种子",
    "HomeOrderTask": "提交订单",
    "home_order": "提交订单",
    "HomeInventoryTask": "核对背包库存",
    "ChiyoTask": "活动消费",
}


class PlanConflict(RuntimeError):
    """The displayed plan no longer identifies the version we can safely edit."""


class PlanInputError(ValueError):
    """Only static, user-facing messages. Never include external settings or exception text."""


def _zone(offset):
    if offset is None:
        return "本地"
    h, m = divmod(abs(offset), 60)
    return f"UTC{'+' if offset >= 0 else '-'}{h:02}:{m:02}"


def _trigger(schedule, repeat):
    if schedule is None:
        return "循环" if repeat else "单次"
    if schedule.mode == "interval":
        return f"每 {schedule.interval} 秒"
    day = {"daily": "每日", "once": schedule.day, "weekly": "周" + "一二三四五六日"[schedule.weekday]}
    return f"{day[schedule.mode]} {schedule.clock}"


def _summary(name, plan, private):
    return {
        "id": plan.id,
        "name": safe_text(name, private=private),
        "revision": plan_revision(plan),
        "repeat": plan.repeat,
        "production": plan.production,
        "shiny_policy": plan.shiny_policy,
        "count": len(plan.members),
        "zone": _zone(plan.offset),
    }


@dataclass(frozen=True)
class _Package:
    name: str
    runnable: bool
    behavior: str


def package_info(kind, target):
    """Read package metadata only. Never install or import a user's meta.py."""
    from src.patrol.store import patrol_store
    from src.route.store import route_store

    source = route_store if kind == "route" else patrol_store
    try:
        header = source.load(target, initialize_meta=False)
        if not uses_builtin(kind, header.directory):
            behavior = "自定义路线脚本" if kind == "route" else "自定义巡游脚本"
        else:
            strategy = builtin_strategy(kind, header.type_id if kind == "route" else "")
            behavior = strategy.name + ("（含战斗）" if strategy.may_kill_special_kibo else "")
        return _Package(header.name, header.runnable, behavior)
    except (KeyError, TypeError, ValueError, OSError, SyntaxError):
        return _Package("无效路线" if kind == "route" else "无效巡游", False, "请核对配置")


def _names(tasks, private, package=None):
    # Repeated folders within a preset share one read, never a persistent cache.
    package = package or cache(package_info)

    def display(row):
        if row.kind == "daily_step" and (not row.label or row.label == row.options.get("section")):
            return _STEPS.get(row.target, "日常步骤")
        if row.label:
            return safe_text(row.label, private=private)
        if row.kind == "replenish":
            return _STEPS["replenish"]
        if row.kind in ("route", "patrol"):
            return safe_text(package(row.kind, row.target).name, private=private)
        if row.kind == "task" or row.target in tasks:
            task = tasks.get(row.target)
            return safe_text(task.name, private=private) if task else "未注册任务"
        if row.kind == "difficulty":
            return f"地图 {row.target} · 难度 {row.options['level']}"
        if row.kind == "order":
            return safe_text(f"终端订单 · {row.target} × {row.options.get('quantity', 1)}", private=private)
        return safe_text(row.target, private=private)

    return display


def _preview(row, display, package, *, repeat=None):
    children = [_preview(step, display, package) for step in row.children]
    risks = {risk for child in children if child["enabled"] for risk in child["risks"]}
    key = row.target.rsplit(".", 1)[-1] if row.kind in ("task", "daily_step") else row.kind
    if row.kind in ("route", "patrol"):
        risks.add(package(row.kind, row.target).behavior)
    elif is_hatch(row):
        settings = row.options.get("settings", {})
        if isinstance(settings, dict) and settings.get(MODE) == REFILL:
            risks.add("消耗星结卡")
    elif risk := _RISKS.get(key):
        risks.add(risk)
    if row.options.get("replenish"):
        risks.add(_RISKS["replenish"])
    if row.is_production_cycle:
        risks.add("循环制作（MAX 可能持续消耗原料）")
    return {
        "id": row.id,
        "name": display(row),
        "kind": row.kind,
        "enabled": row.enabled,
        "trigger": "组内步骤" if repeat is None else _trigger(row.schedule, repeat),
        "wake": bool(row.schedule and row.schedule.wake),
        "min_cycle_ms": row.min_cycle_ms,
        "cooldown": row.cooldown,
        "children": children,
        "risks": sorted(risks),
    }


def _schedule(summary, plan, row, display, records, now, *, account_id):
    schedule = row.schedule
    history = store.timing_history(plan, row, records, account_id=account_id)
    current, future = scheduled_slots(row, history, now, plan.offset, wake=schedule.wake)
    return {
        "id": row.id,
        "plan_id": plan.id,
        "plan_name": summary["name"],
        "revision": summary["revision"],
        "name": display(row),
        "enabled": row.enabled,
        "wake": schedule.wake,
        "wake_since": schedule.wake_since,
        "mode": schedule.mode,
        "clock": schedule.clock,
        "zone": summary["zone"],
        "next_at": current if current is not None else future,
        "grace": schedule.grace,
        "day": schedule.day if schedule.mode in ("once", "interval") else "",
        "weekday": schedule.weekday,
        "interval": schedule.interval,
    }


def _preset(task):
    """Only the desktop task instance may supply settings. Never store a whole task config."""
    from src.patrol.queue_adapter import patrol_plan
    from src.route.queue_adapter import route_plan

    cls = type(task)
    kind = cls.__name__
    if kind == "HomeReplenishTask":
        return Member("replenish", "terminal", retries=0)
    # Shared rows must not persist the current session's overrides.
    config = AccountScope().config_for(task)
    if kind == "RunRouteTask":
        return route_plan(config).members[0]
    if kind == "RunPatrolTask":
        return patrol_plan(config).members[0]
    if kind == "HomeHatchTask":
        return Member("daily_step", "hatch", options={"settings": {}})
    if (
        cls.__module__.startswith("src.tasks.test.")
        or getattr(task, "owns_game", False) is True
        or not getattr(task, "visible", True)
    ):
        raise PlanInputError("该任务不能加入定时队列。")
    return Member("task", f"{cls.__module__}.{cls.__name__}")


class PlanService:
    """Look up by persisted ID. A stale revision must never overwrite a desktop edit."""

    def __init__(self, *, path=None, executor=None, batches_path=None, accounts_path=None):
        self.path = QUEUE_PLANS_FILE if path is None else Path(path)
        self.executor = executor
        self.batches_path = batches_path
        self.accounts_path = accounts_path

    def _tasks(self):
        return registered(self.executor) if self.executor is not None else {}

    def _find(self, plan_id, revision=None) -> tuple[str, Plan]:
        if not valid_id(plan_id):
            raise PlanInputError("方案标识无效。")
        matches = [(name, p) for name, p in saved_plans(self.path) if p.id == plan_id]
        if not matches:
            raise KeyError("未找到方案。")
        if len(matches) != 1:
            raise PlanConflict("方案标识重复，请在桌面另存方案。")
        name, plan = matches[0]
        if revision is not None and revision != plan_revision(plan):
            raise PlanConflict("方案已改变，请重新选择。")
        return name, plan

    def plans(self) -> list[dict]:
        private = registry_names(read_account_snapshot(self.accounts_path))
        return [_summary(name, plan, private) for name, plan in saved_plans(self.path)]

    def batches(self) -> list[dict]:
        return [self._batch_preview(batch) for batch in saved_batches(self.batches_path)]

    def batch_detail(self, batch_id) -> dict:
        return self._batch_preview(load_batch(batch_id, self.batches_path), detail=True)

    def _batch_preview(self, batch, *, detail=False):
        preview = preview_batch(batch, plans_path=self.path, accounts_path=self.accounts_path)
        private = batch_identities(self.accounts_path, expected=(b.account_id for b in batch.blocks))
        if private is not None:
            private += tuple(row.username for row in preview.blocks)
        invalid = {issue.block_id for issue in preview.issues}
        enabled = {block.id for block in batch.blocks if block.enabled}
        summary = {
            "id": batch.id,
            "name": safe_text(batch.name, private=private),
            "revision": preview.revision,
            "count": len(enabled),
            "runnable": bool(enabled) and not enabled.intersection(invalid),
        }
        if detail:
            names = {row.block.id: row.plan_name for row in preview.blocks}
            summary["blocks"] = [
                {
                    "id": block.id,
                    "account": account_tag(block.account_id),
                    "plan_id": block.plan_id,
                    "plan_name": safe_text(names.get(block.id, ""), private=private),
                    "enabled": block.enabled,
                    "runnable": block.enabled and block.id not in invalid,
                    "use_overrides": True,  # Read-only bridge v2 field. Blocks always use their account.
                }
                for block in batch.blocks
            ]
        return summary

    def detail(self, plan_id) -> dict:
        name, plan = self._find(plan_id)
        accounts = read_account_snapshot(self.accounts_path)
        private = registry_names(accounts)
        tasks = self._tasks()
        package = cache(package_info)
        display = _names(tasks, private, package)
        account_id = session_account(self.executor)
        members = []
        for row in plan.members:
            # Expand only in memory. Never publish or persist captured account settings.
            warning = None
            if self.executor is not None and any(
                (step.kind == "task" and step.target.endswith("DailyTask")) or is_hatch(step)
                for step in row.children or (row,)
            ):
                from src.tasks.daily.queue_adapter import expand_daily

                try:
                    single = replace(plan, members=(row,))
                    scope = AccountScope.from_snapshot(account_id, accounts)
                    environment = QueueEnvironment(scope)
                    row = expand_daily(single, self.executor, environment=environment).members[0]
                except (ValueError, KeyError, TypeError, OSError):
                    warning = "请核对日常配置"
            preview = _preview(row, display, package, repeat=plan.repeat)
            if warning:
                preview["risks"].append(warning)
            members.append(preview)
        return {**_summary(name, plan, private), "members": members}

    def load(self, plan_id, revision) -> Plan:
        if not isinstance(revision, str) or not revision:
            raise PlanInputError("缺少方案版本。")
        return self._find(plan_id, revision)[1]

    def schedules(self, plan_id=None) -> list[dict]:
        plans = [self._find(plan_id)] if plan_id is not None else saved_plans(self.path)
        private = registry_names(read_account_snapshot(self.accounts_path))
        account_id = session_account(self.executor)
        tasks = self._tasks()
        now = time()
        records = store.read_timing(store.QUEUE_TIMING_FILE)
        rows = []
        display = _names(tasks, private)
        for name, plan in plans:
            summary = _summary(name, plan, private)
            rows.extend(
                _schedule(summary, plan, row, display, records, now, account_id=account_id)
                for row in plan.members
                if row.schedule
            )
        return rows

    def _validate(self, plan, row, task, environment):
        from src.tasks.daily.queue_adapter import expand_daily

        single = replace(plan, members=(row,))
        if self.executor is not None:
            single = expand_daily(single, self.executor, environment=environment)
        tasks = self._tasks()
        if self.executor is None and task is not None:
            tasks[f"{type(task).__module__}.{type(task).__name__}"] = task
        member = single.members[0]
        package = cache(package_info)
        for step in member.children or (member,):
            if not step.enabled:
                continue
            if step.kind == "task":
                task = tasks.get(step.target)
                if task is None:
                    raise PlanInputError("定时任务未注册。")
                environment.settings(task, step.options)
            elif step.kind in ("route", "patrol") and not package(step.kind, step.target).runnable:
                raise PlanInputError("路线或巡游无法运行。")

    def edit(self, body, *, task=None) -> dict:
        from src.home.reading import HomeReadError

        if not isinstance(body, dict) or body.get("op") not in _EDIT_ACTIONS:
            raise PlanInputError("定时操作无效。")
        op = body["op"]
        fields = {"op", "plan_id", "revision"} | ({"clock", "task_id"} if op == "add" else {"member_id"})
        if op == "add" and "wake" in body:
            fields.add("wake")
            if type(body["wake"]) is not bool:
                raise PlanInputError("请明确选择是否允许定时拉起。")
        if body.keys() != fields or not isinstance(body["revision"], str) or not body["revision"]:
            raise PlanInputError("定时参数无效。")
        name, plan = self._find(body["plan_id"], body["revision"])
        accounts = read_account_snapshot(self.accounts_path)
        private = registry_names(accounts)
        account_id = session_account(self.executor)
        members = list(plan.members)
        if op == "add":
            if task is None or not valid_id(body["task_id"]) or not isinstance(body["clock"], str):
                raise PlanInputError("定时任务或时刻无效。")
            if self.executor is not None and not any(t is task for t in self.executor.onetime_tasks):
                raise PlanConflict("任务目录已改变，请重新选择。")
            try:
                schedule = Schedule(clock=body["clock"], wake=body.get("wake", False))
            except ValueError as exc:
                raise PlanInputError("请使用 24 小时制的 HH:MM 时刻。") from exc
            try:
                preset = _preset(task)
                # Leave the default round name localizable when the desktop reads this timer.
                label = "" if preset.kind == "replenish" else safe_text(task.name, private=private)
                row = replace(preset, schedule=schedule, label=label)
            except PlanInputError:
                raise
            except (HomeReadError, KeyError, TypeError, ValueError, OSError) as exc:
                raise PlanInputError("请核对任务的预设配置。") from exc
            index = len(members)
            members.append(row)
        else:
            if not valid_id(body["member_id"]):
                raise PlanInputError("定时标识无效。")
            index = next((i for i, r in enumerate(members) if r.id == body["member_id"]), None)
            if index is None or not (schedule := members[index].schedule):
                raise KeyError("找不到指定的定时成员。")
            row = members[index]
            if op == "delete":
                del members[index]
            elif op in ("enable", "disable"):
                members[index] = replace(row, enabled=op == "enable")
            else:
                members[index] = replace(row, schedule=replace(schedule, wake=op == "wake_on"))
        now = time()
        updated = prepare_wakes(replace(plan, members=tuple(members)), plan, now=now)
        summary = _summary(name, updated, private)
        result = None
        if op != "delete":
            row = updated.members[index]
            if op in ("add", "enable", "wake_on"):
                try:
                    scope = AccountScope.from_snapshot(account_id, accounts)
                    self._validate(updated, replace(row, enabled=True), task, QueueEnvironment(scope))
                except PlanInputError:
                    raise
                except (HomeReadError, KeyError, TypeError, ValueError, OSError) as exc:
                    raise PlanInputError("请核对定时任务引用的预设、路线或巡游。") from exc
            result = _schedule(
                summary,
                updated,
                row,
                _names(self._tasks(), private),
                store.read_timing(store.QUEUE_TIMING_FILE),
                now,
                account_id=account_id,
            )
        # Do not re-read after committing. The reply must refer to this exact revision.
        try:
            saved = save_plan(name, updated, self.path, overwrite=True, expected_revision=body["revision"])
        except OSError as exc:
            raise PlanConflict("无法写入方案，请检查文件或稍后重试。") from exc
        if not saved:
            raise PlanConflict("方案已改变，请重新选择。")
        return {"plan": summary, "schedule": result}
