"""Compile the existing daily entry points into finite, account-scoped queue groups."""

from collections import defaultdict
from dataclasses import dataclass, replace

from ok import FinishedException, TaskDisabledException

from src.data.home_replenishment import AUTO_KEY
from src.data.page import page_main
from src.home.hatch import HatchClaimFailed
from src.home.hatch_config import validate_settings
from src.interaction.mouse import InputFocusError
from src.super_queue.model import Member, digest
from src.super_queue.scheduler import Defer, Done, Run, Yield
from src.tasks.daily.daily_summary import section_label, summarize_group
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask, CommissionUnconfirmed
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask, SeedStorageBlocked
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_order_task import HomeOrderTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from src.tasks.queue_members import InvalidMember, MemberSession, ReviewRequired

_PRESETS = {
    f"{cls.__module__}.{cls.__name__}": cls for cls in (DailyTask, HomeDailyTask, ClaimDailyTask, CommissionDailyTask)
}
_DAILY = f"{DailyTask.__module__}.{DailyTask.__name__}"
_CLAIMS = {"mail": "claim_mail", "shop": "claim_shop", "activity": "claim_active", "monthly": "claim_big_month_card"}
_HOME = frozenset(("harvest", "add_seeds", "hatch"))
_STEPS = {
    "harvest": HomeDailyTask,
    "add_seeds": HomeDailyTask,
    "hatch": HomeHatchTask,
    "home_order": HomeOrderTask,
    "seed": SeedShopTask,
    "commission": CommissionDailyTask,
    **dict.fromkeys(_CLAIMS, ClaimDailyTask),
}


def daily_step_task(executor, step):
    """Resolve the registered implementation without binding it or changing its settings."""
    try:
        cls = _STEPS[step.target]
    except KeyError:
        raise InvalidMember(step.target) from None
    return _registered(executor, cls)


def _registered(executor, cls):
    task = next((t for t in executor.onetime_tasks if isinstance(t, cls)), None)
    if task is None:
        raise InvalidMember(cls.__name__)
    return task


def _compile(row, settings, home, *, tr=str):
    """Derive steps from switches once. Never persist account overrides to the editor's row."""
    kind = _PRESETS[row.target]
    daily = kind is DailyTask
    visit = kind is HomeDailyTask or (daily and settings.get("家园每日", True))
    steps = []

    def add(target, section, *, after=None, **options):
        step = Member(
            "daily_step",
            target,
            id=digest([row.id, target])[:32],
            label=section_label(section, tr),
            options={"section": section, **options},
            depends_on=(after.id,) if after else (),
            retries=row.retries,
            pause_on_failure=row.pause_on_failure,
            retry_interval=row.retry_interval,
            # Finish purchase retries before refilling. A failed purchase must still allow stored seeds.
            on_failure="skip" if target == "seed" and visit and row.on_failure == "tail" else row.on_failure,
            stall_timeout=row.stall_timeout,
        )
        steps.append(step)
        return step

    if daily and settings.get("自动孵化", True):
        add("hatch", "自动孵化")
    if daily and settings.get(AUTO_KEY) is True:
        add("replenish", AUTO_KEY)
    if daily and settings.get("一键家园订单"):
        add("home_order", "一键家园订单")
    commission = None
    if kind is CommissionDailyTask or (daily and settings.get("委托每日")):
        commission = add("commission", "委托每日", until_empty=True)
    if kind is ClaimDailyTask or (daily and settings.get("每日收菜")):
        for name in _CLAIMS:
            add(name, "每日收菜", after=commission if name in ("activity", "monthly") else None)
    if daily and settings.get("自动买种子"):
        add("seed", "自动买种子")
    if visit:
        # Include this round's purchases, but allow existing seeds when shopping is skipped.
        harvest = add("harvest", "家园每日")
        if home.get("自动添加种子"):
            add("add_seeds", "家园每日", after=harvest)
    if not steps:
        raise InvalidMember(tr("请至少启用一项日常任务。"))
    options = {}
    if daily:
        options["daily_summary"] = {
            "生成汇总文件": settings.get("生成汇总文件", True),
            "自动打开汇总文件": settings.get("自动打开汇总文件", False),
        }
    return replace(row, kind="group", children=tuple(steps), options=options)


def _snapshot(step, task, config):
    if step.target == "hatch":
        validate_settings(config)
    snapshot = {key: config[key] for key in task.default_config if key in config}
    return replace(step, options={**step.options, "settings": snapshot})


def _expand(row, executor, environment):
    if row.kind != "task" or row.target not in _PRESETS or not row.enabled:
        return row
    task = _registered(executor, _PRESETS[row.target])
    _, settings = environment.settings(task, row.options)
    home = settings if isinstance(task, HomeDailyTask) else {}
    if isinstance(task, DailyTask) and settings.get("家园每日", True):
        _, home = environment.settings(_registered(executor, HomeDailyTask), {})
    group = _compile(row, settings, home, tr=task.tr)
    children = []
    for step in group.children:
        if step.target == "replenish":
            children.append(step)
            continue
        impl = daily_step_task(executor, step)
        if impl is task:
            config = settings
        else:
            _, config = environment.settings(impl)
        children.append(_snapshot(step, impl, config))
    return replace(group, children=tuple(children))


def _manual_step(step, executor, environment):
    """Validate and snapshot a hand-inserted action just like a compiled preset action."""
    if not step.enabled or step.kind != "daily_step" or step.target == "replenish":
        return step
    task = daily_step_task(executor, step)
    fields = {"section": str, "settings": dict}
    if step.target == "commission":
        fields["until_empty"] = bool
    if any(k not in fields or type(value) is not fields[k] for k, value in step.options.items()):
        raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
    _, config = environment.settings(task, step.options.get("settings", {}))
    return _snapshot(step, task, config)


def expand_daily(plan, executor, *, environment=None):
    """Keep the saved root ID, schedule, and cooldown. Do not nest a composite task in a group."""
    if environment is None:
        from src.tasks.account_session import QueueEnvironment

        environment = QueueEnvironment.current(executor)
    rows = []
    for row in plan.members:
        if row.enabled and row.kind == "group":
            if any(s.enabled and s.kind == "task" and s.target in _PRESETS for s in row.children):
                raise InvalidMember("Nested daily preset")
            children = tuple(_manual_step(s, executor, environment) for s in row.children)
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
        elif row.kind == "daily_step":
            row = _manual_step(row, executor, environment)
        else:
            row = _expand(row, executor, environment)
        rows.append(row)
    return replace(plan, members=tuple(rows))


def _capture_failure(task, target):
    try:
        task.screenshot(f"DailyTask_FailTask_{target}")
    except (FinishedException, TaskDisabledException, InputFocusError):
        raise
    except Exception:
        # Diagnostics must not turn one failed step into a replay or hide a cancellation.
        task.logger.exception("Could not save daily failure screenshot")


@dataclass
class CommissionVisit:
    """A confirmed board left open until the next dispatch. Never stored in the checkpoint."""

    run: Run
    execution_id: str
    step_id: str
    target: str
    pause_state: tuple[float | None, float]
    reusable: bool = True

    @staticmethod
    def _pause_state(host):
        # A pause can start and finish inside the executor's sleep between dispatches.
        owner = host.preset_owner or host
        return host.executor.pause_start, owner._active_time_paused_total

    @classmethod
    def from_session(cls, ctx):
        target = ctx.member.options["settings"]["选择委托"]
        host = ctx.host
        return cls(ctx.run, host.execution_id, ctx.member.id, target, cls._pause_state(host))

    def matches(self, host, run):
        # Siblings share Run.id but own separate Run instances. A later cycle gets a new one.
        if not self.reusable or run is not self.run or run.attempts:
            return False
        step = host.queue.action(run)
        return (
            host.execution_id == self.execution_id
            and self._pause_state(host) == self.pause_state
            and step.id == self.step_id
            and step.options["settings"]["选择委托"] == self.target
        )

    def leave(self, host):
        """Restore the previous task's input binding without acquiring the next timer."""
        if host.execution_id != self.execution_id:
            raise ReviewRequired(host.tr("运行记录已变化，请重新核对。"))
        ctx = MemberSession(host, host.queue, self.run)
        if ctx.member.id != self.step_id or ctx.member.options["settings"]["选择委托"] != self.target:
            raise ReviewRequired(host.tr("运行记录已变化，请重新核对。"))
        task = _registered(host.executor, CommissionDailyTask)
        scope, config = host.environment.settings(task, ctx.member.options["settings"])
        with ctx.bind_task(task, scope, config):
            try:
                task.leave_commission()
            except ReviewRequired:
                _capture_failure(task, "commission")
                raise


def _commission(task, ctx):
    checkpoint = task.advance_commission(ctx.checkpoint, until_empty=ctx.member.options.get("until_empty", False))
    if checkpoint is None:
        return Done()
    ctx.progress()
    ctx.run.attempts = 0
    return Yield(checkpoint)


def _perform(task, ctx, shared):
    key = ctx.member.target
    if key == "harvest":
        return task.claim()
    if key == "add_seeds":
        return task.add_seeds()
    if key == "commission":
        return _commission(task, ctx)
    if key in _CLAIMS:
        return getattr(task, _CLAIMS[key])()
    if key == "hatch" and shared:
        return task.run(shared_visit=True)
    return task.run()


def execute_daily_step(host, ctx):
    """Use the same binding, pause budget and input owner as ordinary queue members."""
    step = ctx.member
    if step.target == "replenish":
        return host.replenish_once(ctx)
    task = daily_step_task(host.executor, step)
    options = step.options.get("settings", {})
    if not isinstance(options, dict):
        raise InvalidMember(step.target)
    scope, config = host.environment.settings(task, options)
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
                _capture_failure(task, step.target)

        try:
            if step.target == "commission":
                same_visit = host.commission_visit is not None and host.commission_visit.matches(host, ctx.run)
            event = step.target == "commission" and task.commission_type == "event"
            if (ctx.run.attempts or not same_visit) and (not event or task.should_ensure_main_on_start()):
                task.ensure_main(time_out=90)
            result = _perform(task, ctx, shared)
            return_home = step.target in ("harvest", "add_seeds") and not shared
            if (return_home or step.target in _CLAIMS) and not task.ui_ensure(page_main):
                raise TaskDisabledException()
        except SeedStorageBlocked as exc:
            # Keep the storage view for inspection. The step already exhausted its two retries.
            ctx.retry_allowed = False
            ctx.pause_reason = str(exc)
            capture_failure()
            return Done("failed", str(exc))
        except CommissionUnconfirmed as exc:
            # A safe exit can allow independent actions here, never a new login.
            ctx.retry_allowed = False
            host.environment.mark_review(str(exc))
            capture_failure()
            task.leave_commission()
            return Done("failed", str(exc))
        except HatchClaimFailed as exc:
            ctx.retry_allowed = False
            host.environment.mark_review(str(exc) or task.tr("待核对"))
            capture_failure()
            try:
                task.ensure_main(time_out=30)
            except (FinishedException, TaskDisabledException, InputFocusError):
                raise
            except Exception as error:
                raise ReviewRequired(str(error)) from error
            return Done("failed", str(exc))
        except (FinishedException, TaskDisabledException, InputFocusError):
            raise
        except Exception:
            capture_failure()
            raise
        if result is False or (isinstance(result, Done) and result.result == "failed"):
            capture_failure()
            return result if isinstance(result, Done) else Done("failed", task.tr("任务执行失败"))
        return result if isinstance(result, (Done, Defer, Yield)) else Done()


def finish_daily_group(host, ctx):
    """The scheduler removed this completed group from the active runs."""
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
    if not group or group.target != _DAILY or "daily_summary" not in group.options:
        return
    daily = _registered(host.executor, DailyTask)
    options = dict(group.options["daily_summary"])
    if host.environment.review:
        options["自动打开汇总文件"] = False
    scope, config = host.environment.settings(daily, options)
    with daily.use_account(scope, config=config):
        grouped = defaultdict(list)
        for child in group.children:
            if not child.enabled:
                continue
            active = run.action_id == child.id and run.phase not in ("ready", "frozen")
            grouped[child.options["section"]].append(
                run.results.get(child.id, Done("aborted" if active else "pending"))
            )
        summary = summarize_group(
            daily.summary_sections,
            grouped,
            account_id=scope.account_id,
            account_user=scope.username,
            interrupted=interrupted,
        )
        daily.write_summary(summary)
