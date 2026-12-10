"""ok-script 3.0.23 任务启动登录补丁：任意任务启动前统一处理登录并返回主界面。

背景：原本只有一键日常（DailyTaskRunner）会在运行前调用 ensure_main() 处理登录页、
加载画面、小月卡与领奖弹窗，其他一次性任务、自定义任务或仅通过顶部开始按钮启动
触发任务时无法完成登录。

本补丁通过两个入口覆盖全部启动方式：
1. 一次性任务执行前（TaskExecutor._prepare_task_for_run）：重置登录状态，并按任务的
   should_ensure_main_on_start() 在执行 run() 前调用 ensure_main() 完成登录并回到主界面。
   DailyTask 多账户切号及截图/界面调试类任务可显式关闭该前置动作；经 DailyFeature
   或 run_task_by_class 调用的子任务不经过此入口，不会重复归位。
2. 仅启动游戏或仅运行触发任务（StartController._do_start 未启用任何一次性任务）：
   在执行器首次调度前检查一次是否刚拉起游戏或当前正处于登录/小月卡/加载阶段；
   若是则完成登录并稳定回到主界面，若已在游戏内则不干预，避免误触返回或打断游玩。

升级 ok-script 前复核 StartController 与 TaskExecutor 契约。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from functools import wraps
from typing import Protocol, cast

from ok import FinishedException, Logger, TaskDisabledException, og
from ok.core.events import EventSignal, communicate
from ok.task.TaskExecutor import error_screenshot_name
from ok.util.process import prevent_sleeping

from src.core.base_game_task import BaseGameTask
from src.interaction.child_session import device_uses_child_session, track_child_session_launch

logger = Logger.get_logger(__name__)

_PATCH_INSTALLED = False
_start_state = threading.local()


class _LoginEventBus(Protocol):
    notification: EventSignal
    screenshot: EventSignal


class _FallbackApp:
    @staticmethod
    def tr(message: str) -> str:
        return message


class _StartupLoginHelper(BaseGameTask):
    """处理仅启动游戏或仅运行触发任务时的登录到主界面流程。"""

    ensure_main_on_start = False

    def __init__(self, executor, app):
        super().__init__(executor, app)
        self.name = "StartupLogin"

    def is_task_disabled(self) -> bool:
        executor = self.executor
        if executor.exit_event.is_set() or executor.paused or executor.exclusive_owner is not None:
            return True
        lock = getattr(executor, "lock", None)
        if lock is not None:
            with lock:
                if getattr(executor, "_job_queue", None) or getattr(executor, "onetime_task_queue", None):
                    return True
        elif getattr(executor, "_job_queue", None) or getattr(executor, "onetime_task_queue", None):
            return True
        return any(task.enabled for task in getattr(executor, "onetime_tasks", ()))

    def _check_interrupted(self) -> None:
        if self.executor.exit_event.is_set():
            raise FinishedException()
        if self.is_task_disabled():
            raise TaskDisabledException()

    def next_frame(self, time_out: float = 6.0):
        deadline = time.monotonic() + time_out
        while True:
            self._check_interrupted()
            if self.executor.can_capture():
                remaining = max(0.05, deadline - time.monotonic())
                frame = self.executor.next_frame(time_out=min(0.1, remaining))
                self._check_interrupted()
                if frame is not None:
                    return frame
            if time.monotonic() >= deadline:
                return None
            self.executor._wait_for_activity(min(0.1, max(0.0, deadline - time.monotonic())))

    def sleep(self, timeout):
        if timeout <= 0:
            return True
        deadline = self.active_time() + timeout
        while True:
            self._check_interrupted()
            remaining = deadline - self.active_time()
            if remaining <= 0:
                return True
            self.executor._wait_for_activity(min(remaining, 0.1))


def _resolve_app(executor):
    app = getattr(og, "app", None)
    if app is not None:
        return app
    for tasks in (getattr(executor, "onetime_tasks", ()), getattr(executor, "trigger_tasks", ())):
        for task in tasks:
            task_app = getattr(task, "_app", None)
            if task_app is not None:
                return task_app
    return _FallbackApp()


def _has_active_onetime_task(executor) -> bool:
    lock = getattr(executor, "lock", None)
    if lock is not None:
        with lock:
            if any(task.enabled for task in getattr(executor, "onetime_task_queue", ())):
                return True
    elif any(task.enabled for task in getattr(executor, "onetime_task_queue", ())):
        return True
    return any(task.enabled for task in getattr(executor, "onetime_tasks", ()))


def _run_startup_login(executor, *, launched: bool) -> bool:
    """在未指定一次性任务时检查并处理登录流程。被中断时返回 True。"""
    helper = _StartupLoginHelper(executor, _resolve_app(executor))
    try:
        if not launched:
            frame = helper.next_frame(time_out=1.0)
            if frame is None or not helper.is_login_screen(frame):
                return False
        interaction = getattr(executor, "interaction", None)
        if interaction is not None:
            interaction.on_run()
        logger.info("startup login detected, ensuring main page")
        prevent_sleeping(True)
        try:
            helper.ensure_main(esc=True, time_out=helper.start_ensure_main_timeout)
        finally:
            prevent_sleeping(False)
        return False
    except FinishedException:
        raise
    except TaskDisabledException:
        logger.info("startup login interrupted")
        return True
    except Exception as exc:
        logger.error(f"startup login failed: {exc}", exc)
        bus = cast(_LoginEventBus, communicate)
        bus.notification.emit(str(exc), helper.name, True, True, None, None, None)
        frame = getattr(executor, "_frame", None)
        if frame is None:
            frame = getattr(executor, "_last_frame", None)
        if frame is not None:
            bus.screenshot.emit(frame, error_screenshot_name(helper, exc), True, None)
        return False


def _require_upstream_contract(TaskExecutor, StartController) -> None:
    executor_required = ("_prepare_task_for_run", "start", "next_task", "execute", "can_capture", "_wait_for_activity")
    missing_executor = [name for name in executor_required if not hasattr(TaskExecutor, name)]
    if missing_executor:
        raise RuntimeError(f"task_login_patch missing TaskExecutor attrs: {missing_executor}")
    controller_required = ("_do_start", "start_device")
    missing_controller = [name for name in controller_required if not hasattr(StartController, name)]
    if missing_controller:
        raise RuntimeError(f"task_login_patch missing StartController attrs: {missing_controller}")


class _PatchableTaskExecutor(Protocol):
    _prepare_task_for_run: Callable[..., object]
    start: Callable[..., object]
    next_task: Callable[..., tuple]


class _PatchableStartController(Protocol):
    _do_start: Callable[..., object]
    start_device: Callable[..., object]


def install_task_login_patch():
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    from ok.core.start_controller import StartController
    from ok.task.TaskExecutor import TaskExecutor

    _require_upstream_contract(TaskExecutor, StartController)

    original_prepare_task_for_run = TaskExecutor._prepare_task_for_run
    original_executor_start = TaskExecutor.start
    original_next_task = TaskExecutor.next_task
    original_do_start = StartController._do_start
    original_start_device = StartController.start_device

    @wraps(original_prepare_task_for_run)
    def prepare_task_for_run(self, is_trigger_task):
        original_prepare_task_for_run(self, is_trigger_task)
        if is_trigger_task:
            return
        self._startup_login_pending = False
        self._startup_login_launched = False
        task = getattr(self, "current_task", None)
        if not isinstance(task, BaseGameTask):
            return
        task._logged_in = False
        if not task.should_ensure_main_on_start():
            return
        logger.info(f"ensure main before running onetime task: {task.name}")
        prevent_sleeping(True)
        try:
            task.ensure_main(time_out=task.start_ensure_main_timeout)
        finally:
            prevent_sleeping(False)

    @wraps(original_start_device)
    def start_device(self, initial_refresh_done=False):
        dm = getattr(og, "device_manager", None)
        device = dm.get_preferred_device() if dm is not None else None
        if device_uses_child_session(dm, device):
            launched_by_script = False

            def mark_launched():
                nonlocal launched_by_script
                launched_by_script = True

            with track_child_session_launch(dm, mark_launched):
                ok = original_start_device(self, initial_refresh_done=initial_refresh_done)
        else:
            launched_by_script = bool(device and not device.get("connected"))
            ok = original_start_device(self, initial_refresh_done=initial_refresh_done)
        if ok and getattr(_start_state, "in_do_start", False):
            _start_state.launched = launched_by_script
        return ok

    @wraps(original_do_start)
    def do_start(self, task=None, exit_after=False):
        prev_in = getattr(_start_state, "in_do_start", False)
        prev_armed = getattr(_start_state, "armed", False)
        prev_launched = getattr(_start_state, "launched", False)
        _start_state.in_do_start = True
        _start_state.armed = True
        _start_state.launched = False
        try:
            return original_do_start(self, task=task, exit_after=exit_after)
        finally:
            _start_state.in_do_start = prev_in
            _start_state.armed = prev_armed
            _start_state.launched = prev_launched

    @wraps(original_executor_start)
    def executor_start(self):
        if getattr(_start_state, "armed", False):
            _start_state.armed = False
            launched = bool(getattr(_start_state, "launched", False))
            if _has_active_onetime_task(self):
                self._startup_login_pending = False
                self._startup_login_launched = False
            else:
                self._startup_login_pending = True
                self._startup_login_launched = launched
        return original_executor_start(self)

    @wraps(original_next_task)
    def next_task(self):
        if _has_active_onetime_task(self):
            self._startup_login_pending = False
            self._startup_login_launched = False
            return original_next_task(self)
        if getattr(self, "_startup_login_pending", False):
            launched = bool(getattr(self, "_startup_login_launched", False))
            if launched or self.can_capture():
                self._startup_login_pending = False
                self._startup_login_launched = False
                if _run_startup_login(self, launched=launched):
                    wake = getattr(self, "_wake_executor", None)
                    if callable(wake):
                        wake()
                    return None, False, False
        return original_next_task(self)

    target_executor = cast(_PatchableTaskExecutor, TaskExecutor)
    target_executor._prepare_task_for_run = prepare_task_for_run
    target_executor.start = executor_start
    target_executor.next_task = next_task

    target_controller = cast(_PatchableStartController, StartController)
    target_controller._do_start = do_start
    target_controller.start_device = start_device

    _PATCH_INSTALLED = True
    logger.info("task_login_patch installed")
