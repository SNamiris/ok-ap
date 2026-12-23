"""ok-script capture and input for the private cloud game window."""

import logging
import math
import threading
import time
from collections.abc import Callable

from ok.device.capture import BaseCaptureMethod
from ok.device.interaction import BaseInteraction
from playwright.async_api import Error as PlaywrightError

from src.interaction.key_mapping import key_fields, key_mapping, normalize_key
from src.interaction.mouse import IDLE_CURSOR_RESTORE_DELAY, idle_cursor_pos


class CloudCapture(BaseCaptureMethod):
    name = "CloudStream"
    exit_event: threading.Event

    def __init__(self, window, exit_event: threading.Event | None, session):
        super().__init__()
        self.hwnd_window = window
        self.exit_event = exit_event if exit_event is not None else threading.Event()
        self.session = session
        self._size = (1920, 1080)

    def connected(self):
        return self.hwnd_window.hwnd == self.session.hwnd and self.session.connected()

    def clickable(self):
        return self.connected()

    def get_abs_cords(self, x, y):
        return self.hwnd_window.get_abs_cords(x, y)

    def do_get_frame(self):
        return self.do_get_frame_wait(0)

    def do_get_frame_wait(self, timeout):
        return self.session.frame(timeout) if self.connected() else None

    @property
    def stream_frame_id(self):
        # WebRTC timestamps identify frames within a track, not positions on the WGC clock.
        return self.session.stream_frame_id


_MODIFIERS = {"Alt": 1, "Control": 2, "Shift": 8}
_CLOUD_IDLE_POS = idle_cursor_pos(1920, 1080) or (1912, 1072)
# Chromium CDP normalizes wheelDelta to ±120 and Welink SDK clamps every mousewheel
# event to a single ±120 notch (~26.5ms/tick sequentially when minimized).
CLOUD_WHEEL_TICK_BUDGET = 0.04
CLOUD_SCROLL_CHUNK_TICKS = 8


def cloud_scroll_budget(target, ticks: int, calls: int = 1) -> float:
    """Return extra timeout seconds needed for sequential per-tick cloud scrolling."""
    interaction = (
        target
        if isinstance(target, CloudInteraction)
        else getattr(getattr(target, "executor", None), "interaction", None)
    )
    if not isinstance(interaction, CloudInteraction):
        return 0.0
    return abs(int(ticks)) * max(0, int(calls)) * CLOUD_WHEEL_TICK_BUDGET


class CloudInteraction(BaseInteraction):
    def __init__(self, capture, hwnd_window):
        super().__init__(capture)
        self.hwnd_window = hwnd_window
        self.lock = threading.RLock()
        self.keys = {}
        self._targets = {}  # Pin each logical key to its physical key until release.
        self.key_deadlines = {}
        self._route_checks = {}
        self._suspended = {}
        self._releasing_keys = {}  # Physical code -> logical key awaiting a confirmed release.
        self.buttons = set()
        self._releasing_buttons = set()
        self.position = (960, 540)
        self._position_synced = False
        self._park_after_release = False

    @property
    def background_route_hwnd(self):
        return self.capture.session.hwnd if self.capture and self.capture.connected() else None

    def _call(self, op, **args):
        if self.capture is None or not self.capture.connected():
            raise ConnectionError("云游戏窗口尚未连接")
        delivered = self.capture.session.call(op, **args)
        if delivered is None and "key_deadline" in args:
            return False
        if not delivered:
            raise RuntimeError("云串流未就绪或点击位置被官网控件遮挡")
        return True

    def _modifiers(self, keys):
        mask = 0
        for code, key in keys.items():
            deadline = self.key_deadlines.get(code)
            if code not in self._releasing_keys and (deadline is None or time.monotonic() < deadline):
                mask |= _MODIFIERS.get(key, 0)
        return mask

    def send_key_down(self, key, activate=True, *, max_hold=None, can_move=None):
        expires = None if max_hold is None else time.monotonic() + max_hold
        with self.lock:
            return self._press_key(key, expires, can_move=can_move)

    def hold_route_key(self, key, until, *, can_move=None):
        with self.lock:
            return self._press_key(key, until, keep_held=True, can_move=can_move)

    def _press_key(self, key, expires, *, keep_held=False, can_move=None, target=None):
        key = normalize_key(key)
        self._suspended.pop(key, None)
        previous = self._targets.get(key)
        if previous and key_fields(previous)[1] in self._releasing_keys:
            self.send_key_up(key)
        target = target or self._targets.get(key) or key_mapping.resolve(key)
        name, code, vk = key_fields(target)
        if code in self._releasing_keys:
            # A different logical key may have failed to release this same target.
            self.send_key_up(self._releasing_keys[code])
        if can_move is not None and not can_move():
            return False
        keys = {**self.keys, code: name}
        limit = {} if expires is None else {"key_deadline": expires}
        if keep_held:
            limit["keepHeld"] = True
        if not self._call(
            "key",
            type="keyDown",
            key=name,
            code=code,
            windowsVirtualKeyCode=vk,
            modifiers=self._modifiers(keys),
            autoRepeat=code in self.keys,
            **limit,
        ):
            return False
        self.keys = keys
        self._targets[key] = target
        self._route_checks[code] = can_move
        if expires is None:
            self.key_deadlines.pop(code, None)
        else:
            self.key_deadlines[code] = expires
        return True

    def send_key_up(self, key):
        key = normalize_key(key)
        with self.lock:
            self._suspended.pop(key, None)
            if key not in self._targets:
                return
            target = self._targets[key]
            if any(k != key and v == target for k, v in self._targets.items()):
                del self._targets[key]
                return
            name, code, vk = key_fields(target)
            if code in self.keys:
                keys = self.keys.copy()
                del keys[code]
                self._releasing_keys[code] = key
                self._call(
                    "key", type="keyUp", key=name, code=code, windowsVirtualKeyCode=vk, modifiers=self._modifiers(keys)
                )
                self.keys = keys
                self.key_deadlines.pop(code, None)
                self._route_checks.pop(code, None)
                del self._releasing_keys[code]
            del self._targets[key]

    def send_key(self, key, down_time=0.02):
        with self.lock:
            self.send_key_down(key)
            try:
                time.sleep(down_time)
            finally:
                self.send_key_up(key)

    def input_text(self, text):
        self._call("text", text=text)

    def _mouse(self, event, x, y, button=None, **extra):
        bits = {"left": 1, "right": 2, "middle": 4}
        held = self.buttons.copy()
        if event == "mousePressed":
            held.add(button)
        elif event == "mouseReleased":
            held.discard(button)
        fields = {
            "x": round(x),
            "y": round(y),
            "buttons": sum(bits[b] for b in held - self._releasing_buttons),
            "modifiers": self._modifiers(self.keys),
            **extra,
        }
        if button:
            fields["button"] = button
        self._call("mouse", type=event, **fields)
        self.buttons = held
        self.position = fields["x"], fields["y"]
        self._position_synced = True

    def park_cursor(self, *, delay=IDLE_CURSOR_RESTORE_DELAY):
        with self.lock:
            if self.buttons:
                return
            if self.position == _CLOUD_IDLE_POS:
                return
            if delay > 0:
                time.sleep(delay)
            if self.buttons or self.capture is None or not self.capture.connected():
                return
            x, y = _CLOUD_IDLE_POS
            try:
                delivered = self.capture.session.call(
                    "mouse",
                    type="mouseMoved",
                    x=x,
                    y=y,
                    buttons=0,
                    modifiers=self._modifiers(self.keys),
                )
            except Exception:
                return
            if delivered:
                self.position = _CLOUD_IDLE_POS
                self._position_synced = True

    def move(self, x, y):
        with self.lock:
            self._mouse("mouseMoved", x, y, next(iter(self.buttons - self._releasing_buttons), None))

    def mouse_down(self, x=-1, y=-1, name=None, key="left", *, keep_cursor=False):
        with self.lock:
            if key in self._releasing_buttons:
                self.mouse_up(key=key)
            # Combat clicks without coordinates act along the current view. Moving
            # to the center first would undo the preceding target-search camera turn.
            position = x >= 0 and y >= 0
            if position and (x, y) != self.position:
                self.move(x, y)
            if position and not keep_cursor:
                self._park_after_release = True
            try:
                self._mouse("mousePressed", *self.position, key, clickCount=1)
            except BaseException:
                if not self.buttons and self._park_after_release:
                    self._park_after_release = False
                    self.park_cursor()
                raise

    def mouse_up(self, name=None, key="left"):
        with self.lock:
            if key in self.buttons:
                self._releasing_buttons.add(key)
                self._mouse("mouseReleased", *self.position, key, clickCount=1)
                self._releasing_buttons.remove(key)
            if not self.buttons and self._park_after_release:
                self._park_after_release = False
                self.park_cursor()

    def click(
        self, x=-1, y=-1, move_back=False, name=None, move=True, down_time=0.02, key="left", *, keep_cursor=False
    ):
        with self.lock:
            self.mouse_down(x, y, key=key, keep_cursor=keep_cursor)
            try:
                time.sleep(down_time)
            finally:
                self.mouse_up(key=key)

    def tap_flash_control(
        self,
        key: str,
        button: str | None,
        duration: float,
        timeout: float,
        wait: Callable[[float], object],
        *,
        cancelled: Callable[[], bool] | None = None,
    ) -> bool:
        """Return whether the browser confirmed the press, independently of the release receipt."""
        deadline = time.monotonic() + timeout
        if not self.lock.acquire(blocking=False):
            return False
        try:
            if not self.capture or not self.capture.connected():
                return False
            if button is None:
                source = normalize_key(key)
                name, code, vk = key_fields(key_mapping.resolve(source))
                if source in self._targets or code in self.keys:
                    return False
                op, down, up = "key", "keyDown", "keyUp"
                fields = {"key": name, "code": code, "windowsVirtualKeyCode": vk}
            else:
                if button in self.buttons:
                    return False
                op, down, up = "mouse", "mousePressed", "mouseReleased"
                x, y = self.position
                fields = {"x": round(x), "y": round(y), "button": button, "clickCount": 1}
            session = self.capture.session
            if cancelled is not None and cancelled():
                return False
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            # The browser owns the expiry timer even if the press receipt never arrives.
            check = {} if cancelled is None else {"cancelled": cancelled}
            if not session.call(op, type=down, key_deadline=deadline, timeout=remaining, **check, **fields):
                return False
            try:
                wait(max(0, min(duration, deadline - time.monotonic())))
            finally:
                try:
                    released = session.call(op, type=up, timeout=timeout, **fields)
                except (TimeoutError, ConnectionError, PlaywrightError):
                    # BrowserInput shields the release task and retries any missing receipt.
                    released = False
                if not released:
                    logging.getLogger(__name__).warning("Cloud flash %s confirmed, %s unconfirmed", down, up)
            return True
        finally:
            self.lock.release()

    def scroll(self, x, y, scroll_amount):
        ticks = int(scroll_amount)
        if not ticks:
            return
        step = -120 if ticks > 0 else 120
        with self.lock:
            if x >= 0 and y >= 0:
                target = (round(x), round(y))
                if not self._position_synced or target != self.position:
                    self.move(x, y)
            px, py = self.position
            for _ in range(abs(ticks)):
                self._mouse("mouseWheel", px, py, deltaX=0, deltaY=step)

    def drag_to(self, start, end, duration):
        with self.lock:
            self.move(*start)
            steps = max(1, math.ceil(duration * 45))
            began = time.monotonic()
            for i in range(1, steps + 1):
                t = i / steps
                time.sleep(max(0, began + t * duration - time.monotonic()))
                self.move(*(round(a + (b - a) * t) for a, b in zip(start, end, strict=True)))

    def swipe(self, from_x, from_y, to_x, to_y, duration, settle_time=0):
        with self.lock:
            self.mouse_down(from_x, from_y)
            try:
                self.drag_to((from_x, from_y), (to_x, to_y), duration / 1000)
                time.sleep(settle_time)
            finally:
                self.mouse_up()

    def _recenter_camera(self):
        # The streamed PC client releases movement when its Alt cursor opens.
        ticket = object()
        with self.lock:
            movement = []
            for key, target in self._targets.items():
                code = key_fields(target)[1]
                if key in ("w", "a", "s", "d") and code not in self._releasing_keys:
                    movement.append((key, target, self.key_deadlines.get(code), self._route_checks.get(code)))
            for key, _, _, _ in movement:
                self.send_key_up(key)
                self._suspended[key] = ticket
            own_alt = "alt" not in self._targets and not (self._modifiers(self.keys) & 1)
            if own_alt:
                self.send_key_down("alt")
        try:
            time.sleep(0.18)
            self.move(960, 540)
            time.sleep(0.15)
        finally:
            if own_alt:
                self.send_key_up("alt")
        time.sleep(0.12)
        with self.lock:
            for key, target, expires, can_move in movement:
                if self._suspended.get(key) is ticket:
                    del self._suspended[key]
                    if expires is None or time.monotonic() < expires:
                        self._press_key(key, expires, can_move=can_move, target=target)

    def delta(self, dx, dy, steps, delay):
        steps = max(1, steps, math.ceil(max(abs(dx), abs(dy)) / 450))
        for i in range(1, steps + 1):
            sx = round(dx * i / steps) - round(dx * (i - 1) / steps)
            sy = round(dy * i / steps) - round(dy * (i - 1) / steps)
            x, y = self.position
            if not (0 <= x + sx < 1920 and 0 <= y + sy < 1080):
                self._recenter_camera()
                x, y = self.position
            self.move(x + sx, y + sy)
            time.sleep(delay)
        return True

    def release_inputs(self):
        with self.lock:
            self._call("release")
            self._clear_inputs()

    def _clear_inputs(self):
        self.keys.clear()
        self._targets.clear()
        self.key_deadlines.clear()
        self._route_checks.clear()
        self._suspended.clear()
        self._releasing_keys.clear()
        self.buttons.clear()
        self._releasing_buttons.clear()
        self._position_synced = False
        self._park_after_release = False

    def on_destroy(self):
        with self.lock:
            if self.capture and self.capture.session.connected():
                try:
                    self.release_inputs()
                except ConnectionError:
                    self._clear_inputs()
            else:
                self._clear_inputs()
