"""A full ordinary backpack scan visits each category once and shares one sparse snapshot."""

from unittest.mock import Mock, patch

import numpy as np

from src.home.inventory import HomeInventory
from src.home.terminal import Rule
from src.super_queue.model import Member, Plan
from src.tasks.onetime.home_inventory_task import HomeInventoryTask
from tests.test_home_fixtures import fixture_frame
from tests.test_terminal_dispatch import BOARD, WOOD, TerminalQueueFixture


class HomeInventoryTests(TerminalQueueFixture):
    def setUp(self):
        super().setUp()
        self.task = Mock()
        self.task.loop.return_value = range(12)
        self.ocr = self.task.executor.ocr_lib.return_value.text_recognizer
        self.bag = HomeInventory(self.task)
        self.open = self.enterContext(patch.object(self.bag, "_open"))
        self.close = self.enterContext(patch.object(self.bag, "_close_backpack"))
        self.frame = self.enterContext(patch.object(self.bag, "_tab_frame"))
        self.first = fixture_frame("inventory.jpg", 167, 160)
        self.last = fixture_frame("materials_end.jpg", 167, 160)
        self.food = fixture_frame("ingredients.jpg", 167, 160)
        self.empty = np.zeros_like(self.first)

    def pages(self, *materials, food=None):
        # Tabs 31, 32 and 34 have no stacks in this replay.
        self.frame.side_effect = [self.empty, self.empty, *materials, self.empty, self.empty if food is None else food]

    def test_full_scan_handles_dropped_scroll_and_stops_on_an_unchanged_last_page(self):
        # The clamped bottom page still shows the previous page's last row.
        tail = self.last.copy()
        tail[220:926, 252:1328] = self.last[218:219, 252:1328]
        tail[233:363, 252:1328] = self.first[764:894, 252:1328]
        tail[363:898, 252:1328] = self.last[231:766, 252:1328]
        for moved in (True, False):
            with self.subTest(reached_next_page=moved):
                self.open.reset_mock()
                self.close.reset_mock()
                self.task.reset_mock()
                self.frame.reset_mock()
                materials = [self.first, self.first, tail] if moved else [self.first] * 4
                self.pages(*materials, food=self.food)
                sizes = [45, 33, 21] if moved else [45, 21]
                self.ocr.side_effect = [[(str(size), 1)] * size for size in sizes]
                stock = self.bag.scan()
                self.assertEqual([len(c.args[0]) for c in self.ocr.call_args_list], sizes)
                self.assertEqual((len(stock), stock[400603], stock[306000]), (sum(sizes), 45, 21))
                self.assertEqual(stock[350000], 33 if moved else 0)
                self.assertNotIn(308000, stock)
                self.assertEqual([c.args[0] for c in self.frame.call_args_list if c.kwargs], [31, 32, 33, 34, 203])
                self.open.assert_called_once_with()
                self.close.assert_called_once_with()
                scrolls = self.task.scroll_relative.call_args_list
                self.assertEqual([c.args[2] for c in scrolls], [-19] * (2 if moved else 3))
                self.assertEqual([c.kwargs["after_sleep"] for c in scrolls], [0.19] + [0.35] * (1 if moved else 2))
                self.assertTrue(all((c.kwargs["step"], c.kwargs["step_sleep"]) == (4, 0.06) for c in scrolls))

    def test_passive_rule_check_scans_once_only_for_numeric_goals_and_never_authorizes_a_start(self):
        task = HomeInventoryTask(self.executor, self.app)
        task.ensure_main = Mock()
        task.config = dict(task.default_config)
        self.executor.onetime_tasks.append(task)
        check = Member("task", f"{HomeInventoryTask.__module__}.HomeInventoryTask", options={"仅检查补货规则": True})
        maximum, numeric = Rule(BOARD, None), Rule(BOARD, 10)
        with self.home.edit() as state:
            state.set_rules([maximum])
        self.finish(check, production=False)
        self.bag_scan.assert_not_called()
        with self.home.edit() as state:
            state.set_rules([maximum, numeric])
        self.live[WOOD] = 30
        self.finish(check, production=False)
        self.bag_scan.assert_called_once_with()
        self.claim.assert_not_called()
        self.panel_counts.assert_not_called()
        saved = self.home.read()
        self.assertEqual(saved.results[numeric.rule_id].quantity, 10)
        self.assertFalse(saved.updated or saved.candidates or saved.pending or self.starts)

    def test_incomplete_scan_keeps_previous_stock_until_one_complete_scan_resolves_all_rules(self):
        self.buildings("mill", "cooking_shop")
        # These mill and kitchen rules share the same materials tab and multiple grades.
        rules = [Rule(item, None) for item in (-800602, -801202, -800402, -800802, -18202002, -18203602)]
        with self.home.edit() as state:
            state.set_rules(rules)
        self.live[400705] = 1
        self.finish(self.round)
        previous = self.home.read().stock
        self.assertEqual(previous, {400705: 1})
        self.assertFalse(self.starts)

        self.pages(self.first, self.last)
        self.ocr.side_effect = [[("8", 1)] * 45, []]
        self.bag_scan.reset_mock()
        self.bag_scan.side_effect = self.bag.scan
        self.host.pending_plan = Plan((self.round,), repeat=False)
        self.assertEqual(self.host.run().status, "partial")
        self.close.assert_called_once_with()
        self.bag_scan.assert_called_once_with()
        current = self.home.read()
        self.assertTrue(current.stale)
        self.assertEqual(current.stock, previous)
        self.assertFalse(current.slots or self.starts)

        self.live.clear()
        self.live[400701] = 3
        self.bag_scan.side_effect = lambda: +self.live
        self.finish(self.round)
        self.assertEqual(self.bag_scan.call_count, 2)
        self.panel_counts.assert_not_called()
        self.assertEqual(self.starts, [(rules[0].item, 1)])
        current = self.home.read()
        self.assertEqual(current.stock, {400701: 3})
        self.assertEqual([current.results[r.rule_id].status for r in rules], ["queued"] + ["materials"] * 5)
