import ctypes
import unittest
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import numpy as np
import ok
from ok.device.capture_methods import bitblt, bitblt_utils, update
from ok.device.capture_methods.windows_graphics import WindowsGraphicsCaptureMethod
from ok.util import window

from src.patches import window_capture_patch as capture


class TestWindowCapturePatch(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(ok, "windows_graphics_available"))
        self.enterContext(patch.object(update, "windows_graphics_available"))
        self.enterContext(patch.object(bitblt, "capture_by_bitblt"))
        self.enterContext(patch.object(bitblt_utils, "capture_by_bitblt"))

    def test_restore_only_resets_the_matching_wgc_session(self):
        target = SimpleNamespace(
            app_exit_event=Event(), exists=True, hwnd=73, capture_target_signature=(73, 0, 1920, 1080)
        )
        first = Mock(closed=False, stale=False)
        second = Mock(closed=False, stale=False)
        with (
            patch.object(ok.og, "device_manager") as device,
            patch.object(capture.win32gui, "IsWindow", return_value=True),
            patch.object(WindowsGraphicsCaptureMethod, "_open_session", side_effect=[first, second]),
        ):
            method = WindowsGraphicsCaptureMethod(target)
            device.capture_method = method
            capture.reset_restored_wgc(74)
            first.close.assert_not_called()
            capture.reset_restored_wgc(73)
            first.close.assert_called_once_with()
            self.assertTrue(method.connected())
            self.assertIs(method.session, second)
            method.close()
            capture.reset_restored_wgc(73)
            self.assertIsNone(method.session)
            device.capture_method = Mock(capture_target_signature=(73,))
            capture.reset_restored_wgc(73)
            device.capture_method.close.assert_not_called()

    def test_windows_10_probes_wgc_at_startup_and_connection(self):
        with patch.object(window, "WINDOWS_BUILD_NUMBER", 19045):
            capture.install_window_capture_patch()
            capture.install_window_capture_patch()
        self.assertIs(ok.windows_graphics_available, capture._bordered_wgc_available)
        self.assertIs(update.windows_graphics_available, capture._bordered_wgc_available)
        with patch("ok.rotypes.roapi.GetActivationFactory", return_value=Mock()):
            self.assertTrue(ok.windows_graphics_available())
        with patch("ok.rotypes.roapi.GetActivationFactory", side_effect=OSError("unavailable")):
            self.assertFalse(update.windows_graphics_available())

    def test_other_builds_keep_framework_probe(self):
        original = ok.windows_graphics_available, update.windows_graphics_available
        for build in (19040, 20348, 26100):
            with patch.object(window, "WINDOWS_BUILD_NUMBER", build):
                capture.install_window_capture_patch()
            self.assertEqual((ok.windows_graphics_available, update.windows_graphics_available), original)

    def mock_drawing(self):
        capture.install_window_capture_patch()
        self.assertIs(bitblt.capture_by_bitblt, bitblt_utils.capture_by_bitblt)
        gui = self.enterContext(patch.object(capture, "win32gui"))
        gui.IsIconic.return_value = False
        gui.CreateBitmap.return_value.Detach.return_value = 32
        gui.CreateCompatibleDC.return_value = 45
        gui.SelectObject.return_value = 56
        draw = self.enterContext(patch.object(capture, "_print_window", return_value=True))
        read = self.enterContext(patch.object(capture, "_get_bits"))
        return gui, draw, read

    def test_render_full_reads_private_bitmap_and_crops_client_pixels(self):
        gui, draw, read = self.mock_drawing()
        image = np.arange(5 * 6 * 4, dtype=np.uint8).reshape(5, 6, 4)

        def copy(bitmap, size, address):
            self.assertEqual((bitmap, size), (32, image.nbytes))
            ctypes.memmove(address, image.ctypes.data, size)
            return size

        read.side_effect = copy
        frame = bitblt.capture_by_bitblt(None, 73, 4, 2, 2, 3, True)
        np.testing.assert_array_equal(frame, image[3:, 2:])
        draw.assert_called_once_with(73, 45, bitblt_utils.PW_RENDERFULLCONTENT)
        self.assertEqual(gui.SelectObject.call_args_list, [call(45, 32), call(45, 56)])
        gui.DeleteDC.assert_called_once_with(45)
        gui.DeleteObject.assert_called_once_with(32)

    def test_access_denied_never_reads_desktop_or_old_pixels(self):
        gui, draw, read = self.mock_drawing()

        def denied(*args):
            ctypes.set_last_error(5)
            return False

        draw.side_effect = denied
        with self.assertRaisesRegex(OSError, "WinError 5"):
            bitblt.capture_by_bitblt(None, 73, 4, 2, 0, 0, True)
        read.assert_not_called()
        gui.GetWindowDC.assert_not_called()
        gui.DeleteDC.assert_called_once_with(45)
        gui.DeleteObject.assert_called_once_with(32)

    def test_minimized_or_incomplete_capture_does_not_return_pixels(self):
        gui, draw, read = self.mock_drawing()
        gui.IsIconic.return_value = True
        self.assertIsNone(bitblt.capture_by_bitblt(None, 73, 4, 2, 0, 0, True))
        draw.assert_not_called()
        gui.IsIconic.return_value = False
        read.return_value = 1
        with self.assertRaisesRegex(OSError, "incomplete"):
            bitblt.capture_by_bitblt(None, 73, 4, 2, 0, 0, True)
        gui.DeleteDC.assert_called_once_with(45)
        gui.DeleteObject.assert_called_once_with(32)
