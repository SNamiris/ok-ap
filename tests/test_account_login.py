import unittest
from unittest.mock import Mock, call

from src.account.login import login_account
from src.data.feature_list import FeatureList


class TestAccountLogin(unittest.TestCase):
    def replay(self, *frames):
        task = Mock()
        task.loop.return_value = frames
        task.active_time.side_effect = range(0, 500, 2)
        task.is_loading_screen.side_effect = lambda f: f == "loading"
        task._map_hud.return_value = False
        task._has_login_out_button.side_effect = lambda f: f == "accepted"

        def detect(feature, *, frame, **kwargs):
            if frame == "logout" and feature == FeatureList.login_out:
                return "logout"
            if frame == "confirm" and feature == FeatureList.confirm_button_2:
                return "confirm"
            if frame in ("switch", "selected", "ambiguous"):
                return "login" if feature == FeatureList.login_in else "switch"
            return None

        task.find_one.side_effect = detect
        task.box_of_screen.side_effect = lambda x, *_: x

        def read(match, box, frame):
            if box == 0.3702:
                return ["row"] if frame == "list" else []
            return {"selected": ["target"], "ambiguous": ["target", "other"]}.get(frame, [])

        task.ocr.side_effect = read
        return task

    def test_every_input_can_be_swallowed(self):
        steps = ["logout", "confirm", "switch", "list", "selected"]
        task = self.replay(*(f for step in steps for f in (step, None, step)), "loading", "accepted")
        self.assertTrue(login_account(task, "13800001111"))
        self.assertEqual(
            task.click_at_box.call_args_list,
            [call(name) for name in ("logout", "confirm", "switch", "row", "login") for _ in range(2)],
        )
        patterns = [c.kwargs["match"] for c in task.ocr.call_args_list]
        self.assertTrue(all(p is patterns[0] for p in patterns))
        self.assertRegex("138＊＊＊＊1111", patterns[0])
        self.assertNotRegex("138****2222", patterns[0])

    def test_no_click_when_logout_cannot_get_focus(self):
        task = self.replay("logout")
        task.active_and_send_mouse_delta.return_value = False
        self.assertFalse(login_account(task, "first"))
        task.click_at_box.assert_not_called()
        task.ocr.assert_not_called()

    def test_ambiguous_selection_stops_before_login(self):
        task = self.replay("switch", "list", "ambiguous")
        self.assertFalse(login_account(task, "first"))
        self.assertEqual(task.click_at_box.call_args_list, [call("switch"), call("row")])

    def test_dispatch_is_not_proof_of_login(self):
        task = self.replay("switch", "list", "selected", "selected", "loading")
        self.assertFalse(login_account(task, "first"))
        self.assertEqual(task.click_at_box.call_args_list[-2:], [call("login"), call("login")])
