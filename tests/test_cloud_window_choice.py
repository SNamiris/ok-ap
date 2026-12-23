"""Switch capture backends without calling a browser or a live child session."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok import og
from ok.device.DeviceManager import CHILD_SESSION
from ok.device.interaction import BaseInteraction

from cloud import browser
from cloud.launcher import CLOUD_AUTO_START_KEY, CLOUD_BROWSER_KEY, WindowDevices, cloud_options
from src.interaction.child_session import GameChildSessionInteraction
from src.interaction.cloud_game import CloudInteraction
from src.interaction.key_mapping import key_mapping


class WindowChoiceTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("ok.device.DeviceManager.Config", side_effect=lambda _, defaults: defaults.copy()))
        self.enterContext(patch("ok.device.DeviceManager.Handler"))
        self.native_capture = self.enterContext(patch("ok.device.DeviceManager.update_capture_method")).return_value
        self.native_capture.connected.return_value = False
        self.app = SimpleNamespace(tr=lambda key: key, overlay_state=lambda: {"boxes": False})
        self.executor = SimpleNamespace(paused=True, current_task=None, current_job=None, exclusive_owner=None)
        self.enterContext(patch.object(og, "app", self.app))
        self.enterContext(patch.object(og, "executor", self.executor))
        self.manager = WindowDevices(
            {"windows": {"exe": ["game.exe"], "interaction": [NativeInteraction]}}, threading.Event(), None
        )
        self.manager.executor = self.executor
        self.manager.ensure_hwnd = self._ensure_hwnd
        self.enterContext(patch.object(og, "device_manager", self.manager))
        self.logoff = self.enterContext(patch.object(self.manager, "end_child_session"))
        self.addCleanup(self.manager.close)
        self.manager.device_dict["pc"] = {"imei": "pc", "device": "windows", "nick": "game.exe", "connected": False}
        self.manager.start = self.manager.do_start  # Run the device handler synchronously.
        self.manager.update_browser_device()

    def _ensure_hwnd(self, *args, **kwargs):
        if self.manager.hwnd_window is None and not self.manager.uses_child_session():
            self.manager.hwnd_window = Mock()

    def test_select_and_refresh_only_prepare_cloud_and_start_can_retry(self):
        manager = self.manager
        self.assertIs(cloud_options.default_config[CLOUD_AUTO_START_KEY], False)
        settings = {CLOUD_BROWSER_KEY: "custom.exe"}
        manager.global_config = SimpleNamespace(get_config=lambda name: settings)
        with (
            patch.object(browser, "BrowserSession") as edge,
            patch("cloud.launcher.win32gui.ShowWindow") as show,
            patch("cloud.launcher.alert_error") as alert,
        ):
            manager.do_refresh()
            self.assertTrue(manager.native_standby)
            manager.set_preferred_device(imei="browser")
            manager.do_refresh()
            edge.assert_not_called()
            self.assertFalse(manager.cloud_auto_start)
            for value in (False, "true", 1, None, True):
                settings[CLOUD_AUTO_START_KEY] = value
                self.assertIs(manager.cloud_auto_start, value is True)
            self.assertFalse(manager.get_preferred_device()["connected"])
            session = edge.return_value
            session.start_browser.side_effect = OSError("unavailable")
            with self.assertRaisesRegex(OSError, "unavailable"):
                manager.ensure_cloud_connected()
            edge.assert_called_once_with(browser.PROFILE, "custom.exe")
            session.close.assert_called_once()
            self.assertIsNone(manager.interaction)
            session.start_browser.side_effect = None
            session.connected.return_value = True
            self.assertTrue(manager.ensure_cloud_connected())
            manager.do_refresh()
            self.assertTrue(manager.ensure_cloud_connected())
            show.assert_called_once()
            self.assertIsInstance(manager.interaction, CloudInteraction)
            self.executor.current_task = object()
            manager.set_preferred_device(imei="pc")
            alert.assert_called_once()
            self.assertTrue(manager.cloud_selected)
            self.executor.current_task = None
            session.connected.return_value = False
            manager.do_refresh()
            self.assertEqual(session.close.call_count, 2)
            self.assertEqual(edge.call_count, 2)
            self.assertIsNone(manager.capture_method)
            manager.set_preferred_device(imei="pc")
            self.assertTrue(manager.native_standby)
            self.assertFalse(manager.ensure_cloud_connected())
            self.assertFalse(manager.cloud_auto_start)

    def test_switch_while_opening_disposes_browser_without_showing_it(self):
        with patch.object(browser, "BrowserSession") as edge, patch("cloud.launcher.win32gui.ShowWindow") as show:
            self.manager.do_refresh()
            self.manager.set_preferred_device(imei="browser")
            edge.return_value.start_browser.side_effect = lambda: self.manager.config.update(preferred="pc")
            self.assertFalse(self.manager.ensure_cloud_connected())
            show.assert_not_called()
            edge.return_value.close.assert_called_once_with()
            self.assertIsNone(self.manager.interaction)

    def test_child_session_round_trip_releases_input_and_keeps_capture_settings(self):
        manager = self.manager
        client = Mock()
        client.call.return_value = {"ok": True, "exists": True, "foreground": True}
        with (
            patch.object(key_mapping, "_bindings", {"w": "s"}),
            patch.object(manager, "child_session_config", {"resolution": (1920, 1080)}),
            patch.object(manager, "child_session_client", return_value=client),
            patch("ok.device.DeviceManager.ChildSessionInteraction", GameChildSessionInteraction),
            patch.object(browser, "BrowserSession") as edge,
            patch("cloud.launcher.win32gui.ShowWindow"),
        ):
            self.assertTrue(manager.begin_native_start())
            manager.do_start()
            manager.finish_native_start(True)
            host_tracker = manager.hwnd_window
            self.assertIsInstance(manager.interaction, NativeInteraction)
            edge.assert_not_called()
            assert isinstance(host_tracker, Mock)
            manager.set_capture(CHILD_SESSION)
            host_tracker.stop.assert_called_once()
            child_input = manager.interaction
            assert isinstance(child_input, GameChildSessionInteraction)
            self.assertTrue(child_input.send_key_down("w"))
            manager.set_preferred_device(imei="browser")
            client.try_call.assert_any_call("key_up", key="s")
            edge.assert_not_called()
            self.assertIsNone(manager.interaction)
            host_tracker.stop.assert_called_once()
            self.assertIsNone(manager.get_local_overlay_source())
            self.assertFalse(manager.uses_child_session())

            manager.set_capture("browser")
            manager.set_interaction("BrowserInteraction")
            self.assertEqual(manager.config["capture"], CHILD_SESSION)
            self.assertEqual(manager.config["interaction"], CHILD_SESSION)
            self.assertTrue(manager.ensure_cloud_connected())
            self.assertIsInstance(manager.interaction, CloudInteraction)
            manager.set_preferred_device(imei="pc")
            edge.return_value.close.assert_called_once_with()
            self.assertTrue(manager.uses_child_session())
            self.assertIsInstance(manager.interaction, GameChildSessionInteraction)
            self.logoff.assert_not_called()


class NativeInteraction(BaseInteraction):
    def __init__(self, capture, window):
        super().__init__(capture)
