"""Exercise production presets against the real host, with no game or user files."""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from src.account.context import AccountScope
from src.account.session import bind_session
from src.core.queue_plans import save_plan
from src.data.home_products import CONTINUOUS, INTERVAL_KEY, MODE_KEY, ONCE, QUEUE_KEY, TARGET
from src.home.account_ledger import ledger_for
from src.home.buildings import BuildingNavigator
from src.home.orders.board import BoardScan
from src.home.reading import HomeReadError
from src.home.terminal import Slot
from src.super_queue.model import Member, Plan
from src.super_queue.scheduler import Defer, Done
from src.tasks.home_production.navigator import ProductionStation
from src.tasks.home_production.progress import StartGuard, pending_starts
from src.tasks.home_production.queue_adapter import execute_replenish, production_plan
from src.tasks.home_production.scheduler import ProductionScheduler
from src.tasks.onetime.home_order_task import HomeOrderTask
from src.tasks.onetime.home_production_queue_task import HomeProductionQueueTask, ProductionUnavailable
from src.tasks.onetime.super_queue_task import SuperQueueTask
from src.tasks.queue_members import InvalidMember, MemberSession

A = "acc_00000000000a"
B = "acc_00000000000b"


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

    def _pick(self, plan, now=100):
        if plan:
            self.host._load(plan)
        queue = self.host.queue
        run = queue.acquire(queue.select(now), now)
        return MemberSession(self.host, queue, run)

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

    def test_group_reference_to_looping_plan_keeps_snapshot_and_runs_one_pass(self):
        self.task.config.update({MODE_KEY: CONTINUOUS, INTERVAL_KEY: 7})
        row = production_plan(self.task.config).members[0]
        self.task.config[QUEUE_KEY][0]["quantity"] = 9
        ctx = self._pick(Plan((Member("group", "mixed", children=(row,)),), production=False, repeat=False))
        self.assertEqual(execute_replenish(self.host, ctx), Done())
        self.assertEqual(self.dispatch.call_args.args[0].quantity, 4)
        self.claim.assert_not_called()
        self.assertEqual(self.task.config[QUEUE_KEY][0]["quantity"], 9)

    def test_named_route_supplement_ignores_standalone_mode_and_marks_terminal_stale(self):
        save_plan(self.plans, "route", {"queue": self.task.config[QUEUE_KEY]})
        self.task.config.update({MODE_KEY: TARGET, QUEUE_KEY: []})
        with self.store.edit() as state:
            state.snapshot({})
        row = Member("replenish", "route", options={"route_group": "g", "interval": 3600})
        ctx = self._pick(Plan((row,), production=False, repeat=False))
        self.assertEqual(execute_replenish(self.host, ctx), Done())
        self.assertEqual(self.dispatch.call_args.args[0].quantity, 4)
        self.claim.assert_not_called()
        self.assertTrue(self.store.read().stale)

    def test_fixed_target_returns_control_while_full_and_only_completes_remaining_quantity(self):
        self.task.config[MODE_KEY] = TARGET
        plan = production_plan(self.task.config)
        ctx = self._pick(plan)
        accepted = []

        def dispatch(row, station):
            accepted.append(row.quantity - row.scheduled)
            row.scheduled += 2
            self.task._progress([row]).save()

        self.dispatch.side_effect = dispatch
        visit = execute_replenish(self.host, ctx)
        self.assertIsInstance(visit, Defer)
        self.assertEqual(visit.due, 108)
        self.host.queue.apply(ctx.run, visit, 100)
        self.assertIsNone(self.host.queue.select(107))
        self.assertFalse(self.host.queue.finished)
        ctx = self._pick(None, 108)
        self.assertEqual(execute_replenish(self.host, ctx), Done())
        self.assertEqual(accepted, [4, 2])
        self.assertFalse(self.task._progress(self.task._configured_entries()).path.exists())
        self.claim.assert_called_once()

    def test_fixed_target_restore_and_reset_follow_the_session_for_the_same_rows(self):
        self.task.config[MODE_KEY] = TARGET
        (member,) = production_plan(self.task.config).members
        self.assertEqual(set(member.options), {"queue", "mode", "minutes", "standalone"})
        for account, count in (("", 1), (A, 2), (B, 3)):
            bind_session(self.executor, account)
            with self.task.use_account(AccountScope(account)):
                rows = self.task._configured_entries()
                target = self.task._progress(rows)
                self.assertFalse(target.path.exists())
                rows[0].scheduled = count
                target.save()
        self.assertEqual(self.task.current_account_id, "")
        self.task.clear_progress()
        for account, count in ((A, 2), (B, 0), ("", 1)):
            bind_session(self.executor, account)
            rows = self.task._configured_entries()
            self.task._progress(rows).restore()
            self.assertEqual(rows[0].scheduled, count)

    def test_failed_row_retry_does_not_replay_confirmed_sibling_or_harvest(self):
        self.task.config[QUEUE_KEY].append({"building": "mill", "product": "wheat_flour", "quantity": 1})
        ctx = self._pick(production_plan(self.task.config))
        products = Mock()

        def dispatch(row, station):
            products(row.product)
            if products.call_count == 2:
                raise HomeReadError("temporary OCR failure")
            row.scheduled = row.quantity

        self.dispatch.side_effect = dispatch
        with self.assertRaises(HomeReadError):
            execute_replenish(self.host, ctx)
        self.host.queue.fail(ctx.run, 100, "temporary OCR failure", retry=ctx.retry_allowed)
        ctx = self._pick(None, 105)
        self.assertEqual(execute_replenish(self.host, ctx), Done())
        self.assertEqual(products.call_args_list, [call("salt"), call("wheat_flour"), call("wheat_flour")])
        self.claim.assert_called_once()

    def test_empty_or_invalid_plan_rejected_before_game_input(self):
        for mode, interval in ((ONCE, 0), (CONTINUOUS, True), (CONTINUOUS, 1441), ("custom", 3)):
            settings = {**self.task.config, MODE_KEY: mode, INTERVAL_KEY: interval}
            if mode == ONCE:
                settings[QUEUE_KEY] = []
            with self.subTest(mode=mode, interval=interval), self.assertRaises((HomeReadError, InvalidMember)):
                production_plan(settings)
        self.claim.assert_not_called()
        self.dispatch.assert_not_called()

    def test_pending_terminal_demand_allows_independent_recipe_without_credit(self):
        with self.store.edit() as state:
            state.request(350000, 1)
        ctx = self._pick(production_plan(self.task.config))
        self.assertEqual(execute_replenish(self.host, ctx), Done())
        self.claim.assert_called_once_with(self.task)
        self.dispatch.assert_called_once()
        self.assertEqual(self.dispatch.call_args.args[0].product, "salt")
        self.assertEqual(self.store.read().pending[0].remaining, 1)

    def test_terminal_wave_skips_global_collection_and_only_visits_unrelated_buildings(self):
        with self.store.edit() as state:
            state.request(350000, 3)
            state.start_slot(Slot("workbench", 1, 350000, 3, 100, 0))
        before = self.store.path.read_bytes()
        self.task.config[QUEUE_KEY].insert(0, {"building": "workbench", "product": "softwood_board", "quantity": 5})
        ctx = self._pick(production_plan(self.task.config))
        result = execute_replenish(self.host, ctx)
        self.assertEqual(result.result, "pending")
        self.claim.assert_not_called()
        self.discover.assert_called_once_with(("mill",))
        self.dispatch.assert_called_once()
        self.assertEqual(self.dispatch.call_args.args[0].product, "salt")
        self.assertEqual(self.task.production_progress[0][-1], result.detail)
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_reserved_ingredient_blocks_only_dependent_row_and_keeps_fixed_target_progress(self):
        with self.store.edit() as state:
            state.delivery[350000] = 3
        self.task.config[MODE_KEY] = TARGET
        self.task.config[QUEUE_KEY].insert(0, {"building": "workbench", "product": "chick_woodcarving", "quantity": 2})
        original = self.task._configured_entries()
        original[0].scheduled = 1
        progress = self.task._progress(original)
        progress.save()

        def finish_salt(row, station):
            self.assertEqual(row.product, "salt")
            row.scheduled = row.quantity
            original[1] = row
            self.task._progress(original).save()

        self.dispatch.side_effect = finish_salt
        ctx = self._pick(production_plan(self.task.config))
        result = execute_replenish(self.host, ctx)
        self.assertEqual(result.result, "pending")
        self.assertIn("预留", result.detail)
        self.assertTrue(progress.path.exists())
        self.assertEqual(self.store.read().delivery, {350000: 3})
        self.assertEqual(self.task.production_progress[0][1], "1 / 2")
        with self.store.edit() as state:
            state.delivery.clear()
        self.discover.return_value = {"workbench": [ProductionStation("workbench", 1)]}
        self.dispatch.reset_mock()

        def finish_carving(row, station):
            self.assertEqual(row.product, "chick_woodcarving")
            self.assertEqual(row.quantity - row.scheduled, 1)
            row.scheduled += 1

        self.dispatch.side_effect = finish_carving
        ctx = self._pick(production_plan(self.task.config))
        self.assertEqual(execute_replenish(self.host, ctx), Done())
        self.dispatch.assert_called_once()
        self.assertFalse(progress.path.exists())

    def test_blocked_loop_returns_without_retries_or_game_input(self):
        with self.store.edit() as state:
            state.snapshot({353006: 3})
            state.request(353006, 5)
        before = self.store.path.read_bytes()
        self.task.config[MODE_KEY] = CONTINUOUS
        ctx = self._pick(production_plan(self.task.config))
        result = execute_replenish(self.host, ctx)
        self.assertEqual(result.result, "pending")
        self.claim.assert_not_called()
        self.discover.assert_not_called()
        self.ui_ensure.assert_not_called()
        self.dispatch.assert_not_called()
        self.assertEqual(self.store.path.read_bytes(), before)

    def test_unconfirmed_non_target_click_survives_restart_and_blocks_conflicting_visits_only(self):
        guard = StartGuard("")
        guard.reserve(ProductionStation("mill", 2), self.task._configured_entries()[0], 2, 4)
        ctx = self._pick(production_plan(self.task.config))
        self.assertEqual(execute_replenish(self.host, ctx).result, "pending")
        self.dispatch.assert_not_called()
        self.claim.assert_not_called()
        self.task.config[QUEUE_KEY].append({"building": "workbench", "product": "softwood_board", "quantity": 1})
        self.discover.return_value = {"workbench": [ProductionStation("workbench", 1)]}
        ctx = self._pick(production_plan(self.task.config))
        self.assertEqual(execute_replenish(self.host, ctx).result, "pending")
        self.claim.assert_not_called()
        self.discover.assert_called_once_with(("workbench",))
        self.dispatch.assert_called_once()
        self.assertEqual(self.dispatch.call_args.args[0].product, "softwood_board")
        self.assertEqual(pending_starts(""), [guard.pending])

    def test_queue_rechecks_ledger_owner_before_harvest(self):
        ctx = self._pick(production_plan(self.task.config))
        other = ledger_for(B)
        with other.edit() as state:
            state.snapshot({350000: 40})
        before = other.path.read_bytes()
        with (
            patch("src.tasks.onetime.home_production_queue_task.home_store_for", return_value=other),
            self.assertRaisesRegex(ProductionUnavailable, "归属"),
        ):
            execute_replenish(self.host, ctx)
        self.claim.assert_not_called()
        self.dispatch.assert_not_called()
        self.assertEqual(other.path.read_bytes(), before)

    def test_switched_daily_uses_its_own_ledger_without_touching_another_account(self):
        save_plan(self.plans, "daily", {"queue": self.task.config[QUEUE_KEY]})
        other = ledger_for(B)
        with other.edit() as state:
            state.snapshot({350000: 40})
        before = other.path.read_bytes()
        daily = ledger_for(A)
        with daily.edit() as state:
            state.snapshot({350000: 3})
        bind_session(self.executor, A)
        with self.task.use_account(AccountScope(A)):
            self.task.run_plan("daily", shared_visit=True)
        self.dispatch.assert_called_once()
        self.assertTrue(daily.read().stale)
        self.assertEqual(other.path.read_bytes(), before)

    def test_named_daily_uses_captured_rows_even_if_plan_file_disappears(self):
        self.task.run_plan("original", shared_visit=True, rows=self.task.config[QUEUE_KEY])
        self.assertEqual(self.dispatch.call_args.args[0].quantity, 4)
        self.ui_ensure.assert_not_called()
        self.claim.assert_not_called()
