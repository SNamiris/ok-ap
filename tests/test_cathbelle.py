import unittest
from unittest.mock import Mock, patch

from src.char.base_char import SkillCastResult, SwitchPriority
from src.char.cathbelle import Cathbelle
from src.char.mitty import Mitty
from src.char.starborn import Starborn
from src.combat.combat_policy import CombatPolicy
from src.combat.default_scheduler import DefaultScheduler
from src.combat.flash_defense import CombatFlashDefense, FlashDefenseSettings
from src.combat.team_manager import TeamSlot
from src.image.combat_hud import BossState
from tests.test_combat_framework import make_combat, make_rotation_combat


class TestCathbelle(unittest.TestCase):
    def test_switch_in_qte_rotation_uses_q_e_r_n4_and_refreshed_e(self):
        combat = make_combat()
        combat.task.hud = (True, 0, 3)
        slots = (
            TeamSlot(char_name="Starborn", similarity=1.0),
            TeamSlot(char_name="Mitty", similarity=1.0),
            TeamSlot(char_name="Cathbelle", similarity=1.0),
        )
        combat.team_manager.observe = Mock(return_value=slots)
        self.assertTrue(combat.in_combat())

        cath = combat.require_char(Cathbelle)
        task = combat.task
        task.now += 0.2
        task.hud = (True, 2, 3)
        combat.update_state()

        actions = []
        e_casts = [0]

        def ready(key, *, frame=None):
            if key == "q":
                return "q" not in actions
            if key == "e":
                return e_casts[0] < 2
            if key == "r":
                return "r" not in actions
            return False

        def cast_skill(key):
            actions.append(key)
            if key == "e":
                e_casts[0] += 1
            return True

        def cast_once(key, *, settle=0.35):
            actions.append(key)
            return SkillCastResult.CONFIRMED

        def hold(duration, *, settle=0.0):
            actions.append(f"hold:{duration}")
            return True

        def normal(count=1, *, interval=None, down_time=None):
            actions.append(f"normal:{count}")
            return True

        with (
            patch.object(cath, "skill_ready", side_effect=ready),
            patch.object(cath, "cast_skill", side_effect=cast_skill),
            patch.object(cath, "cast_skill_once", side_effect=cast_once),
            patch.object(cath, "hold_attack", side_effect=hold),
            patch.object(cath, "normal_attack", side_effect=normal),
        ):
            cath.perform()

        self.assertEqual(
            actions,
            [
                "hold:0.85",
                "q",
                "e",
                "hold:0.85",
                "r",
                "hold:0.9",
                "normal:4",
                "hold:0.9",
                "e",
                "hold:0.85",
            ],
        )

    def test_on_field_without_qte_or_skills_gains_poise_before_n4_heavy3(self):
        combat = make_rotation_combat(Cathbelle)
        self.assertTrue(combat.in_combat())
        cath = combat.require_char(Cathbelle)
        actions = []

        with (
            patch.object(cath, "skill_ready", return_value=False),
            patch.object(
                cath, "hold_attack", side_effect=lambda dur, settle=0.0: actions.append(f"hold:{dur}") or True
            ),
            patch.object(
                cath, "normal_attack", side_effect=lambda count=1, **_: actions.append(f"normal:{count}") or True
            ),
        ):
            cath.perform()

        self.assertEqual(actions, ["normal:2", "hold:0.85", "normal:4", "hold:0.9"])

    def test_c1_e_chains_into_heavy3_and_skips_extra_n2_heavy2_when_no_qte(self):
        combat = make_combat()
        combat.meta = {**combat.meta, "cathbelle_c1": True}
        combat.team_manager.observe.return_value = (TeamSlot(char_name="Cathbelle"), TeamSlot(), TeamSlot())
        self.assertTrue(combat.in_combat())
        cath = combat.require_char(Cathbelle)
        actions = []

        with (
            patch.object(cath, "skill_ready", side_effect=lambda key, frame=None: key == "e" and "e" not in actions),
            patch.object(cath, "cast_skill", side_effect=lambda key: actions.append(key) or True),
            patch.object(
                cath, "hold_attack", side_effect=lambda dur, settle=0.0: actions.append(f"hold:{dur}") or True
            ),
            patch.object(
                cath, "normal_attack", side_effect=lambda count=1, **_: actions.append(f"normal:{count}") or True
            ),
        ):
            cath.perform()

        self.assertEqual(actions, ["e", "hold:0.9", "normal:4", "hold:0.9"])

    def test_fallback_poise_expires_and_invalidates_across_combats_when_track_timers_disabled(self):
        combat = make_rotation_combat(Cathbelle)
        self.assertTrue(combat.in_combat())
        combat.state.set_policy(CombatPolicy(track_timers=False))
        cath = combat.require_char(Cathbelle)

        cath._mark_poise()
        self.assertTrue(cath._has_poise_active())

        # clock.now 保持 0.0 时，task.active_time() 推进超过 POISE_DURATION 应正常过期
        combat.task.now += Cathbelle.POISE_DURATION + 0.1
        self.assertEqual(combat.state.clock.now, 0.0)
        self.assertFalse(cath._has_poise_active())

        # 切换到新战斗后，即便间隔短于 POISE_DURATION 且复用同一 Cathbelle 实例也应失效
        cath._mark_poise()
        self.assertTrue(cath._has_poise_active())
        combat.combat_end()
        self.assertFalse(cath._has_poise_active())

        combat.task.now += 1.0
        self.assertTrue(combat.in_combat())
        combat.state.set_policy(CombatPolicy(track_timers=False))
        self.assertIs(combat.require_char(Cathbelle), cath)
        self.assertFalse(cath._has_poise_active())

    def test_yellow_flash_parry_triggers_heavy3_after_default_scheduler_restart(self):
        combat = make_rotation_combat(Cathbelle)
        self.assertTrue(combat.in_combat())
        cath = combat.require_char(Cathbelle)
        scheduler = DefaultScheduler(combat)
        scheduler._opening = False
        defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))
        monitor = combat.flash_monitor = defense._make_monitor()
        actions = []

        def normal(count=1, **kwargs):
            actions.append(f"normal:{count}")
            if count == 4:
                self.assertTrue(defense._execute_flash_defense("yellow", monitor=monitor))
                combat.check_combat()
            return True

        with (
            patch.object(defense, "_is_game_foreground", return_value=True),
            patch.object(defense, "_send_flash_key", return_value=True),
            patch.object(cath, "skill_ready", return_value=False),
            patch.object(
                cath, "hold_attack", side_effect=lambda dur, settle=0.0: actions.append(f"hold:{dur}") or True
            ),
            patch.object(cath, "normal_attack", side_effect=normal),
            patch.object(scheduler, "choose_switch_target", return_value=None),
        ):
            scheduler.step()
            scheduler.step()

        self.assertEqual(actions, ["normal:2", "hold:0.85", "normal:4", "hold:0.9"])

    def test_cathbelle_team_order_and_broken_priority(self):
        combat = make_combat()
        combat.task.hud = (True, 2, 3)
        combat.team_manager.observe = Mock(
            return_value=(
                TeamSlot(char_name="Starborn", similarity=1.0),
                TeamSlot(char_name="Mitty", similarity=1.0),
                TeamSlot(char_name="Cathbelle", similarity=1.0),
            )
        )
        order = []

        def record_turn(char):
            order.append(type(char).__name__)
            if len(order) == 6:
                char.task.battle_visible = False

        with (
            patch.object(Starborn, "do_perform", record_turn),
            patch.object(Mitty, "do_perform", record_turn),
            patch.object(Cathbelle, "do_perform", record_turn),
        ):
            self.assertTrue(combat.combat_once())

        self.assertEqual(order, ["Starborn", "Mitty", "Cathbelle", "Starborn", "Mitty", "Cathbelle"])

        # 无其他主 C 时，破防后姬瑟贝露保持高优先级；有其他爆发/猛攻位时让位
        combat2 = make_combat()
        combat2.team_manager.observe = Mock(
            return_value=(
                TeamSlot(char_name="Starborn", similarity=1.0),
                TeamSlot(char_name="Mitty", similarity=1.0),
                TeamSlot(char_name="Cathbelle", similarity=1.0),
            )
        )
        self.assertTrue(combat2.in_combat())
        cath2 = combat2.require_char(Cathbelle)
        combat2.state.boss = BossState(present=True, broken=True)
        combat2.slot_state(combat2.chars[0]).last_perform_end = combat2.task.now + 1.0
        combat2.slot_state(combat2.chars[1]).last_perform_end = combat2.task.now + 2.0
        self.assertEqual(cath2.get_switch_priority(), SwitchPriority.HIGH + 15)

        combat3 = make_combat()
        combat3.team_manager.observe = Mock(
            return_value=(
                TeamSlot(char_name="Mitty", similarity=1.0),
                TeamSlot(char_name="Cathbelle", similarity=1.0),
                TeamSlot(char_name="Morwyn", similarity=1.0),
            )
        )
        self.assertTrue(combat3.in_combat())
        cath3 = combat3.require_char(Cathbelle)
        combat3.state.boss = BossState(present=True, broken=True)
        self.assertEqual(cath3.get_switch_priority(), SwitchPriority.LOW)


if __name__ == "__main__":
    unittest.main()
