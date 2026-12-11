import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.feature_list import FeatureList
from src.data.page import page_home
from src.tasks.onetime.home_daily_task import HomeDailyTask, _seed_counts_changed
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
        task.add_seeds = Mock()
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
        self.assertFalse(task.default_config["自动添加种子"])
        task.add_seeds.assert_not_called()
        self.assertTrue(task.default_config["自动孵化桩"])
        self.assertFalse(task.default_config["孵蛋"])
        self.assertEqual(task.config_type["自动孵化桩"]["sub_configs"], {True: ["孵蛋"]})
        feature.assert_called_once_with(task, HomeHatchTask, switch_key="自动孵化桩", run_method="run")
        task.claim.assert_called_once_with()
        feature.return_value.run.assert_called_once_with()
        self.assertEqual(order, ["harvest", "collect", "return"])

    def test_seeds_between_harvest_and_hatching(self):
        task = self._task()
        task.config.update({"自动添加种子": True, "孵蛋": True})
        order = Mock()
        order.attach_mock(task.claim, "claim")
        order.attach_mock(task.add_seeds, "seeds")
        with patch("src.tasks.onetime.home_daily_task.DailyFeature") as feature:
            order.attach_mock(feature.return_value.run, "hatch")
            task.run()
        self.assertEqual(order.mock_calls, [call.claim(), call.seeds(), call.hatch()])
        feature.assert_called_once_with(
            task, HomeHatchTask, switch_key="自动孵化桩", run_method="run_with_egg_hatching"
        )

    def test_seed_override_independent_of_hatching(self):
        for enabled in (False, True):
            with self.subTest(enabled=enabled):
                task = self._task()
                task.config.update({"自动添加种子": not enabled, "自动孵化桩": False})
                task._account_override_provider = Mock(return_value={"自动添加种子": str(enabled)})
                with patch("src.tasks.onetime.home_daily_task.DailyFeature") as feature:
                    task.run_home_daily()
                self.assertEqual(task.add_seeds.call_count, int(enabled))
                feature.assert_not_called()
                task._account_override_provider.assert_called_with("HomeDailyTask")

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
                self.assertEqual(provider.call_args_list, [call("HomeDailyTask")] * (3 if station_enabled else 2))


class TestHomeSeeds(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 FeatureSet.__init__ 漏标 str | None
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        cls.hub = _imread(SCREENSHOTS / "screenshot_20261127_220754.png")
        cls.hut = _imread(SCREENSHOTS / "home_farm_hut.png")
        cls.storage = _imread(SCREENSHOTS / "home_seed_storage.png")

    def _task(self, frame):
        executor = Mock(frame=frame, feature_set=self.templates, pause_start=None)
        executor.method.height, executor.method.width = frame.shape[:2]
        executor.device_manager.supported_ratio = 16 / 9
        task = HomeDailyTask(executor, Mock())
        task.sleep = Mock()
        task.next_frame = lambda: executor.frame
        task.active_time = Mock(side_effect=(i / 10 for i in range(300)))
        return task

    def test_detects_seed_controls_at_different_resolutions(self):
        for width in (1280, 1920, 2560, 3840):
            with self.subTest(width=width):
                size = width, width * 9 // 16
                hub, hut, storage = (cv2.resize(image, size) for image in (self.hub, self.hut, self.storage))
                task = self._task(hub)
                self.assertIsNotNone(task.find_one(FeatureList.home_farm_hut, frame=hub, threshold=0.85))
                self.assertIsNotNone(task.find_one(FeatureList.home_seed_manage, frame=hut, threshold=0.85))
                self.assertIsNone(task._seed_add_button(hut))
                button = task._seed_add_button(storage)
                self.assertIsNotNone(button)
                np.testing.assert_allclose(button.center(), (3394 * width / 3840, 1936 * width / 3840), atol=2)
                # 点击后黑猫向下浮动，仍需识别仓库以便返回。
                self.assertTrue(task._seed_storage_visible(np.roll(storage, round(0.006 * size[1]), axis=0)))

    def test_seed_counts_ignore_brightness_but_detect_real_transfer(self):
        before = self.storage[2000:2064, 568:3250]
        # 4K 实机存入最后一格的 5 颗金麦种子后，背包首格变成玉米。
        updated = _imread(Path(__file__).parent / "fixtures/home/seed_bag_after_add.png")
        self.assertTrue(_seed_counts_changed(before, updated))
        self.assertFalse(_seed_counts_changed(before, cv2.convertScaleAbs(before, beta=6)))

    def test_one_press_then_return_even_if_storage_stays_full(self):
        hub = cv2.resize(self.hub, (3840, 2160))
        task = self._task(hub)
        task.ui_ensure = Mock()
        task.wait_until = Mock(side_effect=lambda detect, **kw: detect())
        pages = iter([self.hut, self.storage, self.hut, hub])

        def navigate(*args, **kwargs):
            task.executor.frame = next(pages)
            return True

        task.click_box = Mock(side_effect=navigate)
        task.click = Mock(return_value=True)
        task.send_key = Mock(side_effect=navigate)
        task.add_seeds()
        task.ui_ensure.assert_called_once_with(page_home)
        self.assertEqual(
            [c.args[0].name for c in task.click_box.call_args_list],
            [FeatureList.home_farm_hut, FeatureList.home_seed_manage],
        )
        task.click.assert_called_once()
        self.assertEqual(task.click.call_args.args[0].center(), (3394, 1936))
        self.assertEqual([c.args[0] for c in task.send_key.call_args_list], ["esc", "esc"])
        self.assertTrue(task._ui_page_appear_in_frame(page_home, task.next_frame()))

    def test_missing_storage_disabled_button_or_transition_prevents_click(self):
        missing = self.storage.copy()
        missing[1234:1465, 2988:3148] = 0
        disabled = self.storage.copy()
        button = disabled[1856:2016, 3314:3474]
        button[:] = cv2.cvtColor(button, cv2.COLOR_BGR2GRAY)[:, :, None]
        for state, frame in (("missing", missing), ("disabled", disabled), ("transition", self.storage)):
            with self.subTest(state=state):
                task = self._task(frame)
                task.click = Mock()
                if state == "transition":
                    task.wait_ui_stable = Mock(return_value=False)
                task._add_from_seed_bag()
                task.click.assert_not_called()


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
