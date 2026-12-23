"""Check real forging and attempt accounting against a simulated four-slot forge."""

from unittest import TestCase
from unittest.mock import Mock, call, patch

import numpy as np
from ok import WaitFailedException

from src.home.forge import (
    FORGE_SCROLL_POS,
    FORGE_SCROLL_ROW_TICKS,
    FORGE_SCROLL_TOP_TICKS,
    FORGE_START_POS,
    MAX_FORGE_SCROLLS,
    ForgePanel,
    ForgeRunner,
)
from src.home.orders.board import BoardScan
from src.home.planner import Order
from src.interaction.cloud_game import CloudInteraction, cloud_scroll_budget
from src.tasks.queue_members import ReviewRequired
from tests.test_terminal_dispatch import SALT, STONE, TerminalQueueFixture, order

EQUIPMENT = 50016
COST = {353007: 3, 313001: 5, 353016: 10}


class ForgeScrollTests(TestCase):
    def test_cloud_forge_waits_for_top_bounce_and_settled_row(self):
        task = Mock()
        task.executor.interaction = Mock(spec=CloudInteraction)
        task.active_time.side_effect = (i * 0.1 for i in range(30))
        page = np.full((64, 96, 3), 40, np.uint8)
        peak = page.copy()
        peak[12:34, 24:40] = 190
        last = page.copy()
        last[32:54, 24:40] = 210
        task.loop.side_effect = [[page, peak, page, page, page], [page, None, peak, last, last, last]]
        panel = ForgePanel(Mock(task=task))
        panel.on_building = Mock(return_value=True)
        panel.on_set = Mock(side_effect=lambda frame, _: frame is last)
        panel._select_visible_set = Mock(return_value=None)
        self.assertIs(panel._ensure_set_selected(page, Mock()), last)
        self.assertEqual(panel._select_visible_set.call_count, 2)
        directions = ((FORGE_SCROLL_TOP_TICKS, 4), (FORGE_SCROLL_ROW_TICKS, MAX_FORGE_SCROLLS))
        self.assertEqual(
            task.scroll_relative.call_args_list,
            [call(*FORGE_SCROLL_POS, ticks, after_sleep=0) for ticks, _ in directions],
        )
        self.assertEqual(
            task.loop.call_args_list,
            [
                call(5 + 2 * limit + cloud_scroll_budget(task, ticks, limit + 3), raise_if_time_out=False)
                for ticks, limit in directions
            ],
        )


class ForgeTests(TerminalQueueFixture):
    def setUp(self):
        super().setUp()
        self.batches = []
        self.due = 0
        self.idle = 4
        self.frame = object()
        self.host.click = Mock(side_effect=self.submit)
        self.host.next_frame = Mock(return_value=None)
        self.enterContext(patch.object(ForgeRunner, "_open_queue", side_effect=self.open_forge))
        self.enterContext(patch.object(ForgePanel, "open_recipe", return_value=self.frame))
        self.enterContext(patch.object(ForgePanel, "on_building", side_effect=lambda frame: frame is not None))
        self.enterContext(patch.object(ForgePanel, "count_idle_slots", side_effect=lambda _: self.idle))
        self.enterContext(patch.object(ForgePanel, "count_claim_baskets", return_value=0))
        self.enterContext(patch.object(ForgePanel, "_quantity_preview", side_effect=self.preview))
        self.enterContext(patch("src.home.forge.selected_forge_option", return_value=0))
        self.enterContext(patch("src.home.forge.forge_quantity_controls_visible", return_value=True))
        self.enterContext(patch("src.home.forge.forge_targeting_unset", return_value=True))
        self.enterContext(patch("src.home.forge.has_forge_red_ingredient_count", return_value=False))
        self.enterContext(patch("src.home.forge.read_batch_duration", side_effect=lambda *a, **k: 60 * self.quantity))

    def open_forge(self, panel):
        self.assertGreaterEqual(self.now, self.due)
        self.idle = 4
        return self.frame, self.idle, 0

    def preview(self, recipe, *, limit, free_slots):
        self.quantity = min(limit, free_slots)
        return self.frame, self.quantity

    def submit(self, x, y, **kwargs):
        self.assertEqual((x, y), FORGE_START_POS)
        (request,) = self.home.read().equip_requests
        self.assertEqual(request.pending_count, self.quantity)
        self.assertTrue(request.pending_id)
        for item, cost in COST.items():
            self.live[item] -= self.quantity * cost
            self.assertGreaterEqual(self.live[item], 0)
        self.idle -= self.quantity
        self.due = self.now + 60 * self.quantity
        self.batches.append(self.quantity)

    def register(self, attempts):
        with self.home.edit() as state:
            state.request_equipment(EQUIPMENT, attempts)
        self.live.update({key: attempts * cost for key, cost in COST.items()})

    def test_loop_stops_at_the_confirmed_attempt_limit_without_checking_drops(self):
        def wait(seconds):
            self.now = max(self.now + seconds, self.production.waiting_until)

        self.host.sleep.side_effect = wait
        self.production.active_time = self.host.active_time
        for requested, batches in ((6, [4, 2]), (60, [4] * 15)):
            with self.subTest(requested=requested):
                self.batches.clear()
                self.register(requested)
                self.production.requested_store = self.home
                with patch.object(self.executor, "current_task", self.production):
                    self.assertEqual(self.production.run().status, "completed")
                (entry,) = self.home.read().equip_requests
                self.assertEqual((entry.started, entry.remaining, entry.in_flight), (requested, 0, batches[-1]))
                self.assertEqual(self.batches, batches)
                self.assertFalse(+self.live)
                self.assertLess(self.now, entry.finish_at)
                self.assertEqual(self.production.waiting_until, 0)
                self.now = entry.finish_at
                self.finish(self.round)
                self.assertFalse(self.home.read().equip_requests)
                self.assertEqual(self.batches, batches)
                self.inventory.count_equipment.assert_not_called()

    def test_forge_uses_only_surplus_above_the_board_reservation_in_each_snapshot(self):
        bronze = 353016
        self.buildings("furnace")
        self.live.update({bronze: 34, 303001: 2, 303000: 1, 350006: 1})
        self.scan.return_value = BoardScan([Order(bronze, 35)], 0, {bronze: 34})
        self.finish(self.orders, production=False)
        self.assertEqual(self.home.read().delivery, {bronze: 35})
        self.register(1)
        for held, batches in ((44, []), (45, [1])):
            with self.subTest(held=held):
                self.live[bronze] = held
                self.bag_scan.reset_mock()
                with patch.object(ForgePanel, "can_prepare", return_value=False):
                    self.finish(self.round, production=False)
                self.bag_scan.assert_called_once_with()
                self.assertEqual(self.batches, batches)
                self.assertEqual(self.live[bronze], held - 10 * len(batches))
                self.assertGreaterEqual(self.live[bronze], 35)

    def test_unconfirmed_forge_invalidates_its_materials_only_without_a_second_scan(self):
        crown, bronze = 1200025, 353016
        self.buildings("mill")
        self.register(2)
        self.live.update({bronze: 20, STONE: 3})
        # The click spends the materials, but the subsequent slot count is unreadable.
        with patch.object(ForgePanel, "count_idle_slots", side_effect=lambda _: None if self.batches else self.idle):
            self.finish(order(SALT), order(crown), self.round, production=False)
        self.bag_scan.assert_called_once_with()
        self.panel_counts.assert_not_called()
        self.assertEqual(self.batches, [2])
        self.assertEqual(self.live[bronze], 20)
        self.assertEqual(self.starts, [(SALT, 1)])
        saved = self.home.read()
        self.assertTrue(saved.equip_requests[0].needs_review)
        request = next(req for req in saved.pending if req.item == crown)
        self.assertEqual(saved.results[request.id].status, "unknown")

    def test_confirmed_start_is_durable_even_when_returning_home_times_out(self):
        self.register(2)

        def timeout(_page):
            (entry,) = self.home.read().equip_requests
            self.assertEqual((entry.started, entry.remaining, entry.pending_count), (2, 0, 0))
            raise WaitFailedException("return to home timed out")

        with patch.object(self.host, "ui_ensure", side_effect=timeout), self.assertRaises(ReviewRequired):
            self.finish(self.round, self.member)
        self.child.run.assert_not_called()
        self.assertEqual(self.home.read().equip_requests[0].in_flight, 2)
        self.finish(self.round)
        self.now = self.home.read().equip_requests[0].finish_at
        self.finish(self.round)
        self.assertFalse(self.home.read().equip_requests)
        self.assertEqual(self.batches, [2])
