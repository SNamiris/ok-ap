import inspect
import os
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
from ok.capture.windows.python_wgc import PythonWGCSession
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod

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

    def test_qpc_tracks_the_current_frame_per_thread_and_clears_after_failure(self):
        method = self.make_capture()
        self.assertEqual(method.backend, "python")
        np.testing.assert_array_equal(method.get_frame(), self.pixels)
        self.assertEqual(method.frame_timestamp, 123.456789)
        preview_frames = []

        def preview():
            self.source = SimpleNamespace(SystemRelativeTime=2234567890, pixels=self.pixels + 1)
            frame = method.get_frame(busy_wait=0.1)
            preview_frames.append((frame, method.frame_timestamp))

        worker = threading.Thread(target=preview)
        worker.start()
        worker.join(timeout=2)
        self.assertFalse(worker.is_alive())
        ((preview_pixels, timestamp),) = preview_frames
        np.testing.assert_array_equal(preview_pixels, self.pixels + 1)
        self.assertEqual(timestamp, 223.456789)
        self.assertEqual(method.frame_timestamp, 123.456789)

        self.source.pixels = self.pixels[:5]
        self.assertIsNone(method.get_frame())
        self.assertIsNone(method.frame_timestamp)
        self.source.pixels = self.pixels
        method.do_get_frame_wait(2)
        self.assertEqual(method.frame_timestamp, 223.456789)
