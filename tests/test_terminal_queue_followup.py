"""Queue timing and restart boundaries with game-side receipts and no external account."""

from dataclasses import replace
from unittest.mock import patch

from ok import TaskDisabledException

from src.super_queue.model import Member, production_group
from src.tasks.queue_members import ReviewRequired
from tests.test_terminal_dispatch import BOARD, BRICK, CARVING, WOOD, TerminalQueueFixture, order


class TerminalFollowupTests(TerminalQueueFixture):
    def test_cycle_releases_control_to_an_independent_peer_and_does_not_double_automate(self):
        self.live[WOOD] = 15
        group = production_group("cycle")
        events = []
        self.child.run.side_effect = lambda: events.append((list(self.starts), self.worker.receipts))
        self.finish(order(CARVING), group, self.member, production=True)
        self.assertEqual(events, [([(BOARD, 5)], 0)])
        self.assertEqual(self.starts, [(BOARD, 5), (CARVING, 1)])
        self.assertEqual(self.worker.receipts, 1)
        self.assertEqual(self.claim.call_count, 2)
        self.assertEqual(self.bag_scan.call_count, 2)
        self.assertIsNone(self.host.snapshot.history["production"].start)
        self.assertFalse(self.host.snapshot.runs)
        self.assertEqual(len(self.home.read().requests), 1)

    def test_later_order_does_not_inherit_the_previous_materials_backoff(self):
        self.live[WOOD] = 6
        later = Member("order", str(BOARD), cooldown=10)
        start = self.now
        self.finish(later)
        plan_id = self.host.snapshot.plan.id
        self.worker.finish()
        self.finish(self.round)
        self.assertFalse(self.home.read().pending)

        first = order(BRICK, 2)
        history = self.finish(first, later, id=plan_id)
        self.assertEqual(history[later.id].start, start + later.cooldown)
        self.assertEqual(self.starts, [(BOARD, 1)] * 2)
        self.assertEqual(self.worker.receipts, 1)
        self.assertEqual([r.owner for r in self.home.read().pending], [first.id, later.id])

    def test_interrupted_start_blocks_relaunch_before_any_retry_or_followup(self):
        self.live[WOOD] = 3
        submit = self.worker.enqueue

        def interrupt(batch, before_start):
            self.assertFalse(self.host.queue_context.retry_allowed)
            submit(batch, before_start)
            raise TaskDisabledException()

        with patch.object(self.worker, "enqueue", side_effect=interrupt), self.assertRaises(TaskDisabledException):
            self.finish(order(BOARD), replace(self.round, retries=2), self.member, production=False)
        before = self.home.read()
        self.assertIsNotNone(before.starting)
        self.claim.reset_mock()
        self.host.ensure_main.reset_mock()
        for enabled, members in ((False, (self.round,)), (True, (self.member, self.round))):
            with self.subTest(production=enabled), self.assertRaises(ReviewRequired):
                self.finish(*members, production=enabled)
        self.host.ensure_main.assert_not_called()
        self.child.run.assert_not_called()
        self.claim.assert_not_called()
        self.assertEqual(self.starts, [(BOARD, 1)])
        self.assertEqual(self.home.read(), before)
        history, _ = self.run_board()
        self.assertEqual(history.result, "failed")
        self.scan.assert_not_called()
        self.claim.assert_not_called()
        self.assertEqual(self.home.read(), before)
