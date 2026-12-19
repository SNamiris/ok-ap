import unittest
from collections import Counter
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtWidgets import QApplication

from src.data.home_orders import BACKPACK_ITEMS, ITEM_RECIPES
from src.gui.home_terminal_tab import HomeTerminalTab
from src.home.orders.board import BoardScan
from src.home.planner import Order
from src.home.production import BatchUnconfirmed
from src.home.reading import HomeReadError
from src.home.scheduler import TerminalRunner
from src.home.terminal import (
    Rule,
    TerminalStore,
)
from src.home.workshop import Running
from src.super_queue.scheduler import Defer, Done
from src.tasks.onetime.home_inventory_task import HomeInventoryTask
from src.tasks.onetime.home_order_task import HomeOrderTask
from tests.test_super_queue_host import QueueFixture

WOOD, BOARD, CARVING = 300000, 350000, 1200001
STONE, BRICK = 301000, 351000


class TerminalStartTests(QueueFixture):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication(["terminal-start", "-platform", "offscreen"])

    def test_terminal_refresh_runs_a_full_scan_despite_the_old_rule_only_setting(self):
        task = HomeInventoryTask(self.executor, self.app)
        task.ensure_main = Mock()
        task.active_time = self.host.active_time
        task.config = {"仅检查补货规则": True}
        self.executor.onetime_tasks.append(task)
        self.executor.get_task_by_class.side_effect = {type(t): t for t in self.executor.onetime_tasks}.__getitem__
        self.enterContext(patch("src.gui.home_terminal_tab.start_pending", return_value=False))

        def start(owner, tab):
            self.executor.current_task = owner
            owner.running = True

        launch = self.enterContext(patch("src.gui.home_terminal_tab.start_task", side_effect=start))
        claim = self.enterContext(patch("src.home.scheduler.claim_home"))
        bag = self.enterContext(patch("src.home.scheduler.HomeInventory")).return_value
        bag.scan.return_value = Counter({WOOD: 42})
        self.enterContext(patch("src.tasks.onetime.home_inventory_task.pending_conflicts", return_value=(set(), set())))
        tab = HomeTerminalTab()
        try:
            tab.executor = self.executor
            tab.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
            tab.show()
            tab.tabs.set_current("inventory")
            tab.refresh.click()
            launch.assert_called_once_with(task, tab)
            try:
                self.assertTrue(task.run())
            finally:
                task.running = False
                self.executor.current_task = None
                tab.timer.timeout.emit()
            self.assertIsNone(task.requested_store)
            self.assertFalse(tab.stop.isVisible())
            claim.assert_called_once_with(task)
            bag.scan.assert_called_once_with()
            self.assertEqual(self.home.read().stock, {WOOD: 42})
            self.assertEqual(task.config, {"仅检查补货规则": True})
            with self.assertRaisesRegex(ValueError, "家园终端"):
                task.run()
        finally:
            tab.timer.stop()
            tab.close()
            tab.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def test_production_requests_connection_only_for_an_idle_matching_session(self):
        self.executor.device_manager.capture_method = None
        with self.home.edit() as state:
            state.request(BOARD, 1)
        self.enterContext(patch("src.gui.home_terminal_tab.start_pending", return_value=False))
        start = self.enterContext(patch("src.gui.home_terminal_tab.start_task"))
        tab = HomeTerminalTab()
        try:
            tab.executor = self.executor
            tab.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
            tab.show()
            tab.tabs.set_current("details")
            self.assertTrue(tab.continue_button.isEnabled())
            # A task or account can change between the last UI refresh and the click.
            with patch.object(self.executor, "current_task", self.child):
                tab.continue_button.click()
            with patch("src.gui.home_terminal_tab.session_account", return_value="other"):
                tab.continue_button.click()
            start.assert_not_called()
            self.assertIsNone(self.production.requested_store)

            tab.continue_button.click()
            start.assert_called_once_with(self.production, tab)
        finally:
            tab.timer.stop()
            tab.close()
            tab.deleteLater()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


class RunnerTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = TerminalStore(Path(temp.name) / "state.json")
        self.task = Mock(config={}, tr=str, current_account_id="")
        self.task.loop.side_effect = lambda *a, **k: range(100)
        self.task.active_time.return_value = 1.0
        self.runner = TerminalRunner(self.task, self.store)
        self.claim = self.enterContext(patch("src.home.scheduler.claim_home"))
        self.enterContext(patch("src.tasks.onetime.home_order_task.pending_conflicts", return_value=(set(), set())))
        self.live = Counter()
        self.work = {}
        inventory = self.enterContext(patch("src.home.scheduler.HomeInventory")).return_value
        self.scan = inventory.scan
        self.read_counts = inventory.read_counts
        self.read_counts.side_effect = self._counts
        self.recipe_counts = self.enterContext(
            patch("src.home.scheduler.read_recipe_counts", side_effect=lambda panel, recipe, keys: self._counts(keys))
        )
        self.worker = Mock(idle_slot=0)
        self.worker.remaining.return_value = 0
        self.worker.enqueue.side_effect = self._enqueue
        self.worker.matches_slots.return_value = True
        self.worker.collect_ready.side_effect = self._collect
        self.runner._open = Mock(side_effect=self._open)
        self.nav = Mock(MAX_SCROLLS=1)
        self.nav.numbered_cards.return_value = [(1, Mock())]
        self.runner.nav = self.nav
        self.started = []

    def _counts(self, keys):
        self.assertTrue(set(keys) < BACKPACK_ITEMS.keys())
        self.assertTrue(keys)
        return Counter({key: self.live[key] for key in keys})

    def _open(self, building, *, location=None):
        self.worker.building = building
        return self.worker

    def _enqueue(self, job, before_start):
        queue = self.work.setdefault(self.worker.building, [])
        if len(queue) == 4:
            return None
        self.worker.idle_slot = len(queue)
        job = replace(job, quantity=min(3, job.quantity))
        before_start(job.quantity)
        starting = self.store.read().starting
        assert starting is not None
        self.assertEqual(starting.index, self.worker.idle_slot)
        self.assertEqual(starting.building, self.worker.building.value)
        for item, count in job.inputs:
            self.live[item] -= count * job.quantity
            self.assertGreaterEqual(self.live[item], 0)
        queue.append((job.item, job.quantity))
        self.started.append((job.item, job.quantity))
        return Running(job, self.worker.idle_slot, 0.0)

    def _collect(self, rows):
        queue = self.work.pop(self.worker.building)
        slots = [s for s in self.store.read().slots if s.building == self.worker.building.value]
        self.assertEqual([(s.item, s.quantity) for s in slots], queue)
        self.assertTrue(all(s.review for s in slots))
        self.assertEqual(
            [(r.slot, r.batch.item, r.batch.quantity) for r in rows], [(i, *v) for i, v in enumerate(queue)]
        )
        for item, quantity in queue:
            self.live[item] += quantity
        return {row.slot: row.batch.quantity for row in rows}

    def test_dependent_waves_merge_parallel_outputs_and_capped_batches(self):
        self.live.update({WOOD: 15, STONE: 6})
        with self.store.edit() as state:
            state.snapshot(self.live)
            state.request(CARVING, 1)
            state.request(BRICK, 2)
        self.worker.remaining.side_effect = [1, 0, 0, 0, 0]
        self.runner.run()
        self.assertCountEqual(self.started[:3], [(BOARD, 3), (BOARD, 2), (BRICK, 2)])
        self.assertEqual(self.started[3:], [(CARVING, 1)])
        self.claim.assert_not_called()
        self.scan.assert_not_called()
        self.read_counts.assert_not_called()
        self.assertEqual(+self.live, {CARVING: 1, BRICK: 2})
        result = self.store.read()
        self.assertFalse(result.pending)
        self.assertFalse(result.running)
        self.assertEqual(result.stock, {WOOD: 15, STONE: 6})
        self.assertFalse(result.delta)
        self.assertTrue(result.stale)

    def test_manual_refresh_collects_before_one_scan_and_applies_rules(self):
        with self.store.edit() as state:
            state.snapshot({BOARD: 51})
            state.rules[BOARD] = Rule(50, 1)
        events = []
        self.claim.side_effect = lambda task: events.append("claim")

        def scan():
            events.append("scan")
            return Counter({WOOD: 3}) if len(events) == 2 else Counter({BOARD: 1})

        self.scan.side_effect = scan
        self.runner.refresh()
        self.assertEqual(events, ["claim", "scan"])
        self.assertFalse(self.started)
        self.assertEqual(self.store.read().pending[0].item, BOARD)
        self.assertEqual(self.store.read().rules[BOARD], Rule(50, 1))

    def test_unconfirmed_click_survives_restart_and_never_fakes_credit(self):
        self.live[WOOD] = 9
        with self.store.edit() as state:
            state.snapshot(self.live)
            state.request(BOARD, 3)

        def fail(job, before_start):
            self._enqueue(job, before_start)
            raise BatchUnconfirmed()

        self.worker.enqueue.side_effect = fail
        with self.assertRaises(BatchUnconfirmed):
            self.runner.run()
        state = self.store.read()
        self.assertEqual(state.stock, {WOOD: 9})
        self.assertEqual(state.uncertain, {BOARD: 3})
        self.assertIsNotNone(state.starting)
        self.runner = TerminalRunner(self.task, TerminalStore(self.store.path))
        self.runner.nav = self.nav
        self.runner._open = Mock(side_effect=self._open)
        self.scan.return_value = Counter({BOARD: 3})
        with self.assertRaises(HomeReadError):
            self.runner.run(refresh=True)
        self.scan.assert_not_called()
        self.worker.matches_slots.return_value = False
        with self.assertRaises(HomeReadError):
            self.runner.run()
        self.assertEqual(self.store.read(), state)
        self.worker.enqueue.assert_called_once()
        self.worker.matches_slots.return_value = True
        self.runner.run()
        self.assertFalse(self.store.read().unsettled)
        self.assertEqual(self.live[BOARD], 3)
        self.worker.collect_ready.assert_called_once()
        self.worker.enqueue.assert_called_once()

    def test_failed_scan_preserves_last_good_counts(self):
        with self.store.edit() as state:
            state.snapshot({WOOD: 18})
        self.scan.side_effect = HomeReadError()
        with self.assertRaises(HomeReadError):
            self.runner.run(refresh=True)
        self.assertEqual(self.store.read().stock, {WOOD: 18})
        self.assertTrue(self.store.read().stale)

    def _manual_order_run(self):
        self.task.queue_context = SimpleNamespace(
            host=SimpleNamespace(home_store=self.store, preset_owner=self.task),
            checkpoint={},
            progress=Mock(),
            should_yield=lambda: False,
            retry_allowed=True,
        )
        self.enterContext(patch("src.tasks.onetime.home_order_task.claim_home"))
        self.enterContext(patch("src.tasks.onetime.home_order_task.TerminalRunner", return_value=self.runner))
        return self.enterContext(patch("src.tasks.onetime.home_order_task.OrderBoard")).return_value

    def test_manual_order_defers_then_only_delivers_its_own_reservation(self):
        board = self._manual_order_run()
        needed = Order(BRICK, 70)
        with self.store.edit() as state:
            state.request(BOARD, 3)
            state.request(BRICK, 8)
        self.live.update({BRICK: 69, STONE: 30, WOOD: 9})
        board.scan.return_value = BoardScan([needed], 1, {BRICK: 69})
        result = HomeOrderTask.run(self.task)
        self.assertIsInstance(result, Defer)
        self.assertEqual(result.checkpoint["board_followup"], [needed])
        self.assertEqual(result.due, self.store.read().next_check)
        self.assertEqual(self.started, [(BRICK, 1)])
        self.task.sleep.assert_not_called()

        def deliver(*, planned, on_delivery, recheck):
            self.assertTrue(recheck)
            self.assertEqual(planned, [needed])
            self.assertEqual(self.live[BRICK], 70)
            on_delivery(needed)
            return BoardScan([], 1)

        board.scan.side_effect = deliver
        with patch("src.home.scheduler.time.time", return_value=result.due + 1):
            self.assertEqual(HomeOrderTask.run(self.task), Done())
        self.assertEqual(board.scan.call_count, 2)
        self.assertEqual(self.started, [(BRICK, 1)])
        self.recipe_counts.assert_called_once_with(self.worker.panel, ITEM_RECIPES[BRICK], {STONE})
        self.scan.assert_not_called()
        final = self.store.read()
        self.assertFalse(final.delivery_orders or final.delivery or final.running)
        self.assertEqual([(r.item, r.remaining) for r in final.pending], [(BOARD, 3), (BRICK, 7)])
        self.task.info_set.assert_called_with("已提交订单", 2)

    def test_manual_board_reports_unfulfillable_card_without_waiting(self):
        board = self._manual_order_run()
        board.scan.return_value = BoardScan([Order(BRICK, 70)], 0, {BRICK: 0})
        self.assertEqual(HomeOrderTask.run(self.task).result, "materials")
        self.assertFalse(self.started)
        self.scan.assert_not_called()
