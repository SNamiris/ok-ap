"""Terminal views and queued inventory requests keep distinct account identities."""

import json
import unittest
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok.ui.qt.kit.dialogs import Dialog
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication

from src.account import store as accounts
from src.account.session import bind_session
from src.gui.home_item_grid import KEY
from src.gui.home_terminal_tab import HomeTerminalTab
from src.home.account_ledger import ledger_for
from src.home.terminal import Rule
from src.tasks.account_session import QueueEnvironment
from src.tasks.onetime.home_inventory_task import HomeInventoryTask, HomeProductionTask

A = "acc_00000000000a"
B = "acc_00000000000b"
BOARD = 350000


class TerminalBindingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["terminal-binding", "-platform", "offscreen"])

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.home = root / "home"
        self.registry = root / "accounts.json"
        self.registry.write_text(
            json.dumps({"account_registry": {A: {"username": "first"}, B: {"username": "second"}}}),
            encoding="utf-8",
        )
        self.enterContext(patch.object(accounts, "_STORE_PATH", str(self.registry)))
        self.enterContext(patch("src.home.account_ledger.HOME_LEDGER_DIR", self.home))
        self.enterContext(patch("src.tasks.home_production.progress.PRODUCTION_PROGRESS_DIR", root / "progress"))
        self.enterContext(patch("src.gui.home_terminal_tab.start_pending", return_value=False))
        self.executor = Mock(executor=None, current_task=None, current_job=None, exclusive_owner=None)
        bind_session(self.executor, A)
        self.inventory = HomeInventoryTask(self.executor, SimpleNamespace(tr=str))
        self.production = HomeProductionTask(self.executor, SimpleNamespace(tr=str))
        self.executor.onetime_tasks = [self.inventory, self.production]
        self.executor.get_task_by_class.side_effect = {type(t): t for t in self.executor.onetime_tasks}.__getitem__
        self.start = self.enterContext(patch("src.gui.home_terminal_tab.start_task", side_effect=self._start))

    @staticmethod
    def _start(task, tab):
        task.running = True

    def open_terminal(self):
        self.tab = HomeTerminalTab()
        self.tab.executor = self.executor
        self.tab.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.addCleanup(self.close_terminal)
        self.tab._tick(force=True)

    def close_terminal(self):
        self.tab.timer.stop()
        self.tab.close()
        self.tab.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def select(self, account):
        box = self.tab.account_picker
        index = box.findData(account) if account is not None else 0
        self.assertGreaterEqual(index, 0)
        box.setCurrentIndex(index)

    def grid_count(self):
        grid = self.tab.grid
        item = next(grid.item(i) for i in range(grid.count()) if grid.item(i).data(KEY) == BOARD)
        return item.data(KEY + 1)[0]

    def test_follow_and_pin_refresh_even_when_inventory_timestamps_match(self):
        for owner, count in ((A, 2), (B, 5), ("", 7)):
            with ledger_for(owner).edit(account=owner) as state:
                state.snapshot({BOARD: count})
                state.updated = 100
                state.rules[BOARD] = Rule(count, 1)
        self.open_terminal()
        self.assertEqual(self.grid_count(), 2)
        self.assertEqual(self.tab.execution_label.text(), "first")
        bind_session(self.executor, B)
        self.tab._tick()
        self.assertEqual(self.grid_count(), 5)
        self.assertEqual(self.tab.execution_label.text(), "second")
        self.select(A)
        self.assertIs(self.tab.store, ledger_for(A))
        self.assertEqual(self.grid_count(), 2)
        self.assertFalse(self.tab.refresh.isEnabled())
        self.assertFalse(self.tab.check_rules.isEnabled())
        self.tab._launch(True)
        self.tab._launch(False)
        self.start.assert_not_called()
        self.select("")
        self.assertEqual(self.grid_count(), 7)
        self.select(None)
        self.assertEqual(self.grid_count(), 5)
        self.assertTrue(self.tab.refresh.isEnabled())
        self.assertTrue(self.tab.check_rules.isEnabled())

    def test_inventory_completion_writes_to_the_launch_store_while_viewing_another_account(self):
        self.open_terminal()
        original = ledger_for(A)
        self.tab._launch(True)
        self.assertIs(self.inventory.requested_store, original)

        def scan():
            self.select(B)
            self.assertEqual(self.tab.state.account, B)
            return Counter({BOARD: 11})

        with patch("src.home.scheduler.claim_home"), patch("src.home.scheduler.HomeInventory.scan", side_effect=scan):
            self.inventory.run()
        self.inventory.running = False
        self.tab._tick()
        self.assertEqual(original.read().stock, {BOARD: 11})
        self.assertFalse(ledger_for(B).path.exists())
        self.assertEqual(self.tab.state.account, B)
        self.assertIsNone(self.inventory.requested_store)
        self.select(None)
        self.assertEqual(self.grid_count(), 11)

    def test_running_plan_displays_the_execution_store_and_follows_session_after_exit(self):
        bind_session(self.executor, B)
        self.open_terminal()
        bound = ledger_for(B, root=self.home / "execution")
        with bound.edit() as state:
            state.snapshot({BOARD: 6})
        owner = SimpleNamespace(executor=self.executor, active_store=bound)
        host = SimpleNamespace(environment=QueueEnvironment.current(owner))
        self.executor.onetime_tasks.append(host)
        self.tab._tick()
        self.assertEqual(self.tab.execution_label.text(), "second")
        self.assertIs(self.tab.store, bound)
        self.assertEqual(self.grid_count(), 6)
        self.assertFalse(ledger_for(B).path.exists())
        self.select(A)
        self.assertIs(self.tab.store, ledger_for(A))
        self.select(None)
        self.assertIs(self.tab.store, bound)
        host.environment = None
        bind_session(self.executor, "")
        self.tab._tick()
        self.assertEqual(self.tab.state.account, "")
        self.assertEqual(self.tab.execution_label.text(), "本机会话")

    def test_deleted_selection_disables_edits_without_retargeting_to_the_session(self):
        self.open_terminal()
        self.select(B)
        reviewed = self.tab.state
        self.registry.write_text(json.dumps({"account_registry": {A: {"username": "first"}}}), encoding="utf-8")
        self.tab._tick()
        self.assertFalse(self.tab.pages.isEnabled())
        self.tab._submit(BOARD, 1, reviewed)
        self.assertFalse(ledger_for(A).path.exists())
        self.select(None)
        self.assertTrue(self.tab.pages.isEnabled())
        self.assertEqual(self.tab.state.account, A)

    def test_session_change_after_launch_rejects_the_request_before_input(self):
        self.open_terminal()
        for refresh, task in ((True, self.inventory), (False, self.production)):
            with self.subTest(refresh=refresh):
                bind_session(self.executor, A)
                self.tab._tick()
                self.tab._launch(refresh)
                self.assertIs(task.requested_store, ledger_for(A))
                bind_session(self.executor, B)
                with patch("src.home.scheduler.claim_home") as claim, self.assertRaisesRegex(ValueError, "归属"):
                    task.run()
                claim.assert_not_called()
                self.assertIsNone(task.requested_store)
                task.running = False
                self.tab._tick()
                self.assertFalse(ledger_for(A).path.exists())
                self.assertFalse(ledger_for(B).path.exists())

    def test_open_rule_dialog_cannot_write_to_the_next_session(self):
        for owner in (A, B):
            with ledger_for(owner).edit() as state:
                state.rules[BOARD] = Rule(1, 2)
        self.open_terminal()
        before = [ledger_for(key).path.read_bytes() for key in (A, B)]

        def change_account():
            bind_session(self.executor, B)
            self.tab._tick()
            return True

        with patch.object(Dialog, "exec", side_effect=change_account):
            self.tab._rule_dialog(BOARD)
        self.assertIn("重新核对", self.tab.message.text())
        self.assertEqual(before, [ledger_for(key).path.read_bytes() for key in (A, B)])

    def test_corrupt_selected_ledger_disables_edits_without_affecting_other_views(self):
        with ledger_for(A).edit() as state:
            state.snapshot({BOARD: 9})
        other = ledger_for(B)
        other.path.parent.mkdir(parents=True)
        other.path.write_bytes(b"broken")
        self.open_terminal()
        self.select(B)
        self.assertFalse(self.tab.pages.isEnabled())
        self.assertFalse(self.tab.refresh.isEnabled())
        self.tab._launch(True)
        self.start.assert_not_called()
        self.assertEqual(other.path.read_bytes(), b"broken")
        self.select(None)
        self.assertTrue(self.tab.pages.isEnabled())
        self.assertEqual(self.grid_count(), 9)

    def test_removed_execution_account_does_not_redirect_an_open_view_to_local(self):
        self.open_terminal()
        reviewed = self.tab.state
        self.registry.write_text(json.dumps({"account_registry": {B: {"username": "second"}}}), encoding="utf-8")
        self.tab._tick()
        self.assertFalse(self.tab.pages.isEnabled())
        self.tab._submit(BOARD, 1, reviewed)
        self.assertFalse(self.home.exists())
        bind_session(self.executor, "")
        self.tab._tick()
        self.assertTrue(self.tab.pages.isEnabled())
        self.assertEqual(self.tab.state.account, "")
