"""Resolve typed remote controls against the current desktop executor."""

import hmac
import json
import secrets
import time
from datetime import datetime

from src.super_queue import shiny, wake
from src.super_queue.control import cancel_start, prepare_start, set_paused
from src.super_queue.model import digest, new_id
from src.super_queue.store import plan_revision

from .events import account_tag, active_queue, private_identities, progress, safe_text
from .plans import PlanService, plan_private


class BridgeError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def _task_id(task):
    cls = type(task)
    return digest([cls.__module__, cls.__name__])[:32]


def _task_name(owner, host=None):
    return safe_text(owner.name, private=private_identities(owner, host))


def _check_fields(data, *keys):
    if data.keys() != set(keys) or any(not isinstance(data[k], str) or not data[k] for k in keys):
        raise BridgeError(400, "请求参数无效")


class RemoteControl:
    """All writes enter through the same serialized UI dispatch as local controls."""

    def __init__(self, runtime, *, guard=None, plans_path=None):
        self.runtime = runtime
        self._guard = guard
        self._plans_path = plans_path
        self._revision_key = secrets.token_bytes(32)
        self._launch = None
        self._run_id = ""

    @property
    def guard(self):
        return self._guard if self._guard is not None else shiny.shiny_guard

    @property
    def executor(self):
        return self.runtime.executor

    @property
    def controller(self):
        return self.runtime.app.start_controller

    @property
    def plans(self):
        return PlanService(path=self._plans_path, executor=self.executor)

    def _business(self):
        for task in self.executor.onetime_tasks:
            cls = type(task)
            # The hatch collector is hidden from the desktop but is an independent preset.
            if cls.__name__ in ("SuperQueueTask", "HomeProductionTask") or cls.__module__.startswith("src.tasks.test."):
                continue
            if getattr(task, "visible", True) or cls.__name__ == "HomeHatchTask":
                yield task

    def _identity(self, task):
        task_id = _task_id(task)
        # Detect a changed preset without sending its configuration or account list to the phone.
        settings = getattr(task, "config", None) or getattr(task, "default_config", {})
        encoded = json.dumps([task_id, task.name, settings], sort_keys=True, default=str).encode()
        revision = hmac.digest(self._revision_key, encoded, "sha256").hex()
        return {"id": task_id, "revision": revision, "name": _task_name(task)}

    def tasks(self):
        return [self._identity(task) for task in self._business()]

    def _resolve_task(self, task_id, revision):
        matches = [task for task in self._business() if _task_id(task) == task_id]
        if len(matches) != 1 or self._identity(matches[0])["revision"] != revision:
            raise BridgeError(409, "任务或配置已变化，请刷新任务列表")
        return matches[0]

    def _state(self, task):
        if task.paused:
            return "paused"
        if task.running or self.executor.current_task is task:
            return "paused" if getattr(self.executor, "paused", False) is True else "running"
        if self.controller.is_task_pending(task):
            return "pending"
        return "queued" if task.enabled else "idle"

    def _host(self):
        return next((t for t in self.executor.onetime_tasks if type(t).__name__ == "SuperQueueTask"), None)

    def _owner(self):
        owner, host = active_queue(self.executor)
        if owner is not None and self._state(owner) != "idle":
            return owner, host
        current = self.executor.current_task
        tasks = [t for t in self.executor.onetime_tasks if getattr(t, "queue_context", None) is None]
        if current is not None and current in tasks:
            return current, current if current is self._host() else None
        for task in tasks:
            if self._state(task) != "idle":
                return task, task if task is self._host() else None
        return None, None

    def _run(self, owner, host, *, started=False):
        # Framework launch tickets survive pending -> running. A subsequent launch
        # of the same task instance must invalidate all earlier control buttons.
        ticket = getattr(owner, "_launch_ticket", None) or getattr(owner, "queue_request_id", None)
        execution = getattr(host, "execution_id", "") if host and host.running else ""
        key = (owner, ticket)
        if (
            started
            or self._launch is None
            or self._launch[:2] != key
            or (execution and self._launch[2] and execution != self._launch[2])
        ):
            self._run_id = new_id()
        self._launch = (*key, execution)
        return self._run_id

    def _saved_plan(self, plan):
        if plan is None:
            return None
        try:
            return next((p for p in self.plans.plans() if p["id"] == plan.id), None)
        except (OSError, ValueError, KeyError):
            return None

    def current(self):
        owner, host = self._owner()
        if owner is None:
            self._launch = None
            return None
        state = self._state(owner)
        queue = getattr(host, "_queue", None)
        plan = getattr(host, "pending_plan", None)
        if plan is None and queue is not None:
            plan = queue.state.plan
        snapshot = getattr(host, "snapshot", None)
        if plan is None and snapshot and state in ("running", "paused"):
            plan = snapshot.plan
        account = shiny.active_account(host or owner) or (plan.account if plan else "")
        private = private_identities(owner, host, account=account)
        actions = ["stop"]
        token = ""
        if state == "running":
            actions.append("pause")
            if host and hasattr(host, "current_action_token"):
                token = host.current_action_token()
                if token:
                    actions.append("skip")
        elif state == "paused" and not self.guard.stopped(shiny.active_account(host or owner)):
            actions.append("resume")
        revision = ""
        if plan:
            revision = (getattr(host, "plan_revision", "") if queue else "") or plan_revision(plan)
        saved = self._saved_plan(plan) if owner is host else None
        return {
            "id": _task_id(owner),
            "name": safe_text(owner.name, private=private),
            "state": state,
            "run_id": self._run(owner, host),
            "action_token": token,
            "plan_id": plan.id if plan else "",
            "plan_name": saved["name"] if saved else "",
            "revision": revision,
            "plan_changed": bool(saved and saved["revision"] != revision),
            "wake": bool(getattr(host, "wake_active", False) or getattr(host, "pending_wake_token", None)),
            "account": account_tag(account),
            "info": progress(owner, host, private=private),
            "wait": safe_text(getattr(host, "wait_message", ""), private=private),
            "next_at": getattr(queue, "next_at", None),
            "actions": actions,
        }

    def log(self):
        snapshot = getattr(self._host(), "snapshot", None)
        if not snapshot:
            return []
        names = {m.id: m.label or m.target for m in snapshot.plan.members}
        names["production"] = "随队制作"
        private = plan_private(snapshot.plan)
        return [
            {
                "timestamp": datetime.fromtimestamp(at).astimezone().isoformat(timespec="seconds"),
                "name": safe_text(names.get(key, "临时成员"), private=private),
                "result": safe_text(result),
                "detail": safe_text(detail, private=private),
            }
            for at, key, result, detail in snapshot.events[-60:]
        ]

    def _ensure_idle(self):
        for task in self.executor.onetime_tasks:
            if self._state(task) != "idle":
                raise BridgeError(409, "已有手动任务运行、暂停或等待启动")
        if (
            getattr(self.executor, "exclusive_owner", None)
            or getattr(self.executor, "current_job", None)
            or getattr(self.executor, "_job_queue", None)
        ):
            raise BridgeError(409, "游戏正在被其他操作占用")

    def _submitted(self, owner, host=None):
        return {
            "state": "accepted",
            "name": _task_name(owner, host),
            "run_id": self._run(owner, host, started=True),
        }

    def start_task(self, data):
        _check_fields(data, "task_id", "revision")
        task = self._resolve_task(data["task_id"], data["revision"])
        self._ensure_idle()
        if self.guard.stopped(shiny.active_account(task)):
            raise BridgeError(409, "请先解除闪光保护")
        if type(task).__name__ in ("RunRouteTask", "RunPatrolTask"):
            task.single_route_key = None
        if self.controller.start(task) is False:
            raise BridgeError(409, "启动请求被拒绝，请检查其他任务和闪光保护")
        return self._submitted(task)

    def start_plan(self, data):
        _check_fields(data, "plan_id", "revision")
        return self._launch_plan(self.plans.load(data["plan_id"], data["revision"]))

    def wake_due(self, data):
        _check_fields(data, "token")
        token = data["token"]
        if len(token) != 64 or any(c not in "0123456789abcdef" for c in token):
            raise BridgeError(400, "拉起标识无效")
        resolved = wake.resolve_wake(token, time.time(), path=self._plans_path)
        if resolved is None:
            return {"state": "expired"}
        plan, _ = resolved
        return self._launch_plan(plan, token)

    def _launch_plan(self, plan, token=None):
        host = self._host()
        if host is None:
            raise BridgeError(503, "超级队列尚未就绪")
        if token:
            current = self.current()
            if current and current["plan_id"] == plan.id and not current["wake"]:
                # An edited plan takes effect on its next launch. Never start a
                # second copy beside the current snapshot, even while paused.
                return {
                    "state": "running" if current["revision"] == plan_revision(plan) else "changed",
                    "run_id": current["run_id"],
                }
        self._ensure_idle()
        account = shiny.resolve_guard_account(plan.account, host)
        if self.guard.stopped(account) or (token and plan.account and not account):
            if token:
                return {"state": "protected"}
            raise BridgeError(409, "请先核对账号并解除闪光保护")
        try:
            ticket = prepare_start(host, plan, wake_token=token, pending=self.controller.is_task_pending)
        except ValueError as exc:
            raise BridgeError(409, safe_text(str(exc))) from None
        try:
            if self.controller.start(host) is False:
                raise BridgeError(409, "队列启动被拒绝，请检查任务占用和保护状态")
        except Exception:
            cancel_start(host, ticket)
            raise
        return self._submitted(host, host)

    def edit_schedule(self, data):
        options = data.copy()
        task = None
        if data.get("op") == "add":
            task = self._resolve_task(data.get("task_id"), options.pop("task_revision", None))
        return self.plans.edit(options, task=task)

    def control(self, data):
        op = data.get("op")
        if op not in ("pause", "resume", "skip", "stop"):
            raise BridgeError(400, "队列操作无效")
        if op == "skip":
            _check_fields(data, "op", "run_id", "action_token")
        else:
            _check_fields(data, "op", "run_id")
        owner, host = self._owner()
        if owner is None or self._run(owner, host) != data["run_id"]:
            raise BridgeError(409, "运行已变化，请刷新状态")
        target = host or owner
        if op == "stop":
            ticket = getattr(owner, "queue_request_id", None)
            if self.controller.is_task_pending(owner):
                self.controller.cancel_task(owner)
            if owner.enabled or owner.running or owner.paused or self.executor.current_task is owner:
                owner.disable()
                owner.unpause()
            if owner is host and ticket:
                cancel_start(owner, ticket)
            state = "stopped"
        elif op == "skip":
            if self._state(owner) != "running" or not host or not host.request_skip(data["action_token"]):
                raise BridgeError(409, "当前步骤已变化或不能跳过")
            state = "skip_requested"
        else:
            if op == "resume" and self.guard.stopped(shiny.active_account(target)):
                raise BridgeError(409, "请先解除闪光保护")
            if not set_paused(target, op == "pause", guard=self.guard):
                raise BridgeError(409, "当前任务尚未运行或已结束")
            state = "paused" if op == "pause" else "running"
        return {"state": state, "name": _task_name(owner, host)}
