"""Run the real queue with an offline task, simulated Win32 input and a deterministic clock."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from src.core.base_mixin.runtime_mixin import FocusRecoveryFailed
from src.interaction.game_interaction import GameInteraction
from src.interaction.key import InputReleaseError
from src.interaction.mouse import InputFocusError
from src.route.navigation import RouteFocusError
from src.super_queue.control import prepare_start
from src.super_queue.model import Plan
from src.super_queue.scheduler import Done
from src.tasks.queue_members import ReviewRequired
from tests.test_super_queue_host import QueueFixture


class QueueFocusTests(QueueFixture):
    def setUp(self):
        super().setUp()
        self.now = 0.0
        self.window = SimpleNamespace(hwnd=42)
        self.device = Mock(spec=GameInteraction, hwnd_window=self.window, has_held_inputs=False)
        self.executor.interaction = self.device
        self.executor.device_manager.hwnd_window = self.window
        self.executor.exit_event = None
        self.executor.sleep.side_effect = self.advance
        self.host.sleep.side_effect = self.advance
        self.host.active_time = lambda: self.now
        self.host.start_ensure_main_timeout = 0.5
        self.host.next_frame = Mock(return_value="hud")
        self.host.is_loading_screen = Mock(side_effect=lambda frame: frame == "loading")
        self.host._known_screen = Mock(side_effect=lambda frame: frame == "hud")
        self.host._handle_bond_level_up = Mock(return_value=False)
        self.child.queue_replay_safe = True
        self.focus = self.enterContext(patch("src.core.base_mixin.runtime_mixin.ensure_foreground", return_value=True))
        self.lost = InputFocusError("lost", hwnd=42)

    def advance(self, seconds):
        self.now += seconds

    def start(self, *, peer=False, retries=0, stall_timeout=0):
        member = replace(self.member, retries=retries, retry_interval=0, stall_timeout=stall_timeout)
        rows = (member, member.copy_row()) if peer else (member,)
        prepare_start(self.host, Plan(rows, production=False, repeat=False))
        return self.host.run()

    def test_releases_before_new_frames_and_reenters_the_same_safe_dispatch_once(self):
        events = []

        def task():
            ctx = self.child.queue_context
            events.append((ctx.run.id, self.host.current_action_token(), dict(ctx.checkpoint)))
            if len(events) == 1:
                self.device.has_held_inputs = True
                ctx.boundary({"next": 2})
                raise self.lost

        def release():
            events.append("up")
            self.device.has_held_inputs = False

        self.child.run.side_effect = task
        self.device.release_held_inputs.side_effect = release
        self.host.next_frame.side_effect = [None, "loading", "unknown", "hud"]
        self.focus.side_effect = lambda *a, **kw: events.append("focus") or True
        self.assertEqual(self.start().status, "completed")
        self.assertEqual(events[1:3], ["up", "focus"])
        self.assertEqual(events[-1], (*events[0][:2], {"next": 2}))
        self.assertEqual(self.host._known_screen.call_args_list, [call("unknown"), call("hud")])
        self.assertEqual(self.host.dispatch_seq, 1)
        self.assertEqual(self.child.run.call_count, 2)

    def test_second_loss_uses_the_regular_retry_budget(self):
        self.child.run.side_effect = [RouteFocusError("blocked"), self.lost, True]
        self.assertEqual(self.start(retries=1).status, "completed")
        self.assertEqual(self.child.run.call_count, 3)
        self.assertEqual(self.host.dispatch_seq, 2)

    def test_non_replayable_task_only_hands_off_after_confirmation(self):
        self.child.queue_replay_safe = False
        self.child.run.side_effect = [InputFocusError("covered", hwnd=42, activate=False), True]
        self.assertEqual(self.start(peer=True, retries=2).status, "partial")
        self.assertEqual(self.child.run.call_count, 2)
        self.assertEqual(self.focus.call_args_list, [call(42, activate=False)] * 2)

    def test_cannot_reenter_or_handoff_on_unknown_screen_or_changed_device(self):
        self.child.run.side_effect = self.lost
        self.host.next_frame.return_value = "unknown"
        with self.assertRaises(FocusRecoveryFailed):
            self.start(peer=True)
        self.child.run.assert_called_once()

        def swap():
            self.executor.interaction = Mock(spec=GameInteraction, hwnd_window=self.window)
            return "hud"

        self.host.next_frame.side_effect = swap
        with self.assertRaises(FocusRecoveryFailed):
            self.start(peer=True)
        self.assertEqual(self.child.run.call_count, 2)

    def test_failed_release_stops_before_any_screen_or_focus_operation(self):
        self.device.has_held_inputs = True
        self.device.release_held_inputs.side_effect = InputReleaseError("still held")
        self.child.run.side_effect = self.lost
        with self.assertRaises(InputReleaseError):
            self.start(peer=True)
        self.focus.assert_not_called()
        self.host.next_frame.assert_not_called()
        self.child.run.assert_called_once()

    def test_unconfirmed_settlement_takes_priority_over_focus_recovery(self):
        def payment():
            self.child.queue_context.pending_review = "charged?"
            raise self.lost

        self.child.run.side_effect = payment
        with self.assertRaisesRegex(ReviewRequired, "charged"):
            self.start(peer=True)
        self.focus.assert_not_called()
        self.child.run.assert_called_once()

    def test_result_or_skip_during_recovery_cannot_replay_work(self):
        def work():
            if not skip:
                self.child.queue_context.result = Done()
            raise self.lost

        def capture():
            if skip:
                self.host.request_skip(self.host.current_action_token())
            return "hud"

        self.host.next_frame.side_effect = capture
        self.child.run.side_effect = work
        for skip in (False, True):
            self.child.run.reset_mock()
            self.start()
            self.child.run.assert_called_once()
            self.assertEqual(self.host.snapshot.history[self.member.id].result, "skipped" if skip else "done")

    def test_cancel_during_recovery_does_not_resume(self):
        self.host.next_frame.side_effect = TaskDisabledException()
        self.child.run.side_effect = self.lost
        with self.assertRaises(TaskDisabledException):
            self.start(peer=True)
        self.child.run.assert_called_once()
        self.assertIsNone(self.host.queue_context)

    def test_nonlocal_and_changed_handles_never_activate(self):
        for device, error in ((Mock(), self.lost), (self.device, InputFocusError("other", hwnd=99))):
            self.executor.interaction = device
            self.child.run.reset_mock()
            self.child.run.side_effect = error
            with self.assertRaises(InputFocusError):
                self.start(peer=True)
            self.child.run.assert_called_once()
        self.focus.assert_not_called()

    def test_stall_budget_is_checked_after_the_original_screen_is_verified(self):
        def work():
            self.advance(1.1)
            raise self.lost

        self.child.run.side_effect = work
        self.assertEqual(self.start(stall_timeout=1).status, "partial")
        self.assertEqual(self.host.snapshot.history[self.member.id].result, "failed")
        self.host._known_screen.assert_called_once_with("hud")
        self.child.run.assert_called_once()
