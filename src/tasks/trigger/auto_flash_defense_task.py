"""独立自动闪避与弹反触发任务：不依赖自动战斗即可检测红/黄光提示并响应。"""

from __future__ import annotations

import threading

from ok import Logger, TriggerTask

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
    StandaloneFlashDefense,
    register_flash_settings_provider,
)
from src.combat.flash_response import FlashDefenseMonitor, FlashSignal
from src.core.base_game_task import BaseGameTask
from src.core.config_migration import migrate_flash_defense_config
from src.icons import Icons
from src.patches.native_background import native_background_paused

logger = Logger.get_logger(__name__)


class AutoFlashDefenseTask(BaseGameTask, TriggerTask):
    """独立检测敌人红光/黄光招式提示并自动闪避或弹反。"""

    view_config_while_running = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.name = self.tr("自动闪避与弹反")
        self.description = self.tr("独立检测敌人红光/黄光招式提示并自动闪避或弹反，无需开启自动战斗。")
        self.icon = Icons.Trigger
        self.default_config.update(
            {
                FLASH_DODGE_ENABLED: True,
                FLASH_PARRY_ENABLED: True,
                FLASH_SAMPLE_HZ: DEFAULT_FLASH_SAMPLE_HZ,
                **FLASH_KEY_DEFAULTS,
            }
        )
        self.config_type[FLASH_SAMPLE_HZ] = {"min": 1, "max": MAX_FLASH_SAMPLE_HZ, "step": 1}
        self.config_description.update(
            {
                FLASH_DODGE_ENABLED: self.tr("检测到红光招式提示时自动按下闪避键。"),
                FLASH_PARRY_ENABLED: self.tr("检测到黄光招式提示时自动按下弹反键。"),
                FLASH_SAMPLE_HZ: self.tr("闪光采样的目标帧率，实际帧率取决于游戏和截图方式。"),
            }
        )
        for key in FLASH_KEY_DEFAULTS:
            self.config_description[key] = self.tr(
                "游戏改键时填写对应键名。鼠标键用 mouse_left、mouse_right 或 mouse_middle。"
            )
        self.trigger_interval = 0.5
        self._lifecycle_lock = threading.Lock()
        self._defense = StandaloneFlashDefense(self, self.flash_settings)
        self._monitor: FlashDefenseMonitor | None = None
        self._destroyed = False

    def load_config(self):
        migrate_flash_defense_config()
        super().load_config()

    def flash_settings(self) -> FlashDefenseSettings:
        options = self.config or self.default_config
        sample_hz = options.get(FLASH_SAMPLE_HZ)
        dodge_key = options.get(FLASH_DODGE_KEY)
        parry_key = options.get(FLASH_PARRY_KEY)
        try:
            hz_val = int(sample_hz) if isinstance(sample_hz, (int, float, str)) else DEFAULT_FLASH_SAMPLE_HZ
        except (TypeError, ValueError):
            hz_val = DEFAULT_FLASH_SAMPLE_HZ
        return FlashDefenseSettings(
            enabled=bool(self.enabled),
            dodge_enabled=bool(options.get(FLASH_DODGE_ENABLED, True)),
            parry_enabled=bool(options.get(FLASH_PARRY_ENABLED, True)),
            sample_hz=max(1, min(MAX_FLASH_SAMPLE_HZ, hz_val)),
            dodge_key=dodge_key if isinstance(dodge_key, str) else FLASH_KEY_DEFAULTS[FLASH_DODGE_KEY],
            parry_key=parry_key if isinstance(parry_key, str) else FLASH_KEY_DEFAULTS[FLASH_PARRY_KEY],
        )

    def _sync_monitor(self) -> None:
        with self._lifecycle_lock:
            exit_event = getattr(self.executor, "exit_event", None)
            settings = self.flash_settings()
            should_run = (
                settings.enabled
                and not native_background_paused(self.executor)
                and not self._destroyed
                and not (exit_event and exit_event.is_set())
            )
            if not should_run:
                if self._monitor is not None:
                    try:
                        self._monitor.stop()
                    except Exception:
                        logger.exception("停止独立闪避与弹反监控失败")
                    finally:
                        self._monitor = None
                        self._defense.monitor = None
                        logger.info("已停止独立闪避与弹反监控")
                return

            if self._monitor is not None and self._monitor.is_running:
                if self._defense.settings == settings:
                    return
                try:
                    self._monitor.stop()
                except Exception:
                    logger.exception("停止独立闪避与弹反监控失败")
                finally:
                    self._monitor = None
                    self._defense.monitor = None

            monitor = self._defense.make_monitor()
            try:
                monitor.start()
            except Exception:
                monitor.stop()
                self._monitor = None
                self._defense.monitor = None
                logger.exception("启动独立闪避与弹反监控失败")
            else:
                self._monitor = monitor
                logger.info(
                    f"已启动独立闪避与弹反监控 (dodge={settings.dodge_enabled}, "
                    f"parry={settings.parry_enabled}, hz={settings.sample_hz})"
                )

    def send_flash_signal(self, signal: FlashSignal) -> bool:
        monitor = self._monitor
        if monitor is None:
            return False
        monitor.send_signal(signal)
        return True

    def run(self):
        self._sync_monitor()

    def sync_background(self):
        self._sync_monitor()

    def on_create(self):
        super().on_create()
        register_flash_settings_provider(self.flash_settings)
        self._sync_monitor()

    def enable(self):
        super().enable()
        self._sync_monitor()

    def disable(self):
        super().disable()
        self._sync_monitor()

    def on_destroy(self):
        self._destroyed = True
        register_flash_settings_provider(None)
        self._sync_monitor()
        super().on_destroy()
