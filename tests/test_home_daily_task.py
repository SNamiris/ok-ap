import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.feature_list import FeatureList
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask

SCREENSHOTS = Path(__file__).resolve().parents[1] / "ok_templates"
MEDAL = np.s_[160:281, 900:1021]


def _imread(path: Path) -> np.ndarray:
    frame = cv2.imread(str(path))
    assert frame is not None, f"无法读取测试样本: {path}"
    return frame


class TestHomeDailyHatch(unittest.TestCase):
    @staticmethod
    def _task():
        task = HomeDailyTask(Mock(), Mock())
        task.config = {}
        task.claim = Mock()
        task.ui_ensure = Mock()
        return task

    def test_home_daily_runs_hatch_after_harvest(self):
        task = self._task()
        order = []
        task.claim.side_effect = lambda: order.append("harvest")
        task.ui_ensure.side_effect = lambda _: order.append("return")
        with patch("src.tasks.onetime.home_daily_task.DailyFeature") as feature:
            feature.return_value.run.side_effect = lambda: order.append("collect")
            task.run_home_daily()
        self.assertTrue(task.default_config["自动孵化桩"])
        self.assertFalse(task.default_config["孵蛋"])
        self.assertEqual(task.config_type["自动孵化桩"]["sub_configs"], {True: ["孵蛋"]})
        feature.assert_called_once_with(task, HomeHatchTask, switch_key="自动孵化桩", run_method="run")
        task.claim.assert_called_once_with()
        feature.return_value.run.assert_called_once_with()
        self.assertEqual(order, ["harvest", "collect", "return"])

    def test_home_daily_hatch_settings_honor_account_overrides(self):
        for station_enabled in (False, True):
            with self.subTest(station_enabled=station_enabled):
                task = self._task()
                task.config.update({"自动孵化桩": not station_enabled, "孵蛋": False})
                provider = Mock(return_value={"自动孵化桩": str(station_enabled), "孵蛋": "开启"})
                task._account_override_provider = provider
                with patch("src.tasks.onetime.home_daily_task.DailyFeature") as feature:
                    task.run_home_daily()
                if station_enabled:
                    feature.assert_called_once_with(
                        task, HomeHatchTask, switch_key="自动孵化桩", run_method="run_with_egg_hatching"
                    )
                    feature.return_value.run.assert_called_once_with()
                else:
                    feature.assert_not_called()
                self.assertEqual(provider.call_args_list, [call("HomeDailyTask")] * (2 if station_enabled else 1))


class TestHomeHarvest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 FeatureSet.__init__ 漏标 str | None
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        cls.popup = _imread(SCREENSHOTS / "screenshot_20261127_225433.png")
        cls.harvest = _imread(SCREENSHOTS / "screenshot_20260920_180007.png")
        cls.home = _imread(SCREENSHOTS / "screenshot_20261127_220754.png")

    def claim_frames(self, *frames):
        executor = Mock(frame=frames[0], feature_set=self.templates, pause_start=None)
        executor.next_frame.return_value = frames[0]
        executor.method.height, executor.method.width = frames[0].shape[:2]
        executor.device_manager.supported_ratio = 16 / 9
        task = HomeDailyTask(executor, Mock())
        elapsed = 0.0

        def replay():
            nonlocal elapsed
            for frame in frames:
                elapsed += 0.6
                executor.frame = frame
                yield frame

        task.active_time = lambda: elapsed
        task.ui_ensure = Mock()
        task.loop = Mock(return_value=replay())
        task.click = Mock()
        task.sleep = Mock()
        task.claim()
        return task

    def test_levelup_closes_across_medal_colors(self):
        medal = self.popup[MEDAL]
        gray = cv2.cvtColor(medal, cv2.COLOR_BGR2GRAY)[:, :, None]
        # A metallic highlight can wash out the embossed detail on the badge.
        glare = np.clip(gray * 0.55 + 206, 0, 255)
        for name, recolored in (
            ("original", medal),
            ("silver", gray * (0.92, 0.94, 0.96)),
            ("gold", gray * (0.3, 0.7, 1.0)),
            ("silver glare", glare * (0.96, 0.97, 1.0)),
            ("gold glare", glare * (0.3, 0.74, 0.97)),
            ("blue", gray * (1, 0, 0)),
            ("reversed highlights", 255 - medal),
        ):
            with self.subTest(color=name):
                frame = self.popup.copy()
                frame[MEDAL] = recolored
                task = self.claim_frames(frame)
                task.click.assert_called_once()
                self.assertEqual(task.click.call_args.args[0].center(), task.safe_box.center())

    def test_ribbon_recognition_scales_with_the_window(self):
        frame = self.popup.copy()
        frame[MEDAL] = 240
        ribbon = np.s_[274:354, 528:1392]
        frame[ribbon] = 255 - frame[ribbon]
        for size in ((1920, 1080), (2560, 1440), (3840, 2160)):
            with self.subTest(size=size):
                task = self.claim_frames(cv2.resize(frame, size))
                task.click.assert_called_once_with(task.safe_box)

    def test_harvest_medal_without_a_close_button_does_not_dismiss(self):
        frame = self.harvest.copy()
        cross = self.templates.get_box_by_name(frame, FeatureList.home_claim_cross)
        frame[cross.y : cross.y + cross.height, cross.x : cross.x + cross.width] = 0
        self.claim_frames(frame).click.assert_not_called()

    def test_harvest_result_still_uses_its_close_button(self):
        task = self.claim_frames(self.harvest)
        task.click.assert_called_once()
        self.assertEqual(task.click.call_args.args[0].name, FeatureList.home_claim_cross)

    def test_levelup_already_open_over_harvest_at_start(self):
        frame = self.popup.copy()
        cross = self.templates.get_box_by_name(frame, FeatureList.home_claim_cross)
        region = np.s_[cross.y : cross.y + cross.height, cross.x : cross.x + cross.width]
        frame[region] = self.harvest[region]
        task = self.claim_frames(frame, self.harvest)
        task.ui_ensure.assert_not_called()
        dismiss, close = [call.args[0] for call in task.click.call_args_list]
        self.assertEqual(dismiss, task.safe_box)
        self.assertEqual(close.name, FeatureList.home_claim_cross)

    def test_levelup_after_a_harvest_transition(self):
        transition = np.zeros_like(self.home)
        task = self.claim_frames(self.home, transition, transition, transition, self.popup, self.harvest)
        claim, dismiss, close = [call.args[0] for call in task.click.call_args_list]
        self.assertEqual(claim.name, FeatureList.home_building_claim)
        self.assertEqual(dismiss, task.safe_box)
        self.assertEqual(close.name, FeatureList.home_claim_cross)

    def test_idle_home_finishes_without_waiting_for_a_levelup(self):
        idle_home = self.home.copy()
        for name in (FeatureList.home_building_claim, FeatureList.home_ranch_claim):
            box = self.templates.get_box_by_name(idle_home, name)
            idle_home[box.y : box.y + box.height, box.x : box.x + box.width] = 0
        # The last frame would trigger a claim if the idle home had not finished.
        task = self.claim_frames(idle_home, idle_home, idle_home, self.home)
        task.click.assert_not_called()

    def test_each_claim_spot_is_claimed_at_most_once_even_when_badges_persist(self):
        # Both badges remain visible in self.home after each harvest, and the trailing
        # harvest frame verifies claim() returned on idle instead of looping further.
        task = self.claim_frames(
            self.home,
            self.harvest,
            self.home,
            self.harvest,
            self.home,
            self.home,
            self.home,
            self.harvest,
        )
        clicked = [call.args[0].name for call in task.click.call_args_list]
        self.assertEqual(
            clicked,
            [
                FeatureList.home_building_claim,
                FeatureList.home_claim_cross,
                FeatureList.home_ranch_claim,
                FeatureList.home_claim_cross,
            ],
        )

    def test_pending_claim_waits_for_harvest_before_claiming_other_spot(self):
        # One delayed home frame after clicking building claim should not immediately
        # consume the ranch claim before the building harvest screen opens.
        task = self.claim_frames(
            self.home,
            self.home,
            self.harvest,
            self.home,
            self.harvest,
            self.home,
            self.home,
            self.home,
        )
        clicked = [call.args[0].name for call in task.click.call_args_list]
        self.assertEqual(
            clicked,
            [
                FeatureList.home_building_claim,
                FeatureList.home_claim_cross,
                FeatureList.home_ranch_claim,
                FeatureList.home_claim_cross,
            ],
        )

    def test_unresponsive_claim_spot_is_ignored_after_one_attempt(self):
        # If clicking building claim never leaves the home page, ignore it after settling
        # and still claim the ranch once before finishing cleanly.
        task = self.claim_frames(
            self.home,
            self.home,
            self.home,
            self.harvest,
            self.home,
            self.home,
            self.home,
            self.harvest,
        )
        clicked = [call.args[0].name for call in task.click.call_args_list]
        self.assertEqual(
            clicked,
            [
                FeatureList.home_building_claim,
                FeatureList.home_ranch_claim,
                FeatureList.home_claim_cross,
            ],
        )

    def test_single_claim_spot_ignores_persisting_badge_and_finishes(self):
        ranch_only = self.home.copy()
        building = self.templates.get_box_by_name(ranch_only, FeatureList.home_building_claim)
        ranch_only[building.y : building.y + building.height, building.x : building.x + building.width] = 0
        task = self.claim_frames(
            ranch_only,
            self.harvest,
            ranch_only,
            ranch_only,
            ranch_only,
            self.harvest,
        )
        clicked = [call.args[0].name for call in task.click.call_args_list]
        self.assertEqual(
            clicked,
            [
                FeatureList.home_ranch_claim,
                FeatureList.home_claim_cross,
            ],
        )
