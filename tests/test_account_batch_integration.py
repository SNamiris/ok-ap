"""Exercise the real account and queue handoff with temporary data and simulated game input."""

import time
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from cloud.window_route import SuperQueueTask as DeviceHost
from src.account import store as accounts
from src.account.session import bind_session, session_account
from src.core.user_data import ACCOUNT_BATCHES_FILE, QUEUE_PLANS_FILE
from src.home.account_ledger import ledger_for
from src.home.planner import Order
from src.home.terminal import Rule, Slot, TerminalState, TerminalStore
from src.interaction.child_session import GameChildSessionInteraction
from src.interaction.cloud_game import CloudInteraction
from src.interaction.game_interaction import GameInteraction
from src.interaction.mouse import InputFocusError
from src.route.navigation import RouteInputReleaseError
from src.super_queue.control import cancel_start, prepare_batch_start, prepare_start
from src.super_queue.model import Member, Plan, Schedule, digest
from src.super_queue.shiny import shiny_guard
from src.super_queue.store import load_plan, read_timing, save_plan
from src.tasks.account_batch_store import (
    AccountBatch,
    AccountBlock,
    BatchValidationError,
    load_batch,
    prepare_batch,
    save_batch,
)
from src.tasks.onetime.claim_daily_task import ClaimDailyTask
from src.tasks.onetime.commission_daily_task import CommissionDailyTask, EventStage
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.queue_members import InvalidMember, ReviewRequired
from tests.test_super_queue_host import ITEM, QueueFixture

SLOT = datetime(2026, 12, 15, 8, tzinfo=UTC).timestamp()


class BatchIntegration(QueueFixture):
    def setUp(self):
        super().setUp()
        self.plans = self.root / QUEUE_PLANS_FILE.name
        self.batches = self.root / ACCOUNT_BATCHES_FILE.name
        self.accounts = Path(accounts.get_store_path())
        self.assertTrue(self.accounts.is_relative_to(self.root))
        self.enterContext(patch("src.tasks.account_batch_store.ACCOUNT_BATCHES_FILE", self.batches))
        self.enterContext(patch.object(shiny_guard, "_clear_listeners", set()))
        self.clock = self.enterContext(patch("src.tasks.onetime.super_queue_task.time", wraps=time))
        self.clock.time.return_value = SLOT + 1
        self.login = self.enterContext(patch("src.tasks.account_batch.login_account", return_value=True))
        self.report = self.enterContext(patch("src.tasks.onetime.daily_task.create_task_summary_report"))
        self.host.next_frame = Mock(side_effect=AssertionError("unexpected game capture"))
        self.host.sleep.side_effect = lambda _: self.assertLess(self.host.sleep.call_count, 100, "queue stalled")
        self.a = accounts.resolve_account_id("alpha", create_if_missing=True)
        self.b = accounts.resolve_account_id("bravo", create_if_missing=True)
        self.daily = Member("task", f"{DailyTask.__module__}.DailyTask")

    def register(self, cls):
        task = cls(self.executor, self.app)
        task.config = dict(task.default_config)
        task.next_frame = Mock(side_effect=AssertionError("unexpected game capture"))
        task.ensure_main = Mock()
        task.ui_ensure = Mock(return_value=True)
        task.log_info = Mock()
        task.screenshot = Mock()
        self.executor.onetime_tasks.append(task)
        return task

    def save(self, *rows, owners=None, repeat=False):
        plan = Plan(rows, production=False, repeat=repeat, offset=0)
        self.assertTrue(save_plan("shared", plan, self.plans))
        blocks = tuple(AccountBlock(uid, plan.id) for uid in owners or (self.a, self.b, self.a))
        batch = AccountBatch("evening", blocks)
        self.assertTrue(save_batch(batch, path=self.batches, plans_path=self.plans, accounts_path=self.accounts))
        return load_batch(batch.id, self.batches)

    def arm(self, batch, **kwargs):
        return prepare_batch_start(self.host, batch, plans_path=self.plans, accounts_path=self.accounts, **kwargs)

    def assert_released(self):
        self.assertIsNone(self.host.environment)
        self.assertIsNone(self.host.pending_batch)
        self.assertIsNone(self.host.pending_environments)
        self.assertIsNone(self.host.pending_accounts_path)
        self.assertFalse(self.host.pending_block_id)
        self.assertIsNone(self.host._launch_environment)
        self.assertIsNone(self.host._timing)
        self.assertIsNone(self.host._guard_account)
        self.assertFalse(self.host.trial)
        self.assertIsNone(self.host._queue)
        self.assertIsNone(self.host.queue_context)
        self.assertIsNone(self.host.commission_visit)
        self.assertIsNone(self.host._patrol_context)
        self.assertFalse(self.host._verified_difficulties)
        self.assertFalse(self.host.current_action_token())
        self.assertFalse(self.host.skip_id)
        self.assertNotIn("queue_context", vars(self.child))

    def test_unregistered_session_can_run_one_route_without_login(self):
        accounts.save_overrides(accounts._new_store())
        self.host.single_route_key = "one"
        self.host.run_route = Mock()
        route = SimpleNamespace(runnable=True, name="one", directory=self.root)
        with patch("src.tasks.onetime.super_queue_task.route_store") as store:
            store.load.return_value = route
            self.host.run()
        store.load.assert_called_once_with("one")
        self.host.run_route.assert_called_once_with(route)
        self.login.assert_not_called()
        self.assertFalse(accounts.registered_accounts())
        self.assert_released()

    def test_shared_daily_rebinds_each_round_and_freezes_options_before_login(self):
        daily, home, hatch = (self.register(cls) for cls in (DailyTask, HomeDailyTask, HomeHatchTask))
        original = home.config
        accounts.set_account_task_overrides(self.a, "HomeDailyTask", {"自动孵化": True})
        accounts.set_account_task_overrides(self.b, "HomeDailyTask", {"自动孵化": False})
        batch = self.save(self.daily)
        source = self.plans.read_bytes()
        seen, snapshots, executions = [], [], []

        def harvest():
            host = self.host
            snapshots.append(host.batch_progress)
            executions.append(host.execution_id)
            seen.append(
                (home.current_account_id, "harvest", host.environment.scope.account_id, host.home_store.read().account)
            )
            self.assertIs(home.executor, self.executor)
            self.assertFalse(host._verified_difficulties)
            host._verified_difficulties[1] = 2
            group = host.queue.members[self.daily.id]
            self.assertEqual(group.kind, "group")
            steps = ["harvest", "hatch"] if home.current_account_id == self.a else ["harvest"]
            self.assertEqual([step.target for step in group.children], steps)

        home.claim = harvest
        hatch.run = lambda **_: seen.append((hatch.current_account_id, "hatch"))
        self.arm(batch)
        self.login.assert_not_called()
        accounts.set_account_task_overrides(self.b, "HomeDailyTask", {"自动孵化": True})
        self.host.run()
        self.assertEqual(self.login.call_args_list, [call(self.host, name) for name in ("alpha", "bravo", "alpha")])
        self.assertEqual(
            seen,
            [
                (self.a, "harvest", self.a, self.a),
                (self.a, "hatch"),
                (self.b, "harvest", self.b, self.b),
                (self.a, "harvest", self.a, self.a),
                (self.a, "hatch"),
            ],
        )
        self.assertEqual(len(set(executions)), 3)
        self.assertEqual([p.block_id for p in snapshots], [row.id for row in batch.blocks])
        self.assertEqual([p.block_index for p in snapshots], [1, 2, 3])
        self.assertTrue(all(p.phase == "running" and p.batch_id == batch.id and p.block_count == 3 for p in snapshots))
        self.assertEqual(self.host.batch_progress.phase, "completed")
        self.assertEqual(self.host.batch_result.status, "completed")
        self.assertEqual([r.block_id for r in self.host.batch_result.blocks], [row.id for row in batch.blocks])
        self.assertEqual([r.outcome.execution_id for r in self.host.batch_result.blocks], executions)
        self.assertEqual(self.report.call_count, 3)
        for report, block in zip(self.report.call_args_list, batch.blocks, strict=True):
            summary = report.args[2]
            self.assertEqual((summary["account_id"], summary["success"]), (block.account_id, ["家园每日"]))
        self.assertIs(home.config, original)
        self.assertEqual([t.current_account_id for t in (daily, home, hatch)], ["", "", ""])
        self.assertEqual(self.plans.read_bytes(), source)
        self.assert_released()

    def test_timers_are_claimed_before_input_per_owner_and_trial_does_not_read_or_write_them(self):
        schedule = Schedule()
        timer = Member("task", self.member.target, options={"count": 9}, schedule=schedule)
        batch = self.save(timer, self.member)
        plan_id = batch.blocks[0].plan_id
        keys = {
            uid: digest([plan_id, uid, timer.id, timer.kind, timer.target, schedule.timing_rule(0)])
            for uid in (self.a, self.b)
        }
        seen = []

        def work():
            uid, count = self.child.current_account_id, self.child.config["count"]
            seen.append((uid, count))
            if count == 9:
                self.assertEqual(read_timing(self.timing)[keys[uid]]["last_slot"], SLOT)

        self.child.run.side_effect = work
        self.arm(batch)
        self.host.run()
        self.assertEqual(self.host.batch_result.status, "completed")
        self.assertEqual(seen, [(self.a, 9), (self.a, 4), (self.b, 9), (self.b, 4), (self.a, 4)])
        self.assertEqual(set(read_timing(self.timing)), set(keys.values()))
        before = self.timing.read_bytes()
        seen.clear()
        with patch("src.super_queue.store.read_timing", side_effect=AssertionError("trial read formal timers")):
            self.arm(batch, trial=True)
            self.host.run()
        self.assertEqual(seen, [(self.a, 4), (self.b, 4), (self.a, 4)])
        self.assertEqual(self.timing.read_bytes(), before)
        self.assert_released()

    def test_late_timer_is_not_backfilled_and_return_to_a_waits_for_its_original_cooldown(self):
        timer = Member("task", self.member.target, options={"count": 9}, schedule=Schedule(grace=0))
        batch = self.save(timer, replace(self.member, cooldown=1800))
        arrivals = iter((0, 600, 1200))
        seen = []

        def login(task, username):
            self.clock.time.return_value = SLOT + next(arrivals)
            return True

        def advance(_):
            self.assertLess(self.host.sleep.call_count, 5)
            if self.host.wait_message:
                self.assertEqual(self.host.queue.next_at, SLOT + 1800)
                self.clock.time.return_value = self.host.queue.next_at

        self.login.side_effect = login
        self.host.sleep.side_effect = advance
        self.child.run.side_effect = lambda: seen.append(
            (self.child.current_account_id, self.child.config["count"], self.clock.time() - SLOT)
        )
        self.arm(batch)
        self.host.run()
        self.assertEqual(seen, [(self.a, 9, 0), (self.a, 4, 0), (self.b, 4, 600), (self.a, 4, 1800)])
        self.assert_released()

    def test_due_mail_interrupts_only_its_own_event_and_no_checkpoint_crosses_login(self):
        self.register(DailyTask)
        event, claim = self.register(CommissionDailyTask), self.register(ClaimDailyTask)
        event.config["选择委托"] = "祖灵战歌"
        event.should_ensure_main_on_start = Mock(return_value=True)
        daily = replace(self.daily, options={"家园每日": False, "委托每日": True})
        mail = Member("daily_step", "mail", schedule=Schedule("once", "08:00", "2026-12-15"))
        batch = self.save(daily, mail, owners=(self.a, self.b))
        self.clock.time.return_value = SLOT - 1
        seen = []
        stage = EventStage("告灵之章", 60, 30)
        paid = replace(stage, power=30)
        other = EventStage("归胜之章", 20, 20)

        def battle(previous):
            seen.append((event.current_account_id, previous))
            self.clock.time.return_value = SLOT + 1
            return other if event.current_account_id == self.b else previous or stage

        event.run_once = battle
        event._confirm_event = Mock(side_effect=[paid, replace(stage, power=0), replace(other, power=0)])
        event.leave_event = lambda: seen.append((event.current_account_id, "leave"))
        claim.claim_mail = lambda: seen.append((claim.current_account_id, "mail"))
        self.arm(batch)
        self.host.run()
        self.assertEqual(
            seen,
            [
                (self.a, None),
                (self.a, "leave"),
                (self.a, "mail"),
                (self.a, paid),
                (self.a, "leave"),
                (self.b, "mail"),
                (self.b, None),
                (self.b, "leave"),
            ],
        )
        self.assertEqual(self.report.call_count, 2)
        self.assert_released()

    def test_confirmed_work_and_replenishment_rules_survive_other_account_and_restart(self):
        for uid, quantity in ((self.a, 3), (self.b, 7)):
            with ledger_for(uid).edit() as state:
                self.assertFalse(state.stock or state.running or state.rules)
                state.snapshot({ITEM: quantity})
                state.rules[ITEM] = Rule(1, quantity)
                state.request(350000, quantity)
                state.start_slot(Slot("workbench", 1, 350000, quantity, SLOT, 0))
        batch = self.save(self.member)
        seen = []

        def work():
            uid = self.child.current_account_id
            store = self.host.home_store
            # Viewing a different account must leave the execution target unchanged.
            ledger_for(self.b if uid == self.a else self.a).read()
            self.assertIs(self.host.home_store, store)
            with store.edit(account=uid) as state:
                seen.append((state.account, state.stock[ITEM], state.rules[ITEM].quantity, state.running[350000]))
                state.stock[ITEM] += 1

        self.child.run.side_effect = work
        self.arm(batch)
        self.host.run()
        self.assertEqual(self.host.batch_result.status, "completed")
        self.assertFalse(ledger_for("").path.exists())
        self.assertEqual(seen, [(self.a, 3, 3, 3), (self.b, 7, 7, 7), (self.a, 4, 3, 3)])
        for uid, amount in ((self.a, 5), (self.b, 8)):
            state = TerminalStore(ledger_for(uid).path, owner=uid).read()
            self.assertEqual((state.account, state.stock[ITEM]), (uid, amount))
            self.assertEqual(state.slots[0].quantity, state.rules[ITEM].quantity)
        self.assert_released()

    def test_unconfirmed_start_at_handoff_blocks_the_next_login_and_claim(self):
        batch = self.save(replace(self.member, cooldown=1800))

        def reserve():
            with self.host.home_store.edit(account=self.a) as state:
                state.request(350000, 1)
                state.reserve_start(350000, 1, building="workbench", index=1)

        self.child.run.side_effect = reserve
        self.arm(batch)
        with self.assertRaises(ReviewRequired):
            self.host.run()
        self.login.assert_called_once_with(self.host, "alpha")
        self.child.run.assert_called_once()
        self.assertIsNotNone(ledger_for(self.a).read().starting)
        self.assertFalse(ledger_for(self.b).read().unsettled)
        self.assertEqual(len(read_timing(self.timing)), 1)
        self.assert_released()

    def test_unsettled_delivery_on_target_is_not_cancelled_or_replayed_to_allow_login(self):
        store = ledger_for(self.a)
        with store.edit() as state:
            state.snapshot({ITEM: 1})
            state.order({ITEM: 1}, kiln=False, followup=[Order(ITEM, 1)])
        before = store.path.read_bytes()
        self.arm(self.save(self.member))
        with self.assertRaises(ReviewRequired):
            self.host.run()
        self.assertEqual(store.path.read_bytes(), before)
        self.login.assert_not_called()
        self.child.run.assert_not_called()
        self.assert_released()

    def test_return_to_main_does_not_clear_unconfirmed_commission_charge(self):
        self.register(DailyTask)
        commission = self.register(CommissionDailyTask)
        commission.run_once = Mock()
        commission._get_power = Mock(side_effect=[90, 90])
        daily = replace(self.daily, retries=2, options={"家园每日": False, "委托每日": True})
        self.arm(self.save(daily))
        with self.assertRaises(ReviewRequired):
            self.host.run()
        self.login.assert_called_once_with(self.host, "alpha")
        commission.run_once.assert_called_once()
        self.report.assert_called_once()
        self.assertEqual(self.report.call_args.args[2]["failed"], ["委托每日"])
        self.assertEqual(self.host.batch_result.status, "failed")
        outcome = self.host.batch_result.blocks[0].outcome
        self.assertIsNotNone(outcome)
        self.assertTrue(outcome.review)
        self.assertEqual(dict(outcome.results)[daily.id].result, "failed")
        self.assert_released()

    def test_failed_order_write_blocks_handoff_even_when_retry_is_configured(self):
        batch = self.save(Member("order", str(ITEM), retries=1, retry_interval=0))
        path = ledger_for(self.a).path
        write = TerminalStore._replace
        attempts = []

        def full_disk(target, contents):
            if target == path and self.host.queue_context is not None:
                attempts.append(self.host.batch_progress.block_id)
                raise OSError("disk full")
            write(target, contents)

        self.arm(batch)
        with patch.object(TerminalStore, "_replace", side_effect=full_disk), self.assertRaises(ReviewRequired):
            self.host.run()
        self.assertEqual(attempts, [batch.blocks[0].id])
        self.login.assert_called_once_with(self.host, "alpha")
        self.assertFalse(ledger_for(self.a).read().pending)
        self.assertFalse(ledger_for(self.b).read().pending)
        self.assert_released()

    def test_conflicting_order_write_never_retries_or_switches_accounts(self):
        batch = self.save(Member("order", str(ITEM), retries=1, retry_interval=0))
        target = ledger_for(self.a)
        place = TerminalState.queue_order
        external = TerminalState(account=self.a)
        external.snapshot({ITEM: 11})
        calls = []

        def conflict(state, *args, **kwargs):
            calls.append(state.account)
            result = place(state, *args, **kwargs)
            # Simulate a concurrent writer that does not honor our file lock.
            TerminalStore._replace(target.path, TerminalStore._encode(external))
            return result

        self.arm(batch)
        with patch.object(TerminalState, "queue_order", conflict), self.assertRaises(ReviewRequired):
            self.host.run()
        self.assertEqual(calls, [self.a])
        self.login.assert_called_once_with(self.host, "alpha")
        self.assertEqual(target.read(), external)
        self.assertFalse(ledger_for(self.b).path.exists())
        self.assert_released()

    def test_failed_second_login_keeps_first_result_and_never_claims_for_the_second_account(self):
        batch = self.save(replace(self.member, cooldown=600))
        target = ledger_for(self.b)
        with target.edit() as state:
            state.snapshot({ITEM: 8})
        self.assertFalse(target.read().stale)
        before = target.path.read_bytes()
        self.login.side_effect = [True, False]
        self.arm(batch)
        with self.assertRaises(ReviewRequired):
            self.host.run()
        self.assertEqual(self.login.call_args_list, [call(self.host, "alpha"), call(self.host, "bravo")])
        self.child.run.assert_called_once()
        first, second, last = self.host.batch_result.blocks
        self.assertIsNotNone(first.outcome)
        self.assertIsNone(second.outcome)
        self.assertIsNone(last.outcome)
        self.assertEqual(second.account_id, self.b)
        self.assertEqual(self.host.batch_progress.block_id, batch.blocks[1].id)
        self.assertEqual(self.host.batch_progress.phase, "failed")
        self.assertEqual(len(read_timing(self.timing)), 1)
        self.assertEqual(target.path.read_bytes(), before)
        self.assert_released()

    def test_bad_later_reference_and_stale_revision_rejected_before_reserving_host(self):
        batch = self.save(self.member)
        first, second, third = batch.blocks
        broken = replace(batch, blocks=(first, replace(second, plan_id=Plan().id), third))
        with self.assertRaises(BatchValidationError) as caught:
            self.arm(broken)
        self.assertEqual([issue.block_id for issue in caught.exception.issues], [second.id])
        revision = prepare_batch(batch, plans_path=self.plans, accounts_path=self.accounts).revision
        accounts.set_account_task_overrides(self.b, "Sample", {"count": 7})
        with self.assertRaises(ValueError):
            self.arm(batch, expected_revision=revision)
        self.login.assert_not_called()
        self.child.run.assert_not_called()
        self.assertFalse(self.timing.exists())
        self.arm(batch, block_id=second.id)
        self.host.run()
        self.login.assert_called_once_with(self.host, "bravo")
        self.assertEqual(self.host.batch_progress.selected_block_id, second.id)
        self.assertEqual([r.block_id for r in self.host.batch_result.blocks], [second.id])
        self.assert_released()

    def test_cancelled_start_and_late_callback_cannot_replace_the_next_request(self):
        batch = self.save(self.member)
        old = self.arm(batch)
        with self.assertRaises(ValueError):
            prepare_start(self.host, Plan((self.member,)))
        with self.assertRaises(ValueError):
            self.arm(batch)
        self.assertTrue(cancel_start(self.host, old))
        self.assert_released()
        with self.assertRaises(ValueError):
            self.host.run()
        self.login.assert_not_called()
        new = self.arm(batch, block_id=batch.blocks[1].id)
        self.assertNotEqual(old, new)
        self.assertFalse(cancel_start(self.host, old))
        self.host.run()
        self.login.assert_called_once_with(self.host, "bravo")
        self.child.run.assert_called_once()
        self.assert_released()

    def test_adjacent_same_account_still_resets_config_execution_and_skip_target(self):
        accounts.set_account_task_overrides(self.a, "Sample", {"count": 8})
        batch = self.save(replace(self.member, options={}))
        first, disabled, last = batch.blocks
        batch = replace(batch, blocks=(first, replace(disabled, enabled=False), replace(last, use_overrides=False)))
        actions, tokens = [], []

        def work():
            host = self.host
            actions.append((self.child.current_account_id, self.child.config["count"], host.execution_id))
            if tokens:
                self.assertFalse(host.request_skip(tokens[0]))
            tokens.append(host.current_action_token())

        self.child.run.side_effect = work
        self.arm(batch)
        self.host.run()
        self.assertEqual([(uid, number) for uid, number, _ in actions], [(self.a, 8), (self.a, 2)])
        self.assertNotEqual(actions[0][2], actions[1][2])
        self.assertTrue(all(tokens))
        self.assertNotEqual(*tokens)
        self.assertFalse(self.host.request_skip(tokens[-1]))
        self.assertNotIn(call(self.host, "bravo"), self.login.call_args_list)
        self.assertEqual(self.host.batch_result.status, "completed")
        self.assert_released()

    def test_stop_focus_loss_or_unreleased_input_never_advance_or_replay(self):
        batch = self.save(self.member)
        for error in (TaskDisabledException(), InputFocusError("lost"), RouteInputReleaseError("held key")):
            with self.subTest(error=error):
                self.login.reset_mock()
                self.child.run.reset_mock()
                self.child.run.side_effect = error
                self.arm(batch)
                with self.assertRaises(type(error)):
                    self.host.run()
                outcome = self.host.batch_result.blocks[0].outcome
                self.assertIsNotNone(outcome)
                self.assertEqual(outcome.released, not isinstance(error, RouteInputReleaseError))
                self.assertEqual(outcome.status, self.host.batch_result.status)
                self.login.assert_called_once_with(self.host, "alpha")
                self.child.run.assert_called_once()
                self.assertEqual(self.child.config, {"count": 2})
                self.assert_released()
        self.child.run.side_effect = None
        self.login.reset_mock()
        self.arm(batch)
        self.host.run()
        self.assertEqual([c.args[1] for c in self.login.call_args_list], ["alpha", "bravo", "alpha"])

    def assert_lost_session_blocks_next_action(self, invalidate):
        second = Member("task", self.member.target, cooldown=600)
        batch = self.save(self.member, second, owners=(self.a, self.b))
        self.child.run.side_effect = invalidate
        self.arm(batch)
        with self.assertRaises(ReviewRequired):
            self.host.run()
        self.login.assert_called_once_with(self.host, "alpha")
        self.child.run.assert_called_once()
        self.assertFalse(self.timing.exists())
        self.assert_released()

    def test_replaced_input_backend_invalidates_verified_login_before_next_action(self):
        replacement = object()

        def replace_interaction():
            self.executor.interaction = replacement

        self.assert_lost_session_blocks_next_action(replace_interaction)
        self.assertIs(self.executor.interaction, replacement)

    def test_changed_window_on_same_backend_invalidates_the_verified_login(self):
        window = SimpleNamespace(hwnd=101, exists=True)
        self.executor.device_manager.hwnd_window = self.executor.interaction.hwnd_window = window

        def change_window():
            window.hwnd = 202

        self.assert_lost_session_blocks_next_action(change_window)
        self.assertEqual(window.hwnd, 202)

    def test_removed_registration_is_checked_before_next_dispatch_and_cooldown_claim(self):
        self.assert_lost_session_blocks_next_action(lambda: accounts.save_overrides(accounts._new_store()))

    def test_login_screen_during_work_invalidates_session_without_automatic_reentry(self):
        batch = self.save(self.member, Member("task", self.member.target), owners=(self.a, self.b))
        for task, logged_in in ((self.child, False), (self.host, True)):
            with self.subTest(task=type(task).__name__):
                self.login.reset_mock()
                self.child.run.reset_mock()

                def detect_login():
                    task._logged_in = logged_in
                    task.handle_login(object())

                self.child.run.side_effect = detect_login
                self.arm(batch)
                with (
                    patch.object(task, "_has_login_out_button", return_value=True),
                    patch.object(task, "click") as click,
                    self.assertRaises(ReviewRequired),
                ):
                    self.host.run()
                click.assert_not_called()
                self.login.assert_called_once_with(self.host, "alpha")
                self.child.run.assert_called_once()
                self.assertFalse(session_account(self.host))
                self.assert_released()

    def test_device_host_keeps_selected_backend_and_repeating_plan_until_stop(self):
        host = DeviceHost(self.executor, self.app)
        host.sleep, host.ensure_main, host.next_frame = self.host.sleep, self.host.ensure_main, self.host.next_frame
        self.host = self.executor.onetime_tasks[0] = host
        self.executor.get_task_by_class.side_effect = lambda cls: next(
            task for task in self.executor.onetime_tasks if isinstance(task, cls)
        )
        batch = self.save(self.member, repeat=True)
        seen = []

        def stop_first_block():
            task = self.child
            seen.append((task.queue_context.host, task.executor, task.executor.interaction, host._repeat_queue))
            raise TaskDisabledException()

        self.child.run.side_effect = stop_first_block
        for backend in (GameInteraction, CloudInteraction, GameChildSessionInteraction):
            with self.subTest(backend=backend.__name__):
                interaction = self.executor.interaction = Mock(spec=backend)
                self.login.reset_mock()
                seen.clear()
                self.arm(batch)
                with self.assertRaises(TaskDisabledException):
                    host.run()
                self.login.assert_called_once_with(host, "alpha")
                self.assertEqual(seen, [(host, self.executor, interaction, backend is CloudInteraction)])
                self.assertFalse(host._repeat_queue)
                self.assert_released()

    def test_current_account_daily_uses_the_same_steps_and_settings_as_a_plan_and_a_block(self):
        daily, home, hatch = (self.register(cls) for cls in (DailyTask, HomeDailyTask, HomeHatchTask))
        daily.config["家园每日"] = home.config["自动孵化"] = False
        accounts.set_account_task_overrides(self.b, "DailyTask", {"家园每日": True})
        accounts.set_account_task_overrides(self.b, "HomeDailyTask", {"自动孵化": True})
        accounts.set_account_task_overrides(
            self.b, "HomeHatchTask", {"孵化模式": "领取并补蛋", "选蛋策略": "按列表顺序"}
        )
        bind_session(self.host, self.b)
        batch = self.save(self.daily, owners=(self.b,))
        plan = load_plan("shared", self.plans)
        seen = []

        def record(task):
            self.assertEqual(task.current_account_id, self.b)
            self.assertEqual(self.host.home_store.read().account, self.b)
            seen.append((task.queue_context.member.target, dict(task.config)))

        home.claim = lambda: record(home)
        hatch.run = lambda **_: record(hatch)
        with patch.object(self.executor, "current_task", daily):
            daily.run()
        self.assertEqual([target for target, _ in seen], ["harvest", "hatch"])
        self.assertTrue(seen[0][1]["自动孵化"])
        self.assertEqual(seen[1][1]["孵化模式"], "领取并补蛋")
        self.assertEqual(seen[1][1]["选蛋策略"], "按列表顺序")
        expected = list(seen)
        seen.clear()
        prepare_start(self.host, plan)
        self.host.run()
        self.assertEqual(seen, expected)
        self.login.assert_not_called()
        self.assertIsNone(self.host.batch_result)
        seen.clear()
        self.arm(batch)
        self.host.run()
        self.assertEqual(seen, expected)
        self.login.assert_called_once_with(self.host, "bravo")
        self.assertEqual(self.report.call_count, 3)
        for report in self.report.call_args_list:
            summary = report.args[2]
            self.assertEqual((summary["account_id"], summary["success"]), (self.b, ["家园每日"]))
        self.assertFalse(daily.config["家园每日"])
        self.assertFalse(home.config["自动孵化"])
        self.assertEqual(load_plan("shared", self.plans), plan)
        self.assert_released()

    def test_unverified_session_runs_the_whole_plan_with_local_settings(self):
        self.register(DailyTask)
        home = self.register(HomeDailyTask)
        home.config["自动孵化"] = False
        accounts.set_account_task_overrides(self.b, "HomeDailyTask", {"自动孵化": True})
        seen = []
        self.child.run.side_effect = lambda: seen.append((self.child.current_account_id, self.child.config["count"]))
        home.claim = lambda: seen.append((home.current_account_id, self.host.home_store.read().account))
        tail = Member("task", self.member.target, options={"count": 7})
        prepare_start(self.host, Plan((self.member, self.daily, tail), repeat=False, production=False))
        self.host.run()
        self.assertEqual(seen, [("", 4), ("", ""), ("", 7)])
        self.assertEqual(session_account(self.host), "")
        self.login.assert_not_called()
        self.assertFalse(self.batches.exists())
        self.assert_released()

    def test_daily_member_rejects_account_controls_before_dispatch_or_login(self):
        self.register(DailyTask)
        home = self.register(HomeDailyTask)
        home.config["自动孵化"] = False
        home.claim = Mock()
        bind_session(self.host, self.b)
        batch = self.save(self.member, self.daily, owners=(self.a,))
        plan = load_plan("shared", self.plans)
        for key, value in (("多账户模式", True), ("账号列表", "alpha"), ("多账户独立配置", False)):
            with self.subTest(key=key):
                invalid = replace(self.daily, options={key: value})
                source = replace(plan, members=(self.member, invalid))
                prepare_start(self.host, source)
                with self.assertRaises(InvalidMember):
                    self.host.run()
                self.assertTrue(save_plan("shared", source, self.plans, overwrite=True))
                with self.assertRaises(BatchValidationError):
                    self.arm(batch)
                self.login.assert_not_called()
                self.child.run.assert_not_called()
                home.claim.assert_not_called()
                self.assertEqual(session_account(self.host), self.b)
                self.assert_released()

    def test_block_clears_cached_frames_before_login_and_before_dispatch(self):
        self.executor._frame = self.executor._last_frame = self.executor._frame_snapshot = object()

        def verify(*args):
            self.assertIsNone(self.executor._frame)
            self.assertIsNone(self.executor._last_frame)
            self.assertIsNone(self.executor._frame_snapshot)
            if args:
                self.executor._frame = self.executor._last_frame = self.executor._frame_snapshot = object()
            return True

        self.login.side_effect = self.child.run.side_effect = verify
        self.arm(self.save(self.member, owners=(self.a, self.b)))
        self.host.run()
        self.assertEqual(self.login.call_count, 2)
        self.assertEqual(self.child.run.call_count, 2)

    def test_pause_during_a_member_holds_the_handoff_until_resumed_or_cancelled(self):
        batch = self.save(self.member)
        seen = []

        def work():
            seen.append(self.child.current_account_id)
            self.executor.paused = True

        def pause(_):
            self.assertEqual(len(seen), self.login.call_count)
            self.assertFalse(self.host.current_action_token())
            if len(seen) == 2:
                raise TaskDisabledException()
            self.executor.paused = False

        self.child.run.side_effect = work
        self.executor.sleep.side_effect = pause
        self.arm(batch)
        with self.assertRaises(TaskDisabledException):
            self.host.run()
        self.assertEqual(seen, [self.a, self.b])
        self.assertEqual(self.executor.sleep.call_count, 2)
        self.assertEqual(self.host.batch_progress.phase, "stopped")
        self.assert_released()

    def test_resume_after_prelogin_checks_revalidates_target_before_first_login_input(self):
        store = ledger_for(self.a)
        read = store.read

        def pause_at_read():
            state = read()
            if not self.executor.sleep.called:
                self.executor.paused = True
            return state

        def resume(_):
            self.login.assert_not_called()
            accounts.save_overrides(accounts._new_store())
            self.executor.paused = False

        self.executor.sleep.side_effect = resume
        self.arm(self.save(self.member))
        with patch.object(store, "read", side_effect=pause_at_read), self.assertRaises(ReviewRequired):
            self.host.run()
        self.executor.sleep.assert_called_once()
        self.login.assert_not_called()
        self.child.run.assert_not_called()
        self.assert_released()

    def test_cancel_during_login_releases_the_request_without_claiming_a_timer(self):
        self.login.side_effect = TaskDisabledException()
        self.arm(self.save(replace(self.member, cooldown=600)))
        with self.assertRaises(TaskDisabledException):
            self.host.run()
        self.login.assert_called_once_with(self.host, "alpha")
        self.child.run.assert_not_called()
        self.assertFalse(self.timing.exists())
        self.assertEqual(self.host.batch_result.status, "stopped")
        self.assert_released()

    def test_local_protection_waits_on_current_account_instead_of_switching_to_bypass_it(self):
        claim = self.register(ClaimDailyTask)
        claim.claim_mail = Mock(side_effect=lambda: shiny_guard.protect(self.a, "risky", 100000))
        batch = self.save(Member("daily_step", "mail"), self.member)

        def stop_waiting(_):
            self.assertLess(self.host.sleep.call_count, 5)
            if self.host.wait_message:
                self.assertEqual(self.host.batch_progress.account_id, self.a)
                raise TaskDisabledException()

        self.host.sleep.side_effect = stop_waiting
        self.arm(batch)
        with self.assertRaises(TaskDisabledException):
            self.host.run()
        claim.claim_mail.assert_called_once()
        self.child.run.assert_not_called()
        self.login.assert_called_once_with(self.host, "alpha")
        self.assertTrue(shiny_guard.blocks(self.a, self.member))
        self.assertFalse(shiny_guard.blocks(self.b, self.member))
        self.assert_released()

    def test_pause_on_last_failure_precedes_the_next_login_and_ends_with_the_last_block(self):
        batch = self.save(replace(self.member, pause_on_failure=True), owners=(self.a, self.b))
        self.host.pause = Mock(side_effect=lambda: setattr(self.executor, "paused", True))
        self.child.run.return_value = False

        def resume(_):
            self.login.assert_called_once_with(self.host, "alpha")
            self.assertFalse(self.host.current_action_token())
            self.executor.paused = False

        self.executor.sleep.side_effect = resume
        self.arm(batch)
        self.host.run()
        self.host.pause.assert_called_once()
        self.executor.sleep.assert_called_once()
        self.assertEqual([c.args[1] for c in self.login.call_args_list], ["alpha", "bravo"])
        self.assertEqual(self.host.batch_result.status, "partial")
        self.assert_released()

    def test_partial_failure_advances_but_stop_policy_terminates_the_batch(self):
        batch = self.save(self.member, owners=(self.a, self.b))
        self.child.run.side_effect = [False, True]
        self.arm(batch)
        self.host.run()
        self.assertEqual(self.host.batch_result.status, "partial")
        self.assertEqual([c.args[1] for c in self.login.call_args_list], ["alpha", "bravo"])
        plan = Plan(
            (replace(self.member, on_failure="stop"),), id=batch.blocks[0].plan_id, production=False, repeat=False
        )
        self.assertTrue(save_plan("shared", plan, self.plans, overwrite=True))
        self.login.reset_mock()
        self.child.run.reset_mock()
        self.child.run.side_effect = [False]
        self.arm(batch)
        self.host.run()
        self.login.assert_called_once_with(self.host, "alpha")
        self.child.run.assert_called_once()
        self.assertEqual(self.host.batch_result.status, "stopped")
        self.assertIsNone(self.host.batch_result.blocks[1].outcome)
        self.assert_released()

    def test_protection_or_invalidated_target_during_login_cannot_authorize_first_member(self):
        batch = self.save(replace(self.member, cooldown=120))
        window = SimpleNamespace(hwnd=101, exists=True)
        self.executor.device_manager.hwnd_window = self.executor.interaction.hwnd_window = window

        def invalidate(task, username):
            self.assertEqual(task.batch_progress.phase, "login")
            self.assertFalse(task.current_action_token())
            if cause == "hold":
                shiny_guard.protect(self.a, "stop", 100000)
            elif cause == "capture":
                self.executor.method = object()
            elif cause == "window":
                window.hwnd = 202
            else:
                accounts.save_overrides(accounts._new_store())
            return True

        self.login.side_effect = invalidate
        for cause in ("hold", "capture", "window", "identity"):
            with self.subTest(cause=cause):
                self.login.reset_mock()
                self.arm(batch)
                with self.assertRaises(ReviewRequired):
                    self.host.run()
                self.login.assert_called_once_with(self.host, "alpha")
                self.child.run.assert_not_called()
                self.assertFalse(self.timing.exists())
                if cause == "hold":
                    self.assertTrue(shiny_guard.stopped(self.a))
                    self.assertFalse(shiny_guard.stopped(self.b))
                    self.assertTrue(shiny_guard.clear(self.a))
                self.assert_released()
