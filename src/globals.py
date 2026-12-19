import logging
import os

from ok import og
from PySide6.QtCore import QObject

from src.patches.startup_patches import install_startup_patches


def _migrate_strategies():
    """Leave the original template in use if the backup directory is unavailable."""
    logger = logging.getLogger(__name__)
    try:
        from src.core.strategy_migration import migrate_defaults

        report = migrate_defaults()
        if report.migrated or report.errors:
            logger.info("Built-in strategy migration: %d converted, %d errors", report.migrated, report.errors)
    except Exception as exc:
        # A failed optional migration must not prevent startup or disable custom scripts.
        logger.warning("Built-in strategy migration skipped (%s)", type(exc).__name__)


def _initialize_account_settings(executor):
    from src.account.settings import registered_defaults, uses_account_settings
    from src.account.store import initialize_task_settings
    from src.config import config

    logger = logging.getLogger(__name__)
    # The cloud launcher substitutes subclasses under the same names. CLI builds
    # may omit diagnostic tasks. Trigger tasks do not supply account settings.
    expected = {name for module, name in config["onetime_tasks"] if not module.startswith("src.tasks.test.")}
    loaded = {
        type(task).__name__
        for task in executor.onetime_tasks
        if isinstance(getattr(task, "default_config", None), dict)
        and (task.default_config or not uses_account_settings(task))
    }
    if missing := expected - loaded:
        logger.error("账号任务设置初始化已跳过，任务未完整注册：%s", ", ".join(sorted(missing)))
        return
    try:
        defaults = registered_defaults(executor)
        if not defaults:
            logger.error("账号任务设置初始化已跳过，未读取到任务默认值。")
            return
        initialize_task_settings(defaults)
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.error("账号任务设置初始化失败，请检查账号配置文件及写入权限（%s）。", type(exc).__name__)


class Globals(QObject):
    def __init__(self, exit_event):
        super().__init__()
        # ok-script creates my_app for the desktop launchers and the CLI.
        app = og.app
        if app is not None:
            app.start_controller.STARTED_WINDOW_MIN_SIZE = app.config["supported_resolution"]["min_size"]
            _migrate_strategies()
        install_startup_patches()

    def on_tasks_ready(self, executor):
        _initialize_account_settings(executor)
        if os.environ.get("OK_AP_REMOTE_BRIDGE") == "1":
            try:
                from src.remote.local_bridge import start_bridge

                self.remote_bridge = start_bridge(og, executor.exit_event)
            except Exception:
                logging.getLogger(__name__).error("Could not start the local OK-AP bridge")
