import unittest
from unittest.mock import patch

from src.char.roles import PerformResult, RoleAmplify, RoleAssault, RoleBreak, RoleBurst, RoleEndow
from src.combat import CharFactory, DefaultScheduler
from src.combat.team_manager import TeamSlot
from tests.test_combat_framework import make_combat


class TestProfessionActions(unittest.TestCase):
    def make_role(self, role):
        Starborn = type("Starborn", (role,), {})

        combat = make_combat(meta={"scheduler": DefaultScheduler, "chars": (Starborn, None, None)})
        combat.team_manager.observe.return_value = (TeamSlot(char_name="Starborn"), TeamSlot(), TeamSlot())
        self.assertTrue(combat.in_combat())
        return combat, combat.require_char(Starborn)

    def test_generic_professions_are_not_registered_as_portrait_names(self):
        factory = CharFactory()
        for role in (RoleEndow, RoleAmplify, RoleBreak, RoleBurst, RoleAssault):
            self.assertIsNone(factory.get_spec(role.__name__))

    def test_confirmed_support_skills_record_buff_and_completion_event(self):
        for role, buff, event in (
            (RoleEndow, "endow_buff", "role.endow_ready"),
            (RoleAmplify, "amplify_buff", "role.amplify_ready"),
        ):
            with self.subTest(role=role):
                combat, char = self.make_role(role)
                with (
                    patch.object(char, "cast_skill", return_value=True),
                    patch.object(char, "_combo_attacks", return_value=True),
                ):
                    char.perform()
                self.assertTrue(combat.state.timers.is_active(("team", buff)))
                self.assertGreaterEqual(char.last_perform_end, 0)
                self.assertIn(event, [entry.name for entry in combat.state.events.drain()])

    def test_interrupted_break_attempt_does_not_record_completion(self):
        combat, char = self.make_role(RoleBreak)
        with (
            patch.object(char, "cast_skill", return_value=False),
            patch.object(char, "_combo_attacks", return_value=False),
        ):
            char.perform()
            self.assertIs(char._role_result, PerformResult.RETRY)
        self.assertLess(char.last_perform_end, 0)
        self.assertFalse(combat.state.events.drain())
