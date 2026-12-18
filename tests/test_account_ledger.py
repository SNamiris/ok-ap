"""Account-bound terminal files and receipts, with no game or real user data."""

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.home.account_ledger import ledger_for
from src.home.planner import Order
from src.home.terminal import LedgerConflictError, Rule, TerminalState, TerminalStore

A, B = "acc_00000000000a", "acc_00000000000b"
WOOD, BOARD, SWORD = 300000, 350000, 50016


class AccountLedgerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "home"
        self.enterContext(patch("src.home.account_ledger.HOME_LEDGER_DIR", self.root))

    def test_empty_reads_share_stores_without_creating_files(self):
        first = ledger_for(A)
        local = ledger_for("")
        self.assertIs(first, ledger_for(A, root=self.root))
        self.assertIsNot(first, ledger_for(A, root=self.root.parent / "different"))
        self.assertEqual(first.path, self.root / "accounts" / A / "terminal.json")
        self.assertEqual(local.path, self.root / "local" / "terminal.json")
        self.assertEqual(first.read(), TerminalState(account=A))
        self.assertEqual(local.read(), TerminalState())
        self.assertFalse(self.root.exists())

    def test_display_names_and_paths_cannot_select_a_ledger(self):
        for key in ("first", "本地标签", " acc_00000000000a", "acc_1", "../other", r"a\b", "C:home"):
            with self.subTest(key=key), self.assertRaises(ValueError):
                ledger_for(key)
        self.assertFalse(self.root.exists())

    def test_only_selected_account_file_is_read_or_written(self):
        self.root.mkdir()
        unrelated = self.root / "terminal.json"
        unrelated.write_bytes(b"untouched")
        store = ledger_for(A)
        self.assertEqual(store.read(), TerminalState(account=A))
        with store.edit() as state:
            state.request(BOARD, 3)
        self.assertEqual(unrelated.read_bytes(), b"untouched")
        self.assertEqual({p for p in self.root.rglob("*") if p.is_file()}, {unrelated, store.path})
        self.assertFalse(ledger_for(B).path.exists() or ledger_for("").path.exists())

    def test_accounts_and_local_session_keep_separate_stock_rules_and_receipts(self):
        for account, n in ((A, 2), (B, 3), ("", 4)):
            with ledger_for(account).edit(account=account) as state:
                state.snapshot({WOOD: n * 10})
                state.rules[BOARD] = Rule(n, n + 1)
                state.queue_order("same member", BOARD, n + 2)
                state.request_equipment(SWORD, n)
                state.start_slot(state.reserve_start(BOARD, n, building="workbench", index=0))
        for account, n in ((A, 2), (B, 3), ("", 4)):
            with self.subTest(account=account):
                state = TerminalStore(ledger_for(account).path, owner=account).read()
                self.assertEqual(state.stock, {WOOD: n * 10})
                self.assertEqual(state.rules, {BOARD: Rule(n, n + 1)})
                self.assertEqual(state.running, {BOARD: n})
                self.assertEqual(state.slots[0].allocations, {state.requests[0].id: n})
                self.assertEqual(state.equip_requests[0].quantity, n)
                self.assertEqual(state.handoff_blocked, not account)

    def test_store_rechecks_owner_before_and_after_edit(self):
        store = ledger_for(A)
        with self.assertRaises(LedgerConflictError), store.edit(account=B):
            self.fail("A different account must not open the transaction")
        self.assertFalse(self.root.exists())
        with self.assertRaises(LedgerConflictError), store.edit() as state:
            state.account = B
        self.assertFalse(store.path.exists())
        with TerminalStore(store.path, owner=B).edit() as state:
            state.snapshot({WOOD: 17})
        original = store.path.read_bytes()
        with self.assertRaises(LedgerConflictError):
            store.read()
        with self.assertRaises(LedgerConflictError), store.edit():
            self.fail("The stored owner does not match")
        self.assertEqual(store.path.read_bytes(), original)

    def test_lookup_of_an_open_store_does_not_probe_a_file_being_replaced(self):
        store = ledger_for(A)
        with store.edit() as state, patch.object(Path, "is_junction", side_effect=AssertionError("concurrent probe")):
            state.request(BOARD, 2)
            self.assertIs(ledger_for(A), store)
        self.assertEqual(store.read().pending[0].quantity, 2)

    def test_concurrent_edits_do_not_lose_updates(self):
        def increment(account):
            with ledger_for(account).edit(account=account) as state:
                state.stock[WOOD] += 1

        with ThreadPoolExecutor(4) as pool:
            list(pool.map(increment, [A, B, A, ""] * 3))
        self.assertEqual([ledger_for(k).read().stock[WOOD] for k in (A, B, "")], [6, 3, 3])

    def test_edit_on_one_account_does_not_lock_another(self):
        with ledger_for(A).edit() as first, ledger_for(B).edit() as second:
            first.request(BOARD, 2)
            second.request(BOARD, 3)
        self.assertEqual([ledger_for(k).read().pending[0].quantity for k in (A, B)], [2, 3])

    def test_external_change_during_edit_is_never_overwritten(self):
        store = ledger_for(A)
        with store.edit() as state:
            state.request(BOARD, 1)
        external = TerminalStore._encode(TerminalState(account=B))
        with self.assertRaises(LedgerConflictError), store.edit() as state:
            state.request(BOARD, 2)
            store.path.write_bytes(external)
        self.assertEqual(store.path.read_bytes(), external)

    def test_invalid_file_cannot_change_another_ledger(self):
        store = ledger_for(A)
        with store.edit() as state:
            state.request(BOARD, 3)
            state.start_slot(state.reserve_start(BOARD, 2, building="workbench", index=0))
        raw = store.path.read_bytes()
        invalid = [raw.replace(b'"account":', b'"account":"","account":', 1)]
        for key in ("requests", "slots"):
            data = json.loads(raw)
            del data[key][0]["id"]
            invalid.append(json.dumps(data).encode())
        for version in (1, 2):
            invalid.append(json.dumps(json.loads(raw) | {"version": version}).encode())
        for index, content in enumerate(invalid):
            with self.subTest(index=index):
                store.path.write_bytes(content)
                with self.assertRaises(ValueError), store.edit():
                    self.fail("Invalid ledger must remain intact")
                self.assertEqual(store.path.read_bytes(), content)
                with ledger_for(B).edit() as state:
                    state.stock[WOOD] += 1
        self.assertEqual(ledger_for(B).read().stock[WOOD], len(invalid))
        self.assertEqual(list(store.path.parent.iterdir()), [store.path])

    def test_unconfirmed_start_survives_reopen_and_blocks_handoff_until_reviewed(self):
        first = ledger_for(A)
        with first.edit() as state:
            state.request(BOARD, 3)
            slot = state.reserve_start(BOARD, 2, building="workbench", index=0)
        reopened = TerminalStore(first.path, owner=A)
        self.assertTrue(reopened.read().handoff_blocked)
        self.assertFalse(ledger_for(B).read().unsettled)
        with reopened.edit() as state:
            self.assertEqual(state.starting, slot)
            state.start_slot(slot)
        self.assertFalse(first.read().handoff_blocked)
        with first.edit() as state:
            state.mark_review([slot.id])
        self.assertTrue(reopened.read().handoff_blocked)
        with reopened.edit() as state:
            state.credit_slots({slot.id: 2})
        self.assertEqual(first.read().pending[0].remaining, 1)
        self.assertFalse(first.read().handoff_blocked)

    def test_delivery_and_forge_review_block_handoff(self):
        state = TerminalState(account=A)
        state.order({BOARD: 3}, kiln=False, followup=[Order(BOARD, 3)])
        self.assertTrue(state.handoff_blocked)
        state.confirm_delivery(Order(BOARD, 3))
        self.assertFalse(state.handoff_blocked)
        state.request_equipment(SWORD, 1)
        state.equip_requests[0].status = "批次待核对"
        self.assertTrue(state.handoff_blocked)
