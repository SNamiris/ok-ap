import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import Box
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.feature_list import FeatureList
from src.tasks.onetime import home_seed_shop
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
        task._buy_home_seeds = Mock()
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
        task._buy_home_seeds.assert_not_called()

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

    def test_home_daily_runs_optional_seed_step_and_propagates_result(self):
        for bought in (True, False):
            with self.subTest(bought=bought):
                task = self._task()
                task.config.update({"自动孵化桩": False, task._SEED_SHOP_CONFIG: True})
                order = []
                task.ui_ensure.side_effect = lambda _: order.append("return")

                def buy():
                    order.append("buy")
                    return bought

                task._buy_home_seeds.side_effect = buy
                self.assertIs(task.run_home_daily(), bought)
                task._buy_home_seeds.assert_called_once_with()
                self.assertEqual(order, ["return", "buy", "return"])


class TestHomeSeedShop(unittest.TestCase):
    def test_approach_moves_only_on_confirmed_home_hud_and_waits_for_prompt(self):
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        task = Mock(
            _HOME_HUD_HINT=HomeDailyTask._HOME_HUD_HINT,
            _SEED_SHOP_SIGN=HomeDailyTask._SEED_SHOP_SIGN,
            _SEED_SHOP_INTERACT=HomeDailyTask._SEED_SHOP_INTERACT,
        )
        task.loop.return_value = [None] + [frame] * 6
        task._map_hud.return_value = True
        task._map_text.side_effect = [[], [Mock()], [Mock()]]
        far_sign = Mock()
        far_sign.center.return_value = (1330, 412)
        near_sign = Mock()
        near_sign.center.return_value = (1516, 470)
        task._seed_shop_labels.side_effect = [[], [], [far_sign], [], [near_sign], [Mock()], [Mock()], [Mock()]]
        task.active_time.side_effect = [0.0, 0.1, 0.21]

        self.assertTrue(HomeDailyTask._approach_seed_shop(task))
        self.assertEqual(
            task.send_key.call_args_list,
            [call("w", down_time=0.35, after_sleep=0.12), call("d", down_time=0.24, after_sleep=0.12)],
        )

    def test_open_seed_shop_waits_for_products_after_title(self):
        task = Mock()
        task._approach_seed_shop.return_value = True
        task.loop.return_value = [None, object(), object()]
        task._seed_shop_labels.side_effect = [[Mock()], [], [Mock()], [Mock(), Mock()]]

        self.assertTrue(HomeDailyTask._interact_seed_shop(task))
        task.send_key.assert_called_once_with("f", down_time=0.08)

    def test_open_seed_shop_resets_home_spawn_once(self):
        task = Mock()
        task._interact_seed_shop.return_value = True

        self.assertTrue(HomeDailyTask._open_seed_shop(task))
        self.assertEqual(task.mock_calls, [call._enter_home_scene(reset_spawn=True), call._interact_seed_shop()])

    def test_close_seed_shop_waits_for_game_hud_and_only_escapes_recognized_shop(self):
        task = Mock()
        task.loop.return_value = [None, object(), object(), object()]
        task._map_hud.side_effect = [False, False, True]
        task._seed_shop_labels.side_effect = [[], [Mock()]]

        self.assertTrue(HomeDailyTask._close_seed_shop(task))
        task.send_key.assert_called_once_with("esc", down_time=0.08, after_sleep=0.45)

    def test_reopen_seed_shop_only_interacts_after_successful_close(self):
        task = Mock()
        task._close_seed_shop.side_effect = [False, True]
        task._interact_seed_shop.return_value = True

        self.assertFalse(HomeDailyTask._reopen_seed_shop(task))
        self.assertTrue(HomeDailyTask._reopen_seed_shop(task))
        self.assertEqual(
            task.mock_calls, [call._close_seed_shop(), call._close_seed_shop(), call._interact_seed_shop()]
        )

    def test_sold_out_evidence_is_saved_without_an_image_notification(self):
        frame = np.zeros((16, 16, 3), dtype=np.uint8)
        second = np.ones_like(frame)
        task = Mock()
        task.tr.side_effect = str
        task._open_seed_shop.return_value = True
        with patch("src.tasks.onetime.home_daily_task.purchase_seed_cart", return_value=[frame, second]) as purchase:
            self.assertTrue(HomeDailyTask._buy_home_seeds(task))

        purchase.assert_called_once_with(task, reopen_shop=task._reopen_seed_shop)
        self.assertEqual(
            [item.args[0] for item in task.screenshot.call_args_list],
            ["home_seed_sold_out_1", "home_seed_sold_out_2"],
        )
        self.assertIs(task.screenshot.call_args_list[0].kwargs["frame"], frame)
        self.assertIs(task.screenshot.call_args_list[1].kwargs["frame"], second)
        task.log_info.assert_called_once_with("种子已全部售罄")
        task._close_seed_shop.assert_called_once_with()

    def test_seed_purchase_without_evidence_does_not_report_success(self):
        task = Mock()
        task._open_seed_shop.return_value = True
        with patch("src.tasks.onetime.home_daily_task.purchase_seed_cart", return_value=[]) as purchase:
            self.assertFalse(HomeDailyTask._buy_home_seeds(task))

        purchase.assert_called_once_with(task, reopen_shop=task._reopen_seed_shop)
        task.screenshot.assert_not_called()
        task.log_info.assert_not_called()
        task._close_seed_shop.assert_called_once_with()

    def test_unknown_stock_cannot_count_as_staged(self):
        task = Mock()
        frame = object()
        card = home_seed_shop._Card(0, 280, "金麦种子", None, False)
        with (
            patch.object(home_seed_shop, "_selected_quantity", return_value=1),
            patch.object(home_seed_shop, "_shop_frame", return_value=True),
            patch.object(home_seed_shop, "_batch_status", return_value=True),
            patch.object(home_seed_shop, "_wait_frame", return_value=frame),
            patch.object(home_seed_shop, "_ocr", return_value=[]),
        ):
            self.assertIsNone(home_seed_shop._stage_card(task, frame, card))
        task.click.assert_called_once()

    def test_maximum_below_the_daily_limit_cannot_count_as_staged(self):
        task = Mock()
        frame = object()
        card = home_seed_shop._Card(0, 280, "金麦种子", 25, False)
        with (
            patch.object(home_seed_shop, "_selected_quantity", return_value=12),
            patch.object(home_seed_shop, "_shop_frame", return_value=True),
            patch.object(home_seed_shop, "_batch_status", return_value=True),
            patch.object(home_seed_shop, "_detail_matches", return_value=True),
            patch.object(home_seed_shop, "_ocr", return_value=[SimpleNamespace(name="12")]),
        ):
            task.loop.side_effect = [[frame], [frame]]
            self.assertIsNone(home_seed_shop._stage_card(task, frame, card))

    def test_quantity_bar_can_still_be_recognized_when_the_pointer_obscures_max(self):
        task = Mock()
        for quantity in (1, None):
            with (
                self.subTest(quantity=quantity),
                patch.object(home_seed_shop, "_ocr", side_effect=[[], [SimpleNamespace(name="MIN")]]),
                patch.object(home_seed_shop, "_detail_quantity", return_value=quantity),
            ):
                self.assertIs(home_seed_shop._maximum_control(task, object()), quantity is not None)

    def test_grid_position_ignores_animation_between_cards_but_detects_movement_and_new_items(self):
        task = Mock()
        task.box_of_screen.side_effect = lambda x, y, right, bottom: Box(
            round(x * 1920), round(y * 1080), round((right - x) * 1920), round((bottom - y) * 1080)
        )
        card = home_seed_shop._Card(0, 280, "金麦种子", 25, False)
        reseen = home_seed_shop._Card(0, 282, "", 25, False)
        shifted = home_seed_shop._Card(0, 300, "金麦种子", 25, False)
        previous = np.zeros((1080, 1920, 3), dtype=np.uint8)
        animated = np.full_like(previous, 220)
        interior = np.s_[309:465, 129:227]
        picture = np.random.default_rng(42).integers(0, 256, size=(156, 98, 3), dtype=np.uint8)
        previous[interior] = animated[interior] = picture

        self.assertTrue(home_seed_shop._same_grid_view(task, (previous, [card]), (animated, [reseen])))
        self.assertFalse(home_seed_shop._same_grid_view(task, (previous, [card]), (animated, [shifted])))
        animated[interior] = 255 - picture
        self.assertFalse(home_seed_shop._same_grid_view(task, (previous, [card]), (animated, [reseen])))

    def test_cart_scrolls_three_notches_after_each_page_and_restarts_bottom_count_on_movement(self):
        task = Mock()
        top = np.zeros((1, 1, 3), dtype=np.uint8)
        bottom = np.ones_like(top)
        first = home_seed_shop._Card(0, 280, "金麦种子", 25, False)
        last = home_seed_shop._Card(0, 500, "星语果树种子", None, True)
        actions = []
        task.scroll.side_effect = lambda x, y, count, **_: actions.append((x, y, count))
        grid = Mock()
        grid.center.return_value = (443, 610)

        def stage_card(task, frame, card):
            actions.append(card.product)
            return frame

        with (
            patch.object(home_seed_shop, "_box", return_value=grid),
            patch.object(home_seed_shop, "_batch_status", return_value=True),
            patch.object(home_seed_shop, "_wait_frame", side_effect=[top, top, bottom]),
            patch.object(home_seed_shop, "_cards", side_effect=lambda task, frame: [first] if frame is top else [last]),
            patch.object(home_seed_shop, "_stage_card", side_effect=stage_card),
            patch.object(home_seed_shop, "_grid_view", side_effect=[(top, [first])] + [(bottom, [last])] * 3),
            patch.object(home_seed_shop, "_same_grid_view", side_effect=[True, False, True, True]),
        ):
            evidence = home_seed_shop.stage_seed_cart(task)

        self.assertEqual(len(evidence), 2)
        wheel = (443, 610, -3)
        self.assertEqual(actions, ["金麦种子", wheel, wheel, "星语果树种子", wheel, wheel])

    def test_buy_all_submits_once_and_waits_for_the_reward_before_confirming(self):
        shop, reward = object(), object()
        for received in (False, True):
            with self.subTest(received=received):
                task = Mock()
                task.loop.return_value = [shop, reward, reward, shop] if received else [shop, shop]
                task._ui_page_appear_in_frame.side_effect = lambda page, frame: frame is reward
                button = object()
                with (
                    patch.object(home_seed_shop, "_ocr", return_value=[button]),
                    patch.object(home_seed_shop, "_batch_status", return_value=True),
                    patch.object(home_seed_shop, "_shop_frame", return_value=True),
                ):
                    self.assertIs(home_seed_shop._submit_seed_page(task, shop), received)
                expected_clicks = [call(button), call(task.safe_box)] if received else [call(button)]
                self.assertEqual(task.click.call_args_list, expected_clicks)

    def test_purchase_reopens_after_each_reorder_and_only_retains_the_final_sold_out_scan(self):
        task = Mock()
        reopen_shop = Mock(return_value=True)
        frames = [np.full((1, 1), value, dtype=np.uint8) for value in range(5)]
        old_evidence, first_stock, newly_visible, final_top, final_bottom = frames
        cards = [
            [home_seed_shop._Card(0, 280, "金麦种子", None, True)],
            [home_seed_shop._Card(0, 280, "金麦种子", 25, False)],
            [home_seed_shop._Card(0, 280, "星语果树种子", 1, False)],
            [home_seed_shop._Card(0, 280, "金麦种子", None, True)],
            [home_seed_shop._Card(0, 500, "星语果树种子", None, True)],
        ]

        with (
            patch.object(home_seed_shop, "_box"),
            patch.object(home_seed_shop, "_open_batch_view", side_effect=[old_evidence, newly_visible, final_top]),
            patch.object(home_seed_shop, "_cards", side_effect=lambda task, frame: cards[int(frame.item())]),
            patch.object(home_seed_shop, "_stage_seed_page", side_effect=lambda task, frame, cards: frame),
            patch.object(home_seed_shop, "_submit_seed_page", return_value=True) as submit,
            patch.object(
                home_seed_shop,
                "_scroll_seed_view",
                side_effect=[
                    ((first_stock, cards[1]), True),
                    ((final_bottom, cards[4]), True),
                    ((final_bottom, cards[4]), False),
                ],
            ),
        ):
            evidence = home_seed_shop.purchase_seed_cart(task, reopen_shop=reopen_shop)

        self.assertEqual([frame.item() for frame in evidence], [final_top.item(), final_bottom.item()])
        self.assertEqual(reopen_shop.call_count, 2)
        self.assertEqual(submit.call_count, 2)
        self.assertIs(submit.call_args_list[0].args[1], first_stock)
        self.assertIs(submit.call_args_list[1].args[1], newly_visible)

    def test_purchase_stops_if_the_refreshed_stock_is_unchanged(self):
        task = Mock()
        frame = np.zeros((1, 1), dtype=np.uint8)
        unsold = home_seed_shop._Card(0, 280, "金麦种子", 25, False)
        reopen_shop = Mock(return_value=True)
        with (
            patch.object(home_seed_shop, "_box"),
            patch.object(home_seed_shop, "_open_batch_view", return_value=frame),
            patch.object(home_seed_shop, "_cards", return_value=[unsold]),
            patch.object(home_seed_shop, "_stage_seed_page", return_value=frame),
            patch.object(home_seed_shop, "_submit_seed_page", return_value=True) as submit,
            patch.object(home_seed_shop, "_same_grid_view", return_value=True),
        ):
            self.assertEqual(home_seed_shop.purchase_seed_cart(task, reopen_shop=reopen_shop), [])

        submit.assert_called_once_with(task, frame)
        reopen_shop.assert_called_once_with()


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
