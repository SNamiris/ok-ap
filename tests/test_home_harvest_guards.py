"""Cross-entry checks for the shared home harvest and scripted login boundary."""

import json
from unittest.mock import Mock, patch

from src.account.session import bind_session
from src.core import queue_plans
from src.data.home_products import AUTO_KEY, PLAN_KEY
from src.home.account_ledger import ledger_for
from src.home.reading import HomeReadError
from src.home.terminal import Slot
from src.super_queue.model import Member, Plan
from src.tasks.account_session import prepare_account_switch
from src.tasks.home_production.conflicts import pending_conflicts
from src.tasks.home_production.models import ProductionEntry
from src.tasks.home_production.navigator import ProductionStation
from src.tasks.home_production.progress import PendingStart, ProductionProgress, StartGuard, pending_starts
from src.tasks.home_production.scheduler import ProductionScheduler
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_production_queue_task import HomeProductionQueueTask
from tests.test_super_queue_host import QueueFixture

BOARD = 350000
A = "acc_00000000000a"
B = "acc_00000000000b"


class HomeHarvestGuardTests(QueueFixture):
    def setUp(self):
        super().setUp()
        self.claim = self.enterContext(patch("src.tasks.onetime.home_daily_task.claim_home", return_value=None))
        self.garden = HomeDailyTask(self.executor, self.app)
        self.garden.config = {**self.garden.default_config, "自动孵化": False}
        self.garden.tr = Mock(side_effect=str)
        self.ensure_main = self.garden.ensure_main = Mock()
        self.garden.ui_ensure = Mock(return_value=True)
        self.garden.log_warning = Mock()
        self.executor.onetime_tasks.append(self.garden)
        self.row = ProductionEntry("workbench", "softwood_board", 3)
        self.station = ProductionStation("workbench", 2)

    def test_pending_request_without_active_slots_permits_harvest_without_crediting_inventory(self):
        with self.home.edit() as state:
            state.snapshot({BOARD: 7})
            state.request(BOARD, 3)
        self.garden.claim()
        self.claim.assert_called_once_with(self.garden)
        state = self.home.read()
        self.assertTrue(state.stale)
        self.assertEqual(state.stock[BOARD], 7)
        self.assertEqual(state.pending[0].remaining, 3)

    def test_active_terminal_slot_cannot_be_claimed_through_standalone_home_daily(self):
        with self.home.edit() as state:
            state.request(BOARD, 3)
            state.start_slot(Slot("workbench", 1, BOARD, 3, 100, 0))
        before = self.home.path.read_bytes()
        self.assertIs(self.garden.claim(), False)
        with self.assertRaisesRegex(RuntimeError, "家园"):
            prepare_account_switch(self.garden, previous="", target=A)
        self.assertEqual(self.home.path.read_bytes(), before)
        self.claim.assert_not_called()

    def test_confirmed_slot_can_stay_with_its_owner_but_a_review_blocks_handoff(self):
        first = ledger_for(A)
        with first.edit() as state:
            state.request(BOARD, 3)
            state.start_slot(Slot("workbench", 1, BOARD, 3, 100, 0))
        before = first.path.read_bytes()
        prepare_account_switch(self.garden, previous=A, target=B)
        self.assertEqual(first.path.read_bytes(), before)
        with first.edit() as state:
            state.mark_review({state.slots[0].id})
        with self.assertRaisesRegex(RuntimeError, "家园"):
            prepare_account_switch(self.garden, previous=A, target=B)
        with self.assertRaisesRegex(RuntimeError, "家园"):
            prepare_account_switch(self.garden, previous=B, target=A)

    def test_production_only_daily_does_not_use_its_implicit_harvest_to_clear_a_pending_start(self):
        StartGuard("").reserve(self.station, self.row, 1, 3)
        daily = DailyTask(self.executor, self.app)
        daily.config = {**daily.default_config, "生成汇总文件": False}
        production = HomeProductionQueueTask(self.executor, self.app)
        production.config = dict(production.default_config)
        production.ensure_main = Mock()
        production.run_plan = Mock()
        self.executor.onetime_tasks.extend((daily, production))
        plans = self.root / "production.json"
        queue_plans.save_plan(plans, "day", {"queue": [{"building": "mill", "product": "salt", "quantity": 1}]})
        settings = {AUTO_KEY: True, PLAN_KEY: "day", "家园每日": False, "生成汇总文件": False}
        with patch("src.super_queue.store.PRODUCTION_PLANS_FILE", plans):
            row = Member("task", f"{DailyTask.__module__}.DailyTask", options=settings)
            self.host._load(Plan((row,), production=False, repeat=False))
            self.host._dispatch()
        self.ensure_main.assert_called_once()
        self.claim.assert_not_called()
        production.run_plan.assert_not_called()
        self.assertEqual(pending_conflicts(""), ({"workbench"}, {BOARD}))

    def test_standalone_wrong_account_fails_but_clean_switched_daily_preserves_other_ledger(self):
        first, second = ledger_for(A), ledger_for(B)
        with first.edit() as state:
            state.snapshot({BOARD: 4})
        before = first.path.read_bytes()
        with (
            patch.object(self.garden, "active_store", first, create=True),
            self.assertRaisesRegex(RuntimeError, "归属"),
        ):
            self.garden.claim()
        self.claim.assert_not_called()
        with second.edit() as state:
            state.snapshot({BOARD: 8})
        bind_session(self.executor, B)
        self.garden.claim()
        self.claim.assert_called_once_with(self.garden)
        self.assertTrue(second.read().stale)
        self.assertEqual(first.path.read_bytes(), before)

    def test_explicit_harvest_step_does_not_claim_a_pending_max_slot(self):
        StartGuard("").reserve(self.station, self.row, 2, None)
        row = Member("daily_step", "harvest")
        self.host._load(Plan((row,), production=False, repeat=False))
        queue = self.host.queue
        self.host._run_member(queue.acquire(queue.select(1), 1))
        self.claim.assert_not_called()
        self.assertEqual(queue.state.history[row.id].result, "pending")

    def test_fixed_start_is_saved_with_its_account_and_slot_in_one_progress_file(self):
        progress = ProductionProgress([self.row], A, str)
        ui = Mock(current_account_id=A, tr=str)

        def interrupt(remaining, *, attempt, before_start, **_):
            attempt.slot = 2
            before_start(remaining)
            raise HomeReadError("frame lost")

        ui._enqueue_batch.side_effect = interrupt
        scheduler = ProductionScheduler(ui, progress)
        self.assertFalse(scheduler._enqueue_on_station(self.row, self.station))
        saved = json.loads(progress.path.read_text(encoding="utf-8"))["progress"]
        self.assertEqual(set(saved), {"counts", "start"})
        self.assertEqual(saved["start"]["account"], A)
        self.assertEqual(saved["start"]["product"], "softwood_board")
        self.assertEqual(saved["start"]["quantity"], 3)
        self.assertEqual(saved["start"]["index"], 2)
        self.assertEqual(saved["start"]["number"], 2)
        self.assertFalse(pending_starts())
        self.assertEqual(pending_conflicts(B), (set(), set()))
        self.assertEqual(pending_conflicts(A), ({"workbench"}, {BOARD}))
        with self.assertRaisesRegex(RuntimeError, "冲突"):
            prepare_account_switch(self.garden, previous="", target=A)
        progress.clear()
        self.assertEqual(pending_conflicts(A), (set(), set()))

    def test_local_fixed_start_blocks_local_harvest_only(self):
        progress = ProductionProgress([self.row], "", str)
        progress.save(start=PendingStart("", "workbench", 2, self.row.product, "high", 1, 3))
        before = progress.path.read_bytes()
        self.assertEqual(pending_conflicts(""), ({"workbench"}, {BOARD}))
        self.assertEqual(pending_conflicts(A), (set(), set()))
        self.assertIs(self.garden.claim(), False)
        self.claim.assert_not_called()
        self.assertEqual(progress.path.read_bytes(), before)
        progress.clear()
        self.garden.claim()
        self.claim.assert_called_once_with(self.garden)

    def test_pending_start_created_during_login_round_blocks_switching_away(self):
        prepare_account_switch(self.garden, previous="", target=A)
        StartGuard(A).reserve(self.station, self.row, 0, None)
        with self.assertRaisesRegex(RuntimeError, "冲突"):
            prepare_account_switch(self.garden, previous=A, target=B)
