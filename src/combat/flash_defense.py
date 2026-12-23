from __future__ import annotations

import threading
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from math import isfinite
from typing import TYPE_CHECKING

import win32gui
from ok import TriggerTask
from ok.task.exceptions import HotkeyConfigException

from src.combat.combat_events import CombatEvent, InterruptKind
from src.combat.flash_response import FlashDefenseMonitor, FlashResponse
from src.image.combat_flash import read_combat_flash
from src.interaction.child_session import GameChildSessionInteraction, is_child_session_window
from src.interaction.cloud_game import CloudInteraction
from src.interaction.game_interaction import GameInteraction
from src.interaction.key import InputReleaseError, release_held_input
from src.interaction.mouse import InputFocusError
from src.patches.native_background import native_background_paused
from src.super_queue.shiny import background_blocked

if TYPE_CHECKING:
    from src.combat.combat import Combat

FLASH_SAMPLE_HZ = "闪光采样频率（Hz）"
FLASH_DEFENSE = "自动闪避与弹反"
FLASH_DODGE_ENABLED = "启用红光闪避"
FLASH_PARRY_ENABLED = "启用黄光弹反"
FLASH_DODGE_KEY = "红光闪避键"
FLASH_PARRY_KEY = "黄光弹反键"
FLASH_KEY_DEFAULTS = {FLASH_DODGE_KEY: "lshift", FLASH_PARRY_KEY: "mouse_right"}
MOUSE_BUTTONS = {"mouse_left": "left", "mouse_right": "right", "mouse_middle": "middle"}
DEFAULT_FLASH_SAMPLE_HZ = 60
MAX_FLASH_SAMPLE_HZ = 120
FLASH_TAP_DURATION = 0.08
FLASH_INPUT_TIMEOUT = 0.25


@dataclass(frozen=True)
class FlashDefenseSettings:
    enabled: bool = False
    dodge_enabled: bool = True
    parry_enabled: bool = True
    sample_hz: int = DEFAULT_FLASH_SAMPLE_HZ
    dodge_key: str = FLASH_KEY_DEFAULTS[FLASH_DODGE_KEY]
    parry_key: str = FLASH_KEY_DEFAULTS[FLASH_PARRY_KEY]


_provider_lock = threading.Lock()
_flash_settings_provider: Callable[[], FlashDefenseSettings] | None = None


def register_flash_settings_provider(provider: Callable[[], FlashDefenseSettings] | None) -> None:
    """自动战斗任务提供托管战斗共用的开关和键位。"""
    global _flash_settings_provider
    with _provider_lock:
        _flash_settings_provider = provider


def get_flash_defense_settings() -> FlashDefenseSettings:
    """供委托、活动和路线的 Combat 读取设置，无任务提供时默认关闭。"""
    with _provider_lock:
        provider = _flash_settings_provider
    return FlashDefenseSettings() if provider is None else provider()


class CombatFlashDefense:
    """用当前战斗宿主的截图和输入执行调度器选中的闪光防御。"""

    def __init__(self, combat: Combat, settings: FlashDefenseSettings) -> None:
        self.combat = combat
        self.task = combat.task
        self.settings = settings
        self._last_capture = None

    def _flash_key(self, color: str) -> str:
        option = FLASH_DODGE_KEY if color == "red" else FLASH_PARRY_KEY
        configured = self.settings.dodge_key if color == "red" else self.settings.parry_key
        key = configured.strip().lower() or FLASH_KEY_DEFAULTS[option]
        if key in MOUSE_BUTTONS:
            return key
        if key in ("mouse4", "mouse5", "xbutton1", "xbutton2"):
            raise HotkeyConfigException(key)
        return self.task.validate_key(key)

    def _is_game_foreground(self) -> bool:
        interaction = self.task.executor.interaction
        window = getattr(interaction, "hwnd_window", None)
        if window is not None and is_child_session_window(window):
            return bool(window.exists and window.is_foreground())
        foreground = win32gui.GetForegroundWindow()
        return bool(window and foreground and foreground in (window.hwnd, getattr(window, "top_hwnd", None)))

    def _input_cancelled(self) -> bool:
        executor = self.task.executor
        exit_event = getattr(executor, "exit_event", None)
        return (
            native_background_paused(executor)
            or getattr(self.task, "paused", False)
            or getattr(executor, "paused", False)
            or (exit_event is not None and exit_event.is_set())
            or (getattr(executor, "current_task", None) is self.task and not getattr(self.task, "enabled", True))
        )

    def _send_flash_key(self, key: str, wait: Callable[[float], object]) -> bool:
        if "send_key" in self.task.__dict__:
            return self.task.send_key(key, down_time=FLASH_TAP_DURATION, after_sleep=0) is not False
        interaction = getattr(self.task.executor, "interaction", None)
        if interaction is not None and hasattr(interaction, "send_key_down") and hasattr(interaction, "send_key_up"):
            kwargs = {"activate": False} if isinstance(interaction, GameInteraction) else {}
            if interaction.send_key_down(key, **kwargs) is False:
                return False
            try:
                wait(FLASH_TAP_DURATION)
            finally:
                release_held_input(interaction, key)
            return True
        return self.task.send_key(key, down_time=FLASH_TAP_DURATION, after_sleep=0) is not False

    def _send_flash_input(self, key: str, monitor: FlashDefenseMonitor | None, timeout: float) -> bool:
        interaction = self.task.executor.interaction
        capture = getattr(self.task.executor, "method", None)
        button = MOUSE_BUTTONS.get(key)
        wait = time.sleep if monitor is None else monitor.wait_until_stopped

        def cancelled() -> bool:
            # 云端浏览器线程也会调用，不能在这里获取输入锁或查询窗口。
            return (
                not self._is_current_monitor(monitor)
                or not self.combat.state.active
                or self.task.executor.interaction is not interaction
                or getattr(self.task.executor, "method", None) is not capture
                or self._input_cancelled()
            )

        try:
            if isinstance(interaction, GameChildSessionInteraction):
                return interaction.tap_flash_control(key, button, FLASH_TAP_DURATION, timeout, cancelled=cancelled)
            if isinstance(interaction, CloudInteraction):
                # A confirmed press triggers the event even if the browser is still releasing it.
                return interaction.tap_flash_control(
                    key, button, FLASH_TAP_DURATION, timeout, wait, cancelled=cancelled
                )
            if button is None:
                return self._send_flash_key(key, wait)
            if isinstance(interaction, GameInteraction):
                if interaction.mouse_down(key=button, activate=False) is False:
                    return False
                try:
                    wait(FLASH_TAP_DURATION)
                finally:
                    release_held_input(interaction, button, mouse=True)
                return True
            return interaction.click(key=button, down_time=FLASH_TAP_DURATION) is not False
        except (InputFocusError, InputReleaseError, TimeoutError):
            return False

    def _capture_flash_frame(self, monitor: FlashDefenseMonitor | None = None):
        from src.combat.combat import CombatScene

        executor = self.task.executor
        if self._input_cancelled() or not self._is_current_monitor(monitor):
            return None
        can_capture = getattr(executor, "can_capture", None)
        if callable(can_capture) and not can_capture():
            return None
        method = getattr(executor, "method", None)
        if method is None:
            # 只有不提供采集接口的宿主由外部逐帧推送。采集失败时不能重放上次的提示。
            return getattr(executor, "_frame", None) if can_capture is None else None
        frame = method.get_frame(busy_wait=0)
        if frame is None:
            return None
        # 卡帧时 WebRTC 和 WGC 可能为同一次采集反复返回新数组。
        stamp = getattr(method, "stream_frame_id", None)
        if not isinstance(stamp, tuple) or len(stamp) != 2 or stamp[1] is None:
            stamp = getattr(method, "frame_timestamp", None)
            if not isinstance(stamp, (int, float)) or not isfinite(stamp) or stamp <= 0:
                stamp = None
        with self.combat.flash_monitor_lock:
            if not self._is_current_monitor(monitor) or self._input_cancelled() or executor.method is not method:
                return None
            if stamp is not None:
                if self._last_capture == (id(method), stamp):
                    return None
                self._last_capture = (id(method), stamp)
            executor._frame = frame
            scene = getattr(executor, "scene", None)
            if isinstance(scene, CombatScene):
                scene.checked.discard(self.combat)
        return frame

    def _can_run_flash_monitor(self) -> bool:
        if not self.combat.state.active or self._input_cancelled():
            return False
        executor = self.task.executor
        current = getattr(executor, "current_task", None)
        # 托管任务按队列的目的地和动作风险检查，后台触发任务没有已知目的地。
        if isinstance(self.task, TriggerTask) and (
            getattr(current, "owns_game", False) is True or background_blocked(self.task, dangerous=True)
        ):
            return False
        if self.combat.is_interrupt_blocked(InterruptKind.FRAME_ACTION):
            return False
        # 云端输入只发给绑定的串流，允许专用浏览器最小化。
        interaction = executor.interaction
        if isinstance(interaction, CloudInteraction):
            capture = interaction.capture
            return capture is not None and getattr(executor, "method", capture) is capture and capture.connected()
        # 子会话只在远端按下前检查窗口，避免本地等待无超时的前台查询。
        return isinstance(interaction, GameChildSessionInteraction) or self._is_game_foreground()

    def _is_current_monitor(self, monitor: FlashDefenseMonitor | None) -> bool:
        return monitor is None or (not monitor.is_stopped and self.combat.flash_monitor is monitor)

    def _execute_flash_defense(self, color: str, *, monitor: FlashDefenseMonitor | None = None) -> bool:
        # 保护状态和前台复核也可能等待远端响应，共用本次输入的有效期。
        deadline = time.monotonic() + FLASH_INPUT_TIMEOUT
        input_lock = self.combat.input_lock
        if not input_lock.acquire(blocking=monitor is None):
            return False
        try:
            if not self._is_current_monitor(monitor):
                return False
            if not self._can_run_flash_monitor():
                return False
            try:
                key = self._flash_key(color)
            except HotkeyConfigException as error:
                self.task.log_warning(str(error))
                return False
            source_index = self.combat.state.current_index
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self._is_current_monitor(monitor):
                return False
            if not self._send_flash_input(key, monitor, remaining):
                return False
            try:
                with self.combat.flash_monitor_lock:
                    if not self._is_current_monitor(monitor) or not self.combat.state.active:
                        return False
                    self.combat.on_flash_defense_sent(color)
                    event_timestamp = (
                        self.combat.state.clock.now
                        if self.combat.state.policy.track_timers
                        else self.combat.task.active_time()
                    )
                    self.combat.state.events.emit(
                        CombatEvent(
                            name=f"combat.flash_{color}",
                            source_index=source_index,
                            timestamp=event_timestamp,
                            payload={"color": color, "key": key},
                        )
                    )
                self.task.log_info(f"Combat flash: {color}, input: {key}")
            except Exception as exc:
                self.task.log_warning(f"Flash defense post-send logging error: {exc}")
        finally:
            input_lock.release()
        return True

    def _make_monitor(self) -> FlashDefenseMonitor:
        sample_hz = max(1, min(MAX_FLASH_SAMPLE_HZ, self.settings.sample_hz))

        def detect(frame):
            allow_red, allow_yellow = monitor.allowed_colors
            return read_combat_flash(frame, allow_red=allow_red, allow_yellow=allow_yellow)

        monitor = FlashDefenseMonitor(
            FlashResponse(sample_hz),
            get_frame=lambda: self._capture_flash_frame(monitor),
            get_time=self.task.active_time,
            detect=detect,
            on_flash=lambda color: self._execute_flash_defense(color, monitor=monitor),
            can_run=self._can_run_flash_monitor,
            on_error=lambda error: self.task.log_warning(f"Flash defense monitor error: {error}"),
        )
        return monitor

    def start(self, *, dodge: bool, parry: bool) -> FlashDefenseMonitor:
        monitor = self._make_monitor()
        monitor.set_mode(allow_red=dodge, allow_yellow=parry)
        with self.combat.flash_monitor_lock:
            if self.combat.state.active and self.combat.flash_monitor is None:
                self.combat.flash_monitor = monitor
                try:
                    monitor.start()
                except Exception:
                    self.combat.flash_monitor = None
                    monitor.stop(timeout=0)
                    raise
        return monitor

    @contextmanager
    def running(self, *, dodge: bool, parry: bool):
        monitor = self.start(dodge=dodge, parry=parry)
        try:
            yield
        finally:
            with self.combat.flash_monitor_lock:
                if self.combat.flash_monitor is monitor:
                    self.combat.flash_monitor = None
                monitor.stop(timeout=0)
