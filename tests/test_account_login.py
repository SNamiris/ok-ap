import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import cv2
from ok import TaskDisabledException
from ok.feature.FeatureSet import FeatureSet

from src.account.login import _account_pattern, _next_input, _Stage, login_account
from src.account.login_controls import records_panel_visible, toolbar_button
from src.account.session import bind_session, session_account
from src.config import config
from src.core.base_game_task import BaseGameTask
from src.data.feature_list import FeatureList
from src.data.lang import get_lang_accessor
from src.data.page import page_claim_popup, page_menu, page_small_month_card
from src.interaction.cloud_game import CloudInteraction
from src.interaction.mouse import InputFocusError

TEMPLATES = Path(__file__).resolve().parents[1] / "ok_templates"
HUD = ("world",) * 3
SELECT = ("switch", "list", "selected")
PROMPTS = {
    "return": "是否确认返回登录界面？",
    "sign_out": "是否确认要登出账号？",
    "exit": "是否确认要退出游戏？",
    "purchase": "是否确认购买商品？",
    "wrong_dialog": "是否确认要登出账号？附加操作",
}


class TestAccountLogin(unittest.TestCase):
    def setUp(self):
        self.snapshot = self.enterContext(patch("src.account.login.read_account_snapshot"))
        self.snapshot.return_value = {"account_registry": {}}
        self.enterContext(
            patch(
                "src.account.login.toolbar_button",
                side_effect=lambda frame, *, menu: {"menu": "power", "title": "sdk"}.get(frame),
            )
        )
        self.enterContext(
            patch(
                "src.account.login.records_panel_visible",
                side_effect=lambda frame: frame in (*SELECT, "list_moved", "two_rows", "ambiguous", "wrong", "missing"),
            )
        )

    def replay(self, *frames):
        task = Mock()
        task.lang = get_lang_accessor("en_US")
        task.LOGIN_MAIN_STABLE_SECONDS = 1.5
        task.safe_box = "dismiss"
        task.executor.pause_start = 0
        task._active_time_paused_total = 0
        task._task_pause_started_at = None
        task.executor.device_manager.hwnd_window = task.hwnd
        task.hwnd.hwnd = 1
        task.now = 0

        def replay_frames():
            for item in frames:
                delay, frame = item if isinstance(item, tuple) else (1.0, item)
                task.now += delay
                if frame == "resume":
                    task.executor.pause_start += 1
                yield frame

        task.loop.return_value = replay_frames()
        task.active_time.side_effect = lambda: task.now
        task.is_loading_screen.side_effect = lambda f: f == "loading"
        task._map_hud.side_effect = lambda f: f in ("world", "popup_over_world", "claim", "monthly")
        task._has_login_out_button.side_effect = lambda f: f in ("title", "no_sdk")
        task._main_prompt_visible.side_effect = lambda f: f in PROMPTS or f == "popup_over_world"
        task._ui_page_appear_in_frame.side_effect = lambda p, f: (
            (p is page_menu and f in ("menu", "old_menu"))
            or (p is page_claim_popup and f == "claim")
            or (p is page_small_month_card and f == "monthly")
        )

        def detect(feature, *, frame, **kwargs):
            if feature in (FeatureList.confirm_button_2, FeatureList.confirm_button_3):
                return "confirm" if frame in PROMPTS else None
            if feature == FeatureList.login_duplicate and frame == "duplicate":
                return "duplicate"
            if feature == FeatureList.login_start_journey and frame == "title":
                return "journey"
            if frame in ("switch", "selected", "ambiguous", "wrong"):
                return {FeatureList.login_in: "login", FeatureList.account_switch: "switch"}.get(feature)
            return None

        task.find_one.side_effect = detect
        task.box_of_screen.side_effect = lambda x, *_: x

        def read(box, frame, **kwargs):
            if box == 0.27:
                return [SimpleNamespace(name=PROMPTS[frame])]
            if box == 0.3702:
                return {
                    "list": ["row"],
                    "list_moved": ["new_row"],
                    "unknown": ["stray_match"],
                    "two_rows": ["row", "other"],
                }.get(frame, [])
            return {"selected": ["target"], "ambiguous": ["target", "other"]}.get(frame, [])

        task.ocr.side_effect = read
        return task

    def clicks(self, task):
        return [c.args[0] for c in task.click_at_box.call_args_list]

    def test_every_input_can_be_swallowed(self):
        steps = ["world", "menu", "return", "title", "sign_out", *SELECT, "title"]
        task = self.replay(*(f for step in steps for f in (step, None, step, None)), "loading", *HUD)
        self.assertTrue(login_account(task, "13800001111"))
        task.loop.assert_called_once_with(120, raise_if_time_out=False)
        self.assertEqual(task.send_key.call_args_list, [call("esc")] * 2)
        buttons = ("power", "confirm", "sdk", "confirm", "switch", "row", "login", "journey")
        self.assertEqual(self.clicks(task), [name for name in buttons for _ in range(2)])
        patterns = [c.kwargs["match"] for c in task.ocr.call_args_list if "match" in c.kwargs]
        self.assertTrue(all(p is patterns[0] for p in patterns))
        self.assertRegex("138＊＊＊＊1111", patterns[0])
        self.assertNotRegex("138****2222", patterns[0])

    def test_masks_cannot_select_a_different_registered_account_or_match_a_suffix(self):
        self.snapshot.return_value = {"account_registry": {"other": {"username": "13833331111"}}}
        pattern = _account_pattern("13800001111")
        self.assertRegex("13800001111", pattern)
        self.assertNotRegex("138****1111", pattern)
        self.assertNotRegex("13833331111", pattern)
        literal = _account_pattern("a.b")
        self.assertNotRegex("axb", literal)
        self.assertNotRegex("a.b2", literal)
        self.assertRegex("a.b", literal)

    def test_child_session_binding_uses_the_remote_game_window(self):
        info = {"exists": True, "hwnd": 31}
        window = SimpleNamespace(is_child_session=True, hwnd=0, info=lambda: info)
        task = SimpleNamespace(executor=SimpleNamespace(interaction=SimpleNamespace(hwnd_window=window)))
        bind_session(task, "acc_00000000000a")
        self.assertEqual(session_account(task), "acc_00000000000a")
        info["hwnd"] = 32
        self.assertEqual(session_account(task), "")

    def test_no_click_when_logout_cannot_get_focus(self):
        task = self.replay("title")
        task.active_and_send_mouse_delta.return_value = False
        self.assertFalse(login_account(task, "first"))
        task.click_at_box.assert_not_called()
        task.ocr.assert_not_called()

    def test_ambiguous_or_mismatched_selection_stops_before_login(self):
        for suffix, expected in (
            (("two_rows",), ["switch"]),
            (("missing",), ["switch"]),
            (("list", "ambiguous"), ["switch", "row"]),
            (("list", "wrong"), ["switch", "row"]),
        ):
            with self.subTest(suffix=suffix):
                task = self.replay("switch", *suffix, *HUD)
                self.assertFalse(login_account(task, "first"))
                self.assertEqual(self.clicks(task), expected)
                task.send_key.assert_not_called()

    def test_dispatch_title_and_fleeting_hud_are_not_proof_of_login(self):
        task = self.replay(*SELECT, (2, "selected"), "loading", "title", "world", "loading", "world")
        self.assertFalse(login_account(task, "first"))
        self.assertEqual(self.clicks(task)[-3:], ["login", "login", "journey"])

    def test_credential_change_after_dispatch_invalidates_a_later_world(self):
        for frame in ("two_rows", "wrong", "duplicate", "ambiguous", "resume"):
            with self.subTest(frame=frame):
                task = self.replay(*SELECT, frame, *HUD)
                self.assertFalse(login_account(task, "first"))
                self.assertEqual(self.clicks(task), ["switch", "row", "login"])

    def test_delayed_input_refreshes_selection_and_ignores_unrelated_frames(self):
        task = self.replay(
            "switch",
            (0.1, "switch"),
            "unknown",
            "list",
            (0.1, "list"),
            "list_moved",
            "selected",
            (0.1, "selected"),
            "loading",
            "world",
            "monthly",
            "loading",
            "claim",
            *HUD,
        )
        self.assertTrue(login_account(task, "first"))
        self.assertEqual(self.clicks(task), ["switch", "row", "new_row", "login", "dismiss", "dismiss"])
        task.send_key.assert_not_called()

    def test_unknown_prompt_missing_icon_and_wrong_confirmation_never_send_input(self):
        task = self.replay(None, "loading", "unknown", "old_menu", "no_sdk", "popup_over_world", "claim", *PROMPTS)
        self.assertFalse(login_account(task, "first"))
        task.click_at_box.assert_not_called()
        task.send_key.assert_not_called()
        for first, unwanted, control in (("menu", "sign_out", "power"), ("title", "return", "sdk")):
            task = self.replay(first, unwanted, "exit", "purchase", "wrong_dialog", "unknown")
            self.assertFalse(login_account(task, "first"))
            self.assertEqual(self.clicks(task), [control])

    def test_world_hud_cannot_open_a_menu_during_combat(self):
        task = self.replay(*HUD)
        with patch("src.account.login.battle_visible", return_value=True):
            self.assertFalse(login_account(task, "first"))
        task.send_key.assert_not_called()

    def test_pause_after_picking_forces_new_list_check(self):
        task = self.replay("switch", "list", "resume", "selected", "list_moved", "selected", *HUD)
        self.assertTrue(login_account(task, "first"))
        self.assertEqual(self.clicks(task), ["switch", "row", "switch", "new_row", "login"])

    def test_verify_before_every_input_and_propagate_guard_rejection(self):
        task = self.replay("world", "menu", "return", "title", "sign_out", *SELECT, *HUD)
        stopped = RuntimeError("protected")
        task._verify_login_target = Mock(side_effect=[None] * 7 + [stopped])
        with self.assertRaises(RuntimeError) as failure:
            login_account(task, "first")
        self.assertIs(failure.exception, stopped)
        self.assertEqual(task._verify_login_target.call_count, 8)
        task.send_key.assert_called_once_with("esc")
        self.assertEqual(self.clicks(task), ["power", "confirm", "sdk", "confirm", "switch", "row"])

    def test_pause_during_verification_discards_the_recognized_box(self):
        task = self.replay(*SELECT, "resume", "selected", "list_moved", "selected", *HUD)

        def check():
            if task._verify_login_target.call_count == 3:
                task._active_time_paused_total += 5

        task._verify_login_target = Mock(side_effect=check)
        self.assertTrue(login_account(task, "first"))
        self.assertEqual(self.clicks(task), ["switch", "row", "switch", "new_row", "login"])

    def test_cancel_focus_loss_and_device_replacement_do_not_retry(self):
        for error in (TaskDisabledException(), InputFocusError("lost")):
            with self.subTest(error=error):
                task = self.replay("world", "menu", "return", "title")
                task.click_at_box.side_effect = error
                with self.assertRaises(type(error)):
                    login_account(task, "first")
                self.assertEqual(self.clicks(task), ["power"])
        task = self.replay(*SELECT, *HUD)
        task.executor.check_enabled.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            login_account(task, "first")
        task.click_at_box.assert_not_called()
        task = self.replay(*SELECT, *HUD)
        task.executor.exit_event.is_set.return_value = True
        with self.assertRaises(TaskDisabledException):
            login_account(task, "first")
        task.active_and_send_mouse_delta.assert_not_called()
        for target, field in (
            ("executor", "interaction"),
            ("executor", "device_manager"),
            ("executor", "method"),
            ("hwnd", "hwnd"),
        ):
            task = self.replay(*SELECT, *HUD)
            task.active_and_send_mouse_delta.side_effect = lambda *_args, **_kwargs: (
                setattr(getattr(task, target), field, object()) or True
            )
            self.assertFalse(login_account(task, "first"))
            task.click_at_box.assert_not_called()

    def test_cloud_keeps_the_existing_input_backend(self):
        task = self.replay(*SELECT, *HUD)
        task.executor.interaction = Mock(spec=CloudInteraction)
        self.assertTrue(login_account(task, "first"))
        task.active_and_send_mouse_delta.assert_not_called()
        task.click_at_box.assert_not_called()
        self.assertEqual(task.click.call_args_list, [call("switch"), call("row"), call("login")])

    def test_no_input_for_empty_target(self):
        task = self.replay("world")
        self.assertFalse(login_account(task, " "))
        task.loop.assert_not_called()


class TestLoginScreens(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 supports split templates without COCO.
        cls.features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])

    def frame_task(self, name):
        frame = cv2.imread(str(TEMPLATES / f"{name}.png"))
        assert frame is not None
        task = object.__new__(BaseGameTask)
        executor = MagicMock(frame=frame, feature_set=self.features)
        executor.method.height, executor.method.width = frame.shape[:2]
        executor.device_manager.supported_ratio = 16 / 9
        executor.exit_event.is_set.return_value = False
        task._executor = executor
        return frame, task

    def test_toolbar_inputs_are_localized_on_real_menu_and_title_frames(self):
        for name, menu, x, y in (
            ("screenshot_20261127_221520", True, 572, 115),
            ("screenshot_20261201_194738", False, 1843, 794),
            ("login_start_journey", False, 1843, 796),
        ):
            frame, task = self.frame_task(name)
            with self.subTest(name=name):
                self.assertEqual(
                    _next_input(task, frame, _Stage.START, None),
                    (_Stage.RETURN_TO_LOGIN if menu else _Stage.SIGN_OUT, toolbar_button(frame, menu=menu)),
                )
                if not menu:
                    stage, button = _next_input(task, frame, _Stage.SUBMIT, None)
                    self.assertEqual((stage, button.name), (_Stage.ENTER, FeatureList.login_start_journey))
            for width, height in ((1280, 720), (1920, 1080), (3840, 2160)):
                with self.subTest(name=name, resolution=width):
                    image = cv2.resize(frame, (width, height))
                    box = toolbar_button(image, menu=menu)
                    assert box is not None
                    self.assertAlmostEqual((box.x + box.width / 2) * 1920 / width, x, delta=2)
                    self.assertAlmostEqual((box.y + box.height / 2) * 1080 / height, y, delta=2)
                    self.assertIsNone(toolbar_button(image, menu=not menu))

    def test_records_panel_over_notice_and_unknown_popups(self):
        frame, task = self.frame_task("screenshot_20260916_022346")
        self.assertTrue(records_panel_visible(frame))
        stage, button = _next_input(task, frame, _Stage.START, None)
        self.assertEqual((stage, button.name), (_Stage.OPEN_LIST, FeatureList.account_switch))
        for name in ("screenshot_20260920_121705", "screenshot_20260925_124000", "screenshot_20260925_131313"):
            frame, task = self.frame_task(name)
            self.assertIsNone(toolbar_button(frame, menu=True))
            self.assertFalse(records_panel_visible(frame))
            self.assertIsNone(_next_input(task, frame, _Stage.START, None))
        frame, task = self.frame_task("login_duplicate")
        self.assertFalse(_next_input(task, frame, _Stage.SUBMIT, None))
