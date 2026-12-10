"""Install the cloud backend in this launcher process."""

import importlib
import time
from contextlib import contextmanager
from pathlib import Path

import win32gui
from ok import og
from ok.util.window import get_window_bounds

from src.interaction.cloud_game import CloudCapture, CloudInteraction


def _bind_task_input(session):
    from ok.task.task import BaseTask

    from src.core.base_game_task import BaseGameTask
    from src.interaction import mouse

    # Several Edge windows can match the same class and executable.
    BaseGameTask.get_game_hwnd = lambda self: session.hwnd if session.connected() else 0

    def controls(hwnd):
        backend = getattr(og.device_manager, "interaction", None)
        if (
            not hwnd
            or hwnd != session.hwnd
            or not isinstance(backend, CloudInteraction)
            or backend.capture is None
            or backend.capture.session is not session
        ):
            raise ConnectionError("任务的目标窗口与云游戏窗口不一致")
        return backend

    def mouse_delta(hwnd, dx=1, dy=1, activate=True, only_activate=False, delay=0.005, steps=5):
        if not hwnd or hwnd != session.hwnd:
            return False
        backend = controls(hwnd)
        return backend.capture.connected() if only_activate else backend.delta(dx, dy, steps, delay)

    def at_position(hwnd, func, x, y, sleep_time=0.5, *args, **kwargs):
        backend = controls(hwnd)
        if func.__module__ == "pyautogui" and func.__name__ == "click":
            return backend.click(x, y)
        if (
            getattr(func, "__func__", None) in (BaseTask.scroll, BaseTask.scroll_relative)
            and func.__self__.executor.interaction is backend
        ):
            return func(*args, **kwargs)
        raise ValueError(f"云游戏不支持此鼠标操作 {func.__name__}")

    mouse.window_input_handlers = {
        "active_and_send_mouse_delta": mouse_delta,
        "click_down": lambda hwnd, x, y, key="left": controls(hwnd).mouse_down(x, y, key=key),
        "click_up": lambda hwnd, key="left": controls(hwnd).mouse_up(key=key),
        "smooth_drag": lambda hwnd, start, end, duration=0.12: controls(hwnd).drag_to(start, end, duration),
        "run_at_window_pos": at_position,
    }


def configure(session):
    from ok import App
    from PySide6.QtCore import Qt

    from src.config import config
    from src.core import game_window

    manager = importlib.import_module("ok.device.DeviceManager")
    window_tracker = importlib.import_module("ok.device.capture_methods.hwnd_window")
    host_title = win32gui.GetWindowText(session.hwnd) or "ok-ap · 官方云游戏"
    host_class = win32gui.GetClassName(session.hwnd)
    if not host_class:
        raise ConnectionError("无法确定云游戏窗口类型")
    host_path = str(session.executable)
    _bind_task_input(session)

    def find_host(title, exe_names, frame_width, frame_height, *args, **kwargs):
        # Bind the virtual Windows device to the browser window owned by this launcher.
        hwnd = session.hwnd
        if title != host_title or not session.connected() or not win32gui.IsWindow(hwnd):
            return None, 0, None, 0, 0, 0, 0, []
        x, y, _, _, _, _, dpi = get_window_bounds(hwnd)
        record = (hwnd, host_path, 1920, 1080, x, y, host_title, host_class, dpi)
        return host_title, hwnd, host_path, 0, 0, 1920, 1080, [record]

    # Both ok-script modules import the concrete function directly. Rebind their process-local aliases.
    manager.find_hwnd = window_tracker.find_hwnd = find_host
    # The framework's Windows-device stop normally kills processes by executable path.
    manager.DeviceManager.stop_hwnd = lambda self: session.close()

    def show_on_taskbar(self):
        self._create_main_window()
        window = self.main_window
        window.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        # The first showEvent queues bring_to_front even when shown minimized.
        # Only suppress the callback captured by that event.
        window.bring_to_front = lambda: None
        try:
            window.showMinimized()
        finally:
            del window.bring_to_front

    App.do_show_main = show_on_taskbar
    window_tracker.HwndWindow.bring_to_front = lambda self: self.is_foreground()

    @contextmanager
    def private_capture(device, method):
        def connected():
            return isinstance(method, CloudCapture) and device.capture_method is method and method.connected()

        if not connected():
            raise game_window.ManualCaptureError("请先连接云游戏窗口。")
        yield method
        if not connected():
            raise game_window.ManualCaptureError("截图时云游戏连接已断开。")

    game_window.foreground_capture_window = private_capture

    def update_capture(config, capture_method, hwnd, exit_event=None, selected_method=None):
        if not isinstance(capture_method, CloudCapture):
            return CloudCapture(hwnd, exit_event, session)
        capture_method.hwnd_window = hwnd
        return capture_method

    # DeviceManager also imports the concrete capture factory directly.
    manager.update_capture_method = update_capture

    from src.gui.route_tab import RouteTab

    # The editor normally activates the control panel after a route operation.
    RouteTab._return_to_editor = lambda self: None  # ty: ignore[missing-attribute]

    config.pop("child_session", None)
    config.update(
        {
            "windows": {
                "title": host_title,
                "hwnd_class": host_class,
                "exe": [Path(host_path).name],
                "capture_method": [CloudCapture.name],
                "interaction": [CloudInteraction],
                # Starting msedge.exe by path would open the user's ordinary Edge profile.
                "calculate_pc_exe_path": lambda path: None,
                "require_bg": True,
                "check_hdr": False,
            },
            "gui_title": "ok-ap · 云游戏",
            "config_folder": "configs/cloud",
            "onetime_tasks": [
                ["cloud.route", name] if name == "RunRouteTask" else [module, name]
                for module, name in config["onetime_tasks"]
            ],
            # This optional task intercepts physical Shift globally and emits system keystrokes.
            "trigger_tasks": [item for item in config["trigger_tasks"] if item[1] != "AutoSprintTask"],
        }
    )


def check(session, timeout, enter):
    import threading
    from types import SimpleNamespace

    capture = CloudCapture(SimpleNamespace(hwnd=session.hwnd), threading.Event(), session)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        frame = capture.get_frame()
        if frame is not None and frame.std() > 2:
            print(f"云游戏取帧成功 {frame.shape[1]}×{frame.shape[0]} BGR")
            return
        if enter and session.call("resume"):
            enter = False
        time.sleep(0.4)
    raise TimeoutError("未取得云游戏画面。请在云窗口完成登录、开始游戏或排队。")
