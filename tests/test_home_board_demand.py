"""Home order quantities and shared, bounded delivery visits without a live game."""

import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from src.account.session import bind_session
from src.home.account_ledger import ledger_for
from src.home.orders.board import BoardScan, OrderBoard
from src.home.planner import Order
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner
from src.home.terminal import Rule, Slot
from src.home.workshop import Running
from src.super_queue.scheduler import Defer, Done
from src.tasks.onetime.home_order_task import HomeOrderTask, deliver_reserved, recheck_reserved

BOARD, WOOD, BRICK = 350000, 300000, 351000
A, B = "acc_00000000000a", "acc_00000000000b"
CARD = Order(BOARD, 5)
TASK = "src.tasks.onetime.home_order_task"


def _card(item, *, ready=False):
    card = Mock(ready=ready, tier=2)
    card.identify.return_value = item
    return card


class BoardQuantityTests(unittest.TestCase):
    def setUp(self):
        self.task = Mock()
        self.board = OrderBoard(self.task)
        self.read = self.enterContext(patch("src.home.orders.board.recognize"))

    def frames(self, *rows):
        self.board._read_count = Mock(side_effect=[len(row) for row in rows])
        self.row = Mock(side_effect=[(object(), row) for row in rows if row])
        self.board._row = self.row

    def test_repeated_cards_share_a_single_observation_and_preserve_zero(self):
        self.frames([_card(BOARD), _card(BOARD), _card(BRICK)])
        self.read.return_value = ["3/5", "3/5", "0/2"]
        scan = self.board.scan()
        self.assertEqual(scan.orders, [CARD, CARD, Order(BRICK, 2)])
        self.assertEqual(scan.counts, {BOARD: 3, BRICK: 0})
        self.assertEqual(self.read.call_count, 1)
        self.assertEqual(2 * CARD.quantity - scan.counts[BOARD], 7)

    def test_reread_only_once_then_pass_unresolved_counts_to_targeted_lookup(self):
        for second, expected in (
            (["2/5", "2/5", "0/2"], {BOARD: 2, BRICK: 0}),
            (["3/5", "2/5", "0/2"], {BRICK: 0}),
        ):
            with self.subTest(second=second):
                row = [_card(BOARD), _card(BOARD), _card(BRICK)]
                self.frames(row, row)
                self.read.side_effect = [["1/5", "2/5", "0/2"], second]
                scan = self.board.scan()
                self.assertEqual(scan.counts, expected)
                self.assertEqual(scan.orders, [CARD, CARD, Order(BRICK, 2)])
                self.assertEqual(self.row.call_count, 2)

    def test_submitting_a_ready_card_invalidates_prior_counts_and_does_not_accept_new_orders(self):
        self.frames([_card(BOARD), _card(BOARD, ready=True)], [_card(BRICK), _card(BOARD)])
        self.read.side_effect = [["4/5"], ["0/1", "1/5"]]
        self.board._submit = Mock(return_value=(True, None, []))
        scan = self.board.scan()
        self.assertEqual(scan, BoardScan([CARD], 1, {BOARD: 1}))
        self.board._submit.assert_called_once()

    def test_recheck_matches_exact_item_quantity_and_duplicate_count(self):
        row = [_card(BOARD), _card(BOARD), _card(BRICK)]
        self.frames(row, row)
        self.read.return_value = ["2/5", "2/6", "0/5"]
        self.assertEqual(self.board.scan(planned=[CARD, CARD], recheck=True), BoardScan([CARD], 0, {BOARD: 2}))
        self.task.click.assert_not_called()

    def test_retry_missing_card_before_dropping_a_reservation(self):
        self.frames([], [_card(BOARD)])
        self.read.return_value = ["3/5"]
        self.assertEqual(self.board.scan(planned=[CARD], recheck=True), BoardScan([CARD], 0, {BOARD: 3}))
        self.task.click.assert_not_called()

    def test_do_not_match_a_different_grade_of_the_same_item(self):
        other_grade = [_card(9004202)]
        self.frames(other_grade, other_grade)
        self.read.return_value = ["1/5"]
        self.assertEqual(self.board.scan(planned=[Order(9004201, 5)], recheck=True), BoardScan([], 0))
        self.task.click.assert_not_called()

    def test_unknown_order_is_not_proof_of_a_missing_reservation(self):
        self.frames([_card(None)])
        self.read.return_value = ["2/5"]
        with self.assertRaises(HomeReadError):
            self.board.scan(planned=[CARD], recheck=True)
        self.task.click.assert_not_called()


class BoardVisitTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = ledger_for(A, root=Path(directory.name))
        self.task = Mock(tr=str, config={}, current_account_id="")
        bind_session(self.task, A)
        self.task.queue_context = SimpleNamespace(
            host=SimpleNamespace(home_store=self.store, preset_owner=self.task),
            checkpoint={},
            progress=Mock(),
            should_yield=lambda: False,
            retry_allowed=True,
        )
        self.checkpoint = self.task.queue_context.checkpoint
        self.board = self.enterContext(patch(f"{TASK}.OrderBoard")).return_value
        self.harvest = self.enterContext(patch(f"{TASK}.claim_home"))
        self.conflicts = self.enterContext(patch(f"{TASK}.pending_conflicts", return_value=(set(), set())))
        self.runner = TerminalRunner(self.task, self.store)
        self.enterContext(patch(f"{TASK}.TerminalRunner", return_value=self.runner))
        self.runner._finish_visit = Mock()
        self.read_inputs = Mock(return_value={WOOD: 60})
        self.runner._read_inputs = self.read_inputs
        self.runner._index = Mock(side_effect=self.index)
        self.advance = Mock(wraps=self.runner.advance)
        self.runner.advance = self.advance
        self.enterContext(patch("src.home.inventory.HomeInventory.scan", side_effect=AssertionError("full scan")))

    def index(self, jobs, *, exhaustive=False):
        for job in jobs:
            self.runner.locations[job.recipe.buildings[0]] = [Mock()]

    def reserve(self, count=1):
        with self.store.edit() as state:
            state.order({BOARD: count * 5}, kiln=False, followup=[CARD] * count, counts={BOARD: 0})

    def workshop(self):
        self.task.loop.side_effect = lambda *a, **k: range(10)
        self.task.active_time.return_value = 1.0
        worker = Mock(idle_slot=0)

        def enqueue(job, before_start):
            before_start(job.quantity)
            return Running(job, 0, 0.0)

        worker.enqueue.side_effect = enqueue
        worker.matches_slots.return_value = True
        worker.remaining.return_value = 0
        worker.collect_ready.side_effect = lambda rows: {row.slot: row.batch.quantity for row in rows}
        self.runner._open = Mock(return_value=worker)
        return worker

    def test_first_visit_reuses_counts_and_reserves_shared_output_once(self):
        with self.store.edit() as state:
            state.request(BOARD, 10)
            state.request(BRICK, 2)
            state.rules[BOARD] = Rule(10, 15)
        first = BoardScan([CARD], 1, {BOARD: 0})
        self.board.scan.return_value = first
        worker = self.workshop()
        self.assertIsInstance(HomeOrderTask.run(self.task), Defer)
        self.board.scan.assert_called_once()
        self.harvest.assert_called_once()
        self.assertEqual(self.read_inputs.call_args.args[1], {WOOD})
        self.assertEqual(self.advance.call_args.kwargs["counts"], {BOARD: 0, WOOD: 60})
        self.assertFalse(self.advance.call_args.kwargs["delivery_kiln"])
        state = self.store.read()
        self.assertEqual(state.running, Counter({BOARD: 5}))
        self.assertEqual(worker.enqueue.call_count, 1)
        self.assertEqual(self.read_inputs.call_count, 1)
        self.assertEqual(
            [(r.source, r.item, r.remaining) for r in state.pending], [("manual", BOARD, 10), ("manual", BRICK, 2)]
        )

        with self.store.edit() as state:
            state.next_check = 0

        def submit(*, planned, on_delivery, recheck):
            self.assertTrue(recheck)
            self.assertEqual(planned, [CARD])
            on_delivery(CARD)
            return BoardScan([], 1)

        self.board.scan.side_effect = submit
        self.assertEqual(HomeOrderTask.run(self.task), Done())
        self.assertIsNone(self.advance.call_args.kwargs["counts"])
        self.assertEqual(worker.enqueue.call_count, 1)
        self.assertEqual(worker.collect_ready.call_count, 1)
        state = self.store.read()
        self.assertFalse(state.delivery_orders or state.delivery)
        self.assertEqual([(r.item, r.remaining) for r in state.pending], [(BOARD, 5), (BRICK, 2)])
        self.assertEqual(self.checkpoint["submitted"], 2)
        self.assertEqual(self.harvest.call_count, 1)

    def test_two_cards_resume_in_flight_output_and_only_start_the_uncovered_five(self):
        worker = self.workshop()
        with self.store.edit() as state:
            state.order({BOARD: 10}, kiln=False, followup=[CARD, CARD], counts={BOARD: 3})
            state.start_slot(Slot("workbench", 0, BOARD, 2, 1, 0), kiln=False)

        def revisit(*, planned, on_delivery, recheck):
            self.assertTrue(recheck)
            if len(planned) == 2:
                on_delivery(CARD)
                return BoardScan([CARD], 1, {BOARD: 0})
            self.assertEqual(planned, [CARD])
            if worker.enqueue.called:
                on_delivery(CARD)
                return BoardScan([], 1)
            return BoardScan([CARD], 0, {BOARD: 0})

        self.board.scan.side_effect = revisit
        self.assertIsInstance(HomeOrderTask.run(self.task), Defer)
        worker.enqueue.assert_not_called()
        self.assertEqual(self.store.read().delivery_orders, [CARD])
        self.assertIsInstance(HomeOrderTask.run(self.task), Defer)
        self.assertEqual(self.store.read().running, Counter({BOARD: 5}))
        with self.store.edit() as state:
            state.next_check = 0
        self.assertEqual(HomeOrderTask.run(self.task), Done())
        worker.enqueue.assert_called_once()
        self.assertEqual(worker.enqueue.call_args.args[0].quantity, 5)
        self.assertEqual(self.store.read().delivered, Counter({BOARD: 10}))
        self.assertFalse(self.store.read().unsettled)
        self.harvest.assert_not_called()

    def test_queue_first_visit_never_starts_the_production_host(self):
        self.task.queue_context.host.preset_owner = None
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                self.task.queue_production = enabled
                self.board.scan.return_value = BoardScan([CARD], 0, {BOARD: 3})
                result = HomeOrderTask.run(self.task)
                self.assertEqual(result.result, "pending")
                self.advance.assert_not_called()
                state = self.store.read()
                self.assertEqual(state.delivery_orders, [CARD] if enabled else [])
                self.assertEqual(state.deliver_after, int(enabled))
                self.assertEqual([(r.source, r.remaining) for r in state.pending], [("board", 2)])

    def test_empty_board_does_not_process_unrelated_rules_or_requests(self):
        self.task.queue_context.host.preset_owner = None
        with self.store.edit() as state:
            state.rules[BOARD] = Rule(10, 15)
            state.request(BRICK, 2)
        self.board.scan.return_value = BoardScan([], 1)
        self.assertEqual(HomeOrderTask.run(self.task), Done())
        self.read_inputs.assert_not_called()
        self.advance.assert_not_called()
        self.assertEqual([(r.item, r.remaining) for r in self.store.read().pending], [(BRICK, 2)])

    def test_unresolved_production_start_prevents_global_harvest_but_preserves_board_access(self):
        self.conflicts.return_value = ({"workbench"}, {BOARD})
        self.board.scan.return_value = BoardScan([CARD], 0, {BOARD: 3})
        self.task.loop.side_effect = lambda *a, **k: range(10)
        self.runner._open = Mock(side_effect=AssertionError("conflicting workshop"))
        self.assertEqual(HomeOrderTask.run(self.task), Done("pending", "生产与家园待办冲突"))
        self.harvest.assert_not_called()
        self.board.scan.assert_called_once()
        self.assertEqual(self.conflicts.call_args_list, [call(A), call(A)])
        self.assertEqual(self.advance.call_args.kwargs["conflicts"], ({"workbench"}, {BOARD}))
        self.assertEqual(self.store.read().delivery_orders, [CARD])

    def test_unverified_equipment_start_does_not_allow_global_harvest(self):
        with self.store.edit() as state:
            state.request_equipment(50016, 1)
            state.equip_requests[0].in_flight = 1
        self.board.scan.return_value = BoardScan([], 0)
        self.assertEqual(HomeOrderTask.run(self.task), Done())
        self.harvest.assert_not_called()
        self.board.scan.assert_called_once()
        self.advance.assert_not_called()

    def test_reopen_only_pending_duplicate_after_partial_result(self):
        self.reserve(2)
        self.checkpoint.update(board_followup=[CARD, CARD], account=A, submitted=0)

        def partial(*, planned, on_delivery):
            self.assertEqual(planned, [CARD, CARD])
            on_delivery(CARD)
            return BoardScan([], 1)

        self.board.scan.side_effect = partial
        with self.assertRaises(HomeReadError):
            deliver_reserved(self.task, self.store, expected=[CARD, CARD], account=A, checkpoint=self.checkpoint)
        state = self.store.read()
        self.assertEqual(state.delivery_orders, [CARD])
        self.assertEqual(state.deliver_after, 1)
        self.assertEqual(self.checkpoint["board_followup"], [CARD])
        self.checkpoint.clear()  # Simulate restarting the application.

        def retry(*, planned, on_delivery, recheck):
            self.assertEqual(planned, [CARD])
            self.assertTrue(recheck)
            on_delivery(CARD)
            return BoardScan([], 1)

        self.board.scan.side_effect = retry
        self.assertEqual(HomeOrderTask.run(self.task), Done())
        self.harvest.assert_not_called()
        self.advance.assert_not_called()
        self.assertFalse(self.store.read().delivery_orders)
        self.assertEqual(self.store.read().delivered, Counter({BOARD: 10}))

    def test_disappeared_card_releases_only_its_reservation_before_opening_the_workshop(self):
        with self.store.edit() as state:
            state.request(BOARD, 2)
            state.request(BRICK, 1)
        self.reserve()
        self.board.scan.return_value = BoardScan([], 0)
        self.assertEqual(HomeOrderTask.run(self.task).result, "skipped")
        self.assertEqual(self.checkpoint["submitted"], 0)
        self.assertEqual(self.checkpoint["released"], 1)
        self.harvest.assert_not_called()
        self.advance.assert_not_called()
        state = self.store.read()
        self.assertFalse(state.delivery or state.delivered)
        self.assertEqual([(r.item, r.remaining) for r in state.pending], [(BOARD, 2), (BRICK, 1)])

    def test_missing_duplicate_recalculates_remaining_request_with_current_counts(self):
        self.reserve(2)
        self.board.scan.return_value = BoardScan([CARD], 0, {BOARD: 3})
        current = recheck_reserved(self.task, self.store, expected=[CARD, CARD], account=A)
        self.assertEqual(current.orders, [CARD])
        state = self.store.read()
        self.assertEqual(state.delivery, Counter({BOARD: 5}))
        self.assertEqual([r.remaining for r in state.pending], [2])

    def test_ambiguous_board_never_releases_reservations(self):
        self.reserve()
        self.board.scan.side_effect = HomeReadError("unknown card")
        with self.assertRaises(HomeReadError):
            HomeOrderTask.run(self.task)
        self.assertEqual(self.store.read().delivery_orders, [CARD])
        self.advance.assert_not_called()
        self.assertIn(call("待核对订单", 1), self.task.info_set.call_args_list)

    def test_wrong_live_account_blocks_a_restarted_reservation(self):
        self.reserve()
        bind_session(self.task, B)
        with self.assertRaises(HomeReadError):
            HomeOrderTask.run(self.task)
        self.assertFalse(self.task.queue_context.retry_allowed)
        self.board.scan.assert_not_called()
        self.advance.assert_not_called()
        self.harvest.assert_not_called()

    def test_wrong_live_account_blocks_an_initial_harvest(self):
        bind_session(self.task, B)
        with self.assertRaises(HomeReadError):
            HomeOrderTask.run(self.task)
        self.harvest.assert_not_called()
        self.board.scan.assert_not_called()

    def test_unbound_session_cannot_harvest_or_deliver_for_another_owner(self):
        bind_session(self.task, "")
        self.reserve()
        with self.assertRaises(HomeReadError):
            HomeOrderTask.run(self.task)
        self.assertFalse(self.task.queue_context.retry_allowed)
        self.harvest.assert_not_called()
        self.board.scan.assert_not_called()
