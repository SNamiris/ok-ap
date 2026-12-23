"""Use the same full-size screenshots for startup, navigation and cloud recovery."""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import cv2
from ok.feature.FeatureSet import FeatureSet

from cloud.stream_recovery import _title_point
from src.account.session import SessionLost, bind_session, session_account
from src.config import config
from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.page import page_login
from src.patches.start_login_page_patch import _is_page_login_visible

SOURCE_DIR = Path(__file__).resolve().parents[1] / "ok_templates"


class TestLoginScreen(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.features = FeatureSet(debug=False, coco_json="", **config["template_matching"])

    def screen(self, name):
        frame = cv2.imread(str(SOURCE_DIR / f"{name}.png"))
        assert frame is not None, name
        executor = Mock(feature_set=self.features, frame=frame, exit_event=None, pause_start=None)
        executor.method.height, executor.method.width = frame.shape[:2]
        executor.device_manager.supported_ratio = 16 / 9
        task = BaseGameTask(executor, SimpleNamespace(tr=str))
        task.click = Mock()
        return task, frame

    def test_native_and_cloud_recognize_jp_and_cn_titles_but_not_dialogs_or_the_world(self):
        self.assertIs(page_login.check_feature, FeatureList.login_setting)
        for name, title in (
            ("screenshot_20261201_194738", True),
            ("screenshot_20260915_200549", True),
            ("login_start_journey", True),
            ("screenshot_20260915_215005", False),
            ("screenshot_20260916_022346", False),
            ("login_duplicate", False),
            ("screenshot_20260918_224930", False),
        ):
            with self.subTest(source=name):
                task, frame = self.screen(name)
                self.assertEqual(_is_page_login_visible(frame, self.features, page=page_login), title)
                self.assertEqual(task._ui_page_appear_in_frame(page_login, frame), title)
                height, width = frame.shape[:2]
                expected = (round(0.5015 * width), round(0.8921 * height)) if title else None
                self.assertEqual(_title_point(task, frame), expected)
                if not title:
                    self.assertFalse(task.handle_login(frame))
                    task.click.assert_not_called()

    def test_exit_arrow_alone_is_a_task_fallback_but_not_a_startup_or_cloud_title(self):
        task, frame = self.screen("login_start_journey")
        features = Mock()
        features.find_feature.side_effect = lambda _frame, name, **kwargs: (
            [object()] if name == FeatureList.login_out.value else []
        )
        self.assertFalse(_is_page_login_visible(frame, features, page=page_login))
        self.assertEqual([c.args[1] for c in features.find_feature.call_args_list], [FeatureList.login_setting.value])
        task._ui_page_appear_in_frame = Mock(return_value=False)
        self.assertIsNone(_title_point(task, frame))
        self.assertTrue(task.handle_login(frame))
        task.click.assert_called_once_with(0.5, 0.5)

    def test_setting_without_exit_arrow_respects_login_and_verified_session_guards(self):
        task, frame = self.screen("login_start_journey")
        task._has_login_out_button = Mock(return_value=False)
        self.assertTrue(task.handle_login(frame))
        task.click.assert_called_once_with(0.5, 0.5)
        task.click.reset_mock()
        task._logged_in = True
        self.assertFalse(task.handle_login(frame))
        for logged_in in (True, False):
            with self.subTest(logged_in=logged_in):
                task._logged_in = logged_in
                bind_session(task, "verified")
                self.assertEqual(session_account(task), "verified")
                with self.assertRaises(SessionLost):
                    task.handle_login(frame)
                self.assertEqual(session_account(task), "")
        task.click.assert_not_called()
