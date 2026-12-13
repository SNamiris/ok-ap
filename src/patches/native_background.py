"""本机待机只暂停运行时资源，不修改用户保存的触发任务开关。"""

from collections.abc import Callable, Iterable
from functools import wraps
from typing import Protocol, cast

from ok import Logger, TriggerTask
from ok.core.events import communicate

from src.interaction.game_interaction import GameInteraction

logger = Logger.get_logger(__name__)
_PATCH_INSTALLED = False


class _TriggerMethods(Protocol):
    enable: Callable[..., object]
    disable: Callable[..., object]


def native_background_paused(executor) -> bool:
    return getattr(getattr(executor, "device_manager", None), "native_background_paused", False) is True


def sync_native_background(executor) -> None:
    """设备切换时也同步未启用的任务，E/R 快捷键不依赖任务是否启用。"""
    tasks = getattr(executor, "trigger_tasks", ())
    for task in tuple(tasks) if isinstance(tasks, Iterable) else ():
        sync = getattr(task, "sync_background", None)
        if callable(sync):
            try:
                sync()
            except Exception:
                logger.exception(f"同步后台监听失败 {type(task).__name__}")

    if native_background_paused(executor):
        interaction = getattr(executor.device_manager, "interaction", None)
        if isinstance(interaction, GameInteraction):
            interaction.release_inputs()


def install_native_background_patch() -> None:
    """ok-script 3.0.23 的默认 enable 会请求截图并调用 interaction.on_run()。"""
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return
    original_enable = TriggerTask.enable
    original_disable = TriggerTask.disable

    @wraps(original_enable)
    def enable(self):
        if not native_background_paused(self.executor):
            return original_enable(self)
        if not self.enabled:
            self._enabled = True
            self.info_clear()
        self.config["_enabled"] = True
        communicate.task.emit(self)  # ty: ignore[missing-attribute]

    @wraps(original_disable)
    def disable(self):
        # 游戏退出时在途的取帧或输入可能抛错，框架异常处理会在执行线程禁用该任务。
        # 仅拦截这次自动禁用，用户在待机时仍可从界面调整开关。
        executor = self.executor
        if (
            native_background_paused(executor)
            and getattr(executor, "current_task", None) is self
            and executor.is_executor_thread()
        ):
            return
        return original_disable(self)

    target = cast(_TriggerMethods, TriggerTask)
    target.enable = enable
    target.disable = disable
    _PATCH_INSTALLED = True
