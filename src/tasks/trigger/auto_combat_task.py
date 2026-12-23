"""检测进入战斗后自动战斗，并按物理技能键强制启动/维持战斗状态。"""

from __future__ import annotations

import threading

import win32con
import win32gui
from ok import Handler, Logger, TaskDisabledException, TriggerTask
from ok.task.exceptions import FinishedException
from pynput import keyboard

from src.combat import Combat
from src.combat.flash_defense import (
    DEFAULT_FLASH_SAMPLE_HZ,
    FLASH_DODGE_ENABLED,
    FLASH_DODGE_KEY,
    FLASH_KEY_DEFAULTS,
    FLASH_PARRY_ENABLED,
    FLASH_PARRY_KEY,
    FLASH_SAMPLE_HZ,
    MAX_FLASH_SAMPLE_HZ,
    FlashDefenseSettings,
    register_flash_settings_provider,
)
from src.combat.flash_response import FlashSignal
from src.core.base_game_task import BaseGameTask
from src.core.config_migration import FLASH_MIGRATION_KEY, FLASH_MIGRATION_VERSION, migrate_flash_defense_config
from src.icons import Icons
from src.patches.native_background import native_background_paused
from src.super_queue.shiny import background_blocked
from src.tasks.trigger.combat_disable_link import register_combat_task
from src.tasks.trigger.star_link_state import is_star_link_visible

logger = Logger.get_logger(__name__)

RED_THRESHOLD = "红条灵敏度 (%)"
BAR_FILL = "红条填充要求 (%)"
DETECT_TIMER = "启用倒计时检测"
FORCE_ON_KEY = "按 E/R 强制进入战斗"
EXIT_RED_THRESHOLD = "脱战红条灵敏度 (%)"
EXIT_BAR_FILL = "脱战红条填充要求 (%)"

# 各证据配置项缺省值：入战从严，脱战从宽。
_EVIDENCE_DEFAULTS = {RED_THRESHOLD: 100, BAR_FILL: 55, EXIT_RED_THRESHOLD: 70, EXIT_BAR_FILL: 55}

# 按下技能键后维持战斗判定的时长。技能演出常遮住 HUD，超过它仍无 HUD 才认为脱战。
FORCE_SECONDS = 3.0

# 物理按键：E / R。
SKILL_VKS = (ord("E"), ord("R"))
INJECTED = win32con.LLKHF_INJECTED | win32con.LLKHF_LOWER_IL_INJECTED
KEY_DOWN = (win32con.WM_KEYDOWN, win32con.WM_SYSKEYDOWN)
FORCE_POLL_INTERVAL = 0.05  # 秒：禁用态需要常驻泵消费按键，run() 此时不会执行


class _SkillKeyListener:
    """监听物理 E/R 按下，通知任务强制进入战斗状态（必要时先启用任务）。不拦截按键。

    同时持有一个常驻 Handler 泵：任务禁用时 run() 不执行，靠它消费按键并以
    enable() 启动自动战斗；启用后 run()/Combat.poll_force_request 也会消费。
    """

    def __init__(self, task: AutoCombatTask):
        self.task = task
        self.listener = keyboard.Listener(win32_event_filter=self._filter)
        self._handler = Handler(task.executor.exit_event, name="auto-combat-force-key", daemon=True)
        self._closed = False

    def start(self) -> None:
        self.listener.start()
        self.listener.wait()
        self._handler.post(self._pump, delay=FORCE_POLL_INTERVAL)

    def stop(self) -> None:
        self._closed = True
        try:
            self.listener.stop()
        except Exception:
            logger.exception("停止自动战斗技能键监听失败")
        finally:
            # 不 join：_sync_listener 持锁调用 stop()，而泵线程可能在 enable() 里等这把锁。
            self._handler.stop()

    def _filter(self, msg: int, data) -> bool:
        """始终返回 False 让按键照常透传给游戏，只读取事件。"""
        try:
            if data.flags & INJECTED or msg not in KEY_DOWN or data.vkCode not in SKILL_VKS:
                return False
            if self._closed or not self.task.can_force_combat():
                return False
            self.task.mark_skill_key()
        except Exception:
            logger.exception("处理自动战斗技能键失败")
        return False

    def _pump(self) -> None:
        """常驻泵：把挂起的按键请求交给任务线程侧逻辑处理。"""
        if self._closed or native_background_paused(self.task.executor):
            return
        try:
            self.task._consume_skill_key()
        except Exception:
            logger.exception("处理自动战斗强制按键失败")
        finally:
            if not self._closed and not native_background_paused(self.task.executor):
                self._handler.post(self._pump, delay=FORCE_POLL_INTERVAL)


class AutoCombatTask(BaseGameTask, TriggerTask):
    view_config_while_running = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("自动战斗")
        self.description = self.tr("检测到进入战斗时自动战斗。")
        self.icon = Icons.Trigger
        self.default_config.update(
            {
                FLASH_MIGRATION_KEY: FLASH_MIGRATION_VERSION,
                FLASH_DODGE_ENABLED: False,
                FLASH_PARRY_ENABLED: False,
                FLASH_SAMPLE_HZ: DEFAULT_FLASH_SAMPLE_HZ,
                **FLASH_KEY_DEFAULTS,
                RED_THRESHOLD: 100,
                BAR_FILL: 55,
                DETECT_TIMER: True,
                FORCE_ON_KEY: False,
                EXIT_RED_THRESHOLD: 70,
                EXIT_BAR_FILL: 55,
            }
        )
        self.config_description.update(
            {
                FLASH_DODGE_ENABLED: self.tr("检测到红光招式提示时自动按下闪避键。"),
                FLASH_PARRY_ENABLED: self.tr("检测到黄光招式提示时自动按下弹反键。"),
                FLASH_SAMPLE_HZ: self.tr("闪光采样的目标帧率，实际帧率取决于游戏和截图方式。"),
                RED_THRESHOLD: self.tr(
                    "红条检测灵敏度百分比。数值越高，要求红色越纯，可减少场景红色特效造成的误触发；100 为原设定。"
                ),
                BAR_FILL: self.tr(
                    "入战判定时血条色带需要横贯的比例百分比。数值越高，越能排除零散红色像素；55 为原设定。"
                ),
                DETECT_TIMER: self.tr("关闭后不再通过战斗倒计时数字进入战斗，可减少倒计时残留画面导致的误触发。"),
                FORCE_ON_KEY: self.tr(
                    "默认关闭。开启后，按下 E/R 任一技能键会强制进入自动战斗："
                    "任务未启用时会先自动启用，并在技能演出遮挡 HUD 期间保持战斗状态。"
                    "注意这会在你没主动开启任务时也接管按键。"
                ),
                EXIT_RED_THRESHOLD: self.tr(
                    "脱战判定时红条检测灵敏度。数值越低越宽松，血条更暗淡也算仍在战斗；70 为默认，调到 100 与入战同样严格。"
                ),
                EXIT_BAR_FILL: self.tr(
                    "脱战判定时血条色带需要横贯的比例百分比。低于 55 可能把角色特效误判成血条，不建议调低；55 为默认。"
                ),
            }
        )
        for key in FLASH_KEY_DEFAULTS:
            self.config_description[key] = self.tr(
                "游戏改键时填写对应键名。鼠标键用 mouse_left、mouse_right 或 mouse_middle。"
            )
        self.config_type.update(
            {
                FLASH_SAMPLE_HZ: {"min": 1, "max": MAX_FLASH_SAMPLE_HZ, "step": 1},
                RED_THRESHOLD: {"min": 50, "max": 200, "step": 5},
                BAR_FILL: {"min": 10, "max": 100, "step": 1},
                EXIT_RED_THRESHOLD: {"min": 30, "max": 200, "step": 5},
                EXIT_BAR_FILL: {"min": 30, "max": 100, "step": 1},
            }
        )
        self.combat = Combat(
            self,
            battle_visible=self._battle_evidence,
            keep_battle_visible=self._keep_evidence,
            flash_settings=self._flash_settings,
            auto_lock_by_default=True,
        )
        # 战斗中按下的 E/R 由此轮询消费，直接刷新当前这场战斗的强制窗口。
        self.combat.poll_force_request = self._consume_skill_key
        self.trigger_interval = 1
        self._retry_at = 0.0
        self._error_delay = 1.0
        self._lifecycle_lock = threading.Lock()
        self._listener: _SkillKeyListener | None = None
        self._destroyed = False
        # 键盘线程只置标志；强制窗口由任务线程消费，避免跨线程调用 active_time()。
        self._skill_key_lock = threading.Lock()
        self._skill_key_pressed = False
        # 长按 Shift 闪避期间抑制 E/R：战斗自己发的技能键不得把刚关掉的自动战斗拉回来。
        self._suppressed_by_sprint = False

    def mark_skill_key(self):
        """键盘监听线程调用：记录一次 E/R 按下，等待任务线程处理。"""
        with self._skill_key_lock:
            if not native_background_paused(self.executor):
                self._skill_key_pressed = True

    def set_sprint_suppression(self, suppressed: bool):
        """长按 Shift 开始/结束时调用：抑制或恢复 E/R 强制启动。"""
        self._suppressed_by_sprint = bool(suppressed)

    def _consume_skill_key(self):
        """任务线程调用：未启用时先启用自动战斗，再开强制战斗窗口。

        enable() 会触发 _sync_listener()，因此必须在释放 _skill_key_lock 后调用；
        且 enable() 本身不消费按键，无需担心重入时丢失标志。
        """
        with self._skill_key_lock:
            if not self._skill_key_pressed:
                return
            self._skill_key_pressed = False
        if (
            self._suppressed_by_sprint
            or native_background_paused(self.executor)
            or getattr(getattr(self.executor, "current_task", None), "owns_game", False) is True
            or background_blocked(self, dangerous=True)
        ):
            return  # Shift 闪避期间完全忽略 E/R，避免刚关闭就被战斗自己的技能键复活
        if not self.enabled and not self._destroyed and not self.executor.exit_event.is_set():
            self.enable()
        self.combat.request_combat(FORCE_SECONDS)

    def _battle_evidence(self):
        """入战证据：按入战阈值判断画面上是否出现战斗信号。"""
        return self._evidence(RED_THRESHOLD, BAR_FILL)

    def _keep_evidence(self):
        """脱战证据：按更宽松的脱战阈值判断血条是否仍存在。"""
        return self._evidence(EXIT_RED_THRESHOLD, EXIT_BAR_FILL)

    def _evidence(self, red_key: str, fill_key: str):
        from src.image.combat_hud import battle_visible

        config = self.config or self.default_config
        fill = config.get(fill_key)
        red = config.get(red_key)
        fill_val = float(fill) if isinstance(fill, (int, float, str)) else float(_EVIDENCE_DEFAULTS[fill_key])
        red_val = float(red) if isinstance(red, (int, float, str)) else float(_EVIDENCE_DEFAULTS[red_key])
        return battle_visible(
            self.frame,
            bar_threshold=max(0.0, min(1.0, fill_val / 100)),
            red_threshold=max(0.1, red_val / 100),
            detect_timer=bool(config.get(DETECT_TIMER, True)),
        )

    def force_disable(self):
        """彻底关闭自动战斗：等效 UI 禁用，并清掉所有挂起/强制状态。

        供其他任务（如长按 Shift 连续闪避）联动调用。先清本项目自有的状态，
        再走框架 disable()，后者会让正在跑的 combat_once() 触发 TaskDisabledException
        并在 Combat 内 reset_combat_state()。

        同时置位 Shift 抑制：否则正在打的那场战斗自己发的 E/R 技能键，
        会在下一次取帧前把刚关闭的自动战斗重新 enable()。
        """
        if native_background_paused(self.executor):
            return
        self._suppressed_by_sprint = True
        with self._skill_key_lock:
            self._skill_key_pressed = False
        self.combat.clear_force_combat()
        self.disable()

    def force_on_key_enabled(self) -> bool:
        return bool((self.config or self.default_config).get(FORCE_ON_KEY, False))

    def can_force_combat(self) -> bool:
        """只要快捷键开关开启、未暂停且游戏窗口在前台就响应技能键。

        任务未启用时也响应：按 E/R 会由任务线程执行 enable() 强制启动自动战斗。
        """
        executor = self.executor
        window = getattr(executor.device_manager, "hwnd_window", None)
        hwnd = getattr(window, "hwnd", None)
        return bool(
            self.force_on_key_enabled()
            and not native_background_paused(executor)
            and getattr(getattr(executor, "current_task", None), "owns_game", False) is not True
            and not background_blocked(self, dangerous=True)
            and not self._suppressed_by_sprint  # Shift 闪避期间不记录按键
            and not is_star_link_visible()  # 星结界面时 E 交给星结开关，避免同一次按键触发两套逻辑
            and not self._destroyed
            and not self.paused
            and not executor.paused
            and not executor.exit_event.is_set()
            and hwnd
            and win32gui.GetForegroundWindow() == hwnd
        )

    def _sync_listener(self) -> None:
        # 测试用的假 executor 可能给普通 threading.Event，无法绑定 Handler，
        # 此时跳过常驻监听（真实运行用的是 ok 的 ExitEvent）。
        exit_event = getattr(getattr(self, "executor", None), "exit_event", None)
        if exit_event is None or not hasattr(exit_event, "bind_stop"):
            return
        with self._lifecycle_lock:
            # 不把 self.enabled 当前提：任务禁用时同样要能收到 E/R 来强制启动。
            enabled = (
                self.force_on_key_enabled()
                and not native_background_paused(self.executor)
                and not self._destroyed
                and not exit_event.is_set()
            )
            if self._listener:
                if enabled and self._listener.listener.is_alive():
                    return
                try:
                    self._listener.stop()
                finally:
                    self._listener = None
            if enabled:
                listener = _SkillKeyListener(self)
                try:
                    listener.start()
                except Exception:
                    # 可选快捷键启动失败时降级为纯 HUD 检测，不能阻断核心自动战斗。
                    listener.stop()
                    logger.exception("自动战斗 E/R 监听启动失败，已降级为纯 HUD 检测")
                    self._listener = None
                else:
                    self._listener = listener

    def sync_background(self):
        self._sync_listener()
        if native_background_paused(self.executor):
            with self._skill_key_lock:
                self._skill_key_pressed = False
            self._suppressed_by_sprint = False
            self.combat.clear_force_combat()
            self.combat.stop_flash_monitor()

    def load_config(self):
        migrate_flash_defense_config()
        super().load_config()

    def _flash_settings(self) -> FlashDefenseSettings:
        options = self.config or self.default_config
        sample_hz = options.get(FLASH_SAMPLE_HZ)
        dodge_key = options.get(FLASH_DODGE_KEY)
        parry_key = options.get(FLASH_PARRY_KEY)
        try:
            hz_val = int(sample_hz) if isinstance(sample_hz, (int, float, str)) else DEFAULT_FLASH_SAMPLE_HZ
        except (TypeError, ValueError):
            hz_val = DEFAULT_FLASH_SAMPLE_HZ
        dodge = bool(options.get(FLASH_DODGE_ENABLED, False))
        parry = bool(options.get(FLASH_PARRY_ENABLED, False))
        return FlashDefenseSettings(
            enabled=dodge or parry,
            dodge_enabled=dodge,
            parry_enabled=parry,
            sample_hz=max(1, min(MAX_FLASH_SAMPLE_HZ, hz_val)),
            dodge_key=dodge_key if isinstance(dodge_key, str) else FLASH_KEY_DEFAULTS[FLASH_DODGE_KEY],
            parry_key=parry_key if isinstance(parry_key, str) else FLASH_KEY_DEFAULTS[FLASH_PARRY_KEY],
        )

    def send_flash_signal(self, signal: FlashSignal) -> bool:
        return self.combat.send_flash_signal(signal)

    def run(self):
        if background_blocked(self, dangerous=True):
            with self._skill_key_lock:
                self._skill_key_pressed = False
            self.combat.clear_force_combat()
            return
        if self.active_time() < self._retry_at:
            return
        try:
            self._sync_listener()
            self._consume_skill_key()
            self.combat.combat_once(raise_if_not_found=False)
        except (TaskDisabledException, FinishedException):
            raise
        except Exception:
            if self.hwnd is None or not self.hwnd.exists:
                raise
            # TriggerTask 交回执行器，不能在这里睡眠占住其他任务。
            self.combat.reset_combat_state("auto combat recovery")
            self._retry_at = self.active_time() + self._error_delay
            logger.exception(f"Auto combat will retry in {self._error_delay:g}s")
            self._error_delay = min(30.0, self._error_delay * 2)
        else:
            self._error_delay = 1.0

    def on_create(self):
        super().on_create()
        register_combat_task(self)
        register_flash_settings_provider(self._flash_settings)
        self._sync_listener()

    def enable(self):
        self._retry_at = 0.0
        self._error_delay = 1.0
        super().enable()
        self._sync_listener()

    def disable(self):
        super().disable()
        self.combat.stop_flash_monitor()
        self._sync_listener()

    def on_destroy(self):
        self._destroyed = True
        register_combat_task(None)
        register_flash_settings_provider(None)
        self.combat.stop_flash_monitor()
        self._sync_listener()
        super().on_destroy()
