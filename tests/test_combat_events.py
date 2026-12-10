from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from types import MappingProxyType, SimpleNamespace
from unittest.mock import Mock, patch

from ok import TaskDisabledException

from src.combat import (
    CharDeadException,
    Combat,
    CombatScene,
    DefaultScheduler,
    InterruptKind,
    NotInCombatException,
    PreemptBlockedError,
    TeamManager,
)
from src.combat.flash_defense import CombatFlashDefense, FlashDefenseSettings
from src.combat.meta import META
from src.combat.team_manager import TeamSlot
from src.core.base_game_task import BaseGameTask
from src.image.combat_hud import BossState
from src.interaction.game_interaction import GameInteraction


class EventTestTask(BaseGameTask):
    def __init__(self) -> None:
        executor = SimpleNamespace(
            frame=object(),
            scene=CombatScene(),
            debug=False,
            interaction=Mock(click=Mock(return_value=True)),
            reset_scene=Mock(),
        )
        super().__init__(executor, SimpleNamespace(tr=str))
        self.now = 100.0
        self.hud = (True, 0, 3)
        self.battle_visible = True
        self.sent_keys: list[str] = []

    def active_time(self) -> float:
        return self.now

    def detect_in_combat(self) -> bool:
        return self.battle_visible

    def next_frame(self):
        self.now += 0.05
        if self.scene is not None:
            self.scene.reset()
        return self.frame

    def sleep(self, timeout: float) -> None:
        self.now += timeout
        for check in self._sleep_checks:
            check()

    def send_key(self, key: str, down_time: float = 0.02, interval: float = -1, after_sleep: float = 0) -> None:
        self.sent_keys.append(key)
        if key in ("1", "2", "3"):
            self.hud = (True, int(key) - 1, self.hud[2])


def make_combat(meta=None, slots=None, task=None):
    task = EventTestTask() if task is None else task
    manager = TeamManager()
    manager.team_state = lambda frame: task.hud
    if slots is None:
        slots = (TeamSlot(), TeamSlot(), TeamSlot(char_name="Starborn"))
    manager.observe = Mock(return_value=slots)
    if meta is None:
        meta = META
    return Combat(task, meta, team_manager=manager)


class TestCombatEventInterfaces(unittest.TestCase):
    def test_default_scheduler_restarts_interrupted_turn_after_successful_flash_input(self):
        for color in ("red", "yellow"):
            with self.subTest(color=color):
                combat = make_combat()
                self.assertTrue(combat.in_combat())
                scheduler = DefaultScheduler(combat)
                current = combat.get_current_char()
                defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))
                monitor = defense._make_monitor()
                combat.flash_monitor = monitor
                continued = Mock()

                def perform():
                    self.assertTrue(worker.submit(defense._execute_flash_defense, color, monitor=monitor).result())
                    combat.check_combat()
                    continued()

                with (
                    ThreadPoolExecutor(max_workers=1) as worker,
                    patch.object(defense, "_is_game_foreground", return_value=True),
                    patch.object(defense, "_send_flash_key", return_value=True),
                    patch.object(current, "perform", side_effect=perform),
                    patch.object(scheduler, "choose_switch_target") as choose_switch,
                ):
                    scheduler.step()
                    continued.assert_not_called()
                    choose_switch.assert_not_called()

                with (
                    patch.object(current, "perform", side_effect=combat.check_combat),
                    patch.object(scheduler, "choose_switch_target", return_value=None) as choose_switch,
                ):
                    scheduler.step()
                    choose_switch.assert_called_once_with(current)

    def test_flash_after_final_checkpoint_preserves_switch_selection(self):
        combat = make_combat()
        self.assertTrue(combat.in_combat())
        scheduler = DefaultScheduler(combat)
        current = combat.get_current_char()
        defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))
        monitor = combat.flash_monitor = defense._make_monitor()

        def perform_action():
            combat.check_combat()
            self.assertTrue(worker.submit(defense._execute_flash_defense, "yellow", monitor=monitor).result())

        with (
            ThreadPoolExecutor(max_workers=1) as worker,
            patch.object(defense, "_is_game_foreground", return_value=True),
            patch.object(current, "do_perform", side_effect=perform_action),
            patch.object(scheduler, "choose_switch_target", return_value=None) as choose_switch,
        ):
            scheduler.step()

        self.assertGreater(current.last_perform_end, 0)
        choose_switch.assert_called_once_with(current)

    def test_middle_click_activation_failure_does_not_send_or_preempt(self):
        task = EventTestTask()
        hwnd_window = SimpleNamespace(hwnd=42, top_hwnd=None, visible_monitors=[])
        task.executor.interaction = GameInteraction(Mock(), hwnd_window)
        combat = make_combat(task=task)
        self.assertTrue(combat.in_combat())
        defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True, parry_key="mouse_middle"))

        with (
            combat.preempt_perform_on_flash() as preempted,
            patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=42),
            patch("src.interaction.game_interaction.active_and_send_mouse_delta", return_value=False) as activate,
            patch("src.interaction.game_interaction.ctypes.windll.user32.mouse_event") as mouse_event,
            patch.object(combat, "on_flash_defense_sent", wraps=combat.on_flash_defense_sent) as notify,
        ):
            self.assertFalse(defense._execute_flash_defense("yellow"))
            self.assertFalse(preempted.is_set())

        activate.assert_called_once_with(42, only_activate=True)
        mouse_event.assert_not_called()
        notify.assert_not_called()
        self.assertEqual(combat.state.events.drain(), [])

    def test_failed_or_protected_flash_input_does_not_preempt(self):
        combat = make_combat()
        self.assertTrue(combat.in_combat())
        defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))

        with patch.object(defense, "_is_game_foreground", return_value=True):
            with combat.preempt_perform_on_flash() as preempted:
                with patch.object(combat.task.executor.interaction, "click", return_value=False):
                    self.assertFalse(defense._execute_flash_defense("yellow"))
                self.assertFalse(preempted.is_set())

            with combat.preempt_perform_on_flash() as preempted, combat.uninterruptible(InterruptKind.PREEMPT):
                self.assertTrue(defense._execute_flash_defense("yellow"))
                self.assertFalse(preempted.is_set())

    def test_uninterruptible_defaults_to_all_and_supports_selective_unblocking(self):
        combat = make_combat()
        self.assertTrue(combat.in_combat())
        self.assertEqual(combat.blocked_interrupts, InterruptKind.NONE)

        with combat.uninterruptible():
            self.assertEqual(combat.blocked_interrupts, InterruptKind.ALL)
            self.assertTrue(combat.is_interrupt_blocked(InterruptKind.PREEMPT))
            self.assertTrue(combat.is_interrupt_blocked(InterruptKind.FRAME_ACTION))
            self.assertTrue(combat.is_interrupt_blocked(InterruptKind.SWITCH))

            with combat.uninterruptible(InterruptKind.PREEMPT):
                self.assertEqual(combat.blocked_interrupts, InterruptKind.ALL)

        self.assertEqual(combat.blocked_interrupts, InterruptKind.NONE)

        with combat.uninterruptible(frame_action=False):
            self.assertTrue(combat.is_interrupt_blocked(InterruptKind.PREEMPT))
            self.assertFalse(combat.is_interrupt_blocked(InterruptKind.FRAME_ACTION))
            self.assertTrue(combat.is_interrupt_blocked(InterruptKind.SWITCH))

        with combat.uninterruptible(InterruptKind.PREEMPT):
            self.assertTrue(combat.is_interrupt_blocked(InterruptKind.PREEMPT))
            self.assertFalse(combat.is_interrupt_blocked(InterruptKind.FRAME_ACTION))
            self.assertFalse(combat.is_interrupt_blocked(InterruptKind.SWITCH))

        try:
            with combat.uninterruptible():
                raise ValueError("boom")
        except ValueError:
            pass
        self.assertEqual(combat.blocked_interrupts, InterruptKind.NONE)

    def test_frame_action_blocked_by_default_and_allowed_when_selective(self):
        combat = make_combat()
        self.assertTrue(combat.in_combat())
        scheduler = DefaultScheduler(combat)
        combat.frame_action = scheduler.try_break_shield

        with (
            patch("src.combat.combat_state.read_element_marks", return_value={}),
            patch("src.combat.combat_state.read_boss_state", return_value=BossState(can_break_shield=True)),
        ):
            combat.update_state()
            with combat.uninterruptible():
                self.assertFalse(combat.handle_frame_action())
                self.assertEqual(combat.task.sent_keys, [])

            with combat.uninterruptible(frame_action=False):
                self.assertTrue(combat.handle_frame_action())
                self.assertEqual(combat.task.sent_keys, ["f"])

    def test_switch_to_guard_blocks_switch_unless_selective_switch_false(self):
        combat = make_combat()
        self.assertTrue(combat.in_combat())
        target = combat.chars[2]

        with combat.uninterruptible(), self.assertRaises(PreemptBlockedError):
            combat.switch_to(target)

        with combat.uninterruptible(switch=False):
            switched = combat.switch_to(target)
            self.assertIs(switched, target)

    def test_system_exceptions_still_abort_inside_uninterruptible(self):
        for exc_cls, setup in (
            (NotInCombatException, lambda combat: setattr(combat.task, "battle_visible", False)),
            (
                CharDeadException,
                lambda combat: (
                    setattr(combat.task, "battle_visible", False),
                    setattr(combat, "is_char_dead", lambda: True),
                ),
            ),
            (
                TaskDisabledException,
                lambda combat: setattr(combat.task, "next_frame", Mock(side_effect=TaskDisabledException())),
            ),
        ):
            with self.subTest(exc_cls=exc_cls.__name__):
                combat = make_combat()
                self.assertTrue(combat.in_combat())
                char = combat.chars[0]
                setup(combat)
                with self.assertRaises(exc_cls), combat.uninterruptible():
                    for _ in char.action_frames(1.0):
                        pass
                self.assertEqual(combat.blocked_interrupts, InterruptKind.NONE)

    def test_slot_change_drops_stale_events_and_preempt_requests(self):
        from src.combat.combat_events import CombatEvent

        combat = make_combat(slots=(TeamSlot(char_name="Starborn"), TeamSlot(), TeamSlot()))
        self.assertTrue(combat.in_combat())
        current = combat.chars[0]
        self.assertTrue(combat.request_preempt(combat.chars[2], priority=5))
        self.assertFalse(combat.request_preempt(combat.chars[1], priority=1))
        self.assertTrue(combat.should_yield_perform())
        with combat.uninterruptible():
            self.assertFalse(combat.should_yield_perform())
        combat.emit("combat.flash_red", source=current)
        combat.state.events.emit(CombatEvent(name="boss.broken", source_index=None, timestamp=1.0))
        combat.task.hud = (True, 1, 3)
        combat.update_state()
        remaining_names = [ev.name for ev in combat.state.events.drain()]
        self.assertEqual(remaining_names, ["boss.broken"])
        self.assertIsNone(combat.consume_preempt())

    def test_event_switch_to_cancels_when_manual_override_takes_third_slot(self):
        post_action = Mock()
        combat = make_combat(slots=(TeamSlot(char_name="Starborn"), TeamSlot(), TeamSlot()))
        self.assertTrue(combat.in_combat())
        scheduler = DefaultScheduler(combat)
        scheduler._opening = False

        # Event rule requests switching from slot 0 -> slot 2 with post_action
        combat.request_preempt(combat.chars[2], reason="event", post_action=post_action)

        # Simulate operator manually switching to slot 1 before slot 2 appears
        def manual_override_on_key(key, down_time=0.02):
            combat.task.sent_keys.append(key)
            combat.task.hud = (True, 1, 3)

        combat.task.send_key = manual_override_on_key
        scheduler.step()

        self.assertIs(combat.get_current_char(), combat.chars[1])
        post_action.assert_not_called()

    def test_combat_event_copies_payload_and_boss_broken_survives_slot_switch(self):
        from src.combat.combat_events import CombatEvent

        raw = {"count": 1}
        ev = CombatEvent(name="test.ev", payload=raw)
        proxy_ev = CombatEvent(name="test.ev", payload=MappingProxyType(raw))
        raw["count"] = 999
        self.assertEqual(ev.payload["count"], 1)
        self.assertEqual(proxy_ev.payload["count"], 1)

        combat = make_combat(slots=(TeamSlot(char_name="Starborn"), TeamSlot(), TeamSlot()))
        self.assertTrue(combat.in_combat())
        with patch("src.combat.combat_state.read_boss_state", return_value=BossState(broken=True, present=True)):
            combat.update_state()
        combat.task.hud = (True, 1, 3)
        combat.update_state()
        self.assertIn("boss.broken", [item.name for item in combat.state.events.drain()])

    def test_update_state_clears_old_slot_action_timers_before_tick(self):
        combat = make_combat()
        self.assertTrue(combat.in_combat())
        fired = []
        combat.state.timers.set(("action", 0, "delayed"), 0.5, on_expire=lambda: fired.append("stale"))
        combat.task.now += 1.0
        combat.task.hud = (True, 1, 3)
        combat.update_state()
        self.assertEqual(fired, [])
