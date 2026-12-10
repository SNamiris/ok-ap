import json
import os
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Protocol, cast
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok import og
from ok.core import start_controller
from ok.device.capture import ForegroundBitBltCaptureMethod, WindowsGraphicsCaptureMethod
from ok.device.capture_methods import bitblt
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.core import game_window
from src.data.feature_list import FeatureList
from src.data.page import Page, page_login
from src.patches import start_login_page_patch

ROOT = Path(__file__).resolve().parents[1]
SOURCE_DIR = ROOT / "ok_templates"
SOURCE_COCO = SOURCE_DIR / "coco_annotations.json"


def _load_login_source_frame():
    coco = json.loads(SOURCE_COCO.read_text(encoding="utf-8"))
    images = {image["id"]: image["file_name"] for image in coco["images"]}
    categories = {cat["id"]: cat["name"] for cat in coco["categories"]}
    for ann in coco["annotations"]:
        if categories[ann["category_id"]] == FeatureList.login_out.value:
            frame = cv2.imread(str(SOURCE_DIR / images[ann["image_id"]]))
            assert frame is not None
            return frame
    raise AssertionError("login_out annotation not found in ok_templates/coco_annotations.json")


class _PatchedStartController(Protocol):
    LOGIN_PAGE_POLL_INTERVAL: float
    LOGIN_PAGE_REFRESH_INTERVAL: float
    LOGIN_PAGE_CAPTURE_BUSY_WAIT: float


class TestStartLoginPagePatch(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)

        cls = start_controller.StartController
        self.stack.enter_context(patch.object(cls, "start_device", cls.start_device))
        self.stack.enter_context(patch.object(cls, "_wait_until_device_ready", cls._wait_until_device_ready))
        self.stack.enter_context(patch.object(cls, "check_device_error", cls.check_device_error))
        for attr in (
            "_wait_until_login_page",
            "LOGIN_PAGE_POLL_INTERVAL",
            "LOGIN_PAGE_REFRESH_INTERVAL",
            "LOGIN_PAGE_ERROR_LOG_INTERVAL",
            "LOGIN_PAGE_CAPTURE_BUSY_WAIT",
        ):
            if hasattr(cls, attr):
                self.stack.enter_context(patch.object(cls, attr, getattr(cls, attr)))
            else:
                self.stack.callback(lambda name=attr: delattr(cls, name) if hasattr(cls, name) else None)

        self.stack.enter_context(patch.object(start_login_page_patch, "_PATCH_INSTALLED", False))
        start_login_page_patch.install_start_login_page_patch()
        patched = cast(_PatchedStartController, cls)
        patched.LOGIN_PAGE_POLL_INTERVAL = 0.01
        patched.LOGIN_PAGE_REFRESH_INTERVAL = 0.01
        patched.LOGIN_PAGE_CAPTURE_BUSY_WAIT = 0.01

    def _build_controller_env(self, *, connected: bool, capture_method, feature_set, mock_ready=True):
        directory = self.stack.enter_context(TemporaryDirectory(prefix="Azur Promilia "))
        exe = Path(directory, "AzurPromilia.exe")
        exe.touch()

        device_manager = Mock()
        device_manager.uses_child_session.return_value = False
        device_manager.get_preferred_device.return_value = {"device": "windows", "connected": connected, "nick": "game"}
        device_manager.get_exe_path.return_value = str(exe)
        device_manager.capture_method = capture_method
        device_manager.hwnd_window = capture_method.hwnd_window

        executor = SimpleNamespace(feature_set=feature_set)
        global_config = Mock()
        global_config.get_config.return_value = {"Launch with DX11": False}
        communicate = Mock()

        self.stack.enter_context(patch.object(og, "device_manager", device_manager))
        self.stack.enter_context(patch.object(og, "executor", executor, create=True))
        self.stack.enter_context(patch.object(og, "global_config", global_config, create=True))
        self.stack.enter_context(patch.object(start_controller, "Handler"))
        self.stack.enter_context(patch.object(start_controller, "is_admin", return_value=True))
        self.stack.enter_context(patch.object(start_controller, "communicate", communicate))
        self.stack.enter_context(patch.object(os, "startfile"))

        exit_event = threading.Event()
        # 启动闸门本身可以无限等待。回归时若未能恢复焦点，让测试及时失败。
        watchdog = threading.Timer(5, exit_event.set)
        watchdog.start()
        self.stack.callback(watchdog.cancel)
        controller = start_controller.StartController(config, exit_event)
        self.stack.enter_context(patch.object(controller, "_wait_until_started_window_stable", return_value=True))
        if mock_ready:
            self.stack.enter_context(patch.object(controller, "check_device_error", return_value=None))
        else:
            self.stack.enter_context(patch.object(controller, "check_resolution", return_value=None))
        return controller, device_manager, communicate, exit_event

    def test_launch_refocuses_for_first_frame_and_retries_interrupted_login_capture(self):
        window = Mock(
            hwnd=73,
            top_hwnd=73,
            pos_valid=True,
            exists=True,
            x=0,
            y=0,
            real_x_offset=0,
            real_y_offset=0,
            real_width=1920,
            real_height=1080,
        )
        front, minimized = 12, True
        reads = 0
        stale_login = _load_login_source_frame()
        fresh_login = stale_login.copy()
        splash = np.zeros_like(fresh_login)

        def restore():
            nonlocal front, minimized
            front, minimized = window.hwnd, False

        def read_desktop(_capture, _width, _height, _x, _y):
            nonlocal front, reads
            self.assertEqual(front, window.hwnd)
            self.assertFalse(minimized)
            reads += 1
            if reads == 1:
                return splash  # 框架就绪检查的首帧。
            if reads == 2:
                front = 12  # 桌面抓屏返回登录图，但取帧期间焦点已切走。
                return stale_login
            return fresh_login

        method = ForegroundBitBltCaptureMethod(window)
        window.is_foreground.side_effect = lambda: front == window.hwnd and not minimized
        window.bring_to_front.side_effect = restore
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 FeatureSet.__init__ 漏标 str | None
        features = Mock(wraps=FeatureSet(debug=False, coco_json=None, **config["template_matching"]))
        controller, _, _, exit_event = self._build_controller_env(
            connected=False,
            capture_method=method,
            feature_set=features,
            mock_ready=False,
        )
        method.exit_event = exit_event
        with (
            patch.object(game_window.win32gui, "GetForegroundWindow", side_effect=lambda: front),
            patch.object(game_window.win32gui, "IsIconic", side_effect=lambda _: minimized),
            patch.object(bitblt, "capture_desktop_by_bitblt", side_effect=read_desktop),
        ):
            self.assertTrue(controller.start_device())

        self.assertEqual(window.bring_to_front.call_count, 2)
        self.assertEqual(reads, 3)
        features.find_feature.assert_called_once()
        self.assertIs(features.find_feature.call_args.args[0], fresh_login)

    def test_background_capture_only_activates_a_minimized_window(self):
        method = Mock(spec=WindowsGraphicsCaptureMethod)
        method.hwnd_window = Mock(hwnd=73, top_hwnd=73, pos_valid=True)
        method.connected.return_value = True
        method.get_frame.return_value = _load_login_source_frame()
        state = SimpleNamespace(front=12, minimized=False)

        def restore():
            state.front = method.hwnd_window.hwnd
            state.minimized = False

        method.hwnd_window.bring_to_front.side_effect = restore
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 FeatureSet.__init__ 漏标 str | None
        features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        controller, _, _, _ = self._build_controller_env(
            connected=False,
            capture_method=method,
            feature_set=features,
            mock_ready=False,
        )
        with (
            patch.object(game_window.win32gui, "IsIconic", side_effect=lambda _: state.minimized),
            patch.object(game_window.win32gui, "GetForegroundWindow", side_effect=lambda: state.front),
        ):
            self.assertTrue(controller.start_device())
            method.hwnd_window.bring_to_front.assert_not_called()
            state.minimized = True
            self.assertTrue(controller.start_device())
            method.hwnd_window.bring_to_front.assert_called_once_with()

    def test_cancelling_while_foreground_is_refused_ends_without_capturing(self):
        method = Mock(spec=ForegroundBitBltCaptureMethod)
        method.hwnd_window = Mock(hwnd=73, top_hwnd=73)
        features = Mock()
        controller, _, _, _ = self._build_controller_env(connected=False, capture_method=method, feature_set=features)
        with (
            patch.object(game_window.win32gui, "GetForegroundWindow", return_value=12),
            patch.object(game_window.win32gui, "IsWindow", return_value=True),
            patch.object(
                game_window, "active_and_send_mouse_delta", side_effect=lambda *a, **kw: controller.cancel_start()
            ),
        ):
            self.assertFalse(controller.start_device())
        method.get_frame.assert_not_called()
        features.find_feature.assert_not_called()

    def test_blocks_launched_game_until_real_page_login_appears(self):
        login_frame = _load_login_source_frame()
        splash_frame = np.zeros_like(login_frame)
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 FeatureSet.__init__ 漏标 str | None
        feature_set = FeatureSet(debug=False, coco_json=None, **config["template_matching"])

        show_login = threading.Event()
        saw_multiple_non_login = threading.Event()
        non_login_polls = 0

        capture_method = Mock()
        capture_method.connected.return_value = True

        def fake_get_frame(busy_wait=0):
            nonlocal non_login_polls
            if show_login.is_set():
                return login_frame
            non_login_polls += 1
            if non_login_polls >= 4:
                saw_multiple_non_login.set()
            return splash_frame

        capture_method.get_frame.side_effect = fake_get_frame
        controller, _, communicate, _ = self._build_controller_env(
            connected=False,
            capture_method=capture_method,
            feature_set=feature_set,
        )

        result = []
        worker = threading.Thread(target=lambda: result.append(controller.start_device()))
        worker.start()
        try:
            self.assertTrue(saw_multiple_non_login.wait(timeout=2.0), "start_device 未持续轮询非登录画面")
            self.assertTrue(worker.is_alive(), "page_login 尚未出现，start_device 应保持阻塞")
            communicate.starting_emulator.emit.assert_not_called()

            show_login.set()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive(), "page_login 出现后 start_device 应解除阻塞")
        finally:
            show_login.set()
            worker.join(timeout=2.0)

        self.assertEqual(result, [True])
        communicate.starting_emulator.emit.assert_called_once_with(True, None, 0)

    def test_do_start_blocks_task_execution_until_page_login_appears(self):
        login_frame = _load_login_source_frame()
        splash_frame = np.zeros_like(login_frame)
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 FeatureSet.__init__ 漏标 str | None
        feature_set = FeatureSet(debug=False, coco_json=None, **config["template_matching"])

        show_login = threading.Event()
        saw_non_login = threading.Event()

        capture_method = Mock()
        capture_method.connected.return_value = True

        def fake_get_frame(busy_wait=0):
            if show_login.is_set():
                return login_frame
            saw_non_login.set()
            return splash_frame

        capture_method.get_frame.side_effect = fake_get_frame
        controller, _, _, _ = self._build_controller_env(
            connected=False,
            capture_method=capture_method,
            feature_set=feature_set,
        )

        executor = Mock()
        executor.exclusive_owner = None
        executor.current_task = None
        executor.feature_set = feature_set
        executor.get_all_tasks.return_value = []
        self.stack.enter_context(patch.object(og, "executor", executor, create=True))
        self.stack.enter_context(patch.object(controller, "check_auto_hdr"))
        self.stack.enter_context(patch.object(controller, "check_gpu_driver_post_processing"))

        task = Mock()
        task.enabled = False
        task._enabled = False
        task.paused = False
        task.executor = executor

        result = []
        worker = threading.Thread(target=lambda: result.append(controller.do_start(task)))
        worker.start()
        try:
            self.assertTrue(saw_non_login.wait(timeout=2.0))
            self.assertTrue(worker.is_alive())
            executor.enqueue_onetime_task.assert_not_called()
            executor.start.assert_not_called()

            show_login.set()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive())
        finally:
            show_login.set()
            worker.join(timeout=2.0)

        self.assertEqual(result, [True])
        executor.enqueue_onetime_task.assert_called_once_with(task)
        executor.start.assert_called_once_with()

    def test_already_connected_game_does_not_wait_for_page_login(self):
        splash_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        capture_method = Mock(spec=ForegroundBitBltCaptureMethod)
        capture_method.hwnd_window = Mock(hwnd=73, top_hwnd=73, pos_valid=True)
        capture_method.connected.return_value = True
        capture_method.get_frame.return_value = splash_frame
        feature_set = Mock()
        feature_set.find_feature.return_value = []

        controller, _, communicate, _ = self._build_controller_env(
            connected=True,
            capture_method=capture_method,
            feature_set=feature_set,
            mock_ready=False,
        )

        with patch.object(start_login_page_patch, "foreground_capture_window") as focus:
            self.assertTrue(controller.start_device(initial_refresh_done=True))
        focus.assert_not_called()
        capture_method.get_frame.assert_called_once_with(busy_wait=1)
        feature_set.find_feature.assert_not_called()
        communicate.starting_emulator.emit.assert_called_once_with(True, None, 0)

    def test_cancel_start_unblocks_waiting_for_page_login(self):
        splash_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        polled = threading.Event()
        capture_method = Mock()
        capture_method.connected.return_value = True

        def fake_get_frame(busy_wait=0):
            polled.set()
            return splash_frame

        capture_method.get_frame.side_effect = fake_get_frame
        feature_set = Mock()
        feature_set.find_feature.return_value = []

        controller, _, communicate, _ = self._build_controller_env(
            connected=False,
            capture_method=capture_method,
            feature_set=feature_set,
        )

        result = []
        worker = threading.Thread(target=lambda: result.append(controller.start_device()))
        worker.start()
        try:
            self.assertTrue(polled.wait(timeout=2.0))
            self.assertTrue(worker.is_alive())
            controller.cancel_start()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive())
        finally:
            controller.cancel_start()
            worker.join(timeout=2.0)

        self.assertEqual(result, [False])
        communicate.starting_emulator.emit.assert_called_once_with(True, None, 0)

    def test_exit_event_unblocks_waiting_for_page_login(self):
        splash_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        polled = threading.Event()
        capture_method = Mock()
        capture_method.connected.return_value = True

        def fake_get_frame(busy_wait=0):
            polled.set()
            return splash_frame

        capture_method.get_frame.side_effect = fake_get_frame
        feature_set = Mock()
        feature_set.find_feature.return_value = []

        controller, _, communicate, exit_event = self._build_controller_env(
            connected=False,
            capture_method=capture_method,
            feature_set=feature_set,
        )

        result = []
        worker = threading.Thread(target=lambda: result.append(controller.start_device()))
        worker.start()
        try:
            self.assertTrue(polled.wait(timeout=2.0))
            self.assertTrue(worker.is_alive())
            exit_event.set()
            worker.join(timeout=2.0)
            self.assertFalse(worker.is_alive())
        finally:
            exit_event.set()
            worker.join(timeout=2.0)

        self.assertEqual(result, [False])
        communicate.starting_emulator.emit.assert_not_called()

    def test_survives_disconnect_none_frame_and_capture_error_before_login(self):
        splash_frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        login_frame = np.ones((1080, 1920, 3), dtype=np.uint8)

        connected_states = iter([False, True, True, True, True])
        capture_method = Mock()
        capture_method.connected.side_effect = lambda: next(connected_states, True)
        capture_method.get_frame.side_effect = [
            None,
            RuntimeError("transient capture failure"),
            splash_frame,
            login_frame,
        ]

        feature_set = Mock()
        feature_set.find_feature.side_effect = lambda frame, name, **kwargs: (
            [object()] if frame is login_frame and name == FeatureList.login_out.value else []
        )

        controller, device_manager, communicate, _ = self._build_controller_env(
            connected=False,
            capture_method=capture_method,
            feature_set=feature_set,
        )

        self.assertTrue(controller.start_device())
        self.assertGreaterEqual(device_manager.do_refresh.call_count, 2)
        self.assertEqual(capture_method.get_frame.call_count, 4)
        communicate.starting_emulator.emit.assert_called_once_with(True, None, 0)

    def test_skips_login_wait_when_device_ready_check_fails(self):
        capture_method = Mock()
        capture_method.connected.return_value = True
        feature_set = Mock()

        controller, _, _, _ = self._build_controller_env(
            connected=False,
            capture_method=capture_method,
            feature_set=feature_set,
        )
        controller.start_timeout = 0

        with (
            patch.object(controller, "check_device_error", return_value="not ready"),
            patch.object(controller, "_wait_until_login_page") as wait_login,
        ):
            self.assertFalse(controller.start_device())
            wait_login.assert_not_called()

    def test_is_page_login_visible_respects_page_kwargs_and_relative_box(self):
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        feature_set = Mock()
        feature_set.find_feature.side_effect = [[], [object()]]

        custom_page = Page.__new__(Page)
        custom_page.check_feature = [FeatureList.login_in, FeatureList.login_out]
        custom_page.check_kwargs = {"threshold": 0.9}
        custom_page.relative_box = (0.9, 0.6, 1.0, 0.8)

        self.assertTrue(start_login_page_patch._is_page_login_visible(frame, feature_set, page=custom_page))
        self.assertEqual(feature_set.find_feature.call_count, 2)
        second_call = feature_set.find_feature.call_args_list[1]
        self.assertEqual(second_call.args[1], FeatureList.login_out.value)
        self.assertEqual(second_call.kwargs["limit"], 1)
        self.assertEqual(second_call.kwargs["threshold"], 0.9)
        box = second_call.kwargs["box"]
        self.assertEqual((box.x, box.y, box.width, box.height), (1728, 648, 192, 216))

    def test_install_is_idempotent_and_uses_page_login_object(self):
        cls = start_controller.StartController
        before_start = cls.start_device
        before_ready = cls._wait_until_device_ready
        before_check = cls.check_device_error
        start_login_page_patch.install_start_login_page_patch()
        self.assertIs(cls.start_device, before_start)
        self.assertIs(cls._wait_until_device_ready, before_ready)
        self.assertIs(cls.check_device_error, before_check)
        self.assertIs(start_login_page_patch._get_login_page(), page_login)

    def test_startup_patches_registers_start_login_page_patch(self):
        import inspect

        from src.patches import startup_patches

        source = inspect.getsource(startup_patches.install_startup_patches)
        self.assertIn("install_start_login_page_patch()", source)


if __name__ == "__main__":
    unittest.main()
