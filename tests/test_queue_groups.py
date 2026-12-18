"""Queue scheduling tests with independent wall and monotonic clocks, without a game."""

import json
import unittest
from dataclasses import asdict, replace
from datetime import UTC, datetime

from src.super_queue.model import Member, Plan, Schedule
from src.super_queue.scheduler import Defer, Done, Entry, Scheduler, State, Tail, Yield


def group(*steps, **options):
    return Member("group", "preset", children=steps, **options)


class QueueGroupTests(unittest.TestCase):
    def setUp(self):
        self.start = datetime(2026, 12, 15, 10, tzinfo=UTC).timestamp()
        self.now = self.start
        self.elapsed = 0
        self.a = Member("route", "A")
        self.b = Member("route", "B")
        self.c = Member("route", "C")

    def launch(self, *members, repeat=True, grouped=()):
        plan = Plan(members, repeat=repeat, production=False, offset=0)
        self.queue = Scheduler(State(plan), monotonic=lambda: self.elapsed, grouped=grouped)
        return self.queue

    def advance(self, seconds):
        self.now += seconds
        self.elapsed += seconds

    def pick(self, expected, **kwargs):
        queue = self.queue
        key = queue.select(self.now, **kwargs)
        self.assertIsNotNone(key)
        run = queue.acquire(key, self.now)
        self.assertEqual(queue.action(run), expected)
        return run

    def complete(self, expected, *, duration=0, **kwargs):
        run = self.pick(expected, **kwargs)
        self.advance(duration)
        self.queue.apply(run, Done(), self.now)
        return run

    def test_v1_defaults_and_v2_round_trip_include_dependency_ids(self):
        legacy = {"id": self.a.id, "version": 1, "members": [{"id": self.b.id, "kind": "route", "target": "B"}]}
        loaded = Plan.parse(legacy)
        self.assertEqual(loaded.version, 2)
        self.assertTrue(loaded.repeat)
        self.assertEqual(loaded.shiny_policy, "stop")
        self.assertEqual(legacy["version"], 1)
        row = group(self.a, replace(self.b, depends_on=(self.a.id,)), min_cycle_ms=1234)
        copy = row.copy_row()
        self.assertNotEqual(copy.id, row.id)
        self.assertNotEqual(copy.children[0].id, self.a.id)
        self.assertEqual(copy.children[1].depends_on, (copy.children[0].id,))
        plan = Plan((row, copy), repeat=False, shiny_policy="map")
        self.assertEqual(Plan.parse(json.loads(json.dumps(asdict(plan)))), plan)
        with self.assertRaises(ValueError):
            Plan((row, replace(row, id=self.c.id)))

    def test_invalid_steps_fail_before_dispatch(self):
        for build in (
            lambda: group(),
            lambda: group(replace(self.a, enabled=False)),
            lambda: group(group(self.a)),
            lambda: group(self.a, self.a),
            lambda: group(replace(self.a, depends_on=(self.b.id,)), self.b),
            lambda: group(replace(self.a, enabled=False), replace(self.b, depends_on=(self.a.id,))),
            lambda: group(replace(self.a, schedule=Schedule())),
            lambda: group(replace(self.b, cooldown=10)),
            lambda: group(self.a, min_cycle_ms=True),
            lambda: group(self.a, min_cycle_ms=-1),
            lambda: Member("unknown", "target"),
            lambda: Member("difficulty", "101000", options={"level": 1}),
            lambda: Member("difficulty", "100000", options={"level": True}),
            lambda: Member("difficulty", "100000", options={"level": 8}),
            lambda: replace(self.a, on_failure="anything"),
            lambda: replace(self.a, retry_interval=-1),
            lambda: Plan(shiny_policy="any"),
            lambda: Plan.parse(asdict(Plan()) | {"repeat": 1}),
        ):
            with self.subTest(build=build), self.assertRaises(ValueError):
                build()
        Member("difficulty", "100000", options={"level": 1})
        Member("difficulty", "101000", options={"level": 7})

    def test_snapshot_of_options_and_duplicate_target_rows(self):
        row = replace(self.a, options={"values": [1]})
        other = row.copy_row()
        queue = self.launch(group(row, other), repeat=False)
        row.options["values"].append(2)
        first = self.pick(replace(row, options={"values": [1]}))
        first.checkpoint["point"] = 6
        queue.apply(first, Done(), self.now)
        second = self.pick(other)
        self.assertEqual(second.id, first.id)
        self.assertNotEqual(second.action_id, first.action_id)
        self.assertEqual(second.checkpoint, {})
        self.assertEqual(second.results, {row.id: Done()})
        with self.assertRaises(RuntimeError):
            queue.apply(first, Done(), self.now)
        queue.apply(second, Done(), self.now)
        self.assertTrue(queue.finished)

    def test_minimum_runs_from_real_start_and_uses_monotonic_time(self):
        for duration in (35, 110):
            with self.subTest(duration=duration):
                queue = self.launch(group(self.a, self.b, min_cycle_ms=90_500))
                self.advance(100)
                first = self.complete(self.a, duration=duration)
                self.complete(self.b)
                self.now += 86400
                if duration < 90:
                    self.assertIsNone(queue.select(self.now))
                    self.assertEqual(queue.next_at, self.now + 55.5)
                    self.advance(55.5)
                self.assertNotEqual(self.pick(self.a).id, first.id)

    def test_clock_rollback_cannot_create_a_zero_cooldown(self):
        queue = self.launch(group(self.a, min_cycle_ms=90_000))
        self.complete(self.a, duration=35)
        self.now -= 3600
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.now + 55)
        self.advance(55)
        self.pick(self.a)

    def test_two_groups_own_independent_periods(self):
        queue = self.launch(group(self.a, min_cycle_ms=900_000), group(self.b, min_cycle_ms=1_800_000))
        self.complete(self.a, duration=360)
        self.complete(self.b, duration=300)
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.start + 900)
        self.advance(240)
        self.complete(self.a, duration=920)
        self.complete(self.a, duration=10)
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.start + 2160)
        self.advance(330)
        self.pick(self.b)

    def test_group_cannot_cut_in_even_if_due_before_an_atomic_visit(self):
        work = group(self.a, self.b, self.c, min_cycle_ms=900_000)
        reward = Member("daily_step", "reward")
        daily = group(reward, schedule=Schedule(clock="10:01", grace=0))
        supply = Member("replenish", "plan", schedule=Schedule(clock="10:02"))
        quick = Member("task", "another", schedule=Schedule(clock="10:03"))
        queue = self.launch(work, daily, supply, quick)
        primary = self.complete(self.a, duration=30)
        self.complete(self.b, duration=90)
        with self.assertRaises(RuntimeError):
            queue.acquire(daily.id, self.now)
        visit = self.pick(supply)
        self.advance(60)
        self.assertIsNone(queue.select(self.now))
        self.assertIsNone(queue.select(self.now, above=0))
        with self.assertRaises(RuntimeError):
            queue.acquire(quick.id, self.now)
        queue.apply(visit, Done(), self.now)
        self.complete(quick, duration=30)
        resumed = self.complete(self.c, duration=10)
        self.assertEqual(primary.id, resumed.id)
        self.complete(reward, duration=60)
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.start + 900)
        self.assertEqual(queue.state.history[daily.id].last_slot, self.start + 60)

    def test_long_actions_keep_delayed_groups_and_atomic_slots_including_finite_last_row(self):
        rule = Schedule("once", "10:01", "2026-12-15", grace=0)
        for repeat in (False, True):
            for grouped in (False, True):
                with self.subTest(repeat=repeat, grouped=grouped):
                    self.now = self.start
                    atom = replace(self.b, schedule=rule)
                    daily = group(self.c, schedule=replace(rule, clock="10:02"))
                    row = group(self.a) if grouped else self.a
                    queue = self.launch(row, atom, daily, repeat=repeat)
                    self.complete(self.a, duration=180)
                    self.assertFalse(queue.finished)
                    self.complete(atom, duration=60)
                    self.complete(self.c)
                    self.assertEqual(queue.state.history[atom.id].last_slot, self.start + 60)
                    self.assertEqual(queue.state.history[daily.id].last_slot, self.start + 120)
                    self.assertEqual(queue.finished, not repeat)
                    self.assertEqual(queue.select(self.now), row.id if repeat else None)

    def test_delayed_atomic_may_run_between_steps_but_a_missed_slot_is_not_replayed(self):
        rule = Schedule("once", "10:01", "2026-12-15", grace=0)
        timed = replace(self.c, schedule=rule)
        queue = self.launch(group(self.a, self.b), timed)
        self.complete(self.a, duration=180)
        self.complete(timed)
        self.complete(self.b)
        # The same wall clock on a fresh launch has no outstanding busy period.
        restarted = self.launch(group(self.a, self.b), timed)
        self.assertIsNot(restarted, queue)
        self.complete(self.a)
        self.assertEqual(restarted.state.history[timed.id].result, "late")
        self.complete(self.b)

    def test_finite_drain_does_not_start_another_timer_cycle(self):
        rule = Schedule("interval", "10:01", "2026-12-15", interval=60, grace=0)
        visit = replace(self.b, schedule=rule)
        future = group(self.c, schedule=replace(rule, clock="10:05"))
        queue = self.launch(self.a, visit, future, repeat=False)
        self.complete(self.a, duration=185)
        run = self.pick(visit)
        self.assertEqual(queue.state.history[visit.id].last_slot, self.start + 180)
        self.advance(200)
        queue.apply(run, Done(), self.now)
        self.assertTrue(queue.finished)
        self.assertIsNone(queue.select(self.now))
        self.assertIsNone(queue.state.history[future.id].start)
        timed_only = self.launch(visit, future, repeat=False)
        self.assertTrue(timed_only.finished)
        self.assertIsNone(timed_only.select(self.now))

    def test_overlapping_replenishment_timers_do_not_starve_a_ready_step(self):
        rule = Schedule("interval", "10:01", "2026-12-15", interval=60, grace=0)
        x = Member("replenish", "x", schedule=rule)
        y = Member("replenish", "y", schedule=rule)
        for ordinary in ((group(self.a, self.b),), (self.a, self.b)):
            with self.subTest(kind=ordinary[0].kind):
                self.now = self.start
                queue = self.launch(*ordinary, x, y, repeat=False)
                # Each visit outlasts the other timer's next occurrence. The
                # current ordinary row must still finish before their second pass.
                for expected in (self.a, x, y, self.b, x, y):
                    self.complete(expected, duration=90)
                self.assertTrue(queue.finished)
                self.assertIsNone(queue.select(self.now))

    def test_timer_can_repeat_while_a_group_is_cooling_down(self):
        rule = Schedule("interval", "10:01", "2026-12-15", interval=60, grace=0)
        supply = Member("replenish", "supply", schedule=rule)
        queue = self.launch(group(self.a, min_cycle_ms=300_000), supply)
        self.complete(self.a, duration=60)
        for _ in range(4):
            self.complete(supply, duration=1)
            self.advance(59)
        self.assertFalse(queue.finished)
        self.complete(self.a, duration=10)
        self.complete(supply)

    def test_delayed_slot_survives_a_failed_atom_and_a_freeze(self):
        for exit_mode in ("retry", "freeze"):
            with self.subTest(exit_mode=exit_mode):
                self.now = self.start
                daily = group(self.b, schedule=Schedule("once", "10:01", "2026-12-15", grace=0))
                queue = self.launch(self.a, daily)
                first = self.pick(self.a)
                self.advance(120)
                if exit_mode == "retry":
                    queue.fail(first, self.now, "timeout")
                else:
                    queue.freeze(first, self.now)
                self.complete(self.b)
                self.assertEqual(queue.state.history[daily.id].last_slot, self.start + 60)

    def test_legacy_daily_task_is_also_a_group_for_preemption(self):
        daily = Member("task", "daily", schedule=Schedule(clock="10:01"))
        queue = self.launch(group(self.a, self.b), daily, grouped={daily.id})
        self.complete(self.a, duration=80)
        self.assertIsNone(queue.select(self.now, above=0))
        self.complete(self.b)
        self.pick(daily)

    def test_direct_acquire_cannot_bypass_the_active_group(self):
        queue = self.launch(group(self.a, self.b), self.c)
        self.complete(self.a)
        with self.assertRaises(RuntimeError):
            queue.acquire(self.c.id, self.now)
        self.complete(self.b)
        self.pick(self.c)

    def test_finite_group_does_not_exit_while_deferred_or_retrying(self):
        first = replace(self.a, retries=1)
        second = Member("replenish", "quantity")
        row = group(first, second, min_cycle_ms=900_000)
        queue = self.launch(row, repeat=False)
        run = self.pick(first)
        run.checkpoint["point"] = 1
        queue.fail(run, self.now, "timeout")
        self.assertFalse(queue.finished)
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.now + 5)
        self.advance(5)
        again = self.complete(first)
        self.assertEqual(again.checkpoint, {"point": 1})
        stage = self.pick(second)
        self.assertEqual(stage.attempts, 0)
        queue.apply(stage, Defer(self.now + 120, {"remaining": 3}), self.now)
        self.assertFalse(queue.finished)
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.now + 120)
        self.advance(120)
        finish = self.complete(second)
        self.assertEqual(finish.entry, Entry.WAKE)
        self.assertEqual(finish.id, run.id)
        self.assertEqual(finish.checkpoint, {"remaining": 3})
        self.assertTrue(queue.finished)
        self.assertIsNone(queue.select(self.now))
        self.assertIsNone(queue.next_at)

    def test_multi_round_action_yields_between_commissions(self):
        commission = Member("daily_step", "commission")
        supply = Member("replenish", "supply", schedule=Schedule(clock="10:01"))
        queue = self.launch(group(commission, self.b), supply, repeat=False)
        run = self.pick(commission)
        self.advance(60)
        queue.apply(run, Yield({"spent": 90}), self.now)
        self.complete(supply)
        resumed = self.complete(commission)
        self.assertEqual(resumed.id, run.id)
        self.assertEqual(resumed.checkpoint, {"spent": 90})
        self.complete(self.b)
        self.assertTrue(queue.finished)

    def test_pending_run_preview_is_read_only_and_distinguishes_same_named_siblings(self):
        first = Member("daily_step", "commission")
        second = Member("daily_step", "commission")
        row = group(first, second)
        queue = self.launch(row, repeat=False)
        key = queue.select(self.now)
        self.assertIsNone(queue.pending_run(key, self.now))
        self.assertFalse(queue.state.runs)
        one = self.pick(first)
        queue.apply(one, Yield({"battles": 1}), self.now)
        self.assertIs(queue.pending_run(queue.select(self.now), self.now), one)
        key = queue.select(self.now, frozen={first.id})
        before = asdict(queue.state)
        preview = queue.pending_run(key, self.now)
        self.assertEqual(asdict(queue.state), before)
        self.assertIsNot(preview, one)
        self.assertIsNotNone(preview)
        self.assertEqual(preview.id, one.id)
        self.assertEqual(preview.action_id, second.id)
        self.assertIs(queue.acquire(key, self.now), preview)

    def test_tail_retry_keeps_budget_and_dependencies(self):
        first = replace(self.a, retries=1, retry_interval=5, on_failure="tail")
        child = replace(self.b, depends_on=(first.id,))
        dependent = replace(self.c, depends_on=(child.id,))
        peer = Member("patrol", "peer")
        row = group(first, child, dependent, peer)
        queue = self.launch(row, repeat=False)
        run = self.pick(first)
        self.assertTrue(queue.has_peer(run, kind="patrol"))
        self.assertFalse(queue.has_peer(run, kind="route"))
        run.checkpoint["segment"] = 3
        queue.fail(run, self.now, "network")
        self.complete(peer, duration=2)
        self.assertFalse(queue.finished)
        self.assertIsNone(queue.select(self.now))
        self.advance(3)
        resumed = self.pick(first)
        self.assertIs(resumed, run)
        self.assertEqual(resumed.checkpoint, {"segment": 3})
        self.assertEqual(resumed.attempts, 1)
        queue.fail(resumed, self.now, "exhausted")
        self.assertEqual(run.results[peer.id], Done())
        self.assertEqual(run.results[child.id].result, "skipped")
        self.assertEqual(run.results[dependent.id].result, "skipped")
        self.assertEqual(queue.state.history[row.id].result, "failed")
        self.assertTrue(queue.finished)

    def test_shorter_tail_retry_does_not_wait_for_an_independent_long_tail(self):
        first = replace(self.a, on_failure="tail", retry_interval=300)
        second = replace(self.b, on_failure="tail", retry_interval=5)
        dependent = replace(self.c, depends_on=(first.id,))
        queue = self.launch(group(first, second, dependent), repeat=False)
        slow = self.pick(first)
        queue.fail(slow, self.now, "slow")
        self.advance(1)
        fast = self.pick(second)
        queue.fail(fast, self.now, "fast")
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.start + 6)
        self.advance(5)
        self.assertIs(self.complete(second), fast)
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.start + 300)
        self.advance(294)
        self.assertIs(self.complete(first), slow)
        self.complete(dependent)
        self.assertTrue(queue.finished)

    def test_ordinary_retry_does_not_reorder_the_sequence(self):
        first = replace(self.a, retry_interval=20)
        queue = self.launch(group(first, self.b), repeat=False)
        run = self.pick(first)
        queue.fail(run, self.now, "slow")
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.start + 20)
        self.advance(20)
        self.assertIs(self.complete(first), run)
        self.complete(self.b)
        self.assertTrue(queue.finished)

    def test_explicit_tail_moves_behind_peers_with_no_extra_retry(self):
        for grouped in (True, False):
            with self.subTest(grouped=grouped):
                steps = (self.a, self.b, self.c)
                queue = self.launch(*((group(*steps),) if grouped else steps), repeat=False)
                run = self.pick(self.a)
                queue.apply(run, Tail({"track": 3}), self.now)
                self.complete(self.b)
                self.complete(self.c)
                returned = self.complete(self.a)
                self.assertIs(returned, run)
                self.assertEqual(returned.attempts, 0)
                self.assertEqual(returned.checkpoint, {"track": 3})
                self.assertTrue(queue.finished)

    def test_retry_denied_or_permanent_keeps_group_result_and_failure_policy(self):
        for failure, args in (
            ("skip", {"retry": False}),
            ("end_group", {"permanent": True}),
            ("stop", {"retry": False}),
        ):
            with self.subTest(failure=failure):
                bad = replace(self.a, on_failure=failure)
                queue = self.launch(group(bad, self.b), self.c, repeat=False)
                run = self.pick(bad)
                queue.fail(run, self.now, "blocked", **args)
                self.assertEqual(run.attempts, 0)
                if failure == "skip":
                    self.complete(self.b)
                else:
                    self.assertEqual(run.results[self.b.id].result, "skipped")
                if failure != "stop":
                    self.complete(self.c)
                self.assertTrue(queue.finished)
                self.assertIsNone(queue.select(self.now))

    def test_legacy_recovery_requires_both_policy_and_live_window(self):
        legacy = replace(self.a, retries=0, options={"recover_while_open": True})
        queue = self.launch(group(legacy), self.b, repeat=False)
        for interval in (1, 2, 4, 8, 16, 30, 30):
            run = self.pick(legacy)
            queue.fail(run, self.now, "network", recover_while_open=True)
            self.assertIsNone(queue.select(self.now))
            self.assertEqual(queue.next_at, self.now + interval)
            self.advance(interval)
        queue.fail(self.pick(legacy), self.now, "window gone")
        self.complete(self.b)
        self.assertTrue(queue.finished)

    def test_frozen_steps_stay_pending_while_independent_steps_run(self):
        dependent = replace(self.b, depends_on=(self.a.id,))
        another = Member("task", "safe")
        row = group(self.a, dependent, self.c)
        queue = self.launch(row, another, repeat=False)
        protected = {self.a.id}
        self.complete(self.c, frozen=protected)
        self.complete(another, frozen=protected)
        self.assertFalse(queue.finished)
        self.assertIsNone(queue.select(self.now, frozen=protected))
        self.assertIsNone(queue.next_at)
        self.assertEqual(queue.state.runs[row.id].results, {self.c.id: Done()})
        self.complete(self.a, frozen=set())
        self.complete(dependent)
        self.assertTrue(queue.finished)

    def test_protection_at_acquire_and_during_execution(self):
        queue = self.launch(self.a, self.b, repeat=False)
        key = queue.select(self.now)
        with self.assertRaises(RuntimeError):
            queue.acquire(key, self.now, frozen={self.a.id})
        run = self.pick(self.a)
        run.checkpoint["segment"] = 2
        queue.freeze(run, self.now)
        self.complete(self.b, frozen={self.a.id})
        self.assertFalse(queue.finished)
        resumed = self.complete(self.a, frozen=set())
        self.assertEqual(resumed.attempts, 0)
        self.assertEqual(resumed.checkpoint, {"segment": 2})
        self.assertTrue(queue.finished)

    def test_freezing_first_step_does_not_let_a_timed_group_cut_in(self):
        incoming = group(self.c, schedule=Schedule(clock="10:01"))
        queue = self.launch(group(self.a, self.b), incoming, repeat=False)
        run = self.pick(self.a)
        self.advance(60)
        queue.freeze(run, self.now)
        self.complete(self.b)
        self.complete(self.c)
        self.assertIsNone(queue.select(self.now))
        self.assertNotIn(self.a.id, run.results)
        self.assertEqual(self.complete(self.a, frozen=set()).id, run.id)
        self.assertTrue(queue.finished)

    def test_timed_group_consumes_one_slot_and_survives_a_clock_change(self):
        rule = Schedule("interval", "10:00", "2026-12-15", interval=60)
        row = group(self.a, self.b, schedule=rule)
        queue = self.launch(row)
        first = self.complete(self.a, duration=131)
        last = self.complete(self.b, duration=50)
        self.assertEqual(first.id, last.id)
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.start + 240)
        self.assertIsNone(queue.select(self.start + 30))
        self.advance(59)
        self.assertNotEqual(self.pick(self.a).id, first.id)

    def test_root_tail_does_not_roll_over_before_the_current_round_finishes(self):
        queue = self.launch(self.a, self.b, self.c)
        delayed = self.pick(self.a)
        queue.apply(delayed, Tail({"number": 2}), self.now)
        self.complete(self.b)
        self.complete(self.c)
        self.assertIs(self.complete(self.a), delayed)
        self.assertEqual(queue.state.cycle, 1)
        self.assertIsNot(self.pick(self.a), delayed)
        self.assertEqual(queue.state.cycle, 2)

    def test_deferred_group_cannot_resume_inside_another_group(self):
        visit = Member("replenish", "quantity")
        queue = self.launch(group(visit), group(self.a, self.b), repeat=False)
        deferred = self.pick(visit)
        queue.apply(deferred, Defer(self.now + 30, {"remaining": 1}), self.now)
        self.complete(self.a, duration=60)
        self.complete(self.b)
        self.assertIs(self.complete(visit), deferred)
        self.assertTrue(queue.finished)

    def test_supplemental_visit_is_ephemeral_and_part_of_finite_run(self):
        row = group(self.a, self.b)
        queue = self.launch(row, repeat=False)
        visit = Member("replenish", "mill", retry_interval=3)
        run = self.pick(self.a)
        self.assertFalse(queue.offer(visit, self.now))
        queue.apply(run, Done(), self.now)
        self.assertTrue(queue.offer(visit, self.now))
        self.assertFalse(queue.offer(visit, self.now))
        supplied = self.pick(visit)
        queue.fail(supplied, self.now, "network")
        self.complete(self.b)
        self.assertFalse(queue.finished)
        self.assertIsNone(queue.select(self.now))
        self.advance(3)
        self.assertIs(self.complete(visit), supplied)
        self.assertTrue(queue.finished)
        for _ in range(80):
            extra = visit.copy_row()
            self.assertTrue(queue.offer(extra, self.now))
            self.complete(extra)
        self.assertEqual(set(queue.members), {row.id})
        self.assertEqual(len(queue.state.history), 2)
        self.assertEqual(len(queue.state.events), 60)

    def test_two_route_supplements_do_not_displace_each_others_retries(self):
        first, second = group(self.a), group(self.b)
        queue = self.launch(first, second, repeat=False)
        visit = Member("replenish", "mill", retry_interval=5)
        another = visit.copy_row()
        self.complete(self.a)
        self.assertTrue(queue.offer(visit, self.now))
        pending = self.pick(visit)
        queue.fail(pending, self.now, "timeout")
        self.complete(self.b, duration=1)
        self.assertFalse(queue.offer(visit, self.now))
        self.assertTrue(queue.offer(another, self.now))
        self.complete(another)
        self.assertFalse(queue.finished)
        self.assertIsNone(queue.select(self.now))
        self.assertEqual(queue.next_at, self.start + 5)
        self.advance(4)
        self.assertIs(self.complete(visit), pending)
        self.assertTrue(queue.finished)
        for _ in range(50):
            self.assertTrue(queue.offer(visit, self.now))
            self.assertTrue(queue.offer(another, self.now))
            self.complete(visit)
            self.complete(another)
            self.assertTrue(queue.finished)
        self.assertEqual(set(queue.members), {first.id, second.id})
        self.assertEqual(set(queue.state.history), {first.id, second.id, another.id})
