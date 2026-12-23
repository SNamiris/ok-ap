from __future__ import annotations

import unittest
from itertools import pairwise
from unittest.mock import patch

import numpy as np

from src.char.base_char import SkillCastResult, SwitchPriority
from src.char.minamoto_chiyo import MinamotoChiyo
from src.combat.combat_events import InterruptKind
from src.combat.combat_policy import CombatPolicy
from src.combat.default_scheduler import DefaultScheduler
from src.image.combat_hud import BossState
from tests.test_combat_framework import make_combat


class TestMinamotoChiyo(unittest.TestCase):
    def setUp(self) -> None:
        self.combat = make_combat("MinamotoChiyo", "Abby", "Luruka")
        self.task = self.combat.task
        self.assertTrue(self.combat.in_combat())
        char = self.combat.chars[0]
        assert isinstance(char, MinamotoChiyo)
        self.char = char
        self.combat.state.boss = BossState(present=True)

    def test_priority_and_default_scheduler(self) -> None:
        c = self.char
        scheduler = DefaultScheduler(self.combat)
        self.assertTrue(c.defer_opening)
        self.assertEqual(c.HEAVY_DOWN_TIME, 1.6)
        self.assertEqual(c.BURST_SETTLE, 5.7)
        self.assertEqual(c.MAX_FIELD_DURATION, 20.0)
        self.assertEqual(c.get_switch_priority(), SwitchPriority.LOW)
        self.assertIs(scheduler.choose_opener(c), self.combat.chars[2])
        for ally in self.combat.chars[1:]:
            self.combat.slot_state(ally).last_perform_end = self.task.active_time()
        self.assertEqual(c.get_switch_priority(), SwitchPriority.HIGH)
        abby = self.combat.chars[1]
        self.combat.switch_to(abby)
        self.combat.state.boss = BossState(present=True, broken=True)
        self.assertEqual(c.get_switch_priority(), SwitchPriority.HIGH + 10)
        self.assertIs(scheduler.choose_switch_target(abby), c)

    def test_dark_marks_and_hidden_hud(self) -> None:
        self.combat.state.element_marks["dark"] = 1
        self.assertTrue(self.char._needs_e(6))
        self.combat.state.element_marks["dark"] = 2
        self.assertFalse(self.char._needs_e(6))
        self.assertTrue(self.char._needs_e(None))
        self.combat.state.set_policy(CombatPolicy(collect_element_marks=False))
        self.assertFalse(self.char._needs_e(6))
        self.combat.state.hud_visible = False
        with patch("src.char.minamoto_chiyo.read_minamoto_chiyo_fire") as read:
            self.assertIsNone(self.char._read_fire(np.zeros((10, 10, 3), dtype=np.uint8)))
            read.assert_not_called()

    def test_sample_accepts_first_known_zero(self) -> None:
        with patch.object(self.char, "_read_fire", side_effect=[None, 0, 5]) as read:
            self.assertEqual(self.char._sample_fire(), 0)
            self.assertEqual(read.call_count, 2)

    def spend(self, readings: list[int | None], *, step: float = 0.16) -> list[float]:
        started = self.task.now
        clicks: list[float] = []

        def frames(timeout: float):
            self.assertEqual(timeout, 7.0)
            for index, reading in enumerate(readings):
                self.task.now = started + index * step
                yield reading
            self.fail("未在预期帧停止")

        with (
            patch.object(self.char, "action_frames", side_effect=frames),
            patch.object(self.char, "_read_fire", side_effect=lambda value: value),
            patch.object(self.char, "wait_action", return_value=True),
            patch.object(self.task, "click", side_effect=lambda **kw: clicks.append(round(self.task.now - started, 3))),
        ):
            self.assertTrue(self.char._spend_fire(deadline=started + 14))
        return clicks

    def test_spend_grace_unknown_and_stall(self) -> None:
        self.assertEqual(self.spend([0, 0, 0, 0]), [])
        self.assertEqual(self.spend([0, 6, 0]), [0.16])
        self.assertEqual(self.spend([None] * 16), [0.0, 0.32, 0.64, 0.96, 1.28, 1.6, 1.92, 2.24])
        self.assertEqual(len(self.spend([6] * 12, step=0.36)), 11)
        self.assertEqual(len(self.spend([None] * 6 + [5] + [None] * 17)), 12)

    def test_spend_fire_rise_refreshes_stall_without_speedup(self) -> None:
        # t=2.20 从 4 涨到 5 刷新停滞计时但不置 consumed，按 3.8s 首次停滞窗口在 t=6.16 停手。
        clicks = self.spend([4] * 10 + [5] * 19, step=0.22)
        self.assertEqual(clicks[0], 0.0)
        self.assertGreater(clicks[-1], 5.0)
        for prev, curr in pairwise(clicks):
            self.assertGreaterEqual(round(curr - prev, 3), self.char.ATTACK_INTERVAL)

    def test_cast_burst_r_waits_only_when_confirmed(self) -> None:
        for result, elapsed, expected_wait in (
            (SkillCastResult.CONFIRMED, 0.45, 5.25),
            (SkillCastResult.CONFIRMED, 6.0, None),
            (SkillCastResult.SENT, 0.45, None),
            (SkillCastResult.NOT_SENT, 0.0, None),
        ):
            with self.subTest(result=result, elapsed=elapsed):
                self.task.now = 0.0

                def cast_once(
                    key: str,
                    *,
                    settle: float = 0.35,
                    elapsed: float = elapsed,
                    result: SkillCastResult = result,
                ) -> SkillCastResult:
                    self.assertEqual((key, settle), ("r", 0.45))
                    self.assertEqual(self.combat.blocked_interrupts, InterruptKind.PREEMPT)
                    self.task.now += elapsed
                    return result

                with (
                    patch.object(self.char, "cast_skill_once", side_effect=cast_once),
                    patch.object(self.char, "wait_action", return_value=True) as wait_action,
                ):
                    self.assertEqual(self.char._cast_burst_r(), result.sent)
                if expected_wait is None:
                    wait_action.assert_not_called()
                else:
                    wait_action.assert_called_once()
                    self.assertAlmostEqual(wait_action.call_args.args[0], expected_wait, places=6)

    def test_extend_burst_spends_fire_when_break_ends_during_r(self) -> None:
        self.combat.state.boss = BossState(present=True, broken=True)
        actions: list[str] = []

        def cast_r() -> bool:
            actions.append("r")
            self.combat.state.boss = BossState(present=True, broken=False)
            return True

        with (
            patch.object(self.char, "dodge", side_effect=lambda: actions.append("dodge") or True),
            patch.object(self.char, "skill_ready", return_value=True),
            patch.object(
                self.char, "cast_skill_once", side_effect=lambda key: actions.append(key) or SkillCastResult.CONFIRMED
            ),
            patch.object(self.char, "_cast_burst_r", side_effect=cast_r),
            patch.object(self.char, "_dodge_skip_a12", side_effect=lambda **kw: actions.append("skip") or False),
            patch.object(self.char, "_spend_fire", side_effect=lambda **kw: actions.append("spend") or True),
        ):
            self.char._extend_burst(deadline=self.task.now + 20.0)
        self.assertEqual(actions, ["dodge", "e", "r", "spend"])

    def test_spend_speeds_up_after_decrease(self) -> None:
        self.assertEqual(self.spend([6, 6, 5, 5, 4, 0], step=0.24), [0, 0.48, 0.72, 0.96])

    def test_spend_rechecks_before_click_and_respects_deadline(self) -> None:
        with (
            patch.object(self.char, "action_frames", return_value=[self.task.frame]) as frames,
            patch.object(self.char, "_read_fire", return_value=6),
            patch.object(self.char, "wait_action", return_value=False),
            patch.object(self.task, "click") as click,
        ):
            self.assertFalse(self.char._spend_fire(deadline=self.task.now + 1))
            frames.assert_called_once_with(1.0)
            click.assert_not_called()

    def rotation(self, fire: int, *, ready: bool = True, break_after: bool = False) -> list[str]:
        actions: list[str] = []

        def cast(key: str, *, settle: float = 0.35) -> SkillCastResult:
            actions.append(key)
            if key == "r":
                self.assertEqual(settle, 0.45)
                self.assertEqual(self.combat.blocked_interrupts, InterruptKind.PREEMPT)
            return SkillCastResult.CONFIRMED

        def hold(duration: float, *, settle: float) -> bool:
            self.assertEqual((duration, settle), (1.6, 0.3))
            self.assertEqual(self.combat.blocked_interrupts, InterruptKind.PREEMPT)
            actions.append("hold")
            return True

        def spend(*, deadline: float) -> bool:
            actions.append("spend")
            if break_after:
                self.combat.state.boss = BossState(present=True, broken=True)
            return True

        with (
            patch.object(self.char, "wait_action", return_value=True),
            patch.object(self.char, "cast_skill_once", side_effect=cast),
            patch.object(self.char, "_sample_fire", side_effect=lambda grace=None: fire if grace is None else 3),
            patch.object(self.char, "_spend_fire", side_effect=spend),
            patch.object(self.char, "hold_attack", side_effect=hold),
            patch.object(self.char, "skill_ready", return_value=ready),
            patch.object(self.char, "normal_attack", side_effect=lambda: actions.append("a") or True),
            patch.object(self.char, "dodge", side_effect=lambda: actions.append("dodge") or True),
        ):
            self.char.do_perform()
        return actions

    def test_spend_retries_rejected_input_and_stops_at_deadline(self) -> None:
        deadline = self.task.now + 1.0

        def frames(timeout: float):
            for _ in range(4):
                self.task.now += 0.25
                yield self.task.frame

        with (
            patch.object(self.char, "action_frames", side_effect=frames),
            patch.object(self.char, "_read_fire", return_value=6),
            patch.object(self.char, "wait_action", return_value=True),
            patch.object(self.task, "click", side_effect=[False, False, True]) as click,
        ):
            self.assertFalse(self.char._spend_fire(deadline=deadline))
            self.assertEqual(click.call_count, 3)

    def test_spend_skips_click_if_hud_returns_after_deadline(self) -> None:
        deadline = self.task.now + 0.2

        def hide_hud_after_sample(frame):
            self.combat.team_manager.team_state = lambda frame: (
                self.task.hud if self.task.now > deadline else (False, -1, 0)
            )
            return 6

        with patch.object(self.char, "_read_fire", side_effect=hide_hud_after_sample):
            self.assertFalse(self.char._spend_fire(deadline=deadline))
        self.assertTrue(self.combat.state.hud_visible)
        self.task.click.assert_not_called()

    def test_interrupted_heavy_releases_button_and_restores_preemption(self) -> None:
        device = self.task.executor.interaction

        def hide_hud(key):
            self.task.hud = (False, -1, 0)

        device.mouse_down.side_effect = hide_hud
        with (
            patch("src.char.base_char.skill_ready", return_value=False),
            patch("src.char.minamoto_chiyo.read_minamoto_chiyo_fire", return_value=2),
        ):
            self.char.perform()
        device.mouse_up.assert_called_once_with(key="left")
        self.assertEqual(self.combat.blocked_interrupts, InterruptKind.NONE)
        self.task.click.assert_not_called()

    def test_no_second_round_with_less_than_one_second(self) -> None:
        def spend(*, deadline: float) -> bool:
            self.task.now = deadline - 0.9
            return True

        self.combat.state.boss = BossState(present=True, broken=True)
        with (
            patch.object(self.char, "wait_action", return_value=True),
            patch.object(self.char, "cast_skill_once", return_value=SkillCastResult.CONFIRMED),
            patch.object(self.char, "_sample_fire", return_value=6),
            patch.object(self.char, "_spend_fire", side_effect=spend),
            patch.object(self.char, "dodge") as dodge,
        ):
            self.char.do_perform()
            dodge.assert_not_called()

    def test_high_fire_first(self) -> None:
        self.combat.state.boss = BossState()
        for fire in (5, 6):
            self.assertEqual(self.rotation(fire), ["q", "spend"])

    def test_reserve_r_first_turn_only(self) -> None:
        self.assertEqual(self.rotation(2), ["q", "e", "hold", "spend"])
        self.combat.slot_state(self.char).last_perform_end = self.task.now
        self.assertEqual(self.rotation(2), ["q", "r", "e", "hold", "spend"])

    def test_first_turn_uses_r_when_only_chiyo_is_available(self) -> None:
        combat = make_combat("MinamotoChiyo", "BaseChar", "BaseChar", meta=None)
        with patch("src.combat.combat.selected_plan", return_value=""):
            self.assertTrue(combat.in_combat())
        char = combat.chars[0]
        combat.state.boss = BossState(present=True)
        with (
            patch("src.char.base_char.skill_ready", side_effect=lambda frame, key: key == "r"),
            patch("src.char.minamoto_chiyo.read_minamoto_chiyo_fire", side_effect=[2, 6, 6, 0, 0, 0, 0]),
        ):
            char.perform()
        self.assertEqual(combat.task.sent_keys, ["r"])

    def test_break_refill_with_and_without_r(self) -> None:
        for ready in (True, False):
            self.combat.state.boss = BossState(present=True)
            refill = ["e", "r"] if ready else ["hold", "e"]
            self.assertEqual(
                self.rotation(2, ready=ready, break_after=True),
                ["q", "e", "hold", "spend", "dodge", *refill, "a", "dodge", "a", "dodge", "spend"],
            )

    def test_break_ends_during_skip(self) -> None:
        self.combat.state.boss = BossState(present=True, broken=True)

        def attack() -> bool:
            self.combat.state.boss = BossState(present=True)
            return True

        with patch.object(self.char, "normal_attack", side_effect=attack), patch.object(self.char, "dodge") as dodge:
            self.assertFalse(self.char._dodge_skip_a12())
            dodge.assert_not_called()
