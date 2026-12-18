"""Account orchestration. A block owns one fully isolated queue execution on the same executor."""

import math
from dataclasses import dataclass, field, replace
from functools import partial

from ok import FinishedException, TaskDisabledException

from src.account.login import login_account
from src.account.session import bind_session, session_account, window_handle
from src.core.game_window import discard_frames
from src.super_queue.model import new_id
from src.super_queue.scheduler import QueueOutcome
from src.super_queue.shiny import shiny_guard
from src.tasks.account_batch_store import BatchIssue, BatchValidationError, PreparedBatch, PreparedBlock
from src.tasks.account_session import QueueEnvironment, prepare_account_switch, verify_registration
from src.tasks.queue_members import InvalidMember, ReviewRequired, _temporary, registered


@dataclass(frozen=True, slots=True)
class BatchProgress:
    batch_id: str
    batch_name: str
    revision: str
    block_id: str
    block_index: int
    block_count: int
    phase: str
    account_id: str
    plan_id: str
    plan_name: str
    selected_block_id: str
    private_names: tuple[str, ...] = field(repr=False)
    account_ids: tuple[str, ...] = field(repr=False)
    plan_names: tuple[str, ...] = field(default=(), repr=False)


def batch_progress(prepared: PreparedBatch, index=1, phase="pending", selected_block_id=""):
    item = prepared.blocks[index - 1]
    return BatchProgress(
        prepared.batch.id,
        prepared.batch.name,
        prepared.revision,
        item.block.id,
        index,
        len(prepared.blocks),
        phase,
        item.block.account_id,
        item.plan.id,
        item.plan_name,
        selected_block_id,
        tuple(row.username for row in prepared.blocks),
        tuple(block.account_id for block in prepared.batch.blocks),
        tuple(row.plan_name for row in prepared.blocks),
    )


@dataclass(frozen=True, slots=True)
class BlockResult:
    block_id: str
    account_id: str
    plan_id: str
    status: str = "not_started"
    outcome: QueueOutcome | None = None
    phase: str = ""


@dataclass(frozen=True, slots=True)
class BatchResult:
    status: str
    blocks: tuple[BlockResult, ...]


def _compile(host, plan, env, trial):
    runtime = env.compile(plan, host.executor, trial=trial, tr=host.tr)
    if not any(row.enabled and (runtime.repeat or not row.schedule) for row in runtime.members) and not (
        runtime.repeat and runtime.production
    ):
        raise InvalidMember(host.tr("请先添加并启用成员。"))
    tasks = registered(host.executor)
    for row in runtime.members:
        if not row.enabled:
            continue
        for action in row.children or (row,):
            if not action.enabled:
                continue
            if action.kind == "task":
                task = tasks.get(action.target)
                if task is None:
                    raise InvalidMember(host.tr("任务参数已变化，请重新配置。"))
                env.settings(task, action.options)
            elif action.kind in ("route", "patrol"):
                from src.patrol.store import patrol_store
                from src.route.store import route_store

                store = route_store if action.kind == "route" else patrol_store
                if not store.load(action.target, initialize_meta=False).runnable:
                    raise InvalidMember(host.tr("任务参数已变化，请重新配置。"))
    return env


def compile_batch(host, prepared: PreparedBatch, *, trial=False):
    """Validate even later targets before the first login. Do not load another block's timers."""
    environments = []
    issues = []
    positions = {b.id: i for i, b in enumerate(prepared.batch.blocks, 1)}
    for item in prepared.blocks:
        env = QueueEnvironment(item.scope)
        try:
            environments.append(_compile(host, item.plan, env, trial))
        except (ValueError, KeyError, OSError, TypeError) as exc:
            reason = str(exc) if isinstance(exc, InvalidMember) else host.tr("任务参数已变化，请重新配置。")
            issues.append(BatchIssue(item.block.id, positions[item.block.id], reason))
    if issues:
        raise BatchValidationError(tuple(issues))
    return tuple(environments)


def _boundary(host) -> bool:
    """Respect a pause requested on the last step, before any further game action."""
    paused = host.paused or host.executor.paused is True
    host.executor.check_enabled()
    if not (host.paused or host.executor.paused is True):
        return bool(paused)
    for _ in host.loop(time_out=math.inf, yield_frame=False):
        host.executor.check_enabled()
        if not (host.paused or host.executor.paused is True):
            return True
        host.executor.sleep(0.1)
    raise TaskDisabledException()


def _check_target(host, item: PreparedBlock, path):
    verify_registration(host, item.scope, path)
    if shiny_guard.stopped(item.block.account_id):
        raise ReviewRequired(host.tr("请先解除闪光保护。"))


def _verify_login(host, item, previous, path):
    _check_target(host, item, path)
    if shiny_guard.stopped(previous) or (previous and shiny_guard.protected(previous)):
        raise ReviewRequired(host.tr("请先解除闪光保护。"))


def _activate(host, item, previous, path):
    _boundary(host)
    verify = partial(_verify_login, host, item, previous, path)
    verify()
    target = item.block.account_id
    prepare_account_switch(host, previous=previous, target=target)
    if _boundary(host):
        prepare_account_switch(host, previous=previous, target=target, departing=False)
    verify()
    bind_session(host, "")
    discard_frames(host.executor)
    host._guard_account = ""
    host._logged_in = False
    backend = host.executor.interaction
    manager = host.executor.device_manager
    capture = host.executor.method
    window = window_handle(host.executor)
    with _temporary(host, _verify_login_target=verify):
        accepted = login_account(host, item.username)
    _boundary(host)
    if (
        accepted is not True
        or host.executor.interaction is not backend
        or host.executor.device_manager is not manager
        or host.executor.method is not capture
        or window_handle(host.executor) != window
    ):
        raise ReviewRequired(host.tr("未能确认切换账号，已停止当前编排。"))
    _check_target(host, item, path)
    bind_session(host, target)
    discard_frames(host.executor)
    host._guard_account = target
    # A rejected login must never rewrite the destination inventory.
    prepare_account_switch(host, previous=target, target=target)


def _execute(host, plan, env, trial):
    # Keep the device-specific _run_plan override on the same call path as ordinary launches.
    with _temporary(host, _launch_environment=env, trial=trial):
        result = host._run_plan(plan)
    if not isinstance(result, QueueOutcome) or not result.released:
        raise ReviewRequired(host.tr("待核对"))
    return result


def run_batch(host, prepared, *, environments=None, selected_block_id="", accounts_path=None):
    trial = host.trial
    results = [BlockResult(i.block.id, i.block.account_id, i.plan.id) for i in prepared.blocks]
    status = "failed"
    current = None
    host.batch_progress = batch_progress(prepared, selected_block_id=selected_block_id)
    try:
        if environments is None:
            environments = compile_batch(host, prepared, trial=trial)
        previous = session_account(host)
        for index, (item, env) in enumerate(zip(prepared.blocks, environments, strict=True)):
            _boundary(host)
            current = index
            host.execution_id = new_id()
            host.snapshot = host.progress = None
            host.info.clear()
            host.batch_progress = batch_progress(prepared, index + 1, "login", selected_block_id)
            _activate(host, item, previous, accounts_path)
            env.accounts_path = accounts_path
            host.batch_progress = replace(host.batch_progress, phase="running")
            outcome = _execute(host, item.plan, env, trial)
            results[index] = replace(results[index], status=outcome.status, outcome=outcome, phase="running")
            host.batch_progress = replace(host.batch_progress, phase="finishing")
            if outcome.review:
                raise ReviewRequired(outcome.review)
            if env.pause_after and index + 1 < len(prepared.blocks):
                host.pause()
            _boundary(host)
            if outcome.status == "stopped":
                status = "stopped"
                break
            previous = item.block.account_id
            _check_target(host, item, accounts_path)
            if session_account(host) != previous:
                raise ReviewRequired(host.tr("登录状态已变化，请重新核对账号。"))
            prepare_account_switch(host, previous=previous, target=previous, departing=False)
            current = None
        else:
            incomplete = any(r.status == "partial" for r in results)
            status = "partial" if incomplete else "completed"
    except (TaskDisabledException, FinishedException):
        status = "stopped"
        raise
    finally:
        if current is not None and environments is not None:
            outcome = environments[current].outcome
            if outcome is not None and results[current].outcome is None:
                outcome = replace(outcome, status=status)
            results[current] = replace(
                results[current], status=status, phase=host.batch_progress.phase, outcome=outcome
            )
        host.batch_result = BatchResult(status, tuple(results))
        host.batch_progress = replace(host.batch_progress, phase="completed" if status == "partial" else status)
        host._guard_account = None
        host.trial = False
    return host.batch_result
