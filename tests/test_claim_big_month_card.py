import unittest
from pathlib import Path
from unittest.mock import Mock

import cv2
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.tasks.onetime.claim_daily_task import ClaimDailyTask

TEMPLATES = Path(__file__).resolve().parents[1] / "ok_templates"


def read_frame(name):
    frame = cv2.imread(str(TEMPLATES / name))
    assert frame is not None, name
    return frame


class TestClaimBigMonthCard(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 FeatureSet.__init__ 漏标 str | None
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        cls.tasks = read_frame("screenshot_20260925_140933.png")
        cls.rewards = read_frame("screenshot_20260925_140938.png")
        cls.limit = read_frame("big_month_card_weekly_exp_limit.png")

    def replay(self, *frames):
        executor = Mock(feature_set=self.templates, exit_event=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        task = object.__new__(ClaimDailyTask)
        task._executor = executor
        task.ui_ensure = Mock(return_value=True)
        task.click = Mock(return_value=True)
        task.sleep = Mock()
        sequence = iter(frames)
        elapsed = 0.0

        def next_frame():
            nonlocal elapsed
            elapsed += 0.5
            executor.frame = next(sequence, self.rewards)
            return executor.frame

        task.next_frame = next_frame
        task.active_time = lambda: elapsed
        task.claim_big_month_card()
        return [call.args[0] for call in task.click.call_args_list]

    def test_weekly_limit_confirmed_once_then_rewards_even_if_red_dot_remains(self):
        ready = self.rewards.copy()
        ready[825:895, 1590:1890] = self.tasks[825:895, 1590:1890]  # 奖励页也有一键领取
        claim, confirm, switch, reward = self.replay(
            self.tasks, self.tasks, self.limit, self.limit, self.tasks, self.tasks, self.tasks, ready, ready
        )
        self.assertEqual(claim.name, "big_month_card_button_claim_all")
        self.assertEqual(confirm.name, "confirm_button_3")
        x, y = confirm.center()
        self.assertTrue(1094 < x < 1394 and 638 < y < 688)
        self.assertEqual(switch.center(), (852, 1050))
        self.assertEqual(reward.name, "big_month_card_button_claim_all")

    def test_other_confirm_dialog_is_ignored_and_level_up_still_closes(self):
        other = read_frame("screenshot_20261126_123546.png")
        level_up = read_frame("screenshot_20260925_153427.png")
        done = self.tasks.copy()
        done[810:864, 1805:1901] = 0  # 领取后红点消失
        claim, close, switch = self.replay(self.tasks, self.tasks, other, level_up, done, done, done)
        self.assertEqual(claim.name, "big_month_card_button_claim_all")
        self.assertEqual(close.center(), (963, 964))
        self.assertEqual(switch.center(), (852, 1050))
