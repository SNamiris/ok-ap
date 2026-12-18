import json
import logging
import os
import threading
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import Protocol, cast
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import og
from ok.core import start_controller
from ok.device.capture import BitBltCaptureMethod, WindowsGraphicsCaptureMethod
from ok.feature.FeatureSet import FeatureSet
from onnxocr.onnx_paddleocr import ONNXPaddleOcr

from src.config import config
from src.data.feature_list import FeatureList
from src.data.page import Page, page_login
from src.patches import start_login_page_patch
from src.patches.native_standby import NativeDeviceManager, _NativeWindow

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


def _update_frame(name="resource_update"):
    # 下载提示和下载后重启提示的局部回归样本，按原画面位置放回。仅用于测试。
    popup = cv2.imread(str(ROOT / f"tests/fixtures/login/{name}.jpg"))
    assert popup is not None
    frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
    frame[420:700, 480:1440] = popup
    return frame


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
        self.stack.enter_context(patch.object(cls, "check_resolution", cls.check_resolution))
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

        self.ocr_lib = Mock()
        executor = SimpleNamespace(
            feature_set=feature_set,
            ocr_lib=self.ocr_lib,
            check_frame_and_resolution=Mock(return_value=(True, "1920x1080")),
        )
        global_config = Mock()
        global_config.get_config.return_value = {"Launch with DX11": False}
        communicate = Mock()

        self.stack.enter_context(patch.object(og, "device_manager", device_manager))
        self.stack.enter_context(patch.object(og, "executor", executor, create=True))
        self.stack.enter_context(patch.object(og, "global_config", global_config, create=True))
        self.stack.enter_context(patch.object(start_controller, "Handler"))
        self.stack.enter_context(patch.object(start_controller, "is_admin", return_value=True))
        self.stack.enter_context(patch.object(start_controller, "communicate", communicate))
        self.startfile = self.stack.enter_context(patch.object(os, "startfile"))

        exit_event = threading.Event()
        # 启动闸门本身可以无限等待。回归时若一直未识别到登录页，让测试及时失败。
        watchdog = threading.Timer(5, exit_event.set)
        watchdog.start()
        self.stack.callback(watchdog.cancel)
        controller = start_controller.StartController(config, exit_event)
        self.stack.enter_context(patch.object(controller, "_wait_until_started_window_stable", return_value=True))
        if mock_ready:
            self.stack.enter_context(patch.object(controller, "check_device_error", return_value=None))
        return controller, device_manager, communicate, exit_event

    def test_startup_reads_both_backends_without_activating_or_restoring_game(self):
        login = _load_login_source_frame()
        for backend in (BitBltCaptureMethod, WindowsGraphicsCaptureMethod):
            with self.subTest(backend=backend):
                method = Mock(spec=backend)
                method.hwnd_window = Mock(hwnd=73, top_hwnd=73, pos_valid=True)
                method.connected.return_value = True
                method.get_frame.side_effect = [np.zeros_like(login), login]
                features = Mock()
                features.find_feature.side_effect = lambda frame, name, **kw: (
                    [object()] if frame is login and name == FeatureList.login_out.value else []
                )
                controller, _, _, _ = self._build_controller_env(
                    connected=False, capture_method=method, feature_set=features, mock_ready=False
                )
                with patch("src.core.game_window.local_capture_hwnd", return_value=73):
                    self.assertTrue(controller.start_device())
                self.assertEqual(method.get_frame.call_count, 2)
                self.assertIs(features.find_feature.call_args.args[0], login)
                method.hwnd_window.bring_to_front.assert_not_called()

    def test_invalid_window_is_not_recentered_for_the_first_frame(self):
        method = Mock(spec=BitBltCaptureMethod)
        method.hwnd_window = Mock(hwnd=73, pos_valid=False)
        method.connected.return_value = True
        controller, _, _, _ = self._build_controller_env(
            connected=True, capture_method=method, feature_set=Mock(), mock_ready=False
        )
        with patch("ok.util.window.resize_window") as resize:
            self.assertTrue(controller.check_device_error())
        resize.assert_not_called()
        method.get_frame.assert_not_called()
        method.hwnd_window.bring_to_front.assert_not_called()

    def test_blocks_launched_game_until_real_page_login_appears(self):
        login_frame = _load_login_source_frame()
        splash_frame = np.zeros_like(login_frame)
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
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
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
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
        capture_method = Mock(spec=BitBltCaptureMethod)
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

        with patch("src.core.game_window.local_capture_hwnd", return_value=73):
            self.assertTrue(controller.start_device(initial_refresh_done=True))
        capture_method.hwnd_window.bring_to_front.assert_not_called()
        capture_method.get_frame.assert_called_once_with(busy_wait=1)
        self.assertEqual(
            [call.args[1] for call in feature_set.find_feature.call_args_list], [FeatureList.confirm_button.value]
        )
        self.ocr_lib.assert_not_called()
        communicate.starting_emulator.emit.assert_called_once_with(True, None, 0)

    def test_issue_231_confirms_update_and_waits_for_login_even_after_long_download(self):
        ocr = ONNXPaddleOcr(logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True)
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 允许拆分模板不传 COCO。
        features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        login = _load_login_source_frame()
        update = _update_frame()
        blank = np.zeros_like(update)
        for connected in (False, True):
            with self.subTest(connected=connected):
                method = Mock()
                method.connected.return_value = True
                controller, dm, _, _ = self._build_controller_env(
                    connected=connected, capture_method=method, feature_set=features, mock_ready=False
                )
                self.ocr_lib.return_value = ocr
                clock = Mock()
                clock.monotonic.return_value = 10.0
                # 已连接时弹窗可能只出现在首帧。新启动时它可能稍后出现并短暂停留。
                frames = iter([update, blank, login] if connected else [blank, update, update, blank, login])

                def capture(busy_wait=0):
                    frame = next(frames)
                    if frame is blank and dm.interaction.click.called:
                        clock.monotonic.return_value += 3600
                    return frame

                method.get_frame.side_effect = capture
                with patch.object(start_login_page_patch, "time", clock):
                    self.assertTrue(controller.start_device())
                dm.interaction.click.assert_called_once_with(1173, 670, down_time=0.05)
                self.assertIsNone(next(frames, None), "必须等到登录页出现才能启动任务")

    def test_restart_prompt_must_explicitly_identify_the_update(self):
        frame = _update_frame()
        executor = Mock()
        confirm = Mock()
        executor.feature_set.find_feature.return_value = [confirm]
        for message, expected in (
            ("检测到更新内容，游戏即将重启", "update_restart"),
            ("检测到更新内容 游戏即将重启", "update_restart"),
            ("当前存在未下载的更新内容，游戏即将重启。", "update_restart"),
            ("检测到游戏更新，需要重启游戏完成更新", "update_restart"),
            ("检测到游戏更新，请重启游戏完成更新", "update_restart"),
            ("请重启游戏完成更新", None),
            ("偵測到遊戲更新，需要重新啟動遊戲完成更新", "update_restart"),
            ("偵測到遊戲更新，請重新啟動遊戲以完成更新", "update_restart"),
            ("需要更新 1.2G 的遊戲資源", "resource_update"),
            ("是否確認開始檢測遊戲資源完整性？", None),
            ("檢查完成，遊戲即將重新啟動，重啟後將下載缺失資源", None),
            ("檔案不完整，請重新啟動遊戲", None),
            (
                "アップデートが見つかりました。アップデートを完了するにはゲームを再起動する必要があります。",
                "update_restart",
            ),
            ("ゲームの更新が検出されました。ゲームを再起動し更新を完了してください。", "update_restart"),
            ("ゲームを再起動し更新を完了してください。", None),
            ("ゲームリソースの整合性のチェックを行いますか？", None),
            ("更新完毕，即将进入游戏！", None),
            ("检查完成，游戏即将重启，重启后将下载缺失资源", None),
            ("资源不完整，请重启游戏", None),
            ("是否确认开始检测游戏资源完整性？", None),
            ("リソースが不完全です。ゲームを再起動してください。", None),
        ):
            with self.subTest(message=message):
                executor.ocr_lib.return_value.ocr.return_value = [[(None, (message, 0.99))]]
                result = start_login_page_patch._find_resource_update_confirm(frame, executor)
                self.assertEqual(result, (expected, confirm) if expected is not None else None)

    def test_unrelated_confirmation_does_not_click_or_block_connected_game(self):
        method = Mock()
        method.connected.return_value = True
        method.get_frame.return_value = _update_frame()
        features = Mock()
        features.find_feature.return_value = [Mock()]
        controller, dm, _, _ = self._build_controller_env(
            connected=True, capture_method=method, feature_set=features, mock_ready=False
        )
        for message in ("是否退出游戏？", "网络连接异常，请重启游戏", "检测到更新内容，请重启游戏", "游戏即将重启"):
            with self.subTest(message=message):
                method.get_frame.reset_mock()
                self.ocr_lib.return_value.ocr.return_value = [[(None, (message, 0.99))]]
                self.assertTrue(controller.start_device())
                dm.interaction.click.assert_not_called()
                method.get_frame.assert_called_once_with(busy_wait=1)

    def test_update_and_restart_have_separate_retry_delays_and_wait_for_login(self):
        ocr = ONNXPaddleOcr(logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True)
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 允许拆分模板不传 COCO。
        features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        update = _update_frame()
        restart = _update_frame("update_restart")
        login = _load_login_source_frame()
        method = Mock()
        method.connected.return_value = True
        method.get_frame.side_effect = [update, restart, restart, np.zeros_like(login), login]
        controller, dm, _, _ = self._build_controller_env(
            connected=False, capture_method=method, feature_set=features, mock_ready=False
        )
        self.ocr_lib.return_value = ocr
        with patch.object(start_login_page_patch, "time") as clock:
            clock.monotonic.return_value = 10.0
            self.assertTrue(controller.start_device())
        self.assertEqual(dm.interaction.click.call_args_list, [call(1173, 670, down_time=0.05)] * 2)
        self.assertEqual(method.get_frame.call_count, 5)

    def test_native_restart_rechecks_new_window_before_enabling_pending_task(self):
        restart = _update_frame("update_restart")
        login = _load_login_source_frame()
        old = Mock(spec=WindowsGraphicsCaptureMethod)
        old.connected.return_value = True
        old.get_frame.return_value = restart
        old.hwnd_window = Mock(spec=_NativeWindow, hwnd=73, top_hwnd=73, pos_valid=True)
        old.hwnd_window.game_exited.return_value = False
        new = Mock(spec=WindowsGraphicsCaptureMethod)
        new.connected.return_value = True
        new.get_frame.side_effect = [np.zeros_like(login), login]
        new.hwnd_window = Mock(hwnd=85, top_hwnd=85, pos_valid=True)
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 允许拆分模板不传 COCO。
        features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        controller, dm, _, _ = self._build_controller_env(
            connected=True, capture_method=old, feature_set=features, mock_ready=False
        )
        dm.__class__ = NativeDeviceManager
        dm._switch = threading.RLock()
        dm.confirm_update_restart = NativeDeviceManager.confirm_update_restart.__get__(dm)
        old.hwnd_window.device_manager = dm
        self.ocr_lib.return_value.ocr.return_value = [[(None, ("检测到更新内容，游戏即将重启", 0.99))]]
        executor = og.executor
        assert executor is not None
        executor.exclusive_owner = executor.current_task = None
        executor.get_all_tasks = lambda: []
        executor.start = Mock()
        executor.enqueue_onetime_task = Mock()
        task = Mock(enabled=False, paused=False, executor=executor)

        def close_game(*args, **kwargs):
            old.hwnd_window.game_exited.return_value = True
            dm.capture_method = dm.hwnd_window = None
            return True

        def refresh(*args):
            if dm.hwnd_window is None:
                dm.hwnd_window = new.hwnd_window
                dm.capture_method = new

        def stable():
            self.assertIs(dm.hwnd_window, new.hwnd_window)
            self.assertTrue(controller.is_task_pending(task))
            executor.enqueue_onetime_task.assert_not_called()
            return True

        dm.interaction.click.side_effect = close_game
        dm.do_refresh.side_effect = refresh
        controller._wait_until_started_window_stable.side_effect = stable
        with (
            patch("src.core.game_window.local_capture_hwnd", side_effect=lambda w: w.hwnd),
            patch.object(controller, "check_auto_hdr"),
            patch.object(controller, "check_gpu_driver_post_processing"),
        ):
            self.assertTrue(controller.do_start(task))
        dm.interaction.click.assert_called_once_with(1173, 670, down_time=0.05)
        self.assertIsNone(dm._update_restart_window)
        controller._wait_until_started_window_stable.assert_called_once()
        self.assertEqual(executor.check_frame_and_resolution.call_count, 2)
        self.assertEqual(new.get_frame.call_count, 2)
        executor.enqueue_onetime_task.assert_called_once_with(task)
        executor.start.assert_called_once()
        self.startfile.assert_not_called()

    def test_cancel_during_update_recognition_prevents_click(self):
        method = Mock()
        method.connected.return_value = True
        method.get_frame.return_value = _update_frame()
        features = Mock()
        features.find_feature.return_value = [Mock()]
        controller, dm, _, _ = self._build_controller_env(connected=False, capture_method=method, feature_set=features)

        def cancel_during_ocr(image):
            controller.cancel_start()
            return [[(None, ("需要更新 1.2G", 0.99)), (None, ("的游戏资源", 0.99))]]

        self.ocr_lib.return_value.ocr.side_effect = cancel_during_ocr
        self.assertFalse(controller.start_device())
        dm.interaction.click.assert_not_called()

    def test_failed_update_click_retries_only_after_delay_and_fresh_recognition(self):
        update = _update_frame()
        restart = _update_frame("update_restart")
        login = _load_login_source_frame()
        method = Mock()
        method.connected.return_value = True
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 允许拆分模板不传 COCO。
        features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        controller, dm, _, _ = self._build_controller_env(connected=False, capture_method=method, feature_set=features)
        clock = Mock()
        clicks = []
        frames = iter(
            [
                (0, update),
                (1, update),
                (6, update),
                (7, update),
                (8, restart),
                (9, restart),
                (12.9, restart),
                (13, restart),
                (14, login),
            ]
        )

        def capture(busy_wait=0):
            clock.monotonic.return_value, frame = next(frames)
            return frame

        def recognize(image):
            if clock.monotonic() >= 8:
                # 下载确认后还有重启提示。仍需核对新帧、限制重试频率并等待登录页。
                return [[(None, ("检测到更新内容，", 0.98)), (None, ("游戏即将重启", 0.97))]]
            message = "是否退出游戏？" if clock.monotonic() == 6 else "需要更新 1.2 G 的游戏资源"
            return [[(None, (message, 0.99))]]

        def click(*args, **kwargs):
            clicks.append(clock.monotonic())
            return len(clicks) > 1

        method.get_frame.side_effect = capture
        self.ocr_lib.return_value.ocr.side_effect = recognize
        dm.interaction.click.side_effect = click
        with patch.object(start_login_page_patch, "time", clock):
            self.assertTrue(controller.start_device())
        # 下载和重启分别限频。重启可在第 8 秒首次确认，同类重试必须等到第 13 秒。
        self.assertEqual(clicks, [0, 7, 8, 13])
        self.assertIsNone(next(frames, None))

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
