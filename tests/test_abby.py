import unittest
from unittest.mock import Mock, patch

from src.char.abby import Abby
from src.char.base_char import SkillCastResult, SwitchPriority
from src.char.mitty import Mitty
from src.char.starborn import Starborn
from src.combat.combat_events import CombatEvent
from src.combat.combat_policy import CombatPolicy
from src.combat.default_scheduler import DefaultScheduler
from src.combat.flash_defense import CombatFlashDefense, FlashDefenseSettings
from src.combat.team_manager import TeamSlot
from src.image.combat_hud import BossState
from tests.test_combat_framework import make_combat, make_rotation_combat


class TestAbby(unittest.TestCase):
    def test_switch_in_qte_rotation_without_marks_uses_q_e_gather_r_combo_and_refreshed_e(self):
        combat = make_combat()
        combat.task.hud = (True, 0, 3)
        slots = (
            TeamSlot(char_name="Starborn", similarity=1.0),
            TeamSlot(char_name="Mitty", similarity=1.0),
            TeamSlot(char_name="Abby", similarity=1.0),
        )
        combat.team_manager.observe = Mock(return_value=slots)
        self.assertTrue(combat.in_combat())

        abby = combat.require_char(Abby)
        combat.task.now += 0.2
        combat.task.hud = (True, 2, 3)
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

        with (
            patch.object(abby, "skill_ready", side_effect=ready),
            patch.object(abby, "cast_skill", side_effect=cast_skill),
            patch.object(abby, "cast_skill_once", side_effect=cast_once),
            patch.object(
                abby,
                "hold_attack",
                side_effect=lambda dur, settle=0.0: actions.append(f"hold:{dur}") or True,
            ),
            patch.object(
                abby,
                "normal_attack",
                side_effect=lambda count=1, **_: actions.append(f"normal:{count}") or True,
            ),
        ):
            abby.perform()

        self.assertEqual(
            actions,
            [
                "hold:0.85",
                "q",
                "e",
                "hold:0.85",
                "r",
                "normal:3",
                "hold:1.35",
                "e",
                "hold:0.85",
            ],
        )
        self.assertTrue(combat.state.timers.is_active(("team", "abby_dragon_breath")))

    def test_switch_in_qte_with_water_marks_casts_r_before_e_gather(self):
        combat = make_combat()
        combat.task.hud = (True, 0, 3)
        slots = (
            TeamSlot(char_name="Starborn", similarity=1.0),
            TeamSlot(char_name="Mitty", similarity=1.0),
            TeamSlot(char_name="Abby", similarity=1.0),
        )
        combat.team_manager.observe = Mock(return_value=slots)
        self.assertTrue(combat.in_combat())

        abby = combat.require_char(Abby)
        combat.task.now += 0.2
        combat.task.hud = (True, 2, 3)
        combat.update_state()
        combat.state.element_marks["water"] = 2

        actions = []

        def ready(key, *, frame=None):
            return key in ("q", "e", "r") and key not in actions

        with (
            patch.object(abby, "skill_ready", side_effect=ready),
            patch.object(abby, "cast_skill", side_effect=lambda key: actions.append(key) or True),
            patch.object(
                abby,
                "cast_skill_once",
                side_effect=lambda key, settle=0.35: actions.append(key) or SkillCastResult.CONFIRMED,
            ),
            patch.object(
                abby,
                "hold_attack",
                side_effect=lambda dur, settle=0.0: actions.append(f"hold:{dur}") or True,
            ),
            patch.object(
                abby,
                "normal_attack",
                side_effect=lambda count=1, **_: actions.append(f"normal:{count}") or True,
            ),
        ):
            abby.perform()

        self.assertEqual(
            actions,
            [
                "hold:0.85",
                "q",
                "r",
                "e",
                "hold:0.85",
                "normal:3",
                "hold:1.35",
            ],
        )

    def test_on_field_without_qte_or_skills_gains_dragon_breath_before_charge3(self):
        combat = make_rotation_combat(Abby)
        self.assertTrue(combat.in_combat())
        abby = combat.require_char(Abby)
        actions = []

        with (
            patch.object(abby, "skill_ready", return_value=False),
            patch.object(
                abby,
                "hold_attack",
                side_effect=lambda dur, settle=0.0: actions.append(f"hold:{dur}") or True,
            ),
            patch.object(
                abby,
                "normal_attack",
                side_effect=lambda count=1, **_: actions.append(f"normal:{count}") or True,
            ),
        ):
            abby.perform()

        self.assertEqual(actions, ["normal:2", "hold:0.85", "normal:3", "hold:1.35"])

    def test_meta_overrides_combo_hits_and_hold_durations_and_rejects_invalid_hits(self):
        combat = make_rotation_combat(Abby)
        combat.meta = {
            **combat.meta,
            "abby_combo_hits": 4,
            "abby_charge3_hold": 1.5,
            "abby_gather_hold": 0.75,
        }
        self.assertTrue(combat.in_combat())
        abby = combat.require_char(Abby)
        actions = []

        with (
            patch.object(abby, "skill_ready", return_value=False),
            patch.object(
                abby,
                "hold_attack",
                side_effect=lambda dur, settle=0.0: actions.append(f"hold:{dur}") or True,
            ),
            patch.object(
                abby,
                "normal_attack",
                side_effect=lambda count=1, **_: actions.append(f"normal:{count}") or True,
            ),
        ):
            abby.perform()

        self.assertEqual(actions, ["normal:2", "hold:0.75", "normal:4", "hold:1.5"])

        combat.meta["abby_combo_hits"] = 5
        with self.assertRaises(ValueError):
            abby._combo_hits()

    def test_yellow_flash_parry_triggers_special_heavy3_and_preserves_other_events(self):
        combat = make_rotation_combat(Abby)
        self.assertTrue(combat.in_combat())
        abby = combat.require_char(Abby)
        scheduler = DefaultScheduler(combat)
        scheduler._opening = False
        defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))
        monitor = combat.flash_monitor = defense._make_monitor()
        actions = []

        def normal(count=1, **kwargs):
            actions.append(f"normal:{count}")
            if count == 3:
                self.assertTrue(defense._execute_flash_defense("yellow", monitor=monitor))
                combat.state.events.emit(CombatEvent(name="custom.keep", timestamp=combat.state.clock.now))
                combat.check_combat()
            return True

        with (
            patch.object(defense, "_is_game_foreground", return_value=True),
            patch.object(defense, "_send_flash_key", return_value=True),
            patch.object(abby, "skill_ready", return_value=False),
            patch.object(
                abby,
                "hold_attack",
                side_effect=lambda dur, settle=0.0: actions.append(f"hold:{dur}") or True,
            ),
            patch.object(abby, "normal_attack", side_effect=normal),
            patch.object(scheduler, "choose_switch_target", return_value=None),
        ):
            scheduler.step()
            scheduler.step()

        self.assertEqual(actions, ["normal:2", "hold:0.85", "normal:3", "hold:0.85"])
        kept = combat.state.events.drain()
        self.assertEqual([ev.name for ev in kept], ["custom.keep"])

    def test_fallback_dragon_breath_expires_and_invalidates_across_combats(self):
        combat = make_rotation_combat(Abby)
        self.assertTrue(combat.in_combat())
        combat.state.set_policy(CombatPolicy(track_timers=False))
        abby = combat.require_char(Abby)

        abby._mark_dragon_breath()
        self.assertTrue(abby._has_dragon_breath_active())

        combat.task.now += Abby.DRAGON_BREATH_DURATION + 0.1
        self.assertEqual(combat.state.clock.now, 0.0)
        self.assertFalse(abby._has_dragon_breath_active())

        abby._mark_dragon_breath()
        self.assertTrue(abby._has_dragon_breath_active())
        combat.combat_end()
        self.assertFalse(abby._has_dragon_breath_active())

        combat.task.now += 1.0
        self.assertTrue(combat.in_combat())
        combat.state.set_policy(CombatPolicy(track_timers=False))
        self.assertIs(combat.require_char(Abby), abby)
        self.assertFalse(abby._has_dragon_breath_active())

    def test_abby_team_order_and_broken_priority(self):
        combat = make_combat()
        combat.task.hud = (True, 2, 3)
        combat.team_manager.observe = Mock(
            return_value=(
                TeamSlot(char_name="Starborn", similarity=1.0),
                TeamSlot(char_name="Mitty", similarity=1.0),
                TeamSlot(char_name="Abby", similarity=1.0),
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
            patch.object(Abby, "do_perform", record_turn),
        ):
            self.assertTrue(combat.combat_once())

        self.assertEqual(order, ["Starborn", "Mitty", "Abby", "Starborn", "Mitty", "Abby"])

        combat2 = make_combat()
        combat2.team_manager.observe = Mock(
            return_value=(
                TeamSlot(char_name="Starborn", similarity=1.0),
                TeamSlot(char_name="Mitty", similarity=1.0),
                TeamSlot(char_name="Abby", similarity=1.0),
            )
        )
        self.assertTrue(combat2.in_combat())
        abby2 = combat2.require_char(Abby)
        combat2.state.boss = BossState(present=True, broken=True)
        combat2.slot_state(combat2.chars[0]).last_perform_end = combat2.task.now + 1.0
        combat2.slot_state(combat2.chars[1]).last_perform_end = combat2.task.now + 2.0
        self.assertEqual(abby2.get_switch_priority(), SwitchPriority.HIGH + 15)

        combat3 = make_combat()
        combat3.team_manager.observe = Mock(
            return_value=(
                TeamSlot(char_name="Mitty", similarity=1.0),
                TeamSlot(char_name="Abby", similarity=1.0),
                TeamSlot(char_name="Peipei", similarity=1.0),
            )
        )
        self.assertTrue(combat3.in_combat())
        abby3 = combat3.require_char(Abby)
        combat3.state.boss = BossState(present=True, broken=True)
        self.assertEqual(abby3.get_switch_priority(), SwitchPriority.LOW)

    def test_solo_abby_continues_combos_across_subsequent_performs_after_max_field_duration(self):
        combat = make_rotation_combat(Abby)
        self.assertTrue(combat.in_combat())
        abby = combat.require_char(Abby)

        with (
            patch.object(abby, "skill_ready", return_value=False),
            patch.object(abby, "hold_attack", return_value=True),
            patch.object(abby, "normal_attack", return_value=True),
        ):
            abby.perform()

        combat.task.now += Abby.MAX_FIELD_DURATION + 2.0
        actions = []
        with (
            patch.object(abby, "skill_ready", return_value=False),
            patch.object(
                abby,
                "hold_attack",
                side_effect=lambda dur, settle=0.0: actions.append(f"hold:{dur}") or True,
            ),
            patch.object(
                abby,
                "normal_attack",
                side_effect=lambda count=1, **_: actions.append(f"normal:{count}") or True,
            ),
        ):
            abby.perform()

        self.assertEqual(actions, ["normal:3", "hold:1.35"])

        # 若正常切入首轮内已超时，仍应跳过后续普攻连段
        combat2 = make_combat()
        combat2.task.hud = (True, 0, 3)
        combat2.team_manager.observe = Mock(
            return_value=(
                TeamSlot(char_name="Starborn", similarity=1.0),
                TeamSlot(char_name="Mitty", similarity=1.0),
                TeamSlot(char_name="Abby", similarity=1.0),
            )
        )
        self.assertTrue(combat2.in_combat())
        abby2 = combat2.require_char(Abby)
        combat2.task.now += 0.2
        combat2.task.hud = (True, 2, 3)
        combat2.update_state()
        combat2.task.now += Abby.MAX_FIELD_DURATION + 0.5

        actions2 = []
        with (
            patch.object(abby2, "skill_ready", return_value=False),
            patch.object(
                abby2,
                "hold_attack",
                side_effect=lambda dur, settle=0.0: actions2.append(f"hold:{dur}") or True,
            ),
            patch.object(
                abby2,
                "normal_attack",
                side_effect=lambda count=1, **_: actions2.append(f"normal:{count}") or True,
            ),
        ):
            abby2.perform()

        self.assertEqual(actions2, [])

    def test_default_scheduler_step_keeps_abby_on_field_when_boss_broken_without_other_carry(self):
        combat = make_combat()
        combat.task.hud = (True, 2, 3)
        combat.team_manager.observe = Mock(
            return_value=(
                TeamSlot(char_name="Starborn", similarity=1.0),
                TeamSlot(char_name="Mitty", similarity=1.0),
                TeamSlot(char_name="Abby", similarity=1.0),
            )
        )
        self.assertTrue(combat.in_combat())
        abby = combat.require_char(Abby)
        combat.slot_state(combat.chars[0]).last_perform_end = combat.task.now + 0.5
        combat.slot_state(combat.chars[1]).last_perform_end = combat.task.now + 1.0
        combat.state.boss = BossState(present=True, broken=True)

        scheduler = DefaultScheduler(combat)
        scheduler._opening = False
        with (
            patch.object(abby, "do_perform"),
            patch.object(combat, "switch_to", wraps=combat.switch_to) as switch_mock,
            patch.object(combat, "sleep"),
        ):
            scheduler.step()
            switch_mock.assert_not_called()
            self.assertIs(combat.get_current_char(), abby)

            combat.state.boss = BossState(present=True, broken=False)
            scheduler.step()
            switch_mock.assert_called_once()
            self.assertIsNot(switch_mock.call_args.args[0], abby)

    def test_default_scheduler_step_switches_to_other_carry_when_boss_broken(self):
        combat = make_combat()
        combat.task.hud = (True, 1, 3)
        combat.team_manager.observe = Mock(
            return_value=(
                TeamSlot(char_name="Mitty", similarity=1.0),
                TeamSlot(char_name="Abby", similarity=1.0),
                TeamSlot(char_name="Peipei", similarity=1.0),
            )
        )
        self.assertTrue(combat.in_combat())
        abby = combat.require_char(Abby)
        peipei = combat.chars[2]
        combat.slot_state(combat.chars[0]).last_perform_end = combat.task.now + 0.5
        combat.state.boss = BossState(present=True, broken=True)

        scheduler = DefaultScheduler(combat)
        scheduler._opening = False
        with (
            patch.object(abby, "do_perform"),
            patch.object(combat, "switch_to") as switch_mock,
            patch.object(combat, "sleep"),
        ):
            scheduler.step()
            switch_mock.assert_called_once_with(peipei)
