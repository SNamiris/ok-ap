"""Exercise scheduled launches with a simulated clock and the real plan and timing stores."""

import time
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok import TaskDisabledException

from src.super_queue import wake
from src.super_queue.control import prepare_start
from src.super_queue.model import PRODUCTION, Member, Plan, Schedule, prepare_wakes
from src.super_queue.scheduler import Done
from src.super_queue.store import TimingStore, load_plan, save_plan
from src.tasks.queue_members import ReviewRequired
from tests.test_super_queue_host import QueueFixture

AT = datetime(2026, 12, 18, 4, 5, tzinfo=UTC).timestamp()
DUE = Schedule(clock="04:05", wake=True)


class WakeHostTests(QueueFixture):
    def setUp(self):
        super().setUp()
        self.plans = self.root / "plans.json"
        self.enterContext(patch.object(wake, "QUEUE_PLANS_FILE", self.plans))
        self.enterContext(patch.object(wake, "QUEUE_TIMING_FILE", self.timing))
        self.now = AT
        clock = SimpleNamespace(time=lambda: self.now, strftime=time.strftime, localtime=time.localtime)
        self.enterContext(patch("src.tasks.onetime.super_queue_task.time", clock))
        self.host.active_time = lambda: self.now
        self.host.sleep.side_effect = self.advance
        self.host.loop = Mock(return_value=range(32))

    def advance(self, seconds):
        self.now += seconds

    def save(self, *rows):
        plan = prepare_wakes(Plan(rows, offset=0), None, now=AT - 1)
        self.assertTrue(save_plan("batch", plan, self.plans))
        return load_plan("batch", self.plans)

    def arm(self, plan):
        trigger = wake.next_wakes(self.now)[0]
        self.assertEqual(trigger["due"], self.now)
        prepare_start(self.host, plan, wake_token=trigger["token"])
        return trigger["token"]

    def test_timed_action_waits_for_step_boundary_and_timed_group_waits_for_group_boundary(self):
        def step(count, **kwargs):
            return Member("task", self.member.target, options={"count": count}, **kwargs)

        self.now = AT - 2
        schedule = replace(DUE, grace=0, wake=False)
        active = Member("group", "active", children=(step(1), step(2), step(3)))
        timed = Member("group", "timed", children=(step(5), step(6)), schedule=schedule)
        extra = step(4, schedule=schedule)
        seen = []

        def work():
            number = self.child.config["count"]
            seen.append(number)
            if number == 2:
                self.now = AT
                self.assertFalse(self.child.queue_context.boundary({"next": 1}))
                seen.append("end")
            elif number == 4:
                self.advance(20)

        self.child.run.side_effect = work
        prepare_start(self.host, Plan((active, timed, extra), production=False, repeat=False, offset=0))
        self.assertEqual(self.host.run().status, "completed")
        self.assertEqual(seen, [1, 2, "end", 4, 3, 5, 6])
        self.assertEqual(self.host.snapshot.history[timed.id].last_slot, AT)

    def test_wake_claims_only_due_rows_once_even_if_stopped(self):
        timed = replace(self.member.copy_row(), schedule=DUE)
        group = Member("group", "daily", children=(self.member.copy_row(),), schedule=DUE)
        later = replace(timed.copy_row(), schedule=replace(DUE, clock="04:06"))
        disabled = replace(self.member.copy_row(), schedule=DUE, enabled=False)
        plan = self.save(self.member, timed.copy_row(), timed, group, disabled, later)
        self.assertFalse(plan.members[1].schedule.wake)
        with self.home.edit() as ledger:
            ledger.request(350000, 3)
        token = self.arm(plan)
        with patch("src.tasks.onetime.super_queue_task.TerminalRunner") as runner:
            outcome = self.host.run()
        runner.assert_not_called()
        self.assertEqual(outcome.results, ((timed.id, Done()), (group.id, Done())))
        self.assertEqual(self.child.run.call_count, 2)
        self.assertEqual({k: h.last_slot for k, h in TimingStore(plan).load().items()}, {timed.id: AT, group.id: AT})
        self.assertNotIn(PRODUCTION.id, self.host.snapshot.history)
        self.host.ensure_main.assert_not_called()
        self.assertIsNone(wake.resolve_wake(token, self.now))
        self.assertEqual(wake.next_wakes(self.now)[0]["due"], AT + 60)

        # The later row is eligible on the next wake. Once claimed, cancellation must not replay it.
        self.now = AT + 60
        token = self.arm(plan)
        self.child.run.reset_mock()

        def interrupt():
            self.assertEqual(TimingStore(plan).load()[later.id].last_slot, AT + 60)
            raise TaskDisabledException()

        self.child.run.side_effect = interrupt
        with self.assertRaises(TaskDisabledException):
            self.host.run()
        prepare_start(self.host, plan, wake_token=token)
        with self.assertRaises(ReviewRequired):
            self.host.run()
        self.child.run.assert_called_once()
        self.assertFalse(self.host.wake_active)
        self.assertIsNone(self.host.pending_wake_token)
        self.assertEqual(wake.next_wakes(self.now)[0]["due"], AT + 86400)

    def test_pending_order_consumes_the_new_slot_without_refreshing_cooldown(self):
        schedule = replace(DUE, mode="interval", day="2026-12-18", interval=60)
        order = Member("order", "350000", options={"quantity": 3})
        group = Member("group", "orders", children=(order,), cooldown=600, schedule=schedule)
        plan = self.save(group)
        self.arm(plan)
        self.assertEqual(self.host.run().results, ((group.id, Done()),))
        first = TimingStore(plan).load()[group.id]
        self.assertEqual(wake.next_wakes(self.now)[0]["due"], AT + 600)
        self.advance(600)
        self.arm(plan)
        self.assertEqual(self.host.run().results, ((group.id, Done("pending")),))
        after = TimingStore(plan).load()[group.id]
        self.assertEqual(after.last_slot, AT + 600)
        self.assertEqual((after.start, after.end), (first.start, first.end))
        self.assertEqual([(r.owner, r.remaining) for r in self.home.read().pending], [(order.id, 3)])
        self.assertEqual(wake.next_wakes(self.now)[0]["due"], AT + 660)
