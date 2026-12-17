"""ok-script 3.0.23 本机窗口生命周期。升级时复核 DeviceManager 的两处 HwndWindow 构造。"""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import contextmanager
from typing import Protocol, cast

import win32gui
from ok import Logger
from ok.core.events import communicate
from ok.core.notifications import alert_info
from ok.device import DeviceManager as device_module
from ok.device.capture_methods.hwnd_window import HwndWindow
from ok.device.DeviceManager import CHILD_SESSION, DeviceManager

logger = Logger.get_logger(__name__)


class _WindowFactory(Protocol):
    HwndWindow: Callable[..., object]


class _NativeWindow(HwndWindow):
    """复用框架已有的窗口监测线程。仅在上一次真实窗口已销毁时报告退出。"""

    _game_hwnd = 0

    def game_exited(self) -> bool:
        return bool(self._game_hwnd and not win32gui.IsWindow(self._game_hwnd))

    def do_update_window_size(self):
        if self.stop_event.is_set():
            return
        # 先验原主窗，防止框架在下一次枚举时直接接管手动重开的游戏。刷新会短暂清零
        # hwnd，切换账号时捕获目标还可能是工具窗，均不能改变主窗的生命周期。
        if self.game_exited():
            self.hwnd = self.top_hwnd = 0
            self.exists = self.visible = False
            if getattr(self, "thread", None) is threading.current_thread() and self.device_manager is not None:
                self.device_manager.native_window_closed(self)
            return
        if self.hwnd and self.hwnd != self._game_hwnd and not win32gui.IsWindow(self.hwnd):
            self.hwnd = 0
        super().do_update_window_size()
        if not self._game_hwnd and self.hwnd:
            self._game_hwnd = self.hwnd

    def stop(self):
        super().stop()
        if getattr(self.mute_option, "validator", None) == self.validate_mute_config:
            self.mute_option.validator = None


def _create_window(*args, **kwargs):
    manager = kwargs.get("device_manager")
    if not isinstance(manager, NativeDeviceManager):
        return HwndWindow(*args, **kwargs)
    # 原框架在 DeviceManager.__init__ 就启动了窗口线程，且构造函数会同步查一次窗口。
    # 本机显式启动前和使用远端捕获时都不需要创建这个对象。
    if manager._native_state == "standby":
        return None
    return _NativeWindow(*args, **kwargs)


class NativeDeviceManager(DeviceManager):
    exit_event: threading.Event
    _update_restart_window: _NativeWindow | None = None

    def __init__(self, config, exit_event, global_config):
        self._switch = threading.RLock()
        self._native_state = "standby"
        self._closed = False
        if device_module.HwndWindow is HwndWindow:
            cast(_WindowFactory, device_module).HwndWindow = _create_window
        super().__init__(config, exit_event, global_config)
        # ensure_capture 会原地替换 hwnd_class 等配置。下一次启动仍应优先定位游戏主窗。
        self._game_config = self.windows_capture_config
        if self._game_config is not None:
            self.windows_capture_config = self._game_config.copy()

    @property
    def _native_selected(self) -> bool:
        return (
            self.windows_capture_config is not None
            and self.config.get("preferred") != "browser"
            and not (self.child_session_config and self._active_capture() == CHILD_SESSION)
        )

    @property
    def native_standby(self) -> bool:
        return self._native_state == "standby" and self._native_selected

    @property
    def native_background_paused(self) -> bool:
        return self._native_state != "active" and self._native_selected

    def begin_native_start(self) -> bool:
        with self._switch:
            # 点击启动可能比窗口线程更快。此时上一轮任务已失去目标，先清理它再处理新请求。
            window = self.hwnd_window
            if self._native_state == "active" and isinstance(window, _NativeWindow) and window.game_exited():
                self.native_window_closed(window)
            if self._closed or self.exit_event.is_set() or not self.native_standby:
                return False
            self._native_state = "starting"
            return True

    def finish_native_start(self, success: bool) -> None:
        with self._switch:
            if self._closed or self._native_state != "starting":
                return
            if success and self._native_selected:
                self._native_state = "active"
                self._sync_background()
            else:
                self._enter_standby()

    def _sync_background(self) -> None:
        self._background_paused = self.native_background_paused
        if self.executor is not None:
            from src.patches.native_background import sync_native_background

            sync_native_background(self.executor)

    @contextmanager
    def confirm_update_restart(self, method, click: Callable[[], object]):
        """只为成功确认更新的旧窗口保留启动请求。窗口线程遇到锁会在下一轮复查。"""
        with self._switch:
            window = self.hwnd_window
            if (
                not isinstance(window, _NativeWindow)
                or method is not self.capture_method
                or method.hwnd_window is not window
                or window.game_exited()
            ):
                raise RuntimeError("game window changed before update restart")
            self._update_restart_window = window if click() is not False else None
        try:
            yield self._update_restart_window
        finally:
            with self._switch:
                self._update_restart_window = None

    def native_window_closed(self, window) -> None:
        # 切设备时会持锁调用 window.stop() 等待监测线程。刷新占用锁时留到下一轮确认。
        if not self._switch.acquire(blocking=False):
            return
        try:
            if not self._closed and self.hwnd_window is window and self._native_state != "standby":
                if window is self._update_restart_window:
                    logger.info("game closed for update, keeping pending startup tasks")
                    self._reset_native_window()
                    return
                logger.info("game window closed, suspending native tasks")
                quit_on_exit = window.mute_option.get("Exit App when Game Exits") and not getattr(
                    self.executor, "paused", True
                )
                self._enter_standby(stop_tasks=True)
                if quit_on_exit:
                    alert_info("Auto exit because game exited", True)
                    communicate.quit.emit()  # ty: ignore[missing-attribute]
                else:
                    communicate.notification.emit("Game Exited", None, True, True, None, None, None)  # ty: ignore[missing-attribute]
        finally:
            self._switch.release()

    def _enter_standby(self, *, stop_tasks=False) -> None:
        self._native_state = "standby"
        try:
            try:
                if stop_tasks and self.executor is not None:
                    from src.patches.task_login_patch import suspend_native_tasks

                    suspend_native_tasks(self.executor)
            finally:
                self._sync_background()
        finally:
            self._reset_native_window()
            self.update_pc_device()
            communicate.adb_devices.emit(True)  # ty: ignore[missing-attribute]

    def _reset_native_window(self):
        self._release_device()
        self.config["selected_hwnd"] = 0
        if self._game_config is not None:
            self.windows_capture_config = self._game_config.copy()

    def _release_device(self) -> None:
        interaction, window, capture = self.interaction, self.hwnd_window, self.capture_method
        self.interaction = self.hwnd_window = self.capture_method = None
        for resource, cleanup in ((interaction, "on_destroy"), (window, "stop"), (capture, "close")):
            if resource is None:
                continue
            try:
                getattr(resource, cleanup)()
            except Exception as exc:
                logger.warning(f"failed to release {type(resource).__name__}: {exc}")
        communicate.overlay_source_changed.emit()  # ty: ignore[missing-attribute]

    def update_pc_device(self):
        with self._switch:
            window = self.hwnd_window
            if isinstance(window, _NativeWindow) and window.game_exited():
                self.native_window_closed(window)
                return "pc"
            if self._native_state != "standby" or self.windows_capture_config is None:
                return super().update_pc_device()
            # 连接面板仍可选择本机、云游戏和子会话。只使用已保存的信息，不枚举窗口。
            exes = self.windows_capture_config.get("exe") or []
            nick = exes[0] if exes else "PC"
            device = {
                "device": "windows",
                "imei": "pc",
                "nick": nick,
                "hwnd": nick,
                "real_hwnd": 0,
                "width": 0,
                "height": 0,
                "connected": False,
                "capture": "windows",
                "exe": exes,
                "full_path": self.config.get("pc_full_path"),
            }
            self._report_child_session_window(device)
            self._replace_pc_devices({"pc": device})
            if self.config.get("preferred") != "browser":
                self.config["preferred"] = "pc"
            return "pc"

    def update_capture(self, config):
        if self.native_standby and "windows" in config:
            return
        return super().update_capture(config)

    def ensure_capture(self, config):
        if self.native_standby and "windows" in config:
            return
        return super().ensure_capture(config)
