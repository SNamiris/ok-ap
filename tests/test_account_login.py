"""Exercise the login state machine with an offline screen sequence."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from src.account.login import login_account
from src.data.feature_list import FeatureList
from src.data.lang import get_lang_accessor
from src.data.page import page_login, page_menu

HUD = ("world",) * 3
SELECT = ("switch", "list", "selected")
PROMPTS = {"return": "是否确认返回登录界面？", "sign_out": "是否确认要登出账号？", "exit": "是否确认要退出游戏？"}
TARGET = "13800001111"
MASKED = "138＊＊＊＊1111"


class TestAccountLogin(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("src.account.login.read_account_snapshot", return_value={"account_registry": {}}))

        def toolbar(frame, *, menu):
            if menu:
                return "power"
            return "sdk" if frame in ("title", "setting") else None

        self.enterContext(patch("src.account.login.toolbar_button", side_effect=toolbar))
        self.enterContext(
            patch("src.account.login.records_panel_visible", side_effect=(*SELECT, "two_rows", "wrong").__contains__)
        )

    def replay(self, *frames):
        task = Mock(lang=get_lang_accessor("en_US"), LOGIN_MAIN_STABLE_SECONDS=1.5)
        task.executor.device_manager.hwnd_window = SimpleNamespace(hwnd=1)
        task.is_loading_screen.side_effect = lambda f: f == "loading"
        task._map_hud.side_effect = lambda f: f == "world"
        task._has_login_out_button.side_effect = lambda f: f == "title"
        task._main_prompt_visible.side_effect = PROMPTS.__contains__
        task._ui_page_appear_in_frame.side_effect = lambda page, frame: (
            (page is page_menu and frame == "menu") or (page is page_login and frame in ("setting", "setting_only"))
        )

        def screens():
            for second, frame in enumerate(frames, 1):
                task.active_time.return_value = second
                yield frame

        def detect(feature, *, frame, **kwargs):
            if frame in PROMPTS and feature == FeatureList.confirm_button_2:
                return "confirm"
            if frame in ("title", "setting") and feature == FeatureList.login_start_journey:
                return "journey"
            if frame in ("switch", "selected", "wrong"):
                return {FeatureList.login_in: "login", FeatureList.account_switch: "switch"}.get(feature)
            return None

        def read(box, frame, match=None):
            if frame in PROMPTS:
                return [SimpleNamespace(name=PROMPTS[frame])]
            assert match is not None
            if box == 0.3702:
                names = {"list": [MASKED], "two_rows": [MASKED, TARGET]}.get(frame, [])
            else:
                names = {"selected": [MASKED], "wrong": ["138****2222"]}.get(frame, [])
            return [name for name in names if match.fullmatch(name)]

        task.loop.return_value = screens()
        task.find_one.side_effect = detect
        task.box_of_screen.side_effect = lambda left, *_: left
        task.ocr.side_effect = read
        result = login_account(task, TARGET)
        return result, task.send_key.call_args_list, [c.args[0] for c in task.click_at_box.call_args_list]

    def test_setting_icon_needs_a_current_sdk_or_journey_button_and_never_replaces_selection(self):
        frames = (
            "setting_only",
            "setting",
            "sign_out",
            "switch",
            "setting",
            "list",
            "selected",
            "unknown",
            "setting_only",
            "setting",
            "unknown",
            "setting",
            *HUD,
        )
        success, keys, clicks = self.replay(*frames)
        self.assertTrue(success)
        self.assertEqual(keys, [])
        self.assertEqual(clicks, ["sdk", "confirm", "switch", MASKED, "login", "journey", "journey"])

    def test_login_retries_recognized_pages_and_requires_an_unambiguous_account_and_stable_world(self):
        steps = ("world", "menu", "return", "title", "sign_out", *SELECT, "title")
        dropped = tuple(frame for step in steps for frame in (step, None, step, None))
        buttons = ("power", "confirm", "sdk", "confirm", "switch", MASKED, "login", "journey")
        for frames, success, expected in (
            ((*dropped, "loading", *HUD), True, [button for button in buttons for _ in range(2)]),
            (("menu", "exit", "sign_out"), False, ["power"]),
            (("switch", "two_rows", *HUD), False, ["switch"]),
            (("switch", "list", "wrong", *HUD), False, ["switch", MASKED]),
            ((*SELECT, "world", "loading", "world"), False, ["switch", MASKED, "login"]),
        ):
            with self.subTest(frames=frames):
                result, keys, clicks = self.replay(*frames)
                self.assertEqual(result, success)
                self.assertEqual(keys, [call("esc")] * 2 if frames[0] == "world" else [])
                self.assertEqual(clicks, expected)
