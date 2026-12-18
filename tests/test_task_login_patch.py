import inspect
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
import win32con
from ok import FinishedException, TaskDisabledException, TriggerTask, WaitFailedException, og
from ok.child_session import win_api
from ok.core import start_controller
from ok.feature.FeatureSet import FeatureSet
from ok.task.exceptions import ExecutorBusyException
from ok.task.TaskExecutor import TaskExecutor

from cloud.route import SuperQueueTask as CloudSuperQueueTask
from src.account import store as accounts
from src.account.session import bind_session, session_account
from src.config import config
from src.core import game_window
from src.core.base_game_task import BaseGameTask
from src.data.page import page_claim_popup, page_home, page_login, page_main, page_small_month_card
from src.patches import startup_patches, task_login_patch
from src.super_queue.control import prepare_batch_start
from src.super_queue.model import Member, Plan
from src.super_queue.shiny import ShinyGuard, shiny_guard
from src.super_queue.store import save_plan
from src.tasks.account_batch_store import AccountBatch, AccountBlock
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_inventory_task import HomeInventoryTask, HomeProductionTask
from src.tasks.onetime.home_order_task import HomeOrderTask
from src.tasks.onetime.run_patrol_task import RunPatrolTask
from src.tasks.onetime.run_route_task import RunRouteTask
from src.tasks.onetime.super_queue_task import SuperQueueTask
from src.tasks.test.test_interaction_task import TestInteractionTask
from src.tasks.test.test_screenshot_task import TestScreenshotTask
from src.tasks.test.test_teleport_task import TestTeleportTask
from src.tasks.test.test_treasure_band_task import TestTreasureBandTask
from src.tasks.test.test_ui_navigate_task import TestUINavigateTask
from src.tasks.trigger.auto_combat_task import AutoCombatTask
from src.tasks.trigger.auto_minigame_task import AutoMinigameTask
from src.tasks.trigger.auto_pickup_task import AutoPickupTask
from src.tasks.trigger.auto_sprint_task import AutoSprintTask
from src.tasks.trigger.skip_dialog_task import SkipDialogTask
from src.tasks.trigger.star_link_assist_task import StarLinkAssistTask


class _CustomOnetimeTask(BaseGameTask):
    def __init__(self, executor, app):
        super().__init__(executor, app)
        self.name = "自定义一次性任务"
        self.ran = 0
        self.logged_in_when_ran = []

    def run(self):
        self.ran += 1
        self.logged_in_when_ran.append(self._logged_in)


class _DummyTriggerTask(BaseGameTask, TriggerTask):
    def __init__(self, executor, app):
        super().__init__(executor, app)
        self.name = "触发任务"
        self.ran = 0

    def run(self):
        self.ran += 1
        self.executor.exit_event.set()
        return False


def _make_executor(*, onetime_tasks=(), trigger_tasks=(), paused=False):
    executor = object.__new__(TaskExecutor)
    executor._frame = None
    executor._last_frame = None
    executor.pause_start = 0.0
    executor.pause_end_time = 0.0
    executor._last_frame_time = 0.0
    executor._snapshot_enabled = False
    executor._frame_snapshot = None
    executor.paused = paused
    executor.config = {}
    executor.scene = None
    executor.locale = "zh_CN"
    executor.text_fix = {}
    executor.ocr_po_translation = None
    executor.device_manager = Mock()
    executor.device_manager.interaction = Mock()
    executor.device_manager.interaction.should_capture.return_value = True
    executor.device_manager.capture_method = Mock()
    executor.device_manager.capture_method.connected.return_value = True
    executor.device_manager.capture_method.width = 1920
    executor.device_manager.capture_method.height = 1080
    executor.device_manager.get_preferred_device.return_value = {"device": "windows", "connected": True}
    executor.device_manager.supported_ratio = 16 / 9
    executor.feature_set = None
    executor.wait_scene_timeout = 10
    executor.exit_event = threading.Event()
    executor.debug_mode = False
    executor.debug = False
    executor.global_config = Mock()
    executor.basic_options = {"Trigger Interval": 0}
    executor.current_task = None
    executor.config_folder = "configs"
    executor.trigger_task_index = -1
    executor.trigger_tasks = list(trigger_tasks)
    executor.onetime_tasks = list(onetime_tasks)
    executor.onetime_task_queue = []
    executor.current_job = None
    executor._job_queue = []
    executor._exclusive_owner = None
    executor.thread = threading.current_thread()
    executor.lock = threading.Lock()
    executor._wake_condition = threading.Condition()
    executor._wake_version = 0
    executor._destroy_lock = threading.Lock()
    executor._destroyed = False
    executor.blur_overlay_processor = None
    return executor


class TestStartupProtection(unittest.TestCase):
    def test_startup_protection_follows_the_verified_session_and_rejects_device_changes(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(accounts, "_STORE_PATH", str(root / "accounts.json")))
        self.enterContext(patch.object(accounts, "_CACHE_MTIME", accounts._UNSET))
        self.enterContext(patch.object(accounts, "_CACHE_DATA", accounts._new_store()))
        first = accounts.resolve_account_id("first", create_if_missing=True)
        second = accounts.resolve_account_id("second", create_if_missing=True)
        guard = ShinyGuard(root / "holds.json")
        guard.protect(first, "risky", 1)
        guard.protect(second, "stop", 1)
        executor = _make_executor()
        task = SimpleNamespace(executor=executor, pending_plan=Plan())
        with patch("src.super_queue.shiny.shiny_guard", guard):
            self.assertTrue(task_login_patch._blocked_by_shiny(None))
            self.assertTrue(task_login_patch._blocked_by_shiny(task))
            bind_session(executor, second)
            self.assertTrue(task_login_patch._blocked_by_shiny(task))
            bind_session(executor, first)
            self.assertFalse(task_login_patch._blocked_by_shiny(task))
            executor.device_manager.interaction = Mock()
            self.assertTrue(task_login_patch._blocked_by_shiny(task))


class TestTaskLoginPatch(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        exec_cls = TaskExecutor
        ctrl_cls = start_controller.StartController
        self.stack.enter_context(patch.object(exec_cls, "acquire_exclusive", exec_cls.acquire_exclusive))
        self.stack.enter_context(patch.object(exec_cls, "submit", exec_cls.submit))
        self.stack.enter_context(patch.object(exec_cls, "_prepare_task_for_run", exec_cls._prepare_task_for_run))
        self.stack.enter_context(patch.object(exec_cls, "check_enabled", exec_cls.check_enabled))
        self.stack.enter_context(patch.object(exec_cls, "next_frame", exec_cls.next_frame))
        self.stack.enter_context(patch.object(exec_cls, "start", exec_cls.start))
        self.stack.enter_context(patch.object(exec_cls, "pause", exec_cls.pause))
        self.stack.enter_context(patch.object(exec_cls, "next_task", exec_cls.next_task))
        self.stack.enter_context(patch.object(ctrl_cls, "_do_start", ctrl_cls._do_start))
        self.stack.enter_context(patch.object(ctrl_cls, "start", ctrl_cls.start))
        self.stack.enter_context(
            patch.object(ctrl_cls, "_mark_task_enabled", staticmethod(ctrl_cls._mark_task_enabled))
        )
        self.stack.enter_context(patch.object(ctrl_cls, "start_device", ctrl_cls.start_device))
        self.stack.enter_context(patch.object(task_login_patch, "_PATCH_INSTALLED", False))
        self.stack.enter_context(patch.object(task_login_patch, "prevent_sleeping"))
        self.stack.enter_context(patch("ok.task.TaskExecutor.prevent_sleeping"))
        self.stack.enter_context(patch("ok.task.TaskExecutor.communicate"))
        self.mock_communicate = self.stack.enter_context(patch.object(task_login_patch, "communicate"))
        self.shiny = self.enterContext(patch.object(task_login_patch, "_blocked_by_shiny", return_value=False))
        # 启动测试不能依赖本机是否正在运行国服或日服，也不能移动真实窗口。
        self.find_window = self.enterContext(patch.object(game_window, "find_game_hwnd", return_value=0))
        self.processes = self.enterContext(patch("psutil.process_iter", return_value=[]))
        self.enterContext(patch.object(win_api, "current_session_id", return_value=1))
        self.session = self.enterContext(patch.object(win_api, "process_session_id", return_value=1))
        self.show = self.enterContext(patch("win32gui.ShowWindow"))
        self.move = self.enterContext(patch("win32gui.SetWindowPos"))
        task_login_patch.install_task_login_patch()

    def _build_task(self, cls, executor=None):
        ex = executor if executor is not None else _make_executor()
        app = SimpleNamespace(tr=str)
        task = cls(ex, app)
        task.config = dict(task.default_config)
        return task

    def _wire_login_timeline(self, task, timeline):
        frames = iter(timeline)
        now = 0.0
        visible = None
        clicks = []

        def advance(timeout):
            nonlocal now
            now += timeout
            return True

        def next_frame():
            nonlocal now, visible
            now, visible = next(frames)
            frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
            task.executor._frame = frame
            return frame

        task.check_resolution = Mock()
        task.active_time = lambda: now
        task.sleep = advance
        task.next_frame = next_frame
        task.is_loading_screen = lambda frame=None: visible == "loading"
        task._main_prompt_visible = lambda frame: False
        task._ui_page_appear_in_frame = lambda page, frame: page is visible
        task.box_of_screen = lambda *bounds: bounds
        task.click = Mock(side_effect=lambda box: clicks.append(visible) or True)
        task.back = Mock()
        return clicks

    def test_business_onetime_tasks_opt_in_and_debug_or_trigger_tasks_opt_out(self):
        opt_in = (
            HomeDailyTask,
            HomeHatchTask,
            CommissionDailyTask,
            ClaimDailyTask,
            HomeInventoryTask,
            HomeOrderTask,
            TestTeleportTask,
            _CustomOnetimeTask,
        )
        for cls in opt_in:
            with self.subTest(opt_in=cls.__name__):
                self.assertTrue(self._build_task(cls).should_ensure_main_on_start())

        opt_out = (
            SuperQueueTask,
            CloudSuperQueueTask,
            RunRouteTask,
            RunPatrolTask,
            HomeProductionTask,
            TestScreenshotTask,
            TestInteractionTask,
            TestTreasureBandTask,
            TestUINavigateTask,
            AutoCombatTask,
            SkipDialogTask,
            StarLinkAssistTask,
            AutoSprintTask,
            AutoPickupTask,
            AutoMinigameTask,
        )
        for cls in opt_out:
            with self.subTest(opt_out=cls.__name__):
                self.assertFalse(self._build_task(cls).should_ensure_main_on_start())

    def test_daily_task_startup_policy(self):
        task = self._build_task(DailyTask)
        for enabled in (True, False):
            with self.subTest(home=enabled):
                task.config.update({"家园每日": enabled, "委托每日": False, "每日收菜": False})
                self.assertFalse(task.should_ensure_main_on_start())

    def test_any_onetime_task_handles_login_month_card_and_claim_before_run(self):
        timeline = [
            (0.0, page_login),
            (2.0, "loading"),
            (45.0, page_main),
            (45.8, page_main),
            (46.0, page_small_month_card),
            (48.0, page_small_month_card),
            (50.0, None),
            (52.0, page_main),
            (53.0, page_claim_popup),
            (55.0, page_main),
            (55.8, page_main),
            (56.6, page_main),
        ]
        for cls in (
            HomeDailyTask,
            ClaimDailyTask,
            CommissionDailyTask,
            HomeInventoryTask,
            HomeOrderTask,
        ):
            with self.subTest(task=cls.__name__):
                executor = _make_executor()
                task = self._build_task(cls, executor)
                executor.onetime_tasks = [task]
                executor.next_frame = Mock(return_value=np.zeros((1080, 1920, 3), dtype=np.uint8))
                clicks = self._wire_login_timeline(task, timeline)
                events = []

                def fake_run(t=task, ev=events):
                    ev.append(("run", t._logged_in, list(clicks)))
                    executor.exit_event.set()

                task.run = fake_run
                task._enabled = True
                executor.enqueue_onetime_task(task)
                executor.execute()

                self.assertEqual(
                    events,
                    [("run", True, [page_login, page_small_month_card, page_small_month_card, page_claim_popup])],
                )
                task.back.assert_not_called()

    def test_repeated_run_of_same_task_resets_logged_in_for_new_login(self):
        executor = _make_executor()
        executor.destroy = Mock()
        task = self._build_task(_CustomOnetimeTask, executor)
        executor.onetime_tasks = [task]
        executor.next_frame = Mock(return_value=np.zeros((1080, 1920, 3), dtype=np.uint8))

        for run_index in range(2):
            executor.exit_event.clear()
            clicks = self._wire_login_timeline(
                task,
                [
                    (0.0, page_login),
                    (2.0, "loading"),
                    (15.0, page_main),
                    (15.5, page_small_month_card),
                    (18.0, page_claim_popup),
                    (20.0, page_main),
                    (20.8, page_main),
                    (21.6, page_main),
                ],
            )
            orig_run = _CustomOnetimeTask.run

            def run_once(orig=orig_run):
                orig(task)
                executor.exit_event.set()

            task.run = run_once
            task._enabled = True
            executor.enqueue_onetime_task(task)
            executor.execute()
            self.assertEqual(clicks, [page_login, page_small_month_card, page_claim_popup])
            self.assertEqual(task.ran, run_index + 1)

        self.assertEqual(task.logged_in_when_ran, [True, True])

    def _isolate_queue(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(accounts, "_STORE_PATH", str(directory / "accounts.json")))
        self.enterContext(patch.object(accounts, "_CACHE_MTIME", accounts._UNSET))
        self.enterContext(patch.object(accounts, "_CACHE_DATA", accounts._new_store()))
        self.enterContext(patch("src.home.account_ledger.HOME_LEDGER_DIR", directory / "home"))
        self.enterContext(patch("src.tasks.home_production.progress.PRODUCTION_PROGRESS_DIR", directory / "progress"))
        self.enterContext(patch("src.super_queue.store.QUEUE_TIMING_FILE", directory / "timing.json"))
        self.enterContext(patch.object(shiny_guard, "path", directory / "holds.json"))
        self.enterContext(patch.object(shiny_guard, "_data", None))
        return directory

    def test_explicit_batch_preserves_login_page_and_resets_each_block(self):
        directory = self._isolate_queue()
        executor = _make_executor()
        task = self._build_task(DailyTask, executor)
        task.config.update({"家园每日": True, "委托每日": False, "每日收菜": False, "生成汇总文件": False})
        host = self._build_task(SuperQueueTask, executor)
        host._logged_in = True
        home = self._build_task(HomeDailyTask, executor)
        home.config["自动孵化"] = False
        home.ui_ensure = Mock(return_value=True)
        executor.onetime_tasks = [task, host, home]
        first = accounts.resolve_account_id("first", create_if_missing=True)
        second = accounts.resolve_account_id("second", create_if_missing=True)
        plan = Plan((Member("task", "src.tasks.onetime.daily_task.DailyTask"),), production=False, repeat=False)
        plans = directory / "plans.json"
        self.assertTrue(save_plan("daily", plan, plans))
        batch = AccountBatch("daily", (AccountBlock(first, plan.id), AccountBlock(second, plan.id)))
        prepare_batch_start(host, batch, plans_path=plans, accounts_path=Path(accounts.get_store_path()))
        executor.next_frame = Mock(return_value=np.zeros((1080, 1920, 3), dtype=np.uint8))

        events = []

        def login(owner, username):
            events.append(("login", username, owner._logged_in, session_account(owner)))
            owner._logged_in = True
            return True

        self.enterContext(patch("src.tasks.account_batch.login_account", side_effect=login))
        host.ensure_main = Mock(side_effect=AssertionError("login must precede automatic navigation"))
        task.ensure_main = Mock(side_effect=AssertionError("login must precede automatic navigation"))
        home.ensure_main = Mock(
            side_effect=lambda **kw: events.append(("ensure", home.current_account_id, kw["time_out"]))
        )
        home.claim = Mock(side_effect=lambda: events.append(("claim", home.current_account_id)))
        orig_run = host.run

        def run_then_exit():
            try:
                return orig_run()
            finally:
                executor.exit_event.set()

        host.run = run_then_exit
        host._enabled = True
        executor.enqueue_onetime_task(host)
        executor.execute()

        self.assertEqual(
            events,
            [
                ("login", "first", False, ""),
                ("ensure", first, 90),
                ("claim", first),
                ("login", "second", False, ""),
                ("ensure", second, 90),
                ("claim", second),
            ],
        )
        host.ensure_main.assert_not_called()
        task.ensure_main.assert_not_called()
        self.assertEqual(host.batch_result.status, "completed")

    def test_debug_inspection_tasks_skip_pre_run_ensure_main(self):
        for cls in (TestScreenshotTask, TestInteractionTask, TestTreasureBandTask, TestUINavigateTask):
            with self.subTest(task=cls.__name__):
                executor = _make_executor()
                task = self._build_task(cls, executor)
                task.ensure_main = Mock()
                ran = []

                def fake_run(r=ran, ex=executor):
                    r.append(True)
                    ex.exit_event.set()

                task.run = fake_run
                executor.onetime_tasks = [task]
                executor.next_frame = Mock(return_value=np.zeros((1080, 1920, 3), dtype=np.uint8))
                task._enabled = True
                executor.enqueue_onetime_task(task)
                executor.execute()

                task.ensure_main.assert_not_called()
                self.assertEqual(ran, [True])

    def test_shared_home_visit_does_not_repeat_startup_navigation_for_hatching(self):
        self._isolate_queue()
        executor = _make_executor()
        host = self._build_task(SuperQueueTask, executor)
        home = self._build_task(HomeDailyTask, executor)
        home.config["自动孵化"] = True
        home.ensure_main = Mock()
        home.claim = Mock()
        hatch = self._build_task(HomeHatchTask, executor)
        hatch.ensure_main = Mock()
        hatch.run = Mock(return_value="hatched")
        executor.onetime_tasks = [host, home, hatch]
        executor.current_task = home
        home._enabled = True
        host.sleep = Mock()
        with patch("src.tasks.account_batch.login_account") as login:
            home.run()
        login.assert_not_called()
        home.ensure_main.assert_called_once()
        home.claim.assert_called_once_with()
        hatch.ensure_main.assert_not_called()
        hatch.run.assert_called_once_with()

    def test_pre_run_exception_or_stop_skips_task_run(self):
        for error in (TaskDisabledException(), WaitFailedException("login timeout")):
            with self.subTest(error=type(error).__name__):
                executor = _make_executor()
                task = self._build_task(_CustomOnetimeTask, executor)
                task.ensure_main = Mock(side_effect=error)
                task.run = Mock()
                executor.onetime_tasks = [task]
                executor.next_frame = Mock(return_value=np.zeros((1080, 1920, 3), dtype=np.uint8))

                original_finish = executor._finish_task

                def finish_and_exit(finished_task, is_trigger):
                    original_finish(finished_task, is_trigger)
                    executor.exit_event.set()

                executor._finish_task = finish_and_exit
                task._enabled = True
                executor.enqueue_onetime_task(task)
                executor.execute()

                task.ensure_main.assert_called_once_with(time_out=90.0)
                task.run.assert_not_called()
                self.assertFalse(task.enabled)

    def _build_controller(self, ex, *, connected: bool):
        device_manager = ex.device_manager
        device_manager.uses_child_session.return_value = False
        device_manager.get_preferred_device.return_value = {"device": "windows", "connected": connected, "nick": "game"}
        global_config = Mock()
        global_config.get_config.return_value = {"Launch with DX11": False}
        self.stack.enter_context(patch.object(og, "device_manager", device_manager))
        self.stack.enter_context(patch.object(og, "executor", ex, create=True))
        self.stack.enter_context(patch.object(og, "global_config", global_config, create=True))
        self.stack.enter_context(patch.object(start_controller, "Handler"))
        self.stack.enter_context(patch.object(start_controller, "communicate"))

        controller = start_controller.StartController(config, ex.exit_event)
        self.stack.enter_context(patch.object(controller, "check_auto_hdr"))
        self.stack.enter_context(patch.object(controller, "check_gpu_driver_post_processing"))
        self.stack.enter_context(patch.object(controller, "_wait_until_started_window_stable", return_value=True))
        self.stack.enter_context(patch.object(controller, "_wait_until_device_ready", return_value=True))
        self.stack.enter_context(patch.object(start_controller, "is_admin", return_value=True))
        self.launch_game = self.stack.enter_context(patch.object(start_controller, "execute", return_value=True))
        device_manager.get_exe_path.return_value = "game.exe"
        self.stack.enter_context(patch.object(ex, "_start_thread_locked"))
        return controller

    def _run_controller_start(self, *, connected: bool, task=None, executor=None):
        ex = executor if executor is not None else _make_executor(paused=True)
        controller = self._build_controller(ex, connected=connected)
        self.assertTrue(controller.do_start(task))
        return ex

    def _start_during_trigger(self, *, connected=False):
        executor = _make_executor()
        trigger = self._build_task(_DummyTriggerTask, executor)
        trigger._enabled = trigger.running = True
        executor.current_task = trigger
        executor.trigger_tasks = [trigger]
        daily = self._build_task(DailyTask, executor)
        executor.onetime_tasks = [daily]
        controller = self._build_controller(executor, connected=connected)
        self.stack.enter_context(patch.object(task_login_patch.win32gui, "IsWindow", return_value=connected))
        executor.device_manager.hwnd_window.hwnd = 73 if connected else 0
        executor.device_manager.get_preferred_device.return_value["real_hwnd"] = 73 if connected else 0
        executor.device_manager.capture_method.connected.return_value = connected
        return controller, executor, daily

    def _standby_controller(self, *, connected=False):
        executor = _make_executor(paused=True)
        controller = self._build_controller(executor, connected=connected)
        dm = executor.device_manager
        dm.native_standby = dm.native_background_paused = True

        def begin():
            self.assertTrue(dm.native_standby)
            dm.native_standby = False
            return True

        def finish(success):
            self.assertTrue(executor.paused)
            dm.native_standby = dm.native_background_paused = not success

        dm.begin_native_start.side_effect = begin
        dm.finish_native_start.side_effect = finish
        daily = self._build_task(DailyTask, executor)
        executor.onetime_tasks = [daily]
        return controller, executor, daily

    def test_standby_requires_explicit_start_even_after_manual_game_open(self):
        controller, executor, _ = self._standby_controller(connected=True)
        dm = executor.device_manager
        executor.start()
        self.assertFalse(controller.start_device())
        self.assertEqual(executor.next_task(), (None, False, False))
        self.assertTrue(executor.paused)
        dm.begin_native_start.assert_not_called()
        dm.do_refresh.assert_not_called()
        dm.capture_method.get_frame.assert_not_called()
        self.assertTrue(controller.do_start())
        dm.begin_native_start.assert_called_once_with()
        dm.do_refresh.assert_called_once_with(True)
        dm.finish_native_start.assert_called_once_with(True)
        self.launch_game.assert_not_called()
        self.assertFalse(executor.paused)
        self.assertTrue(executor._startup_login_pending)
        self.assertFalse(executor._startup_login_launched)

    def test_mcp_jobs_wake_native_standby_and_refresh_before_starting(self):
        for job in (
            SimpleNamespace(owner="mcp:run-1", name="mcp:run_code", cancel_requested=False),
            SimpleNamespace(owner=None, name="mcp:screenshot", cancel_requested=False),
        ):
            with self.subTest(job=job.name):
                controller, executor, _ = self._standby_controller(connected=False)
                dm = executor.device_manager
                executor.current_job = job

                def refresh(_current):
                    device = dm.get_preferred_device.return_value
                    device["connected"] = True
                    device["real_hwnd"] = 73
                    dm.capture_method.connected.return_value = True

                dm.do_refresh.side_effect = refresh
                self.assertTrue(controller.start_device(initial_refresh_done=True))
                dm.begin_native_start.assert_called_once_with()
                dm.do_refresh.assert_called_once_with(True)
                dm.finish_native_start.assert_called_once_with(True)
                self.launch_game.assert_not_called()
                self.assertFalse(dm.native_standby)
                self.assertFalse(dm.native_background_paused)
                self.assertTrue(executor.paused)

    def test_mcp_wake_failure_and_cancellation_restore_standby(self):
        controller, executor, _ = self._standby_controller(connected=True)
        dm = executor.device_manager
        executor.current_job = SimpleNamespace(owner="mcp:run-2", name="mcp:run_code", cancel_requested=True)
        self.assertFalse(controller.start_device(initial_refresh_done=True))
        dm.begin_native_start.assert_called_once_with()
        dm.finish_native_start.assert_called_once_with(False)
        self.assertTrue(dm.native_standby)
        self.assertTrue(dm.native_background_paused)

    def test_explicit_onetime_start_from_standby_skips_stale_task_shortcut(self):
        controller, executor, daily = self._standby_controller()
        executor.current_task = self._build_task(_CustomOnetimeTask, executor)
        self.assertTrue(controller.do_start(daily))
        self.launch_game.assert_called_once()
        controller._wait_until_device_ready.assert_called_once()
        executor.device_manager.finish_native_start.assert_called_once_with(True)
        self.assertFalse(executor.paused)
        self.assertEqual(executor.onetime_task_queue, [daily])
        self.assertFalse(executor._startup_login_pending)

    def test_start_immediately_after_game_exit_does_not_cancel_new_request(self):
        controller, executor, daily = self._standby_controller()
        dm = executor.device_manager
        dm.native_standby = dm.native_background_paused = executor.paused = False

        def notice_previous_exit():
            dm.native_standby = dm.native_background_paused = True
            task_login_patch.suspend_native_tasks(executor)
            dm.native_standby = False
            return True

        dm.begin_native_start.side_effect = notice_previous_exit
        self.assertTrue(controller.do_start(daily))
        self.launch_game.assert_called_once()
        self.assertEqual(executor.onetime_task_queue, [daily])
        self.assertFalse(executor.paused)

    def test_exit_during_refresh_dismisses_launch_indicator(self):
        controller, executor, daily = self._standby_controller()
        dm = executor.device_manager

        def game_closed(current):
            dm.native_standby = True
            task_login_patch.suspend_native_tasks(executor)

        dm.do_refresh.side_effect = game_closed
        with patch.object(start_controller, "communicate") as events:
            self.assertFalse(controller.do_start(daily))
            events.starting_emulator.emit.assert_called_with(True, None, 0)
        self.launch_game.assert_not_called()
        self.assertFalse(daily.enabled)
        self.assertTrue(executor.paused)

    def test_restarting_same_task_waits_for_old_execution_to_finish(self):
        controller, executor, daily = self._standby_controller(connected=True)
        executor.current_task = daily
        daily._enabled = daily.running = True
        task_login_patch.suspend_native_tasks(executor)

        def finish_old_task(_timeout):
            self.assertTrue(controller.is_task_pending(daily))
            self.assertFalse(daily.enabled)
            executor.device_manager.do_refresh.assert_not_called()
            # TaskExecutor.execute 在捕获 TaskDisabledException 后还会再禁用一次。
            daily.disable()
            executor._finish_task(daily, False)

        with patch.object(controller._cancel_requested, "wait", side_effect=finish_old_task) as wait:
            self.assertTrue(controller.do_start(daily))
            wait.assert_called_once()
        self.assertTrue(daily.enabled)
        self.assertEqual(executor.onetime_task_queue, [daily])
        self.launch_game.assert_not_called()

    def test_cancel_during_previous_task_cleanup_does_not_start_the_game(self):
        controller, executor, daily = self._standby_controller()
        executor.current_task = daily
        daily._enabled = daily.running = True
        task_login_patch.suspend_native_tasks(executor)
        with patch.object(controller._cancel_requested, "wait", side_effect=lambda _: controller.cancel_task(daily)):
            self.assertFalse(controller.do_start(daily))
        executor.device_manager.do_refresh.assert_not_called()
        self.assertTrue(executor.device_manager.native_standby)
        self.assertFalse(daily.enabled)
        self.assertFalse(controller.is_task_pending(daily))
        self.launch_game.assert_not_called()

    def test_failed_launch_leaves_standby_ready_for_next_request(self):
        controller, executor, daily = self._standby_controller()
        self.launch_game.side_effect = (False, True)
        self.assertFalse(controller.do_start(daily))
        self.assertTrue(executor.paused)
        self.assertFalse(daily.enabled)
        self.assertTrue(executor.device_manager.native_standby)
        self.assertTrue(controller.do_start(daily))
        self.assertFalse(executor.paused)
        self.assertEqual(executor.onetime_task_queue, [daily])

    def test_cancel_button_unpause_cannot_wake_executor_during_start(self):
        controller, executor, daily = self._standby_controller()

        def stop_task():
            self.assertTrue(controller.cancel_task(daily))
            daily.disable()
            daily.unpause()
            self.assertTrue(executor.paused)
            return False

        controller._wait_until_device_ready.side_effect = stop_task
        self.assertFalse(controller.do_start(daily))
        executor.device_manager.finish_native_start.assert_called_once_with(False)
        self.assertTrue(executor.device_manager.native_standby)
        self.assertFalse(daily.enabled)
        self.assertEqual(executor.onetime_task_queue, [])

    def test_exit_during_login_cancels_pending_start(self):
        controller, executor, daily = self._standby_controller()

        def game_closed():
            executor.device_manager.native_standby = True
            task_login_patch.suspend_native_tasks(executor)
            return not controller._cancelled()

        controller._wait_until_device_ready.side_effect = game_closed
        self.assertFalse(controller.do_start(daily))
        self.assertFalse(controller.is_task_pending(daily))
        self.assertFalse(daily.enabled)
        self.assertTrue(executor.paused)
        executor.device_manager.finish_native_start.assert_called_once_with(False)

    def test_game_exit_stops_current_and_queued_tasks_without_disabling_triggers(self):
        controller, executor, daily = self._standby_controller(connected=True)
        queued = self._build_task(_CustomOnetimeTask, executor)
        executor.onetime_tasks.append(queued)
        trigger = self._build_task(_DummyTriggerTask, executor)
        trigger._enabled = True
        executor.trigger_tasks = [trigger]
        executor.current_task = daily
        executor.paused = False
        daily._enabled = daily.running = daily._paused = daily.exit_after_task = True
        queued._enabled = True
        executor.onetime_task_queue = [queued]
        executor._frame = executor._last_frame = executor._frame_snapshot = object()
        executor._startup_login_pending = True
        task_login_patch.suspend_native_tasks(executor)
        self.assertTrue(executor.paused)
        self.assertTrue(trigger.enabled)
        self.assertFalse(daily.enabled or daily.paused or daily.exit_after_task)
        self.assertFalse(queued.enabled)
        self.assertEqual(executor.onetime_task_queue, [])
        self.assertIsNone(executor._frame)
        self.assertIsNone(executor._last_frame)
        self.assertIsNone(executor._frame_snapshot)
        self.assertFalse(executor._startup_login_pending)
        with self.assertRaises(TaskDisabledException):
            executor.check_enabled()
        executor._finish_task(daily, False)
        self.assertTrue(controller.do_start())
        self.assertFalse(daily.enabled or queued.enabled)
        self.assertTrue(trigger.enabled)

    def test_discard_late_frame_and_interrupt_trigger_without_losing_its_setting(self):
        _, executor, _ = self._start_during_trigger(connected=True)
        trigger = executor.current_task
        dm = executor.device_manager
        dm.native_standby = dm.native_background_paused = False

        def capture(**kwargs):
            dm.native_standby = dm.native_background_paused = True
            task_login_patch.suspend_native_tasks(executor)
            return np.ones((32, 32, 3), dtype=np.uint8)

        dm.capture_method.get_frame.side_effect = capture
        executor._snapshot_enabled = True
        with self.assertRaises(TaskDisabledException):
            executor.next_frame()
        self.assertTrue(trigger.enabled)
        self.assertTrue(executor.paused)
        self.assertIsNone(executor._last_frame)
        self.assertIsNone(executor._frame_snapshot)
        with self.assertRaises(TaskDisabledException):
            executor.check_enabled(check_pause=False)

    def test_trigger_waiting_for_missing_game_does_not_bypass_launch(self):
        controller, executor, daily = self._start_during_trigger()
        trigger = executor.current_task

        def ready():
            self.assertTrue(controller.is_task_pending(daily))
            self.assertFalse(daily.enabled)
            self.assertEqual(executor.onetime_task_queue, [])
            return True

        controller._wait_until_device_ready.side_effect = ready
        self.assertTrue(controller.do_start(daily, exit_after=True))
        executor.device_manager.do_refresh.assert_called_once_with(True)
        self.launch_game.assert_called_once_with(
            "game.exe", arguments="-start=azurpromilia_launcher", start_method="os.startfile"
        )
        controller._wait_until_device_ready.assert_called_once()
        self.assertEqual(executor.onetime_task_queue, [daily])
        self.assertTrue(daily.exit_after_task)
        self.assertIs(executor.current_task, trigger)
        self.assertTrue(trigger.enabled)

    def test_reopened_game_with_disconnected_capture_refreshes_before_queueing(self):
        controller, executor, daily = self._start_during_trigger(connected=True)
        dm = executor.device_manager
        dm.capture_method.connected.return_value = False
        self.assertTrue(controller.do_start(daily))
        dm.do_refresh.assert_called_once_with(True)
        self.launch_game.assert_not_called()
        controller._wait_until_device_ready.assert_called_once()
        self.assertEqual(executor.onetime_task_queue, [daily])

    def test_changed_hwnd_refreshes_even_when_old_capture_still_reports_connected(self):
        controller, executor, daily = self._start_during_trigger(connected=True)
        dm = executor.device_manager
        dm.get_preferred_device.return_value["real_hwnd"] = 41
        self.assertTrue(controller.do_start(daily))
        dm.do_refresh.assert_called_once_with(True)
        self.launch_game.assert_not_called()
        self.assertEqual(executor.onetime_task_queue, [daily])

    def test_live_window_with_failed_capture_probe_does_not_launch_second_game(self):
        controller, executor, daily = self._start_during_trigger(connected=True)
        dm = executor.device_manager
        dm.get_preferred_device.return_value["connected"] = False
        dm.capture_method.connected.return_value = False
        controller._wait_until_device_ready.return_value = False
        self.assertFalse(controller.do_start(daily))
        self.launch_game.assert_not_called()
        controller._wait_until_device_ready.assert_called_once_with()
        self.assertFalse(daily.enabled)
        self.assertEqual(executor.onetime_task_queue, [])

    def test_minimized_game_with_zero_capture_handle_is_reused_for_daily(self):
        controller, executor, daily = self._start_during_trigger()
        self.find_window.return_value = 73
        with (
            patch("win32gui.IsIconic", side_effect=[True, False]),
            patch("win32gui.GetClientRect", return_value=(0, 0, 1920, 1080)),
            patch("win32gui.ClientToScreen", return_value=(57, 89)),
            patch("win32api.MonitorFromWindow", return_value=1),
            patch("win32api.GetMonitorInfo", return_value={"Monitor": (0, 0, 3840, 2160)}),
            patch("win32gui.SetForegroundWindow") as activate,
            patch("src.patches.window_capture_patch.reset_restored_wgc") as reset,
        ):
            self.assertTrue(controller.do_start(daily))
        self.find_window.assert_called_once()
        self.show.assert_called_once_with(73, win32con.SW_SHOWNOACTIVATE)
        reset.assert_called_once_with(73)
        self.move.assert_not_called()
        activate.assert_not_called()
        self.launch_game.assert_not_called()
        controller._wait_until_device_ready.assert_called_once_with()
        self.assertEqual(executor.onetime_task_queue, [daily])
        self.mock_communicate.starting_emulator.emit.assert_called_once_with(True, None, 0)

    def test_connected_trigger_with_offscreen_window_recovers_without_resizing_or_activating(self):
        controller, executor, daily = self._start_during_trigger(connected=True)
        executor.device_manager.hwnd_window.pos_valid = False
        self.find_window.return_value = 73
        with (
            patch("win32gui.IsIconic", return_value=False),
            patch("win32gui.GetClientRect", return_value=(0, 0, 1920, 1080)),
            patch("win32gui.ClientToScreen", return_value=(-2800, 150)),
            patch("win32gui.GetWindowRect", return_value=(-2810, 110, -870, 1240)),
            patch("win32api.MonitorFromWindow", return_value=2),
            patch("win32api.GetMonitorInfo", return_value={"Monitor": (-2560, 0, 0, 1440)}),
        ):
            self.assertTrue(controller.do_start(daily))
        self.show.assert_not_called()
        self.move.assert_called_once_with(
            73, 0, -2250, 140, 0, 0, win32con.SWP_NOSIZE | win32con.SWP_NOZORDER | win32con.SWP_NOACTIVATE
        )
        controller._wait_until_device_ready.assert_called_once_with()
        self.launch_game.assert_not_called()

    def test_no_window_but_local_game_process_waits_without_marking_fresh_launch(self):
        controller, executor, _ = self._standby_controller()
        self.processes.return_value = [SimpleNamespace(info={"pid": 123, "name": "azurpromiliaJP.EXE"})]
        self.assertTrue(controller.do_start())
        self.session.assert_called_once_with(123)
        self.launch_game.assert_not_called()
        controller._wait_until_started_window_stable.assert_not_called()
        controller._wait_until_device_ready.assert_called_once_with()
        self.assertFalse(executor._startup_login_launched)
        self.show.assert_not_called()

    def test_game_in_another_session_does_not_block_local_launch(self):
        controller, executor, _ = self._standby_controller()
        self.processes.return_value = [SimpleNamespace(info={"pid": 123, "name": "AzurPromilia.exe"})]
        self.session.return_value = 3
        self.assertTrue(controller.do_start())
        self.session.assert_called_once_with(123)
        self.launch_game.assert_called_once()
        self.assertTrue(executor._startup_login_launched)

    def test_screenshot_does_not_restore_or_launch_minimized_game(self):
        controller, executor, _ = self._standby_controller()
        task = self._build_task(TestScreenshotTask, executor)
        executor.onetime_tasks = [task]
        self.find_window.return_value = 73
        controller._wait_until_device_ready.return_value = False
        with patch("win32gui.IsIconic", return_value=True):
            self.assertFalse(controller.do_start(task))
        self.launch_game.assert_not_called()
        self.show.assert_not_called()
        self.move.assert_not_called()
        self.assertFalse(task.enabled)
        self.assertTrue(executor.device_manager.native_standby)

    def test_cancelled_relaunch_does_not_queue_daily_or_retain_exit_after(self):
        controller, executor, daily = self._start_during_trigger()

        def cancel():
            self.assertTrue(controller.cancel_task(daily))
            return False

        controller._wait_until_started_window_stable.side_effect = cancel
        self.assertFalse(controller.do_start(daily, exit_after=True))
        self.assertFalse(daily.enabled)
        self.assertFalse(daily.exit_after_task)
        self.assertEqual(executor.onetime_task_queue, [])
        self.assertFalse(controller.is_task_pending(daily))

    def test_connected_trigger_and_running_onetime_task_keep_fast_queue(self):
        for connected in (True, False):
            with self.subTest(connected=connected):
                controller, executor, daily = self._start_during_trigger(connected=connected)
                if not connected:
                    executor.current_task = self._build_task(_CustomOnetimeTask, executor)
                self.assertTrue(controller.do_start(daily))
                executor.device_manager.do_refresh.assert_not_called()
                self.launch_game.assert_not_called()
                self.assertEqual(executor.onetime_task_queue, [daily])

    def test_trigger_reconnect_does_not_launch_local_game_for_remote_devices(self):
        for device in ("browser", "child_session"):
            with self.subTest(device=device):
                controller, executor, daily = self._start_during_trigger()
                dm = executor.device_manager
                if device == "browser":
                    dm.get_preferred_device.return_value["device"] = "browser"
                else:
                    dm.uses_child_session.return_value = True
                self.assertTrue(controller.do_start(daily))
                dm.do_refresh.assert_not_called()
                self.launch_game.assert_not_called()
                self.assertEqual(executor.onetime_task_queue, [daily])

    def test_run_bar_pause_keeps_the_same_live_queue(self):
        self._isolate_queue()
        ex = _make_executor()
        host = self._build_task(SuperQueueTask, ex)
        ex.current_task = host
        ex.onetime_tasks = [host]
        host._enabled = True
        member = Member("route", "demo")
        host._load(Plan((member,), production=False))
        run = host.queue.acquire(member.id, 10)
        ex.pause()
        self.assertTrue(ex.paused)
        ex.start()
        self.assertFalse(ex.paused)
        self.assertIs(host.queue.state.runs[member.id], run)

    def test_game_launch_cannot_drain_a_conflicting_request_into_the_queue(self):
        ex = _make_executor(paused=True)
        host = self._build_task(SuperQueueTask, ex)
        other = self._build_task(HomeInventoryTask, ex)
        ex.onetime_tasks = [host, other]
        host.pending_plan = Plan()
        self.enterContext(patch.object(og, "executor", ex))
        self.enterContext(patch.object(og, "device_manager", Mock()))
        self.enterContext(patch.object(start_controller, "Handler"))
        self.enterContext(patch.object(start_controller, "communicate"))
        controller = start_controller.StartController({}, ex.exit_event)

        def launch(**kwargs):
            controller.start(other)
            self.assertFalse(controller.is_task_pending(other))
            return True

        with (
            patch.object(controller, "start_device", side_effect=launch) as start,
            patch.object(controller, "check_auto_hdr"),
            patch.object(controller, "check_gpu_driver_post_processing"),
        ):
            self.assertTrue(controller.do_start(host))
            start.assert_called_once()
        self.assertTrue(host.enabled)
        self.assertFalse(other.enabled)
        controller._mark_task_enabled(other)
        self.assertFalse(other.enabled)
        self.assertEqual(ex.onetime_task_queue, [host])

    def test_cancelled_callback_cannot_start_a_new_request_for_the_same_host(self):
        ex = _make_executor(paused=True)
        controller = self._build_controller(ex, connected=True)
        host = self._build_task(SuperQueueTask, ex)
        ex.onetime_tasks = [host]
        host.pending_plan = Plan()
        host.queue_request_id = "first"
        self.assertTrue(controller.start(host))
        stale = controller.handler.post.call_args.args[0]
        self.assertTrue(controller.cancel_task(host))
        host.pending_plan = Plan()
        host.queue_request_id = "second"
        self.assertTrue(controller.start(host))
        current = controller.handler.post.call_args.args[0]
        self.assertFalse(stale())
        self.assertTrue(controller.is_task_pending(host))
        self.assertFalse(host.enabled)
        with patch.object(controller, "start_device", return_value=True):
            self.assertTrue(current())
        self.assertFalse(controller.is_task_pending(host))
        self.assertEqual(ex.onetime_task_queue, [host])

    def test_abandoned_wake_releases_only_its_own_request_without_a_desktop_tab(self):
        from src.super_queue.control import prepare_start
        from src.super_queue.model import Schedule

        ex = _make_executor(paused=True)
        controller = self._build_controller(ex, connected=True)
        host = self._build_task(SuperQueueTask, ex)
        ex.onetime_tasks = [host]
        plan = Plan((Member("daily_step", "seed", schedule=Schedule(wake=True)),))
        for cancelled in (False, True):
            prepare_start(host, plan, wake_token="a" * 64, pending=controller.is_task_pending)
            self.assertTrue(controller.start(host))
            launch = controller.handler.post.call_args.args[0]
            if cancelled:
                self.assertTrue(controller.cancel_task(host))
            with patch.object(controller, "start_device", return_value=False):
                self.assertFalse(launch())
            self.assertIsNone(host.pending_wake_token)
            self.assertIsNone(host.pending_plan)
            self.assertIsNone(host.queue_request_id)
        prepare_start(host, Plan(), pending=controller.is_task_pending)
        self.assertIsNotNone(host.pending_plan)

    def test_pending_preset_blocks_queue_and_input_jobs_but_not_screenshot(self):
        ex = _make_executor(paused=True)
        controller = self._build_controller(ex, connected=True)
        self.enterContext(patch.object(og, "app", SimpleNamespace(start_controller=controller, tr=str)))
        daily = self._build_task(DailyTask, ex)
        host = self._build_task(SuperQueueTask, ex)
        host.pending_plan = Plan()
        ex.onetime_tasks = [daily, host]
        self.assertTrue(controller.start(0))
        self.assertFalse(controller.start(host))
        self.assertFalse(controller.is_task_pending(host))
        with self.assertRaises(ExecutorBusyException):
            ex.acquire_exclusive("mcp:run")
        with self.assertRaises(ExecutorBusyException):
            ex.submit(lambda: None, name="Route editor")
        capture = ex.submit(lambda: None, name="mcp:screenshot")
        self.assertEqual(ex._job_queue, [capture])
        self.assertTrue(controller.is_task_pending(daily))
        self.assertIsNone(ex.exclusive_owner)

    def test_unarmed_hosts_and_shiny_protected_starts_are_rejected(self):
        ex = _make_executor(paused=True)
        controller = self._build_controller(ex, connected=True)
        host = self._build_task(SuperQueueTask, ex)
        terminal = self._build_task(HomeProductionTask, ex)
        ex.onetime_tasks = [host, terminal]
        for task in (host, terminal):
            self.assertFalse(controller.start(task))
            self.assertFalse(controller.is_task_pending(task))
        host.pending_plan = Plan()
        self.shiny.return_value = True
        self.assertFalse(controller.start(host))
        self.assertFalse(controller.do_start(host))
        self.assertFalse(controller.do_start())
        controller.handler.post.assert_not_called()
        self.launch_game.assert_not_called()
        self.assertTrue(ex.paused)
        self.assertFalse(host.enabled)

    def test_stopped_handler_does_not_leave_a_pending_request(self):
        ex = _make_executor(paused=True)
        controller = self._build_controller(ex, connected=True)
        daily = self._build_task(DailyTask, ex)
        ex.onetime_tasks = [daily]
        controller.handler.post.return_value = None
        self.assertFalse(controller.start(daily))
        self.assertFalse(controller.is_task_pending(daily))
        self.assertFalse(controller.starting)

    def test_resuming_a_preset_keeps_its_borrowed_host_and_member(self):
        ex = _make_executor(paused=True)
        controller = self._build_controller(ex, connected=True)
        owner = self._build_task(DailyTask, ex)
        host = self._build_task(SuperQueueTask, ex)
        member = self._build_task(HomeDailyTask, ex)
        ex.onetime_tasks = [owner, host, member]
        ex.current_task = owner
        host.preset_owner = owner
        host.queue_context = member.queue_context = SimpleNamespace(host=host)
        host._enabled = member._enabled = owner._enabled = owner._paused = True
        self.assertTrue(controller.do_start(owner))
        self.assertFalse(owner.paused)
        self.assertTrue(member.enabled and host.enabled)
        self.assertEqual(ex.onetime_task_queue, [])
        self.launch_game.assert_not_called()

    def test_protection_during_launch_rejects_enable_without_resuming_the_executor(self):
        ex = _make_executor(paused=True)
        controller = self._build_controller(ex, connected=True)
        daily = self._build_task(DailyTask, ex)
        ex.onetime_tasks = [daily]

        def protect(**kwargs):
            self.shiny.return_value = True
            return True

        with patch.object(controller, "start_device", side_effect=protect):
            self.assertFalse(controller.do_start(daily))
        self.assertFalse(daily.enabled)
        self.assertFalse(controller.is_task_pending(daily))
        self.assertTrue(ex.paused)
        self.assertEqual(ex.onetime_task_queue, [])

    def test_shiny_hold_during_queue_wait_blocks_backend_before_focus(self):
        ex = _make_executor()
        task = ex.current_task = self._build_task(DailyTask, ex)
        task.ensure_main = Mock()
        self.shiny.return_value = True
        with self.assertRaises(TaskDisabledException):
            ex._prepare_task_for_run(False)
        ex.interaction.on_run.assert_not_called()
        task.ensure_main.assert_not_called()

    def test_trigger_only_start_from_launched_game_logs_in_before_trigger_runs(self):
        executor = _make_executor(paused=True)
        trigger = self._build_task(_DummyTriggerTask, executor)
        trigger._enabled = True
        executor.trigger_tasks = [trigger]
        executor.next_frame = Mock(return_value=np.zeros((1080, 1920, 3), dtype=np.uint8))

        self._run_controller_start(connected=False, task=None, executor=executor)
        self.assertTrue(getattr(executor, "_startup_login_pending", False))
        self.assertTrue(getattr(executor, "_startup_login_launched", False))

        timeline = [
            (0.0, page_login),
            (2.0, "loading"),
            (20.0, page_small_month_card),
            (23.0, page_claim_popup),
            (25.0, page_main),
            (25.8, page_main),
            (26.6, page_main),
        ]
        helper_cls = task_login_patch._StartupLoginHelper
        recorded = []

        def make_helper(ex, app):
            helper = helper_cls(ex, app)
            nonlocal recorded
            recorded = self._wire_login_timeline(helper, timeline)
            return helper

        with patch.object(task_login_patch, "_StartupLoginHelper", side_effect=make_helper):
            executor.execute()

        self.assertEqual(recorded, [page_login, page_small_month_card, page_claim_popup])
        self.assertEqual(trigger.ran, 1)
        executor.device_manager.interaction.on_run.assert_called_once_with()

    def test_trigger_only_start_already_connected_on_login_or_month_card_runs_ensure_main(self):
        for visible_page in (page_login, page_small_month_card, "loading"):
            with self.subTest(visible=str(visible_page)):
                executor = _make_executor(paused=True)
                trigger = self._build_task(_DummyTriggerTask, executor)
                trigger._enabled = True
                executor.trigger_tasks = [trigger]
                frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
                executor.next_frame = Mock(return_value=frame)

                self._run_controller_start(connected=True, task=None, executor=executor)
                helper = task_login_patch._StartupLoginHelper(executor, SimpleNamespace(tr=str))
                executor._frame = frame
                helper.is_loading_screen = lambda frame=None, v=visible_page: v == "loading"
                helper.ui_page_appear = lambda page, v=visible_page: page is v
                helper._has_login_out_button = lambda frame=None: False
                helper.ensure_main = Mock()

                with patch.object(task_login_patch, "_StartupLoginHelper", return_value=helper):
                    executor.execute()

                helper.ensure_main.assert_called_once_with(esc=True, time_out=90.0)
                self.assertEqual(trigger.ran, 1)

    def test_trigger_only_start_already_in_game_does_not_click_or_escape(self):
        for visible_page in (page_main, page_home, None):
            with self.subTest(visible=str(visible_page)):
                executor = _make_executor(paused=True)
                trigger = self._build_task(_DummyTriggerTask, executor)
                trigger._enabled = True
                executor.trigger_tasks = [trigger]
                frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
                executor.next_frame = Mock(return_value=frame)

                self._run_controller_start(connected=True, task=None, executor=executor)
                helper = task_login_patch._StartupLoginHelper(executor, SimpleNamespace(tr=str))
                executor._frame = frame
                helper.is_loading_screen = lambda frame=None: False
                helper.ui_page_appear = lambda page, v=visible_page: page is v
                helper._has_login_out_button = lambda frame=None: False
                helper.ensure_main = Mock()

                with patch.object(task_login_patch, "_StartupLoginHelper", return_value=helper):
                    executor.execute()

                helper.ensure_main.assert_not_called()
                executor.device_manager.interaction.on_run.assert_not_called()
                self.assertEqual(trigger.ran, 1)

    def test_onetime_start_does_not_arm_trigger_startup_login(self):
        executor = _make_executor(paused=True)
        daily = self._build_task(DailyTask, executor)
        executor.onetime_tasks = [daily]

        self._run_controller_start(connected=False, task=daily, executor=executor)
        self.assertFalse(getattr(executor, "_startup_login_pending", False))

    def test_startup_login_waits_until_capture_available_when_not_launched(self):
        executor = _make_executor(paused=True)
        executor.device_manager.capture_method.connected.return_value = False
        self._run_controller_start(connected=True, task=None, executor=executor)
        self.assertTrue(getattr(executor, "_startup_login_pending", False))

        # 窗口暂不可捕获时保留待检查标记，不丢失登录检测机会。
        self.assertEqual(executor.next_task(), (None, False, False))
        self.assertTrue(getattr(executor, "_startup_login_pending", False))

    def test_startup_login_helper_interrupts_on_pause_job_or_onetime_task(self):
        executor = _make_executor(paused=False)
        helper = task_login_patch._StartupLoginHelper(executor, SimpleNamespace(tr=str))

        executor.paused = True
        with self.assertRaises(TaskDisabledException):
            helper.sleep(1.0)
        executor.paused = False

        executor._job_queue.append(object())
        with self.assertRaises(TaskDisabledException):
            helper.next_frame()
        executor._job_queue.clear()

        onetime = self._build_task(_CustomOnetimeTask, executor)
        onetime._enabled = True
        executor.onetime_tasks = [onetime]
        with self.assertRaises(TaskDisabledException):
            helper.sleep(1.0)

    def test_startup_login_failure_does_not_crash_executor(self):
        executor = _make_executor(paused=True)
        trigger = self._build_task(_DummyTriggerTask, executor)
        trigger._enabled = True
        executor.trigger_tasks = [trigger]
        executor.next_frame = Mock(return_value=np.zeros((1080, 1920, 3), dtype=np.uint8))

        self._run_controller_start(connected=False, task=None, executor=executor)
        helper = task_login_patch._StartupLoginHelper(executor, SimpleNamespace(tr=str))
        helper.ensure_main = Mock(side_effect=WaitFailedException("timed out"))

        with patch.object(task_login_patch, "_StartupLoginHelper", return_value=helper):
            executor.execute()

        helper.ensure_main.assert_called_once()
        self.mock_communicate.notification.emit.assert_called_once()
        self.assertEqual(trigger.ran, 1)

    def test_check_resolution_propagates_task_disabled_and_finished(self):
        for error in (TaskDisabledException(), FinishedException()):
            with self.subTest(error=type(error).__name__):
                task = self._build_task(_CustomOnetimeTask)
                task.next_frame = Mock(side_effect=error)
                with self.assertRaises(type(error)):
                    task._stable_resolution()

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

        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
        feature_set = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        executor = _make_executor()
        executor.feature_set = feature_set
        task = self._build_task(HomeInventoryTask, executor)
        executor.onetime_tasks = [task]

        timeline = iter(
            [
                (0.0, frames_by_name["login"]),
                (2.0, frames_by_name["main"]),
                (2.8, frames_by_name["card"]),
                (4.5, frames_by_name["main"]),
                (5.5, frames_by_name["claim"]),
                (7.5, frames_by_name["main"]),
                (8.3, frames_by_name["main"]),
                (9.1, frames_by_name["main"]),
            ]
        )
        now = 0.0
        clicked_boxes = []

        def next_frame():
            nonlocal now
            now, frame = next(timeline, (now + 0.5, frames_by_name["main"]))
            executor._frame = frame
            return frame

        def advance(timeout):
            nonlocal now
            now += timeout
            return True

        task.check_resolution = Mock()
        task.active_time = lambda: now
        task.sleep = advance
        task.next_frame = next_frame
        task.click = Mock(side_effect=lambda box, *a, **kw: clicked_boxes.append(box) or True)
        task.back = Mock()
        executor.next_frame = Mock(return_value=frames_by_name["main"])

        ran = []

        def fake_run():
            ran.append((task._logged_in, len(clicked_boxes)))
            executor.exit_event.set()

        task.run = fake_run
        task._enabled = True
        executor.enqueue_onetime_task(task)
        executor.execute()

        self.assertEqual(ran, [(True, 3)])
        task.back.assert_not_called()

    def test_install_is_idempotent_and_registered_in_startup_patches(self):
        before_prepare = TaskExecutor._prepare_task_for_run
        before_start = TaskExecutor.start
        before_pause = TaskExecutor.pause
        before_next = TaskExecutor.next_task
        before_do_start = start_controller.StartController._do_start
        before_request = start_controller.StartController.start
        before_enable = start_controller.StartController._mark_task_enabled
        before_start_device = start_controller.StartController.start_device

        task_login_patch.install_task_login_patch()

        self.assertIs(TaskExecutor._prepare_task_for_run, before_prepare)
        self.assertIs(TaskExecutor.start, before_start)
        self.assertIs(TaskExecutor.pause, before_pause)
        self.assertIs(TaskExecutor.next_task, before_next)
        self.assertIs(start_controller.StartController._do_start, before_do_start)
        self.assertIs(start_controller.StartController.start, before_request)
        self.assertIs(start_controller.StartController._mark_task_enabled, before_enable)
        self.assertIs(start_controller.StartController.start_device, before_start_device)

        source = inspect.getsource(startup_patches.install_startup_patches)
        self.assertIn("install_task_login_patch()", source)


if __name__ == "__main__":
    unittest.main()
