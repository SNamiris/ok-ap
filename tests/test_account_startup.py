"""Run both ok-script task managers without opening a window or loading real task settings."""

import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from ok import og
from ok.core.task_manager import TaskManager
from ok.task.task import BaseTask
from ok.util.handler import ExitEvent

from cloud.launcher import WindowChoiceApp
from src.account import store as accounts
from src.account.context import AccountScope
from src.account.settings import registered_defaults
from src.config import config
from src.globals import Globals


class AccountStartupTests(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / "accounts.json"
        self.enterContext(patch.object(accounts, "_STORE_PATH", str(self.path)))
        self.enterContext(patch.object(accounts, "_TASK_DEFAULTS", {}))
        self.enterContext(patch.object(accounts, "_CACHE_MTIME", accounts._UNSET))
        self.enterContext(patch.object(accounts, "_CACHE_DATA", accounts._new_store()))
        self.enterContext(patch.multiple(og, app=None, executor=None, task_manager=None, my_app=None, config={}))
        self.enterContext(patch("src.globals._migrate_strategies"))
        self.enterContext(patch("src.globals.install_startup_patches"))
        self.enterContext(patch("ok.core.screenshot.Screenshot"))
        self.enterContext(patch.object(TaskManager, "load_imported_tasks"))
        self.enterContext(patch.dict(os.environ, OK_AP_REMOTE_BRIDGE="1"))
        self.bridge = self.enterContext(
            patch("src.remote.local_bridge.start_bridge", side_effect=lambda *_: accounts.read_account_snapshot())
        )
        accounts.sync_account_list_text("first")
        self.uid = accounts.resolve_account_id("first")

    def launch(self, *, headless=False, debug=False, missing=""):
        # Skip process locks, devices and app windows. OK.do_init still imports
        # the real Qt or core manager and instantiates every configured task.
        runtime = WindowChoiceApp.__new__(WindowChoiceApp)
        runtime.args = {"headless": headless}
        runtime.debug = debug
        runtime.device_manager = Mock()
        runtime.global_config = Mock()
        runtime.exit_event = ExitEvent()
        runtime.config = og.config = {
            "gui": config["gui"],
            "supported_resolution": config["supported_resolution"],
            "onetime_tasks": [
                ["cloud.window_route" if name in ("RunRouteTask", "SuperQueueTask") else module, name]
                for module, name in config["onetime_tasks"]
                if name != missing and not (headless and module.startswith("src.tasks.test."))
            ],
            "trigger_tasks": config["trigger_tasks"],
        }
        app = Mock(config=runtime.config, debug=debug, tr=str, locale="zh_CN")
        runtime._app = runtime._headless_app = og.app = app
        executor = Mock(debug=debug, exit_event=runtime.exit_event, onetime_tasks=[], trigger_tasks=[])
        og.executor = None if headless else executor
        og.my_app = Globals(runtime.exit_event)
        self.bridge.assert_not_called()

        def load_panel(task, **kwargs):
            if type(task).__name__ == "DailyTask":
                task.default_config.update({"Exit After Task": False, "_first_run_alert": ""})
            task.config = {**task.default_config, "自动买种子": True}

        with (
            patch("ok.task.TaskExecutor.TaskExecutor", return_value=executor),
            patch.object(BaseTask, "after_init", load_panel),
        ):
            self.assertTrue(runtime.do_init())
        self.assertIs(og.executor, executor)
        return executor

    def test_registration_precedes_bridge_and_populates_existing_and_future_accounts(self):
        for headless, debug in ((False, False), (False, True), (True, False)):
            with self.subTest(headless=headless, debug=debug), patch.object(accounts, "_TASK_DEFAULTS", {}):
                self.bridge.reset_mock()
                executor = self.launch(headless=headless, debug=debug)
                self.bridge.assert_called_once_with(og, executor.exit_event)
                defaults = registered_defaults(executor)
                self.assertEqual(
                    {name: len(fields) for name, fields in defaults.items()},
                    {
                        "DailyTask": 9,
                        "HomeDailyTask": 1,
                        "HomeHatchTask": 3,
                        "CommissionDailyTask": 2,
                        "ClaimDailyTask": 1,
                        "HomeOrderTask": 2,
                        "SeedShopTask": 12,
                    },
                )
                self.assertEqual(sum(map(len, defaults.values())), 30)
                self.assertIs(defaults["DailyTask"]["自动买种子"], False)
                assert og.my_app is not None
                self.assertEqual(og.my_app.remote_bridge["accounts"][self.uid], defaults)
                self.assertEqual(accounts.get_task_defaults("DailyTask"), defaults["DailyTask"])
                accounts.sync_account_list_text("first\nsecond")
                second = accounts.resolve_account_id("second")
                self.assertEqual(accounts.read_account_snapshot()["accounts"][second], defaults)

    def test_partial_registration_and_failed_write_preserve_the_store_and_ignore_local_switches(self):
        before = self.path.read_bytes()
        with self.assertLogs("src.globals", level="ERROR") as errors:
            self.launch(missing="SeedShopTask")
        self.assertIn("SeedShopTask", errors.output[0])
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse(accounts.get_task_defaults("DailyTask"))
        self.bridge.reset_mock()
        with (
            patch.object(accounts, "_atomic_write_json", side_effect=PermissionError),
            self.assertLogs("src.globals", level="ERROR") as errors,
        ):
            executor = self.launch(headless=True)
        self.assertIn("PermissionError", errors.output[0])
        self.assertEqual(self.path.read_bytes(), before)
        task = executor.onetime_tasks[0]
        self.assertTrue(task.config["自动买种子"])
        self.assertFalse(AccountScope.load(self.uid).config_for(task)["自动买种子"])
