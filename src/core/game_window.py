import time
from collections.abc import Callable, Mapping
from contextlib import contextmanager, nullcontext

import numpy as np
import psutil
import pywintypes
import win32api
import win32con
import win32gui
import win32process
from ok.device.capture import CAPTURE_BUSY_WAIT
from ok.device.capture_methods.hwnd_window import check_pos
from ok.task.exceptions import CaptureException

from src.interaction.child_session import child_session_window_id, is_child_session_window
from src.interaction.cloud_game import CloudCapture


class ManualCaptureError(RuntimeError):
    """本次截图未取得当前游戏窗口的可用画面。"""


def discard_frames(executor) -> None:
    """A new window or login cannot reuse a capture, failure frame, or remote preview."""
    with vars(executor).get("lock") or nullcontext():
        executor._frame = executor._last_frame = executor._frame_snapshot = None
        executor._last_frame_time = 0


def prepare_task_window(hwnd: int) -> None:
    """仅在显式启动本机自动化时还原或移回游戏窗口，不改变焦点和分辨率。"""
    if win32gui.IsIconic(hwnd):
        from src.patches.window_capture_patch import reset_restored_wgc

        win32gui.ShowWindow(hwnd, win32con.SW_SHOWNOACTIVATE)
        reset_restored_wgc(hwnd)
        if win32gui.IsIconic(hwnd):
            return

    _, _, width, height = win32gui.GetClientRect(hwnd)
    if width <= 0 or height <= 0:
        return
    x, y = win32gui.ClientToScreen(hwnd, (0, 0))
    monitor = win32api.MonitorFromWindow(hwnd, win32con.MONITOR_DEFAULTTONEAREST)
    bounds = win32api.GetMonitorInfo(monitor)["Monitor"]
    if check_pos(x, y, width, height, [bounds]):
        return
    # 框架校验客户区，而 SetWindowPos 移动的是含标题栏、边框的外窗。
    left, top, right, bottom = bounds
    window_x, window_y, _, _ = win32gui.GetWindowRect(hwnd)
    target_x = (left + right - width) // 2
    target_y = (top + bottom - height) // 2
    if not check_pos(target_x, target_y, width, height, [bounds]):
        return
    flags = win32con.SWP_NOSIZE | win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
    win32gui.SetWindowPos(hwnd, 0, window_x + target_x - x, window_y + target_y - y, 0, 0, flags)


def local_capture_hwnd(window) -> int:
    """仅检查本机捕获目标。最小化时不恢复窗口，也不使用可能停留的旧帧。"""
    hwnd = getattr(window, "hwnd", 0)
    try:
        if hwnd and win32gui.IsWindow(hwnd) and not win32gui.IsIconic(getattr(window, "top_hwnd", 0) or hwnd):
            return hwnd
    except pywintypes.error:
        pass
    return 0


def _child_in_front(window) -> bool:
    info = window.info()
    return bool(window.exists and window.is_foreground() and not info.get("iconic"))


def _focus_child_window(window) -> bool:
    window.do_update_window_size()
    if not window.exists:
        return False
    if _child_in_front(window):
        return True
    if not window.bring_to_front():
        return False
    for _ in range(5):
        window.do_update_window_size()
        if _child_in_front(window):
            return True
        time.sleep(0.02)
    return _child_in_front(window)


@contextmanager
def capture_window(device, method):
    """取帧前后核对连接和窗口。只有子会话需要激活并复核远端焦点。"""
    if isinstance(method, CloudCapture):
        window = method.hwnd_window
        hwnd = window.hwnd

        def same_stream_window():
            return (
                device.capture_method is method
                and method.hwnd_window is window
                and window.hwnd == hwnd
                and method.connected()
            )

        if not hwnd or not same_stream_window():
            raise ManualCaptureError("请先连接云游戏窗口。")
        yield method
        if not same_stream_window():
            raise ManualCaptureError("截图时云游戏连接已断开。")
        return

    window = getattr(device, "hwnd_window", None)
    if method is None or window is None or device.capture_method is not method:
        raise ManualCaptureError("请先连接游戏窗口，再截图。")

    def still_connected():
        return device.capture_method is method and device.hwnd_window is window and method.hwnd_window is window

    child = is_child_session_window(window)
    if child:
        try:
            focused = _focus_child_window(window)
        except (OSError, pywintypes.error):
            focused = False
        if not focused:
            raise ManualCaptureError("无法将游戏窗口置于前台，已取消截图。")

    window_id = child_session_window_id if child else local_capture_hwnd
    hwnd = window_id(window)
    if not hwnd or not still_connected():
        raise ManualCaptureError("未能获取游戏画面，请重试。")
    yield method
    if child:
        window.do_update_window_size()
        if not _child_in_front(window):
            raise ManualCaptureError("截图时游戏窗口已失去焦点，请重试。")
    if not still_connected() or window_id(window) != hwnd:
        raise ManualCaptureError("未能获取游戏画面，请重试。")


def capture_manual_frame(device):
    """从当前连接请求新帧，不使用执行器缓存。"""
    with capture_window(device, getattr(device, "capture_method", None)) as method:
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
    cancelled: Callable[[], bool] | None = None,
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

    while not (cancelled and cancelled()):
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
    return 0
