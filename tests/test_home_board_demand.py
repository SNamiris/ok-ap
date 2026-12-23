"""Real board reservations, shared supply and recovery using the same local terminal."""

from dataclasses import replace

from src.data.home_orders import ORDER_DEMANDS
from src.home.orders.board import BoardScan
from src.home.planner import Order
from src.home.reading import HomeReadError
from src.super_queue.model import PRODUCTION
from tests.test_terminal_dispatch import BOARD, BRICK, FIGURE, SALT, STONE, WOOD, TerminalQueueFixture, order

CARD = Order(BOARD, 70)
JEWEL_BOX = 1200022


class BoardVisitTests(TerminalQueueFixture):
    def test_waiting_card_retains_stock_for_its_existing_components(self):
        self.buildings("mill", "furnace")
        self.live.update({STONE: 300, BRICK: 5, BOARD: 5})
        self.assertIn(FIGURE, ORDER_DEMANDS[3, 20])
        self.scan.return_value = BoardScan([Order(FIGURE, 20)], 0, {FIGURE: 0})
        self.finish(order(SALT, 100), order(JEWEL_BOX), self.orders, self.round, production=False)
        state = self.home.read()
        # The five owned bricks can go directly into one figure. Only the
        # surplus stone is available to the earlier quantitative salt order.
        self.assertEqual(state.delivery, {FIGURE: 20})
        self.assertEqual((state.running[FIGURE], state.running[BRICK]), (1, 95))
        self.assertEqual((self.live[BRICK], self.live[STONE]), (0, 0))
        self.assertNotIn(JEWEL_BOX, state.running)
        self.assertEqual(state.running[SALT], 5)
        self.assertEqual(sum(s.quantity for s in state.slots if s.item == FIGURE and s.allocations), 1)

    def test_first_visit_and_resumed_cards_share_one_inventory_scan_per_production_pass(self):
        self.assertIn(BOARD, ORDER_DEMANDS[2, CARD.quantity])
        for count, held, incoming in ((1, 69, 0), (2, 68, 2)):
            with self.subTest(cards=count, incoming=incoming):
                cards = [CARD] * count
                self.live.update({BOARD: held, WOOD: (CARD.quantity * count - held) * 3})
                self.starts.clear()
                if incoming:
                    # Two boards already in production complete the first of two identical cards.
                    self.finish(order(BOARD, incoming), self.round, production=False)
                    self.scan.side_effect = None
                    self.scan.return_value = BoardScan(cards, 0, {BOARD: held})
                    self.finish(self.orders, self.round)
                    self.assertEqual(self.home.read().delivery_orders, cards)
                    self.assertEqual(self.starts, [(BOARD, incoming)])
                    self.worker.finish()

                def visit(**options):
                    if "planned" not in options:
                        self.assertFalse(incoming)
                        return BoardScan(cards, 0, {BOARD: held})
                    planned = options["planned"]
                    self.assertTrue(options["recheck"])
                    self.assertEqual(planned, self.home.read().delivery_orders)
                    self.assertEqual(self.live[BOARD], CARD.quantity)
                    self.live[BOARD] -= CARD.quantity
                    options["on_delivery"](CARD)
                    return BoardScan(planned[1:], 1, {BOARD: self.live[BOARD]})

                self.scan.side_effect = visit
                self.bag_scan.reset_mock()
                history, info = self.run_board(*cards)
                self.assertEqual((history.result, info["已提交订单"]), ("done", str(count)))
                self.assertEqual(self.starts, [(BOARD, 2), (BOARD, 70)] if incoming else [(BOARD, 1)])
                self.assertEqual((self.live[BOARD], self.live[WOOD]), (0, 0))
                self.assertEqual(self.home.read().delivered, {BOARD: CARD.quantity * count})
                self.assertFalse(self.home.read().unsettled)
                self.bag_scan.assert_called_once_with()
                self.panel_counts.assert_not_called()

    def test_partial_card_confirmation_cannot_trigger_another_visit_after_a_cooling_peer(self):
        self.live.update({BOARD: 68, WOOD: 216})
        self.scan.return_value = BoardScan([CARD, CARD], 0, {BOARD: 68})
        self.finish(self.orders, self.round)
        self.assertEqual(self.starts, [(BOARD, 72)])
        self.scan.reset_mock()
        self.claim.reset_mock()
        self.worker.finish()
        peer = replace(self.member, cooldown=10)
        self.finish(peer, production=False)
        plan = self.host.snapshot.plan
        self.child.run.reset_mock()

        def partial(*, planned, on_delivery, recheck):
            self.assertEqual(planned, [CARD, CARD])
            self.assertTrue(recheck)
            self.assertEqual(self.live[BOARD], 140)
            self.live[BOARD] -= CARD.quantity
            on_delivery(CARD)
            raise HomeReadError("unreadable second card")

        self.scan.side_effect = partial
        start = self.now
        history = self.finish(peer, id=plan.id)
        self.assertEqual(history[peer.id].start, start + peer.cooldown)
        self.assertEqual(history[PRODUCTION.id].result, "pending")
        self.assertIn("unreadable second card", history[PRODUCTION.id].detail)
        self.child.run.assert_called_once()
        self.claim.assert_called_once()
        self.scan.assert_called_once()
        state = self.home.read()
        self.assertEqual(state.delivery_orders, [CARD])
        self.assertEqual(state.delivery, {BOARD: 70})
        self.assertEqual(state.delivered, {BOARD: 70})
        self.assertTrue(state.stale)

        def finish_remaining(*, planned, on_delivery, recheck):
            self.assertTrue(recheck)
            self.assertEqual(planned, [CARD])
            self.assertEqual(self.live[BOARD], CARD.quantity)
            self.live[BOARD] -= CARD.quantity
            on_delivery(CARD)
            return BoardScan([], 1)

        self.scan.side_effect = finish_remaining
        resumed, _ = self.run_board(CARD)
        self.assertEqual(resumed.result, "done")
        self.assertEqual(self.home.read().delivered, {BOARD: 140})
        self.assertFalse(self.home.read().delivery_orders)
        self.assertEqual(self.starts, [(BOARD, 72)])
