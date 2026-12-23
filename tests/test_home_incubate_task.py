from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import cv2
import numpy as np
from ok import WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.feature_list import FeatureList
from src.home.buildings import BuildingNavigator
from src.home.hatch_config import MODE, ORDERED, REFILL, SPECIAL, STRATEGY
from src.home.production import count_idle_slots
from src.super_queue.model import Member, Plan
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.queue_members import ReviewRequired
from tests.test_home_fixtures import screen_executor
from tests.test_super_queue_host import QueueFixture

ROOT = Path(__file__).resolve().parents[1]


def paste(frame, name, x, y):
    crop = cv2.imread(str(ROOT / "tests/fixtures/home_hatch" / f"{name}.png"))
    assert crop is not None, name
    h, w = crop.shape[:2]
    frame[y : y + h, x : x + w] = crop
    return frame


class HomeIncubateTests(QueueFixture):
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
        super().setUp()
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
        task.ensure_main = self.ensure_main = Mock()
        task.screenshot = Mock()
        task.info_set = self.info = Mock()
        self.nav = BuildingNavigator(task)
        self.nav.ensure_list = Mock()
        self.nav.cards = Mock(return_value={(0, 0): Mock()})
        self.nav.open = self.open_building = Mock()
        self.nav.close = self.close = Mock()
        self.nav.scroll = Mock(return_value=True)
        self.nav.leave_list = self.leave = Mock()

    def replay(self, *frames):
        # Three empty basket observations precede the placement visit.
        stream = enumerate((self.other, self.other, self.other, *frames))
        self.now = 0.0
        self.host.active_time = self.task.active_time = lambda: self.now

        def observations(*args, **kwargs):
            for index, frame in stream:
                self.now += 0.8 if index < 3 else 0.1
                yield frame

        self.task.loop = Mock(side_effect=observations)

    def placement(self, *result):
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
            *result,
        )

    def test_only_starts_first_free_unmarked_egg_and_verifies_slot(self):
        self.assertEqual(count_idle_slots(self.task, self.other), 4)
        self.assertEqual(count_idle_slots(self.task, self.started), 3)
        vars(self.task)["queue_context"] = ctx = SimpleNamespace(pending_review="")
        self.placement(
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
        self.assertFalse(ctx.pending_review)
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

    def test_unconfirmed_placement_stops_daily_retry_and_does_not_repeat_the_visit(self):
        self.placement(self.prompt, self.checked, self.started, None, self.started, None)
        self.executor.onetime_tasks.append(self.task)
        step = Member("daily_step", "hatch", retries=1, retry_interval=0)
        self.host.pending_plan = Plan((step, self.member), repeat=False, production=False)
        with (
            patch("src.home.hatch.BuildingNavigator", return_value=self.nav),
            self.assertRaisesRegex(ReviewRequired, "未能确认孵化已开始"),
        ):
            self.host.run()
        self.open_building.assert_called_once()
        self.assertEqual(self.click.call_args.args[0].name, FeatureList.confirm_button_2)
        self.child.run.assert_not_called()

    def test_failed_collection_still_exits_to_main_before_independent_work(self):
        self.task.loop = Mock(return_value=())
        self.executor.onetime_tasks.append(self.task)
        step = Member("daily_step", "hatch", retries=1, retry_interval=0)
        self.host.pending_plan = Plan((step, self.member), repeat=False, production=False)
        with patch("src.home.hatch.BuildingNavigator", return_value=self.nav):
            result = self.host.run()
        self.assertIn("未能确认孵化领取结果", result.review)
        self.ensure_main.assert_called_with(time_out=30)
        self.click.assert_not_called()
        self.child.run.assert_called_once()

    def test_rejected_start_only_withdraws_an_unsubmitted_placement(self):
        for initial in (False, True):
            with self.subTest(initial=initial):
                vars(self.task)["queue_context"] = ctx = SimpleNamespace(pending_review="")
                self.placement(*([self.ready] * 17))
                self.click.reset_mock()
                self.click.side_effect = [True, True, initial, False]
                with (
                    patch("src.home.hatch.BuildingNavigator", return_value=self.nav),
                    self.assertRaisesRegex(WaitFailedException, "未能确认孵化已开始"),
                ):
                    self.task.run()
                self.assertEqual(self.click.call_count, 4)
                self.assertEqual(bool(ctx.pending_review), initial)

    def test_start_click_can_raise_after_dispatch(self):
        vars(self.task)["queue_context"] = ctx = SimpleNamespace(pending_review="")
        self.placement()
        self.click.side_effect = [True, True, InterruptedError()]
        with patch("src.home.hatch.BuildingNavigator", return_value=self.nav), self.assertRaises(InterruptedError):
            self.task.run()
        self.assertIn("未能确认孵化已开始", ctx.pending_review)
