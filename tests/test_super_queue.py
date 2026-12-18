import json
import unittest
from collections import Counter
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.super_queue.model import PRODUCTION, Member, Plan, Schedule
from src.super_queue.scheduler import Defer, Done, Entry, Scheduler, State, Yield
from src.super_queue.store import TimingStore, load_plan, save_plan


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 15, 10, tzinfo=UTC).timestamp()
        self.a = Member("patrol", "A")
        self.b = Member("route", "B", schedule=Schedule(clock="10:04"))
        self.plan = Plan((self.a, self.b), production=True, offset=0)
        self.queue = Scheduler(State(self.plan))
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.timing = self.root / "timing.json"
        self.enterContext(patch("src.super_queue.store.QUEUE_TIMING_FILE", self.timing))

    def restart(self, queue, plan):
        # Timing belongs to the original saved row, outside the runtime scheduler.
        self.assertFalse(hasattr(queue.state.plan, "account"))
        self.assertEqual(plan.id, queue.state.plan.id)
        TimingStore(plan).save(queue.state.history)
        return Scheduler(State(plan, history=TimingStore(plan).load()))

    def pick(self, minutes, expected, entry=Entry.START, production=False):
        now = self.now + minutes * 60
        key = self.queue.select(now, production=production)
        self.assertEqual(key, expected.id)
        run = self.queue.acquire(key, now)
        self.assertEqual(run.entry, entry)
        return run

    def test_preemption_within_one_launch(self):
        self.queue.state.cursor = 1
        home = self.pick(0, PRODUCTION, production=True)
        self.queue.apply(home, Defer(self.now + 360, {"batch": "x"}), self.now)
        patrol = self.pick(0, self.a)
        self.assertIsNone(self.queue.select(self.now + 239, above=0))
        self.assertEqual(self.queue.select(self.now + 240, above=0), self.b.id)
        self.queue.apply(patrol, Yield({"point": 3}), self.now + 240)
        route = self.pick(4, self.b)
        self.assertEqual(self.queue.select(self.now + 360, above=1), PRODUCTION.id)
        self.queue.apply(route, Yield({"subroute": 2}), self.now + 360)
        wake = self.pick(6, PRODUCTION, Entry.WAKE)
        self.assertEqual(wake.id, home.id)
        self.queue.apply(wake, Done(), self.now + 420)
        resumed = self.pick(7, self.b, Entry.RESUME)
        self.assertEqual(resumed.checkpoint, {"subroute": 2})
        self.queue.apply(resumed, Done(), self.now + 540)
        self.assertEqual(self.pick(9, self.a, Entry.RESUME).id, patrol.id)

    def test_zero_grace_includes_the_due_second_but_not_the_next(self):
        for delay, expected in ((0.001, True), (0.999, True), (1.0, False)):
            with self.subTest(delay=delay):
                rule = Schedule("once", "10:00", "2026-12-15", grace=0)
                member = replace(self.b, schedule=rule)
                queue = Scheduler(State(Plan((member,), offset=0)))
                before = self.now - 0.001
                self.assertIsNone(queue.select(before))
                self.assertEqual(queue.next_at, self.now)
                key = queue.select(self.now + delay)
                if expected:
                    self.assertEqual(key, member.id)
                    run = queue.acquire(key, self.now + delay)
                    queue.apply(run, Done(), self.now + delay)
                else:
                    self.assertIsNone(key)
                    self.assertEqual(queue.state.history[member.id].result, "late")
                self.assertIsNone(queue.select(self.now + delay))

    def test_missed_coalesced_and_fallback(self):
        rule = Schedule(mode="interval", day="2026-12-15", clock="10:00", interval=60, grace=20)
        member = replace(self.b, schedule=rule)
        q = Scheduler(State(Plan((member,), offset=0)))
        self.assertIsNone(q.select(self.now + 30))
        self.assertEqual(q.next_at, self.now + 60)
        self.assertIsNone(q.select(self.now))
        stamp = self.now + 60 * 600
        run = q.acquire(q.select(stamp), stamp)
        q.apply(run, Defer(stamp + 60, {}), stamp)
        self.assertEqual(q.select(stamp + 60), member.id)
        self.assertEqual(q.state.history[member.id].last_slot, stamp + 60)
        self.assertEqual(q.acquire(member.id, stamp + 60).entry, Entry.WAKE)
        q.apply(run, Done(), stamp + 60)
        self.assertIsNone(q.select(stamp + 61))
        self.assertIsNone(q.select(stamp - 60))

    def test_non_cooperative_task_consumes_intervals_until_it_returns(self):
        schedule = Schedule(mode="interval", day="2026-12-15", clock="10:00", interval=60, grace=60)
        timed = replace(self.b, schedule=schedule)
        for duration in (65, 185):
            plan = Plan((timed, self.a), offset=0)
            q = Scheduler(State(plan))
            run = q.acquire(q.select(self.now), self.now)
            end = self.now + duration
            q.apply(run, Done(), end)
            q = self.restart(q, plan)
            self.assertEqual(q.select(end), self.a.id)
            self.assertEqual(q.state.history[timed.id].last_slot, end - 5)
            self.assertEqual(q.select(end + 55), timed.id)

    def test_new_launch_keeps_only_times_and_discards_pending_work(self):
        now = self.now + 240
        q = self.queue
        q.fail(q.acquire(self.b.id, now), now + 1, "error", permanent=True)
        q.apply(q.acquire(self.a.id, now + 1), Defer(now + 30, {"point": 3}), now + 1)
        q = self.restart(q, self.plan)
        self.assertEqual(
            list(json.loads(self.timing.read_bytes()).values()), [{"last_slot": now, "start": now, "end": now + 1}]
        )
        self.assertEqual((q.state.cycle, q.state.cursor), (1, 0))
        self.assertFalse(q.state.runs or q.state.events)
        self.assertEqual(q.select(now + 2), self.a.id)
        self.assertEqual(q.select(now + 86400), self.b.id)
        self.assertEqual(q.acquire(self.a.id, now + 2).entry, Entry.START)

    def test_times_follow_the_same_plan_account_row_and_trigger(self):
        now = self.now + 240
        plan = self.plan
        for other, owner in (
            (plan, "first"),
            (Plan((self.b,), offset=0), "first"),
            (plan, "second"),
            (plan, ""),
            (replace(plan, members=(replace(self.b, target="C"),)), "first"),
            (replace(plan, members=(replace(self.b, schedule=Schedule(clock="10:03")),)), "first"),
        ):
            timing = TimingStore(other, account_id=owner)
            q = Scheduler(State(other, history=timing.load()))
            self.assertEqual(q.select(now), self.b.id)
            q.apply(q.acquire(self.b.id, now), Done(), now + 1)
            timing.save(q.state.history)
        edited = replace(self.b, label="renamed", schedule=Schedule(clock="10:04", grace=900, weekday=2))
        copy = Member("route", "B", schedule=edited.schedule)
        plan = replace(plan, members=(edited, copy, self.a))
        q = Scheduler(State(plan, history=TimingStore(plan, account_id="first").load()))
        self.assertEqual(q.select(now + 2), copy.id)
        self.assertEqual(q.state.history[edited.id].last_slot, now)

    def test_once_daily_weekly_and_interval_advance_after_restart(self):
        for mode, delay in (("once", None), ("daily", 86400), ("weekly", 604800), ("interval", 3600)):
            with self.subTest(mode=mode):
                schedule = Schedule(mode, "10:00", "2026-12-15", weekday=1)
                m = replace(self.b, schedule=schedule)
                plan = Plan((m,), offset=0)
                q = Scheduler(State(plan))
                q.apply(q.acquire(m.id, self.now), Done(), self.now + 1)
                q = self.restart(q, plan)
                self.assertIsNone(q.select(self.now + 300))
                self.assertEqual(q.next_at, self.now + delay if delay else None)
                if delay:
                    self.assertEqual(q.select(self.now + delay), m.id)

    def test_calendar_and_simultaneous_events(self):
        for mode in ("weekly", "once", "daily"):
            r = Schedule(mode=mode, day="2026-12-15", weekday=1, clock="18:00")
            self.assertEqual(r.window(self.now, 480)[0], self.now)
        q = self.queue
        a = self.pick(0, self.a)
        q.apply(a, Defer(self.now + 240, {}), self.now)
        self.assertEqual(self.pick(4, self.a, Entry.WAKE).id, a.id)
        q.apply(a, Defer(self.now + 500, {}), self.now + 240)
        self.assertEqual(self.pick(4, self.b).entry, Entry.START)
        self.assertEqual(a.due, self.now + 500)

    def test_cooldowns_are_per_row_and_only_for_new_runs(self):
        x = replace(self.a, cooldown=1200, from_start=True)
        y = Member("patrol", "A", cooldown=1200)
        plan = Plan((x, y))
        q = self.queue = Scheduler(State(plan))
        q.apply(self.pick(0, x), Done(), self.now + 60)
        yrun = self.pick(1, y)
        q.apply(yrun, Defer(self.now + 120, {}), self.now + 60)
        self.assertIsNone(q.select(self.now + 100))
        self.assertEqual(q.next_at, self.now + 120)
        q.apply(self.pick(2, y, Entry.WAKE), Done(), self.now + 720)
        q = self.queue = self.restart(q, plan)
        self.assertIsNone(q.select(self.now + 1199))
        self.assertEqual(q.next_at, self.now + 1200)
        q.apply(self.pick(20, x), Done(), self.now + 1200)
        self.pick(32, y)

    def test_retry_is_bounded(self):
        q = self.queue
        run = self.pick(0, self.a)
        for now, delay in ((self.now, 5), (self.now + 5, 30)):
            q.fail(run, now, "read")
            self.assertIsNone(q.select(now))
            self.assertEqual(q.next_at, now + delay)
            self.assertIs(q.acquire(q.select(now + delay), now + delay), run)
        q.fail(run, self.now + 35, "read")
        self.assertNotIn(self.a.id, q.state.runs)
        self.assertEqual(q.state.history[self.a.id].result, "failed")

    def test_store_preserves_row_ids_and_rejects_duplicates(self):
        file = self.root / "plans.json"
        self.assertTrue(save_plan("one", self.plan, file))
        self.assertFalse(save_plan("one", Plan(), file))
        self.assertEqual(load_plan("one", file), self.plan)
        with self.assertRaises(ValueError):
            Plan.parse(asdict(self.plan) | {"members": [asdict(self.a)] * 2})

    def test_plan_rejects_unsupported_versions_and_fields(self):
        raw = asdict(self.plan)
        for changes in (
            {"version": 1},
            {"version": 3},
            {"account": "other"},
            {"auto_resume": True},
            {"members": [asdict(self.a) | {"legacy_home_order": True}]},
        ):
            with self.subTest(changes=changes), self.assertRaises((TypeError, ValueError)):
                Plan.parse(raw | changes)

    def test_deferred_visit_must_be_in_the_future(self):
        run = self.pick(0, self.a)
        with self.assertRaises(ValueError):
            self.queue.apply(run, Defer(self.now, {}), self.now)

    def test_scheduled_pending_order_consumes_slot_without_starting_cooldown(self):
        m = Member("order", "123", schedule=Schedule(clock="10:00"), cooldown=60)
        plan = Plan((m,), offset=0)
        q = Scheduler(State(plan))
        self.assertIsNone(q.select(self.now, blocked={m.id}))
        history = q.state.history[m.id]
        self.assertEqual(history.result, "pending")
        self.assertIsNone(history.start)
        self.assertIsNone(history.end)
        self.assertIsNone(self.restart(q, plan).select(self.now + 5))

    def test_recurring_cooldown_does_not_replay_consumed_slot(self):
        rule = Schedule(clock="10:00", day="2026-12-15", mode="interval", interval=60)
        member = replace(self.b, schedule=rule, cooldown=80)
        plan = Plan((member,), offset=0)
        q = Scheduler(State(plan))
        q.apply(q.acquire(member.id, self.now), Done(), self.now + 5)
        self.assertIsNone(q.select(self.now + 60))
        q = self.restart(q, plan)
        self.assertIsNone(q.select(self.now + 100))
        self.assertEqual(q.select(self.now + 120), member.id)

    def test_72_hours_of_events_have_bounded_history(self):
        rule = Schedule(mode="interval", day="2026-12-15", clock="10:00", interval=900)
        q = Scheduler(State(Plan((replace(self.a, cooldown=240), replace(self.b, schedule=rule)), offset=0)))
        count = 0
        for index in range(72 * 60):
            now = self.now + index * 60
            if key := q.select(now):
                count += int(key == self.b.id)
                q.apply(q.acquire(key, now), Done(), now + 10)
            self.assertLessEqual(len(q.state.events), 60)
        self.assertEqual(count, 72 * 4)

    def test_seven_days_of_mixed_wakes_yields_and_transient_faults(self):
        start = self.now
        loop = Member("route", "demo", cooldown=15)
        a = Member("patrol", "demo", cooldown=35)
        tick = Member("task", "check", schedule=Schedule("interval", "10:00", "2026-12-15", interval=300, grace=240))
        q = Scheduler(State(Plan((loop, a, tick), production=True, offset=0)))
        c = Counter()
        observed = set()
        for idx in range(7 * 8640):
            now = start + idx * 10
            key = q.select(now, production=True)
            if key is None:
                continue
            if (p := q.state.runs.get(PRODUCTION.id)) and p.due <= now:
                self.assertEqual(key, PRODUCTION.id)
            r = q.acquire(key, now)
            c[r.entry.value] += 1
            if key == PRODUCTION.id:
                if r.entry == Entry.WAKE:
                    q.apply(r, Done(), now + 1)
                else:
                    q.apply(r, Defer(now + 130, {"visit": idx}), now + 1)
            elif key == tick.id:
                slot = q.state.history[tick.id].last_slot
                self.assertNotIn(slot, observed)
                observed.add(slot)
                q.apply(r, Done(), now + 1)
            elif idx % 83 == 9 and not r.attempts:
                q.fail(r, now + 1, "temporary")
                c["fault"] += 1
            elif idx % 97 == 41 and not r.checkpoint:
                q.apply(r, Yield({"point": 1}), now + 1)
            else:
                q.apply(r, Done(), now + 1)
            assert len(q.state.events) <= 60 and len(q.state.runs) <= 4
        self.assertEqual(len(observed), 7 * 24 * 12)

        self.assertGreater(c["wake"], 0)
        self.assertGreater(c["fault"], 0)
        self.assertGreater(c["resume"], 0)
