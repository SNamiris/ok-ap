import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import TaskDisabledException, WaitFailedException
from ok.feature.FeatureSet import FeatureSet

from src.account import store as accounts
from src.account.session import bind_session
from src.config import config
from src.data.feature_list import FeatureList
from src.data.page import Page, page_home, page_home_farm_hut, page_home_seed_storage, page_main
from src.home.harvest import claim_home
from src.home.hatch import HatchClaimFailed
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.queue_members import InvalidMember, ReviewRequired
from tests.test_daily_queue_adapter import DailyQueueFixture

SCREENSHOTS = Path(__file__).resolve().parents[1] / "ok_templates"
MEDAL = np.s_[160:281, 900:1021]


def _imread(path: Path) -> np.ndarray:
    frame = cv2.imread(str(path))
    assert frame is not None, f"无法读取测试样本: {path}"
    return frame


class TestHomeDailyFlow(DailyQueueFixture):
    def setUp(self):
        super().setUp()
        self.steps = Mock()
        self.garden.claim = self.steps.claim
        self.garden.add_seeds = self.steps.add_seeds
        self.garden.ui_ensure = self.steps.ui_ensure
        self.steps.ui_ensure.return_value = True
        self.collect.run = self.steps.hatch
        self.seed.run = self.steps.buy
        self.host.loop = Mock(return_value=range(16))

    def test_default_harvests_and_hatches_through_one_host_even_with_seeds_selected(self):
        self.seed.config["红茄种子"] = True
        self.assertIs(self.garden.config["自动买种子"], False)
        self.assertIs(self.garden.config["自动孵化"], True)
        self.assertEqual(self.collect.config["孵化模式"], "仅领取")
        with patch.object(self.host, "run_preset", wraps=self.host.run_preset) as start:
            self.garden.run()
        start.assert_called_once()
        self.assertIs(start.call_args.kwargs["owner"], self.garden)
        self.assertEqual(self.steps.mock_calls, [call.claim(), call.hatch()])
        self.report.assert_not_called()

    def test_adds_seeds_before_hatch_when_not_buying(self):
        self.garden.config["自动添加种子"] = True
        self.garden.run()
        self.assertEqual(self.steps.mock_calls, [call.claim(), call.add_seeds(), call.hatch()])

    def test_disabled_station_skips_incubation(self):
        self.garden.config["自动孵化"] = False
        self.collect.config["孵化模式"] = "领取并补蛋"
        self.garden.run()
        self.assertEqual(self.steps.mock_calls, [call.claim(), call.ui_ensure(page_main)])

    def test_standalone_uses_the_verified_session_for_home_overrides(self):
        (owner,) = self.prepare_accounts("first")
        self.garden.config["自动孵化"] = False
        accounts.set_account_task_overrides(owner, "HomeDailyTask", {"自动孵化": "开启"})
        bind_session(self.host, owner)
        self.garden.run()
        self.assertEqual(self.steps.mock_calls, [call.claim(), call.hatch()])
        self.assertFalse(self.garden.config["自动孵化"])
        self.login.assert_not_called()

    def test_seed_storage_timeout_never_clicks_add(self):
        self.garden.loop = Mock(side_effect=WaitFailedException("storage"))
        self.garden.click = Mock()
        with self.assertRaises(WaitFailedException):
            self.garden._add_seeds()
        self.garden.click.assert_not_called()

    def test_buying_moves_seeding_after_station_and_shop(self):
        self.garden.config.update({"自动买种子": True, "自动添加种子": True})
        self.collect.config.update({"孵化模式": "领取并补蛋", "选蛋策略": "按列表顺序"})
        self.garden.run()
        self.assertEqual(
            self.steps.mock_calls,
            [call.claim(), call.hatch(), call.buy(), call.add_seeds(), call.ui_ensure(page_main)],
        )

    def test_missing_incubator_stops_before_harvest(self):
        self.executor.onetime_tasks.remove(self.collect)
        with self.assertRaisesRegex(InvalidMember, "HomeHatchTask"):
            self.garden.run()
        self.steps.claim.assert_not_called()
        self.steps.hatch.assert_not_called()

    def test_empty_seed_selection_skips_the_shop(self):
        self.garden.config["自动买种子"] = True
        self.seed._open_shop = Mock()
        del self.seed.run
        self.garden.run()
        self.assertEqual(self.steps.mock_calls, [call.claim(), call.hatch()])
        self.seed._open_shop.assert_not_called()

    def test_cancelled_navigation_does_not_start_purchase(self):
        self.garden.config.update({"自动买种子": True, "自动孵化": False})
        self.steps.ui_ensure.return_value = False
        with self.assertRaises(TaskDisabledException):
            self.garden.run()
        self.steps.buy.assert_not_called()

    def test_missing_enabled_shop_stops_before_harvest(self):
        self.garden.config["自动买种子"] = True
        self.executor.onetime_tasks.remove(self.seed)
        with self.assertRaisesRegex(InvalidMember, "SeedShopTask"):
            self.garden.run()
        self.steps.claim.assert_not_called()

    def test_uncertain_purchase_cannot_bypass_member_review(self):
        self.garden.config["自动买种子"] = True

        def pending():
            self.assertIs(self.seed.queue_context.host, self.host)
            raise ReviewRequired("未确认到账")

        self.steps.buy.side_effect = pending
        with self.assertRaisesRegex(ReviewRequired, "未确认到账"):
            self.garden.run()
        self.steps.buy.assert_called_once_with()
        self.assertNotIn("queue_context", vars(self.seed))

    def test_another_owner_cannot_enter_the_home_flow(self):
        self.executor.current_task = self.child
        with self.assertRaises(InvalidMember):
            self.garden.run()
        self.steps.claim.assert_not_called()


class TestHomeDailyQueue(DailyQueueFixture):
    def test_daily_applies_both_incubation_options_per_account(self):
        first, second, _ = self.prepare_accounts("first", "second", "third")
        accounts.set_account_task_overrides(
            first, "HomeHatchTask", {"孵化模式": "领取并补蛋", "选蛋策略": "按列表顺序", "允许特殊标志蛋": "true"}
        )
        accounts.set_account_task_overrides(second, "HomeHatchTask", {"孵化模式": "领取并补蛋"})
        task = self.collect
        selections = []
        task.run = lambda **_: selections.append(
            (task.current_user, task.config["孵化模式"], task.config["选蛋策略"], task.config["允许特殊标志蛋"])
        )
        self.run_blocks()
        self.assertEqual(
            selections,
            [
                ("first", "领取并补蛋", "按列表顺序", True),
                ("second", "领取并补蛋", "按条件筛选", False),
                ("third", "仅领取", "按条件筛选", False),
            ],
        )
        self.assertEqual(task.current_account_id, "")
        self.assertFalse(task.config["允许特殊标志蛋"])

    def test_seed_selection_follows_each_block_without_leaking(self):
        first, second, _ = self.prepare_accounts("first", "second", "third")
        self.seed.config["红茄种子"] = True
        purchases = []
        self.seed.run = lambda: purchases.append((self.seed.current_user, self.seed._requested()))
        accounts.set_account_task_overrides(first, "HomeDailyTask", {"自动买种子": "true"})
        accounts.set_account_task_overrides(first, "SeedShopTask", {"红茄种子": "false", "派派种子": True})
        accounts.set_account_task_overrides(second, "HomeDailyTask", {"自动买种子": True})
        self.run_blocks()
        self.assertEqual(purchases, [("first", ["派派种子"]), ("second", ["红茄种子"])])
        self.assertEqual(self.seed.current_account_id, "")
        self.assertEqual(self.seed._requested(), ["红茄种子"])

    def _daily_with_followup(self):
        self.daily.config.update({"家园每日": True, "每日收菜": True})
        self.garden.config["自动买种子"] = True
        self.host.loop = Mock(return_value=range(16))
        self.steps = Mock()
        self.garden.claim = self.steps.claim
        self.garden.ensure_main = self.steps.ensure_main
        self.collect.run = self.steps.hatch
        self.collect.screenshot = self.steps.screenshot
        self.collect.ensure_main = self.steps.recover
        self.seed.run = self.steps.buy
        self.claims.claim_mail = self.steps.followup

    def test_hatch_failure_records_screenshot_then_recovers_and_continues_daily(self):
        self._daily_with_followup()
        self.steps.hatch.side_effect = HatchClaimFailed("孵化未确认")
        self.daily.run()
        self.assertEqual(
            self.steps.mock_calls,
            [
                call.ensure_main(time_out=90),
                call.claim(),
                call.hatch(),
                call.screenshot("DailyTask_FailTask_hatch"),
                call.recover(time_out=30),
                call.buy(),
                call.followup(),
            ],
        )
        self.report.assert_called_once()
        summary = self.report.call_args.args[2]
        self.assertEqual(summary["status"], "部分失败")
        self.assertEqual(summary["failure_details"]["家园每日"], "孵化未确认")
        self.assertEqual(summary["success"], ["每日收菜"])

    def test_failed_return_to_main_stops_daily(self):
        self._daily_with_followup()
        self.steps.hatch.side_effect = HatchClaimFailed()
        self.steps.recover.side_effect = WaitFailedException("归位失败")
        with self.assertRaisesRegex(ReviewRequired, "归位失败"):
            self.daily.run()
        self.steps.followup.assert_not_called()
        self.steps.buy.assert_not_called()
        self.steps.hatch.assert_called_once()

    def test_cancellation_and_unrelated_errors_are_not_recovered_as_hatch_failures(self):
        self._daily_with_followup()
        self.steps.hatch.side_effect = TaskDisabledException()
        with self.assertRaises(TaskDisabledException):
            self.daily.run()
        self.steps.ensure_main.assert_called_once_with(time_out=90)
        self.steps.recover.assert_not_called()
        self.steps.followup.assert_not_called()
        self.steps.buy.assert_not_called()

        self.steps.reset_mock()
        self.steps.hatch.side_effect = WaitFailedException("进入建筑超时")
        self.host._recover_bond_level_up = Mock()
        self.load(每日收菜=True)
        self.dispatch("harvest")
        run = self.dispatch("hatch")
        self.assertEqual(run.phase, "retry")
        self.steps.recover.assert_not_called()
        self.steps.followup.assert_not_called()
        self.assertFalse(self.host.environment.review)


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
