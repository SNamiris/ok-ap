from __future__ import annotations

import threading
import time
import unittest
from contextlib import ExitStack, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from src.combat import BaseChar, Combat, CombatPolicy, CombatScene, TeamManager
from src.combat.flash_defense import (
    FLASH_DEFENSE,
    FLASH_DODGE_KEY,
    FLASH_PARRY_KEY,
    CombatFlashDefense,
)
from src.combat.flash_response import FlashDefenseMonitor, FlashResponse, FlashSignal, FlashSignalKind
from src.combat.team_manager import TeamSlot
from src.tasks.trigger.auto_combat_task import AutoCombatTask


class TestFlashResponseUnit(unittest.TestCase):
    def test_fires_on_first_frame_and_ignores_repeated_frames_and_cues(self):
        resp = FlashResponse(60)
        f1, f2, f3, f4 = object(), object(), object(), object()
        detect = Mock(side_effect=["red", "red", "red", None, "yellow", "yellow"])

        self.assertEqual(resp.observe(f1, 1.00, detect), "red")
        self.assertIsNone(resp.observe(object(), 1.01, detect))
        # Same frame object ignored
        self.assertIsNone(resp.observe(f1, 1.03, detect))
        # Later samples of the same flash do not re-trigger.
        self.assertIsNone(resp.observe(f2, 1.03, detect))
        self.assertIsNone(resp.observe(f3, 1.06, detect))
        # Single None then gap resets for next flash
        self.assertIsNone(resp.observe(f4, 1.10, detect))
        f5, f6 = object(), object()
        self.assertEqual(resp.observe(f5, 1.35, detect), "yellow")
        self.assertIsNone(resp.observe(f6, 1.38, detect))
        self.assertEqual(detect.call_count, 6)

    def test_low_sample_rate_1hz_suppresses_repeats_within_adaptive_window(self):
        resp = FlashResponse(1)
        f1, f2, f3 = object(), object(), object()
        detect = Mock(return_value="red")

        self.assertEqual(resp.observe(f1, 1.0, detect), "red")
        self.assertIsNone(resp.observe(f2, 2.05, detect))
        self.assertIsNone(resp.observe(f3, 3.10, detect))
        self.assertEqual(resp.observe(object(), 5.0, detect), "red")


class _TimedAutoCombatTask(AutoCombatTask):
    now: float


class TestCombatInterruptActionAndAutoCombatFlash(unittest.TestCase):
    def _make_task(self):
        hwnd_window = SimpleNamespace(hwnd=1001, top_hwnd=1001)
        executor = SimpleNamespace(
            _frame=object(),
            frame=object(),
            scene=CombatScene(),
            debug=False,
            interaction=SimpleNamespace(hwnd_window=hwnd_window, click=Mock()),
            reset_scene=Mock(),
        )
        task = _TimedAutoCombatTask(executor, SimpleNamespace(tr=str))
        task.now = 10.0
        task.active_time = lambda: task.now
        task.send_key = Mock(return_value=True)
        task.click = Mock(return_value=True)
        return task

    def test_trigger_retries_without_blocking_other_tasks_and_respects_stop(self):
        task = self._make_task()
        task.executor.device_manager = SimpleNamespace(hwnd_window=SimpleNamespace(exists=True))
        task._sync_listener = Mock()
        task.combat.combat_once = Mock(
            side_effect=[RuntimeError("capture"), RuntimeError("second"), True, TaskDisabledException()]
        )
        task.run()
        task.run()
        self.assertEqual(task.combat.combat_once.call_count, 1)
        task.now += 1
        task.run()
        task.now += 1
        task.run()
        self.assertEqual(task.combat.combat_once.call_count, 2)
        task.now += 1
        task.run()
        self.assertEqual(task.combat.combat_once.call_count, 3)
        with self.assertRaises(TaskDisabledException):
            task.run()

    def test_auto_combat_locks_once_before_scheduler_when_entry_is_unlocked(self):
        for entered, already_locked in ((False, False), (True, True), (True, False)):
            with self.subTest(entered=entered, already_locked=already_locked):
                task = self._make_task()
                actions = Mock()
                task.middle_click = actions.middle_click
                task.next_frame = actions.next_frame
                task.use_sleep_check = Mock(side_effect=lambda *_: nullcontext())
                task.combat.detect_enter_combat = Mock(return_value=entered)
                task.combat.load_chars = Mock(return_value=True)
                task.combat._create_scheduler = Mock(
                    return_value=SimpleNamespace(policy=CombatPolicy(), run=actions.run)
                )
                task.combat.combat_end = Mock()

                with patch(
                    "src.combat.combat.has_kibo_target_lock",
                    return_value=already_locked,
                ) as check_lock:
                    task.run()

                locking = (
                    [
                        call.middle_click(name="acquire target", down_time=0.05, after_sleep=0.20),
                        call.next_frame(),
                    ]
                    if entered and not already_locked
                    else []
                )
                self.assertEqual(actions.mock_calls, locking + ([call.run()] if entered else []))
                self.assertEqual(check_lock.call_count, int(entered))

    def test_interrupt_action_respects_uninterruptible_frame_action_guard(self):
        triggered = []

        def fake_interrupt():
            triggered.append("flash")
            return True

        task = self._make_task()
        manager = TeamManager()
        manager.team_state = lambda frame: (True, 0, 3)
        manager.observe = Mock(return_value=(TeamSlot(char_name="Starborn"), TeamSlot(), TeamSlot()))
        combat = Combat(task, team_manager=manager, interrupt_action=fake_interrupt)
        combat.detect_in_combat = lambda: True
        self.assertTrue(combat.in_combat())

        with combat.uninterruptible():
            self.assertFalse(combat.handle_frame_action())
        self.assertEqual(triggered, [])

        with combat.uninterruptible(frame_action=False):
            self.assertTrue(combat.handle_frame_action())
        self.assertEqual(triggered, ["flash"])

    def test_respond_to_flash_sends_dodge_or_parry_and_emits_event(self):
        task = self._make_task()
        task.config = {
            FLASH_DEFENSE: True,
            FLASH_DODGE_KEY: "lshift",
            FLASH_PARRY_KEY: "mouse_right",
        }
        defense = CombatFlashDefense(task.combat, task._flash_settings())
        task.combat.state.active = True
        task.combat.state.reset_team(3)
        task.combat.state.set_current(0, 10.0)

        with (
            patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=1001),
            patch("src.combat.flash_defense.read_combat_flash", side_effect=["red", "yellow"]),
        ):
            monitor = defense._make_monitor()
            task.combat.flash_monitor = monitor
            task.executor._frame = object()
            self.assertTrue(monitor.step_once())
            task.send_key.assert_called_once_with("lshift", down_time=0.08, after_sleep=0)

            events = task.combat.state.events.drain()
            self.assertEqual([e.name for e in events], ["combat.flash_red"])

            task.now += 0.25
            shared_frame = task.executor._frame = object()
            self.assertTrue(monitor.step_once())
            task.executor.interaction.click.assert_called_once_with(key="right", down_time=0.08)
            task.click.assert_not_called()
            task.executor.reset_scene.assert_not_called()
            self.assertIs(task.executor._frame, shared_frame)

            events = task.combat.state.events.drain()
            self.assertEqual([e.name for e in events], ["combat.flash_yellow"])

    def test_flash_send_rechecks_mask_when_character_enters_protected_action(self):
        task = self._make_task()
        combat = task.combat
        defense = CombatFlashDefense(combat, task._flash_settings())
        combat.state.active = True
        combat.state.reset_team(1)
        combat.state.set_current(0, task.active_time())
        current = BaseChar(combat, 0)
        combat.chars = [current]
        ready_to_send = threading.Event()
        results = []

        def defend():
            if defense._can_run_flash_monitor():
                ready_to_send.set()
                results.append(defense._execute_flash_defense("red"))

        with patch.object(defense, "_is_game_foreground", return_value=True), ExitStack() as protection:
            with combat.input_lock:
                worker = threading.Thread(target=defend, daemon=True)
                worker.start()
                self.assertTrue(ready_to_send.wait(timeout=1))
                protection.enter_context(combat.uninterruptible())
            worker.join(timeout=1)
            self.assertFalse(worker.is_alive())
            self.assertEqual(results, [False])
            task.send_key.assert_not_called()
            self.assertEqual(combat.state.events.drain(), [])

    def test_respond_to_flash_retries_when_input_send_fails_and_blocks_after_success(self):
        task = self._make_task()
        task.config = {
            FLASH_DEFENSE: True,
            FLASH_DODGE_KEY: "lshift",
            FLASH_PARRY_KEY: "mouse_right",
        }
        defense = CombatFlashDefense(task.combat, task._flash_settings())
        task.combat.state.active = True
        task.combat.state.reset_team(3)
        task.combat.state.set_current(0, 10.0)
        task.send_key = Mock(side_effect=[False, True, True])

        with (
            patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=1001),
            patch("src.combat.flash_defense.read_combat_flash", return_value="red"),
        ):
            monitor = defense._make_monitor()
            task.combat.flash_monitor = monitor
            # Sample 1: send fails; allow a retry on a new frame.
            task.executor._frame = object()
            self.assertFalse(monitor.step_once())
            # Sample 2: same flash still visible; retry succeeds.
            task.now += 0.03
            task.executor._frame = object()
            self.assertTrue(monitor.step_once())
            # Sample 3: successful response is not repeated.
            task.now += 0.03
            task.executor._frame = object()
            self.assertFalse(monitor.step_once())

        self.assertEqual(task.send_key.call_count, 2)
        self.assertEqual([e.name for e in task.combat.state.events.drain()], ["combat.flash_red"])

    def test_respond_to_flash_withholds_input_and_resets_if_focus_lost_before_send(self):
        task = self._make_task()
        task.config = {
            FLASH_DEFENSE: True,
            FLASH_DODGE_KEY: "lshift",
            FLASH_PARRY_KEY: "mouse_right",
        }
        defense = CombatFlashDefense(task.combat, task._flash_settings())
        task.combat.state.active = True
        task.combat.state.reset_team(3)
        task.combat.state.set_current(0, 10.0)

        fg_values = iter([1001, 9999, 1001, 1001])

        with (
            patch("src.combat.flash_defense.win32gui.GetForegroundWindow", side_effect=lambda: next(fg_values)),
            patch("src.combat.flash_defense.read_combat_flash", return_value="red"),
        ):
            monitor = defense._make_monitor()
            task.combat.flash_monitor = monitor
            # Focus is lost before input and then restored on the next frame.
            task.executor._frame = object()
            self.assertFalse(monitor.step_once())
            task.send_key.assert_not_called()
            task.now += 0.03
            task.executor._frame = object()
            self.assertTrue(monitor.step_once())
            task.send_key.assert_called_once_with("lshift", down_time=0.08, after_sleep=0)


class TestAsyncFlashDefenseMonitor(unittest.TestCase):
    def test_signals_control_pause_mode_and_manual_trigger(self):
        triggered: list[str] = []
        now = 1.0
        frames = iter([object(), object(), object(), object(), object(), object()])

        monitor = FlashDefenseMonitor(
            FlashResponse(60),
            get_frame=lambda: next(frames, None),
            get_time=lambda: now,
            detect=lambda _f: "red",
            on_flash=lambda color: triggered.append(color) or True,
        )

        # Pause suppresses visual observation, resume restores it
        monitor.pause("cutscene")
        self.assertFalse(monitor.step_once())
        self.assertTrue(monitor.paused)
        self.assertEqual(triggered, [])

        monitor.resume("done")
        monitor.set_mode(allow_red=False, allow_yellow=True)
        # Visual red is suppressed by mode
        self.assertFalse(monitor.step_once())
        now += 0.05
        self.assertFalse(monitor.step_once())
        self.assertEqual(triggered, [])

        # Manual trigger respects mode: red ignored, yellow fires
        monitor.trigger("red")
        self.assertFalse(monitor.step_once())
        monitor.trigger("yellow")
        self.assertTrue(monitor.step_once())
        self.assertEqual(triggered, ["yellow"])

        # Re-enable red and fire on the first frame after reset.
        monitor.set_mode(allow_red=True)
        monitor.reset()
        now += 0.05
        self.assertTrue(monitor.step_once())
        self.assertEqual(triggered, ["yellow", "red"])

    def test_auto_combat_runs_flash_defense_async_while_char_perform_is_blocked(self):
        hwnd_window = SimpleNamespace(hwnd=1001, top_hwnd=1001)
        executor = SimpleNamespace(
            _frame=object(),
            frame=object(),
            scene=CombatScene(),
            debug=False,
            paused=False,
            exit_event=threading.Event(),
            interaction=SimpleNamespace(hwnd_window=hwnd_window, click=Mock()),
            reset_scene=Mock(),
        )
        task = AutoCombatTask(executor, SimpleNamespace(tr=str))
        task.config = {
            FLASH_DEFENSE: True,
            FLASH_DODGE_KEY: "lshift",
            FLASH_PARRY_KEY: "mouse_right",
            "闪光采样频率（Hz）": 120,
        }
        task.send_key = Mock(return_value=True)
        task.click = Mock(return_value=True)
        task.active_time = time.monotonic

        perform_started = threading.Event()
        release_perform = threading.Event()
        combat_active = True

        def enter_combat():
            task.combat.state.active = True
            task.combat.state.reset_team(3)
            task.combat.state.set_current(0, task.active_time())
            return True

        def perform():
            perform_started.set()
            release_perform.wait(timeout=2.0)

        task.use_sleep_check = Mock(side_effect=lambda *_: nullcontext())
        task.combat.in_combat = enter_combat
        task.combat._create_scheduler = Mock(
            return_value=SimpleNamespace(
                policy=CombatPolicy(auto_lock=False),
                run=perform,
            )
        )
        task.combat.combat_end = Mock()

        def next_frame_gen():
            while combat_active:
                executor._frame = object()
                yield "red"

        colors = next_frame_gen()
        with (
            patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=1001),
            patch("src.combat.flash_defense.read_combat_flash", side_effect=lambda _f: next(colors)),
        ):
            runner = threading.Thread(target=task.run, daemon=True)
            runner.start()
            self.assertTrue(perform_started.wait(timeout=1.0))

            # Wait for background monitor to detect red flash while perform is blocked
            deadline = time.monotonic() + 1.0
            while task.send_key.call_count == 0 and time.monotonic() < deadline:
                executor._frame = object()
                time.sleep(0.01)

            self.assertGreaterEqual(task.send_key.call_count, 1)
            task.send_key.assert_called_with("lshift", down_time=0.08, after_sleep=0)

            # Send an explicit parry signal into the running monitor while perform is still blocked
            self.assertTrue(task.send_flash_signal(FlashSignal(FlashSignalKind.TRIGGER, color="yellow")))
            events = []
            deadline = time.monotonic() + 1.0
            while "combat.flash_yellow" not in events and time.monotonic() < deadline:
                events.extend(e.name for e in task.combat.state.events.drain())
                time.sleep(0.01)

            executor.interaction.click.assert_called_once_with(key="right", down_time=0.08)
            task.click.assert_not_called()
            self.assertIn("combat.flash_red", events)
            self.assertIn("combat.flash_yellow", events)

            combat_active = False
            release_perform.set()
            runner.join(timeout=2.0)
            self.assertFalse(runner.is_alive())
            self.assertIsNone(task.combat.flash_monitor)

    def test_disallowed_color_and_pre_send_exception_reset_confirmation(self):
        response = FlashResponse(60)
        on_flash = Mock(side_effect=[RuntimeError("before send"), True])
        t = [0.0]

        def next_t():
            t[0] += 0.05
            return t[0]

        monitor = FlashDefenseMonitor(
            response,
            get_frame=object,
            get_time=next_t,
            detect=lambda _f: "red",
            on_flash=on_flash,
        )
        monitor.send_signal(FlashSignal(FlashSignalKind.SET_MODE, allow_red=False, allow_yellow=True))
        self.assertFalse(monitor.step_once())
        self.assertFalse(response._confirmed)

        monitor.send_signal(FlashSignal(FlashSignalKind.SET_MODE, allow_red=True, allow_yellow=True))
        with self.assertRaises(RuntimeError):
            monitor.step_once()
        self.assertFalse(response._confirmed)
        self.assertTrue(monitor.step_once())
        self.assertTrue(response._confirmed)

    def test_capture_flash_frame_avoids_self_frame_invalidates_scene_and_blocks_stale_monitor(self):
        hwnd_window = SimpleNamespace(hwnd=1001, top_hwnd=1001)
        scene = CombatScene()
        executor = SimpleNamespace(
            _frame=None,
            scene=scene,
            debug=False,
            paused=False,
            exit_event=threading.Event(),
            interaction=SimpleNamespace(hwnd_window=hwnd_window),
            reset_scene=Mock(),
        )
        task = AutoCombatTask(executor, SimpleNamespace(tr=str))
        task.send_key = Mock(return_value=True)
        task.click = Mock(return_value=True)
        defense = CombatFlashDefense(task.combat, task._flash_settings())
        scene.checked.add(task.combat)
        task.executor.can_capture = Mock(return_value=False)
        task.next_frame = Mock(side_effect=AssertionError("must not call next_frame"))
        self.assertIsNone(defense._capture_flash_frame())

        stale_monitor = FlashDefenseMonitor(
            FlashResponse(60),
            get_frame=lambda: None,
            get_time=lambda: 1.0,
            detect=lambda _f: None,
            on_flash=lambda _c: False,
        )
        stale_monitor._stop_event.set()
        new_frame = object()
        task.executor.can_capture = Mock(return_value=True)
        task.executor.method = SimpleNamespace(get_frame=Mock(return_value=new_frame))
        self.assertIsNone(defense._capture_flash_frame(stale_monitor))
        self.assertIsNone(task.executor._frame)

        self.assertIs(defense._capture_flash_frame(), new_frame)
        self.assertIs(task.executor._frame, new_frame)
        self.assertNotIn(task.combat, scene.checked)

        task.combat.state.active = True
        with patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=1001):
            self.assertFalse(defense._execute_flash_defense("red", monitor=stale_monitor))
        task.send_key.assert_not_called()

    def test_execute_flash_defense_propagates_send_key_down_failure(self):
        hwnd_window = SimpleNamespace(hwnd=1001, top_hwnd=1001)
        interaction = SimpleNamespace(
            hwnd_window=hwnd_window,
            send_key_down=Mock(return_value=False),
            send_key_up=Mock(),
        )
        executor = SimpleNamespace(
            _frame=None,
            scene=CombatScene(),
            debug=False,
            paused=False,
            exit_event=threading.Event(),
            interaction=interaction,
            reset_scene=Mock(),
        )
        task = AutoCombatTask(executor, SimpleNamespace(tr=str))
        task.combat.state.active = True
        defense = CombatFlashDefense(task.combat, task._flash_settings())
        with patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=1001):
            self.assertFalse(defense._execute_flash_defense("red"))
        interaction.send_key_down.assert_called_once_with("lshift")
        interaction.send_key_up.assert_not_called()
        self.assertEqual(task.combat.state.events.drain(), [])
