"""Drive the startup controller with offline frames, a simulated launcher and no real game window."""

import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok import og
from ok.core import start_controller
from ok.device.capture import BitBltCaptureMethod, WindowsGraphicsCaptureMethod
from ok.feature.FeatureSet import FeatureSet

from src.account.session import bind_session, session_account
from src.config import config
from src.interaction.cloud_game import CloudCapture
from src.patches import start_login_page_patch
from src.patches.native_standby import NativeDeviceManager, _NativeWindow

ROOT = Path(__file__).resolve().parents[1]


class TestStartLoginPagePatch(unittest.TestCase):
    def setUp(self):
        cls = start_controller.StartController
        for name in (
            "start_device",
            "_wait_until_device_ready",
            "check_device_error",
            "check_resolution",
            "_wait_until_login_page",
            "LOGIN_PAGE_POLL_INTERVAL",
            "LOGIN_PAGE_REFRESH_INTERVAL",
            "LOGIN_PAGE_ERROR_LOG_INTERVAL",
            "LOGIN_PAGE_CAPTURE_BUSY_WAIT",
        ):
            self.enterContext(patch.object(cls, name, getattr(cls, name, None), create=True))
        self.enterContext(patch.object(start_login_page_patch, "_PATCH_INSTALLED", False))
        start_login_page_patch.install_start_login_page_patch()

        self.login = cv2.imread(str(ROOT / "ok_templates/screenshot_20261201_194738.png"))
        self.assertIsNotNone(self.login)
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 allows split templates without a COCO file.
        features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        self.executor = Mock(exclusive_owner=None, current_task=None, feature_set=features)
        self.executor.get_all_tasks.return_value = []
        self.executor.check_frame_and_resolution.return_value = (True, "1920x1080")
        self.dm = Mock()
        self.dm.uses_child_session.return_value = False
        self.dm.get_exe_path.return_value = "AzurPromilia.exe"
        settings = Mock()
        settings.get_config.return_value = {"Launch with DX11": False}
        self.enterContext(patch.multiple(og, device_manager=self.dm, executor=self.executor, global_config=settings))
        self.enterContext(patch.object(start_controller, "Handler"))
        self.enterContext(patch.object(start_controller, "is_admin", return_value=True))
        self.enterContext(patch.object(start_controller, "communicate"))
        self.enterContext(patch("src.core.game_window.local_capture_hwnd", side_effect=lambda window: window.hwnd))
        self.launch = self.enterContext(patch.object(start_controller, "execute", return_value=True))

    def controller(self, capture, *, connected):
        self.dm.capture_method = capture
        self.dm.hwnd_window = capture.hwnd_window
        self.dm.get_preferred_device.return_value = {"device": "windows", "connected": connected, "nick": "game"}
        stop = threading.Event()
        # Login waits indefinitely in production. Bound a broken test independently of frame timing.
        watchdog = threading.Timer(5, stop.set)
        watchdog.start()
        self.addCleanup(watchdog.cancel)
        controller = start_controller.StartController(config, stop)
        self.enterContext(patch.object(controller, "LOGIN_PAGE_POLL_INTERVAL", 0.001))
        self.enterContext(patch.object(controller, "_wait_until_started_window_stable", return_value=True))
        self.enterContext(patch.object(controller, "check_auto_hdr"))
        self.enterContext(patch.object(controller, "_start_gpu_driver_post_processing_check"))
        return controller

    def test_start_only_enqueues_after_login_and_discards_a_late_frame_on_cancel(self):
        for backend in (BitBltCaptureMethod, WindowsGraphicsCaptureMethod):
            for result in ("login", "cancel", "exit"):
                with self.subTest(backend=backend.__name__, result=result):
                    self.executor.reset_mock()
                    self.launch.reset_mock()
                    capture = Mock(spec=backend)
                    capture.hwnd_window = Mock(hwnd=73, top_hwnd=73, pos_valid=True)
                    capture.connected.return_value = True
                    controller = self.controller(capture, connected=False)
                    task = Mock(enabled=False, paused=False, executor=self.executor)
                    pending = []

                    def next_frame(**kwargs):
                        pending.append(controller.is_task_pending(task))
                        if len(pending) == 1:
                            return np.zeros_like(self.login)
                        if len(pending) == 2:
                            return None
                        if result == "cancel":
                            controller.cancel_start()
                        elif result == "exit":
                            controller.exit_event.set()
                        return self.login

                    capture.get_frame.side_effect = next_frame
                    self.assertEqual(controller.do_start(task), result == "login")
                    self.launch.assert_called_once_with(
                        "AzurPromilia.exe", arguments="-start=azurpromilia_launcher", start_method="os.startfile"
                    )
                    self.assertEqual(pending, [True, True, True])
                    self.assertFalse(controller.is_task_pending(task))
                    capture.hwnd_window.bring_to_front.assert_not_called()
                    if result == "login":
                        self.executor.enqueue_onetime_task.assert_called_once_with(task)
                        self.executor.start.assert_called_once()
                    else:
                        self.executor.enqueue_onetime_task.assert_not_called()
                        self.executor.start.assert_not_called()

    def test_native_restart_rechecks_new_window_before_enabling_pending_task(self):
        popup = cv2.imread(str(ROOT / "tests/fixtures/login/update_restart.jpg"))
        assert popup is not None
        restart = np.zeros((1080, 1920, 3), dtype=np.uint8)
        restart[420:700, 480:1440] = popup
        old = Mock(spec=WindowsGraphicsCaptureMethod)
        old.connected.return_value = True
        old.get_frame.return_value = restart
        old.hwnd_window = Mock(spec=_NativeWindow, hwnd=73, top_hwnd=73, pos_valid=True)
        old.hwnd_window.game_exited.return_value = False
        new = Mock(spec=WindowsGraphicsCaptureMethod)
        new.connected.return_value = True
        new.get_frame.side_effect = [np.zeros_like(self.login), self.login]
        new.hwnd_window = Mock(hwnd=85, top_hwnd=85, pos_valid=True)
        dm, executor = self.dm, self.executor
        controller = self.controller(old, connected=True)
        dm.__class__ = NativeDeviceManager
        dm._switch = threading.RLock()
        dm.confirm_update_restart = NativeDeviceManager.confirm_update_restart.__get__(dm)
        old.hwnd_window.device_manager = dm
        executor.ocr_lib.return_value.ocr.return_value = [[(None, ("检测到更新内容，游戏即将重启", 0.99))]]
        task = Mock(enabled=False, paused=False, executor=executor)

        def close_game(*args, **kwargs):
            old.hwnd_window.game_exited.return_value = True
            dm.capture_method = dm.hwnd_window = None
            return True

        def refresh(*args):
            if dm.hwnd_window is None:
                dm.hwnd_window = new.hwnd_window
                dm.capture_method = new

        def stable():
            self.assertIs(dm.hwnd_window, new.hwnd_window)
            self.assertTrue(controller.is_task_pending(task))
            executor.enqueue_onetime_task.assert_not_called()
            return True

        dm.interaction.click.side_effect = close_game
        dm.do_refresh.side_effect = refresh
        controller._wait_until_started_window_stable.side_effect = stable
        self.assertTrue(controller.do_start(task))
        dm.interaction.click.assert_called_once_with(1173, 670, down_time=0.05)
        self.assertIsNone(dm._update_restart_window)
        controller._wait_until_started_window_stable.assert_called_once()
        self.assertEqual(executor.check_frame_and_resolution.call_count, 2)
        self.assertEqual(new.get_frame.call_count, 2)
        executor.enqueue_onetime_task.assert_called_once_with(task)
        executor.start.assert_called_once()
        self.launch.assert_not_called()

    def cloud_controller(self):
        capture = Mock(spec=CloudCapture)
        capture.hwnd_window = Mock(hwnd=42)
        capture.session = Mock()
        capture.connected.return_value = True
        controller = self.controller(capture, connected=False)
        self.dm.cloud_selected = True
        self.dm.cloud_auto_start = False
        device = {"device": "browser", "connected": False, "nick": "cloud"}
        self.dm.get_preferred_device.return_value = device
        self.dm.capture_method = None

        def connect():
            device["connected"] = True
            self.dm.capture_method = capture
            return True

        self.dm.ensure_cloud_connected.side_effect = connect
        self.enterContext(patch.object(controller, "resize_to_requested_size"))
        self.enterContext(patch.object(start_login_page_patch, "alert_info"))
        bus = self.enterContext(patch.object(start_login_page_patch, "communicate"))
        return controller, capture, bus

    def test_cloud_default_fails_before_enqueuing_then_accepts_manual_stream(self):
        controller, capture, bus = self.cloud_controller()
        task = Mock(enabled=False, paused=False, executor=self.executor)
        capture.get_frame.return_value = None
        self.executor.onetime_tasks = [task]
        bind_session(self.executor, "previous")
        self.assertEqual(session_account(self.executor), "previous")
        with patch("cloud.stream_recovery._page", return_value="start") as page:
            self.assertFalse(controller.do_start(task))
            self.assertEqual(session_account(self.executor), "")
            page.assert_called_once_with(capture.session)
            self.assertIn("手动点击", bus.starting_emulator.emit.call_args.args[1])
            self.executor.enqueue_onetime_task.assert_not_called()
            self.executor.start.assert_not_called()
            capture.session.close.assert_not_called()
            capture.get_frame.return_value = self.login
            self.assertTrue(controller.do_start(task))
            self.assertEqual(session_account(self.executor), "")
            self.assertEqual(page.call_count, 1)
            self.executor.enqueue_onetime_task.assert_called_once_with(task)
            self.assertFalse(controller._last_start_entered_cloud)
            self.launch.assert_not_called()

    def test_missing_cloud_frames_wait_through_queue_but_stop_when_back_in_lobby(self):
        controller, capture, bus = self.cloud_controller()
        now = 0
        frames = iter([np.zeros_like(self.login), None, None, None, self.login])

        def frame(**kwargs):
            nonlocal now
            now += 16
            return next(frames)

        capture.get_frame.side_effect = frame
        with (
            patch("cloud.stream_recovery.enter_cloud_stream", return_value=(True, True, None)),
            patch("cloud.stream_recovery._page", side_effect=["queue", "start"]) as read,
            patch.object(start_login_page_patch, "time") as clock,
        ):
            clock.monotonic.side_effect = lambda: now
            self.assertFalse(controller.start_device())
        self.assertEqual(read.call_count, 2)
        self.assertEqual(capture.get_frame.call_count, 4)
        self.assertIn("超时", bus.starting_emulator.emit.call_args.args[1])
        self.dm.ensure_cloud_connected.assert_called_once()

    def test_cloud_unknown_ready_page_times_out_without_clicking_or_enabling_task(self):
        controller, capture, bus = self.cloud_controller()
        task = Mock(enabled=False, paused=False, executor=self.executor)
        capture.get_frame.return_value = cv2.imread(str(ROOT / "ok_templates/screenshot_20261127_221520.png"))
        self.assertIsNotNone(capture.get_frame.return_value)
        with (
            patch("cloud.stream_recovery.enter_cloud_stream", return_value=(True, True, None)),
            patch.object(start_login_page_patch, "CLOUD_READY_TIMEOUT", 0),
        ):
            self.assertFalse(controller.do_start(task))
        self.assertIn("超时", bus.starting_emulator.emit.call_args.args[1])
        self.dm.interaction.click.assert_not_called()
        self.executor.enqueue_onetime_task.assert_not_called()

    def test_cloud_launch_accepts_ready_pages_after_first_loading_frame(self):
        controller, capture, bus = self.cloud_controller()
        for filename in (
            "ok_templates/screenshot_20261201_194738.png",
            "ok_templates/screenshot_20260918_224930.png",
            "ok_templates/screenshot_20261208_164835.png",
            "ok_templates/screenshot_20260925_123947.png",
            "tests/fixtures/home/main_hud_bright.png",
        ):
            with self.subTest(filename=filename):
                frame = cv2.imread(str(ROOT / filename))
                self.assertIsNotNone(frame)
                capture.get_frame.side_effect = [np.zeros_like(frame), frame]
                with patch("cloud.stream_recovery.enter_cloud_stream", return_value=(True, True, None)) as enter:
                    self.assertTrue(controller.start_device())
                self.assertIs(enter.call_args.kwargs["device_manager"], self.dm)
                self.assertTrue(controller._last_start_entered_cloud)
                self.assertFalse(controller._wait_login_page_after_ready)
                self.assertIsNone(controller._cloud_start_capture)
        self.launch.assert_not_called()
        bus.starting_emulator.emit.assert_not_called()

    def test_cloud_connection_error_cancel_and_closed_capture_do_not_relaunch(self):
        controller, capture, bus = self.cloud_controller()
        task = Mock(enabled=False, paused=False, executor=self.executor)
        connect = self.dm.ensure_cloud_connected.side_effect
        self.dm.ensure_cloud_connected.side_effect = OSError("browser not found")
        self.assertFalse(controller.do_start(task))
        self.assertEqual(bus.starting_emulator.emit.call_args.args[1], "browser not found")
        self.dm.ensure_cloud_connected.side_effect = connect

        def cancel(**kwargs):
            controller.cancel_start()
            return self.login

        capture.get_frame.side_effect = cancel
        self.assertFalse(controller.do_start(task))

        def close(**kwargs):
            capture.connected.return_value = False
            return np.zeros_like(self.login)

        capture.get_frame.side_effect = close
        with patch("cloud.stream_recovery.enter_cloud_stream", return_value=(True, True, None)):
            self.assertFalse(controller.do_start(task))
        self.assertIn("已关闭", bus.starting_emulator.emit.call_args.args[1])
        self.assertEqual(self.dm.ensure_cloud_connected.call_count, 3)
        self.executor.enqueue_onetime_task.assert_not_called()
        self.executor.start.assert_not_called()
        self.launch.assert_not_called()
