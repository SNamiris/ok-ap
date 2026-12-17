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

    def test_cold_start_refresh_and_capture_cleanup_do_not_look_for_a_game(self):
        dm = self.manager
        self.assertTrue(dm.native_standby)
        self.assertTrue(dm.native_background_paused)
        dm.do_refresh()
        dm.do_refresh(True)
        dm.do_start()
        dm.ensure_capture({"windows": {"exe": "Other.exe"}})
        dm.update_capture({"windows": {"exe": "Other.exe"}})
        self.assertIsNone(dm.hwnd_window)
        self.assertIsNone(dm.capture_method)
        self.assertEqual(dm.get_preferred_device()["full_path"], self.path)
        self.assertFalse(dm.get_preferred_device()["connected"])
        self.assertEqual([item["device"] for item in dm.get_devices()], ["windows", "browser"])
        self.find.assert_not_called()
        self.scan.assert_not_called()
        self.exists.assert_not_called()
        self.capture.assert_not_called()

    def test_window_exit_stops_worker_and_only_explicit_start_reconnects(self):
        dm = self.manager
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

    def test_first_connection_does_not_queue_a_second_window_refresh(self):
        dm = self.manager
        post = self.enterContext(patch.object(dm.handler, "post"))
        dm.do_refresh()
        self._start()
        dm.finish_native_start(True)
        self.capture.assert_called_once()
        post.assert_not_called()
        dm.start()
        post.assert_called_once()

    def test_missing_window_during_launch_is_allowed_and_cancel_returns_to_standby(self):
        dm = self.manager
        self.target = 0
        window = self._start()
        self.assertFalse(dm.begin_native_start())
        self.assertFalse(dm.native_standby)
        dm.finish_native_start(False)
        self.assertTrue(dm.native_standby)
        self.assertFalse(window.thread.is_alive())
        self.suspend.assert_not_called()
        dm.finish_native_start(True)
        self.capture.return_value.close.assert_called_once()
        self.assertTrue(dm.native_standby)

    def test_exit_while_starting_cancels_wait_and_rejects_late_success(self):
        dm = self.manager
        window = self._start()
        self.live.clear()
        window.thread.join(timeout=2)
        self.assertTrue(dm.native_standby)
        self.suspend.assert_called_once_with(dm.executor)
        dm.finish_native_start(True)
        self.assertTrue(dm.native_standby)

    def test_confirmed_update_releases_old_window_without_stopping_startup(self):
        dm = self.manager
        window = self._start()
        old = self.capture.return_value
        old.hwnd_window = window
        self.options.get.return_value = True
        assert dm.executor is not None
        dm.executor.paused = False
        with dm.confirm_update_restart(old, lambda: True) as expected:
            self.assertIs(expected, window)
            self.live.clear()
            self.target = 0
            window.thread.join(timeout=2)
            self.assertFalse(window.thread.is_alive())
            self.assertIsNone(dm.hwnd_window)
            self.assertIsNone(dm.capture_method)
            old.close.assert_called_once()
            self.assertEqual(dm.config["selected_hwnd"], 0)
            self.assertFalse(dm.native_standby)
            self.assertTrue(dm.native_background_paused)
            self.suspend.assert_not_called()
            self.events.quit.emit.assert_not_called()
            self.events.notification.emit.assert_not_called()
        dm.do_refresh(True)
        self.assertIsNotNone(dm.hwnd_window)
        self.assertIsNot(dm.hwnd_window, window)
        self.live.add(85)
        self.target = 85
        dm.do_refresh(True)
        replacement = dm.hwnd_window
        assert isinstance(replacement, _NativeWindow)
        self.assertEqual(replacement.hwnd, 85)
        dm.finish_native_start(True)
        self.assertFalse(dm.native_background_paused)
        self.live.clear()
        replacement.thread.join(timeout=2)
        self.suspend.assert_called_once_with(dm.executor)
        self.assertTrue(dm.native_standby)

    def test_cancel_or_failed_restart_click_does_not_suppress_later_exit(self):
        dm = self.manager
        window = self._start()
        method = self.capture.return_value
        method.hwnd_window = window
        click = Mock(return_value=False)
        with self.assertRaises(RuntimeError), dm.confirm_update_restart(Mock(), click):
            self.fail("stale capture must not be accepted")
        click.assert_not_called()
        with dm.confirm_update_restart(method, click) as expected:
            self.assertIsNone(expected)
        with dm.confirm_update_restart(method, lambda: True):
            pass  # 等待窗口关闭期间取消启动。
        self.live.clear()
        window.thread.join(timeout=2)
        self.assertTrue(dm.native_standby)
        self.suspend.assert_called_once_with(dm.executor)

    def test_tool_window_and_transient_zero_do_not_replace_the_game_lifetime(self):
        dm = self.manager
        window = self._start()
        dm.finish_native_start(True)
        self.live.add(71)
        self.target = 71
        window.update_frame_size(0, 0)
        self.assertEqual(window.hwnd, 71)
        self.live.remove(71)
        self.target = 0
        window.do_update_window_size()
        self.assertFalse(dm.native_standby)
        self.suspend.assert_not_called()
        self.live.remove(41)
        self.target = 73
        self.live.add(73)
        window.thread.join(timeout=2)
        self.assertTrue(dm.native_standby)
        self.assertEqual(window.hwnd, 0)
        self.suspend.assert_called_once()

    def test_refresh_after_exit_does_not_attach_to_a_replacement_window(self):
        dm = self.manager
        window = self._start()
        dm.finish_native_start(True)
        self.find.reset_mock()
        self.live.remove(41)
        self.live.add(73)
        self.target = 73
        dm.do_refresh(True)
        self.assertTrue(dm.native_standby)
        self.find.assert_not_called()
        self.assertFalse(window.thread.is_alive())

    def test_explicit_start_beats_next_window_poll(self):
        dm = self.manager
        window = self._start()
        dm.finish_native_start(True)
        with dm._switch:
            self.live.remove(41)
            self.target = 0
            self.assertTrue(dm.begin_native_start())
        self.suspend.assert_called_once_with(dm.executor)
        self.assertFalse(window.thread.is_alive())
        self.assertFalse(dm.native_standby)
        self.assertTrue(dm.native_background_paused)
        dm.finish_native_start(False)

    def test_cleanup_releases_inputs_and_capture_even_if_task_cancellation_fails(self):
        dm = self.manager
        window = self._start()
        self.suspend.side_effect = RuntimeError("cancel failed")
        with self.assertRaisesRegex(RuntimeError, "cancel failed"):
            dm.native_window_closed(window)
        self.sync.assert_called_once_with(dm.executor)
        self.capture.return_value.close.assert_called_once()
        self.assertTrue(dm.native_standby)
        self.assertIsNone(dm.hwnd_window)
