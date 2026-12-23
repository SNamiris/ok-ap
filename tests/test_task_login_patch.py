"""The actual executor must finish login before running the first inventory task."""

import threading
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
from ok import TriggerTask, og
from ok.core.start_controller import StartController
from ok.feature.FeatureSet import FeatureSet
from ok.task.TaskExecutor import TaskExecutor

from src.account.session import bind_session, session_account
from src.config import config
from src.patches import task_login_patch
from src.tasks.onetime.commission_daily_task import CommissionDailyTask
from src.tasks.onetime.home_inventory_task import HomeInventoryTask
from src.tasks.onetime.seed_shop_task import SeedShopTask


class TestTaskLoginPatch(unittest.TestCase):
    def setUp(self):
        for name in (
            "acquire_exclusive",
            "submit",
            "_prepare_task_for_run",
            "check_enabled",
            "next_frame",
            "start",
            "next_task",
        ):
            self.enterContext(patch.object(TaskExecutor, name, vars(TaskExecutor)[name]))
        for name in ("start", "_mark_task_enabled", "_do_start"):
            self.enterContext(patch.object(StartController, name, vars(StartController)[name]))
        # Simulate the inner device gate. The outer task patch must pass the launch result to the executor.
        self.device_start = self.enterContext(patch.object(StartController, "start_device", autospec=True))
        self.enterContext(patch.object(TaskExecutor, "load_tr"))
        self.enterContext(patch.object(task_login_patch, "_PATCH_INSTALLED", False))
        self.enterContext(patch.object(task_login_patch, "_blocked_by_shiny", return_value=False))
        self.enterContext(patch.object(task_login_patch, "prevent_sleeping"))
        self.enterContext(patch("ok.task.TaskExecutor.prevent_sleeping"))
        self.enterContext(patch("ok.task.TaskExecutor.communicate"))
        self.enterContext(patch("ok.task.task.communicate"))
        task_login_patch.install_task_login_patch()

    def test_reentering_cloud_lobby_invalidates_session_and_arms_trigger_login(self):
        manager = Mock(native_standby=False, native_background_paused=False)
        manager.get_preferred_device.return_value = {"device": "browser", "connected": True}
        manager.uses_child_session.return_value = False
        stop = threading.Event()
        settings = Mock()
        settings.get_config.return_value = {"Trigger Interval": 0}
        executor = TaskExecutor(
            manager,
            exit_event=stop,
            config_folder=self.enterContext(TemporaryDirectory()),
            config={"locale": "zh_CN"},
            global_config=settings,
        )
        with (
            patch.multiple(og, device_manager=manager, executor=executor),
            patch("ok.core.start_controller.Handler"),
            patch("ok.core.start_controller.communicate"),
            patch.object(executor, "_start_thread_locked"),
            patch.object(StartController, "check_auto_hdr"),
            patch.object(StartController, "_start_gpu_driver_post_processing_check"),
        ):
            controller = StartController(config, stop)
            for entered in (True, False):
                bind_session(executor, "verified")
                self.device_start.return_value = True
                with patch.object(controller, "_last_start_entered_cloud", entered, create=True):
                    self.assertTrue(controller.do_start())
                self.assertTrue(getattr(executor, "_startup_login_pending", None))
                self.assertIs(getattr(executor, "_startup_login_launched", None), entered)
                self.assertEqual(session_account(executor), "" if entered else "verified")

    def test_daily_launch_defers_navigation_until_account_settings_are_bound(self):
        executor = Mock()
        for cls in (CommissionDailyTask, SeedShopTask):
            with self.subTest(task=cls.__name__):
                task = cls(executor, SimpleNamespace(tr=str))
                task.config = dict(task.default_config)
                if isinstance(task, SeedShopTask):
                    task.config["红茄种子"] = True
                executor.current_task = task
                with (
                    patch.object(task, "should_ensure_main_on_start") as check,
                    patch.object(task, "ensure_main") as go,
                ):
                    TaskExecutor._prepare_task_for_run(executor, is_trigger_task=False)
                    check.assert_not_called()
                    go.assert_not_called()

    def test_waiting_trigger_cannot_skip_cloud_start_when_browser_returns_to_lobby(self):
        manager = Mock(native_standby=False, native_background_paused=False)
        manager.get_preferred_device.return_value = {"device": "browser", "connected": True}
        manager.uses_child_session.return_value = False
        executor = Mock(current_task=Mock(spec=TriggerTask), exclusive_owner=None, onetime_tasks=[])
        executor.get_all_tasks.return_value = []
        task = Mock(enabled=False, paused=False, executor=executor)
        with (
            patch.multiple(og, device_manager=manager, executor=executor),
            patch("ok.core.start_controller.Handler"),
            patch("ok.core.start_controller.communicate"),
            patch.object(StartController, "check_auto_hdr"),
            patch.object(StartController, "_start_gpu_driver_post_processing_check"),
        ):
            controller = StartController(config, threading.Event())
            self.device_start.return_value = False
            self.assertFalse(controller.do_start(task))
            self.device_start.assert_called_once()
            executor.enqueue_onetime_task.assert_not_called()
            self.device_start.return_value = True
            self.assertTrue(controller.do_start(task))
            executor.enqueue_onetime_task.assert_called_once_with(task)

    def test_real_templates_login_to_main_for_non_daily_task(self):
        templates = Path(__file__).resolve().parents[1] / "ok_templates"
        frames_by_name = {
            name: cv2.imread(str(templates / filename))
            for name, filename in (
                ("login", "screenshot_20261201_194738.png"),
                ("card", "screenshot_20261208_164835.png"),
                ("claim", "screenshot_20260925_123947.png"),
                ("main", "screenshot_20260918_224930.png"),
            )
        }
        for frame in frames_by_name.values():
            self.assertIsNotNone(frame)
        device = Mock()
        device.interaction.should_capture.return_value = True
        device.capture_method.connected.return_value = True
        device.capture_method.width, device.capture_method.height = 1920, 1080
        device.get_preferred_device.return_value = {"device": "windows", "connected": True}
        device.supported_ratio = 16 / 9
        settings = Mock()
        settings.get_config.return_value = {"Trigger Interval": 0}
        stop = threading.Event()
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 allows split templates without a COCO file.
        features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        executor = TaskExecutor(
            device,
            exit_event=stop,
            feature_set=features,
            config_folder=self.enterContext(TemporaryDirectory()),
            config={"locale": "zh_CN"},
            global_config=settings,
        )
        task = HomeInventoryTask(executor, SimpleNamespace(tr=str))
        task.config = dict(task.default_config)
        executor.onetime_tasks = [task]

        # A transient main frame before each popup is not yet a stable arrival.
        pages = iter(["login", "main", "card", "card", "main", "claim", "main", "main", "main"])
        now = 0.0
        visible = []
        clicks = []
        runs = []

        def capture(**kwargs):
            nonlocal now
            now += 0.8
            visible.append(next(pages, "main"))
            return frames_by_name[visible[-1]]

        def run():
            runs.append((visible[-3:], task._logged_in, clicks.copy()))
            stop.set()

        device.capture_method.get_frame.side_effect = capture
        task.check_resolution = Mock()
        task.active_time = lambda: now
        task.sleep = Mock(return_value=True)
        task.click = Mock(side_effect=lambda *a, **kw: clicks.append(visible[-1]) or True)
        task.back = Mock()
        task.run = run
        # The original numeric shortcut must not launch the hidden terminal helper.
        with patch.object(task_login_patch, "communicate"), patch("ok.core.start_controller.communicate"):
            self.assertIs(StartController._mark_task_enabled(task), False)
            self.assertFalse(task.enabled)
            task.requested_store = Mock()
            StartController._mark_task_enabled(task)
            self.assertTrue(task.enabled)
        executor.start()
        worker = executor.thread
        assert isinstance(worker, threading.Thread)
        try:
            worker.join(10)
            self.assertFalse(worker.is_alive())
        finally:
            stop.set()
            worker.join(2)
        self.assertEqual(runs, [(["main"] * 3, True, ["login", "card", "card", "claim"])])
        task.back.assert_not_called()
