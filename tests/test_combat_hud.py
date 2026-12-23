"""Replay visible combat cues through the scheduler and defense monitor."""

import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
import numpy as np

from src.combat import FlashDefenseMonitor, SkillCastResult
from src.combat.flash_defense import CombatFlashDefense, FlashDefenseSettings
from src.image.combat_flash import read_combat_flash
from src.image.combat_hud import battle_visible
from tests.test_combat_framework import make_combat

FIXTURES = Path(__file__).parent / "fixtures" / "combat"


def hud_frames(name, count, x, y):
    # 实机裁图按时间顺序纵向排列，保留测试所需的 HUD，不包含玩家信息。
    image = cv2.imread(str(FIXTURES / name))
    assert image is not None
    for sample in np.vsplit(image, count):
        frame = np.zeros((1080, 1920, 3), np.uint8)
        h, w = sample.shape[:2]
        frame[y : y + h, x : x + w] = sample
        yield frame


def flash_frame(color, x=480, *, background=(0, 0, 0)):
    frame = np.full((540, 960, 3), background, dtype=np.uint8)
    cv2.line(frame, (x - 78, 270), (x + 78, 270), color, 2)
    cv2.line(frame, (x, 192), (x, 348), color, 2)
    return frame


class TestCombatHud(unittest.TestCase):
    def test_battle_signals_distinguish_timers_and_health_bars_from_attack_effects(self):
        for name, count, x, y, visible in (
            ("timers.png", 3, 835, 146, True),
            ("boss_bar.png", 1, 643, 82, True),
            ("enemy_bar.png", 1, 936, 440, True),
            ("distant_enemy.webp", 1, 862, 444, True),
            ("tilted_enemy.webp", 1, 1160, 408, True),
            ("wood_enemy_bar.webp", 1, 637, 313, True),
            ("bright_enemy_badges.webp", 1, 648, 400, True),
            ("xiaoyu_attacks.webp", 3, 860, 600, False),
        ):
            for index, frame in enumerate(hud_frames(name, count, x, y)):
                for size in ((1280, 720), (1920, 1080), (2560, 1440)):
                    with self.subTest(name=name, sample=index, size=size):
                        self.assertEqual(battle_visible(cv2.resize(frame, size)), visible)
        self.assertFalse(battle_visible(None))

    def test_shield_prompt_interrupts_a_rotation_only_while_the_boss_is_breakable(self):
        bars = list(hud_frames("boss_states.png", 7, 640, 72))
        prompts = list(hud_frames("shield_prompts.png", 7, 1005, 389))
        combat = make_combat("Starborn")
        task = combat.task
        task.executor.frame = prompts[2]  # F 徽章单独出现时，不能触发破盾。
        attempts = []

        def send(key):
            task.sent_keys.append(key)
            if key == "r":
                task.executor.frame = bars[2] | prompts[2]
            elif key == "f":
                attempts.append(task.now)
                if len(attempts) == 2:
                    task.executor.frame = bars[4] | prompts[4]  # 已击破，F 徽章尚未消失。
            elif key == "q":
                task.battle_visible = False

        task.send_key = send
        combat.combat_end_condition = lambda: task.now > 110
        with patch("src.char.base_char.skill_ready", side_effect=lambda frame, key: key not in task.sent_keys):
            self.assertTrue(combat.combat_once())
        self.assertEqual(task.sent_keys, ["r", "f", "f", "e", "q"])
        self.assertGreaterEqual(attempts[1] - attempts[0], 0.35)
        self.assertFalse(combat.state.active)

    def test_skill_cast_waits_for_cooldown_and_never_spends_a_second_charge(self):
        ready, q_only, e_only, empty = hud_frames("skills.png", 4, 1584, 938)
        for key, before, after, expected in (
            ("r", ready, q_only, SkillCastResult.CONFIRMED),
            ("q", q_only, empty, SkillCastResult.CONFIRMED),
            ("e", e_only, empty, SkillCastResult.CONFIRMED),
            ("e", e_only, e_only, SkillCastResult.SENT),
            ("e", empty, empty, SkillCastResult.NOT_SENT),
        ):
            with self.subTest(skill=key, result=expected):
                combat = make_combat("Starborn", "Metsa")
                task = combat.task
                task.executor.frame = before
                self.assertTrue(combat.in_combat())
                actor, ally = combat.chars

                def send(skill):
                    task.sent_keys.append(skill)
                    if len(task.sent_keys) < 3:
                        return False
                    task.executor.frame = after
                    return True

                task.send_key = send
                self.assertIs(ally.cast_skill_once(key), SkillCastResult.NOT_SENT)
                self.assertIs(actor.cast_skill_once(key), expected)
                self.assertEqual(task.sent_keys, [key] * 3 if expected.sent else [])

    def test_flash_requires_bright_thin_arms_even_when_the_background_is_bright(self):
        for background, color, expected in (
            ((240, 238, 252), (140, 150, 255), "red"),
            ((230, 245, 255), (145, 235, 255), "yellow"),
            ((120, 175, 200), (110, 240, 255), "yellow"),
        ):
            with self.subTest(background=background):
                frame = flash_frame(color, background=background)
                self.assertEqual(read_combat_flash(frame), expected)
                cv2.line(frame, (402, 270), (558, 270), color, 16)
                self.assertIsNone(read_combat_flash(frame))

        for dull, center in (((80, 165, 180), (20, 207, 255)), ((60, 60, 175), (20, 20, 255))):
            with self.subTest(dull=dull):
                frame = flash_frame(dull)
                frame[270, 480] = center
                self.assertIsNone(read_combat_flash(frame))
                cv2.line(frame, (402, 272), (558, 272), (255, 255, 255), 1)
                cv2.line(frame, (482, 192), (482, 348), (255, 255, 255), 1)
                self.assertIsNone(read_combat_flash(frame))

        corner = flash_frame((80, 220, 255))
        corner[268:360, 478:580] = (80, 220, 255)
        corner[270, 480] = (200, 245, 255)
        self.assertIsNone(read_combat_flash(corner))
        self.assertIsNone(read_combat_flash(flash_frame((255, 255, 255), background=(120, 175, 200))))

    def test_flash_retries_rejected_input_and_preempts_only_once_for_each_cue(self):
        red = flash_frame((20, 20, 255))
        yellow = flash_frame((20, 207, 255), x=24)
        combat = make_combat("Starborn")
        self.assertTrue(combat.in_combat())
        task = combat.task
        device = task.executor.interaction
        device.hwnd_window = SimpleNamespace(hwnd=42, top_hwnd=42)
        task.send_key = Mock(side_effect=[False, False, True])
        defense = CombatFlashDefense(combat, FlashDefenseSettings(enabled=True))
        with (
            patch("src.combat.flash_defense.win32gui.GetForegroundWindow", return_value=42),
            patch.object(FlashDefenseMonitor, "start"),  # 用模拟时钟逐帧驱动，无后台线程。
            defense.running(dodge=True, parry=True),
        ):
            monitor = combat.flash_monitor
            assert monitor is not None
            for frame, fired in (
                (flash_frame((20, 20, 255), x=24), False),  # 边缘残缺红光。
                (red, False),
                (red, False),  # 同一帧不再次发键。
                (red.copy(), False),
                (None, False),
                (red.copy(), True),
                (red.copy(), False),
                (yellow, True),
                (yellow.copy(), False),
            ):
                task.sleep(0.05)
                task.executor._frame = frame
                with combat.preempt_perform_on_flash() as interrupted:
                    self.assertEqual(monitor.step_once(), fired)
                    self.assertEqual(interrupted.is_set(), fired)
            self.assertEqual(task.send_key.call_args_list, [call("lshift", down_time=0.08, after_sleep=0)] * 3)
            device.click.assert_called_once_with(key="right", down_time=0.08)
            events = combat.state.events.drain()
            self.assertEqual([e.name for e in events], ["combat.flash_red", "combat.flash_yellow"])
        self.assertTrue(monitor.is_stopped)
        self.assertIsNone(combat.flash_monitor)
