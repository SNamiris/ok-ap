"""Cross-entry checks for the shared home harvest and scripted login boundary."""

import json
from unittest.mock import Mock, patch

from src.account.context import AccountScope
from src.data.home_products import AUTO_KEY
from src.home.reading import HomeReadError
from src.home.terminal import Slot
from src.super_queue.model import Member, Plan
from src.tasks.home_production.conflicts import pending_conflicts
from src.tasks.home_production.models import ProductionEntry
from src.tasks.home_production.navigator import ProductionStation
from src.tasks.home_production.progress import ProductionProgress, StartGuard, pending_starts
from src.tasks.home_production.scheduler import ProductionScheduler
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from tests.test_super_queue_host import QueueFixture

BOARD = 350000


class HomeHarvestGuardTests(QueueFixture):
    def setUp(self):
        super().setUp()
        self.enterContext(patch("src.tasks.home_production.progress.PRODUCTION_PROGRESS_DIR", self.root / "progress"))
        self.enterContext(patch("src.tasks.onetime.home_daily_task.terminal_store", self.home))
        self.enterContext(patch("src.tasks.account_session.terminal_store", self.home))
        self.enterContext(patch("src.tasks.daily.account_mixin.shiny_guard.stopped", return_value=False))
        self.enterContext(patch("src.tasks.onetime.super_queue_task.shiny_guard.blocks", return_value=False))
        self.claim = self.enterContext(patch("src.tasks.onetime.home_daily_task.claim_home", return_value=None))
        self.garden = HomeDailyTask(self.executor, self.app)
        self.garden.config = {**self.garden.default_config, "自动孵化桩": False}
        self.garden.tr = Mock(side_effect=str)
        self.garden.ensure_main = Mock()
        self.garden.ui_ensure = Mock(return_value=True)
        self.garden.log_warning = Mock()
        self.executor.onetime_tasks.append(self.garden)
        self.row = ProductionEntry("workbench", "softwood_board", 3)
        self.station = ProductionStation("workbench", 2)

    def _accounts(self):
        daily = DailyTask(self.executor, self.app)
        daily.tr = Mock(side_effect=str)
        daily.config = {**daily.default_config, "多账户模式": True}
        daily.get_account_list = Mock(
            return_value=[{"account_id": "first", "username": "one"}, {"account_id": "second", "username": "two"}]
        )
        login = daily.login_flow = Mock(return_value=True)
        return daily.iter_multi_account_context(), login

    def test_pending_request_without_active_slots_permits_harvest_without_crediting_inventory(self):
        with self.home.edit() as state:
            state.snapshot({BOARD: 7})
            state.request(BOARD, 3)
        self.garden.run_home_daily()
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
        self.assertIs(self.garden.run_home_daily(), False)
        accounts, login = self._accounts()
        with self.assertRaisesRegex(RuntimeError, "家园"):
            next(accounts)
        login.assert_not_called()
        self.assertEqual(self.home.path.read_bytes(), before)
        self.claim.assert_not_called()

    def test_production_only_daily_does_not_use_its_implicit_harvest_to_clear_a_pending_start(self):
        StartGuard("").reserve(self.station, self.row, 1, 3)
        daily = DailyTask(self.executor, self.app)
        daily.config = {**daily.default_config, AUTO_KEY: True, "家园每日": False}
        daily.ensure_main = Mock()
        production = Mock()
        self.assertIs(daily.run_daily_step(AUTO_KEY, production, {}), False)
        self.claim.assert_not_called()
        production.assert_not_called()
        self.assertEqual(pending_conflicts(""), ({"workbench"}, {BOARD}))

    def test_standalone_wrong_account_fails_but_clean_switched_daily_preserves_other_ledger(self):
        with self.home.edit() as state:
            state.bind_empty("first")
            state.snapshot({BOARD: 4})
        before = self.home.path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "归属"):
            self.garden.claim()
        self.claim.assert_not_called()
        with self.garden.use_account(AccountScope("second", "two")):
            self.garden.claim()
        self.claim.assert_called_once_with(self.garden)
        self.assertEqual(self.home.path.read_bytes(), before)

    def test_explicit_harvest_step_does_not_claim_a_pending_max_slot(self):
        StartGuard("").reserve(self.station, self.row, 2, None)
        row = Member("daily_step", "harvest")
        self.host._load(Plan((row,), production=False, repeat=False))
        queue = self.host.queue
        self.host._run_member(queue.acquire(queue.select(1), 1))
        self.claim.assert_not_called()
        self.assertEqual(queue.state.history[row.id].result, "pending")

    def test_fixed_start_uses_actual_account_and_single_original_progress_file(self):
        progress = ProductionProgress([self.row], "unrelated-label", str)
        ui = Mock(current_account_id="first", tr=str)

        def interrupt(remaining, *, attempt, before_start, **_):
            attempt.slot = 2
            before_start(remaining)
            raise HomeReadError("frame lost")

        ui._enqueue_batch.side_effect = interrupt
        scheduler = ProductionScheduler(ui, progress)
        self.assertFalse(scheduler._enqueue_on_station(self.row, self.station))
        saved = json.loads(progress.path.read_text(encoding="utf-8"))["progress"]
        self.assertEqual(saved["pending"], ["softwood_board", 3])
        self.assertEqual(saved["start"]["account"], "first")
        self.assertEqual(saved["start"]["index"], 2)
        self.assertEqual(saved["start"]["number"], 2)
        self.assertFalse(pending_starts())
        self.assertEqual(pending_conflicts("unrelated-label"), (set(), set()))
        self.assertEqual(pending_conflicts("first"), ({"workbench"}, {BOARD}))
        accounts, login = self._accounts()
        with self.assertRaisesRegex(RuntimeError, "冲突"):
            next(accounts)
        login.assert_not_called()
        progress.clear()
        self.assertEqual(pending_conflicts("first"), (set(), set()))

    def test_legacy_target_without_owner_blocks_collection_without_guessing_or_mutating(self):
        progress = ProductionProgress([self.row], "legacy-label", str)
        progress.save(pending=[self.row.product, 3])
        before = progress.path.read_bytes()
        for account in ("", "first", "legacy-label"):
            self.assertEqual(pending_conflicts(account), ({"workbench", "workshop"}, {BOARD}))
        self.assertIs(self.garden.claim(), False)
        self.claim.assert_not_called()
        self.assertEqual(progress.path.read_bytes(), before)
        progress.clear()
        self.garden.claim()
        self.claim.assert_called_once_with(self.garden)

    def test_pending_start_created_during_login_round_blocks_switching_away(self):
        accounts, login = self._accounts()
        self.assertEqual(next(accounts), (0, 2))
        StartGuard("first").reserve(self.station, self.row, 0, None)
        with self.assertRaisesRegex(RuntimeError, "冲突"):
            next(accounts)
        login.assert_called_once_with("one")
