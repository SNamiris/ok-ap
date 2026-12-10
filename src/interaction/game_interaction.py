"""通用 Windows 游戏交互实现（基于 PostMessage 后台点击 + pynput 键盘输入）。

所有按键（包括 ESC）统一走 pynput，需要窗口处于前台。
不同游戏可能需要覆盖 click / send_key_down / send_key_up 等方法以适配其
输入处理方式。模板提供最常见的默认实现，可直接在 src/config.py 的
windows.interaction 中引用。
"""

import ctypes
import time
from functools import wraps
from threading import RLock

import win32api
import win32con
import win32gui
from ok.device.interaction import BaseInteraction, PostMessageInteraction
from ok.util.logger import Logger
from pynput.keyboard import Controller, Key, KeyCode

from src.interaction.key_mapping import KEYS, key_mapping, normalize_key
from src.interaction.mouse import active_and_send_mouse_delta

logger = Logger.get_logger(__name__)

# 真实鼠标事件标志（pywin32 未提供常量）
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040


class RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long), ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def _serialized_input(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.input_lock:
            return method(self, *args, **kwargs)

    return locked


_SPECIAL_KEYS = {
    "shift": Key.shift_l,
    "rshift": Key.shift_r,
    "ctrl": Key.ctrl_l,
    "rctrl": Key.ctrl_r,
    "alt": Key.alt_l,
    "ralt": Key.alt_r,
    "pageup": Key.page_up,
    "pagedown": Key.page_down,
    "capslock": Key.caps_lock,
    "numlock": Key.num_lock,
    "scrolllock": Key.scroll_lock,
    "printscreen": Key.print_screen,
}


def keyboard_key(name: str, *, use_vk: bool = True):
    """录入的键和冲刺切人按虚拟键发送。未映射的普通字符沿用 pynput 的布局转换。"""
    if len(name) == 1 and not use_vk:
        return name
    special = _SPECIAL_KEYS.get(name, getattr(Key, name, None))
    if special is not None:
        return special
    if name in KEYS:
        if name == "num/":
            return KeyCode.from_vk(KEYS[name][2], _flags=win32con.KEYEVENTF_EXTENDEDKEY)
        return KeyCode.from_vk(KEYS[name][2])
    return name


class GameInteraction(PostMessageInteraction):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.input_lock = RLock()
        self.cursor_position = None
        self._pressed_keys: dict[str, tuple[str, int]] = {}  # 逻辑键 -> (按下时的实际键, 持有次数)
        self._held_outputs = {}  # 同一实际键可能被多个逻辑键共用，松开时复用首次发送的对象。
        self.keyboard = Controller()
        self.click_pos = None
        self.move_Cursor = False
        self._mouse_button_down = False

    def _get_mouse_button_messages(self, key):
        """获取鼠标按键对应的 Windows 消息。"""
        if key == "left":
            return (
                win32con.WM_LBUTTONDOWN,
                win32con.MK_LBUTTON,
                win32con.WM_LBUTTONUP,
            )

        return (
            win32con.WM_RBUTTONDOWN,
            win32con.MK_RBUTTON,
            win32con.WM_RBUTTONUP,
        )

    def _prepare_mouse_position(self, x, y):
        """准备鼠标点击位置，并记录原始鼠标位置。"""
        if x < 0:
            return (
                win32api.MAKELONG(
                    round(self.capture.width * 0.5),
                    round(self.capture.height * 0.5),
                ),
                False,
            )

        self.cursor_position = win32api.GetCursorPos()

        abs_x, abs_y = self.capture.get_abs_cords(x, y)
        click_pos = win32api.MAKELONG(x, y)

        win32api.SetCursorPos((abs_x, abs_y))
        time.sleep(0.001)

        return click_pos, True

    def _restore_cursor(self):
        """恢复调用前的鼠标位置。"""
        if self.move_Cursor and self.cursor_position is not None:
            time.sleep(0.1)
            win32api.SetCursorPos(self.cursor_position)
            self.move_Cursor = False

    @_serialized_input
    def click(self, x=-1, y=-1, move_back=False, name=None, down_time=0.001, move=True, key="left"):
        if key == "middle":
            return self._click_middle(x, y, down_time)

        self.try_activate()

        self.click_pos, self.move_Cursor = self._prepare_mouse_position(x, y)
        btn_down, btn_mk, btn_up = self._get_mouse_button_messages(key)

        self.post(btn_down, btn_mk, self.click_pos)
        time.sleep(down_time)
        self.post(btn_up, 0, self.click_pos)

        if x >= 0:
            self._restore_cursor()

    @_serialized_input
    def mouse_down(self, x=-1, y=-1, name=None, key="right"):
        """按下鼠标按钮（保持按下状态）。"""
        self.try_activate()

        self.click_pos, self.move_Cursor = self._prepare_mouse_position(x, y)
        btn_down, btn_mk, _ = self._get_mouse_button_messages(key)

        self.post(btn_down, btn_mk, self.click_pos)
        self._mouse_button_down = True

    @_serialized_input
    def mouse_up(self, key="right", name=None):
        """释放鼠标按钮。"""
        if not self._mouse_button_down:
            return
        _, _, btn_up = self._get_mouse_button_messages(key)

        self.post(btn_up, 0, self.click_pos)
        self._restore_cursor()
        self._mouse_button_down = False

    def _click_middle(self, x=-1, y=-1, down_time=0.001) -> bool:
        """真实鼠标事件点击中键。

        PostMessage 的鼠标消息在游戏窗口未真实激活时可能被游戏丢弃，
        真实鼠标事件直接投递到当前前台窗口，可靠性更高。
        """
        hwnd = self.hwnd_window.hwnd
        if not active_and_send_mouse_delta(hwnd, only_activate=True):
            return False
        if x < 0:
            x = round(self.capture.width * 0.5)
            y = round(self.capture.height * 0.5)
        abs_x, abs_y = self.capture.get_abs_cords(x, y)
        win32api.SetCursorPos((abs_x, abs_y))
        time.sleep(0.001)
        ctypes.windll.user32.mouse_event(MOUSEEVENTF_MIDDLEDOWN, 0, 0, 0, 0)
        time.sleep(max(down_time, 0.02))
        ctypes.windll.user32.mouse_event(MOUSEEVENTF_MIDDLEUP, 0, 0, 0, 0)
        return True

    def send(self, msg, wparam, lparam):
        win32gui.SendMessage(self.hwnd, msg, wparam, lparam)

    def activate(self, hwnd=None):
        self.cursor_position = win32api.GetCursorPos()
        win32gui.SendMessage(hwnd or self.hwnd_window.hwnd, win32con.WM_ACTIVATE, win32con.WA_ACTIVE, 0)
        time.sleep(0.01)

    def try_activate(self, force=False):
        hwnd = self.hwnd_window.hwnd
        if force or win32gui.GetForegroundWindow() != hwnd:
            super().try_activate(force=force)
        self.try_unclip(hwnd)

    def try_unclip(self, hwnd=None):
        try:
            # 只有在窗口存在、处于后台且有历史坐标时才进行检查
            if win32gui.GetForegroundWindow() != (hwnd or self.hwnd_window.hwnd):
                rect = RECT()
                ctypes.windll.user32.GetClipCursor(ctypes.byref(rect))
                sx, sy = win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)

                # 检查是否被限制(Clip)
                is_clipped = (rect.right - rect.left) < sx or (rect.bottom - rect.top) < sy

                if is_clipped:
                    ctypes.windll.user32.ClipCursor(0)
                    if self.cursor_position:
                        win32api.SetCursorPos(self.cursor_position)
                    return
        except Exception:
            pass
        finally:
            self.cursor_position = None

    def send_key(self, key, down_time=0.01):
        BaseInteraction.send_key(self, key, down_time)
        if self.send_key_down(key):
            try:
                time.sleep(down_time)
            finally:
                self.send_key_up(key)

    @_serialized_input
    def send_key_down(self, key, activate=True):
        """发送按键按下。所有按键统一走 pynput，需要窗口处于前台。"""
        if activate:
            hwnd = self.hwnd_window.hwnd
            fg_before = win32gui.GetForegroundWindow()
            was_foreground = fg_before == hwnd
            if not active_and_send_mouse_delta(hwnd, only_activate=True):
                return False
            if not was_foreground:
                # 等待窗口真正成为前台，并给游戏处理焦点切换的时间后再按键
                start = time.monotonic()
                while time.monotonic() - start < 1.0:
                    if win32gui.GetForegroundWindow() == hwnd:
                        break
                    time.sleep(0.02)
                else:
                    if win32gui.GetForegroundWindow() != hwnd:
                        logger.warning(f"按键置顶失败: key={key} 游戏={hwnd} 当前前台={win32gui.GetForegroundWindow()}")
                        return False
                time.sleep(0.3)
        source = normalize_key(key)
        target, count = self._pressed_keys.get(source) or (key_mapping.resolve(source), 0)
        output = self._held_outputs.get(target) or keyboard_key(target, use_vk=target != source)
        self.keyboard.press(output)
        self._held_outputs[target] = output
        self._pressed_keys[source] = target, count + 1
        return True

    @_serialized_input
    def send_key_up(self, key):
        # 按住期间修改映射也要松开原键。多个逻辑键共用实际键时由最后一个释放。
        source = normalize_key(key)
        if source not in self._pressed_keys:
            return
        target, count = self._pressed_keys[source]
        if count > 1:
            self._pressed_keys[source] = target, count - 1
            return
        if not any(k != source and held == target for k, (held, _) in self._pressed_keys.items()):
            self.keyboard.release(self._held_outputs[target])
            del self._held_outputs[target]
        del self._pressed_keys[source]
