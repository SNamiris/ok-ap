"""Compile the existing daily entry points into finite, account-scoped queue groups."""

from collections import defaultdict
from contextlib import suppress
from dataclasses import replace

from ok import FinishedException, TaskDisabledException

from src.account.context import AccountScope
from src.data.home_products import AUTO_KEY, PLAN_KEY
from src.data.page import page_main
from src.home.hatch_config import hatch_overrides, hatch_step, is_hatch, validate_settings
from src.super_queue.model import Member, Plan, digest
from src.super_queue.scheduler import Done, Yield
from src.tasks.daily.daily_task_runner import DailyTaskRunner
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import COMMISSION_COSTS, COMMISSION_PAGES, CommissionDailyTask
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_production_queue_task import HomeProductionQueueTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from src.tasks.queue_members import InvalidMember, task_settings

_PRESETS = {
    f"{cls.__module__}.{cls.__name__}": cls for cls in (DailyTask, HomeDailyTask, ClaimDailyTask, CommissionDailyTask)
}
_DAILY = f"{DailyTask.__module__}.{DailyTask.__name__}"
_CLAIMS = {"mail": "claim_mail", "shop": "claim_shop", "activity": "claim_active", "monthly": "claim_big_month_card"}
_HOME = frozenset(("harvest", "add_seeds", "hatch", "replenish"))
_STEPS = {
    "harvest": HomeDailyTask,
    "add_seeds": HomeDailyTask,
    "hatch": HomeHatchTask,
    "seed": SeedShopTask,
    "replenish": HomeProductionQueueTask,
    "commission": CommissionDailyTask,
    **dict.fromkeys(_CLAIMS, ClaimDailyTask),
}


def _implementation(step):
    try:
        return _STEPS[step.target]
    except KeyError:
        raise InvalidMember(step.target) from None


def _registered(executor, cls):
    task = next((t for t in executor.onetime_tasks if isinstance(t, cls)), None)
    if task is None:
        raise InvalidMember(cls.__name__)
    return task


def _compile(row, settings, home, *, tr=str, upstream=False):
    """Derive steps from switches once. Never persist account overrides to the editor's row."""
    kind = _PRESETS[row.target]
    daily = kind is DailyTask
    visit = kind is HomeDailyTask or (daily and settings.get("家园每日", True))
    production = daily and settings.get(AUTO_KEY)
    purchase = daily and settings.get("自动买种子")
    buy_in_home = visit and home.get("自动买种子")
    if purchase and buy_in_home:
        raise InvalidMember(tr("家园每日和一键日常不能同时启用自动买种子。"))
    steps = []

    def add(target, section, *, after=None, **options):
        step = Member(
            "daily_step",
            target,
            id=digest([row.id, target])[:32],
            label=tr(section),
            options={"section": section, **options},
            depends_on=(after.id,) if after else (),
            retries=row.retries,
            pause_on_failure=row.pause_on_failure,
            retry_interval=row.retry_interval,
            on_failure=row.on_failure,
            stall_timeout=row.stall_timeout,
        )
        steps.append(step)
        return step

    if visit or production:
        harvest = add("harvest", "家园每日" if visit else AUTO_KEY)
        if visit:
            # Local plans add seeds before the station. Imported plans can buy before adding.
            add_last = upstream or buy_in_home
            if home.get("自动添加种子") and not add_last:
                add("add_seeds", "家园每日", after=harvest)
            if home.get("自动孵化", home.get("孵化", home.get("自动孵化桩", True))):
                add("hatch", "家园每日", after=harvest, settings=hatch_overrides(home, {}))
            # The shop re-enters home from the main HUD and needs no harvest result.
            shop = add("seed", "家园每日") if buy_in_home else None
            if add_last and home.get("自动添加种子"):
                add("add_seeds", "家园每日", after=shop or harvest)
        if production:
            add("replenish", AUTO_KEY, after=harvest, name=settings.get(PLAN_KEY, ""))
    commission = None
    if kind is CommissionDailyTask or (daily and settings.get("委托每日")):
        commission = add("commission", "委托每日", until_empty=True)
    if kind is ClaimDailyTask or (daily and settings.get("每日收菜")):
        for name in _CLAIMS:
            add(name, "每日收菜", after=commission if name in ("activity", "monthly") else None)
    if purchase:
        add("seed", "自动买种子")
    if not steps:
        raise InvalidMember(tr("请至少启用一项日常任务。"))
    options = {}
    if daily:
        options["daily_summary"] = {
            "生成汇总文件": settings.get("生成汇总文件", True),
            "自动打开汇总文件": settings.get("自动打开汇总文件", False),
        }
    return replace(row, kind="group", children=tuple(steps), options=options)


def daily_plan(config, *, account="", home_config=None):
    """Create a standalone single round. Login-dependent plans remain exclusive."""
    row = Member("task", _DAILY, options=dict(config))
    if not config.get("多账户模式"):
        row = _compile(row, config, home_config or {})
    return Plan((row,), account=account, production=False, repeat=False)


def _expand(row, plan, executor):
    if row.kind != "task" or row.target not in _PRESETS or not row.enabled:
        return row
    task = _registered(executor, _PRESETS[row.target])
    scope, settings = task_settings(task, row.options, plan.account)
    if settings.get("多账户模式"):
        return row
    home = settings if isinstance(task, HomeDailyTask) else {}
    if isinstance(task, DailyTask) and settings.get("家园每日"):
        home = scope.config_for(_registered(executor, HomeDailyTask))
    group = _compile(row, settings, home, tr=task.tr, upstream=plan.version == 1 or row.legacy_home_order)
    children = []
    for step in group.children:
        impl = _registered(executor, _implementation(step))
        config = settings if impl is task else scope.config_for(impl, step.options.get("settings"))
        if step.target == "hatch":
            validate_settings(config)
        # Freeze exactly the options the implementing task exposes. Never publish the account list.
        snapshot = {key: config[key] for key in impl.default_config if key in config}
        children.append(replace(step, options={**step.options, "settings": snapshot}))
    return replace(group, children=tuple(children))


def _manual_step(step, plan, executor):
    """Validate and snapshot a hand-inserted action just like a compiled preset action."""
    if not step.enabled:
        return step
    try:
        step = hatch_step(step)
    except ValueError as exc:
        raise InvalidMember(str(exc)) from exc
    if step.kind != "daily_step":
        return step
    task = _registered(executor, _implementation(step))
    fields = {"section": str, "settings": dict}
    if step.target == "commission":
        fields["until_empty"] = bool
    elif step.target == "replenish":
        fields.update(name=str, queue=list)
    if any(k not in fields or type(value) is not fields[k] for k, value in step.options.items()):
        raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
    _, config = task_settings(task, step.options.get("settings", {}), plan.account)
    if step.target == "hatch":
        validate_settings(config)
    snapshot = {key: config[key] for key in task.default_config if key in config}
    return replace(step, options={**step.options, "settings": snapshot})


def expand_daily(plan, executor):
    """Keep the saved root ID, schedule, and cooldown. Do not nest a composite task in a group."""
    rows = []
    for row in plan.members:
        if row.enabled and row.kind == "group":
            if any(s.enabled and s.kind == "task" and s.target in _PRESETS for s in row.children):
                raise InvalidMember("Nested daily preset")
            children = tuple(_manual_step(s, plan, executor) for s in row.children)
            if row.target == _DAILY and "daily_summary" in row.options:
                flags = row.options["daily_summary"]
                if (
                    not isinstance(flags, dict)
                    or any(
                        k not in ("生成汇总文件", "自动打开汇总文件") or type(v) is not bool for k, v in flags.items()
                    )
                    or any(s.kind != "daily_step" or not isinstance(s.options.get("section"), str) for s in children)
                ):
                    raise InvalidMember("Invalid daily summary")
                _registered(executor, DailyTask)
            row = replace(row, children=children)
        elif row.kind == "daily_step" or is_hatch(row):
            row = _manual_step(row, plan, executor)
        else:
            row = _expand(row, plan, executor)
        rows.append(row)
    return replace(plan, members=tuple(rows))


def _commission(task, ctx):
    """One dispatched battle, including settlement. A later turn rechecks the actual balance."""
    checkpoint = {"battles": ctx.checkpoint.get("battles", 0) + 1}
    if task.commission_type == "event":
        # A failed return from an event can mean the reward was already claimed.
        ctx.retry_allowed = False
        stage = task.run_once(ctx.checkpoint.get("event_stage"))
        if stage is None:
            return Done()
        after = task.leave_event(stage)
        cost = stage.cost
        checkpoint["event_stage"] = stage
    else:
        if not task.ui_ensure(COMMISSION_PAGES[task.commission_type]):
            raise TaskDisabledException()
        cost = COMMISSION_COSTS[task.commission_type]
        before = task._get_power()
        if before is None:
            return Done("failed", task.tr("任务执行失败"))
        if before < cost:
            return Done()
        task.run_once()
        after = task._get_power()
        if after is None or after >= before:
            return Done("failed", task.tr("任务执行失败"))
    if ctx.member.options.get("until_empty") and after >= cost:
        # The next battle gets a fresh retry budget, while keeping one daily occurrence.
        ctx.progress()
        ctx.run.attempts = 0
        return Yield(checkpoint)
    return Done()


def _perform(task, ctx, shared):
    step = ctx.member
    key = step.target
    if key == "harvest":
        return task.claim()
    if key == "add_seeds":
        return task.add_seeds()
    if key == "replenish":
        return task.run_plan(step.options.get("name", ""), shared_visit=shared, rows=step.options.get("queue"))
    if key == "commission":
        return _commission(task, ctx)
    if key in _CLAIMS:
        return getattr(task, _CLAIMS[key])()
    if key == "seed":
        return task.run()
    return task.run(shared_visit=True) if shared else task.run()


def execute_daily_step(host, ctx):
    """Use the same binding, pause budget and input owner as ordinary queue members."""
    step = ctx.member
    task = _registered(host.executor, _implementation(step))
    options = step.options.get("settings", {})
    if not isinstance(options, dict):
        raise InvalidMember(step.target)
    scope, config = task_settings(task, options, ctx.queue.state.plan.account)
    # Only the whitelisted atomic methods in _STEPS get a default retry budget.
    ctx.retry_allowed = getattr(task, "queue_replay_safe", True) is True
    group = ctx.queue.members[ctx.run.member_id]
    steps = group.children or (step,)
    index = steps.index(step)

    def in_home(position):
        return (
            0 <= position < len(steps)
            and steps[position].kind == "daily_step"
            and steps[position].target in _HOME
            and steps[position].enabled
        )

    shared = in_home(index) and in_home(index + 1)
    same_visit = (
        in_home(index)
        and in_home(index - 1)
        and steps[index - 1].id == host.last_completed_step
        and ctx.run.results.get(steps[index - 1].id, Done("skipped")).result == "done"
    )
    with ctx.bind_task(task, scope, config):
        # Retain the terminal failure frame, not a later screenshot of an unrelated step.
        def capture_failure():
            if (not ctx.retry_allowed or ctx.run.attempts >= step.retries) and not ctx.checkpoint.get(
                "failure_captured"
            ):
                ctx.checkpoint["failure_captured"] = True
                with suppress(Exception):
                    task.screenshot(f"DailyTask_FailTask_{step.target}")

        try:
            event = step.target == "commission" and task.commission_type == "event"
            if (ctx.run.attempts or not same_visit) and (not event or task.should_ensure_main_on_start()):
                task.ensure_main(time_out=90)
            result = _perform(task, ctx, shared)
            return_home = step.target in ("harvest", "add_seeds") and not shared
            if (return_home or step.target in _CLAIMS or step.target == "commission") and not task.ui_ensure(page_main):
                raise TaskDisabledException()
        except (FinishedException, TaskDisabledException):
            raise
        except Exception:
            capture_failure()
            raise
        if result is False or (isinstance(result, Done) and result.result == "failed"):
            capture_failure()
            return result if isinstance(result, Done) else Done("failed", task.tr("任务执行失败"))
        return result if isinstance(result, (Done, Yield)) else Done()


def finish_daily_group(host, ctx):
    """Project all settled action results into the usual single-account report, exactly once."""
    if ctx.run.member_id not in ctx.queue.state.runs:
        _report(host, ctx.run, interrupted=False)


def abort_daily_groups(host):
    """Record interruptions without sending input, opening a file, or switching accounts."""
    for run in host.queue.state.runs.values():
        try:
            _report(host, run, interrupted=True)
        except Exception:
            host.logger.exception("Could not save interrupted daily summary")


def _report(host, run, *, interrupted):
    group = host.queue.members.get(run.member_id)
    if (
        not group
        or group.target != _DAILY
        or "daily_summary" not in group.options
        or run.checkpoint.get("summary_sent")
    ):
        return
    run.checkpoint["summary_sent"] = True
    daily = _registered(host.executor, DailyTask)
    scope = AccountScope(host.queue.state.plan.account)
    options = dict(group.options["daily_summary"])
    if interrupted:
        options["自动打开汇总文件"] = False
    with daily.use_account(scope, options=options):
        runner = daily.daily_runner = DailyTaskRunner(daily, daily.build_task_plan())
        grouped = defaultdict(list)
        for child in group.children:
            if not child.enabled:
                continue
            active = run.action_id == child.id and run.phase not in ("ready", "frozen")
            grouped[child.options["section"]].append(
                run.results.get(child.id, Done("aborted" if active else "pending"))
            )
        runner.finish_group(grouped, interrupted=interrupted)
        daily.run_daily_finally()
