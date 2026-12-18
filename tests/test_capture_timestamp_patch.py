import inspect
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from ok.capture.windows.python_wgc import PythonWGCSession
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.feature.Box import Box

from src.patches import capture_timestamp_patch


class _FakeWgcMethod(WindowsGraphicsCaptureMethod):
    frame_timestamp: float | None


class TestCaptureTimestampPatch(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(os, "environ", os.environ.copy()))
        os.environ.pop("OK_WGC_BACKEND", None)
        self.enterContext(patch.object(capture_timestamp_patch, "_INSTALLED", False))
        for name in ("_do_get_frame", "get_frame"):
            original = inspect.unwrap(getattr(WindowsGraphicsCaptureMethod, name))
            self.enterContext(patch.object(WindowsGraphicsCaptureMethod, name, original))
        self.enterContext(patch.object(WindowsGraphicsCaptureMethod, "frame_timestamp", None, create=True))
        self.enterContext(patch.object(WindowsGraphicsCaptureMethod, "start_or_stop", return_value=True))
        self.enterContext(patch.object(PythonWGCSession, "convert_dx_frame", lambda _, frame: frame.pixels))
        self.window = SimpleNamespace(app_exit_event=threading.Event(), width=20, height=20)
        self.pixels = np.zeros((20, 20, 3), dtype=np.uint8)
        self.source = SimpleNamespace(SystemRelativeTime=1234567890, pixels=self.pixels)

    def make_capture(self):
        capture_timestamp_patch.install_capture_timestamp_patch()
        method = _FakeWgcMethod(self.window)
        session = PythonWGCSession()
        session.frame_pool = Mock(TryGetNextFrame=lambda: self.source)
        request = session.request

        def deliver_frame():
            request()
            session.frame_arrived_callback()

        session.request = deliver_frame
        method.session = session
        return method

    def test_qpc_timestamp_matches_converted_pixels_and_install_is_idempotent(self):
        method = self.make_capture()
        self.assertEqual(method.backend, "python")
        installed = PythonWGCSession.convert_dx_frame
        getter = WindowsGraphicsCaptureMethod.get_frame
        capture_timestamp_patch.install_capture_timestamp_patch()
        self.assertIs(installed, PythonWGCSession.convert_dx_frame)
        self.assertIs(getter, WindowsGraphicsCaptureMethod.get_frame)
        np.testing.assert_array_equal(method.get_frame(), self.pixels)
        self.assertEqual(method.frame_timestamp, 123.456789)

    def test_preview_capture_does_not_replace_task_threads_timestamp(self):
        method = self.make_capture()
        np.testing.assert_array_equal(method.get_frame(), self.pixels)
        preview_timestamps = []

        def preview():
            self.source = SimpleNamespace(SystemRelativeTime=2234567890, pixels=self.pixels + 1)
            method.get_frame(busy_wait=0.1)
            preview_timestamps.append(method.frame_timestamp)

        worker = threading.Thread(target=preview)
        worker.start()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(preview_timestamps, [223.456789])
        self.assertEqual(method.frame_timestamp, 123.456789)

    def test_failed_capture_clears_previous_timestamp(self):
        method = self.make_capture()
        method.get_frame()
        self.source.pixels = self.pixels[:5]
        self.assertIsNone(method.get_frame())
        self.assertIsNone(method.frame_timestamp)
        self.source.pixels = self.pixels
        method.do_get_frame_wait(2)
        self.assertEqual(method.frame_timestamp, 123.456789)
        self.assertIsNone(method.get_frame_for_probe(0))
        self.assertIsNone(method.frame_timestamp)

    def test_native_queries_preserve_cached_time_but_native_frames_have_no_qpc(self):
        os.environ["OK_WGC_BACKEND"] = "auto"
        method = self.make_capture()
        self.assertEqual(method.backend, "auto")
        method.get_frame()
        region = self.pixels[:5, :5]
        session = SimpleNamespace(
            closed=False,
            request=Mock(),
            request_region=Mock(),
            request_recognition=Mock(),
            wait=Mock(side_effect=[region, [(0, 0)], self.pixels]),
            cancel=Mock(),
        )
        with patch.object(method, "session", session):
            box = Box(0, 0, 5, 5)
            self.assertIs(method.get_region(box, (20, 20)), region)
            session.request_region.assert_called_once_with(20, 20, 0, 0, 5, 5)
            _, boxes = method.recognize_gpu(templates=[(box, region)])
            self.assertEqual(boxes[0].confidence, 1)
            self.assertEqual(method.frame_timestamp, 123.456789)
            self.assertIs(method.get_frame(), self.pixels)
            self.assertIsNone(method.frame_timestamp)

    def test_busy_preview_honors_its_timeout(self):
        method = self.make_capture()
        results = []
        with method.get_frame_lock:
            worker = threading.Thread(target=lambda: results.append(method.get_frame(busy_wait=0.01)))
            worker.start()
            worker.join(timeout=1)
            self.assertFalse(worker.is_alive())
        self.assertEqual(results, [None])


if __name__ == "__main__":
    unittest.main()
