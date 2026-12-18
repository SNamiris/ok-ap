"""Targeted backpack reads only authorize verified counts, including zero."""

import unittest
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from src.data.home_orders import BACKPACK_ITEMS
from src.home.inventory import HomeInventory
from src.home.reading import HomeReadError
from tests.test_home_fixtures import fixture_frame, screen_executor


class TargetedInventoryTests(unittest.TestCase):
    def setUp(self):
        self.task = Mock()
        self.task.loop.return_value = range(12)
        self.bag = HomeInventory(self.task)
        self.open = self.enterContext(patch.object(self.bag, "_open"))
        self.close = self.enterContext(patch.object(self.bag, "_close_backpack"))
        self.frame = self.enterContext(patch.object(self.bag, "_tab_frame"))
        self.first = fixture_frame("inventory.jpg", 167, 160)
        self.last = fixture_frame("materials_end.jpg", 167, 160)
        self.food = fixture_frame("ingredients.jpg", 167, 160)

    def test_invalid_or_unbounded_queries_never_open_the_backpack(self):
        for items in ([], [-1], [300000, 0], list(BACKPACK_ITEMS), [True]):
            with self.subTest(count=len(items)), self.assertRaises(HomeReadError):
                self.bag.read_counts(items)
        self.open.assert_not_called()
        self.close.assert_not_called()

    def test_only_requested_categories_and_unique_stacks_use_ocr(self):
        self.frame.side_effect = [self.first, self.food]
        with patch("src.home.inventory.recognize", side_effect=[["18", "7"], ["5"]]) as ocr:
            counts = self.bag.read_counts(iter([306000, 300000, 300001, 300000]))
        self.assertEqual(dict(counts), {300001: 18, 300000: 7, 306000: 5})
        self.assertEqual([len(c.args[1]) for c in ocr.call_args_list], [2, 1])
        self.assertEqual(self.frame.call_args_list, [call(33, select=True), call(203, select=True)])
        self.task.scroll_relative.assert_not_called()
        self.open.assert_called_once()
        self.close.assert_called_once()

    def test_real_digit_recognition_stops_on_first_page_without_looking_up_other_stacks(self):
        self.task.executor = screen_executor()
        self.frame.return_value = self.first
        with patch.object(self.bag, "_inspect", side_effect=AssertionError("unexpected detail read")):
            counts = self.bag.read_counts([300000, 300001, 303004])
        self.assertEqual(dict(counts), {300000: 121969, 300001: 20489, 303004: 10392})
        self.task.scroll_relative.assert_not_called()

    def test_switch_and_close_retry_from_recognized_pages_only(self):
        menu = object()
        self.task._ui_page_appear_in_frame.side_effect = lambda page, frame: frame is menu
        self.task.loop.side_effect = [
            [menu, None, self.first],
            [self.first, self.first, self.first, None, self.food, self.food],
            [None],
            [self.food, None, self.food, menu],
        ]
        self.task.active_time.side_effect = [0, 0, 0.3, 0.5, 1.1, 1.4, 1.6]
        with patch("src.home.inventory.recognize", return_value=["42"]):
            self.assertEqual(dict(HomeInventory(self.task).read_counts([306000])), {306000: 42})
        self.assertEqual(
            self.task.click.call_args_list,
            [call(0.598, 0.902, after_sleep=0.25)] + [call(187 / 1920, 363 / 1080, after_sleep=0.23)] * 2,
        )
        self.assertEqual(self.task.send_key.call_args_list, [call("esc", after_sleep=0.4)] * 2)

    def test_unreadable_count_uses_verified_selection_for_exact_amount(self):
        self.frame.return_value = self.food
        self.task.loop.side_effect = [[None], [None, self.food]]
        with patch("src.home.inventory.recognize", side_effect=[[""], ["1443"]]):
            self.assertEqual(dict(self.bag.read_counts([9002901])), {9002901: 1443})
        self.task.click.assert_not_called()

    def test_single_complete_category_emits_explicit_zero_for_missing_item(self):
        self.frame.return_value = self.food
        with patch("src.home.inventory.recognize", return_value=["8"]):
            counts = self.bag.read_counts([306000, 307003])
        self.assertEqual(dict(counts), {306000: 8, 307003: 0})
        self.task.scroll_relative.assert_not_called()

    def test_dropped_scroll_then_overlapping_final_page_confirms_absence(self):
        # Simulate the last visible row being retained across a clamped scroll.
        tail = self.last.copy()
        tail[220:926, 252:1328] = self.last[218:219, 252:1328]
        tail[233:363, 252:1328] = self.first[764:894, 252:1328]
        tail[363:898, 252:1328] = self.last[231:766, 252:1328]
        self.frame.side_effect = [self.first, self.first, tail]
        with patch("src.home.inventory.recognize", side_effect=[["6"], ["9"]]) as ocr:
            counts = self.bag.read_counts([400603, 350000, 308000])
        self.assertEqual(dict(counts), {400603: 6, 350000: 9, 308000: 0})
        self.assertEqual([len(c.args[1]) for c in ocr.call_args_list], [1, 1])
        self.assertEqual([c.args[2] for c in self.task.scroll_relative.call_args_list], [-15, -15])
        self.close.assert_called_once()

    def test_stalled_scroll_never_confirms_absence_or_falls_back_to_a_full_scan(self):
        self.frame.return_value = self.first
        with patch.object(self.bag, "scan", side_effect=AssertionError("full scan")), self.assertRaises(HomeReadError):
            self.bag.read_counts([350000])
        self.assertEqual(self.task.scroll_relative.call_count, 3)
        self.close.assert_called_once()

    def test_missing_top_gap_unknown_cell_or_wrong_tab_cannot_certify_absence(self):
        unreadable = self.food.copy()
        unreadable[245:320, 300:345] = 245
        hidden_first_column = self.food.copy()
        hidden_first_column[494:637, 250:375] = 0
        empty = self.food.copy()
        empty[228:926, 250:1327] = 0
        for item, frames in (
            (308000, [self.last]),
            (308000, [self.first, self.last]),
            (307003, [unreadable]),
            (602003, [hidden_first_column]),
            (307003, [empty]),
            (350000, [self.first, self.food]),
        ):
            with self.subTest(item=item, pages=len(frames)):
                self.frame.side_effect = frames
                with self.assertRaises(HomeReadError):
                    self.bag.read_counts([item])
        self.assertEqual(self.close.call_count, 6)

    def test_missing_overlap_does_not_discard_positive_quantity(self):
        self.frame.side_effect = [self.first, self.last]
        with patch("src.home.inventory.recognize", side_effect=[[], ["13"]]):
            self.assertEqual(dict(self.bag.read_counts([350000])), {350000: 13})

    def test_target_disappearing_during_detail_read_cannot_report_zero(self):
        self.frame.return_value = self.food
        self.task.loop.side_effect = [[None], [None, self.first, self.first]]
        with patch("src.home.inventory.recognize", return_value=[""]), self.assertRaises(HomeReadError):
            self.bag.read_counts([306000])
        self.task.click.assert_not_called()
        self.close.assert_called_once()

    def test_failed_batch_does_not_return_the_first_tab_as_a_partial_result(self):
        self.frame.side_effect = [self.first, self.food]
        with patch("src.home.inventory.recognize", side_effect=[["8"], []]), self.assertRaises(HomeReadError):
            self.bag.read_counts([300000, 306000])
        self.close.assert_called_once()

    def test_stop_after_recognition_emits_no_scroll_or_close_input(self):
        self.frame.return_value = self.first
        self.task.executor.check_enabled.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            self.bag.read_counts([308000])
        self.task.scroll_relative.assert_not_called()
        self.close.assert_not_called()
