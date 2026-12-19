"""Exercise production presets against the real host, with no game or user files."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.data.home_products import QUEUE_KEY
from src.home.account_ledger import ledger_for
from src.home.buildings import BuildingNavigator
from src.home.orders.board import BoardScan
from src.tasks.home_production.navigator import ProductionStation
from src.tasks.home_production.scheduler import ProductionScheduler
from src.tasks.onetime.home_order_task import HomeOrderTask
from src.tasks.onetime.home_production_queue_task import HomeProductionQueueTask
from src.tasks.onetime.super_queue_task import SuperQueueTask


class ProductionAdapterTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("src.account.store._STORE_PATH", str(root / "accounts.json")))
        self.enterContext(patch("src.home.account_ledger.HOME_LEDGER_DIR", root / "home"))
        self.plans = root / "plans.json"
        self.store = ledger_for("")
        self.assertTrue(self.store.path.is_relative_to(root))
        self.enterContext(patch("src.super_queue.store.QUEUE_TIMING_FILE", root / "timing.json"))
        self.enterContext(patch("src.super_queue.store.PRODUCTION_PLANS_FILE", self.plans))
        self.enterContext(patch("src.tasks.home_production.progress.PRODUCTION_PROGRESS_DIR", root / "progress"))
        self.enterContext(patch("src.tasks.onetime.home_production_queue_task.PRODUCTION_PLANS_FILE", self.plans))
        guard = self.enterContext(patch("src.tasks.onetime.super_queue_task.shiny_guard"))
        guard.blocks.return_value = guard.stopped.return_value = False
        guard.frozen.return_value = set()
        self.claim = self.enterContext(patch("src.tasks.home_production.queue_adapter.claim_home"))
        self.clock = self.enterContext(patch("src.tasks.home_production.queue_adapter.time", return_value=100))
        self.enterContext(patch.object(BuildingNavigator, "leave_list"))
        self.executor = Mock(current_task=None, current_job=None, exclusive_owner=None, paused=False, pause_start=None)
        self.executor.trigger_tasks = []
        self.app = SimpleNamespace(tr=str)
        self.task = HomeProductionQueueTask(self.executor, self.app)
        self.order = HomeOrderTask(self.executor, self.app)
        self.host = SuperQueueTask(self.executor, self.app)
        self.executor.onetime_tasks = [self.task, self.order, self.host]
        self.executor.get_task_by_class.side_effect = {type(t): t for t in self.executor.onetime_tasks}.__getitem__
        for task in self.executor.onetime_tasks:
            task.config = dict(task.default_config or {})
            task.tr = Mock(side_effect=str)
            task.info_set = Mock()
            task.ensure_main = Mock()
            task.sleep = Mock(side_effect=AssertionError("a single visit must not block the queue"))
        self.host.loop = Mock(return_value=range(4))
        self.task.config[QUEUE_KEY] = [{"building": "mill", "product": "salt", "quantity": 4}]
        self.discover = self.task._discover_stations = Mock(return_value={"mill": [ProductionStation("mill", 2)]})
        self.task.leave_building = Mock()
        self.ui_ensure = self.task.ui_ensure = Mock(return_value=True)
        self.dispatch = self.enterContext(patch.object(ProductionScheduler, "_schedule_on_station"))

    def test_page_entry_uses_one_host_one_pass_and_no_inherited_timer(self):
        self.executor.current_task = self.task
        self.task.run()
        self.claim.assert_called_once_with(self.task)
        self.dispatch.assert_called_once()
        self.assertEqual(self.dispatch.call_args.args[0].quantity, 4)
        assert self.host.snapshot is not None
        self.assertFalse(self.host.snapshot.runs)
        self.assertEqual(next(iter(self.host.snapshot.history.values())).result, "done")
        self.assertIsNone(self.host.preset_owner)
        self.assertNotIn("queue_context", vars(self.task))

    def test_order_entry_resolves_itself_once_and_does_not_launch_another_queue(self):
        self.executor.current_task = self.order
        with (
            patch("src.tasks.onetime.home_order_task.claim_home") as claim,
            patch("src.tasks.onetime.home_order_task.OrderBoard") as board,
        ):
            board.return_value.scan.return_value = BoardScan([], 1)
            self.order.run()
        claim.assert_called_once_with(self.order)
        board.return_value.scan.assert_called_once()
        assert self.host.snapshot is not None
        self.assertEqual(next(iter(self.host.snapshot.history.values())).result, "done")
        self.assertFalse(self.host.snapshot.runs)
        self.assertIsNone(self.host.preset_owner)
