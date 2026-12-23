"""A full ordinary backpack scan visits each category once and shares one sparse snapshot."""

import unittest
from unittest.mock import Mock, patch

import numpy as np
from ok import TaskDisabledException

from src.data.home_forging import EQUIPMENT_TARGETS
from src.data.home_orders import PARTICLE_IDS
from src.home.inventory import HomeInventory
from src.home.reading import HomeReadError
from src.home.terminal import Rule
from src.image.home_inventory import TABS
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
        self.particles = self.enterContext(
            patch.object(self.bag, "_read_particles", return_value=dict.fromkeys(PARTICLE_IDS, 0))
        )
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
                self.particles.reset_mock()
                self.close.reset_mock()
                self.task.reset_mock()
                self.frame.reset_mock()
                materials = [self.first, self.first, tail] if moved else [self.first] * 4
                self.pages(*materials, food=self.food)
                sizes = [45, 33, 21] if moved else [45, 21]
                self.ocr.side_effect = [[(str(size), 1)] * size for size in sizes]
                stock = self.bag.scan()
                self.assertEqual([len(c.args[0]) for c in self.ocr.call_args_list], sizes)
                self.assertEqual((len(stock), stock[400603], stock[306000]), (sum(sizes) + 9, 45, 21))
                self.assertTrue(stock.keys() >= PARTICLE_IDS)
                self.assertEqual(stock[350000], 33 if moved else 0)
                self.assertNotIn(308000, stock)
                selected = [c.args[0] for c in self.frame.call_args_list if c.kwargs.get("select")]
                self.assertEqual(selected, [31, 32, 33, 34, 203])
                self.open.assert_called_once_with()
                self.particles.assert_called_once_with()
                self.close.assert_called_once_with()
                scrolls = self.task.scroll_relative.call_args_list
                self.assertEqual([c.args[2] for c in scrolls], [-19] * (2 if moved else 3))
                self.assertTrue(all(c.kwargs["after_sleep"] == 0 for c in scrolls))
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


class BackpackScrollTests(unittest.TestCase):
    def replay(self, frames):
        task = Mock()
        now = [0.0]
        task.active_time.side_effect = lambda: now[0]
        task.sleep.side_effect = lambda seconds: now.__setitem__(0, now[0] + seconds)
        stream = iter(frames)
        task.loop.side_effect = lambda timeout, *, yield_frame=True, **kw: stream if yield_frame else range(8)
        bag = HomeInventory(task)
        bag._open = Mock()
        bag._close_backpack = Mock()
        return bag

    def test_both_tab_types_stop_on_bounce_and_retry_unconfirmed_scrolls_without_recounting(self):
        for equipment, name, bottom in (
            (False, "inventory.jpg", 912),
            (True, "../home_forge/equip_slot1_p1.webp", 865),
        ):
            page = fixture_frame(name, 167, 160)
            peak = page.copy()
            peak[241:bottom, 265:1310] = np.roll(page[241:bottom, 265:1310], -30, axis=0)
            for bounced in (True, False):
                with self.subTest(equipment=equipment, bounced=bounced):
                    frames = [page] * 5  # Initial tab selection has no pending wheel input.
                    frames.extend([peak, None, *[page] * 5] if bounced else [page] * 27)
                    bag = self.replay(frames)
                    if equipment:
                        self.assertEqual(bag.count_equipment(EQUIPMENT_TARGETS["equip_50021"]), 24)
                    else:
                        with (
                            patch("src.home.inventory.TABS", {33: TABS[33]}),
                            patch("src.home.inventory.BACKPACK_ITEMS", (300000, 350000)),
                            patch.object(bag, "_read_particles", return_value={}),
                            patch("src.home.inventory.recognize", return_value=["10"]) as recognize,
                        ):
                            self.assertEqual(bag.scan(), {300000: 10})
                            recognize.assert_called_once()
                    self.assertEqual(bag.task.scroll_relative.call_count, 1 if bounced else 3)
                    bag._close_backpack.assert_called_once()

    def test_cancelled_scan_does_not_issue_another_wheel_input(self):
        page = fixture_frame("inventory.jpg", 167, 160)
        bag = self.replay([page] * 9)
        bag.task.executor.check_enabled.side_effect = [None, TaskDisabledException]
        with self.assertRaises(TaskDisabledException), patch("src.home.inventory.recognize", return_value=["10"]):
            bag._read_tab(33, page, {300000, 350000}, {})
        bag.task.scroll_relative.assert_called_once()

    def test_late_scroll_is_not_reissued_and_loss_of_source_does_not_trigger_tab_switches(self):
        page = fixture_frame("inventory.jpg", 167, 160)
        destination = fixture_frame("materials_end.jpg", 167, 160)
        other = fixture_frame("ingredients.jpg", 167, 160)
        bag = self.replay([*[page] * 6, *[destination] * 5])
        landed, bounced = bag._scroll_page(19, 33, page)
        self.assertFalse(bounced)
        self.assertTrue(np.array_equal(landed, destination))
        bag.task.scroll_relative.assert_called_once()

        bag = self.replay([page, None, *[other] * 10, None])
        with self.assertRaises(HomeReadError):
            bag._scroll_page(19, 33, page)
        bag.task.scroll_relative.assert_called_once()
        bag.task.click.assert_not_called()
