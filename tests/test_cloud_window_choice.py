import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import win32con
import win32gui
from ok import og
from ok.device.DeviceManager import CHILD_SESSION
from ok.device.interaction import BaseInteraction
from ok.ui.qt.shell.connection import ConnectionPopover
from PySide6.QtWidgets import QApplication, QWidget

from cloud import browser
from cloud.launcher import CLOUD_BROWSER_KEY, WindowChoiceApp, WindowDevices
from cloud.window_route import SuperQueueTask
from src.core.game_window import ManualCaptureError, capture_manual_frame
from src.interaction import mouse
from src.interaction.child_session import GameChildSessionInteraction
from src.interaction.cloud_game import CloudCapture, CloudInteraction
from src.route.navigation import RouteKeys
from src.route.queue_adapter import route_plan
from src.route.recovery import RouteRetriesExhausted
from tests.test_cloud_browser import FIXTURE_ORIGIN, OfflineBrowser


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
        self.addCleanup(self.manager.close)
        self.manager.device_dict["pc"] = {"imei": "pc", "device": "windows", "nick": "game.exe", "connected": False}
        self.manager.start = self.manager.do_start  # Run the device handler synchronously.
        self.manager.update_browser_device()

    def _ensure_hwnd(self, *args, **kwargs):
        if self.manager.hwnd_window is None and not self.manager.uses_child_session():
            self.manager.hwnd_window = Mock()

    def test_default_native_and_failed_cloud_can_retry_or_switch_back(self):
        with (
            patch.object(browser, "BrowserSession") as create,
            patch("cloud.launcher.alert_error") as alert,
            patch("cloud.launcher.win32gui.ShowWindow") as show,
        ):
            self.assertTrue(self.manager.begin_native_start())
            self.manager.do_start()
            self.manager.finish_native_start(True)
            self.assertEqual(self.manager.config["preferred"], "pc")
            self.assertIsInstance(self.manager.interaction, NativeInteraction)
            create.assert_not_called()
            session = create.return_value
            session.start_browser.side_effect = OSError("Edge unavailable")
            self.manager.set_preferred_device(imei="browser")
            alert.assert_called_once_with("Edge unavailable")
            session.close.assert_called_once_with()
            self.assertIsNone(self.manager.interaction)
            self.assertFalse(self.manager.get_preferred_device()["connected"])
            session.start_browser.side_effect = None
            self.manager.do_start()
            self.assertIsInstance(self.manager.interaction, CloudInteraction)
            self.manager.do_start()
            show.assert_called_once()
            self.executor.current_task = object()
            self.manager.set_preferred_device(imei="pc")
            self.assertEqual(self.manager.config["preferred"], "browser")
            self.executor.current_task = None
            self.manager.set_preferred_device(imei="pc")
            self.assertTrue(self.manager.native_standby)
            self.assertIsNone(self.manager.interaction)
            self.assertTrue(self.manager.begin_native_start())
            self.manager.do_start()
            self.manager.finish_native_start(True)
            self.assertIsInstance(self.manager.interaction, NativeInteraction)
            self.assertIs(self.manager.capture_method, self.native_capture)
            self.assertIsNone(mouse.window_input_handlers)
            self.assertEqual(session.close.call_count, 2)

    def test_switch_away_while_browser_is_opening(self):
        self.manager.do_start()
        with patch.object(browser, "BrowserSession") as create, patch("cloud.launcher.win32gui.ShowWindow") as show:
            create.return_value.start_browser.side_effect = lambda: self.manager.config.update(preferred="pc")
            self.manager.set_preferred_device(imei="browser")
            show.assert_not_called()
            create.return_value.close.assert_called_once_with()
            self.assertTrue(self.manager.native_standby)
            self.assertIsNone(self.manager.interaction)

    def test_child_session_round_trip_releases_input_and_keeps_capture_settings(self):
        manager = self.manager
        client = Mock()
        client.call.return_value = {"ok": True, "exists": True, "foreground": True}
        with (
            patch.object(manager, "child_session_config", {"resolution": (1920, 1080)}),
            patch.object(manager, "child_session_client", return_value=client),
            patch.object(manager, "end_child_session") as logoff,
            patch("ok.device.DeviceManager.ChildSessionInteraction", GameChildSessionInteraction),
            patch.object(browser, "BrowserSession") as edge,
            patch("cloud.launcher.win32gui.ShowWindow"),
        ):
            self.assertTrue(manager.begin_native_start())
            manager.do_start()
            manager.finish_native_start(True)
            host_tracker = manager.hwnd_window
            assert isinstance(host_tracker, Mock)
            manager.set_capture(CHILD_SESSION)
            host_tracker.stop.assert_called_once()
            child_input = manager.interaction
            assert isinstance(child_input, GameChildSessionInteraction)
            self.assertTrue(child_input.send_key_down("w"))
            manager.set_preferred_device(imei="browser")
            client.try_call.assert_any_call("key_up", key="w")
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
            logoff.assert_not_called()

    def test_browser_executable_prefers_the_cli_then_the_setting(self):
        settings = SimpleNamespace(get_config=lambda name: {CLOUD_BROWSER_KEY: "from-setting.exe"})
        self.assertIsNone(self.manager._browser_executable())
        self.manager.global_config = settings
        self.assertEqual(self.manager._browser_executable(), "from-setting.exe")
        self.manager.cloud_browser = "from-cli.exe"
        self.assertEqual(self.manager._browser_executable(), "from-cli.exe")

    def test_empty_setting_keeps_the_default_edge(self):
        self.manager.global_config = SimpleNamespace(get_config=lambda name: {CLOUD_BROWSER_KEY: ""})
        self.assertIsNone(self.manager._browser_executable())

    def test_legacy_launcher_preselects_cloud_in_the_normal_app(self):
        from main_cloud import main

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch("main_cloud.ctypes.windll.user32.SetProcessDpiAwarenessContext"),
            patch("main_cloud.os.chdir"),
            patch.object(browser, "BrowserSession") as create,
        ):
            override = Path("My Browser/chrome.exe")
            for args, expected in [([], None), (["--browser", str(override)], override.resolve())]:
                with (
                    self.subTest(args=args),
                    patch("sys.argv", ["main_cloud.py", "--profile", tmp, *args]),
                    patch("main.main") as open_app,
                ):
                    main()
                    open_app.assert_called_once_with(cloud_profile=Path(tmp).resolve(), cloud_browser=expected)
            create.assert_not_called()

    def test_release_sync_includes_normal_entry_and_cloud_runtime(self):
        root = Path(__file__).resolve().parents[1]
        exported = (root / "deploy.txt").read_text(encoding="utf-8").splitlines()
        for entry in ("main.py", "main_cloud.py", "cloud", "src", "i18n"):
            self.assertIn(entry, exported)

    def test_route_uses_cloud_hud_only_on_the_selected_backend(self):
        task = object.__new__(SuperQueueTask)
        task._executor = self.manager
        task.find_feature = Mock(return_value=None)
        with patch("cloud.route.party_and_minimap_visible", return_value=True) as cloud_hud:
            self.manager.interaction = NativeInteraction(None, None)
            self.assertFalse(task._map_hud(None))
            cloud_hud.assert_not_called()
            self.manager.interaction = CloudInteraction(None, None)
            self.assertTrue(task._map_hud(None))
            cloud_hud.assert_called_once()

    def test_native_queue_defers_exhausted_route_and_revisits_it_next_cycle(self):
        executor = Mock(interaction=NativeInteraction(None, None), exit_event=threading.Event(), pause_start=None)
        executor.device_manager.hwnd_window.exists = True
        task = SuperQueueTask(executor, self.app)
        queue = ["a", "b", "c", "d", "e"]
        plan = route_plan({"路线队列": queue, "循环运行": True})
        task._load(plan)
        task.ensure_main = Mock()
        task.run_route = Mock(side_effect=[None, None, RouteRetriesExhausted("blocked"), None, None, None, None, None])
        task._recover_bond_level_up = Mock()
        with patch("src.tasks.onetime.super_queue_task.route_store.load") as load:
            load.side_effect = lambda key: SimpleNamespace(name=key, runnable=True)
            for index in range(8):
                now = time.time() + index * 60
                key = task.queue.select(now)
                self.assertEqual(key, plan.members[0].id)
                task._run_member(task.queue.acquire(key, now))
        self.assertEqual([entry.args[0].name for entry in task.run_route.call_args_list], queue + queue[:3])
        self.assertEqual(task.queue.state.cycle, 2)

    def test_cli_legacy_indices_and_qualified_class_names_resolve_to_the_same_entry(self):
        from src.config import config

        app = object.__new__(WindowChoiceApp)
        tasks = [type(key, (), {"__module__": module, "name": key})() for module, key in config["onetime_tasks"]]
        app.task_executor = Mock(onetime_tasks=tasks)
        for number, key in ((7, "HomeProductionQueueTask"), (9, "RunRouteTask"), (10, "RunPatrolTask")):
            with self.subTest(key=key):
                task = app.get_onetime_task(number)
                self.assertEqual(type(task).__name__, key)
                self.assertIs(app.get_onetime_task(key), task)
                self.assertIs(app.get_onetime_task(f"{type(task).__module__}.{key}"), task)

    def test_route_window_check_follows_device_switch_and_native_shutdown(self):
        window = SimpleNamespace(hwnd=101, exists=True)
        executor = Mock(interaction=NativeInteraction(None, window), exit_event=threading.Event())
        executor.device_manager.hwnd_window = window
        task = SuperQueueTask(executor, self.app)
        self.assertTrue(task._window_open())
        executor.interaction = CloudInteraction(Mock(session=window), window)
        self.assertFalse(task._window_open())
        executor.interaction = NativeInteraction(None, window)
        self.assertTrue(task._window_open())
        window.exists = False
        self.assertFalse(task._window_open())
        window.exists = True
        executor.exit_event.set()
        self.assertFalse(task._window_open())

    def test_manual_capture_rejects_a_cloud_window_or_device_change(self):
        session = Mock(hwnd=101)
        session.connected.return_value = True
        capture = CloudCapture(session, None, session)
        for change in ("window", "device", "disconnect"):
            with self.subTest(change=change):
                self.manager.capture_method = capture
                session.hwnd = 101
                session.connected.return_value = True

                def change_target(**kwargs):
                    if change == "window":
                        session.hwnd = 102
                    elif change == "device":
                        self.manager.capture_method = self.native_capture
                    else:
                        session.connected.return_value = False
                    return object()

                with (
                    patch.object(capture, "get_frame", side_effect=change_target) as frame,
                    self.assertRaises(ManualCaptureError),
                ):
                    capture_manual_frame(self.manager)
                frame.assert_called_once()

    @unittest.skipUnless(os.environ.get("OK_AP_CLOUD_TEST") == "1", "requires Windows with Microsoft Edge")
    def test_game_window_picker_opens_stream_with_windows_compat_layer_and_switches_back(self):
        qt = QApplication.instance() or QApplication([])
        parent = QWidget()
        picker = ConnectionPopover(parent)
        self.manager.do_start()
        picker.refresh()
        self.assertIn("官方云游戏", picker.window_combo.itemText(1))
        guard = browser.GUARD.replace(browser.ORIGIN, FIXTURE_ORIGIN)
        # 仅还原传给 Edge 的变量。Windows 上清空并重写整个环境会丢失值为空的 Git 配置。
        previous_layer = os.environ.get("__COMPAT_LAYER")
        if previous_layer is None:
            self.addCleanup(os.environ.pop, "__COMPAT_LAYER", None)
        else:
            self.addCleanup(os.environ.__setitem__, "__COMPAT_LAYER", previous_layer)
        os.environ["__COMPAT_LAYER"] = "RunAsInvoker"
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(browser, "PROFILE", Path(tmp)),
            patch.object(browser, "ORIGIN", FIXTURE_ORIGIN),
            patch.object(browser, "GUARD", guard),
            patch.object(browser, "BrowserSession", OfflineBrowser),
        ):
            try:
                picker.window_combo.activated.emit(1)
                capture = self.manager.capture_method
                assert isinstance(capture, CloudCapture)
                session = capture.session
                assert session.inputs is not None
                launch = session._run(session.inputs.cdp.send("Browser.getBrowserCommandLine"))
                self.assertIn("--enable-automation", launch["arguments"])
                self.assertTrue(win32gui.IsWindowVisible(session.hwnd))
                self.assertFalse(win32gui.IsIconic(session.hwnd))
                self.assertNotEqual(win32gui.GetForegroundWindow(), session.hwnd)
                win32gui.ShowWindow(session.hwnd, win32con.SW_SHOWMINNOACTIVE)
                self.manager.do_start()
                self.assertTrue(win32gui.IsIconic(session.hwnd))
                session._run(session.page.goto(FIXTURE_ORIGIN + "/cloudgame/play"))
                deadline = time.monotonic() + 10
                frame = None
                while frame is None and time.monotonic() < deadline:
                    frame = capture.get_frame()
                    time.sleep(0.05)
                assert frame is not None
                self.assertEqual(frame.shape, (1080, 1920, 3))
                self.assertEqual(capture_manual_frame(self.manager).shape, frame.shape)
                self.assertTrue(win32gui.IsIconic(session.hwnd))
                self.assertNotEqual(win32gui.GetForegroundWindow(), session.hwnd)
                with patch.object(mouse, "user32") as system_input:
                    interaction = self.manager.interaction
                    assert isinstance(interaction, CloudInteraction)
                    task = object.__new__(SuperQueueTask)
                    task._control = None
                    task._executor = SimpleNamespace(
                        device_manager=self.manager,
                        interaction=interaction,
                        paused=False,
                        current_job=None,
                        exit_event=self.manager.exit_event,
                    )
                    with RouteKeys(interaction, task._can_drive) as movement:
                        movement.set("w")
                        self.assertTrue(task._route_turn(84, 0))
                        self.assertTrue(session.evaluate("walking"))
                    self.assertTrue(session.evaluate("events.some(e => e.kind === 'keyup' && e.code === 'KeyW')"))
                    self.assertEqual(system_input.mock_calls, [])
            finally:
                picker.window_combo.activated.emit(0)
                qt.processEvents()
            self.assertTrue(self.manager.native_standby)
            self.assertIsNone(self.manager.interaction)
            self.assertFalse(session.connected())


class NativeInteraction(BaseInteraction):
    def __init__(self, capture, window):
        super().__init__(capture)
