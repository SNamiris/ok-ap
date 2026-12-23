"""Exercise dodge and parry through task settings, combat dispatch and character actions."""

import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, RLock
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok.util.config import Config

from src.combat import CombatPolicy, DefaultScheduler, FlashDefenseMonitor, FlashSignal, FlashSignalKind
from src.combat.flash_defense import (
    FLASH_DEFENSE,
    FLASH_DODGE_ENABLED,
    FLASH_DODGE_KEY,
    FLASH_PARRY_ENABLED,
    FLASH_PARRY_KEY,
    FLASH_SAMPLE_HZ,
    CombatFlashDefense,
    FlashDefenseSettings,
)
from src.interaction.cloud_game import CloudCapture, CloudInteraction
from src.interaction.game_interaction import GameInteraction
from src.interaction.mouse import InputFocusError
from src.tasks.trigger.auto_combat_task import AutoCombatTask
from tests.test_combat_framework import GameTask, make_combat
from tests.test_combat_hud import flash_frame


class TestCombatFlash(unittest.TestCase):
    def setUp(self):
        self.foreground = self.enterContext(patch.object(CombatFlashDefense, "_is_game_foreground", return_value=True))
        self.protected = self.enterContext(patch("src.super_queue.shiny.shiny_guard.protected", return_value=False))

    def test_task_loads_standalone_or_legacy_settings_once_without_changing_combat_enablement(self):
        for enabled, legacy, standalone, expected in (
            (False, {}, None, (False, False)),
            (True, {FLASH_DEFENSE: True}, None, (True, True)),
            (False, {FLASH_DEFENSE: True, FLASH_DODGE_ENABLED: False}, None, (False, True)),
            (True, {FLASH_DODGE_ENABLED: True}, {"_enabled": False, FLASH_PARRY_ENABLED: True}, (False, False)),
            (False, {FLASH_DEFENSE: False}, {"_enabled": True, FLASH_PARRY_ENABLED: False}, (True, False)),
            (False, {FLASH_DODGE_ENABLED: False}, {"_enabled": True}, (True, True)),
        ):
            with (
                self.subTest(enabled=enabled, legacy=legacy, standalone=standalone),
                TemporaryDirectory() as root,
                patch.object(Config, "config_folder", root),
            ):
                current = {"_enabled": enabled, FLASH_SAMPLE_HZ: 75, FLASH_DODGE_KEY: "space", **legacy}
                Path(root, "AutoCombatTask.json").write_text(json.dumps(current), encoding="utf-8")
                if standalone is not None:
                    previous = standalone | {FLASH_SAMPLE_HZ: 90, FLASH_PARRY_KEY: "q"}
                    Path(root, "AutoFlashDefenseTask.json").write_text(json.dumps(previous), encoding="utf-8")
                task = AutoCombatTask(GameTask(1).executor, SimpleNamespace(tr=str))
                task.load_config()
                self.assertIs(task.config["_enabled"], enabled)
                self.assertEqual((task.config[FLASH_DODGE_ENABLED], task.config[FLASH_PARRY_ENABLED]), expected)
                self.assertEqual(task.config[FLASH_SAMPLE_HZ], 90 if standalone else 75)
                self.assertEqual(task.config[FLASH_DODGE_KEY], "space")
                self.assertEqual(task.config[FLASH_PARRY_KEY], "q" if standalone else "mouse_right")
                task.config[FLASH_PARRY_ENABLED] = not expected[1]
                task.load_config()
                self.assertIs(task.config[FLASH_PARRY_ENABLED], not expected[1])

    def test_managed_combat_reads_current_task_settings_and_policy_on_each_entry(self):
        combat = make_combat("Starborn")
        combat.task.send_key = Mock()
        self.protected.return_value = True  # 已通过队列目的地检查的战斗不受后台触发器保护开关影响。
        task = AutoCombatTask(GameTask(1).executor, SimpleNamespace(tr=str))
        task.config = task.default_config | {FLASH_SAMPLE_HZ: 90, FLASH_DODGE_KEY: "space", FLASH_PARRY_KEY: "q"}
        mixed = flash_frame((20, 20, 255), x=240) | flash_frame((20, 207, 255), x=720)

        def play():
            if monitor := combat.flash_monitor:
                self.assertAlmostEqual(monitor.response.interval, 1 / 90)
                combat.task.executor._frame = mixed.copy()
                self.assertTrue(monitor.step_once())

        with (
            patch.object(FlashDefenseMonitor, "start") as start,
            patch.object(DefaultScheduler, "run", side_effect=play),
        ):
            task.on_create()
            try:
                self.assertFalse(task.enabled)
                self.assertTrue(combat.combat_once())  # 两项默认关闭。
                start.assert_not_called()
                task.config[FLASH_PARRY_ENABLED] = True
                self.assertTrue(combat.combat_once())
                task.config[FLASH_DODGE_ENABLED] = True
                self.assertTrue(combat.combat_once())
                with patch.object(DefaultScheduler, "policy", CombatPolicy(auto_dodge=False)):
                    self.assertTrue(combat.combat_once())
                with patch.object(DefaultScheduler, "policy", CombatPolicy(auto_dodge=False, auto_parry=False)):
                    self.assertTrue(combat.combat_once())
            finally:
                task.on_destroy()
            self.assertTrue(combat.combat_once())
            self.assertEqual(start.call_count, 3)
            self.assertIsNone(combat.flash_monitor)
            self.assertEqual([c.args[0] for c in combat.task.send_key.call_args_list], ["q", "space", "q"])

    def test_only_parries_preempt_opted_in_characters_and_both_colors_still_emit_events(self):
        for name in ("Starborn", "Abby", "Cathbelle", "Faridah"):
            for color in ("red", "yellow"):
                with self.subTest(name=name, color=color):
                    combat = make_combat(name)
                    combat.task.send_key = Mock()
                    self.assertTrue(combat.in_combat())
                    actor = combat.get_current_char()
                    defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))

                    def perform():
                        monitor = combat.flash_monitor
                        monitor.trigger(color)
                        self.assertTrue(monitor.step_once())
                        combat.check_combat()

                    with (
                        patch.object(FlashDefenseMonitor, "start"),
                        defense.running(dodge=True, parry=True),
                        patch.object(actor, "do_perform", side_effect=perform),
                    ):
                        DefaultScheduler(combat).step()
                    self.assertEqual(actor.last_perform_end < 0, color == "yellow" and name != "Starborn")
                    self.assertEqual([event.name for event in combat.state.events.drain()], [f"combat.flash_{color}"])

    def test_auto_combat_rechecks_background_protection_and_discards_captures_during_standby(self):
        party = make_combat("Starborn")
        executor = party.task.executor
        executor.device_manager = SimpleNamespace(native_background_paused=False)
        executor.can_capture = lambda: True
        executor.method = Mock()
        task = AutoCombatTask(executor, SimpleNamespace(tr=str))
        task.active_time = party.task.active_time
        task.config = task.default_config | {"_enabled": True, FLASH_PARRY_ENABLED: True}
        self.addCleanup(task.on_destroy)
        task.on_create()
        executor.current_task = task
        combat = task.combat
        combat.team_manager = party.team_manager
        yellow = flash_frame((20, 207, 255))
        executor._frame = yellow

        def capture(*, busy_wait):
            self.protected.return_value = True
            return yellow.copy()

        def pause_during_capture(*, busy_wait):
            executor.device_manager.native_background_paused = True
            return yellow.copy()

        def play():
            monitor = combat.flash_monitor
            assert monitor is not None
            executor.method.get_frame.side_effect = capture
            self.assertFalse(monitor.step_once())  # 在取帧后、发键前进入闪光奇波保护。
            self.assertIsNot(executor._frame, yellow)
            self.assertNotIn(combat, executor.scene.checked)
            self.protected.return_value = False
            executor.current_task = SimpleNamespace(owns_game=True)
            self.assertFalse(monitor.step_once())
            executor.current_task = task
            executor.method.get_frame.assert_called_once_with(busy_wait=0)
            executor.interaction.click.assert_not_called()
            executor.method.get_frame.side_effect = None
            executor.method.get_frame.return_value = yellow.copy()
            party.task.sleep(0.05)
            self.assertTrue(monitor.step_once())
            last_frame = executor._frame
            executor.method.get_frame.side_effect = pause_during_capture
            self.assertFalse(monitor.step_once())
            self.assertIs(executor._frame, last_frame)
            self.assertFalse(monitor.step_once())
            self.assertEqual(executor.method.get_frame.call_count, 3)
            task.sync_background()
            self.assertTrue(monitor.is_stopped)
            self.assertIsNone(combat.flash_monitor)
            self.assertFalse(task.send_flash_signal(FlashSignal(FlashSignalKind.TRIGGER, color="yellow")))

        with (
            patch.object(FlashDefenseMonitor, "start") as start,
            patch.object(DefaultScheduler, "policy", CombatPolicy(auto_lock=False)),
            patch.object(DefaultScheduler, "run", side_effect=play) as run,
            patch("src.combat.combat.selected_plan", return_value=""),
            patch.object(combat, "detect_enter_combat", side_effect=[False, True]),
        ):
            task.run()
            start.assert_not_called()
            task.run()
            start.assert_called_once()
            run.assert_called_once()
        executor.interaction.click.assert_called_once_with(key="right", down_time=0.08)

    def test_cloud_parry_requires_the_bound_stream_but_not_desktop_focus(self):
        combat = make_combat("Starborn")
        self.assertTrue(combat.in_combat())
        self.foreground.return_value = False
        executor = combat.task.executor
        window = SimpleNamespace(hwnd=42)
        session = Mock(hwnd=42)
        session.connected.return_value = True
        session.stream_frame_id = ((42, 1), 517)
        capture = CloudCapture(window, Event(), session)
        executor.interaction = CloudInteraction(capture, window)
        executor.method = capture
        defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))
        with (
            patch.object(FlashDefenseMonitor, "start"),
            patch.object(capture, "get_frame", side_effect=lambda **_: flash_frame((20, 207, 255))) as read,
            defense.running(dodge=False, parry=True),
        ):
            monitor = combat.flash_monitor
            assert monitor is not None
            window.hwnd = 99
            self.assertFalse(monitor.step_once())
            window.hwnd = 42
            executor.method = Mock()
            self.assertFalse(monitor.step_once())
            executor.method = capture
            session.connected.return_value = False
            self.assertFalse(monitor.step_once())
            session.call.assert_not_called()
            read.assert_not_called()
            session.connected.return_value = True
            self.assertTrue(monitor.step_once())
            combat.task.sleep(0.35)
            self.assertFalse(monitor.step_once())  # 串流停滞，解码数组已换，帧号未变。
            self.foreground.assert_not_called()
            self.assertEqual([c.kwargs["type"] for c in session.call.call_args_list], ["mousePressed", "mouseReleased"])
            session.stream_frame_id = ((42, 2), 517)  # 新轨道允许从相同时间戳重新开始。
            self.assertTrue(monitor.step_once())

    def test_expired_focus_check_and_repeated_wgc_frame_cannot_trigger_a_late_parry(self):
        combat = make_combat("Starborn")
        self.assertTrue(combat.in_combat())
        executor = combat.task.executor
        executor.method = Mock(frame_timestamp=10.0)
        executor.method.get_frame.side_effect = lambda **_: flash_frame((20, 207, 255))
        defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))
        with (
            patch.object(FlashDefenseMonitor, "start"),
            patch("src.combat.flash_defense.time") as clock,
            defense.running(dodge=False, parry=True),
        ):
            monitor = combat.flash_monitor
            assert monitor is not None
            clock.monotonic.side_effect = [1.0, 1.35]  # 发送前核验耗时过长。
            self.assertFalse(monitor.step_once())
            combat.task.sleep(0.35)
            clock.monotonic.side_effect = None
            clock.monotonic.return_value = 1.35
            self.assertFalse(monitor.step_once())
            executor.interaction.click.assert_not_called()
            executor.method.frame_timestamp = 10.4
            self.assertTrue(monitor.step_once())
            executor.interaction.click.assert_called_once_with(key="right", down_time=0.08)

    def test_focus_loss_requires_a_new_frame_and_a_stopped_monitor_cannot_publish_a_late_capture(self):
        combat = make_combat("Starborn")
        self.assertTrue(combat.in_combat())
        executor = combat.task.executor
        device = executor.interaction = Mock(spec=GameInteraction, input_lock=RLock())
        device.mouse_down.side_effect = [InputFocusError(), True]
        defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True, parry_key="mouse_middle"))
        yellow = flash_frame((20, 207, 255))
        executor._frame = yellow

        def late_capture(*, busy_wait):
            combat.stop_flash_monitor()
            return yellow.copy()

        with (
            patch.object(FlashDefenseMonitor, "start"),
            defense.running(dodge=False, parry=True),
            combat.preempt_perform_on_flash(parry=False) as interrupted,
        ):
            monitor = combat.flash_monitor
            self.foreground.side_effect = [True, False]  # 识别后失去焦点。
            self.assertFalse(monitor.step_once())
            self.foreground.side_effect = None
            combat.task.sleep(0.05)
            self.assertFalse(monitor.step_once())
            device.mouse_down.assert_not_called()
            executor._frame = yellow.copy()
            self.assertFalse(monitor.step_once())  # 输入设备又一次拒绝按下。
            device.mouse_up.assert_not_called()
            self.assertEqual(combat.state.events.drain(), [])
            combat.task.sleep(0.05)
            executor._frame = yellow.copy()
            self.assertTrue(monitor.step_once())
            self.assertFalse(interrupted.is_set())
            self.assertEqual([e.name for e in combat.state.events.drain()], ["combat.flash_yellow"])
            self.assertEqual(device.mouse_down.call_args_list, [call(key="middle", activate=False)] * 2)
            device.mouse_up.assert_called_once_with(key="middle")

            last_frame = executor._frame
            executor.can_capture = lambda: True
            executor.method = SimpleNamespace(get_frame=late_capture)
            self.assertFalse(monitor.step_once())
            self.assertTrue(monitor.is_stopped)
            self.assertIs(executor._frame, last_frame)
            self.assertIn(combat, executor.scene.checked)

    def test_unavailable_or_replaced_capture_never_replays_a_cached_flash(self):
        combat = make_combat("Starborn")
        self.assertTrue(combat.in_combat())
        executor = combat.task.executor
        cached = executor._frame = flash_frame((20, 207, 255))
        executor.can_capture = Mock(return_value=False)
        camera = executor.method = Mock()
        camera.get_frame.return_value = None

        def switch_camera(*, busy_wait):
            executor.method = Mock()
            return cached.copy()

        defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))
        with patch.object(FlashDefenseMonitor, "start"), defense.running(dodge=False, parry=True):
            monitor = combat.flash_monitor
            self.assertFalse(monitor.step_once())
            camera.get_frame.assert_not_called()
            executor.can_capture.return_value = True
            executor.method = None
            self.assertFalse(monitor.step_once())
            executor.method = camera
            self.assertFalse(monitor.step_once())
            camera.get_frame.assert_called_once_with(busy_wait=0)
            camera.get_frame.side_effect = switch_camera
            self.assertFalse(monitor.step_once())
            self.assertIsNot(executor.method, camera)
            self.assertIs(executor._frame, cached)
            self.assertIn(combat, executor.scene.checked)
            executor.interaction.click.assert_not_called()

    def test_leaving_combat_cancels_in_flight_input_and_releases_a_held_key(self):
        for color in ("red", "yellow"):
            with self.subTest(color=color):
                combat = make_combat("Starborn")
                self.assertTrue(combat.in_combat())
                device = combat.task.executor.interaction
                pressed = Event()
                release = Event()

                def delayed_press(*args, **kwargs):
                    pressed.set()
                    return release.wait(timeout=5)

                device.send_key_down.side_effect = delayed_press
                device.send_key_up.side_effect = [False, True]
                device.click.side_effect = delayed_press
                defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))
                with ThreadPoolExecutor(max_workers=1) as worker, defense.running(dodge=True, parry=True):
                    monitor = combat.flash_monitor
                    monitor.trigger(color)
                    try:
                        self.assertTrue(pressed.wait(timeout=2))
                        worker.submit(combat.combat_end).result(timeout=1)
                        self.assertTrue(monitor.is_stopped)
                        self.assertIsNone(combat.flash_monitor)
                    finally:
                        release.set()
                        monitor.stop()
                self.assertFalse(monitor.is_running)
                self.assertEqual(combat.state.events.drain(), [])
                if color == "red":
                    device.send_key_down.assert_called_once_with("lshift")
                    self.assertEqual(device.send_key_up.call_args_list, [call("lshift")] * 2)
                else:
                    device.click.assert_called_once_with(key="right", down_time=0.08)
