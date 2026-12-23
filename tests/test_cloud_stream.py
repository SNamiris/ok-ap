"""Offline lobby actions and retries. Never open a browser or spend any cloud time."""

import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from cloud import stream_recovery as stream
from src.account.session import SessionLost, bind_session


class CloudStreamTests(unittest.TestCase):
    def setUp(self):
        self.dm = SimpleNamespace(cloud_auto_start=False)
        self.capture = Mock()
        self.session = self.capture.session
        self.session.connected.return_value = True
        self.capture.get_frame.return_value = None
        self.clock = 0.0
        self.actions = []
        self.statuses = []
        self.exit_event = threading.Event()

    def enter(self, phases, *, frame_after=1, result="entering", on_status=None, **kwargs):
        reads = iter(phases)
        self.capture.get_frame.side_effect = [None] * frame_after + [object()]

        def page(session, action="read", phase=None):
            if action == "read":
                return next(reads)
            self.actions.append((action, phase))
            return result

        def wait(duration):
            self.clock += duration

        with patch.object(stream, "_page", side_effect=page):
            return stream.enter_cloud_stream(
                self.session,
                self.capture,
                exit_event=self.exit_event,
                device_manager=self.dm,
                on_status=on_status or (lambda phase, message: self.statuses.append(phase)),
                wait=wait,
                clock=lambda: self.clock,
                **kwargs,
            )

    def test_initial_start_requires_explicit_permission_but_resume_does_not(self):
        self.assertEqual(self.enter(["start"]), (False, True, stream.ENTER_ERROR_MESSAGES["manual"]))
        self.assertEqual(self.actions, [])
        self.assertEqual(self.statuses, [])
        self.assertEqual(self.enter(["resume", "queue", "queue", "play"]), (True, True, None))
        self.assertEqual(self.actions, [("enter", "resume")])
        self.assertEqual(self.statuses, ["resume", "queue", "play"])

    def test_resume_cannot_fall_through_to_new_stream(self):
        self.assertEqual(
            self.enter(["resume", "start"], result="start"), (False, True, stream.ENTER_ERROR_MESSAGES["manual"])
        )
        self.assertEqual(self.actions, [("enter", "resume")])

    def test_recheck_permission_on_click_and_on_retry(self):
        self.dm.cloud_auto_start = True

        def turn_off(phase, message):
            self.dm.cloud_auto_start = False

        self.assertFalse(self.enter(["start"], on_status=turn_off)[0])
        self.assertEqual(self.actions, [])
        self.dm.cloud_auto_start = True
        self.assertFalse(self.enter(["start"] * 4, poll_interval=15, result="start")[0])
        self.assertEqual(self.actions, [("enter", "start")] * 3)
        self.assertEqual(self.clock, 45)

    def test_queue_survives_long_wait_and_transient_login_without_refresh(self):
        self.dm.cloud_auto_start = True
        phases = ["login", "lobby", "start", "queue", "queue", "play", "play"]
        self.assertEqual(self.enter(phases, frame_after=2, poll_interval=120), (True, True, None))
        self.assertEqual(self.actions, [("enter", "start")])
        self.assertEqual(self.statuses, ["lobby", "start", "queue", "play"])

    def test_existing_stream_never_touches_lobby(self):
        self.assertEqual(self.enter([], frame_after=0), (True, False, None))
        self.assertEqual(self.actions, [])

    def test_transient_play_without_a_frame_does_not_reset_click_budget(self):
        self.dm.cloud_auto_start = True
        self.assertFalse(self.enter(["start", "play"] * 25, frame_after=30, poll_interval=1)[0])
        self.assertEqual(self.actions, [("enter", "start")] * 3)
        self.assertEqual(self.clock, 48)

    def test_login_bounce_and_persistent_prompt_need_manual_login(self):
        self.assertEqual(self.enter(["resume", "login"])[2], stream.ENTER_ERROR_MESSAGES["login"])
        self.assertEqual(self.enter(["login", "login"], poll_interval=6)[2], stream.ENTER_ERROR_MESSAGES["login"])
        self.assertEqual(self.actions, [("enter", "resume")])

    def test_loading_timeout_and_error_refresh_budget(self):
        self.assertFalse(self.enter(["play", "play"], frame_after=3, poll_interval=stream.NO_FIELD_WAIT)[0])
        self.assertEqual(
            self.enter(["error"] * 4, poll_interval=stream.ERROR_WAIT, result="reloading")[2],
            stream.ENTER_ERROR_MESSAGES["error"],
        )
        self.assertEqual(self.actions, [("reload", "error"), ("lobby", "error"), ("reload", "error")])

    def test_cancel_or_window_close_never_clicks(self):
        self.assertEqual(self.enter(["resume"], on_status=lambda *_: self.exit_event.set()), (False, True, None))
        self.exit_event.clear()
        self.session.connected.return_value = False
        self.assertIn("已关闭", self.enter([])[2])
        self.assertEqual(self.actions, [])

    def recovery(self, phase, *, repeat, title=False):
        task = Mock()
        task.executor.device_manager = self.dm
        task.executor.interaction.capture = self.capture
        task._can_drive.return_value = True
        task.active_time.return_value = 0.0
        task.loop.return_value = range(3)
        if title:
            bind_session(task, "verified")
        pages = iter([phase, "play", "play", "play"])

        def page(session, action="read", phase=None):
            if action == "read":
                return next(pages)
            self.actions.append((action, phase))
            return "entering"

        self.capture.get_frame.return_value = object()
        with (
            patch.object(stream, "_page", side_effect=page),
            patch.object(stream, "party_and_minimap_visible", return_value=not title),
        ):
            stream.recover_stream(task, allow_start=repeat, title_point=lambda *_: (1, 2))

    def test_route_recovery_needs_both_repeat_and_permission_for_new_stream(self):
        self.recovery("start", repeat=True)
        self.assertEqual(self.actions, [])
        self.recovery("resume", repeat=True)
        self.dm.cloud_auto_start = True
        self.recovery("start", repeat=False)
        self.assertEqual(self.actions, [("enter", "resume")])
        self.recovery("start", repeat=True)
        self.assertEqual(self.actions[-1], ("enter", "start"))

    def test_recovery_cannot_reenter_title_with_old_verified_account(self):
        with self.assertRaises(SessionLost):
            self.recovery("resume", repeat=True, title=True)
