"""Prepare queue commands from the desktop and the local bridge, without starting a second executor."""

from copy import deepcopy
from threading import RLock

from src.super_queue.model import Plan, new_id
from src.super_queue.shiny import active_account, shiny_guard

_request_lock = RLock()


def prepare_start(host, plan: Plan, *, trial=False, wake_token=None, pending=None) -> str:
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

    executor = host.executor
    with _request_lock:
        if (
            host.pending_plan is not None
            or host.preset_owner is not None
            or executor.current_job
            or executor.exclusive_owner
            or any(
                task.enabled or task.running or task.paused or (pending and pending(task))
                for task in executor.onetime_tasks
            )
        ):
            raise ValueError(host.tr("请先停止正在运行的任务。"))
        request_id = new_id()
        host.pending_plan = deepcopy(plan)
        host.pending_wake_token = wake_token
        host.queue_request_id = request_id
        # A cancelled route preview may still have a queued Qt cleanup callback.
        host.single_kind = ""
        host.single_route_key = None
        host.snapshot = None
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
