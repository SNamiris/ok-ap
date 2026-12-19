"""Switch capture backends without calling a browser or a live child session."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok import og
from ok.device.DeviceManager import CHILD_SESSION
from ok.device.interaction import BaseInteraction

from cloud import browser
from cloud.launcher import WindowDevices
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
            self.assertIsInstance(manager.interaction, CloudInteraction)
            host_tracker.stop.assert_called_once()
            self.assertIsNone(manager.get_local_overlay_source())
            self.assertFalse(manager.uses_child_session())

            manager.set_capture("browser")
            manager.set_interaction("BrowserInteraction")
            self.assertEqual(manager.config["capture"], CHILD_SESSION)
            self.assertEqual(manager.config["interaction"], CHILD_SESSION)
            manager.set_preferred_device(imei="pc")
            edge.return_value.close.assert_called_once_with()
            self.assertTrue(manager.uses_child_session())
            self.assertIsInstance(manager.interaction, GameChildSessionInteraction)
            self.logoff.assert_not_called()


class NativeInteraction(BaseInteraction):
    def __init__(self, capture, window):
        super().__init__(capture)
