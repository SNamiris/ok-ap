"""Real board reservations, shared supply and recovery using the same local terminal."""

from dataclasses import replace
from unittest.mock import Mock, call, patch

import numpy as np
from ok.child_session import protocol
from ok.child_session.client import AgentClient

from src.data.home_orders import ORDER_DEMANDS
from src.home.orders.board import BoardScan, OrderBoard
from src.home.planner import Order
from src.home.reading import HomeReadError
from src.image.home_order_board import Card
from src.interaction.child_session import GameChildSessionInteraction
from src.super_queue.model import PRODUCTION, Member, Plan
from src.tasks.queue_members import ReviewRequired
from tests.test_terminal_dispatch import BOARD, BRICK, FIGURE, SALT, STONE, WOOD, TerminalQueueFixture, order

CARD = Order(BOARD, 70)
JEWEL_BOX = 1200022


class BoardVisitTests(TerminalQueueFixture):
    def replay_board(self, cards, counts, *, frames):
        task = self.board_task
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        task._ui_page_appear_in_frame = Mock(return_value=True)
        task.sleep = Mock(side_effect=self.sleep)
        task.loop = Mock(side_effect=[[frame] * n for n in frames])
        task.click = Mock(return_value=True)
        task.screenshot = Mock()
        board = OrderBoard(task)
        board._read_count = Mock(return_value=len(cards))
        board._rows = Mock(return_value=[(frame, cards)])
        board._count = Mock(side_effect=counts)
        self.enterContext(patch("src.home.orders.board.board_row", return_value=cards))
        self.enterContext(patch.object(Card, "identify", return_value=BOARD))
        self.enterContext(
            patch("src.home.orders.board.recognize", side_effect=lambda task, areas: ["70/70"] * len(areas))
        )
        self.scan.reset_mock()
        self.scan.side_effect = board.scan
        return task.click

    def test_scan_can_retry_before_any_click_and_after_explicit_rejection(self):
        card = Card(793, 300, 1, True)
        self.board_task.config["提交普通订单"] = True
        click = self.replay_board([card], [1, 1, 0], frames=[1, 2])
        self.board_task.ui_ensure = Mock(side_effect=[False, True, True])
        click.side_effect = [False, True]
        self.finish(replace(self.orders, retries=2, retry_interval=0), production=False)
        self.assertEqual(self.scan.call_count, 3)
        self.assertEqual(click.call_count, 2)

    def child_order(self, counts, frames, replies):
        task = self.board_task
        task.config["提交普通订单"] = True
        self.replay_board([Card(793, 300, 1, True)], counts, frames=frames)
        # Exercise the real relative click, queue binding, and AgentClient with offline transport.
        del task.click
        task.executor.method.width, task.executor.method.height = 1920, 1080
        task.executor.device_manager.supported_ratio = 16 / 9
        client = AgentClient(str(self.root))
        task.executor.interaction = GameChildSessionInteraction(Mock(), client=client)
        self.enterContext(patch.object(client, "_connect"))
        send = self.enterContext(patch.object(protocol, "send_message"))
        self.enterContext(patch.object(protocol, "read_message", side_effect=replies))
        step = replace(self.orders, retries=1, retry_interval=0)
        self.host.pending_plan = Plan((step, self.member), production=False, repeat=False)
        return send

    def test_child_order_lost_receipt_never_replays_the_click_or_the_visit(self):
        send = self.child_order([1], [1], [TimeoutError("lost receipt"), ({"ok": True}, None)])
        with self.assertRaisesRegex(ReviewRequired, "确认交付"):
            self.host.run()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[1]["cmd"], "click")
        self.assertTrue(send.call_args.args[1]["park"])
        self.scan.assert_called_once()
        self.child.run.assert_not_called()

    def test_child_order_definite_rejection_can_retry_from_a_fresh_visit(self):
        rejection = {"error": "game window is not in front (foreground: other)"}
        send = self.child_order([1, 1, 0], [1, 2], [(rejection, None), ({"ok": True}, None)])
        self.assertEqual(self.host.run().status, "completed")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(self.scan.call_count, 2)
        self.child.run.assert_called_once()

    def test_ordinary_order_interrupted_in_click_stops_dispatch(self):
        card = Card(793, 300, 1, True)
        self.board_task.config["提交普通订单"] = True
        click = self.replay_board([card], [1], frames=[1])
        click.side_effect = TimeoutError("after click")
        self.host.pending_plan = Plan((self.orders, self.member), production=False, repeat=False)
        with self.assertRaisesRegex(ReviewRequired, "确认交付"):
            self.host.run()
        click.assert_called_once()
        self.child.run.assert_not_called()

    def test_confirmed_ordinary_order_is_not_replayed_on_later_read_failure(self):
        cards = [Card(x, 300, 1, True) for x in (793, 1095)]
        self.board_task.config["提交普通订单"] = True
        click = self.replay_board(cards, [2, 1, HomeReadError("second card")], frames=[2, 1])
        self.host.pending_plan = Plan((self.orders, self.member), production=False, repeat=False)
        result = self.host.run()
        self.assertFalse(result.review)
        click.assert_called_once()
        self.scan.assert_called_once()
        self.child.run.assert_called_once()

    def test_reserved_order_stays_pending_until_the_ledger_commit(self):
        self.live.update({BOARD: 69, WOOD: 3})
        self.scan.return_value = BoardScan([CARD], 0, {BOARD: 69})
        self.finish(self.orders, self.round)
        self.worker.finish()
        click = self.replay_board([Card(793, 300, 2, True)], [1, 0], frames=[2])

        def submitted(*args, **kwargs):
            self.enterContext(patch.object(self.home, "_replace", side_effect=PermissionError("after receipt")))

        click.side_effect = submitted
        step = Member("daily_step", "home_order", retries=1, retry_interval=0)
        self.host.pending_plan = Plan((step, self.member), production=False, repeat=False)
        with self.assertRaisesRegex(ReviewRequired, "确认交付"):
            self.host.run()
        click.assert_called_once()
        self.child.run.assert_not_called()
        self.assertEqual(self.home.read().delivery_orders, [CARD])

    def test_missing_receipt_on_second_identical_order_keeps_only_that_reservation(self):
        self.live.update({BOARD: 68, WOOD: 216})
        self.scan.return_value = BoardScan([CARD, CARD], 0, {BOARD: 68})
        self.finish(self.orders, self.round)
        self.worker.finish()
        cards = [Card(x, 300, 2, True) for x in (793, 1095)]
        click = self.replay_board(cards, [2, 1, 1, None], frames=[2, 2])
        step = Member("daily_step", "home_order", retries=1, retry_interval=0)
        self.host.pending_plan = Plan((step, self.member), production=False, repeat=False)
        with self.assertRaisesRegex(ReviewRequired, "确认交付"):
            self.host.run()
        self.assertEqual(click.call_args_list, [call(*card.button, after_sleep=0) for card in cards])
        self.scan.assert_called_once()
        self.child.run.assert_not_called()
        state = self.home.read()
        self.assertEqual(state.delivery_orders, [CARD])
        self.assertEqual(state.delivered, {BOARD: CARD.quantity})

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
