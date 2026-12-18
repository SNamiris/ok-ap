"""Wake dispatch uses the saved plan's timing identity and one action per skip token."""

import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.account import store as accounts
from src.account.session import bind_session
from src.super_queue import wake
from src.super_queue.model import PRODUCTION, Member, Plan, Schedule
from src.super_queue.scheduler import Defer, Done, Entry, Scheduler, State
from src.super_queue.shiny import ShinyGuard
from src.super_queue.store import TimingStore, plan_revision, save_plan
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.seed_shop_task import SeedShopTask
from src.tasks.queue_members import ReviewRequired
from tests.test_super_queue_host import QueueFixture

AT = datetime(2026, 12, 18, 4, 5, tzinfo=UTC).timestamp()
DUE = Schedule(clock="04:05", wake=True)


class DueSlotsTests(unittest.TestCase):
    def test_finite_schedule_runs_only_its_admitted_slot_including_retry_and_followup(self):
        rule = replace(DUE, mode="interval", day="2026-12-18", interval=10)
        first = Member("route", "A", schedule=rule, retry_interval=1)
        second = Member("route", "B", schedule=rule)
        plan = Plan((first, second), offset=0, production=False, repeat=False)
        self.assertTrue(Scheduler(State(plan)).finished)
        q = Scheduler(State(plan), due_slots={first.id: AT, second.id: AT})
        self.assertFalse(q.finished)
        self.assertFalse(q.offer(Member("replenish", "extra"), AT))

        one = q.acquire(q.select(AT), AT)
        self.assertEqual(one.member_id, first.id)
        q.fail(one, AT, "retry")
        two = q.acquire(q.select(AT), AT)
        self.assertEqual(two.member_id, second.id)
        q.apply(two, Defer(AT + 25, {"observed": 3}), AT)
        self.assertIsNone(q.select(AT))
        self.assertEqual(q.next_at, AT + 1)
        self.assertIs(q.acquire(q.select(AT + 1), AT + 1), one)
        q.apply(one, Done(), AT + 1)
        self.assertIsNone(q.select(AT + 15))
        self.assertEqual(q.next_at, AT + 25)
        self.assertIs(q.acquire(q.select(AT + 25), AT + 25), two)
        self.assertEqual((two.entry, two.checkpoint), (Entry.WAKE, {"observed": 3}))
        q.apply(two, Done(), AT + 25)
        self.assertTrue(q.finished)
        self.assertIsNone(q.select(AT + 30))
        self.assertEqual([h.last_slot for h in q.state.history.values()], [AT, AT])

    def test_clock_rechecked_until_first_dispatch_then_same_batch_can_drain(self):
        first = Member("route", "A", schedule=replace(DUE, grace=0))
        second = Member("route", "B", schedule=first.schedule)
        plan = Plan((first, second), offset=0, production=False, repeat=False)
        slots = {first.id: AT, second.id: AT}
        for now in (AT - 0.1, AT + 1):
            with self.subTest(at=now):
                q = Scheduler(State(plan), due_slots=slots)
                self.assertIsNone(q.select(now))
                self.assertTrue(q.finished)
                self.assertTrue(all(h.last_slot < AT for h in q.state.history.values()))
        q = Scheduler(State(plan), due_slots=slots)
        one = q.acquire(q.select(AT + 0.9), AT + 0.9)
        q.apply(one, Done(), AT + 20)
        self.assertEqual(q.select(AT + 20), second.id)

    def test_bad_batches_cannot_turn_into_an_ordinary_or_recurring_launch(self):
        timed = Member("task", "target", schedule=DUE)
        plan = Plan((timed,), offset=0, production=False, repeat=False)
        for invalid in (
            replace(plan, repeat=True),
            replace(plan, production=True),
            replace(plan, members=(timed, Member("route", "other"))),
            replace(plan, members=(replace(timed, enabled=False),)),
            replace(plan, members=(replace(timed, schedule=replace(DUE, wake=False)),)),
            replace(plan, members=(replace(timed, schedule=replace(DUE, wake_since=AT)),)),
            replace(plan, members=()),
        ):
            with self.subTest(plan=invalid), self.assertRaises(ValueError):
                Scheduler(State(invalid), due_slots={timed.id: AT})
        with self.assertRaises(ValueError):
            Scheduler(State(plan), due_slots={})
        other = Member("task", "other", schedule=DUE)
        with self.assertRaises(ValueError):
            Scheduler(State(replace(plan, members=(timed, other))), due_slots={timed.id: AT, other.id: AT + 1})


class WakeHostTests(QueueFixture):
    def setUp(self):
        super().setUp()
        self.plans = self.root / "plans.json"
        self.enterContext(patch.object(wake, "QUEUE_PLANS_FILE", self.plans))
        self.enterContext(patch.object(wake, "QUEUE_TIMING_FILE", self.timing))
        self.guard = ShinyGuard(self.root / "holds.json")
        self.enterContext(patch("src.tasks.onetime.super_queue_task.shiny_guard", self.guard))
        self.now = AT
        clock = SimpleNamespace(time=lambda: self.now, strftime=time.strftime, localtime=time.localtime)
        self.enterContext(patch("src.tasks.onetime.super_queue_task.time", clock))
        self.host.active_time = lambda: self.now
        self.host.sleep.side_effect = self._advance
        self.host.loop = Mock(side_effect=self._loop)
        self.host.tr = str
        self.child.ensure_main_on_start = False
        self.timed = replace(self.member, schedule=DUE)
        self.plan = Plan((self.timed,), offset=0)

    def _loop(self, **_):
        yield from range(32)
        self.fail("The finite batch never returned to idle")

    def _advance(self, seconds):
        self.now += seconds

    def _arm(self, plan):
        self.assertTrue(save_plan("batch", plan, self.plans, overwrite=True))
        token = next(row["token"] for row in wake.next_wakes(self.now) if row["due"] == AT)
        self.host.pending_wake_token = token
        self.host.pending_plan = plan
        return token

    def test_mixed_plan_excludes_ordinary_unrelated_timers_and_automatic_production(self):
        # A stale, unrelated configuration must not block today's eligible work.
        bad = Member("task", "missing.DailyTask")
        unrelated = Member("replenish", "no-such-plan")
        not_armed = replace(self.member.copy_row(), schedule=replace(DUE, wake=False))
        later = replace(self.member.copy_row(), schedule=replace(DUE, clock="04:06"))
        group = Member(
            "group",
            "route",
            children=(Member("route", "A"),),
            schedule=DUE,
            options={"replenish": {"plan": "missing", "interval": 60}},
        )
        plan = Plan((bad, unrelated, not_armed, self.timed, group, later), offset=0)
        token = self._arm(plan)
        observed = []

        def execute(ctx):
            self.assertTrue(self.host.wake_active)
            self.assertFalse(ctx.queue.state.plan.repeat or ctx.queue.state.plan.production)
            self.assertEqual(self.host.plan_revision, plan_revision(plan))
            self.assertEqual(TimingStore(plan).load()[ctx.run.member_id].last_slot, AT)
            observed.append(ctx.member.target)
            return Done()

        self.host._execute = execute
        self.host.due_replenishment = Mock()
        self.host.run()
        self.assertEqual(observed, [self.timed.target, "A"])
        self.host.due_replenishment.assert_not_called()
        self.assertFalse(self.host.wake_active)
        self.assertIsNone(self.host.pending_wake_token)
        self.assertIsNone(self.host.pending_plan)
        self.assertEqual(set(TimingStore(plan).load()), {self.timed.id, group.id})
        self.assertIsNone(wake.resolve_wake(token, self.now))
        self.assertNotIn(PRODUCTION.id, self.host.snapshot.history)

    def test_expanded_daily_keeps_the_saved_task_key_across_restarts(self):
        daily = DailyTask(self.executor, self.app)
        daily.config = {**daily.default_config, "自动买种子": True, "家园每日": False, "生成汇总文件": False}
        shop = SeedShopTask(self.executor, self.app)
        shop.config = dict(shop.default_config)
        shop.ensure_main = Mock()
        shop.run = Mock()
        self.executor.onetime_tasks.extend([daily, shop])
        row = Member("task", f"{DailyTask.__module__}.DailyTask", schedule=DUE)
        plan = replace(self.plan, members=(row,))
        token = self._arm(plan)
        self.host.run()
        shop.ensure_main.assert_called_once()
        shop.run.assert_called_once()
        self.assertEqual(TimingStore(plan).load()[row.id].last_slot, AT)
        self.assertIsNone(wake.resolve_wake(token, self.now))
        ordinary = Scheduler(State(plan, history=TimingStore(plan).load()))
        self.assertIsNone(ordinary.select(self.now))
        self.assertEqual(ordinary.select(AT + 86400), row.id)

    def test_unrelated_time_advancing_during_retry_does_not_take_the_next_occurrence(self):
        rule = replace(DUE, mode="interval", day="2026-12-18", interval=5)
        row = replace(self.timed, schedule=rule, retry_interval=2)
        plan = replace(self.plan, members=(row,))
        self._arm(plan)
        self.child.queue_replay_safe = True
        self.child.run.side_effect = [False, Defer(AT + 7, {"step": 1}), Done()]
        self.host.run()
        self.assertEqual(self.child.run.call_count, 3)
        self.assertEqual(TimingStore(plan).load()[row.id].last_slot, AT)
        self.assertEqual(wake.next_wakes(self.now)[0]["due"], AT + 5)

    def test_expired_changed_or_consumed_token_never_falls_back_to_full_plan(self):
        token = self._arm(self.plan)
        for cause in ("expired", "edited", "claimed"):
            with self.subTest(cause=cause):
                self.host.pending_plan = self.plan
                self.host.pending_wake_token = token
                self.now = AT
                if cause == "expired":
                    self.now += DUE.grace + 1
                elif cause == "edited":
                    save_plan("batch", replace(self.plan, repeat=False), self.plans, overwrite=True)
                else:
                    save_plan("batch", self.plan, self.plans, overwrite=True)
                    q = Scheduler(State(self.plan))
                    q.acquire(self.timed.id, AT)
                    TimingStore(self.plan).save(q.state.history)
                with self.assertRaises(ReviewRequired):
                    self.host.run()
                self.assertIsNone(self.host.pending_wake_token)
                self.assertFalse(self.host.wake_active)
                self.child.run.assert_not_called()

    def test_competing_claim_after_loading_aborts_before_dispatch(self):
        self._arm(self.plan)
        dispatch = self.host._dispatch

        def competing():
            other = Scheduler(State(self.plan))
            other.acquire(self.timed.id, AT)
            TimingStore(self.plan).save(other.state.history)
            dispatch()

        self.host._dispatch = competing
        with self.assertRaisesRegex(ValueError, "timing"):
            self.host.run()
        self.child.run.assert_not_called()
        self.assertEqual(self.host.dispatch_seq, 0)
        self.assertFalse(self.host.wake_active)
        self.assertFalse(self.host.current_action_token())

    def test_current_session_wake_reuses_verified_block_timing_without_creating_more_tokens(self):
        first, second = (accounts.resolve_account_id(name, create_if_missing=True) for name in ("one", "two"))
        token = self._arm(self.plan)
        bind_session(self.host, first)
        self.host.run()
        self.child.run.assert_called_once()
        self.assertEqual(TimingStore(self.plan, account_id=first).load()[self.timed.id].last_slot, AT)
        self.assertIsNone(wake.resolve_wake(token, self.now, owner=self.executor))
        self.assertEqual([w["token"] for w in wake.next_wakes(self.now) if w["due"] == AT], [token])
        self.host.pending_plan = self.plan
        self.host.pending_wake_token = token
        with self.assertRaises(ReviewRequired):
            self.host.run()
        self.child.run.assert_called_once()
        bind_session(self.host, second)
        self.assertIsNotNone(wake.resolve_wake(token, self.now, owner=self.executor))
        self.assertNotIn(self.timed.id, TimingStore(self.plan, account_id=second).load())

    def test_unverified_and_blocked_sessions_reject_wake_without_consuming(self):
        uid = accounts.resolve_account_id("one", create_if_missing=True)
        token = self._arm(self.plan)
        self.guard.protect(uid, "stop", 100000)
        with self.assertRaises(ReviewRequired):
            self.host.run()
        bind_session(self.host, uid)
        self.host.pending_plan = self.plan
        self.host.pending_wake_token = token
        with self.assertRaises(ReviewRequired):
            self.host.run()
        self.child.run.assert_not_called()
        self.assertFalse(self.timing.exists())

    def test_partial_shiny_hold_finishes_safe_steps_without_waiting_on_frozen_ones(self):
        uid = accounts.resolve_account_id("one", create_if_missing=True)
        bind_session(self.host, uid)
        self.guard.protect(uid, "risky", 100000)
        shop = SeedShopTask(self.executor, self.app)
        shop.config = dict(shop.default_config)
        shop.ensure_main = Mock()
        shop.run = Mock()
        self.executor.onetime_tasks.append(shop)
        safe = Member("daily_step", "seed", schedule=DUE)
        plan = replace(self.plan, members=(self.timed, safe))
        self._arm(plan)
        self.host.run()
        self.child.run.assert_not_called()
        shop.run.assert_called_once()
        self.assertEqual(self.host.snapshot.history[self.timed.id].result, "frozen")
        self.assertEqual(self.host.snapshot.history[safe.id].result, "done")
        self.assertEqual({h.last_slot for h in TimingStore(plan, account_id=uid).load().values()}, {AT})

    def test_step_and_retry_require_fresh_tokens_even_within_one_run(self):
        a = replace(self.member, retry_interval=0)
        b = self.member.copy_row()
        self.host.pending_plan = Plan((Member("group", "two", children=(a, b)),), production=False, repeat=False)
        self.child.queue_replay_safe = True
        visits = []

        def work():
            token = self.host.current_action_token()
            self.assertTrue(token)
            self.assertEqual(self.host.snapshot.action_token, token)
            visits.append((self.child.queue_context.run.id, token))
            if len(visits) == 1:
                return False
            self.assertFalse(self.host.request_skip(visits[-2][1]))
            if len(visits) == 2:
                self.assertTrue(self.host.request_skip(token))
                self.assertFalse(self.host.request_skip(token))
                self.assertTrue(self.child.queue_context.should_yield())
            else:
                self.assertFalse(self.child.queue_context.should_yield())
            return Done()

        self.child.run.side_effect = work
        self.host.run()
        self.assertEqual(len(visits), 3)
        self.assertEqual(len({uid for uid, _ in visits}), 1)
        self.assertEqual(len({token for _, token in visits}), 3)
        self.assertEqual(self.host.dispatch_seq, 3)
        self.assertFalse(self.host.current_action_token() or self.host.snapshot.action_token)
        self.assertFalse(self.host.request_skip(visits[-1][1]))
        self.assertEqual(self.host.skip_id, "")

    def test_accepted_skip_does_not_retry_a_transient_failure_during_cleanup(self):
        self.host.pending_plan = Plan((self.member,), production=False, repeat=False)
        self.child.queue_replay_safe = True

        def work():
            self.assertTrue(self.host.request_skip(self.host.current_action_token()))
            raise RuntimeError("step exited")

        self.child.run.side_effect = work
        self.host.run()
        self.child.run.assert_called_once()
        self.assertEqual(self.host.snapshot.history[self.member.id].result, "skipped")

    def test_unskippable_production_and_new_execution_reject_stale_request(self):
        self.host._load(Plan((self.member,), production=True))
        old_execution = self.host.execution_id
        seen = []
        self.host._execute = lambda ctx: seen.append(self.host.current_action_token()) or Done()
        self.host._run_member(self.host.queue.acquire(self.member.id, AT))
        self.host._run_member(self.host.queue.acquire(PRODUCTION.id, AT))
        self.assertTrue(seen[0])
        self.assertEqual(seen[1], "")
        self.host._load(Plan((self.member,), production=False))
        self.host._run_member(self.host.queue.acquire(self.member.id, AT))
        self.assertNotEqual(self.host.execution_id, old_execution)
        self.assertNotEqual(seen[0], seen[2])
        self.assertFalse(self.host.request_skip(seen[0]))
