import threading
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok import og
from ok.device.capture import CAPTURE_BUSY_WAIT

from src.config import config
from src.core import game_window
from src.patches import manual_screenshot_patch as integration
from src.tasks.test.test_screenshot_task import TestScreenshotTask


class TestManualScreenshot(unittest.TestCase):
    def setUp(self):
        self.front = 12
        self.minimized = False
        self.pixels = np.full((32, 32, 3), 40, np.uint8)
        self.window = Mock(hwnd=73, top_hwnd=73)
        self.method = Mock(hwnd_window=self.window)
        self.method.get_frame.return_value = self.pixels
        self.device = SimpleNamespace(capture_method=self.method, hwnd_window=self.window)
        self.enterContext(patch.object(game_window.win32gui, "GetForegroundWindow", side_effect=lambda: self.front))
        self.enterContext(patch.object(game_window.win32gui, "IsWindow", side_effect=lambda hwnd: hwnd in (73, 74)))
        self.enterContext(patch.object(game_window.win32gui, "IsIconic", side_effect=lambda _: self.minimized))
        self.show = self.enterContext(patch.object(game_window.win32gui, "ShowWindow"))
        self.activate = self.enterContext(patch.object(game_window.win32gui, "SetForegroundWindow"))

    def tearDown(self):
        self.window.bring_to_front.assert_not_called()
        self.show.assert_not_called()
        self.activate.assert_not_called()

    def test_only_window_capture_backends_are_configured(self):
        self.assertEqual(config["windows"]["capture_method"], ["WGC", "BitBlt_RenderFull"])

    def test_background_capture_accepts_focus_changes_and_requests_each_frame(self):
        def capture(*, busy_wait):
            self.assertEqual(busy_wait, CAPTURE_BUSY_WAIT)
            self.front = 73 if self.front == 12 else 12
            return self.pixels.copy()

        self.method.get_frame.side_effect = capture
        first = game_window.capture_manual_frame(self.device)
        second = game_window.capture_manual_frame(self.device)
        self.assertIsNot(first, second)
        self.assertEqual(self.front, 12)

    def test_minimized_or_missing_window_is_not_restored_or_read(self):
        self.minimized = True
        with self.assertRaises(game_window.ManualCaptureError):
            game_window.capture_manual_frame(self.device)
        self.minimized = False
        self.window.hwnd = 0
        with self.assertRaises(game_window.ManualCaptureError):
            game_window.capture_manual_frame(self.device)
        self.method.get_frame.assert_not_called()

    def test_rejects_frame_if_target_changes_or_is_minimized(self):
        for field in ("capture_method", "hwnd_window", "method_window", "hwnd", "minimized"):
            with self.subTest(field=field):

                def change(**kwargs):
                    if field == "hwnd":
                        self.window.hwnd = 74
                    elif field == "method_window":
                        self.method.hwnd_window = Mock()
                    elif field == "minimized":
                        self.minimized = True
                    else:
                        setattr(self.device, field, Mock())
                    return self.pixels

                self.method.get_frame.side_effect = change
                with self.assertRaises(game_window.ManualCaptureError):
                    game_window.capture_manual_frame(self.device)
                self.device.capture_method = self.method
                self.device.hwnd_window = self.window
                self.method.hwnd_window = self.window
                self.window.hwnd = 73
                self.minimized = False

    def test_lookup_prefers_the_selected_game_window_and_filters_other_processes(self):
        def enumerate_windows(callback, data):
            for handle in (12, 73, 99):
                callback(handle, data)

        with (
            patch.object(game_window.win32gui, "EnumWindows", side_effect=enumerate_windows),
            patch.object(game_window.win32gui, "IsWindowVisible", return_value=True),
            patch.object(game_window.win32gui, "GetClassName", return_value="UnityWndClass"),
            patch.object(game_window.win32gui, "GetWindowRect", return_value=(0, 0, 1920, 1080)),
            patch.object(game_window.win32process, "GetWindowThreadProcessId", side_effect=lambda hwnd: (1, hwnd)),
            patch.object(
                game_window.psutil,
                "Process",
                side_effect=lambda pid: SimpleNamespace(name=lambda: "other.exe" if pid == 99 else "game.exe"),
            ),
        ):
            settings = {"exe": "game.exe", "hwnd_class": "UnityWndClass"}
            self.assertEqual(game_window.find_game_hwnd(settings, timeout=0, preferred_hwnd=73), 73)
            self.assertEqual(game_window.find_game_hwnd(settings, timeout=0, preferred_hwnd=99), 12)

    def test_screenshot_task_saves_only_the_fresh_frame(self):
        task = Mock(config={}, executor=SimpleNamespace(device_manager=self.device))
        task.tr.side_effect = str
        self.assertFalse(TestScreenshotTask.needs_frame)
        TestScreenshotTask.run(task)
        task.screenshot.assert_called_once_with("test_shot", frame=self.pixels)
        self.device.hwnd_window = None
        TestScreenshotTask.run(task)
        task.screenshot.assert_called_once()
        task.log_warning.assert_called_once()

    def test_framework_screenshot_template_and_manual_ocr_entry_points(self):
        diagnostics, templates = integration.diagnostics, integration.TemplateTab
        self.enterContext(patch.multiple(diagnostics, capture=Mock(), _ocr_log=Mock()))
        self.enterContext(patch.object(templates, "save_template_screenshot"))
        self.enterContext(patch.object(integration.DiagnosisPage, "run_ocr"))
        integration.install_manual_screenshot_patch()
        shots = Mock(screenshot_folder=str(self.enterContext(TemporaryDirectory())))
        shots.generate_screen_shot.return_value = "diagnostic.png"
        task = Mock()
        task.ocr.return_value = []
        executor = Mock(paused=False)
        executor.get_all_tasks.return_value = [task]
        processor = Mock(side_effect=lambda frame: frame + 1)
        self.enterContext(
            patch.multiple(
                og,
                device_manager=self.device,
                ok=SimpleNamespace(screenshot=shots),
                executor=executor,
                app=SimpleNamespace(tr=str),
                config={"screenshot_processor": processor},
                global_config=None,
            )
        )
        ready = threading.Event()
        paths = []

        def done(path):
            paths.append(path)
            ready.set()

        diagnostics.capture_screenshot(done)
        self.assertTrue(ready.wait(3))
        self.assertEqual(paths, ["diagnostic.png"])
        self.assertIs(shots.generate_screen_shot.call_args.args[0], self.pixels)
        self.assertIs(shots.generate_screen_shot.call_args.kwargs["processor"], processor)

        with chdir(shots.screenshot_folder):
            self.front = 12
            saved = templates.save_template_screenshot()
            np.testing.assert_array_equal(cv2.imread(saved), self.pixels + 1)

        self.front = 12
        self.enterContext(patch.object(integration, "alert_info"))
        self.enterContext(patch.object(diagnostics, "open_screenshot_folder"))
        diagnostics._ocr_log()
        task.ocr.assert_called_once_with(frame=self.pixels, log=True, screenshot=True)
        self.front = 12
        with patch.object(integration, "submit_call") as submit:
            integration.DiagnosisPage.run_ocr(Mock())
            self.assertEqual(self.front, 12)
            submit.call_args.args[1]()  # Run the queued OCR job after the button handler has returned.
        self.assertEqual(task.ocr.call_count, 2)
        self.assertEqual(self.front, 12)
        self.assertEqual(self.method.get_frame.call_count, 4)

        self.device.hwnd_window = None
        with patch.object(integration, "alert_error") as alert:
            self.assertIsNone(diagnostics.capture())
            alert.assert_called_once()
        shots.generate_screen_shot.assert_called_once()
        with chdir(shots.screenshot_folder), self.assertRaises(game_window.ManualCaptureError):
            templates.save_template_screenshot()
        self.assertEqual(len(list(Path(shots.screenshot_folder).rglob("*.png"))), 1)
