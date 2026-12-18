"""Prepare queue commands from the desktop and the local bridge, without starting a second executor."""

from copy import deepcopy
from threading import RLock

from src.account.session import active_account
from src.super_queue.model import Plan, new_id
from src.super_queue.shiny import shiny_guard

_request_lock = RLock()


def prepare_start(
    host,
    plan: Plan,
    *,
    trial=False,
    wake_token=None,
    pending=None,
) -> str:
    """Arm one immutable launch. The caller submits it to the framework's start controller."""
    if wake_token is not None:
        if (
            trial
            or not isinstance(wake_token, str)
            or not wake_token
            or not any(row.enabled and row.schedule and row.schedule.wake for row in plan.members)
        ):
            raise ValueError(host.tr("请先添加并启用成员。"))
    else:
        finite = trial or not plan.repeat
        if (finite or not plan.production) and not any(m.enabled and not (finite and m.schedule) for m in plan.members):
            raise ValueError(host.tr("请先添加并启用成员。"))

    with _request_lock:
        request_id = _arm(host, trial, pending)
        host.pending_plan = deepcopy(plan)
        host.pending_wake_token = wake_token
        return request_id


def prepare_batch_start(
    host,
    batch,
    *,
    trial=False,
    block_id=None,
    plans_path=None,
    accounts_path=None,
    expected_revision=None,
    pending=None,
) -> str:
    """Freeze the chosen templates and settings once, before submitting a single framework task."""
    from src.tasks.account_batch import compile_batch
    from src.tasks.account_batch_store import prepare_batch

    prepared = prepare_batch(batch, plans_path=plans_path, accounts_path=accounts_path, block_id=block_id)
    if expected_revision is not None and expected_revision != prepared.revision:
        raise ValueError(host.tr("运行记录已变化，请重新核对。"))
    with _request_lock:
        environments = compile_batch(host, prepared, trial=trial)
        request_id = _arm(host, trial, pending)
        host.pending_batch = prepared
        host.pending_environments = environments
        host.pending_block_id = block_id or ""
        host.pending_accounts_path = accounts_path
        return request_id


def _require_idle(host, pending):
    executor = host.executor
    if (
        host.pending_plan is not None
        or vars(host).get("pending_batch") is not None
        or host.preset_owner is not None
        or executor.current_job
        or executor.exclusive_owner
        or any(
            task.enabled or task.running or task.paused or (pending and pending(task))
            for task in executor.onetime_tasks
        )
    ):
        raise ValueError(host.tr("请先停止正在运行的任务。"))


def _arm(host, trial, pending):
    _require_idle(host, pending)
    request_id = new_id()
    host.queue_request_id = request_id
    # A cancelled route preview may still have a queued Qt cleanup callback.
    host.single_kind = ""
    host.single_route_key = None
    host.snapshot = None
    host.batch_progress = host.batch_result = None
    host.trial = trial
    return request_id


def cancel_start(host, request_id: str) -> bool:
    """Forget only this command after a refused or cancelled submission."""
    with _request_lock:
        if not request_id or getattr(host, "queue_request_id", None) != request_id or host.running:
            return False
        host.queue_request_id = None
        host.pending_plan = None
        host.pending_wake_token = None
        host.pending_batch = None
        host.pending_environments = None
        host.pending_block_id = ""
        host.pending_accounts_path = None
        host.trial = False
        return True


def set_paused(host, paused: bool, *, guard=None) -> bool:
    """Pause the visible owner, never the member currently borrowing its executor slot."""
    if not host.running:
        return False
    owner = getattr(host, "preset_owner", None) or host
    if bool(owner.paused or host.executor.paused) == paused:
        return True
    if paused:
        owner.pause()
    else:
        if (shiny_guard if guard is None else guard).stopped(active_account(host)):
            raise ValueError(host.tr("请先解除闪光保护。"))
        owner.unpause()
    return True
