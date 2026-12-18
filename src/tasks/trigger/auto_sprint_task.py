"""长按物理 Shift 时，按队伍顺序切人并冲刺。"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from functools import partial
from time import monotonic
from typing import ClassVar

import win32con
import win32gui
from ok import Handler, Logger, TriggerTask
from pynput import keyboard
from pynput.keyboard import Controller, Key

from src.core.base_game_task import BaseGameTask
from src.icons import Icons
from src.interaction.game_interaction import keyboard_key
from src.interaction.key_mapping import key_mapping
from src.patches.native_background import native_background_paused
from src.super_queue.shiny import background_blocked
from src.tasks.trigger.combat_disable_link import disable_combat_on_sprint, set_sprint_suppression

logger = Logger.get_logger(__name__)

CHAR_COUNT_CONFIG_KEY = "快速奔跑角色数量"
MAX_CHAR_COUNT = 3
DEFAULT_CHAR_COUNT = 2
HOLD_SECONDS = 0.5
SPRINT_GAP = "Shift 连按间隔 (ms)"
SWITCH_GAP = "切换角色间隔 (ms)"
SPRINT_AFTER_SWITCH_KEY = "切人后首次冲刺延迟 (ms)"
DISABLE_COMBAT_ON_HOLD = "长按 Shift 时关闭自动战斗"
INTERVALS = {
    SPRINT_GAP: (150, 50, 10000),
    SWITCH_GAP: (1000, 300, 10000),
    SPRINT_AFTER_SWITCH_KEY: (250, 50, 2000),
}
KEY_DOWN_SECONDS = 0.02

KEY_DOWN = (win32con.WM_KEYDOWN, win32con.WM_SYSKEYDOWN)
KEY_UP = (win32con.WM_KEYUP, win32con.WM_SYSKEYUP)
SHIFT_VKS = (win32con.VK_SHIFT, win32con.VK_LSHIFT, win32con.VK_RSHIFT)
INJECTED = win32con.LLKHF_INJECTED | win32con.LLKHF_LOWER_IL_INJECTED


@dataclass
class _ShiftHold:
    """每次长按独享取消信号和节奏，旧回调无法继续下一次长按。"""

    released: threading.Event = field(default_factory=threading.Event)
    # None 表示尚未接管。集合里的键已补发抬起，或其首次按下已被拦截。
    owned_shifts: set[Key] | None = None
    slot_index: int = 0
    switch_at: float = 0.0
    sprint_at: float = 0.0

    def next_at(self, count: int) -> float:
        return min(self.switch_at, self.sprint_at) if count > 1 else self.sprint_at

    def next_key(
        self, count: int, now: float, sprint_interval: float, switch_interval: float, after_switch: float
    ) -> str:
        if count > 1 and self.switch_at <= self.sprint_at:
            slot = self.slot_index % count
            self.slot_index = slot + 1
            self.switch_at = now + switch_interval
            self.sprint_at = now + after_switch
            return str(slot + 1)
        if count > 1:
            # 调度延迟时保留冲刺到下一次切人的间距，避免集中补发过期动作。
            self.switch_at += now - self.sprint_at
        self.sprint_at = now + sprint_interval
        return "shift"


class _SprintInput:
    """钩子接收物理 Shift，单个 Handler 按时间顺序发送按键。"""

    def __init__(self, task: AutoSprintTask):
        self.task = task
        self._lock = threading.Lock()
        self._held_shifts: set[Key] = set()
        self._hold: _ShiftHold | None = None
        self._closed = False
        self._keyboard = Controller()
        self.listener = keyboard.Listener(win32_event_filter=self._filter)
        self._handler = Handler(task.executor.exit_event, name="auto-sprint", daemon=True)

    def start(self) -> None:
        self.listener.start()
        self.listener.wait()

    def stop(self) -> None:
        with self._lock:
            self._closed = True
            if self._hold:
                self._hold.released.set()
            self._hold = None
            self._held_shifts.clear()
        try:
            self.listener.stop()
        except Exception:
            logger.exception("停止自动冲刺键盘监听失败")
        finally:
            self._handler.stop()
            self._handler.join()

    def _filter(self, msg: int, data) -> bool:
        """返回 False 跳过 pynput 的字符翻译，系统事件仅由 suppress_event 拦截。"""
        if data.flags & INJECTED or data.vkCode not in SHIFT_VKS:
            return False
        down = msg in KEY_DOWN
        if not down and msg not in KEY_UP:
            return False
        right = data.vkCode == win32con.VK_RSHIFT or (data.vkCode == win32con.VK_SHIFT and data.scanCode == 0x36)
        key = Key.shift_r if right else Key.shift_l
        with self._lock:
            if self._closed:
                return False
            allowed = self.task.can_sprint()
            hold = self._hold
            if hold and not allowed:
                hold.released.set()
            suppress = hold is not None and hold.owned_shifts is not None and not hold.released.is_set()
            if down:
                if not self._held_shifts and allowed:
                    self._hold = _ShiftHold()
                    self._handler.post(partial(self._step, self._hold), delay=HOLD_SECONDS)
                elif suppress and key not in self._held_shifts:
                    hold.owned_shifts.add(key)
                self._held_shifts.add(key)
            else:
                suppress = suppress and key in hold.owned_shifts
                self._held_shifts.discard(key)
                if not self._held_shifts and hold:
                    hold.released.set()
                    self._hold = None
                    # 全部 Shift 已松开：恢复自动战斗的 E/R 强制启动。
                    set_sprint_suppression(False)
        if suppress:
            self.listener.suppress_event()
        return False

    def _can_send(self, hold: _ShiftHold) -> bool:
        if not hold.released.is_set() and self.listener.is_alive() and self.task.can_sprint():
            return True
        hold.released.set()
        return False

    def _step(self, hold: _ShiftHold) -> None:
        try:
            with self._lock:
                if not self._can_send(hold):
                    return
                shifts = ()
                first_step = hold.owned_shifts is None
                if first_step:
                    shifts = tuple(self._held_shifts)
                    hold.owned_shifts = set()
            # 长按 Shift 真正生效的那一刻，按需彻底关闭自动战斗。
            # 在锁外调用：force_disable 可能触发任务/监听器状态变更。
            if first_step and self.task.disable_combat_on_hold() and self._can_send(hold):
                disable_combat_on_sprint()
            # 原始 Shift 按下已透传。直接配平它，之后只由本次长按生成按键边沿。
            # 发键会回到 Win32 钩子，不能在持锁期间调用 Controller。
            for key in shifts:
                if not self._can_send(hold):
                    return
                self._keyboard.release(key)
                with self._lock:
                    hold.owned_shifts.add(key)

            count = self.task.char_count()
            now = monotonic()
            if now >= hold.next_at(count):
                source = hold.next_key(
                    count,
                    now,
                    self.task.interval_ms(SPRINT_GAP) / 1000,
                    self.task.interval_ms(SWITCH_GAP) / 1000,
                    self.task.sprint_after_switch(),
                )
                if not self._can_send(hold):
                    return
                key = keyboard_key(key_mapping.resolve(source))
                try:
                    self._keyboard.press(key)
                    hold.released.wait(KEY_DOWN_SECONDS)
                finally:
                    self._keyboard.release(key)
            if not hold.released.is_set():
                delay = max(0.0, hold.next_at(count) - monotonic())
                self._handler.post(partial(self._step, hold), delay=delay)
        except Exception:
            hold.released.set()
            raise  # Handler 记录异常，下一次按住 Shift 可重新开始。


class AutoSprintTask(BaseGameTask, TriggerTask):
    needs_frame = False
    config_key_migrations: ClassVar[dict[str, str]] = {"冲刺间隔 (ms)": SPRINT_GAP}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("自动冲刺")
        self.description = self.tr("按住 Shift 半秒后自动冲刺，松开即停止。")
        self.icon = Icons.Trigger
        self.default_config[CHAR_COUNT_CONFIG_KEY] = DEFAULT_CHAR_COUNT
        self.config_type[CHAR_COUNT_CONFIG_KEY] = {"min": 1, "max": MAX_CHAR_COUNT, "step": 1}
        self.config_description[CHAR_COUNT_CONFIG_KEY] = self.tr("1 人时只冲刺，2–3 人时按队伍顺序切人冲刺。")
        for key, (default, low, high) in INTERVALS.items():
            self.default_config[key] = default
            self.config_type[key] = {"min": low, "max": high, "step": 10}
        self.config_description[SPRINT_GAP] = self.tr("连续两次冲刺按键的目标间隔（毫秒）。")
        self.config_description[SWITCH_GAP] = self.tr("连续两次切换角色的目标间隔（毫秒），单人时不生效。")
        self.config_description[SPRINT_AFTER_SWITCH_KEY] = self.tr(
            "切换角色后，等待多久再按第一次 Shift（毫秒）；仅多名角色时生效。"
        )
        self.default_config[DISABLE_COMBAT_ON_HOLD] = False
        self.config_description[DISABLE_COMBAT_ON_HOLD] = self.tr(
            "开启后，长按 Shift 开始连续闪避的那一刻会彻底关闭自动战斗并清除其状态，"
            "避免手动躲技能时自动战斗仍在攻击。关闭则两者互不影响。"
        )
        self.trigger_interval = 1  # 框架仅检查监听器是否存活，冲刺节奏由 Handler 驱动。
        self._lifecycle_lock = threading.Lock()
        self._input: _SprintInput | None = None
        self._destroyed = False

    def char_count(self) -> int:
        count = (self.config or self.default_config).get(CHAR_COUNT_CONFIG_KEY, DEFAULT_CHAR_COUNT)
        return max(1, min(MAX_CHAR_COUNT, count)) if type(count) is int else DEFAULT_CHAR_COUNT

    def interval_ms(self, key: str) -> int:
        default, low, high = INTERVALS[key]
        value = (self.config or self.default_config).get(key, default)
        return max(low, min(high, value)) if type(value) is int else default

    def sprint_after_switch(self) -> float:
        return self.interval_ms(SPRINT_AFTER_SWITCH_KEY) / 1000

    def disable_combat_on_hold(self) -> bool:
        return bool((self.config or self.default_config).get(DISABLE_COMBAT_ON_HOLD, False))

    def load_config(self):
        super().load_config()
        self.config[CHAR_COUNT_CONFIG_KEY] = self.char_count()
        for key in INTERVALS:
            self.config[key] = self.interval_ms(key)

    def can_sprint(self) -> bool:
        executor = self.executor
        window = getattr(executor.device_manager, "hwnd_window", None)
        hwnd = getattr(window, "hwnd", None)
        return bool(
            self.enabled
            and not native_background_paused(executor)
            and not self._destroyed
            and not self.paused
            and not executor.paused
            and not executor.exit_event.is_set()
            and executor.exclusive_owner is None
            and getattr(getattr(executor, "current_task", None), "owns_game", False) is not True
            and not background_blocked(self)
            and executor.interaction is not None
            and hwnd
            and win32gui.GetForegroundWindow() == hwnd
        )

    def sync_background(self):
        with self._lifecycle_lock:
            enabled = (
                self.enabled
                and not native_background_paused(self.executor)
                and not self._destroyed
                and not self.executor.exit_event.is_set()
            )
            if self._input:
                if enabled and self._input.listener.is_alive():
                    return
                try:
                    self._input.stop()
                finally:
                    self._input = None
            if enabled:
                sprint_input = _SprintInput(self)
                try:
                    sprint_input.start()
                except Exception:
                    sprint_input.stop()
                    raise
                self._input = sprint_input

    def run(self):
        self.sync_background()

    def on_create(self):
        super().on_create()
        self.sync_background()

    def enable(self):
        super().enable()
        self.sync_background()

    def disable(self):
        super().disable()
        self.sync_background()

    def on_destroy(self):
        self._destroyed = True
        self.sync_background()
        super().on_destroy()
