from __future__ import annotations

import threading
import time
import unittest
from contextlib import ExitStack, contextmanager, nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from src.combat import BaseChar, Combat, CombatPolicy, CombatScene, TeamManager
from src.combat.flash_defense import (
    FLASH_DEFENSE,
    FLASH_DODGE_ENABLED,
    FLASH_DODGE_KEY,
    FLASH_PARRY_ENABLED,
    FLASH_PARRY_KEY,
    FLASH_SAMPLE_HZ,
    CombatFlashDefense,
    FlashDefenseSettings,
    register_flash_settings_provider,
)
from src.combat.flash_response import FlashDefenseMonitor, FlashResponse, FlashSignal, FlashSignalKind
from src.combat.team_manager import TeamSlot
from src.core.config_migration import migrate_flash_defense_config
from src.tasks.trigger.auto_combat_task import AutoCombatTask
from src.tasks.trigger.auto_flash_defense_task import AutoFlashDefenseTask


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

    def test_auto_combat_checks_the_first_lock_result_before_scheduler(self):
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
                self.assertEqual(check_lock.call_count, int(entered) + int(entered and not already_locked))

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
        defense = CombatFlashDefense(task.combat, FlashDefenseSettings(enabled=True))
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
        defense = CombatFlashDefense(task.combat, FlashDefenseSettings(enabled=True))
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
        defense = CombatFlashDefense(task.combat, FlashDefenseSettings(enabled=True))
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
        flash_settings = FlashDefenseSettings(enabled=True, sample_hz=120)
        register_flash_settings_provider(lambda: flash_settings)
        self.addCleanup(register_flash_settings_provider, None)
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


class TestStandaloneAutoFlashDefenseTask(unittest.TestCase):
    def _make_executor(self):
        hwnd_window = SimpleNamespace(hwnd=1001, top_hwnd=1001)
        executor = SimpleNamespace(
            _frame=object(),
            frame=object(),
            scene=CombatScene(),
            debug=False,
            paused=False,
            exit_event=threading.Event(),
            interaction=SimpleNamespace(hwnd_window=hwnd_window, click=Mock(return_value=True)),
            reset_scene=Mock(),
        )
        executor.can_capture = Mock(return_value=True)
        executor.method = SimpleNamespace(get_frame=Mock(side_effect=lambda **_: executor._frame))
        return executor

    def test_standalone_task_detects_flashes_and_respects_sub_switches(self):
        executor = self._make_executor()
        task = AutoFlashDefenseTask(executor, SimpleNamespace(tr=str))
        now = [10.0]
        task.active_time = lambda: now[0]
        task.send_key = Mock(return_value=True)
        task._enabled = True
        task.config = {
            FLASH_DODGE_ENABLED: True,
            FLASH_PARRY_ENABLED: False,
            FLASH_SAMPLE_HZ: 60,
            FLASH_DODGE_KEY: "lshift",
            FLASH_PARRY_KEY: "mouse_right",
        }
        with (
            patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=1001),
            patch("src.combat.flash_defense.read_combat_flash", side_effect=["red", "yellow", "yellow"]),
        ):
            monitor = task._defense.make_monitor()
            executor._frame = object()
            self.assertTrue(monitor.step_once())
            task.send_key.assert_called_once_with("lshift", down_time=0.08, after_sleep=0)

            # Yellow parry disabled -> should not click right mouse button
            now[0] += 0.25
            executor._frame = object()
            self.assertFalse(monitor.step_once())
            executor.interaction.click.assert_not_called()

            # Enable yellow parry & 90Hz -> new monitor picks up updated config
            task.config[FLASH_PARRY_ENABLED] = True
            task.config[FLASH_SAMPLE_HZ] = 90
            monitor = task._defense.make_monitor()
            now[0] += 0.25
            executor._frame = object()
            self.assertTrue(monitor.step_once())
            executor.interaction.click.assert_called_once_with(key="right", down_time=0.08)
            self.assertAlmostEqual(monitor.response.interval, 1 / 90)

    def test_standalone_task_yields_when_combat_flash_defense_is_active(self):
        executor = self._make_executor()
        flash_task = AutoFlashDefenseTask(executor, SimpleNamespace(tr=str))
        flash_task.active_time = lambda: 10.0
        flash_task.send_key = Mock(return_value=True)
        flash_task._enabled = True
        register_flash_settings_provider(flash_task.flash_settings)
        self.addCleanup(register_flash_settings_provider, None)

        combat_task = AutoCombatTask(executor, SimpleNamespace(tr=str))
        combat_task.active_time = lambda: 10.0
        combat_task.send_key = Mock(return_value=True)
        combat_task.combat.state.active = True
        combat_task.combat.state.reset_team(1)
        combat_task.combat.state.set_current(0, 10.0)

        self.assertTrue(combat_task._flash_settings().enabled)

        with (
            patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=1001),
            patch("src.combat.flash_defense.read_combat_flash", return_value="red"),
        ):
            standalone_monitor = flash_task._defense.make_monitor()
            combat_defense = CombatFlashDefense(combat_task.combat, combat_task._flash_settings())
            with combat_defense.running(dodge=True, parry=True):
                executor._frame = object()
                self.assertFalse(standalone_monitor.step_once())
                flash_task.send_key.assert_not_called()

            # Once CombatFlashDefense exits, standalone resumes
            executor._frame = object()
            self.assertTrue(standalone_monitor.step_once())
            flash_task.send_key.assert_called_once_with("lshift", down_time=0.08, after_sleep=0)

    def test_standalone_skips_cached_flash_when_capture_is_busy(self):
        executor = self._make_executor()
        executor.method.get_frame.side_effect = None
        executor.method.get_frame.return_value = None
        task = AutoFlashDefenseTask(executor, SimpleNamespace(tr=str))
        task._enabled = True
        task.send_key = Mock(return_value=True)
        with (
            patch.object(task._defense, "_is_game_foreground", return_value=True),
            patch("src.combat.flash_defense.read_combat_flash", return_value="red") as detect,
        ):
            monitor = task._defense.make_monitor()
            self.assertFalse(monitor.step_once())
        detect.assert_not_called()
        task.send_key.assert_not_called()

    def test_standalone_reports_unsuccessful_key_release(self):
        executor = self._make_executor()
        executor.interaction.send_key_down = Mock(return_value=True)
        executor.interaction.send_key_up = Mock(return_value=False)
        task = AutoFlashDefenseTask(executor, SimpleNamespace(tr=str))
        task._enabled = True
        with (
            patch.object(task._defense, "_is_game_foreground", return_value=True),
            patch("src.combat.flash_defense.read_combat_flash", return_value="red"),
            patch("src.combat.flash_defense.time.sleep"),
        ):
            monitor = task._defense.make_monitor()
            self.assertFalse(monitor.step_once())
        executor.interaction.send_key_down.assert_called_once_with("lshift")
        self.assertEqual(executor.interaction.send_key_up.call_args_list, [call("lshift")] * 2)

    def test_migrate_flash_defense_config_copies_legacy_autocombat_settings(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "AutoCombatTask.json").write_text(
                json.dumps(
                    {
                        FLASH_DEFENSE: True,
                        FLASH_SAMPLE_HZ: 90,
                        FLASH_DODGE_KEY: "space",
                        FLASH_PARRY_KEY: "mouse_left",
                    }
                ),
                encoding="utf-8",
            )
            with patch(
                "src.core.config_migration.get_relative_path", side_effect=lambda _folder, name: str(tmp_dir / name)
            ):
                migrate_flash_defense_config()
            migrated = json.loads((tmp_dir / "AutoFlashDefenseTask.json").read_text(encoding="utf-8"))
            self.assertEqual(
                migrated,
                {
                    "_enabled": True,
                    FLASH_SAMPLE_HZ: 90,
                    FLASH_DODGE_KEY: "space",
                    FLASH_PARRY_KEY: "mouse_left",
                },
            )

    def test_migrate_flash_defense_preserves_per_color_preferences(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            source = tmp_dir / "AutoCombatTask.json"
            target = tmp_dir / "AutoFlashDefenseTask.json"
            options = {FLASH_DODGE_ENABLED: False, FLASH_PARRY_ENABLED: True, FLASH_SAMPLE_HZ: 90}
            source.write_text(json.dumps(options | {"_enabled": False, FLASH_DEFENSE: True}), encoding="utf-8")
            with patch(
                "src.core.config_migration.get_relative_path", side_effect=lambda _folder, name: str(tmp_dir / name)
            ):
                migrate_flash_defense_config()
                self.assertEqual(json.loads(target.read_text(encoding="utf-8")), options | {"_enabled": False})
                source.write_text(json.dumps({"_enabled": True, FLASH_DEFENSE: True}), encoding="utf-8")
                migrate_flash_defense_config()
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), options | {"_enabled": False})

    def test_scheduler_policy_false_suppresses_standalone_task_during_combat(self):
        from src.combat import BaseScheduler
        from src.combat.flash_defense import is_combat_flash_defense_active

        executor = self._make_executor()
        flash_task = AutoFlashDefenseTask(executor, SimpleNamespace(tr=str))
        flash_task.active_time = lambda: 10.0
        flash_task.send_key = Mock(return_value=True)
        flash_task._enabled = True
        register_flash_settings_provider(flash_task.flash_settings)
        self.addCleanup(register_flash_settings_provider, None)

        seen_phases = []
        standalone_holder: list[FlashDefenseMonitor] = []

        def check_suppression(phase):
            seen_phases.append(phase)
            self.assertTrue(is_combat_flash_defense_active())
            executor._frame = object()
            self.assertFalse(standalone_holder[0].step_once())

        class NoFlashScheduler(BaseScheduler):
            policy = CombatPolicy(auto_dodge=False, auto_parry=False, auto_lock=True)

            def run(self):
                check_suppression("scheduler")

        combat_task = AutoCombatTask(executor, SimpleNamespace(tr=str))
        combat_task.active_time = lambda: 10.0
        combat_task.use_sleep_check = Mock(side_effect=lambda *_: nullcontext())
        combat_task.combat = Combat(
            combat_task,
            meta={"scheduler": NoFlashScheduler, "chars": (None, None, None)},
            on_enter=lambda: check_suppression("on_enter"),
        )
        combat_task.combat.detect_enter_combat = Mock(return_value=True)
        combat_task.combat.detect_in_combat = Mock(return_value=False)
        combat_task.combat.load_chars = Mock(return_value=True)
        combat_task.combat.combat_end = Mock()
        combat_task.combat.acquire_target = Mock(side_effect=lambda: check_suppression("auto_lock"))

        with (
            patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=1001),
            patch("src.combat.flash_defense.read_combat_flash", return_value="red"),
            patch("src.combat.combat.has_kibo_target_lock", return_value=False),
        ):
            standalone_holder.append(flash_task._defense.make_monitor())
            self.assertTrue(combat_task.combat.combat_once())
            self.assertEqual(seen_phases, ["on_enter", "auto_lock", "scheduler"])
            flash_task.send_key.assert_not_called()
            self.assertFalse(is_combat_flash_defense_active())
            self.assertTrue(flash_task.flash_settings().dodge_enabled)
            self.assertTrue(flash_task.flash_settings().parry_enabled)

    def test_nested_suppress_standalone_flash_defense_and_frame_isolation(self):
        from src.combat.flash_defense import (
            DEFAULT_FLASH_SAMPLE_HZ,
            is_combat_flash_defense_active,
            suppress_standalone_flash_defense,
        )

        self.assertFalse(is_combat_flash_defense_active())
        with suppress_standalone_flash_defense():
            self.assertTrue(is_combat_flash_defense_active())
            with suppress_standalone_flash_defense():
                self.assertTrue(is_combat_flash_defense_active())
            self.assertTrue(is_combat_flash_defense_active())
        self.assertFalse(is_combat_flash_defense_active())

        executor = self._make_executor()
        original_frame = object()
        captured_frame = object()
        executor._frame = original_frame
        executor.can_capture = Mock(return_value=True)
        executor.method = SimpleNamespace(get_frame=Mock(return_value=captured_frame))

        flash_task = AutoFlashDefenseTask(executor, SimpleNamespace(tr=str))
        monitor = flash_task._defense.make_monitor()
        self.assertIs(flash_task._defense._capture_flash_frame(monitor), captured_frame)
        self.assertIs(executor._frame, original_frame)

        for bad_hz in ("invalid", ""):
            flash_task.config = {FLASH_SAMPLE_HZ: bad_hz}
            self.assertEqual(flash_task.flash_settings().sample_hz, DEFAULT_FLASH_SAMPLE_HZ)

    def test_migrate_flash_defense_does_not_enable_when_autocombat_was_disabled(self):
        import json
        from pathlib import Path
        from tempfile import TemporaryDirectory

        with TemporaryDirectory() as tmp:
            tmp_dir = Path(tmp)
            (tmp_dir / "AutoCombatTask.json").write_text(
                json.dumps({"_enabled": False, FLASH_DEFENSE: True, FLASH_SAMPLE_HZ: 90}),
                encoding="utf-8",
            )
            with patch(
                "src.core.config_migration.get_relative_path", side_effect=lambda _folder, name: str(tmp_dir / name)
            ):
                migrate_flash_defense_config()
            migrated = json.loads((tmp_dir / "AutoFlashDefenseTask.json").read_text(encoding="utf-8"))
            self.assertEqual(migrated, {"_enabled": False, FLASH_SAMPLE_HZ: 90})

    def test_trigger_tasks_registers_flash_defense_before_auto_combat(self):
        from src.config import config

        trigger_names = [class_name for _, class_name in config["trigger_tasks"]]
        self.assertLess(
            trigger_names.index("AutoFlashDefenseTask"),
            trigger_names.index("AutoCombatTask"),
        )

    def test_standalone_execute_acquires_input_lock_and_rechecks_state(self):
        executor = self._make_executor()
        events: list[str] = []

        class _TrackedLock:
            def __init__(self, real_lock: threading.RLock) -> None:
                self._lock = real_lock

            def __enter__(self):
                events.append("lock_enter")
                self._lock.acquire()
                return self

            def __exit__(self, exc_type, exc, tb):
                self._lock.release()
                events.append("lock_exit")

        real_lock = threading.RLock()
        executor.interaction.input_lock = _TrackedLock(real_lock)
        flash_task = AutoFlashDefenseTask(executor, SimpleNamespace(tr=str))
        flash_task.config = flash_task.default_config.copy()
        flash_task._enabled = True
        flash_task.send_key = Mock(side_effect=lambda *args, **kwargs: events.append("send_key") or True)
        monitor = flash_task._defense.make_monitor()

        with patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=1001):
            self.assertTrue(flash_task._defense._execute_flash_defense("red", monitor=monitor))
            self.assertEqual(events, ["lock_enter", "send_key", "lock_exit"])

            # 持锁等待期间若监控已被取消或配置被关闭，获得锁后复核应拒绝发送
            flash_task.send_key.reset_mock()
            monitor.stop()
            self.assertFalse(flash_task._defense._execute_flash_defense("red", monitor=monitor))
            flash_task.send_key.assert_not_called()

            monitor2 = flash_task._defense.make_monitor()
            flash_task._defense.settings = FlashDefenseSettings(enabled=True, dodge_enabled=False, parry_enabled=True)
            self.assertFalse(flash_task._defense._execute_flash_defense("red", monitor=monitor2))
            flash_task.send_key.assert_not_called()

    def test_flash_resolves_key_after_acquiring_input_lock(self):
        executor = self._make_executor()
        task = AutoFlashDefenseTask(executor, SimpleNamespace(tr=str))
        task.config = task.default_config.copy()
        task._enabled = True
        task.send_key = Mock(return_value=True)
        defense = task._defense

        @contextmanager
        def change_key_on_acquire():
            defense.settings = FlashDefenseSettings(enabled=True, dodge_key="space")
            yield

        with (
            patch.object(defense, "_fallback_input_lock", change_key_on_acquire()),
            patch.object(defense, "_is_game_foreground", return_value=True),
        ):
            self.assertTrue(defense._execute_flash_defense("red"))
        task.send_key.assert_called_once_with("space", down_time=0.08, after_sleep=0)

    def test_auto_flash_defense_locks_config_while_enabled_and_restarts_on_change(self):
        from unittest.mock import PropertyMock

        executor = self._make_executor()
        task = AutoFlashDefenseTask(executor, SimpleNamespace(tr=str))
        task.config = task.default_config.copy()
        task._enabled = True
        self.assertTrue(task.view_config_while_running)

        with (
            patch.object(FlashDefenseMonitor, "start", return_value=None),
            patch.object(FlashDefenseMonitor, "stop", return_value=None) as stop_mock,
        ):
            task._sync_monitor()
            first_monitor = task._monitor
            assert first_monitor is not None
            with patch.object(type(first_monitor), "is_running", new_callable=PropertyMock, return_value=True):
                task._sync_monitor()
                self.assertIs(task._monitor, first_monitor)
                stop_mock.assert_not_called()

                task.config[FLASH_SAMPLE_HZ] = 90
                task._sync_monitor()
                stop_mock.assert_called_once_with()
                self.assertIsNot(task._monitor, first_monitor)
                self.assertEqual(task._defense.settings.sample_hz, 90)
