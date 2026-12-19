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

from src.config import config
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
