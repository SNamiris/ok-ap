import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import TaskDisabledException, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.feature_list import FeatureList
from src.data.page import Page, page_home, page_home_farm_hut, page_home_seed_storage, page_main
from src.home.harvest import claim_home
from src.home.hatch import HatchClaimFailed
from src.home.terminal import TerminalStore
from src.tasks.onetime.daily_task import DailyTask
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask
from src.tasks.onetime.home_incubate_task import HomeIncubateTask
from src.tasks.onetime.seed_shop_task import SeedShopTask

SCREENSHOTS = Path(__file__).resolve().parents[1] / "ok_templates"
MEDAL = np.s_[160:281, 900:1021]


def _imread(path: Path) -> np.ndarray:
    frame = cv2.imread(str(path))
    assert frame is not None, f"无法读取测试样本: {path}"
    return frame


class TestHomeDailyFlow(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("src.tasks.home_production.progress.PRODUCTION_PROGRESS_DIR", root / "progress"))
        self.enterContext(patch("src.tasks.onetime.home_daily_task.terminal_store", TerminalStore(root / "home.json")))
        self.executor = Mock()
        self.app = Mock(tr=lambda message: message)
        self.home = HomeDailyTask(self.executor, self.app)
        hatch = HomeHatchTask(self.executor, self.app)
        self.incubate = HomeIncubateTask(self.executor, self.app)
        self.shop = SeedShopTask(self.executor, self.app)
        self.executor.onetime_tasks = [self.home, hatch, self.incubate, self.shop]
        self.home.config = dict(self.home.default_config)
        self.incubate.config = dict(self.incubate.default_config)
        self.shop.config = dict(self.shop.default_config)
        self.steps = Mock()
        self.enterContext(patch("src.tasks.onetime.home_daily_task.claim_home", self.steps.claim))
        hatch.run = self.steps.hatch
        self.incubate.run = self.steps.incubate
        self.home.ui_ensure = self.steps.ui_ensure
        self.steps.ui_ensure.return_value = True

    def test_default_only_harvests_and_hatches_even_with_seeds_selected(self):
        self.shop.config["红茄种子"] = True
        self.shop.run = self.steps.buy
        self.assertIs(self.home.config["自动买种子"], False)
        self.assertIs(self.home.config["自动孵蛋"], False)
        self.home.run()
        self.assertEqual(self.steps.mock_calls, [call.claim(self.home), call.hatch(), call.ui_ensure(page_main)])

    def test_local_flow_adds_seeds_before_hatch_without_buying(self):
        self.home.config["自动添加种子"] = True
        self.home._add_seeds = self.steps.add_seeds
        self.home.run()
        self.assertEqual(
            self.steps.mock_calls,
            [
                call.claim(self.home),
                call.add_seeds(),
                call.ui_ensure(page_home),
                call.hatch(),
                call.ui_ensure(page_main),
            ],
        )

    def test_disabled_station_overrides_both_incubation_options(self):
        self.home.config.update({"自动孵化桩": False, "孵蛋": True, "自动孵蛋": True})
        self.home.run()
        self.assertEqual(self.steps.mock_calls, [call.claim(self.home), call.ui_ensure(page_main)])

    def test_local_station_settings_and_account_overrides(self):
        self.assertTrue(self.home.default_config["自动孵化桩"])
        self.assertFalse(self.home.default_config["孵蛋"])
        self.assertIn("孵蛋", self.home.config_type["自动孵化桩"]["sub_configs"][True])
        hatch = next(t for t in self.executor.onetime_tasks if isinstance(t, HomeHatchTask))
        hatch.run_with_egg_hatching = self.steps.filtered
        self.home._account_override_provider = lambda key: {"自动孵化桩": "开启", "孵蛋": "开启"}
        self.home.run_home_daily(shared_visit=True)
        self.assertEqual(self.steps.mock_calls, [call.claim(self.home), call.filtered(shared_visit=True)])

    def test_seed_storage_timeout_never_clicks_add(self):
        self.home.config["自动添加种子"] = True
        self.home.loop = Mock(side_effect=WaitFailedException("storage"))
        self.home.click = Mock()
        with self.assertRaises(WaitFailedException):
            self.home.run()
        self.home.click.assert_not_called()

    def test_incubation_replaces_claim_only_visit_before_shop(self):
        self.shop.run = self.steps.buy
        self.home._add_seeds = self.steps.add_seeds
        self.home.config.update({"自动孵蛋": True, "自动买种子": True, "自动添加种子": True})
        self.home.run()
        self.assertEqual(
            self.steps.mock_calls,
            [call.claim(self.home), call.incubate(), call.ui_ensure(page_main), call.buy(), call.add_seeds()],
        )

    def test_missing_incubator_does_not_silently_fall_back_to_collection(self):
        self.home.config["自动孵蛋"] = True
        self.home.log_info = Mock()
        self.executor.onetime_tasks.remove(self.incubate)
        with self.assertRaisesRegex(RuntimeError, "自动孵蛋"):
            self.home.run()
        self.steps.hatch.assert_not_called()

    def test_daily_applies_both_incubation_options_per_account(self):
        daily = DailyTask(self.executor, self.app)
        daily.running = True
        daily.config = {"多账户独立配置": True}
        selections = []
        task = self.incubate
        task.run = lambda *, shared_visit=False: selections.append((task.current_user, task._include_special()))
        overrides = {
            ("first", "HomeDailyTask"): {"自动孵蛋": "true"},
            ("first", "HomeIncubateTask"): {"孵化带特殊标志的蛋": "true"},
            ("second", "HomeDailyTask"): {"自动孵蛋": True},
        }
        with patch("src.account.override_mixin.get_account_task_overrides") as lookup:
            lookup.side_effect = lambda account, name, **kwargs: overrides.get((account, name))
            for daily.current_user in ("first", "second", "third"):
                daily.home_daily.run()
        self.assertEqual(selections, [("first", True), ("second", False)])
        self.steps.hatch.assert_called_once_with()
        self.assertIsNone(task._account_override_provider)
        self.assertFalse(task._include_special())

    def test_buy_after_returning_to_main_skips_shop_when_selection_is_empty(self):
        self.home.config["自动买种子"] = True
        self.shop._open_shop = Mock()
        self.shop.log_info = Mock()
        self.steps.buy.side_effect = self.shop.run
        self.shop.run = self.steps.buy
        self.home.run()
        self.assertEqual(
            self.steps.mock_calls, [call.claim(self.home), call.hatch(), call.ui_ensure(page_main), call.buy()]
        )
        self.shop._open_shop.assert_not_called()

    def test_cancelled_navigation_does_not_start_purchase(self):
        self.home.config["自动买种子"] = True
        self.steps.ui_ensure.return_value = False
        self.shop.run = Mock()
        with self.assertRaises(TaskDisabledException):
            self.home.run()
        self.shop.run.assert_not_called()

    def test_missing_enabled_shop_fails_home_daily(self):
        self.home.config["自动买种子"] = True
        self.home.log_info = Mock()
        self.executor.onetime_tasks.remove(self.shop)
        with self.assertRaisesRegex(RuntimeError, "自动买种子"):
            self.home.run()

    def test_daily_forwards_account_switch_and_seed_selection_without_leaking(self):
        daily = DailyTask(self.executor, self.app)
        daily.running = True
        daily.config = {"多账户独立配置": True}
        self.shop.config["红茄种子"] = True
        purchases = []
        self.shop.run = lambda: purchases.append((self.shop.current_user, self.shop._requested()))
        overrides = {
            ("first", "HomeDailyTask"): {"自动买种子": "true"},
            ("first", "SeedShopTask"): {"红茄种子": "false", "派派种子": True},
            ("second", "HomeDailyTask"): {"自动买种子": True},
        }
        with patch("src.account.override_mixin.get_account_task_overrides") as lookup:
            lookup.side_effect = lambda account, name, **kwargs: overrides.get((account, name))
            for user in ("first", "second", "third"):
                daily.current_user = user
                daily.home_daily.run()
        self.assertEqual(purchases, [("first", ["派派种子"]), ("second", ["红茄种子"])])
        self.assertIsNone(self.shop._account_override_provider)
        self.assertEqual(self.shop._requested(), ["红茄种子"])

    def test_purchase_error_propagates_to_scheduler_without_internal_replay(self):
        self.home.config["自动买种子"] = True
        self.shop.run = Mock(side_effect=WaitFailedException("未确认到账"))
        with self.assertRaisesRegex(WaitFailedException, "未确认到账"):
            self.home.run()
        self.shop.run.assert_called_once_with()

    def _daily_with_followup(self):
        class Config(dict):
            """与框架配置一致，允许账号覆盖绑定 get。"""

        daily = DailyTask(self.executor, self.app)
        daily.config = Config({"家园每日": True, "每日收菜": True, "生成汇总文件": False})
        daily.ensure_main = self.steps.ensure_main
        daily.claim_daily.run = self.steps.followup
        daily.screenshot = self.steps.screenshot
        daily.log_info = Mock()
        self.home.config["自动买种子"] = True
        self.shop.run = self.steps.buy
        return daily

    def test_hatch_failure_records_screenshot_then_recovers_and_continues_daily(self):
        daily = self._daily_with_followup()
        self.steps.hatch.side_effect = HatchClaimFailed("孵化未确认")
        daily.run()
        self.assertEqual(
            self.steps.mock_calls,
            [
                call.ensure_main(time_out=90),
                call.claim(self.home),
                call.hatch(),
                call.screenshot("DailyTask_HatchClaimFailed"),
                call.ensure_main(time_out=30),
                call.ensure_main(time_out=90),
                call.followup(),
            ],
        )
        summary = daily.daily_runner.final_summary
        self.assertEqual(summary["status"], "部分失败")
        self.assertEqual(summary["failure_details"][""]["家园每日"], "孵化未确认")
        self.assertEqual(summary["per_round"][0]["success"], ["每日收菜"])

    def test_failed_return_to_main_stops_daily(self):
        daily = self._daily_with_followup()
        self.steps.hatch.side_effect = HatchClaimFailed()
        self.steps.ensure_main.side_effect = [None, WaitFailedException("归位失败")]
        with self.assertRaisesRegex(WaitFailedException, "归位失败"):
            daily.run()
        self.steps.followup.assert_not_called()
        self.steps.buy.assert_not_called()

    def test_cancellation_and_unrelated_errors_are_not_recovered_as_hatch_failures(self):
        daily = self._daily_with_followup()
        for error in (TaskDisabledException(), WaitFailedException("进入建筑超时")):
            with self.subTest(error=type(error)):
                self.steps.reset_mock()
                self.steps.hatch.side_effect = error
                with self.assertRaises(type(error)):
                    daily.run()
                self.steps.ensure_main.assert_called_once_with(time_out=90)
                self.steps.followup.assert_not_called()
        self.steps.hatch.side_effect = HatchClaimFailed()
        with self.assertRaises(HatchClaimFailed):
            self.home.run()


class TestHomeHarvest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 FeatureSet.__init__ 漏标 str | None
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
        task.ui_goto = Mock(return_value=True)
        task.loop = Mock(return_value=replay())
        task.click = Mock()
        task.send_key = Mock()
        task.sleep = Mock()
        claim_home(task)
        return task

    def test_add_seeds_retries_each_entry_until_the_next_page_appears(self):
        hut = _imread(SCREENSHOTS / "home_seed_manage.png")
        storage = _imread(SCREENSHOTS / "home_seed_storage.png")
        executor = Mock(feature_set=self.templates, pause_start=None)
        executor.method.height, executor.method.width = self.home.shape[:2]
        executor.device_manager.supported_ratio = 16 / 9
        executor.exit_event.is_set.return_value = False
        executor.frame = self.home
        frames = iter([self.home, self.home, hut, hut] + [storage] * 8)

        def next_frame():
            executor.frame = next(frames)
            return executor.frame

        executor.next_frame.side_effect = next_frame
        task = HomeDailyTask(executor, Mock())
        task.ui_ensure = Mock(return_value=True)
        task.click_box = Mock()
        actions = Mock()
        task.click = actions.click
        task.sleep = actions.sleep
        task.active_time = lambda: executor.next_frame.call_count * 0.6
        task._add_seeds()
        self.assertGreater(task.click.call_count, 1)
        self.assertTrue(all(c == call(0.884, 0.896, after_sleep=0.6) for c in task.click.call_args_list))
        self.assertEqual(
            [c.args[0].name for c in task.click_box.call_args_list],
            [FeatureList.home_farm_hut] * 2 + [FeatureList.home_seed_manage] * 2,
        )
        task.ui_ensure.assert_called_once_with(page_home)

    def test_seed_storage_keeps_retrying_while_space_and_backpack_seeds_are_visible(self):
        from src.image.seed_shop import storage_state

        storage = _imread(SCREENSHOTS / "home_seed_storage.png")
        partial = storage.copy()
        partial[661:688, 1310:1384] = 235
        empty = partial.copy()
        empty[1004:1030, 299:413] = 235
        empty[928:1008, 1656:1736] = 155
        for size in ((1920, 1080), (1280, 720), (2560, 1440)):
            self.assertEqual(storage_state(cv2.resize(storage, size)), (True, True, True))
            self.assertEqual(storage_state(cv2.resize(partial, size)), (True, False, True))
            self.assertEqual(storage_state(cv2.resize(empty, size)), (False, False, False))
        task = Mock()
        task.is_loading_screen.return_value = False
        task.loop.return_value = [partial] * 9 + [None, empty, empty, partial]
        task.active_time.side_effect = range(0, 30, 2)
        HomeDailyTask._add_seeds(task)
        self.assertEqual(task.click.call_count, 9)

    def test_seed_storage_returns_through_farm_hut(self):
        Page.init_connection(page_main)
        self.assertIs(page_home_seed_storage.parent, page_home_farm_hut)
        self.assertIs(page_home_farm_hut.parent, page_home)

    def test_local_4k_storage_survives_bob_and_reports_reserve(self):
        from src.image.seed_shop import storage_state

        storage = _imread(SCREENSHOTS / "home_seed_storage_4k.png")
        for width in (1280, 1920, 2560, 3840):
            with self.subTest(width=width):
                size = width, width * 9 // 16
                frame = cv2.resize(storage, size)
                executor = Mock(feature_set=self.templates, pause_start=None, frame=frame)
                executor.method.width, executor.method.height = size
                executor.device_manager.supported_ratio = 16 / 9
                task = HomeDailyTask(executor, Mock())
                self.assertIsNotNone(
                    task.find_one(
                        FeatureList.home_seed_storage,
                        frame=np.roll(frame, round(0.006 * size[1]), axis=0),
                        vertical_variance=0.012,
                    )
                )
                enabled, _, reserve = storage_state(frame)
                self.assertTrue(enabled)
                self.assertTrue(reserve)

    def test_claim_retries_escape_before_opening_home(self):
        grid = _imread(SCREENSHOTS / "home_buildings_idle.png")
        task = self.claim_frames(grid, grid, self.home)
        self.assertEqual(task.send_key.call_args_list, [call("esc", after_sleep=0.6)] * 2)
        task.ui_goto.assert_called_once_with(page_home, interval=1.5)
        self.claim_frames(self.home).send_key.assert_not_called()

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
        task.ui_goto.assert_not_called()
        dismiss, close = [call.args[0] for call in task.click.call_args_list]
        self.assertEqual(dismiss, task.safe_box)
        self.assertEqual(close.name, FeatureList.home_claim_cross)

    def test_levelup_after_a_harvest_transition(self):
        transition = np.zeros_like(self.home)
        # Brief glimpses of home during the transition and after dismissing the
        # level-up must not release the next claim before the harvest result.
        task = self.claim_frames(
            self.home, transition, transition, transition, self.home, self.popup, self.home, self.harvest
        )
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
        # Both badges remain visible for 2.4 s after each click. The first wait
        # must block the ranch click, and the second must block the idle exit.
        task = self.claim_frames(
            *([self.home] * 5),
            self.harvest,
            *([self.home] * 5),
            self.harvest,
            self.home,
            self.home,
            self.home,
        )
        clicked = [call.args[0].name for call in task.click.call_args_list]
        self.assertEqual(
            clicked,
            [
                *[FeatureList.home_building_claim] * 3,
                FeatureList.home_claim_cross,
                *[FeatureList.home_ranch_claim] * 3,
                FeatureList.home_claim_cross,
            ],
        )

    def test_unresponsive_claim_spot_is_retried_before_the_next(self):
        # Only a sustained lack of response should allow the next claim.
        task = self.claim_frames(
            *([self.home] * 11),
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
                *[FeatureList.home_building_claim] * 5,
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
