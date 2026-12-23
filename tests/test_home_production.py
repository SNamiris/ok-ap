"""Production button feedback, terminal reservations and recipe scrolling."""

import unittest
from unittest.mock import Mock, call

import numpy as np

from src.data.home_buildings import HomeBuilding
from src.home.production import MAX_RECIPE_SCROLLS, ProductionPanel
from src.home.reading import HomeReadError
from src.interaction.cloud_game import CloudInteraction, cloud_scroll_budget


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
