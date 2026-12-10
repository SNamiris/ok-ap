import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from src.combat import BaseScheduler, CombatEvent, CombatPolicy, DefaultScheduler
from src.combat.flash_defense import FlashDefenseSettings
from src.image.combat_hud import BossState
from tests.test_combat_framework import make_combat


class CombatPolicyTest(unittest.TestCase):
    def test_scheduler_disables_collection_and_actions_from_first_frame(self):
        runs = Mock()

        class Scheduler(DefaultScheduler):
            policy = CombatPolicy(
                auto_dodge=False,
                auto_parry=False,
                auto_lock=False,
                auto_break_shield=False,
                allow_preempt=False,
                collect_boss=False,
                collect_element_marks=False,
                collect_skill_cooldowns=False,
                collect_events=False,
                track_timers=False,
            )

            def run(self):
                combat = self.combat
                combat.update_state()
                combat.state.events.emit(CombatEvent("test.event"))
                runs(
                    combat.state.hud_visible,
                    combat.state.clock.now,
                    combat.state.events.drain(),
                    combat.request_preempt(),
                )
                combat.handle_frame_action()

        combat = make_combat(meta={"scheduler": Scheduler, "chars": (None, None, None)})
        combat._flash_settings = lambda: FlashDefenseSettings(enabled=True)
        combat._auto_lock_by_default = True
        with (
            patch("src.combat.combat.CombatFlashDefense") as defense,
            patch("src.combat.combat.has_kibo_target_lock") as lock,
            patch("src.combat.combat_state.read_boss_state") as boss,
            patch("src.combat.combat_state.read_element_marks") as marks,
            patch.object(combat.state.clock, "advance") as advance,
        ):
            self.assertTrue(combat.combat_once())
        runs.assert_called_once_with(True, 0.0, [], False)
        for method in (defense, lock, boss, marks, advance):
            method.assert_not_called()
        self.assertTrue(combat.state.policy.collect_events)
        self.assertEqual(combat.task.sent_keys, [])

    def test_plain_combat_honors_explicit_dodge_lock_and_break_shield(self):
        class Scheduler(BaseScheduler):
            policy = CombatPolicy(auto_dodge=True, auto_parry=False, auto_lock=True, auto_break_shield=True)

            def run(self):
                self.combat.handle_frame_action()

        combat = make_combat(meta={"scheduler": Scheduler, "chars": (None, None, None)})
        with (
            patch("src.combat.combat.CombatFlashDefense") as defense,
            patch("src.combat.combat.has_kibo_target_lock", return_value=False),
            patch("src.combat.combat_state.read_boss_state", return_value=BossState(can_break_shield=True)),
            patch.object(combat, "acquire_target") as lock,
        ):
            defense.return_value.running.return_value = nullcontext()
            self.assertTrue(combat.combat_once())
        defense.assert_called_once_with(combat, FlashDefenseSettings())
        defense.return_value.running.assert_called_once_with(dodge=True, parry=False)
        lock.assert_called_once_with()
        self.assertEqual(combat.task.sent_keys, ["f"])

    def test_ignores_deprecated_collect_buff_icons_kwarg(self):
        policy = CombatPolicy(auto_lock=False, collect_buff_icons=False)
        self.assertFalse(policy.auto_lock)
        self.assertFalse(hasattr(policy, "collect_buff_icons"))
        with self.assertRaises(TypeError):
            CombatPolicy(unknown_policy_arg=True)
