"""Run the combat scheduler with an offline party, game clock and input device."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from ok import TaskDisabledException

from src.char.metsa import Metsa
from src.char.mitty import Mitty
from src.combat import META, BaseChar, Combat, CombatOutcome, CombatScene, SwitchTimeoutException, TeamManager
from src.combat.flash_defense import FlashDefenseSettings
from src.combat.team_manager import TeamSlot
from src.core.base_game_task import BaseGameTask


class GameTask(BaseGameTask):
    def __init__(self, size):
        executor = SimpleNamespace(frame=object(), scene=CombatScene(), debug=False, interaction=Mock())
        super().__init__(executor, SimpleNamespace(tr=str))
        self.now = 100.0
        self.hud = (True, 0, size)
        self.battle_visible = True
        self.sent_keys = []
        self.click = Mock(return_value=True)

    def active_time(self):
        return self.now

    def detect_in_combat(self):
        return self.battle_visible

    def next_frame(self):
        self.now += 0.05
        self.scene.reset()
        return self.frame

    def sleep(self, timeout):
        self.now += timeout

    def send_key(self, key, down_time=0.02, interval=-1, after_sleep=0):
        self.sent_keys.append(key)
        if key in ("1", "2", "3"):
            self.hud = (True, int(key) - 1, self.hud[2])


def make_combat(*names, meta=META):
    task = GameTask(len(names))
    manager = TeamManager()
    manager.team_state = lambda frame: task.hud
    manager.observe = Mock(return_value=tuple(TeamSlot(char_name=name, similarity=0.95) for name in names))
    return Combat(task, meta, team_manager=manager, flash_settings=FlashDefenseSettings)


class TestCombat(unittest.TestCase):
    def test_default_rotation_preserves_hud_slot_numbers_when_portraits_are_missing(self):
        for names, turns, switches in (
            (("BaseChar", "BaseChar", "BaseChar"), [1, 1, 1], []),
            (("BaseChar", "BaseChar", "Starborn"), [3, 3, 3], ["3"]),
            (("Starborn", "BaseChar", "Maple"), [1, 3, 1], ["3", "1"]),
        ):
            with self.subTest(names=names):
                combat = make_combat(*names, meta=None)
                task = combat.task
                actions = []
                combat.combat_end_condition = lambda: task.now > 120 or len(actions) == 3

                def attack(char):
                    actions.append(char.index + 1)
                    task.sleep(1.5)

                with (
                    patch("src.combat.combat.selected_plan", return_value=""),
                    patch.object(BaseChar, "do_perform", attack),
                ):
                    self.assertTrue(combat.combat_once())
                self.assertEqual(actions, turns)
                self.assertEqual(task.sent_keys, switches)
                self.assertEqual([char.char_name for char in combat.chars], list(names))
                self.assertFalse(combat.state.active)

    def test_morwyn_team_opens_with_supports_and_spends_only_available_charges(self):
        # 末音有大招时，第二次 E 依靠 R 刷新；没有大招时直接使用两层 E。
        for burst, combo in ((True, "q aaa e aaa r e aaa"), (False, "q aa e aa e aa aaaaa")):
            with self.subTest(burst=burst):
                combat = make_combat("Morwyn", "Mitty", "Metsa")
                task = combat.task
                attacks = []
                holds = []
                task.click.side_effect = lambda **_: attacks.append("a")
                device = task.executor.interaction
                device.mouse_down.side_effect = lambda **_: holds.append(task.now)
                send = task.send_key
                charges = [dict.fromkeys("qer", 1) for _ in range(3)]
                if not burst:
                    charges[0].update(e=2, r=0)

                def release(key):
                    if device.mouse_up.call_count == 1:
                        return False
                    holds.append(task.now)
                    return True

                def key_press(key):
                    slot = task.hud[1]
                    if not key.isdigit():
                        charges[slot][key] -= 1
                        if slot == 0:
                            attacks.append(key)
                            if key == "r":
                                charges[slot]["e"] += 1
                    send(key)

                def ready(frame, key):
                    return charges[task.hud[1]][key] > 0

                device.mouse_up.side_effect = release
                task.send_key = key_press
                combat.combat_end_condition = lambda: task.now > 130 or task.sent_keys.count("3") == 2
                with patch("src.char.base_char.skill_ready", side_effect=ready):
                    self.assertTrue(combat.combat_once())
                self.assertEqual(task.sent_keys[:9], ["3", "r", "e", "q", "2", "e", "q", "r", "1"])
                self.assertEqual("".join(attacks), combo.replace(" ", ""))
                self.assertEqual(task.sent_keys[-1], "3")
                self.assertEqual(device.mouse_up.call_args_list, [call(key="left")] * 3)
                first, second, third, fourth = holds
                self.assertAlmostEqual(second - first, Metsa.HEAVY_DOWN_TIME, delta=0.051)
                self.assertAlmostEqual(fourth - third, Mitty.HOLD_ATTACK_TIME, delta=0.051)

    def test_switch_waits_for_the_target_slot_and_never_sends_during_a_hud_gap(self):
        for scenario in ("already active", "dropped twice", "hidden"):
            with self.subTest(scenario=scenario):
                combat = make_combat("Starborn", "Metsa")
                task = combat.task
                if scenario == "already active":
                    task.hud = (True, 1, 2)
                self.assertTrue(combat.in_combat())
                first, target = combat.chars
                started = task.now
                after_switch = Mock()

                def press(key):
                    self.assertEqual(task.hud, (True, 0, 2))
                    task.sent_keys.append(key)
                    if len(task.sent_keys) == 3:
                        task.hud = (False, -1, 0)

                def observe(frame):
                    if scenario == "dropped twice" and not task.hud[0] and task.now > started + 1:
                        task.hud = (True, 1, 2)
                    return task.hud

                task.send_key = press
                combat.team_manager.team_state = observe
                if scenario == "hidden":
                    task.hud = (False, -1, 0)
                    with self.assertRaises(SwitchTimeoutException):
                        combat.switch_to(target, after_switch)
                    after_switch.assert_not_called()
                    self.assertFalse(task.sent_keys or combat.state.active)
                    self.assertLess(task.now - started, combat.switch_char_time_out + combat.HUD_HIDE_TIMEOUT + 0.1)
                    continue
                self.assertIs(combat.switch_to(target, after_switch), target)
                after_switch.assert_called_once_with(target)
                self.assertIs(combat.get_current_char(), target)
                self.assertEqual(task.sent_keys, ["2"] * (3 if scenario == "dropped twice" else 0))
                if task.sent_keys:
                    self.assertEqual(first.last_switch_time, target.last_switch_in_time)
                    self.assertGreater(first.last_switch_time, started + 1)

    def test_interrupted_charge_releases_the_original_input_before_leaving_combat(self):
        for end in ("disabled", "combat ended", "hud hidden"):
            with self.subTest(end=end):
                combat = make_combat("Mitty", "Starborn")
                task = combat.task
                combat.combat_end_condition = lambda: task.now > 120
                device = task.executor.interaction

                def interrupt(key):
                    if end == "disabled":
                        task.next_frame = Mock(side_effect=TaskDisabledException)
                    elif end == "combat ended":
                        task.battle_visible = False
                    else:
                        task.hud = (False, -1, 0)

                device.mouse_down.side_effect = interrupt
                with patch("src.char.base_char.skill_ready", return_value=False):
                    if end == "disabled":
                        with self.assertRaises(TaskDisabledException):
                            combat.combat_once()
                        self.assertEqual(combat.last_result.outcome, CombatOutcome.TASK_DISABLED)
                    else:
                        self.assertTrue(combat.combat_once())
                        expected = CombatOutcome.ENDED if end == "combat ended" else CombatOutcome.SWITCH_TIMEOUT
                        self.assertEqual(combat.last_result.outcome, expected)
                device.mouse_down.assert_called_once_with(key="left")
                device.mouse_up.assert_called_once_with(key="left")
                self.assertFalse(task.sent_keys or combat.state.active)
                self.assertIsNone(combat.scheduler)
