"""用模拟时钟和设备核对失焦恢复。禁止发送任何真实输入。"""

import unittest
from contextlib import nullcontext
from threading import Event
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException
from ok.task.exceptions import CaptureBusyException, CaptureException

from src.core.base_game_task import BaseGameTask
from src.core.base_mixin.runtime_mixin import FocusRecoveryFailed
from src.interaction.game_interaction import GameInteraction
from src.interaction.mouse import InputFocusError


class InputFocusTest(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.window = SimpleNamespace(hwnd=42)
        self.device = Mock(spec=GameInteraction, hwnd_window=self.window, has_held_inputs=False)
        self.executor = Mock(
            interaction=self.device, current_job=None, exclusive_owner=None, exit_event=Event(), paused=False
        )
        self.executor.device_manager.hwnd_window = self.window
        self.executor.sleep.side_effect = self.advance
        self.task: Any = BaseGameTask(self.executor, SimpleNamespace(tr=str))
        self.task.active_time = lambda: self.now
        self.task.is_loading_screen = lambda frame: frame == "loading"
        self.recognize = Mock(side_effect=lambda frame: frame == "hud")
        self.focus = self.enterContext(patch("src.core.base_mixin.runtime_mixin.ensure_foreground", return_value=True))
        self.lost = InputFocusError("lost", hwnd=42)

    def advance(self, seconds):
        self.now += seconds

    def test_rechecks_foreground_after_recognition_and_discards_transient_frames(self):
        self.focus.side_effect = [False, False] + [True] * 7 + [False, True, True]
        self.executor.next_frame.side_effect = [
            CaptureBusyException(),
            CaptureException(),
            TimeoutError(),
            None,
            "loading",
            "unknown",
            "hud",
            "hud",
        ]
        self.task.recover_input_focus(self.lost, self.recognize)
        self.assertEqual(self.recognize.call_args_list, [call("unknown"), call("hud"), call("hud")])
        self.assertEqual(self.focus.call_args_list[-3:], [call(42, activate=x) for x in (False, True, False)])
        self.assertFalse(self.task._recovering_focus)
        self.assertFalse(self.task.in_sleep_check)
        self.assertEqual(self.device.method_calls, [])

    def test_pointer_mismatch_remains_passive_until_timeout(self):
        error = InputFocusError("covered", hwnd=42, activate=False)
        self.executor.next_frame.return_value = "unknown"
        with self.assertRaises(FocusRecoveryFailed) as caught:
            self.task.recover_input_focus(error, self.recognize, time_out=0.25)
        self.assertEqual(caught.exception.hwnd, 42)
        self.assertFalse(caught.exception.activate)
        self.assertAlmostEqual(self.now, 0.25)
        self.assertEqual(self.focus.call_args_list, [call(42, activate=False)] * 3)
        self.assertFalse(self.task._recovering_focus)

    def test_editor_manual_capture_nonlocal_or_held_input_never_activates(self):
        for obj, key, value in (
            (self.executor, "current_job", object()),
            (self.task, "_capturing", True),
            (self.window, "is_child_session", True),
            (self.executor, "interaction", Mock()),
            (self.device, "has_held_inputs", True),
            (self.device, "_retired", True),
            (self.window, "hwnd", 77),
        ):
            with self.subTest(key=key), patch.object(obj, key, value, create=True), self.assertRaises(InputFocusError):
                self.task.recover_input_focus(self.lost, self.recognize)
        self.focus.assert_not_called()
        self.executor.next_frame.assert_not_called()

    def test_paused_preset_owner_waits_without_activation_or_combat_callbacks(self):
        owner = self.task.preset_owner = SimpleNamespace(paused=True, in_sleep_check=False)

        def cancel(_):
            self.assertTrue(owner.in_sleep_check)
            raise TaskDisabledException()

        self.executor.sleep.side_effect = cancel
        with self.assertRaises(TaskDisabledException):
            self.task.recover_input_focus(self.lost, self.recognize)
        self.focus.assert_not_called()
        self.assertFalse(self.task._recovering_focus)
        self.assertFalse(owner.in_sleep_check)

    def test_pause_during_capture_discards_that_frame(self):
        def capture():
            if self.executor.next_frame.call_count == 1:
                self.task._paused = True
                return "old"
            return "hud"

        self.executor.next_frame.side_effect = capture
        self.executor.sleep.side_effect = lambda _: setattr(self.task, "_paused", False)
        self.task.recover_input_focus(self.lost, self.recognize)
        self.recognize.assert_called_once_with("hud")

    def test_capture_target_change_or_cancellation_stops_before_recognition(self):
        for name in ("device", "window", "exit"):

            def capture(name=name):
                if name == "device":
                    self.executor.interaction = Mock(spec=GameInteraction, hwnd_window=self.window)
                elif name == "window":
                    self.executor.device_manager.hwnd_window = SimpleNamespace(hwnd=42)
                else:
                    self.executor.exit_event.set()
                return "hud"

            self.executor.interaction = self.device
            self.executor.device_manager.hwnd_window = self.window
            self.executor.next_frame.side_effect = capture
            error = TaskDisabledException if name == "exit" else FocusRecoveryFailed
            with self.subTest(name=name), self.assertRaises(error):
                self.task.recover_input_focus(self.lost, self.recognize)
            self.assertFalse(self.task._recovering_focus)
        self.recognize.assert_not_called()

    def test_recognizer_failure_leaves_pending_focus_until_verified(self):
        session = self.task.queue_context = Mock(host=self.task)
        session.recovery.return_value = nullcontext()
        self.executor.next_frame.return_value = "hud"
        with self.assertRaises(ValueError):
            self.task.recover_input_focus(self.lost, Mock(side_effect=ValueError("interrupted")))
        self.assertIs(session.pending_focus, self.lost)
        self.assertFalse(self.task._recovering_focus)
        self.task.recover_input_focus(self.lost, self.recognize)
        self.assertIsNone(session.pending_focus)
        self.assertTrue(session.check_target.called)
