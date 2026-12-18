"""Compile the legacy production page and perform one bounded visit per dispatch."""

from copy import deepcopy
from time import time

from src.data.home_products import CONTINUOUS, INTERVAL_KEY, MODE_KEY, ONCE, QUEUE_KEY, TARGET
from src.home.harvest import claim_home
from src.home.reading import HomeReadError
from src.super_queue.model import Member, Plan
from src.super_queue.scheduler import Defer, Done
from src.tasks.home_production.models import production_entries
from src.tasks.onetime.home_production_queue_task import HomeProductionQueueTask
from src.tasks.queue_members import InvalidMember, task_settings


def _validate(rows, mode, interval, tr):
    if mode not in (ONCE, TARGET, CONTINUOUS):
        raise InvalidMember(tr("请选择执行模式。"))
    entries = production_entries(rows, tr)
    if mode == TARGET and any(row.quantity is None for row in entries):
        raise InvalidMember(tr("定量生产需要为每项填写件数，不能使用 MAX。"))
    if mode == CONTINUOUS and (type(interval) is not int or not 1 <= interval <= 1440):
        raise InvalidMember(tr("补产间隔应为 1 到 1440 分钟。"))
    return entries


def production_plan(config, *, account="", tr=str):
    """Freeze the selected rows. Completion depends on the mode, not cursor wrap."""
    rows = deepcopy(config.get(QUEUE_KEY, []))
    mode = config.get(MODE_KEY, ONCE)
    minutes = config.get(INTERVAL_KEY, 15) if mode == CONTINUOUS else 15
    _validate(rows, mode, minutes, tr)
    options = {
        "queue": rows,
        "mode": mode,
        "minutes": minutes,
        "scope": config.get("进度标识", ""),
        "standalone": True,
    }
    action = Member("replenish", "生产队列", options=options)
    return Plan((action,), account=account, repeat=False, production=False)


def _visit(task, ctx, standalone):
    options = ctx.member.options
    mode = options.get("mode", ONCE) if standalone else ONCE
    minutes = options.get("minutes", 15)
    checkpoint = ctx.checkpoint
    if "queue" not in options:
        return task.run_plan(ctx.member.target) or Done()
    try:
        entries = _validate(options["queue"], mode, minutes, task.tr)
    except HomeReadError as exc:
        raise InvalidMember(str(exc)) from exc

    progress = None
    if mode == TARGET:
        progress = task._progress(entries)
        progress.restore()
        if not any(row.needs_batch for row in entries):
            task._publish_progress(entries)
            progress.clear()
            return Done()
    if standalone and not checkpoint.get("harvested"):
        if task._prepare_terminal(entries):
            claim_home(task)
        checkpoint["harvested"] = True
    result = task._execute(entries, progress=progress, checkpoint=checkpoint)
    ctx.progress()
    if mode == ONCE or (mode == TARGET and all(row.scheduled == row.quantity for row in entries)):
        return result or Done()
    if not any(
        row.needs_batch or (mode == CONTINUOUS and not row.out_of_materials and not row.conflict) for row in entries
    ):
        if result:
            return result
        reason = task.tr("原材料不足以再制作 1 件")
        task.log_warning(reason)
        return Done("materials", reason)
    # The host relinquishes the game while waiting. Re-enter from the current
    # screen, with a fresh set of station coordinates and counts next time.
    return Defer(time() + (8 if mode == TARGET else minutes * 60), {"harvested": True})


def execute_replenish(host, ctx):
    """A referenced plan contributes one pass even when its own entry point loops."""
    task = host.get_task_by_class(HomeProductionQueueTask)
    if task is None:
        raise InvalidMember(host.tr("未找到生产队列任务。"))
    plan = host.queue.state.plan
    standalone = (
        ctx.member.options.get("standalone") is True
        and plan.members == (ctx.member,)
        and not plan.repeat
        and not ctx.member.schedule
        and not host.trial
    )
    overrides = {"进度标识": ctx.member.options["scope"]} if standalone and "scope" in ctx.member.options else {}
    scope, config = task_settings(task, overrides, plan.account)
    with ctx.bind_task(task, scope, config):
        return _visit(task, ctx, standalone)
