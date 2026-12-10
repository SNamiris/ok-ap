import unittest
from unittest.mock import patch

from src.char.base_char import SwitchPriority
from src.char.peipei import Peipei
from src.combat.combat import Combat
from src.combat.default_scheduler import DefaultScheduler
from src.combat.team_manager import TeamSlot
from src.image.combat_hud import BossState
from tests.test_combat_framework import make_combat


def _make_peipei_team(*names: str) -> tuple[Combat, Peipei]:
    combat = make_combat()
    combat.team_manager.observe.return_value = tuple(TeamSlot(char_name=name) for name in names)
    assert combat.in_combat()
    peipei = next(char for char in combat.chars if isinstance(char, Peipei))
    return combat, peipei


class TestPeipei(unittest.TestCase):
    def test_switch_priority_prefers_broken_boss_and_acted_allies(self) -> None:
        combat, peipei = _make_peipei_team("Peipei", "Nono", "Anais")
        self.assertTrue(peipei.defer_opening)
        self.assertEqual(peipei.get_switch_priority(), SwitchPriority.LOW)

        for ally in combat.chars[1:]:
            combat.slot_state(ally).last_perform_end = combat.task.active_time() + 1.0
        self.assertEqual(peipei.get_switch_priority(), SwitchPriority.HIGH)

        combat.state.boss = BossState(present=True, broken=True)
        self.assertEqual(peipei.get_switch_priority(), SwitchPriority.HIGH + 10)

    def test_default_opener_defers_peipei(self) -> None:
        combat, peipei = _make_peipei_team("Peipei", "Anais", "Nono")
        scheduler = DefaultScheduler(combat)
        opener = scheduler.choose_opener(peipei)
        self.assertIsNot(opener, peipei)
        self.assertFalse(opener.defer_opening)

    def test_full_rotation_with_e_and_r(self) -> None:
        combat, peipei = _make_peipei_team("Peipei", "Nono", "Anais")
        combat.switch_to(peipei)
        actions: list[str] = []

        def cast_skill(key: str) -> bool:
            actions.append(f"skill:{key}")
            return True

        def normal(count: int = 1) -> bool:
            actions.append(f"normal:{count}")
            return True

        def hold(duration: float, settle: float = 0.0) -> bool:
            actions.append(f"hold:{duration:.2f}:{settle:.2f}")
            return True

        with (
            patch.object(peipei, "cast_skill", side_effect=cast_skill),
            patch.object(peipei, "skill_ready", return_value=True),
            patch.object(peipei, "normal_attack", side_effect=normal),
            patch.object(peipei, "hold_attack", side_effect=hold),
        ):
            peipei.perform()

        heavy_tag = f"hold:{peipei.HEAVY_DOWN_TIME:.2f}:{peipei.HEAVY_SETTLE:.2f}"
        self.assertEqual(
            actions,
            [
                "skill:q",
                "skill:e",
                "normal:2",
                heavy_tag,
                heavy_tag,
                "normal:2",
                heavy_tag,
                heavy_tag,
                "skill:r",
            ],
        )

    def test_fallback_r_when_e_not_cast(self) -> None:
        combat, peipei = _make_peipei_team("Peipei", "Nono", "Anais")
        combat.switch_to(peipei)
        actions: list[str] = []

        def cast_skill(key: str) -> bool:
            actions.append(f"skill:{key}")
            return key != "e"

        def normal(count: int = 1) -> bool:
            actions.append(f"normal:{count}")
            return True

        def hold(duration: float, settle: float = 0.0) -> bool:
            actions.append(f"hold:{duration:.2f}:{settle:.2f}")
            return True

        with (
            patch.object(peipei, "cast_skill", side_effect=cast_skill),
            patch.object(peipei, "skill_ready", return_value=True),
            patch.object(peipei, "normal_attack", side_effect=normal),
            patch.object(peipei, "hold_attack", side_effect=hold),
        ):
            peipei.perform()

        heavy_tag = f"hold:{peipei.HEAVY_DOWN_TIME:.2f}:{peipei.HEAVY_SETTLE:.2f}"
        self.assertEqual(
            actions,
            [
                "skill:q",
                "skill:e",
                "skill:r",
                "normal:2",
                heavy_tag,
                heavy_tag,
                "normal:2",
                heavy_tag,
                heavy_tag,
                "skill:r",
            ],
        )

    def test_aborts_early_when_attack_or_heavy_fails(self) -> None:
        combat, peipei = _make_peipei_team("Peipei", "Nono", "Anais")
        combat.switch_to(peipei)
        actions: list[str] = []

        def cast_skill(key: str) -> bool:
            actions.append(f"skill:{key}")
            return True

        def normal(count: int = 1) -> bool:
            actions.append(f"normal:{count}")
            return False

        def hold(duration: float, settle: float = 0.0) -> bool:
            actions.append(f"hold:{duration:.2f}:{settle:.2f}")
            return True

        with (
            patch.object(peipei, "cast_skill", side_effect=cast_skill),
            patch.object(peipei, "skill_ready", return_value=True),
            patch.object(peipei, "normal_attack", side_effect=normal),
            patch.object(peipei, "hold_attack", side_effect=hold),
        ):
            peipei.perform()

        self.assertEqual(actions, ["skill:q", "skill:e", "normal:2"])

        actions.clear()
        with (
            patch.object(peipei, "cast_skill", side_effect=cast_skill),
            patch.object(peipei, "skill_ready", return_value=True),
            patch.object(peipei, "normal_attack", return_value=True),
            patch.object(peipei, "hold_attack", return_value=False),
        ):
            peipei.perform()

        self.assertEqual(actions, ["skill:q", "skill:e"])
