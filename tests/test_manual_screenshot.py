"""Exercise the screenshot task without activating or restoring a real window."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from ok.device.capture import CAPTURE_BUSY_WAIT

from src.config import config
from src.core import game_window
from src.tasks.test.test_screenshot_task import TestScreenshotTask


class TestManualScreenshot(unittest.TestCase):
    def test_only_a_fresh_frame_from_the_same_visible_target_is_saved(self):
        self.assertEqual(config["windows"]["capture_method"], ["WGC", "BitBlt_RenderFull"])
        self.assertFalse(TestScreenshotTask.needs_frame or TestScreenshotTask.restore_window_on_start)
        gui = game_window.win32gui
        self.enterContext(patch.object(gui, "IsWindow", side_effect=lambda hwnd: hwnd in (73, 74)))
        front = self.enterContext(patch.object(gui, "GetForegroundWindow"))
        iconic = self.enterContext(patch.object(gui, "IsIconic"))
        show = self.enterContext(patch.object(gui, "ShowWindow"))
        activate = self.enterContext(patch.object(gui, "SetForegroundWindow"))
        frame = np.full((32, 32, 3), 40, np.uint8)
        for change in ("focus", "minimized", "minimize_during_capture", "window", "backend", "empty"):
            with self.subTest(change=change):
                front.return_value = 12
                iconic.return_value = change == "minimized"
                window = Mock(hwnd=73, top_hwnd=73)
                method = Mock(hwnd_window=window)
                device = SimpleNamespace(capture_method=method, hwnd_window=window)
                task = TestScreenshotTask(Mock(device_manager=device, debug=True), SimpleNamespace(tr=str))
                task.config = {"截图延迟(秒)": 0}
                task.sleep = Mock()
                task.log_info = Mock()
                task.log_warning = Mock()
                task.screenshot = Mock()

                def capture(*, busy_wait):
                    self.assertEqual(busy_wait, CAPTURE_BUSY_WAIT)
                    if change == "window":
                        window.hwnd = 74
                    elif change == "backend":
                        device.capture_method = Mock()
                    elif change == "minimize_during_capture":
                        iconic.return_value = True
                    elif change == "focus":
                        front.return_value = 73
                    return None if change == "empty" else frame

                method.get_frame.side_effect = capture
                task.run()
                if change == "focus":
                    task.screenshot.assert_called_once_with("test_shot", frame=frame)
                    task.log_warning.assert_not_called()
                else:
                    task.log_warning.assert_called_once()
                    task.screenshot.assert_not_called()
                self.assertEqual(method.get_frame.call_count, 0 if change == "minimized" else 1)
                window.bring_to_front.assert_not_called()
                show.assert_not_called()
                activate.assert_not_called()
