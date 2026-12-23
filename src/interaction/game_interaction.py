"""本机游戏输入。发送前核对前台窗口，失焦后仍允许释放已按下的键和鼠标按钮。"""

import ctypes
import logging
import time
from contextlib import ExitStack
from functools import wraps
from threading import RLock

import pywintypes
import win32api
import win32con
import win32gui
from ok.device.interaction import BaseInteraction, PostMessageInteraction
from pynput.keyboard import Controller, Key, KeyCode

from src.interaction.key import InputReleaseError, release_held_input
from src.interaction.key_mapping import KEYS, key_mapping, normalize_key
from src.interaction.mouse import require_foreground, require_pointer_target

logger = logging.getLogger(__name__)

# 真实鼠标事件标志（pywin32 未提供常量）
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040


def _serialized_input(method):
    @wraps(method)
    def locked(self, *args, **kwargs):
        with self.input_lock:
            if self._retired:
                return False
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
        self._retired = False
        self._pressed_keys: dict[str, tuple[str, int]] = {}  # 逻辑键 -> (按下时的实际键, 持有次数)
        self._pending_key_releases: set[str] = set()
        self._held_outputs = {}  # 同一实际键可能被多个逻辑键共用，松开时复用首次发送的对象。
        self.keyboard = Controller()
        self._held_buttons: dict[str, tuple[int, int]] = {}  # 按下时的游戏窗口和实际消息目标
        self._restore_position = None

    def try_activate(self, force=False):
        require_foreground(self.hwnd_window.hwnd, activate=not self._held_buttons)

    @property
    def has_held_inputs(self):
        with self.input_lock:
            return bool(self._held_buttons or self._pressed_keys)

    @_serialized_input
    def release_held_inputs(self):
        """成员已退出后补松该设备仍持有的输入。某个释放失败时也尝试其余释放。"""
        # 不移回旧坐标；原虚拟按键目标失效时，不向新窗口发送抬起消息。
        self._restore_position = None

        def release_button(button):
            hwnd, target = self._held_buttons[button]
            if button != "middle" and (hwnd != self.hwnd_window.hwnd or not win32gui.IsWindow(target)):
                raise InputReleaseError(f"Lost original mouse target for {button}")
            release_held_input(self, button, mouse=True)

        failure = None
        try:
            with ExitStack() as releases:
                for key, (_, count) in self._pressed_keys.items():
                    for _ in range(count):
                        releases.callback(release_held_input, self, key)
                for button in self._held_buttons:
                    releases.callback(release_button, button)
        except Exception as exc:
            failure = exc
        if failure is not None:
            # ExitStack may discard the caller's exception context. Raise outside
            # its handler so the queue still sees an interrupted shiny alert.
            raise InputReleaseError("Could not release game inputs after focus loss") from failure
        if self.has_held_inputs:
            raise InputReleaseError("Game input is still held")

    def post(self, message, wParam, lParam, hwnd=None):
        # 同时覆盖框架继承的滚轮、移动和逐字符输入。抬起必须发回按下时的窗口。
        if message not in (win32con.WM_LBUTTONUP, win32con.WM_RBUTTONUP):
            require_foreground(self.hwnd_window.hwnd)
        win32gui.PostMessage(hwnd or self.hwnd, message, wParam, lParam)

    @_serialized_input
    def move(self, x, y, down_btn=0):
        self.try_activate()
        # Unity 拖拽会读取系统光标，单独投递 WM_MOUSEMOVE 无法移动地图。
        win32api.SetCursorPos(win32gui.ClientToScreen(self.hwnd_window.hwnd, (x, y)))
        return super().move(x, y, down_btn)

    @_serialized_input
    def swipe(self, x1, y1, x2, y2, duration=500, settle_time=0):
        return super().swipe(x1, y1, x2, y2, duration, settle_time)

    @_serialized_input
    def scroll(self, x, y, scroll_amount):
        return super().scroll(x, y, scroll_amount)

    @_serialized_input
    def input_text(self, text, activate=True):
        require_foreground(self.hwnd_window.hwnd, activate=activate)
        return super().input_text(text, activate=False)

    def right_click(self, x=-1, y=-1, move_back=False, name=None):
        return self.click(x, y, move_back=move_back, name=name, key="right")

    @_serialized_input
    def click(
        self, x=-1, y=-1, move_back=False, name=None, down_time=0.001, move=True, key="left", *, keep_cursor=False
    ):
        self.mouse_down(x, y, name=name, key=key, keep_cursor=keep_cursor)
        try:
            time.sleep(max(down_time, 0.02) if key == "middle" else down_time)
        finally:
            self.mouse_up(key=key)
        return True

    @_serialized_input
    def mouse_down(self, x=-1, y=-1, name=None, key="left", *, activate=True, keep_cursor=False):
        if key not in ("left", "right", "middle"):
            raise ValueError(f"不支持的鼠标按键 {key}")
        if key in self._held_buttons:
            if not activate:
                return False
            raise RuntimeError(f"鼠标按键已按下 {key}")
        hwnd = self.hwnd_window.hwnd
        if activate:
            self.try_activate()
        else:
            require_foreground(hwnd)
        position = x >= 0 and y >= 0
        if not position:
            _, _, width, height = win32gui.GetClientRect(hwnd)
            x, y = width // 2, height // 2
        try:
            if position or key == "middle":
                if position and not keep_cursor and self._restore_position is None:
                    self._restore_position = win32api.GetCursorPos()
                point = win32gui.ClientToScreen(hwnd, (x, y))
                win32api.SetCursorPos(point)
                time.sleep(0.001)
            if key == "middle":
                require_pointer_target(hwnd, point)
                ctypes.windll.user32.mouse_event(MOUSEEVENTF_MIDDLEDOWN, 0, 0, 0, 0)
                target = hwnd
            else:
                pos = self.update_mouse_pos(x, y, activate=False)
                target = self.hwnd
                if key == "left":
                    self.post(win32con.WM_LBUTTONDOWN, win32con.MK_LBUTTON, pos, target)
                else:
                    self.post(win32con.WM_RBUTTONDOWN, win32con.MK_RBUTTON, pos, target)
            self._held_buttons[key] = hwnd, target
            return True
        finally:
            self._restore_cursor()

    def _restore_cursor(self):
        if not self._held_buttons and self._restore_position is not None:
            point, self._restore_position = self._restore_position, None
            time.sleep(0.1)
            if win32gui.GetForegroundWindow() == self.hwnd_window.hwnd:
                try:
                    win32api.SetCursorPos(point)
                except pywintypes.error:
                    logging.getLogger(__name__).debug("Failed to restore cursor to %s", point, exc_info=True)

    @_serialized_input
    def mouse_up(self, key="left", name=None):
        held = self._held_buttons.get(key)
        if held is None:
            return
        hwnd, target = held
        # 中键是系统级按下，游戏关闭后也要抬起。左右键只发给仍有效的原窗口。
        if key == "middle":
            ctypes.windll.user32.mouse_event(MOUSEEVENTF_MIDDLEUP, 0, 0, 0, 0)
        elif hwnd == self.hwnd_window.hwnd and win32gui.IsWindow(target):
            msg = win32con.WM_LBUTTONUP if key == "left" else win32con.WM_RBUTTONUP
            self.post(msg, 0, win32api.MAKELONG(*self.mouse_pos), target)
        del self._held_buttons[key]
        self._restore_cursor()

    def send_key(self, key, down_time=0.01):
        BaseInteraction.send_key(self, key, down_time)
        if not self.send_key_down(key):
            return False
        try:
            time.sleep(down_time)
        finally:
            self.send_key_up(key)
        return True

    @_serialized_input
    def send_key_down(self, key, activate=True):
        """发送按键按下。所有按键统一走 pynput，需要窗口处于前台。"""
        hwnd = self.hwnd_window.hwnd
        if activate:
            self.try_activate()
        source = normalize_key(key)
        if source in self._pending_key_releases:
            self.send_key_up(source)
        target, count = self._pressed_keys.get(source) or (key_mapping.resolve(source), 0)
        output = self._held_outputs.get(target) or keyboard_key(target, use_vk=target != source)
        if activate:
            require_foreground(hwnd)
        elif not hwnd or win32gui.GetForegroundWindow() != hwnd:
            return False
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
            try:
                self.keyboard.release(self._held_outputs[target])
            except Exception:
                self._pending_key_releases.add(source)
                raise
            del self._held_outputs[target]
        del self._pressed_keys[source]
        self._pending_key_releases.discard(source)

    @_serialized_input
    def release_inputs(self):
        """断开时按实际输出键配平长按，跳过已销毁窗口的虚拟鼠标消息。"""
        for output in self._held_outputs.values():
            try:
                self.keyboard.release(output)
            except Exception:
                logger.exception("Failed to release held key %s", output)
        self._held_outputs.clear()
        self._pressed_keys.clear()
        self._pending_key_releases.clear()

        self._restore_position = None
        for key in tuple(self._held_buttons):
            try:
                self.mouse_up(key=key)
            except Exception:
                logger.exception("Failed to release held mouse button %s", key)
        self._held_buttons.clear()

    def on_destroy(self):
        with self.input_lock:
            self.release_inputs()
            self._retired = True
