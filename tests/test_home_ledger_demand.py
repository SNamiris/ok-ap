"""No game, real account or inventory file participates in these receipt scenarios."""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.data.home_orders import FOOD_PRIORITIES, output_ids
from src.home.planner import Order
from src.home.terminal import Rule, Slot, TerminalState, TerminalStore

BOARD = 350000
BRICK = 351000
WOOD = 300000
MEATBALLS = 9004201
HIGH = next(k for k, value in FOOD_PRIORITIES.items() if value == "high" and MEATBALLS in output_ids(k))


def board_slot(amount, index=0):
    return Slot("workbench", index, BOARD, amount, 1234.0, 0)


class DemandAllocationTests(unittest.TestCase):
    def test_manual_ten_also_supplies_board_five_without_duplicating_production(self):
        state = TerminalState(account="temp")
        state.snapshot({BOARD: 99, WOOD: 10})
        state.request(BOARD, 10)
        request = state.pending[0]
        card = Order(BOARD, 5)
        for _ in range(2):
            state.order({BOARD: 5}, kiln=False, followup=[card], counts={BOARD: 0})
            self.assertEqual(state.pending, [request])
            self.assertEqual(state.delivery, {BOARD: 5})
        state.start_slot(board_slot(5), kiln=False)
        receipt = state.slots[0].id
        state.credit_slots({receipt: 5})
        state.confirm_delivery(card)
        state.credit_slots({receipt: 5})  # delivery restart must not count this batch again
        self.assertEqual(state.pending[0].remaining, 5)
        self.assertEqual(state.delivered, {BOARD: 5})
        self.assertFalse(state.delivery)
        state.start_slot(board_slot(5))
        state.credit_slots({state.slots[0].id: 5})
        self.assertEqual(request.done, 10)
        self.assertFalse(state.unsettled)
        self.assertEqual(state.stock, {BOARD: 99, WOOD: 10})
        self.assertTrue(state.stale)

    def test_two_identical_cards_use_stock_and_started_units_once(self):
        card = Order(BOARD, 5)
        for held, extra in [(0, 10), (3, 7), (6, 4), (10, 0)]:
            with self.subTest(held=held):
                state = TerminalState()
                state.order({BOARD: 10}, kiln=False, followup=[card, card], counts={BOARD: held})
                self.assertEqual(sum(r.remaining for r in state.pending), extra)
                self.assertEqual(state.delivery_orders, [card, card])
        state = TerminalState()
        state.request(BOARD, 2)
        state.start_slot(board_slot(2))
        state.order({BOARD: 10}, kiln=False, followup=[card, card], counts={BOARD: 3})
        self.assertEqual([(r.source, r.remaining) for r in state.pending], [("manual", 2), ("board", 5)])
        ref = state.pending[-1].id
        state.credit_slots({state.slots[0].id: 2})
        state.confirm_delivery(card)
        self.assertEqual(state.deliver_after, 1)
        self.assertEqual(state.delivery, {BOARD: 5})
        self.assertEqual(state.delivery_orders, [card])
        self.assertEqual(state.pending[0].id, ref)
        state.release_delivery(card)
        self.assertEqual(state.delivered, {BOARD: 5})
        self.assertFalse(state.unsettled)

    def test_later_manual_order_replaces_unstarted_work_but_cannot_take_prior_receipts(self):
        card = Order(BOARD, 5)
        for started in (0, 2, 5):
            with self.subTest(started=started):
                state = TerminalState()
                state.order({BOARD: 5}, kiln=False, followup=[card], counts={BOARD: 0})
                if started:
                    state.start_slot(board_slot(started))
                state.request(BOARD, 10)
                manual = state.pending[-1]
                self.assertEqual(sum(req.remaining for req in state.pending), 10 + started)
                self.assertEqual(state.delivery, {BOARD: 5})
                if started:
                    state.credit_slots({state.slots[0].id: started})
                self.assertEqual(manual.done, 0)
                if started != 5:
                    state.start_slot(board_slot(5 - started))
                    state.credit_slots({state.slots[0].id: 5 - started})
                state.confirm_delivery(card)
                self.assertEqual(manual.remaining, 5 + started)
                self.assertEqual(state.delivered, {BOARD: 5})

    def test_disappeared_card_releases_only_its_own_unstarted_quantity(self):
        state = TerminalState()
        card = Order(BOARD, 5)
        state.request(BRICK, 1)
        state.request(BOARD, 1, kiln=True)
        state.order({BOARD: 10}, kiln=True, followup=[card, card], counts={BOARD: 2})
        self.assertTrue(state.delivery_kiln)
        state.release_delivery(card, counts={BOARD: 2})
        self.assertEqual([(r.item, r.remaining) for r in state.pending], [(BRICK, 1), (BOARD, 1), (BOARD, 2)])
        self.assertEqual(state.delivery_orders, [card])
        self.assertTrue(state.delivery_kiln)
        state.release_delivery(card)
        self.assertFalse(state.delivery or state.deliver_after or state.delivery_kiln or state.delivered)
        self.assertEqual([(r.item, r.remaining) for r in state.pending], [(BRICK, 1), (BOARD, 1)])

    def test_order_neither_consumes_incompatible_requests_nor_assumes_unknown_stock_is_zero(self):
        state = TerminalState()
        state.request(HIGH, 1)
        state.request(MEATBALLS, 2, kiln=True)
        state.request(MEATBALLS + 1, 2)
        with self.assertRaises(ValueError):
            state.order({MEATBALLS: 2}, kiln=False, counts={})
        self.assertEqual(len(state.pending), 3)
        state.order({MEATBALLS: 2}, kiln=False, counts={MEATBALLS: 0})
        self.assertEqual(state.pending[-1].source, "board")
        self.assertEqual(state.pending[-1].quantity, 2)
        self.assertFalse(state.updated or state.stock)

    def test_rule_query_checks_only_complete_enabled_outputs_without_touching_snapshot(self):
        state = TerminalState()
        state.snapshot({BOARD: 1})
        state.stale = True
        state.rules = {HIGH: Rule(10, 20), BOARD: Rule(10, 20), BRICK: Rule(10, 20, False)}
        issued = set()
        state.replenish(issued, counts={BOARD: 10, BRICK: 0, MEATBALLS: 1})
        self.assertFalse(state.pending)
        counts = dict.fromkeys(output_ids(HIGH), 0)
        counts.update({MEATBALLS: 4, MEATBALLS + 1: 5, BOARD: 9})
        state.replenish(issued, counts=counts)
        state.replenish(set(), counts=counts)
        self.assertEqual(
            [(r.source, r.item, r.quantity) for r in state.pending], [("rule", HIGH, 20), ("rule", BOARD, 20)]
        )
        self.assertEqual(issued, {HIGH, BOARD})
        self.assertEqual(state.stock, {BOARD: 1})
        self.assertTrue(state.stale)

    def test_manual_scan_does_not_credit_unrelated_gains_or_a_new_in_flight_batch(self):
        state = TerminalState()
        state.snapshot({BRICK: 7})
        state.request(BOARD, 3)
        state.request(BRICK, 1)
        state.snapshot({BRICK: 8}, reconcile_only=True)
        state.start_slot(board_slot(3))
        state.snapshot({BOARD: 3, BRICK: 9}, reconcile_only=True)
        self.assertEqual([req.done for req in state.pending], [0, 0])
        self.assertEqual(state.running, {BOARD: 3})
        self.assertTrue(state.slots)
        state.credit_slots({state.slots[0].id: 3})
        self.assertEqual([(r.item, r.remaining) for r in state.pending], [(BRICK, 1)])
        self.assertEqual(state.stock, {BOARD: 3, BRICK: 9})


class ReceiptStorageTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "terminal.json"
        self.store = TerminalStore(self.path)

    def test_pending_click_survives_a_restart_and_cannot_be_discarded_with_a_different_id(self):
        with self.store.edit() as state:
            state.account = "test-account"
            state.request(BOARD, 5)
            orig = state.reserve_start(BOARD, 3, building="workbench", index=0)
        with self.assertRaises(ValueError), self.store.edit(account="different"):
            self.fail("Should not open another owner's pending click")
        with self.assertRaises(ValueError), self.store.edit() as state:
            state.start_slot(board_slot(3, 1))
        with self.assertRaises(ValueError), self.store.edit() as state:
            state.discard_start("unrelated")
        with self.store.edit() as state:
            state.snapshot({BOARD: 77}, reconcile_only=True)
            self.assertEqual(state.starting, orig)
            self.assertEqual(state.uncertain, {BOARD: 3})
            assert state.starting is not None
            state.start_slot(state.starting)
        restored = self.store.read()
        self.assertEqual(restored.slots[0].id, orig.id)
        self.assertEqual(restored.running, {BOARD: 3})
        self.assertFalse(restored.starting or restored.uncertain)
        with self.store.edit() as state:
            state.reserve_start(BOARD, 2, building="workbench", index=1)
            assert state.starting is not None
            state.discard_start(state.starting.id)
        self.assertEqual(self.store.read(), restored)

    def test_duplicate_partial_and_combined_receipts_advance_only_the_bound_requests(self):
        with self.store.edit() as state:
            state.request(BOARD, 2)
            state.request(BOARD, 5)
            first, second = state.pending
            one, two = board_slot(4), board_slot(3, 1)
            other = Slot("furnace", 1, BRICK, 2, 1234.0, 0)
            state.start_slot(one)
            state.start_slot(two)
            state.start_slot(other)
            self.assertEqual(one.allocations, {first.id: 2, second.id: 2})
            self.assertEqual(two.allocations, {second.id: 3})
            self.assertEqual(other.allocations, {})  # intermediate, no matching request
            state.request(BRICK, 3)
            state.mark_review({one.id, two.id})
        with self.store.edit() as state:
            self.assertTrue(state.slots[0].review)
            state.credit_slots({one.id: 3})
        with self.store.edit() as state:
            state.credit_slots({one.id: 3})
            self.assertEqual(state.pending[0].done, 1)
            self.assertEqual(state.running, {BOARD: 4, BRICK: 2})
            partial = state.slots[0]
            self.assertNotEqual(partial.id, one.id)
            self.assertFalse(partial.review)
            self.assertEqual(partial.allocations, {second.id: 1})
            state.credit_slots({partial.id: 1})
            self.assertTrue(state.slots[0].review)
            self.assertEqual([(s.building, s.index) for s in state.slots], [("workbench", 0), ("furnace", 1)])
            state.credit_slots({two.id: 3, other.id: 2})
        final = self.store.read()
        self.assertFalse(final.running or final.slots)
        self.assertEqual([(r.item, r.remaining) for r in final.pending], [(BRICK, 3)])

    def test_cancel_does_not_erase_the_game_slots_or_transfer_the_output_to_a_new_request(self):
        with self.store.edit() as state:
            state.request(BOARD, 6)
            state.start_slot(board_slot(2))
            state.reserve_start(BOARD, 4, building="workbench", index=1)
            state.cancel_pending()
            state.request(BOARD, 9)
        with self.store.edit() as state:
            self.assertEqual(state.running, {BOARD: 2})
            self.assertEqual(state.uncertain, {BOARD: 4})
            assert state.starting is not None
            state.start_slot(state.starting)
            state.credit_slots({s.id: s.quantity for s in state.slots})
        result = self.store.read()
        self.assertFalse(result.running or result.starting or result.slots)
        self.assertEqual(result.pending[0].remaining, 9)

    def test_cancelled_legacy_slot_cannot_credit_future_orders_from_an_old_baseline(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 3})
            state.request(BOARD, 2)
            state.slots.append(Slot("workbench", 0, BOARD, 2, 100, state.updated))
            state.running[BOARD] = 2
            state.cancel_pending()
        with self.store.edit() as state:
            state.queue_order("other", BOARD, 2)
            state.snapshot({BOARD: 5}, reconcile_only=True)
            self.assertEqual(state.running, {BOARD: 2})
            state.credit_slots({state.slots[0].id: 2})
        current = self.store.read()
        self.assertEqual(current.pending[0].remaining, 2)
        self.assertFalse(current.running or current.slots)

    def test_oversized_or_conflicting_receipts_do_not_partially_apply(self):
        state = TerminalState()
        state.request(BOARD, 6)
        for i in range(3):
            state.start_slot(board_slot(2, i))
        first, second, third = state.slots
        for invalid in json.loads("[3, 0.5, true, -1]"):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                state.credit_slots({first.id: 1, second.id: invalid})
        with self.assertRaises(ValueError):
            state.credit_slots({first.id: 2}, positions={second.id: 0, third.id: 0})
        self.assertEqual(state.running, {BOARD: 6})
        self.assertEqual(state.pending[0].done, 0)
        state.credit_slots({first.id: 2}, positions={second.id: 1, third.id: 2})
        self.assertEqual([r.index for r in state.slots], [1, 2])

    def test_read_only_legacy_preview_and_first_successful_migration_backup(self):
        with self.store.edit() as state:
            state.account = "old"
            state.snapshot({BOARD: 8})
            state.request(BOARD, 5)
            state.running[BOARD] = 2
            state.slots.append(Slot("workbench", 0, BOARD, 2, 1234.0, state.updated))
        data = json.loads(self.path.read_bytes())
        data["version"] = 2
        for key in ("last_verified", "delivered", "starting", "delivery_kiln"):
            data.pop(key)
        data["requests"][0].pop("id")
        for key in ("source", "allocations", "kiln", "review", "id"):
            data["slots"][0].pop(key)
        raw = json.dumps(data, indent=3).encode()
        backup = self.path.with_name("terminal.json.pre-v3.bak")
        self.path.write_bytes(raw)
        preview = self.store.read()
        self.assertEqual(preview, self.store.read())
        self.assertFalse(backup.exists())
        self.assertEqual(self.path.read_bytes(), raw)
        with self.assertRaises(ValueError), self.store.edit() as state:
            state.requests[0].done = 7
        self.assertFalse(backup.exists())
        self.assertEqual(self.path.read_bytes(), raw)
        with self.store.edit() as state:
            state.snapshot({BOARD: 10}, reconcile_only=True)
        self.assertEqual(backup.read_bytes(), raw)
        self.assertEqual(json.loads(self.path.read_bytes())["version"], 3)
        self.assertEqual(self.store.read().pending[0].id, preview.pending[0].id)
        self.assertEqual(self.store.read().pending[0].remaining, 3)
        with self.store.edit() as state:
            state.snapshot({BOARD: 25}, reconcile_only=True)
        self.assertEqual(self.store.read().pending[0].remaining, 3)
        self.assertEqual(backup.read_bytes(), raw)

    def test_failed_migration_does_not_overwrite_original_document(self):
        with self.store.edit() as state:
            state.request(BOARD, 3)
        old = json.loads(self.path.read_bytes()) | {"version": 1}
        self.path.write_text(json.dumps(old), encoding="utf-8")
        with (
            patch.object(self.store, "_replace", side_effect=OSError("full")),
            self.assertRaises(OSError),
            self.store.edit() as state,
        ):
            state.request(BOARD, 1)
        self.assertEqual(json.loads(self.path.read_bytes()), old)
        self.assertEqual(len(self.store.read().pending), 1)

    def test_legacy_board_preserves_only_a_known_kiln_permission(self):
        card = Order(BOARD, 5)
        with self.store.edit() as state:
            state.order({BOARD: 5}, kiln=True, followup=[card])
        data = json.loads(self.path.read_bytes()) | {"version": 2}
        data.pop("delivery_kiln")
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.assertTrue(self.store.read().delivery_kiln)
        data["requests"][0]["source"] = "manual"
        self.path.write_text(json.dumps(data), encoding="utf-8")
        self.assertFalse(self.store.read().delivery_kiln)

    def test_dropped_card_cannot_transfer_a_pending_click_to_a_new_request(self):
        card = Order(BOARD, 5)
        with self.store.edit() as state:
            state.order({BOARD: 5}, kiln=False, followup=[card], counts={BOARD: 0})
            state.reserve_start(BOARD, 3, building="workbench", index=0)
            state.release_delivery(card)
            state.request(BOARD, 5)
        with self.store.edit() as state:
            assert state.starting is not None
            self.assertFalse(state.starting.allocations)
            state.start_slot(state.starting)
            state.credit_slots({state.slots[0].id: 3})
        self.assertEqual(self.store.read().pending[0].remaining, 5)

    def test_inconsistent_receipts_rejected_before_overwriting_a_readable_ledger(self):
        with self.store.edit() as state:
            state.request(BOARD, 3)
            state.start_slot(board_slot(2))
        original = self.path.read_bytes()
        req = state.pending[0]
        for bad in ({"missing": 1}, {req.id: 4}, {req.id: False}):
            with self.subTest(bad=bad), self.assertRaises(ValueError), self.store.edit() as state:
                state.slots[0].allocations = bad
            self.assertEqual(self.path.read_bytes(), original)
        with self.assertRaises(ValueError), self.store.edit() as state:
            state.slots[0].source = "corrupt"
        with self.assertRaises(ValueError), self.store.edit() as state:
            state.reserve_start(BOARD, 1, building="workbench", index=1)
            state.uncertain.clear()
        self.assertEqual(self.path.read_bytes(), original)

    def test_manual_discard_keeps_the_request_open_without_faking_inventory(self):
        with self.store.edit() as state:
            state.request(BOARD, 5)
            state.start_slot(board_slot(3))
            state.start_slot(board_slot(2, 1))
            first, second = state.slots
            state.mark_review({first.id})
        with self.assertRaises(ValueError), self.store.edit() as state:
            state.discard_review(second.id)
        with self.store.edit() as state:
            state.discard_review(first.id)
            self.assertEqual(state.running, {BOARD: 2})
            self.assertEqual(state.slots[0].index, 0)
            self.assertEqual(state.pending[0].done, 0)
            state.credit_slots({second.id: 2})
        self.assertEqual(self.store.read().pending[0].remaining, 3)
