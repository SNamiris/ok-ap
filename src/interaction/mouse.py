# ===== device layer =====
import contextlib
import ctypes
import ctypes.wintypes
import math
import sys
import time
from collections.abc import Callable
from functools import wraps

import win32api
import win32con
import win32gui


def _load_user32() -> ctypes.CDLL:
    if sys.platform != "win32":
        raise OSError("Windows mouse input requires user32")
    return ctypes.windll.user32


user32 = _load_user32()

# Windows 鼠标事件：相对移动
MOUSEEVENTF_MOVE = 0x0001

# 子会话与云游戏无操作时的安全停靠点（客户区右下角内缩 8px，避开界面控件与云游戏浮窗）
IDLE_CURSOR_MARGIN = 8
IDLE_CURSOR_RESTORE_DELAY = 0.1


def idle_cursor_pos(width: int, height: int) -> tuple[int, int] | None:
    """返回隔离会话无操作时的默认安全停靠坐标。"""
    if width <= 0 or height <= 0:
        return None
    return (max(0, int(width) - IDLE_CURSOR_MARGIN), max(0, int(height) - IDLE_CURSOR_MARGIN))


# Tasks import these functions directly, sometimes before a device is configured.
window_input_handlers: dict[str, Callable[..., object]] | None = None


def _window_input(native):
    @wraps(native)
    def dispatch(*args, **kwargs):
        if window_input_handlers is None:
            return native(*args, **kwargs)
        handler = window_input_handlers.get(native.__name__)
        if handler is None:
            raise ValueError(f"当前输入设备不支持 {native.__name__}")
        return handler(*args, **kwargs)

    return dispatch


class InputFocusError(RuntimeError):
    """窗口或鼠标目标失效，本次输入已取消。"""

    def __init__(self, message="", *, hwnd=None, activate=True):
        super().__init__(message)
        self.hwnd = hwnd
        # 光标偏移或遮挡时只能被动复核。不得移动光标去重试旧落点。
        self.activate = activate


def ensure_foreground(hwnd, *, activate=True) -> bool:
    """仅在输入前切换窗口。Windows 可能在 SetForegroundWindow 返回之后才完成切换。"""
    if not hwnd:
        return False
    if win32gui.GetForegroundWindow() == hwnd:
        return True
    if not activate or not win32gui.IsWindow(hwnd):
        return False
    try:
        if win32gui.IsIconic(hwnd):
            from src.patches.window_capture_patch import reset_restored_wgc

            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
            reset_restored_wgc(hwnd)
        elif not win32gui.IsWindowVisible(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_SHOW)
        try:
            win32gui.SetForegroundWindow(hwnd)
        except win32gui.error:
            # 保留 Windows 限制置前时的 Alt 重试，异常时也必须释放。
            win32api.keybd_event(win32con.VK_MENU, 0, 0, 0)
            try:
                win32gui.SetForegroundWindow(hwnd)
            finally:
                win32api.keybd_event(win32con.VK_MENU, 0, win32con.KEYEVENTF_KEYUP, 0)
        for _ in range(50):
            if win32gui.GetForegroundWindow() == hwnd:
                # Unity 处理焦点切换期间可能丢弃第一条输入。已在前台时无需等待。
                time.sleep(0.3)
                return win32gui.GetForegroundWindow() == hwnd
            time.sleep(0.02)
    except win32gui.error as exc:
        _safe_print(f"窗口激活失败 {hwnd}: {exc}")
    return False


def require_foreground(hwnd, *, activate=False):
    if not ensure_foreground(hwnd, activate=activate):
        raise InputFocusError(f"游戏窗口未处于前台，已取消输入 (hwnd={hwnd})", hwnd=hwnd)


def require_pointer_target(hwnd, point):
    """真实鼠标事件还要防止置顶窗口遮挡和等待期间光标被移走。"""
    require_foreground(hwnd)
    # Unity 锁定视角时，光标可能落在偶数尺寸客户区中心左上方一像素。
    actual = win32api.GetCursorPos()
    target = win32gui.WindowFromPoint(actual)
    near = abs(actual[0] - point[0]) <= 1 and abs(actual[1] - point[1]) <= 1
    if not near or not (target == hwnd or win32gui.IsChild(hwnd, target)):
        raise InputFocusError("鼠标未指向目标游戏位置，已取消输入", hwnd=hwnd, activate=False)


@_window_input
def smooth_drag(
    hwnd,
    start,
    end,
    duration=0.12,
):
    """
    平滑拖动鼠标（保持按下状态）。

    Args:
        hwnd: 窗口句柄
        start: 客户区起点 (x, y)
        end: 客户区终点 (x, y)
        duration: 本次拖动耗时
    """

    sx, sy = win32gui.ClientToScreen(hwnd, start)
    ex, ey = win32gui.ClientToScreen(hwnd, end)

    distance = math.hypot(ex - sx, ey - sy)

    # 大约每5像素一个采样点
    steps = max(2, int(distance / 5))

    sleep_time = duration / steps

    for i in range(steps + 1):
        t = i / steps

        x = round(sx + (ex - sx) * t)
        y = round(sy + (ey - sy) * t)

        require_foreground(hwnd)
        user32.SetCursorPos(x, y)

        if sleep_time > 0:
            time.sleep(sleep_time)


def _safe_print(message):
    with contextlib.suppress(OSError):
        print(message)


def calc_direction_step(
    from_pos,
    to_pos,
    max_step=100,
    min_step=5,
    slow_radius=200,
    deadzone=8,
):
    """
    平滑版移动计算

    特点：
    - 指数减速
    - 不容易过冲
    - 中心区域更稳定
    """

    dx_raw = to_pos[0] - from_pos[0]
    dy_raw = to_pos[1] - from_pos[1]

    dist = math.hypot(dx_raw, dy_raw)

    if dist <= deadzone:
        return 0, 0

    # 指数减速
    step = min_step + (max_step - min_step) * (1 - math.exp(-dist / slow_radius))

    step = min(step, max_step)

    dx = round(dx_raw / dist * step)
    dy = round(dy_raw / dist * step)

    return dx, dy


@_window_input
def click_down(hwnd, x, y, key="left"):
    """
    在指定窗口内模拟鼠标按下事件。
    """

    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_RIGHTDOWN = 0x0008

    require_foreground(hwnd, activate=True)
    # 坐标转换
    screen_x, screen_y = win32gui.ClientToScreen(hwnd, (x, y))

    # 移动鼠标
    user32.SetCursorPos(screen_x, screen_y)
    require_pointer_target(hwnd, (screen_x, screen_y))

    if key == "left":
        user32.mouse_event(MOUSEEVENTF_LEFTDOWN, 0, 0, 0, 0)
    elif key == "right":
        user32.mouse_event(MOUSEEVENTF_RIGHTDOWN, 0, 0, 0, 0)


@_window_input
def click_up(hwnd, key="left"):
    """
    在指定窗口内模拟鼠标抬起事件。
    """

    MOUSEEVENTF_LEFTUP = 0x0004
    MOUSEEVENTF_RIGHTUP = 0x0010

    if key == "left":
        user32.mouse_event(MOUSEEVENTF_LEFTUP, 0, 0, 0, 0)
    elif key == "right":
        user32.mouse_event(MOUSEEVENTF_RIGHTUP, 0, 0, 0, 0)


# ===== device control =====
@_window_input
def active_and_send_mouse_delta(
    hwnd,
    dx=1,
    dy=1,
    activate=True,
    only_activate=False,
    delay=0.005,
    steps=5,
) -> bool:
    """
    激活指定窗口并发送相对鼠标移动。

    Args:
        hwnd: 目标窗口句柄
        dx: 鼠标X方向移动距离（相对移动）
        dy: 鼠标Y方向移动距离（相对移动）
        activate: 是否尝试激活窗口
        only_activate: 仅激活窗口，不发送鼠标移动
        delay: 每一步之间的延迟
        steps: 将移动拆分成多少步执行（更平滑）

    Returns:
        bool: 在请求激活时，目标窗口是否已成功成为前台窗口；未请求激活时也必须已在前台。
    """

    if not ensure_foreground(hwnd, activate=activate or only_activate):
        return False

    # 只激活窗口不发送鼠标移动
    if not only_activate:
        abs_steps = max(1, steps)

        base_dx = dx // abs_steps
        remain_dx = dx % abs_steps

        base_dy = dy // abs_steps
        remain_dy = dy % abs_steps

        for _i in range(abs_steps):
            move_dx = base_dx
            move_dy = base_dy

            if remain_dx > 0:
                move_dx += 1
                remain_dx -= 1
            elif remain_dx < 0:
                move_dx -= 1
                remain_dx += 1

            if remain_dy > 0:
                move_dy += 1
                remain_dy -= 1
            elif remain_dy < 0:
                move_dy -= 1
                remain_dy += 1

            if win32gui.GetForegroundWindow() != hwnd:
                return False
            user32.mouse_event(
                MOUSEEVENTF_MOVE,
                move_dx,
                move_dy,
                0,
                0,
            )

            if delay > 0:
                time.sleep(delay)

    return True


# ===== control =====
def move_to_target_once(hwnd, ocr_obj, screen_center_func, max_step=100, min_step=20, slow_radius=200, deadzone=4):
    """
    根据OCR识别结果，将鼠标向目标位置移动一次。

    主要流程：
    1. 获取 OCR 目标中心
    2. 获取屏幕中心
    3. 计算移动方向
    4. 发送鼠标移动

    Args:
        hwnd: 目标窗口句柄
        ocr_obj: OCR识别对象，需包含 x,y,width,height
        screen_center_func: 获取屏幕中心点的函数
        max_step: 最大移动步长
        min_step: 最小移动步长
        slow_radius: 减速半径
        deadzone: 停止移动的死区半径

    Returns:
        tuple[int,int] | None:
            返回本次移动的 (dx, dy)，
            如果没有目标则返回 None
    """

    # 没有识别到目标
    if ocr_obj is None:
        return None

    # OCR框中心
    target_center = (ocr_obj.x + ocr_obj.width // 2, ocr_obj.y + ocr_obj.height // 2)

    # 当前准星位置（通常为屏幕中心）
    center_pos = screen_center_func()

    # 计算移动向量
    dx, dy = calc_direction_step(
        center_pos, target_center, max_step=max_step, min_step=min_step, slow_radius=slow_radius, deadzone=deadzone
    )

    # 如果需要移动
    if dx != 0 or dy != 0:
        active_and_send_mouse_delta(hwnd, dx, dy)

    return dx, dy


@_window_input
def run_at_window_pos(hwnd, func, x, y, sleep_time=0.5, *args, **kwargs):
    """
    临时将鼠标移动到窗口客户区指定位置执行函数，
    执行结束后恢复原鼠标位置。

    常用于：
    - 点击窗口内特定位置
    - 在指定位置执行输入操作

    Args:
        hwnd: 窗口句柄
        func: 要执行的函数
        x: 客户区X坐标
        y: 客户区Y坐标
        sleep_time: 操作前后的等待时间
        *args: 传递给 func 的参数
        **kwargs: 传递给 func 的关键字参数
    """

    require_foreground(hwnd, activate=True)
    # 获取当前鼠标位置
    pt = ctypes.wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    original = (pt.x, pt.y)

    try:
        # 将客户区坐标转换为屏幕坐标
        screen_x, screen_y = win32gui.ClientToScreen(hwnd, (x, y))

        # 移动鼠标
        user32.SetCursorPos(screen_x, screen_y)
        time.sleep(sleep_time)

        require_pointer_target(hwnd, (screen_x, screen_y))
        func(*args, **kwargs)

        time.sleep(sleep_time)

    finally:
        if win32gui.GetForegroundWindow() == hwnd:
            user32.SetCursorPos(original[0], original[1])


@_window_input
def run_in_window(hwnd, func, *args, **kwargs):
    prev = win32gui.GetForegroundWindow()
    need_restore = prev != hwnd

    try:
        require_foreground(hwnd, activate=True)

        return func(*args, **kwargs)

    finally:
        if need_restore and prev and win32gui.GetForegroundWindow() == hwnd and win32gui.IsWindow(prev):
            with contextlib.suppress(Exception):
                win32gui.SetForegroundWindow(prev)
