import unittest
from unittest.mock import Mock, call

from ok import TaskDisabledException, WaitFailedException

from src.core.base_game_task import BaseGameTask
from src.data.page import PageNotFoundError, page_claim_popup, page_login, page_main, page_small_month_card


class TestMainRecovery(unittest.TestCase):
    def advance_time(self, timeout):
        self.now += timeout

    def navigation_task(self):
        task = object.__new__(BaseGameTask)
        task._logged_in = False
        task.check_resolution = Mock()
        task.info_set = Mock()
        task.tr = lambda message: message
        self.now = 0.0
        task.active_time = lambda: self.now
        task.sleep = self.advance_time
        task.next_frame = object
        task.is_loading_screen = lambda frame=None: self.now < 40
        task.ui_page_appear = lambda page: page is page_main
        return task

    def test_login_can_load_for_more_than_thirty_seconds(self):
        task = self.navigation_task()
        task.ensure_main()
        self.assertTrue(task._logged_in)
        self.assertGreaterEqual(self.now, 40)

    def test_shorter_caller_timeout_still_applies_during_loading(self):
        task = self.navigation_task()
        with self.assertRaises(WaitFailedException):
            task.ensure_main(time_out=5)
        self.assertLess(self.now, 5.2)
        self.assertFalse(task._logged_in)

    def replay_login(self, timeline):
        task = self.navigation_task()
        frames = iter(timeline)
        visible = None

        def next_frame():
            nonlocal visible
            self.now, visible = next(frames)
            return object()

        task.next_frame = next_frame
        task.is_loading_screen = lambda frame: visible == "loading"
        task.ui_page_appear = lambda page: page is visible
        task.box_of_screen = lambda *bounds: bounds
        clicked = []
        task.click = Mock(side_effect=lambda box: clicked.append(visible))
        task.back = Mock()
        task.ensure_main()
        task.back.assert_not_called()
        self.assertTrue(task._logged_in)
        return clicked

    def test_login_waits_through_both_brief_main_screens(self):
        clicked = self.replay_login(
            [
                (0, page_login),
                (2, "loading"),
                (54, page_main),
                (54.8, page_main),
                (55, page_small_month_card),
                (57, page_small_month_card),
                (59, None),
                (61, page_main),
                (63, page_main),
                (64, page_claim_popup),
                (66, page_main),
                (66.8, page_main),
                (67.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_login, page_small_month_card, page_claim_popup])
        self.assertEqual(self.now, 67.6)

    def test_card_may_have_disappeared_before_detection(self):
        clicked = self.replay_login(
            [
                (0, page_main),
                (0.5, None),
                (1, page_claim_popup),
                (3, page_main),
                (3.8, page_main),
                (4.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_claim_popup])
        self.assertEqual(self.now, 4.6)

    def test_login_without_card_needs_no_reward_click(self):
        clicked = self.replay_login(
            [
                (0, page_login),
                (2, "loading"),
                (20, page_main),
                (20.8, page_main),
                (21.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_login])

    def test_capture_gap_can_skip_the_entire_animation(self):
        clicked = self.replay_login(
            [
                (0, page_main),
                (0.6, page_main),
                (8, page_main),
                (8.4, page_claim_popup),
                (10, page_main),
                (10.8, page_main),
                (11.6, page_main),
            ]
        )
        self.assertEqual(clicked, [page_claim_popup])

    def test_missing_reward_obeys_timeout_without_repeated_clicks(self):
        task = self.navigation_task()
        task.is_loading_screen = lambda frame: False
        task.ui_page_appear = lambda page: page is page_small_month_card
        task.box_of_screen = Mock()
        task.click = Mock()
        task.back = Mock()
        with self.assertRaises(WaitFailedException):
            task.ensure_main(time_out=6)
        task.click.assert_called_once()
        task.back.assert_not_called()
        self.assertFalse(task._logged_in)

    def test_popup_retry_uses_remaining_active_time(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(side_effect=[PageNotFoundError(), True])
        task.handle_login = Mock(return_value=True)
        task.ensure_main(time_out=600)
        self.assertEqual(
            task.ui_ensure.call_args_list,
            [
                call(page_main, time_out=600),
                call(page_main, time_out=600 - task.once_sleep_time),
            ],
        )

    def test_cancelled_navigation_does_not_mark_logged_in(self):
        task = self.navigation_task()
        task.ui_ensure = Mock(return_value=False)
        with self.assertRaises(TaskDisabledException):
            task.ensure_main()
        self.assertFalse(task._logged_in)

    def test_stops_after_first_handled_popup(self):
        task = object.__new__(BaseGameTask)
        task.ui_ensure = Mock(side_effect=PageNotFoundError())
        task.handle_login = Mock(return_value=False)
        task.handle_confirm = Mock(return_value=True)
        task.handle_claim_popup = Mock()
        task.sleep = Mock()
        task.back = Mock()
        self.assertFalse(task._ensure_main(True))
        task.handle_claim_popup.assert_not_called()
        task.back.assert_not_called()

    def test_unknown_page_uses_back_when_nothing_handled(self):
        task = object.__new__(BaseGameTask)
        task.ui_ensure = Mock(side_effect=PageNotFoundError())
        task.handle_login = Mock(return_value=False)
        task.handle_confirm = Mock(return_value=False)
        task.handle_claim_popup = Mock(return_value=False)
        task.sleep = Mock()
        task.back = Mock()
        self.assertFalse(task._ensure_main(True))
        task.back.assert_called_once_with()
