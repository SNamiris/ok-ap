"""Compile the patrol task's settings and run one package on the shared queue host."""

from dataclasses import dataclass, field

from src.core.local_meta import strategy_package
from src.core.strategies import builtin_strategy, strategy_identity
from src.patrol.runner import MAX_RETRIES, PatrolRunner
from src.patrol.scheduler import PatrolCheckpoint, PatrolScheduler
from src.patrol.store import Patrol, patrol_store
from src.patrol.target_tracker import PatrolTargetSession
from src.route.navigation import ROUTE_FOCUS_ERRORS
from src.super_queue.model import Member, Plan
from src.super_queue.scheduler import Done, Tail
from src.super_queue.shiny import check_strategy
from src.tasks.queue_members import InvalidMember


@dataclass
class _PatrolContext:
    # Large tracks and observations belong to this launch, never to State or its GUI snapshots.
    sessions: dict[str, PatrolTargetSession] = field(default_factory=dict)
    checkpoints: dict[tuple[str, str], tuple[str, PatrolCheckpoint]] = field(default_factory=dict)
    failures: dict[tuple[str, str], str] = field(default_factory=dict)


def patrol_plan(config, *, tr=str):
    """A manual patrol visits its original slots once, including repeated folders."""
    queue = config.get("巡游队列")
    if not isinstance(queue, (list, tuple)) or not queue:
        raise ValueError(tr("请先选择巡游路线。"))
    active_calibration = config.get("超视距定位") is True
    children = []
    for position, key in enumerate(queue, 1):
        if not isinstance(key, str) or not key.strip():
            raise ValueError(tr("请为队列第 {number} 项选择巡游。").format(number=position))
        children.append(
            Member(
                "patrol",
                key,
                options={"超视距定位": active_calibration, "subroute_retries": True},
                retries=MAX_RETRIES,
                on_failure="tail",
            )
        )
    group = Member("group", "运行巡游", children=tuple(children))
    return Plan((group,), repeat=False, production=False)


def clear_patrol_context(host):
    """Release the private per-launch state after the last report or a stop."""
    host._patrol_context = None
    host._checkpoint = host._target_session = None


def run_patrol(host, folder):
    """Load once per attempt. Never retain an imported scheduler or locator."""
    host.progress = None
    checkpoint = vars(host).get("_checkpoint")
    if isinstance(checkpoint, PatrolCheckpoint):
        # Do not re-import a script whose module body or factory raised before the
        # scheduler could opt in, including on a later flight of a running package.
        checkpoint.replay_safe = False
    plan = None

    def before_load(scripted, source):
        nonlocal plan
        check_strategy(host, "patrol", scripted)
        if isinstance(checkpoint, PatrolCheckpoint):
            identity = strategy_identity("patrol", source, scripted)
            if checkpoint.strategy_id is not None and checkpoint.strategy_id != identity:
                raise InvalidMember(host.tr("执行策略已变化，请重新核对后启动。"))
            checkpoint.strategy_id = identity
        plan = Patrol.parse(source, (source / "patrol.json").read_bytes(), builtin=not scripted)
        if not plan.runnable:
            raise InvalidMember("Patrol needs at least one point in each subroute")

    with strategy_package("patrol", folder, before_load=before_load) as (meta, _):
        assert plan is not None
        factory = builtin_strategy("patrol").scheduler if meta is None else meta.get("scheduler")
        if not callable(factory):
            raise ValueError("Patrol META needs a scheduler")
        scheduler = factory(host, plan)
        if not isinstance(scheduler, PatrolScheduler) or scheduler.task is not host or scheduler.plan is not plan:
            raise TypeError("Expected a PatrolScheduler bound to this task and plan")
        if isinstance(checkpoint, PatrolCheckpoint):
            scheduler.checkpoint = checkpoint
        session = vars(host).get("_target_session")
        if isinstance(session, PatrolTargetSession):
            scheduler.target_session = session
        with host._watch_frames(None, None):
            scheduler.execute(queue_directory=folder if vars(host).get("_patrol_subroutes") else None)


def _run_package(host, ctx, checkpoint):
    member = ctx.member
    parent = ctx.queue.members[ctx.run.member_id]
    siblings = parent.children or ctx.queue.state.plan.members
    position = siblings.index(member) + 1
    runner = PatrolRunner(host, max_attempts=member.retries + 1)
    runner.restore_hud = True
    try:
        runner.run_package(member.target, position, len(siblings), other_packages=ctx.queue.has_peer(ctx.run))
    except InvalidMember as exc:
        return Done("failed", str(exc))
    if checkpoint.skipped:
        return Done("skipped")
    if checkpoint.pending_subroutes:
        return Tail({"pending_subroutes": list(checkpoint.pending_subroutes)})
    if checkpoint.plan is None or checkpoint.custom:
        error = checkpoint.subroutes[0].error
        detail = f"{position} · {member.target} · {error}" if error else ""
    else:
        detail = "\n".join(
            f"{position} · {checkpoint.plan.name} · #{number} · {error}"
            for number, error in checkpoint.failed_subroutes
        )
    return Done("failed", detail) if detail else Done()


def execute_patrol(host, ctx):
    """Run a patrol action. A new occurrence gets a fresh per-row checkpoint."""
    member = ctx.member
    context = vars(host).get("_patrol_context")
    if context is None:
        host._patrol_context = context = _PatrolContext()
    execution = host.execution_id
    slot = execution, member.id
    previous = context.checkpoints.get(slot)
    if previous is None or previous[0] != ctx.run.id:
        checkpoint = PatrolCheckpoint()
        context.checkpoints[slot] = ctx.run.id, checkpoint
        context.failures.pop(slot, None)
    else:
        checkpoint = previous[1]
    calibrate = member.options.get("超视距定位") is True
    if calibrate and execution not in context.sessions:
        context.sessions[execution] = PatrolTargetSession()
    host._target_session = context.sessions.get(execution) if calibrate else None
    host._checkpoint = checkpoint
    # A normal queue action (including an explicitly configured tail retry)
    # uses the scheduler's own budget. Only the patrol preset opts into the
    # old per-flight backoff, and an explicit retry interval overrides it.
    host._patrol_subroutes = (
        member.options.get("subroute_retries") is True and member.on_failure == "tail" and member.retry_interval is None
    )
    host.running_route_key = member.target
    host._logged_in = False
    host.progress = None
    try:
        if host._patrol_subroutes:
            result = _run_package(host, ctx, checkpoint)
        else:
            try:
                plan = patrol_store.load_for_run(member.target)
            except (KeyError, ValueError, OSError) as exc:
                raise InvalidMember(str(exc)) from exc
            check_strategy(host, "patrol", not plan.builtin)
            host.ensure_main(time_out=host.start_ensure_main_timeout)
            try:
                host.run_patrol(plan.directory)
            finally:
                ctx.retry_allowed = ctx.retry_allowed and checkpoint.replay_safe
            result = Done("skipped") if checkpoint.skipped else Done()
        if isinstance(result, Done):
            context.checkpoints.pop(slot, None)
            if result.result == "failed":
                context.failures[slot] = result.detail
                failures = (error for (owner, _), error in context.failures.items() if owner == execution)
                host.info_set(host.tr("失败"), "\n".join(failures))
        return result
    except ROUTE_FOCUS_ERRORS:
        # Keep the same occurrence and unfinished flight. A script can veto replay
        # even after declaring queue_replay_safe on its scheduler class.
        pending = checkpoint.pending_subroutes
        ctx.retry_allowed = (
            ctx.retry_allowed
            and checkpoint.replay_safe
            and ctx.result is None
            and not checkpoint.skipped
            and bool(pending)
            and not checkpoint.subroutes[pending[0]].finished
        )
        ctx.resume_flight = host._patrol_subroutes and ctx.retry_allowed
        raise
    finally:
        # The preset already budgets each subroute independently. Never wrap
        # an exhausted package in a second layer of whole-package retries.
        if host._patrol_subroutes:
            ctx.retry_allowed = False
        host.running_route_key = None
        host._checkpoint = host._target_session = None
        host._patrol_subroutes = False
