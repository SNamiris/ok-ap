import time
from collections.abc import Mapping
from contextlib import contextmanager

import numpy as np
import psutil
import pywintypes
import win32gui
import win32process
from ok.device.capture import CAPTURE_BUSY_WAIT
from ok.task.exceptions import CaptureException

from src.interaction.child_session import child_session_window_id, is_child_session_window
from src.interaction.mouse import active_and_send_mouse_delta


class ManualCaptureError(RuntimeError):
    """本次截图未取得可用的前台游戏画面。"""


def _is_capture_window_foreground(window) -> bool:
    if window is None:
        return False
    if is_child_session_window(window):
        info_fn = getattr(window, "info", None)
        info = info_fn() if callable(info_fn) else {}
        iconic = isinstance(info, dict) and bool(info.get("iconic"))
        return bool(window.exists and window.is_foreground() and not iconic)
    try:
        hwnd = win32gui.GetForegroundWindow()
        return bool(hwnd and hwnd in (window.hwnd, window.top_hwnd) and not win32gui.IsIconic(hwnd))
    except pywintypes.error:
        return False


def _focus_capture_window(window, device) -> bool:
    if window is None:
        return False
    if is_child_session_window(window):
        window.do_update_window_size()
        if not window.exists:
            return False
        if _is_capture_window_foreground(window):
            return True
        if not window.bring_to_front():
            return False
        for _ in range(5):
            window.do_update_window_size()
            if _is_capture_window_foreground(window):
                return True
            time.sleep(0.02)
        return _is_capture_window_foreground(window)
    if _is_capture_window_foreground(window):
        return True
    window.bring_to_front()
    if not _is_capture_window_foreground(window):
        hwnd = window.top_hwnd or window.hwnd
        if not hwnd or not win32gui.IsWindow(hwnd):
            # 最小化时框架可能暂时没有客户区。按进程和窗口类重新核对已选 HWND。
            settings = {
                "exe": window.exe_names or device.config.get("selected_exe") or (),
                "hwnd_class": window.hwnd_class or (),
            }
            hwnd = find_game_hwnd(settings, timeout=0, preferred_hwnd=device.config.get("selected_hwnd"))
        if hwnd:
            active_and_send_mouse_delta(hwnd, only_activate=True)
    window.do_update_window_size()
    # Windows 切换焦点时 GetForegroundWindow 可能短暂返回 0。
    for _ in range(10):
        if _is_capture_window_foreground(window):
            return True
        time.sleep(0.02)
    return _is_capture_window_foreground(window)


@contextmanager
def foreground_capture_window(device, method):
    """在当前游戏窗口置前后允许取帧，返回结果前再次核对捕获目标与焦点。"""
    if method is None:
        raise ManualCaptureError("请先连接游戏窗口，再截图。")
    window = getattr(device, "hwnd_window", None)
    try:
        focused = device.capture_method is method and _focus_capture_window(window, device)
    except (OSError, pywintypes.error):
        focused = False
    if not focused or device.capture_method is not method or device.hwnd_window is not window:
        raise ManualCaptureError("无法将游戏窗口置于前台，已取消截图。")
    if is_child_session_window(window):
        remote_hwnd = child_session_window_id(window)
        if not remote_hwnd:
            raise ManualCaptureError("无法将游戏窗口置于前台，已取消截图。")
        yield method
        window.do_update_window_size()
        if (
            device.capture_method is not method
            or device.hwnd_window is not window
            or child_session_window_id(window) != remote_hwnd
            or not _is_capture_window_foreground(window)
        ):
            raise ManualCaptureError("截图时游戏窗口已失去焦点，请重试。")
        return
    hwnd = window.hwnd
    yield method
    if (
        device.capture_method is not method
        or device.hwnd_window is not window
        or window.hwnd != hwnd
        or not _is_capture_window_foreground(window)
    ):
        raise ManualCaptureError("截图时游戏窗口已失去焦点，请重试。")


def capture_manual_frame(device):
    """手动截图先置前当前设备的游戏窗口，取回新帧时再次核对窗口和焦点。"""
    with foreground_capture_window(device, getattr(device, "capture_method", None)) as method:
        try:
            frame = method.get_frame(busy_wait=CAPTURE_BUSY_WAIT)
        except CaptureException as exc:
            raise ManualCaptureError("未能获取游戏画面，请重试。") from exc
    if frame is None:
        raise ManualCaptureError("未能获取游戏画面，请重试。")
    return frame


def matches_window_sample(previous: tuple[int | None, np.ndarray] | None, hwnd: int | None, pixels: np.ndarray) -> bool:
    """窗口相同、采样像素也相同时，画面仍停在上次中断的位置。"""
    return previous is not None and previous[0] == hwnd and np.array_equal(previous[1], pixels)


def find_game_hwnd(
    window_config: Mapping[str, object],
    timeout: float = 10.0,
    interval: float = 0.2,
    *,
    preferred_hwnd: int | None = None,
) -> int:
    """Find the visible top-level game window matching the configured features."""
    exe_config = window_config.get("exe", ())
    if isinstance(exe_config, str):
        exe_items: tuple[object, ...] = (exe_config,)
    elif isinstance(exe_config, (list, tuple, set)):
        exe_items = tuple(exe_config)
    else:
        exe_items = ()
    exe_names = {str(name).casefold() for name in exe_items if name}

    class_config = window_config.get("hwnd_class", ())
    if isinstance(class_config, str):
        class_items: tuple[object, ...] = (class_config,)
    elif isinstance(class_config, (list, tuple, set)):
        class_items = tuple(class_config)
    else:
        class_items = ()
    class_names = {str(name) for name in class_items if name}

    if not exe_names and not class_names:
        return 0

    deadline = time.monotonic() + timeout

    while True:
        candidates = []
        foreground_hwnd = win32gui.GetForegroundWindow()

        def collect(hwnd, _, candidates=candidates, foreground_hwnd=foreground_hwnd):
            """Collect candidate window handles matching the configured criteria."""
            try:
                if not win32gui.IsWindowVisible(hwnd):
                    return True

                if class_names and win32gui.GetClassName(hwnd) not in class_names:
                    return True

                if exe_names:
                    _, pid = win32process.GetWindowThreadProcessId(hwnd)
                    if psutil.Process(pid).name().casefold() not in exe_names:
                        return True

                left, top, right, bottom = win32gui.GetWindowRect(hwnd)
                area = max(0, right - left) * max(0, bottom - top)
                candidates.append((hwnd == preferred_hwnd, hwnd == foreground_hwnd, area, hwnd))
            except (OSError, psutil.Error, pywintypes.error):
                pass
            return True

        win32gui.EnumWindows(collect, None)

        if candidates:
            return max(candidates)[-1]

        if time.monotonic() >= deadline:
            return 0

        time.sleep(interval)
