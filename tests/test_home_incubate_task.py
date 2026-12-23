import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.feature_list import FeatureList
from src.home.buildings import BuildingNavigator
from src.home.hatch_config import MODE, ORDERED, REFILL, SPECIAL, STRATEGY
from src.home.production import count_idle_slots
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from tests.test_home_fixtures import screen_executor

ROOT = Path(__file__).resolve().parents[1]


def paste(frame, name, x, y):
    crop = cv2.imread(str(ROOT / "tests/fixtures/home_hatch" / f"{name}.png"))
    assert crop is not None, name
    h, w = crop.shape[:2]
    frame[y : y + h, x : x + w] = crop
    return frame


class HomeIncubateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.features = FeatureSet(debug=False, coco_json="", **config["template_matching"])
        claim = cv2.imread(str(ROOT / "ok_templates/home_hatch_claim.png"))
        assert claim is not None
        cls.claim = cv2.resize(claim, (1920, 1080), interpolation=cv2.INTER_AREA)
        empty = cls.claim.copy()
        empty[168:940, 515:1210] = 220
        empty[540:950, 206:462] = 60
        paste(empty, "empty_slots", 211, 550)
        # 同一座空桩，前四格依次为其他桩孵化中、带标志、其他桩排队中、可用。
        cls.other = paste(empty.copy(), "other_station", 530, 184)
        cls.queued = paste(cls.other.copy(), "other_queue", 530, 184)
        cls.ready = paste(cls.queued.copy(), "available", 910, 184)
        cls.ready[184:325, 775:901] = cls.other[184:325, 775:901]
        paste(cls.ready, "card_cost", 1270, 300)
        paste(cls.ready, "start_button", 1470, 866)
        cls.prompt = paste(np.zeros_like(cls.claim), "card_prompt", 515, 470)
        cls.checked = paste(cls.prompt.copy(), "remembered", 865, 537)
        cls.started = empty.copy()
        cls.started[550:650, 211:304] = cls.claim[550:650, 211:304]

    def setUp(self):
        executor = screen_executor()
        executor.feature_set = self.features
        self.task = task = HomeHatchTask(executor, Mock(tr=str))
        task.config = {**task.default_config, MODE: REFILL, STRATEGY: ORDERED, SPECIAL: False}
        task.click = self.click = Mock(return_value=True)
        task.sleep = Mock()
        task.scroll_relative = Mock()
        task.click_box = self.click_box = Mock()
        task.send_key = Mock()
        task.ui_ensure = Mock(return_value=True)
        task.info_set = self.info = Mock()
        self.nav = BuildingNavigator(task)
        self.nav.ensure_list = Mock()
        self.nav.cards = Mock(return_value={(0, 0): Mock()})
        self.nav.open = Mock()
        self.nav.close = self.close = Mock()
        self.nav.scroll = Mock(return_value=True)
        self.nav.leave_list = self.leave = Mock()

    def replay(self, *frames):
        # Three empty basket observations precede the placement visit.
        stream = enumerate((self.other, self.other, self.other, *frames))
        self.now = 0.0
        self.task.active_time = lambda: self.now

        def observations(*args, **kwargs):
            for index, frame in stream:
                self.now += 0.8 if index < 3 else 0.1
                yield frame

        self.task.loop = Mock(side_effect=observations)

    def test_only_starts_first_free_unmarked_egg_and_verifies_slot(self):
        self.assertEqual(count_idle_slots(self.task, self.other), 4)
        self.assertEqual(count_idle_slots(self.task, self.started), 3)
        self.replay(
            self.other,
            self.other,
            self.other,
            self.other,
            self.queued,
            self.queued,
            self.ready,
            self.ready,
            self.ready,
            self.prompt,
            self.prompt,
            self.checked,
            self.checked,
            self.other,
            self.started,
            None,
            self.started,
            self.started,
        )
        with patch("src.home.hatch.BuildingNavigator", return_value=self.nav):
            self.task.run()
        self.info.assert_any_call("本次放入的奇波蛋", 1)
        self.close.assert_called_once_with()
        self.leave.assert_called_once_with()
        self.click_box.assert_not_called()
        clicks = [c.args for c in self.click.call_args_list]
        self.assertEqual([round(c[0] * 1920) for c in clicks[:3]], [840, 967, 1574])
        self.assertEqual(
            [c[0].name for c in clicks[3:]],
            [FeatureList.dialog_remember_uncheck] * 2 + [FeatureList.confirm_button_2] * 2,
        )
        self.assertEqual(len(clicks), 7)
