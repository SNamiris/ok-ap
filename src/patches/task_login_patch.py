"""ok-script 3.0.27 任务启动与登录处理。

一次性任务启动前，TaskExecutor 按 should_ensure_main_on_start() 决定是否先回主界面。
队列宿主和日常预设跳过这一步，由各成员在执行时确认所需页面。
只启动游戏或触发任务时，首次调度前处理登录、加载和小月卡，已在游戏内则不干预。

普通本机窗口关闭时，取消未完成的一次性任务并保留触发任务的开关。
只有显式开始或运行任务才允许离开待机，设备就绪后再恢复调度。

升级 ok-script 前复核 StartController 与 TaskExecutor 契约。
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from functools import wraps
from typing import Protocol, cast

import win32gui
from ok import FinishedException, Logger, TaskDisabledException, TriggerTask, og
from ok.child_session import win_api
from ok.core.events import EventSignal, communicate
from ok.task.exceptions import ExecutorBusyException
from ok.task.TaskExecutor import error_screenshot_name
from ok.util.process import prevent_sleeping

from src.account.settings import uses_account_settings
from src.core import game_window
from src.core.base_game_task import BaseGameTask
from src.core.game_window import discard_frames
from src.interaction.child_session import device_uses_child_session, track_child_session_launch
from src.interaction.child_session_agent import has_running_game_process
from src.patches.native_background import native_background_paused

logger = Logger.get_logger(__name__)

_PATCH_INSTALLED = False
_start_state = threading.local()
_launch_lock = threading.RLock()
_PRESET_TASKS = frozenset(
    {
        "RunRouteTask",
        "RunPatrolTask",
        "DailyTask",
        "HomeDailyTask",
        "HomeInventoryTask",
        "CommissionDailyTask",
        "ClaimDailyTask",
        "HomeHatchTask",
        "LegacyIncubateShortcut",
        "SeedShopTask",
        "HomeOrderTask",
    }
)


class _LoginEventBus(Protocol):
    notification: EventSignal
    starting_emulator: EventSignal
    task: EventSignal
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
        deadline = self.active_time() + time_out
        for _ in self.loop(time_out, yield_frame=False, raise_if_time_out=False):
            self._check_interrupted()
            if self.executor.can_capture():
                remaining = max(0.05, deadline - self.active_time())
                frame = self.executor.next_frame(time_out=min(0.1, remaining))
                self._check_interrupted()
                if frame is not None:
                    return frame
            remaining = deadline - self.active_time()
            if remaining > 0:
                self.executor._wait_for_activity(min(0.1, remaining))
        return None

    def sleep(self, timeout):
        if timeout <= 0:
            return True
        deadline = self.active_time() + timeout
        for _ in self.loop(timeout, yield_frame=False, raise_if_time_out=False):
            self._check_interrupted()
            remaining = deadline - self.active_time()
            if remaining > 0:
                self.executor._wait_for_activity(min(remaining, 0.1))
        return True


def _is_mcp_job(executor) -> bool:
    if executor is None:
        return False
    job = getattr(executor, "current_job", None)
    if job is None:
        return False
    owner = getattr(job, "owner", None)
    if isinstance(owner, str) and owner.startswith("mcp:"):
        return True
    name = getattr(job, "name", None)
    return isinstance(name, str) and name.startswith("mcp:")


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


def _owns_game(task) -> bool:
    return getattr(task, "owns_game", False) is True or type(task).__name__ in _PRESET_TASKS


def _has_request(task) -> bool:
    if type(task).__name__ not in ("SuperQueueTask", "HomeProductionTask", "HomeInventoryTask") or (
        task.enabled and task.paused
    ):
        return True
    return any(
        getattr(task, key, None) is not None
        for key in ("pending_plan", "pending_batch", "single_route_key", "requested_store")
    )


def _blocked_by_shiny(task) -> bool:
    from src.account.session import active_account
    from src.super_queue.shiny import shiny_guard

    return shiny_guard.stopped(active_account(task))


def _running_or_pending(task, controller):
    return (
        task.enabled
        or task.running
        or task.paused
        or (controller is not None and controller.is_task_pending(task) is True)
    )


def _refuse_input_job(executor):
    controller = getattr(getattr(og, "app", None), "start_controller", None)
    for task in executor.onetime_tasks:
        if _running_or_pending(task, controller):
            raise ExecutorBusyException(task.name)
    if _blocked_by_shiny(None):
        raise ExecutorBusyException("shiny")


def _conflicts(task, controller=None):
    executor = getattr(og, "executor", None)
    if executor is None:
        return False
    if getattr(executor, "exclusive_owner", None) is not None:
        return True
    owns = _owns_game(task)
    if owns and (getattr(executor, "current_job", None) or getattr(executor, "_job_queue", None)):
        return True
    for other in executor.onetime_tasks:
        if other is task or not (owns or _owns_game(other)) or not _running_or_pending(other, controller):
            continue
        # A resumed preset still owns the host and its temporarily enabled member.
        host = getattr(getattr(other, "queue_context", None), "host", None) or other
        owner = getattr(host, "preset_owner", None) or host
        if owner is not task and owner is not getattr(executor, "_native_interrupted_task", None):
            return True
    return False


def _native_interrupted(executor) -> bool:
    task = executor.current_task
    if task is not None and task is getattr(executor, "_native_interrupted_task", None):
        return True
    return bool(getattr(executor, "_startup_login_active", False) and native_background_paused(executor))


def _wait_for_previous_task(controller, executor) -> bool:
    """旧执行栈退出时仍会 disable 同一个任务对象，等它收尾后才能重新入队。"""
    if not _native_interrupted(executor):
        return True
    deadline = time.monotonic() + controller.start_timeout
    signal = cast(_LoginEventBus, communicate).starting_emulator
    signal.emit(False, None, controller.start_timeout)
    while _native_interrupted(executor):
        if controller.exit_event.is_set() or controller._cancelled():
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.warning("previous task did not finish before the next launch")
            signal.emit(True, controller.tr("Start game timeout!"), 0)
            return False
        controller._cancel_requested.wait(min(0.05, remaining))
    return not controller._cancelled() and not controller.exit_event.is_set()


def suspend_native_tasks(executor) -> None:
    """游戏退出时终止本轮任务。由本机设备管理器进入待机后调用。"""
    if executor is None:
        return
    controller = getattr(executor, "_native_start_controller", None)
    if controller is not None:
        controller.cancel_start()
    # 暂停只会让取帧和 sleep 等待，必须另外中断当前执行栈，避免重连后继续旧操作。
    executor._native_interrupted_task = executor.current_task
    # The next connected device must earn its own account binding.
    executor._verified_session = None
    executor.pause()
    executor._startup_login_pending = False
    executor._startup_login_launched = False
    executor.trigger_task_index = -1
    discard_frames(executor)
    with executor.lock:
        tasks = list(executor.onetime_tasks)
        jobs = list(executor._job_queue)
    # disable / cancel_job 会重新获取队列锁或触发回调。
    for task in tasks:
        if task.enabled:
            task.exit_after_task = False
            task.disable()
            if task.paused:
                task.unpause()
    if (job := executor.current_job) is not None:
        jobs.append(job)
    for job in jobs:
        executor.cancel_job(job)
    executor._wake_executor()


def _trigger_needs_reconnect() -> bool:
    """触发任务等待首帧时也占用 current_task，不能据此认定游戏仍可用。"""
    dm = og.device_manager
    if dm is None or not isinstance(getattr(og.executor, "current_task", None), TriggerTask):
        return False
    device = dm.get_preferred_device()
    if device and device.get("device") == "browser":
        # The browser stays connected in the lobby. Verify the stream before enabling a queued task.
        return True
    if not device or device.get("device") != "windows" or device_uses_child_session(dm, device):
        return False
    hwnd = getattr(dm.hwnd_window, "hwnd", 0)
    method = dm.capture_method
    return not (
        device.get("connected")
        and hwnd
        and hwnd == device.get("real_hwnd", hwnd)
        and win32gui.IsWindow(hwnd)
        and getattr(dm.hwnd_window, "pos_valid", True)
        and method is not None
        and method.connected()
    )


def _needs_native_reconnect(controller, device, *, initial_refresh_done: bool, in_do_start: bool) -> bool:
    """只在连接异常时独立核对游戏是否仍在运行，避免把无法截图当成游戏退出。"""
    window = getattr(og.device_manager, "hwnd_window", None)
    hwnd = device.get("real_hwnd")
    if device.get("connected") and hwnd and getattr(window, "pos_valid", True):
        return False

    # 框架枚举会过滤最小化后宽高为零的客户区。按游戏进程名和窗口类重新查一次，
    # 仅用旧句柄指定查找优先级，不对未经核实的旧窗口执行还原或移动。
    settings = controller.config["windows"]
    preferred = hwnd or getattr(window, "_game_hwnd", None)
    current = game_window.find_game_hwnd(settings, timeout=0, preferred_hwnd=preferred)
    if current:
        task = getattr(controller, "_active_task", None)
        if in_do_start and getattr(task, "restore_window_on_start", True) and not controller._cancelled():
            try:
                game_window.prepare_task_window(current)
            except (OSError, win32gui.error) as exc:
                logger.warning(f"failed to prepare existing game window {current}: {exc}")
        return True
    if initial_refresh_done and hwnd and win32gui.IsWindow(hwnd):
        return True
    # 游戏仍在初始化、切换显示模式或暂时没有可见窗口。其他会话的游戏不影响本机。
    return has_running_game_process(settings["exe"], win_api.current_session_id())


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
    executor_required = (
        "_prepare_task_for_run",
        "start",
        "pause",
        "check_enabled",
        "next_frame",
        "next_task",
        "execute",
        "can_capture",
        "cancel_job",
        "_wait_for_activity",
        "_wake_executor",
        "acquire_exclusive",
        "submit",
    )
    missing_executor = [name for name in executor_required if not hasattr(TaskExecutor, name)]
    if missing_executor:
        raise RuntimeError(f"task_login_patch missing TaskExecutor attrs: {missing_executor}")
    controller_required = (
        "_do_start",
        "start_device",
        "cancel_start",
        "_cancelled",
        "is_task_pending",
        "_wait_until_device_ready",
        "resize_to_requested_size",
        "start",
        "_resolve_task",
        "_mark_task_enabled",
        "_add_pending",
        "_discard_pending",
    )
    missing_controller = [name for name in controller_required if not hasattr(StartController, name)]
    if missing_controller:
        raise RuntimeError(f"task_login_patch missing StartController attrs: {missing_controller}")


class _PatchableTaskExecutor(Protocol):
    acquire_exclusive: Callable[..., object]
    submit: Callable[..., object]
    _prepare_task_for_run: Callable[..., object]
    check_enabled: Callable[..., object]
    next_frame: Callable[..., object]
    start: Callable[..., object]
    next_task: Callable[..., tuple]


class _PatchableStartController(Protocol):
    start: Callable[..., object]
    _mark_task_enabled: Callable[..., object]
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
    original_check_enabled = TaskExecutor.check_enabled
    original_next_frame = TaskExecutor.next_frame
    original_executor_start = TaskExecutor.start
    original_next_task = TaskExecutor.next_task
    original_acquire = TaskExecutor.acquire_exclusive
    original_submit = TaskExecutor.submit
    original_start = StartController.start
    original_enable = StartController._mark_task_enabled
    original_do_start = StartController._do_start
    original_start_device = StartController.start_device

    @wraps(original_acquire)
    def acquire_exclusive(self, owner):
        # The stock acquisition disables one-time tasks. Never let an incoming
        # MCP job silently cancel a running queue or steal a pending launch.
        with _launch_lock:
            if isinstance(owner, str) and owner.startswith("mcp:"):
                _refuse_input_job(self)
            return original_acquire(self, owner)

    @wraps(original_submit)
    def submit(self, fn, name=None, owner=None, capture=None, interaction=None, ignore_pause=True):
        if name not in ("Route editor", "Patrol editor"):
            return original_submit(self, fn, name, owner, capture, interaction, ignore_pause)
        with _launch_lock:
            _refuse_input_job(self)
            return original_submit(self, fn, name, owner, capture, interaction, ignore_pause)

    @wraps(original_check_enabled)
    def check_enabled(self, check_pause=True):
        if _native_interrupted(self):
            raise TaskDisabledException()
        return original_check_enabled(self, check_pause=check_pause)

    @wraps(original_next_frame)
    def next_frame(self, time_out=6):
        frame = original_next_frame(self, time_out=time_out)
        # get_frame() 可能在退出清理之后才返回并回写执行器缓存。
        if _native_interrupted(self):
            discard_frames(self)
            raise TaskDisabledException()
        return frame

    @wraps(original_prepare_task_for_run)
    def prepare_task_for_run(self, is_trigger_task):
        self._native_interrupted_task = None
        if native_background_paused(self):
            raise TaskDisabledException()
        task = getattr(self, "current_task", None)
        # Framework preparation may call interaction.on_run() and take focus.
        if not is_trigger_task and isinstance(task, BaseGameTask) and _blocked_by_shiny(task):
            raise TaskDisabledException()
        original_prepare_task_for_run(self, is_trigger_task)
        if is_trigger_task:
            return
        self._startup_login_pending = False
        self._startup_login_launched = False
        if not isinstance(task, BaseGameTask):
            return
        task._logged_in = False
        # The queue checks the starting page after binding this account. An
        # earlier check would use the local shop list or leave a selected event stage.
        if uses_account_settings(task) or not task.should_ensure_main_on_start():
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
        executor = getattr(og, "executor", None)
        in_do_start = getattr(_start_state, "in_do_start", False)
        if in_do_start and self._cancelled():
            return False
        waking = False
        if not in_do_start and _is_mcp_job(executor):
            begin = getattr(dm, "begin_native_start", None)
            waking = callable(begin) and begin() is True
        if not waking and (
            getattr(dm, "native_standby", False) is True
            or (getattr(dm, "native_background_paused", False) is True and not in_do_start)
        ):
            return False
        ok = False
        try:
            if waking and dm is not None:
                # MCP 在 _prepare_device() 中唤醒前做的首轮刷新仍是待机占位结果，必须唤醒后重刷。
                dm.do_refresh(True)
                initial_refresh_done = True
            device = dm.get_preferred_device() if dm is not None else None
            if device_uses_child_session(dm, device):
                launched_by_script = False

                def mark_launched():
                    nonlocal launched_by_script
                    launched_by_script = True

                with track_child_session_launch(dm, mark_launched):
                    ok = original_start_device(self, initial_refresh_done=initial_refresh_done)
            elif (
                device
                and device.get("device") == "windows"
                and _needs_native_reconnect(
                    self, device, initial_refresh_done=initial_refresh_done, in_do_start=in_do_start
                )
            ):
                logger.info("game already running, retrying capture without launching another game")
                launched_by_script = False
                ok = self._wait_until_device_ready()
                if ok:
                    self.resize_to_requested_size()
                    cast(_LoginEventBus, communicate).starting_emulator.emit(True, None, 0)
            else:
                if in_do_start and self._cancelled():
                    return False
                launched_by_script = bool(device and not device.get("connected"))
                ok = original_start_device(self, initial_refresh_done=initial_refresh_done)
                if device and device.get("device") == "browser" and getattr(self, "_last_start_entered_cloud", False):
                    # An open browser can have returned to the lobby since the last verified session.
                    launched_by_script = True
            if waking:
                job = getattr(executor, "current_job", None)
                ok = bool(ok) and not self.exit_event.is_set() and not bool(getattr(job, "cancel_requested", False))
            if ok and in_do_start:
                _start_state.launched = launched_by_script
            if ok and launched_by_script and executor is not None:
                executor._verified_session = None
        finally:
            if waking and dm is not None:
                dm.finish_native_start(bool(ok))
        if waking and ok and getattr(dm, "native_standby", False) is True:
            return False
        return ok

    def start_pending_task(self, task, exit_after, *, waking):
        if task is None or isinstance(task, int) or (not waking and (task.enabled or not _trigger_needs_reconnect())):
            return original_do_start(self, task=task, exit_after=exit_after)
        # do_start 已登记待启动任务。不给 _do_start 传单个任务即可跳过直接入队分支，
        # 由框架在设备就绪后统一启用仍未取消的任务，不修改执行线程的 current_task。
        if not self.is_task_pending(task):
            return False
        previous_exit = task.exit_after_task
        if exit_after:
            task.exit_after_task = True
        try:
            return original_do_start(self)
        finally:
            if exit_after and not task.enabled:
                task.exit_after_task = previous_exit

    def reject(task, message):
        bus = cast(_LoginEventBus, communicate)
        bus.task.emit(task)
        # This is a refused request, not the running task failing.
        bus.notification.emit(task.tr(message), task.name, False, False, None, None, None)
        return False

    def refusal(task, controller=None):
        if _blocked_by_shiny(task):
            return "请先解除闪光保护。"
        if not _has_request(task):
            return "请从超级队列或家园终端启动。"
        if _conflicts(task, controller):
            return "请先停止正在运行的任务。"
        return None

    @wraps(original_start)
    def start(self, task=None, exit_after=False):
        resolved = self._resolve_task(task)
        if resolved is None or isinstance(resolved, int):
            return original_start(self, task, exit_after)

        # The framework tracks pending tasks by object identity. An old handler
        # callback must not consume a later request for that same task.
        ticket = object()
        request_id = getattr(resolved, "queue_request_id", None)

        def launch():
            try:
                with _launch_lock:
                    if resolved._launch_ticket is not ticket:
                        return False
                    if not self.is_task_pending(resolved) or getattr(resolved, "queue_request_id", None) != request_id:
                        self._discard_pending(resolved)
                        self.starting = any(self.is_task_pending(t) for t in getattr(og.executor, "onetime_tasks", ()))
                        return False
                return self.do_start(resolved, exit_after, from_queue=True)
            finally:
                # A remote launch has no tab polling for a failed or cancelled login.
                with _launch_lock:
                    if (
                        resolved._launch_ticket is ticket
                        and not resolved.enabled
                        and not self.is_task_pending(resolved)
                        and request_id
                        and type(resolved).__name__ == "SuperQueueTask"
                    ):
                        from src.super_queue.control import cancel_start

                        cancel_start(resolved, request_id)

        with _launch_lock:
            if self.exit_event.is_set():
                return False
            if (
                self.is_task_pending(resolved)
                or getattr(self, "_active_task", None) is resolved
                or (resolved.enabled and not resolved.paused)
            ):
                return reject(resolved, "请先停止正在运行的任务。")
            if reason := refusal(resolved, self):
                return reject(resolved, reason)
            self.starting = True
            resolved._launch_ticket = ticket
            self._add_pending(resolved)
            try:
                if not self.handler.post(launch):
                    self.starting = False
                    self._discard_pending(resolved)
                    return False
            except Exception:
                self.starting = False
                self._discard_pending(resolved)
                raise
            return True

    @wraps(original_enable)
    def enable(task):
        # Check once more after the pending list was drained (including
        # enable_after_start tasks and races between callers).
        with _launch_lock:
            if reason := refusal(task):
                if getattr(_start_state, "in_do_start", False):
                    _start_state.rejected = task
                return reject(task, reason)
            return original_enable(task)

    @wraps(original_do_start)
    def do_start(self, task=None, exit_after=False):
        dm = og.device_manager
        executor = og.executor
        if executor is None or dm is None:
            return False
        if task is not None and not isinstance(task, int):
            if reason := refusal(task, self):
                cast(_LoginEventBus, communicate).starting_emulator.emit(True, self.tr(reason), 0)
                return False
        elif _blocked_by_shiny(None):
            cast(_LoginEventBus, communicate).starting_emulator.emit(True, self.tr("请先解除闪光保护。"), 0)
            return False
        # 退出后的首个请求可能早于窗口监测线程，应先让设备清理旧窗口，
        # 再登记本轮控制器，避免把本次主动启动当作上轮未完成的启动取消。
        begin = getattr(dm, "begin_native_start", None)
        waking = callable(begin) and begin() is True
        if not waking and getattr(dm, "native_background_paused", False) is True:
            return False
        prev_in = getattr(_start_state, "in_do_start", False)
        prev_armed = getattr(_start_state, "armed", False)
        prev_launched = getattr(_start_state, "launched", False)
        prev_rejected = getattr(_start_state, "rejected", None)
        _start_state.rejected = None
        _start_state.in_do_start = True
        _start_state.armed = True
        _start_state.launched = False
        executor._native_start_controller = self
        try:
            success = False
            try:
                if waking and not _wait_for_previous_task(self, executor):
                    return False
                success = start_pending_task(self, task, exit_after, waking=waking)
                if task is not None and _start_state.rejected is task:
                    success = False
                if waking:
                    success = success and not self.exit_event.is_set() and not self._cancel_requested.is_set()
            finally:
                if waking:
                    dm.finish_native_start(success)
            if waking and success:
                if dm.native_standby is True:
                    return False
                executor.start()
            return success
        finally:
            executor._native_start_controller = None
            _start_state.in_do_start = prev_in
            _start_state.armed = prev_armed
            _start_state.launched = prev_launched
            _start_state.rejected = prev_rejected

    @wraps(original_executor_start)
    def executor_start(self):
        # 框架在设备就绪前就可能通过取消任务的 unpause() 调到这里。
        # 显式唤醒也等 finish_native_start 成功才真正恢复执行器。
        if native_background_paused(self):
            return
        if getattr(_start_state, "rejected", None) is not None and not _has_active_onetime_task(self):
            return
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
        if native_background_paused(self):
            self.pause()
            return None, False, False
        if _has_active_onetime_task(self):
            self._startup_login_pending = False
            self._startup_login_launched = False
            return original_next_task(self)
        if getattr(self, "_startup_login_pending", False):
            launched = bool(getattr(self, "_startup_login_launched", False))
            if launched or self.can_capture():
                self._startup_login_pending = False
                self._startup_login_launched = False
                self._startup_login_active = True
                try:
                    interrupted = _run_startup_login(self, launched=launched)
                finally:
                    self._startup_login_active = False
                if interrupted:
                    wake = getattr(self, "_wake_executor", None)
                    if callable(wake):
                        wake()
                    return None, False, False
        return original_next_task(self)

    target_executor = cast(_PatchableTaskExecutor, TaskExecutor)
    target_executor.acquire_exclusive = acquire_exclusive
    target_executor.submit = submit
    target_executor._prepare_task_for_run = prepare_task_for_run
    target_executor.check_enabled = check_enabled
    target_executor.next_frame = next_frame
    target_executor.start = executor_start
    target_executor.next_task = next_task

    target_controller = cast(_PatchableStartController, StartController)
    target_controller.start = start
    target_controller._mark_task_enabled = staticmethod(enable)
    target_controller._do_start = do_start
    target_controller.start_device = start_device

    _PATCH_INSTALLED = True
    logger.info("task_login_patch installed")
