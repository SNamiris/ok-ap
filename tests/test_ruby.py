import unittest
from unittest.mock import Mock, patch

from src.char.base_char import SkillCastResult, SwitchPriority
from src.char.ruby import Ruby
from src.combat.combat import Combat
from src.combat.default_scheduler import DefaultScheduler
from src.combat.team_manager import TeamSlot
from src.image.combat_hud import BossState
from tests.test_combat_framework import make_combat


def _make_ruby_team(*names: str) -> tuple[Combat, Ruby]:
    combat = make_combat()
    combat.team_manager.observe.return_value = tuple(TeamSlot(char_name=name) for name in names)
    assert combat.in_combat()
    ruby = next(char for char in combat.chars if isinstance(char, Ruby))
    return combat, ruby


class TestRuby(unittest.TestCase):
    def test_switch_priority_prefers_broken_boss_and_acted_allies(self) -> None:
        combat, ruby = _make_ruby_team("Ruby", "Mitty", "Luruka")
        self.assertTrue(ruby.defer_opening)
        self.assertEqual(ruby.get_switch_priority(), SwitchPriority.LOW)

        for ally in combat.chars[1:]:
            combat.slot_state(ally).last_perform_end = combat.task.active_time() + 1.0
        self.assertEqual(ruby.get_switch_priority(), SwitchPriority.HIGH)

        combat.state.boss = BossState(present=True, broken=True)
        self.assertEqual(ruby.get_switch_priority(), SwitchPriority.HIGH + 10)

    def test_normal_rotation_uses_magazine_burst_and_refill(self) -> None:
        combat, ruby = _make_ruby_team("Ruby", "Mitty", "Luruka")
        combat.switch_to(ruby)
        combat.state.element_marks.update(fire=2, lightning=1)
        actions: list[str | float] = []

        def cast_once(key: str, *, settle: float = 0.35) -> SkillCastResult:
            actions.append(key)
            return SkillCastResult.CONFIRMED

        def fire(duration: float, **_kwargs: bool) -> bool:
            actions.append(duration)
            return True

        with (
            patch.object(ruby, "wait_action", return_value=True),
            patch.object(ruby, "action_frames", side_effect=lambda _t: iter([combat.task.frame])),
            patch.object(ruby, "_ammo_count", return_value=4),
            patch.object(ruby, "cast_skill_once", side_effect=cast_once),
            patch.object(ruby, "_fire_rounds", side_effect=fire),
        ):
            ruby.perform()

        self.assertEqual(actions, ["q", 4.0, "e", 4.0, "r", 10.0, 4.0, "e", 4.0])

    def test_broken_boss_entry_casts_burst_before_q_and_refill(self) -> None:
        combat, ruby = _make_ruby_team("Ruby", "Mitty", "Luruka")
        combat.switch_to(ruby)
        combat.state.boss = BossState(present=True, broken=True)
        combat.state.element_marks.update(fire=1, lightning=1)
        actions: list[str | float] = []

        with (
            patch.object(ruby, "wait_action", return_value=True),
            patch.object(ruby, "action_frames", side_effect=lambda _t: iter([combat.task.frame])),
            patch.object(ruby, "_ammo_count", return_value=0),
            patch.object(
                ruby,
                "cast_skill_once",
                side_effect=lambda k, **_kw: actions.append(k) or SkillCastResult.CONFIRMED,
            ),
            patch.object(ruby, "_fire_rounds", side_effect=lambda d, **_kw: actions.append(d) or True),
        ):
            ruby.perform()

        self.assertEqual(actions, ["r", "q", 10.0, "e", 4.0])

    def test_zero_ammo_skips_existing_and_falls_back_to_heavy_when_no_fire(self) -> None:
        combat, ruby = _make_ruby_team("Ruby", "Mitty", "Luruka")
        combat.switch_to(ruby)
        with (
            patch.object(ruby, "action_frames", side_effect=lambda _t: iter([combat.task.frame])),
            patch.object(ruby, "_ammo_count", return_value=0),
            patch.object(ruby, "_fire_rounds", return_value=True) as fire,
            patch.object(ruby, "hold_attack", return_value=True) as hold,
            patch.object(ruby, "normal_attack", return_value=True) as attack,
        ):
            self.assertTrue(ruby._shoot_magazine(use_existing=True, allow_heavy=True))
        fire.assert_not_called()
        hold.assert_called_once_with(ruby.HEAVY_DOWN_TIME, settle=0.25)
        attack.assert_called_once_with(3)

    def test_unreadable_ammo_falls_back_to_timed_firing(self) -> None:
        combat, ruby = _make_ruby_team("Ruby", "Mitty", "Luruka")
        combat.switch_to(ruby)
        combat.state.element_marks["fire"] = 1
        with (
            patch.object(ruby, "action_frames", side_effect=lambda _t: iter([combat.task.frame])),
            patch.object(ruby, "_ammo_count", return_value=None),
            patch.object(ruby, "wait_action", return_value=True),
            patch.object(ruby, "_fire_rounds", return_value=True) as fire,
            patch.object(ruby, "cast_skill_once", return_value=SkillCastResult.CONFIRMED) as cast,
        ):
            self.assertTrue(ruby._shoot_magazine(use_existing=True, allow_heavy=True))
        self.assertEqual(fire.call_count, 2)
        cast.assert_called_once_with("e")

    def test_firing_rechecks_the_actor_after_a_refused_click(self) -> None:
        combat, ruby = _make_ruby_team("Ruby", "Mitty", "Luruka")
        combat.switch_to(ruby)
        combat.task.click = Mock(side_effect=[False, True])
        self.assertTrue(ruby._fire_rounds(0.2))
        self.assertEqual(combat.task.click.call_count, 2)

    def test_ammo_decreases_reset_stall_timer_and_stops_at_zero(self) -> None:
        combat, ruby = _make_ruby_team("Ruby", "Mitty", "Luruka")
        combat.switch_to(ruby)
        started = combat.task.active_time()
        clicks: list[float] = []
        combat.task.click = Mock(side_effect=lambda **_kw: clicks.append(combat.task.active_time() - started))

        def ammo_count(_frame: object) -> int:
            elapsed = combat.task.active_time() - started
            return 2 if elapsed < 1 else max(0, 7 - int(elapsed))

        with patch.object(ruby, "_ammo_count", side_effect=ammo_count):
            self.assertTrue(ruby._fire_rounds(ruby.MAGAZINE_FIRE_TIME, stop_on_empty=True))
        self.assertGreater(clicks[-1], 6.5)
        self.assertLess(clicks[-1], 7.3)

    def test_firing_stops_early_when_boss_breaks_and_burst_is_ready(self) -> None:
        combat, ruby = _make_ruby_team("Ruby", "Mitty", "Luruka")
        combat.switch_to(ruby)
        combat.state.boss = BossState(present=True, broken=True)
        with (
            patch.object(ruby, "action_frames", return_value=iter([combat.task.frame])),
            patch.object(ruby, "skill_ready", return_value=True),
        ):
            self.assertTrue(ruby._fire_rounds(ruby.MAGAZINE_FIRE_TIME, stop_on_empty=True, prioritize_burst=True))

    def test_choose_opener_skips_deferred_ruby_and_picks_support_when_boss_broken(self) -> None:
        combat, ruby = _make_ruby_team("TushanXiaoyu", "Ruby", "Luruka")
        xiaoyu, _, luruka = combat.chars
        combat.state.boss = BossState(present=True, broken=True)
        scheduler = DefaultScheduler(combat)
        self.assertIs(scheduler.choose_opener(xiaoyu), luruka)
        self.assertIs(scheduler.choose_switch_target(xiaoyu), ruby)

    def test_early_zero_then_unreadable_ammo_falls_back_to_firing(self) -> None:
        combat, ruby = _make_ruby_team("Ruby", "Mitty", "Luruka")
        combat.switch_to(ruby)
        started = combat.task.active_time()
        clicks: list[float] = []
        combat.task.click = Mock(side_effect=lambda **_kw: clicks.append(combat.task.active_time() - started))

        def ammo_count(_frame: object) -> int | None:
            elapsed = combat.task.active_time() - started
            return 0 if elapsed < ruby.AMMO_READ_GRACE else None

        with (
            patch.object(ruby, "_ammo_count", side_effect=ammo_count),
            patch.object(ruby, "wait_action", return_value=True),
        ):
            self.assertTrue(ruby._fire_rounds(1.5, stop_on_empty=True))
        self.assertGreater(len(clicks), 0)
        self.assertGreaterEqual(clicks[0], ruby.AMMO_READ_GRACE)

    def test_manual_switch_during_ocr_aborts_click(self) -> None:
        combat, ruby = _make_ruby_team("Ruby", "Mitty", "Luruka")
        combat.switch_to(ruby)
        combat.task.click = Mock()

        def ammo_count(_frame: object) -> int:
            combat.switch_to(combat.chars[1])
            return 8

        with (
            patch.object(ruby, "action_frames", return_value=iter([combat.task.frame])),
            patch.object(ruby, "_ammo_count", side_effect=ammo_count),
        ):
            self.assertFalse(ruby._fire_rounds(ruby.MAGAZINE_FIRE_TIME, stop_on_empty=True))
        combat.task.click.assert_not_called()
