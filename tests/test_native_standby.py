import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok.device.capture_methods.hwnd_window import HwndWindow
from ok.device.interaction import BaseInteraction

from cloud.launcher import WindowDevices
from src.patches import native_standby
from src.patches.native_standby import _NativeWindow


class _Input(BaseInteraction):
    def __init__(self, capture, window):
        super().__init__(capture)


class TestNativeStandby(unittest.TestCase):
    def setUp(self):
        self.live = {41}
        self.target = 41
        self.path = r"D:\test\AzurPromilia.exe"
        self.enterContext(patch("ok.device.DeviceManager.Handler"))
        self.enterContext(
            patch(
                "ok.device.DeviceManager.Config",
                side_effect=lambda _, defaults: dict(
                    defaults, preferred="pc_19", selected_hwnd=19, pc_full_path=self.path
                ),
            )
        )
        self.find = self.enterContext(patch("ok.device.DeviceManager.find_hwnd", side_effect=self._find))
        self.capture = self.enterContext(patch("ok.device.DeviceManager.update_capture_method"))
        self.capture.return_value.connected.side_effect = lambda: self.target in self.live
        self.enterContext(patch("ok.device.capture_methods.hwnd_window.get_monitors_bounds", return_value=[]))
        self.exists = self.enterContext(
            patch.object(native_standby.win32gui, "IsWindow", side_effect=self.live.__contains__)
        )
        self.scan = self.enterContext(
            patch.object(HwndWindow, "do_update_window_size", autospec=True, side_effect=self._scan)
        )
        self.suspend = self.enterContext(patch("src.patches.task_login_patch.suspend_native_tasks"))
        self.sync = self.enterContext(patch("src.patches.native_background.sync_native_background"))
        self.events = self.enterContext(patch.object(native_standby, "communicate"))
        self.options = Mock()
        self.options.get.return_value = False
        self.manager = WindowDevices(
            {"windows": {"exe": ["AzurPromilia.exe"], "interaction": [_Input], "hwnd_class": "UnityWndClass"}},
            threading.Event(),
            SimpleNamespace(get_config=lambda key: self.options),
        )
        self.addCleanup(self.manager.close)
        self.manager.executor = SimpleNamespace(device_manager=self.manager, paused=True)

    def _find(self, *args, **kwargs):
        return "game", self.target, self.path, 0, 0, 1920, 1080, []

    def _scan(self, window):
        window.hwnd = self.target
        window.exists = bool(self.target)

    def _start(self):
        dm = self.manager
        self.assertTrue(dm.begin_native_start())
        self.assertFalse(dm.native_standby)
        self.assertTrue(dm.native_background_paused)
        dm.do_refresh(True)
        self.assertIsInstance(dm.hwnd_window, _NativeWindow)
        return dm.hwnd_window

    def test_window_exit_stops_worker_and_only_explicit_start_reconnects(self):
        dm = self.manager
        dm.do_refresh(True)
        dm.do_start()
        self.assertTrue(dm.native_standby)
        self.find.assert_not_called()
        self.capture.assert_not_called()
        window = self._start()
        dm.finish_native_start(True)
        self.assertFalse(dm.native_background_paused)
        previous_capture = self.capture.return_value
        order = []

        def record(step):
            self.assertTrue(dm.native_standby)
            self.assertIs(dm.capture_method, previous_capture)
            order.append(step)

        self.suspend.side_effect = lambda executor: record("suspend")
        self.sync.side_effect = lambda executor: record("release")
        previous_capture.close.side_effect = lambda: order.append("close")
        self.live.clear()
        window.thread.join(timeout=2)
        self.assertFalse(window.thread.is_alive())
        self.assertEqual(order, ["suspend", "release", "close"])
        self.assertIsNone(dm.hwnd_window)
        self.assertIsNone(dm.capture_method)
        self.assertIsNone(dm.interaction)
        self.assertFalse(dm.get_preferred_device()["connected"])
        self.assertEqual(dm.config["pc_full_path"], self.path)
        self.assertEqual(dm.config["selected_hwnd"], 0)

        self.live.add(73)
        self.target = 73
        self.find.reset_mock()
        self.scan.reset_mock()
        self.capture.reset_mock()
        dm.do_refresh(True)
        dm.do_start()
        self.find.assert_not_called()
        self.scan.assert_not_called()
        self.capture.assert_not_called()
        self.sync.side_effect = None
        self.sync.reset_mock()
        replacement = self._start()
        self.assertIsNot(replacement, window)
        self.assertEqual(replacement.hwnd, 73)
        dm.finish_native_start(True)
        self.sync.assert_called_once_with(dm.executor)
        dm.native_window_closed(window)
        self.assertFalse(dm.native_standby)
        self.assertIs(dm.hwnd_window, replacement)
