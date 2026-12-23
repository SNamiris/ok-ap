"""Production button feedback, terminal reservations and recipe scrolling."""

import unittest
from dataclasses import replace
from unittest.mock import Mock, call, patch

import numpy as np
from ok import TaskDisabledException

from src.data.home_buildings import HomeBuilding
from src.home.production import MAX_RECIPE_SCROLLS, QUANTITY_ROW_Y, ProductionPanel
from src.home.reading import HomeReadError
from src.home.terminal import Rule
from src.home.workshop import Workshop
from src.interaction.cloud_game import CloudInteraction, cloud_scroll_budget
from tests.test_terminal_dispatch import BOARD, WOOD, TerminalQueueFixture


class CloudQuantityTests(unittest.TestCase):
    def setUp(self):
        self.task = Mock()
        self.task.executor.interaction = Mock(spec=CloudInteraction)
        self.now = 0.0
        self.task.active_time = lambda: self.now
        self.task.sleep.side_effect = lambda dt: setattr(self, "now", self.now + dt)
        self.panel = ProductionPanel(Mock(task=self.task), HomeBuilding.WORKSHOP)
        self.panel.has_red_ingredient_count = Mock(return_value=False)
        self.panel._quantity = Mock(side_effect=lambda frame: frame)

    def preview(self, frames, limit):
        def replay():
            for frame in frames:
                self.now += 0.5
                yield frame

        self.task.loop.return_value = replay()
        return self.panel._quantity_preview(lambda frame: frame != "unknown", limit)

    def tearDown(self):
        self.task.send_key.assert_not_called()
        for event in self.task.click.call_args_list:
            self.assertIn(event.args[0], (0.657, 0.678, 0.835, 0.858))
            self.assertEqual(event.args[1], QUANTITY_ROW_Y)

    def test_already_set_and_insufficient_materials_need_no_input(self):
        self.assertEqual(self.preview([10, 10], 10), (10, 10))
        self.panel.has_red_ingredient_count = Mock(return_value=True)
        self.assertEqual(self.preview([1, 1], 10), (1, 0))
        self.task.click.assert_not_called()

    def test_max_retries_lost_clicks_and_waits_for_a_stable_cap(self):
        self.assertEqual(self.preview([1] * 6 + [45] + [100] * 8, 409), (100, 100))
        self.assertEqual([event.args[0] for event in self.task.click.call_args_list], [0.858] * 3)

    def test_preexisting_cap_needs_visible_change(self):
        self.assertEqual(self.preview([15] * 4 + [1] * 5 + [15] * 4, 20), (15, 15))
        self.assertEqual([event.args[0] for event in self.task.click.call_args_list], [0.858, 0.657, 0.858])

    def test_adjusts_maximum_overshoot_and_long_press_from_current_number(self):
        self.assertEqual(self.preview([1, 1, 500, 500, 1, 1, 332, 332, 331, 331], 331), (331, 331))
        clicks = self.task.click.call_args_list
        self.assertEqual([event.args[0] for event in clicks], [0.858, 0.657, 0.835, 0.678])
        self.assertGreater(clicks[2].kwargs["down_time"], clicks[3].kwargs["down_time"])

    def test_small_steps_skip_unknown_frames_and_stop_on_target(self):
        self.assertEqual(self.preview([None, "unknown", 1, 1, 1, 2, 2, 3, 3], 3), (3, 3))
        self.assertEqual([event.args[0] for event in self.task.click.call_args_list], [0.835, 0.835])

    def test_stalled_small_batch_only_accepts_a_lower_amount_after_reset_and_max(self):
        self.assertEqual(self.preview([1, 1] + [2] * 4 + [1] * 5 + [2] * 4, 4), (2, 2))
        self.assertEqual([event.args[0] for event in self.task.click.call_args_list], [0.835, 0.835, 0.657, 0.858])

    def test_refused_max_and_lost_selection_cannot_establish_a_cap(self):
        self.task.click.return_value = False
        with self.assertRaises(HomeReadError):
            self.preview([1, 1, 50, 50], 100)
        self.task.click.return_value = True
        with self.assertRaises(HomeReadError):
            self.preview([1, 1, "unknown", 50, 50], 100)
        with self.assertRaises(HomeReadError):
            self.preview([1, 1, 500, 50, 50], 100)

    def test_stalled_or_eight_successful_steps_do_not_authorize_partial_batch(self):
        steps = [n for n in range(1, 10) for _ in range(2)]
        for frames in ([2] * 24, [1, 1, 500, 500, *steps], [1, 1, 500, 500, 500, 500]):
            with self.subTest(frames=frames), self.assertRaises(HomeReadError):
                self.preview(frames, 120)

    def test_lost_ingredient_grade_blocks_start_and_reservation(self):
        self.task.loop.return_value = [1, 1, None, 20, 20, 20]
        self.panel.on_recipe = Mock(return_value=True)
        reserve = Mock()
        with self.assertRaises(HomeReadError):
            self.panel.start_batch(Mock(batch_limit=500), 20, selection_ok=lambda f: f == 1, before_start=reserve)
        reserve.assert_not_called()
        self.task.click.assert_called_once()

    def test_frozen_or_replaced_stream_cannot_confirm_a_preview(self):
        def replay(second_track):
            for track, stamp, number in [(1, 0, 1), (1, 1, 1), (1, 2, 2)] + [(second_track, 2, 2)] * 20:
                self.task.executor.method.stream_frame_id = ((42, track), stamp)
                yield number

        for second_track in (1, 2):
            with self.subTest(second_track=second_track):
                self.task.click.reset_mock()
                self.task.loop.return_value = replay(second_track)
                self.panel.on_recipe = Mock(return_value=True)
                reserve = Mock()
                with self.assertRaises(HomeReadError):
                    self.panel.start_batch(Mock(batch_limit=500), 2, before_start=reserve)
                reserve.assert_not_called()
                self.task.click.assert_called_once()

    def test_cancellation_during_long_press_propagates(self):
        self.task.click.side_effect = [True, True, TaskDisabledException()]
        with self.assertRaises(TaskDisabledException):
            self.preview([1, 1, 500, 500, 1, 1], 120)


class DelayedCloudQuantityTests(unittest.TestCase):
    """Button clicks affect the game before the decoded video catches up."""

    def start(self, initial, target, lag, *, lost=0, maximum=500, long_press=None):
        task = Mock()
        task.executor.interaction = Mock(spec=CloudInteraction)
        panel = ProductionPanel(Mock(task=task), HomeBuilding.WORKSHOP)
        panel.on_recipe = panel.on_building = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel._quantity = Mock(side_effect=lambda frame: frame)
        panel.count_idle_slots = Mock(side_effect=lambda _: 4 - len(started))
        panel.slot_quantity = Mock(side_effect=lambda *_: started[0])
        now = 0.0
        actual = initial
        video = [(0.0, initial)]
        buttons, reserved, started = [], [], []

        def advance(dt):
            nonlocal now
            now += dt

        def frames(time_out, **kwargs):
            deadline = now + time_out
            for _ in range(int(time_out / 0.025)):
                advance(0.025)
                if now >= deadline:
                    return
                task.executor.method.stream_frame_id = ((42, 1), int(now * 1000))
                yield next(amount for at, amount in reversed(video) if at <= now)

        def click(x, y, *, down_time=0.02, after_sleep=0):
            nonlocal actual
            if (x, y) == (0.820, 0.839):
                started.append(actual)
                return
            buttons.append(x)
            advance(0.08)
            if len(buttons) > lost:
                delay = lag[len(buttons) - 1] if isinstance(lag, tuple) else lag
                if down_time > 0.5 and long_press is not None:
                    video.append((now + delay, target))  # Pass the target while the button is still held.
                    actual = long_press
                else:
                    actual = {0.657: 1, 0.678: actual - 1, 0.835: actual + 1, 0.858: maximum}[x]
                video.append((now + down_time + delay, actual))
            advance(down_time + after_sleep)

        task.active_time = lambda: now
        task.loop.side_effect = frames
        task.sleep.side_effect = advance
        task.click.side_effect = click
        with patch("src.home.production.read_batch_duration", return_value=60):
            panel.start_batch(
                Mock(batch_limit=500),
                target,
                before_start=lambda count, _: reserved.append((count, actual)),
            )
        self.assertEqual(reserved, [(target, target)])
        self.assertEqual(started, [target])
        self.elapsed = now
        return buttons

    def test_delayed_steps_reach_the_target_once_before_reservation(self):
        for lag in (0.40, 0.50, 0.55, 0.60, 0.70):
            for initial, button in ((1, 0.835), (3, 0.678)):
                with self.subTest(lag=lag, initial=initial):
                    self.assertEqual(self.start(initial, 2, lag), [button])

    def test_repeated_losses_retry_but_stop_on_success(self):
        self.assertEqual(self.start(1, 2, 0.6, lost=3), [0.835] * 4)

    def test_fast_single_steps_dont_wait_for_the_full_retry_window(self):
        self.assertEqual(self.start(1, 8, 0.05), [0.835] * 7)
        self.assertLess(self.elapsed, 5)

    def test_delayed_min_and_max_stop_on_the_confirmed_target(self):
        self.assertEqual(self.start(20, 1, 0.7), [0.657])
        self.assertEqual(self.start(1, 20, 0.7, maximum=20), [0.858])

    def test_lag_longer_than_the_retry_interval_corrects_the_overshoot_before_start(self):
        self.assertEqual(self.start(1, 2, 1.45), [0.835, 0.835, 0.678])
        self.assertEqual(self.start(3, 2, 1.45), [0.678, 0.678, 0.835])
        self.assertEqual(self.start(1, 2, (1.2, 1.8, 0.7)), [0.835, 0.835, 0.678])

    def test_held_plus_can_pass_the_target_before_release_is_visible(self):
        self.assertEqual(self.start(1, 20, 0.65, long_press=21), [0.858, 0.657, 0.835, 0.678])


class LocalQuantityTests(unittest.TestCase):
    def setUp(self):
        self.task = Mock()
        self.task.executor.interaction = object()
        self.task.active_time.side_effect = (i * 0.25 for i in range(40))
        self.panel = ProductionPanel(Mock(task=self.task), HomeBuilding.WORKSHOP)
        self.panel.has_red_ingredient_count = Mock(return_value=False)
        self.panel._quantity = Mock(side_effect=lambda frame: frame)

    def preview(self, frames):
        self.task.loop.return_value = frames
        return self.panel._quantity_preview(lambda frame: frame != "unknown", 23)

    def test_native_input_still_retries_a_lost_digit_before_accepting_the_request(self):
        self.assertEqual(self.preview([1, 2, 2, 2, 2, 2, 23, 23]), (23, 23))
        self.assertEqual(self.task.click.call_args_list, [call(0.765, QUANTITY_ROW_Y, after_sleep=0.15)] * 2)
        self.assertEqual(
            self.task.send_key.call_args_list,
            [call("2", after_sleep=0.05), call("3", after_sleep=0.05), call("enter", after_sleep=0.5)] * 2,
        )

    def test_delayed_feedback_after_two_dropped_clicks_needs_no_more_input(self):
        self.task.click.side_effect = [False, False, True]
        self.assertEqual(self.preview([1] * 10 + [None, "unknown", 23, 23]), (23, 23))
        self.assertEqual(self.task.click.call_count, 3)
        self.assertEqual(self.task.send_key.call_count, 3)

    def test_unavailable_source_or_completed_target_never_types(self):
        with self.assertRaises(HomeReadError):
            self.preview([None, "unknown", 23])
        self.assertEqual(self.preview([23, 23]), (23, 23))
        self.task.click.assert_not_called()
        self.task.send_key.assert_not_called()

    def test_interruption_while_focusing_stops_before_digits(self):
        self.task.click.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            self.preview([1, 1])
        self.task.send_key.assert_not_called()


class CloudTerminalTests(TerminalQueueFixture):
    def test_single_free_slot_obeys_minimum_then_reserves_only_the_verified_cap(self):
        self.live[WOOD] = 60
        self.worker.older = 3
        submit = self.worker.enqueue
        task = Mock()
        task.executor.interaction = Mock(spec=CloudInteraction)
        task.active_time = self.host.active_time
        task.sleep.side_effect = self.sleep
        task.verify_home_session.side_effect = self.host.verify_home_session
        panel = ProductionPanel(Mock(task=task), self.worker.building)
        panel.on_recipe = panel.on_building = Mock(return_value=True)
        panel.read_queue = Mock(return_value=(1, 1))
        panel.open_recipe = Mock(return_value=1)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel._quantity = Mock(side_effect=lambda frame: frame)
        panel.count_idle_slots = Mock(side_effect=lambda _: self.worker.free_slots())
        panel.slot_quantity = Mock(return_value=10)

        def enqueue(batch, before_start):
            self.worker.idle_slot = self.worker.older
            task.loop.side_effect = [[1, 1] + [10] * 12, [10, 10]]

            def click(x, y, **kwargs):
                if (x, y) == (0.820, 0.839):
                    submit(replace(batch, quantity=10), lambda *_: None)

            task.click.side_effect = click
            with patch("src.home.production.read_batch_duration", return_value=replace(batch, quantity=10).seconds):
                return Workshop(panel).enqueue(batch, before_start)

        self.worker.enqueue = enqueue
        for minimum in (15, 10):
            with self.home.edit() as state:
                state.set_rules([Rule(BOARD, 20, minimum)])
            self.finish(self.round)
            saved = self.home.read()
            self.assertIsNone(saved.starting)
            if minimum == 15:
                self.assertFalse(self.starts or saved.slots)
                self.assertEqual(self.live[WOOD], 60)
            else:
                self.assertEqual(self.starts, [(BOARD, 10)])
                self.assertEqual(saved.running, {BOARD: 10})
                self.assertEqual(self.live[WOOD], 30)
        task.send_key.assert_not_called()


class RecipeScrollTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.task = Mock()
        self.task.active_time = lambda: self.now
        self.task.sleep.side_effect = lambda dt: setattr(self, "now", self.now + dt)
        self.panel = ProductionPanel(Mock(task=self.task), HomeBuilding.COOKING_SHOP)
        self.panel.on_building = Mock(side_effect=lambda frame: frame is not self.unknown)
        self.unknown = object()
        self.page = np.full((64, 96, 3), 40, np.uint8)
        self.peak = self.page.copy()
        self.peak[12:34, 24:56] = 190
        self.last = self.page.copy()
        self.last[32:54, 24:56] = 210

    def views(self, frames, scroll):
        self.task.loop.return_value = frames
        return list(self.panel._scroll_views((0.2, 0.15, 0.7, 0.9), scroll, 5, ticks=-18))

    def test_elastic_return_confirms_boundary_after_stable_frames(self):
        scroll = Mock()
        views = self.views([self.page, self.peak, self.page, None, self.unknown] + [self.page] * 5, scroll)
        self.assertEqual(len(views), 1)
        self.assertIs(views[0], self.page)
        scroll.assert_called_once_with()
        self.task.loop.assert_called_once_with(15, raise_if_time_out=False)

    def test_lost_wheel_and_one_way_brightness_changes_need_three_retries(self):
        for end in (self.page, self.page + 12):
            scroll = Mock()
            views = self.views([self.page] + [end] * 27, scroll)
            self.assertEqual(len(views), 1)
            self.assertEqual(scroll.call_count, 3)

    def test_timeout_after_unknown_or_unsettled_frames_never_advances(self):
        scroll = Mock()
        with self.assertRaises(HomeReadError):
            self.views([self.page, self.peak, self.last, self.unknown, self.last, self.last], scroll)
        scroll.assert_called_once_with()

    def test_cloud_search_allows_delayed_motion_and_only_inspects_settled_cards(self):
        self.task.executor.interaction = Mock(spec=CloudInteraction)
        self.task.loop.side_effect = [
            [self.page, self.peak] + [self.page] * 5,
            [self.page] * 6 + [self.peak] + [self.last] * 5,
        ]
        self.panel.on_recipe = Mock(side_effect=lambda frame, _: frame is self.last)
        self.panel._select_visible_recipe = Mock(return_value=None)
        self.assertIs(self.panel._search_recipe_panel(self.page, Mock()), self.last)
        self.assertEqual(
            self.task.scroll_relative.call_args_list,
            [call(0.46, 0.49, ticks, after_sleep=0) for ticks in (90, -18)],
        )
        self.assertEqual(
            self.task.loop.call_args_list,
            [
                call(
                    5 + 2 * MAX_RECIPE_SCROLLS + cloud_scroll_budget(self.task, ticks, MAX_RECIPE_SCROLLS + 3),
                    raise_if_time_out=False,
                )
                for ticks in (90, -18)
            ],
        )
        self.assertEqual(self.panel._select_visible_recipe.call_count, 2)
