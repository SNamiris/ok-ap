import unittest
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import TaskDisabledException, WaitFailedException
from ok.feature.Box import Box
from ok.feature.FeatureSet import FeatureSet

from src.config import config
from src.data.home_buildings import HomeBuilding
from src.data.home_recipes import HOME_RECIPES, RECIPES_BY_BUILDING
from src.data.lang import get_lang_accessor
from src.data.page import PageNotFoundError
from src.home.buildings import BuildingNavigator
from src.home.production import (
    QUALITY_SWITCH,
    QUEUE_CAPACITY,
    BatchUnconfirmed,
    ProductionPanel,
    RecipeNotFoundError,
)
from src.home.reading import HomeReadError
from src.image.home_recipes import recipe_tab_pos
from src.tasks.onetime.home_order_task import HomeOrderTask
from tests.test_home_fixtures import fixture_frame, screen_executor

ORNAMENT = "spirit_horn_ornament"


class ProductionPanelTests(unittest.TestCase):
    def setUp(self):
        executor = Mock(config=config, locale="zh_CN", pause_start=None, text_fix={}, ocr_po_translation=None)
        executor.method.width, executor.method.height = 1920, 1080
        executor.device_manager.supported_ratio = 16 / 9
        self.task = HomeOrderTask(executor, Mock(tr=str))
        self.task.config = {}
        self.task.lang = get_lang_accessor("zh_CN")
        self.task.tr = lambda message: message
        self.info_updates = Mock()
        self.task.info_set = self.info_updates
        self.worker = self.building(HomeBuilding.WORKSHOP)

    def building(self, kind):
        return ProductionPanel(BuildingNavigator(self.task), kind)

    def test_quality_switch_refreshes_without_changing_quantity(self):
        panel = self.building(HomeBuilding.COOKING_POT)
        self.task.click = Mock()
        self.task.sleep = Mock()
        panel.on_recipe = Mock(return_value=True)
        panel._quantity = Mock(side_effect=AssertionError("Refreshing quality should leave the quantity alone"))
        high = [("优先高品质食材", 0.685, 0.510)]
        low = [("低品質食材を優先", 0.686, 0.510)]
        for target, frames, clicks in (
            ("high", [[low], [low, high]], [call(0.686, 0.510, after_sleep=0.30)]),
            (
                "high",
                [[high], [high, low], [low, high]],
                [call(0.685, 0.510, after_sleep=0.30), call(0.686, 0.510, after_sleep=0.30)],
            ),
            ("low", [[high], [high, low]], [call(0.685, 0.510, after_sleep=0.30)]),
            ("low", [[low]], []),
        ):
            with self.subTest(target=target, initial=frames[0]):
                self.task.click.reset_mock()
                self.task.loop = Mock(return_value=[frames[0][0], *[view[-1] for view in frames[1:]]])
                panel._words = Mock(side_effect=lambda frame, region: frame if region == QUALITY_SWITCH else [])
                panel.refresh_quality(HOME_RECIPES["golden_wheat_bread"], target)
                self.assertEqual(self.task.click.call_args_list, clicks)

    def test_recipe_location_uses_the_icon_and_verifies_each_candidate(self):
        panel = self.building(HomeBuilding.COOKING_SHOP)
        frame = object()
        weaker = Box(560, 350, 52, 40, confidence=0.82)
        stronger = Box(688, 350, 52, 40, confidence=0.96)
        panel._words = Mock(side_effect=AssertionError("Recipe locations must not use OCR"))
        self.task.click_box = Mock()
        panel.on_building = Mock(return_value=True)
        panel.on_recipe = Mock(side_effect=[False, False, False, True])
        self.task.loop = Mock(side_effect=[[frame, frame], [frame, frame]])
        with patch("src.home.production.find_recipe_cards", return_value=[stronger, weaker]) as find:
            self.assertIs(panel._select_visible_recipe(frame, HOME_RECIPES["small_popo_cake"]), frame)
        find.assert_called_with(frame, HOME_RECIPES["small_popo_cake"], HomeBuilding.COOKING_SHOP)
        self.assertEqual(
            self.task.click_box.call_args_list,
            [call(stronger, after_sleep=0.45)] * 2 + [call(weaker, after_sleep=0.45)],
        )

    def test_cooking_searches_the_open_page_before_looking_for_the_all_tab(self):
        panel = self.building(HomeBuilding.COOKING_SHOP)
        recipe = HOME_RECIPES["wheat_and_thigh_layers"]
        recent = cv2.imread("ok_templates/home_recipes_cooking_shop_default_0.png")
        all_recipes = cv2.imread("ok_templates/home_recipes_cooking_shop_all_recipes_0.png")
        assert recent is not None and all_recipes is not None
        dark, selected = np.zeros_like(recent), object()
        all_click_5 = call(*recipe_tab_pos(5, 1), after_sleep=0.45)

        panel.on_recipe = Mock(return_value=False)
        panel.on_building = Mock(return_value=True)
        panel._words = Mock(side_effect=AssertionError("Tab locations must not use OCR"))
        self.task.find_one = Mock(side_effect=AssertionError("Tab locations must not use templates"))
        self.task.click = Mock()
        self.task.click_box = Mock()
        panel._search_recipe_panel = Mock(return_value=selected)
        self.assertIs(panel.open_recipe(recent, recipe), selected)
        self.task.click.assert_not_called()
        panel._search_recipe_panel.assert_called_once_with(recent, recipe, selection_checked=True)

        # Retry swallowed tab click and ignore blank/unknown frames until 5-tab all_recipes is active.
        panel._search_recipe_panel.reset_mock()
        panel._search_recipe_panel.side_effect = [None, selected]
        self.task.loop = Mock(return_value=[None, dark, recent, recent, all_recipes])
        self.assertIs(panel.open_recipe(recent, recipe), selected)
        self.assertEqual(self.task.click.call_args_list, [all_click_5, all_click_5])
        self.assertEqual(
            panel._search_recipe_panel.call_args_list,
            [call(recent, recipe, selection_checked=True), call(all_recipes, recipe)],
        )

        # Unreadable tab frames time out without clicking.
        self.task.click.reset_mock()
        self.task.loop = Mock(return_value=[None, dark])
        panel._search_recipe_panel.side_effect = [None]
        with self.assertRaisesRegex(RecipeNotFoundError, "all_recipes"):
            panel.open_recipe(recent, recipe)
        self.task.click.assert_not_called()

        # 4-tab cooking pot without recent tab: already on all_recipes skips redundant switch,
        # while another active tab clicks slot 0 (625/1920, 181/1080).
        pot_panel = self.building(HomeBuilding.COOKING_POT)
        pot_all = cv2.imread("ok_templates/home_recipes_cooking_pot_all_recipes_3.png")
        assert pot_all is not None
        pot_recovery = pot_all.copy()
        pot_recovery[160:202, 601:649], pot_recovery[160:202, 746:794] = (
            pot_all[160:202, 746:794].copy(),
            pot_all[160:202, 601:649].copy(),
        )
        pot_panel.on_recipe = Mock(return_value=False)
        pot_panel.on_building = Mock(return_value=True)
        pot_panel._search_recipe_panel = Mock(return_value=None)
        self.task.click.reset_mock()
        with self.assertRaisesRegex(RecipeNotFoundError, "Recipe details"):
            pot_panel.open_recipe(pot_all, recipe)
        pot_panel._search_recipe_panel.assert_called_once_with(pot_all, recipe, selection_checked=True)
        self.task.click.assert_not_called()

        pot_panel._search_recipe_panel.reset_mock()
        pot_panel._search_recipe_panel.side_effect = [None, selected]
        self.task.loop = Mock(return_value=[pot_recovery, pot_all])
        self.assertIs(pot_panel.open_recipe(pot_recovery, recipe), selected)
        self.assertEqual(self.task.click.call_args_list, [call(*recipe_tab_pos(4, 0), after_sleep=0.45)])
        self.assertEqual(
            pot_panel._search_recipe_panel.call_args_list,
            [call(pot_recovery, recipe, selection_checked=True), call(pot_all, recipe)],
        )

    def test_recipe_search_scrolls_by_visible_rows_and_checks_the_bottom_page(self):
        first = np.full((64, 96, 3), 40, dtype=np.uint8)
        middle = first.copy()
        middle[13:28, 28:52] = 170
        last = first.copy()
        last[30:52, 26:43] = 200
        initial = object()
        for building, recipe_key, tabbed, page_scroll in (
            (HomeBuilding.COOKING_SHOP, "small_popo_cake", True, -18),
            (HomeBuilding.MILL, "salt", False, -16),
            (HomeBuilding.RESONANCE, "unopened_special_memory", True, -16),
            (HomeBuilding.SMELTERY, "charcoal", False, -21),
        ):
            with self.subTest(building=building):
                panel = self.building(building)
                panel.on_recipe = Mock(return_value=False)
                panel._select_visible_recipe = Mock(return_value=None)
                panel.on_building = Mock(return_value=True)
                self.task.loop = Mock(side_effect=[[last, middle] + [first] * 4, [first] + [last] * 4])
                self.task.scroll_relative = Mock()

                self.assertEqual(building.has_recipe_tabs, tabbed)
                self.assertIsNone(panel._search_recipe_panel(initial, HOME_RECIPES[recipe_key]))
                up = call(0.46, 0.49, 90, after_sleep=0.35)
                down = call(0.46, 0.49, page_scroll, after_sleep=0.30)
                self.assertEqual(self.task.scroll_relative.call_args_list, [up] * 5 + [down] * 4)
                self.assertEqual(panel._select_visible_recipe.call_count, 3)
                self.assertIs(panel._select_visible_recipe.call_args.args[0], last)

    def test_resonance_searches_the_open_all_page_without_switching_tabs(self):
        panel = self.building(HomeBuilding.RESONANCE)
        recipe = HOME_RECIPES["precious_starbond_card"]
        initial, selected = object(), object()
        panel.on_recipe = Mock(return_value=False)
        panel._words = Mock()
        self.task.click = Mock()
        panel._search_recipe_panel = Mock(return_value=selected)
        self.assertIs(panel.open_recipe(initial, recipe), selected)
        panel._search_recipe_panel.assert_called_once_with(initial, recipe, selection_checked=True)

        panel._search_recipe_panel.reset_mock()
        panel._search_recipe_panel.return_value = None
        with self.assertRaisesRegex(RecipeNotFoundError, "Recipe details"):
            panel.open_recipe(initial, recipe)
        panel._search_recipe_panel.assert_called_once_with(initial, recipe, selection_checked=True)
        panel._words.assert_not_called()
        self.task.click.assert_not_called()

    def test_cooking_quantity_retries_with_larger_digits_on_small_frames(self):
        frame = np.zeros((720, 1280, 3), np.uint8)
        self.worker._text = Mock(side_effect=["", "1"])
        self.assertIsNone(self.worker._quantity(None))
        self.worker._text.assert_not_called()
        self.assertEqual(self.worker._quantity(frame), 1)
        first, retry = self.worker._text.call_args_list
        self.assertEqual(first.args[1], (0.730, 0.735, 0.798, 0.789))
        self.assertEqual(retry.args[1], (0, 0, 1, 1))
        self.assertEqual(retry.args[0].shape[:2], (78, 174))

    def test_grid_uses_first_valid_frame_even_when_target_is_absent(self):
        grid = cv2.imread("ok_templates/home_buildings_idle.png")
        book = cv2.imread("ok_templates/home_recipes_workbench_default_0.png")
        assert grid is not None and book is not None
        # The tab is already visible while the recipe book still covers the middle columns.
        closing = grid.copy()
        closing[:, 490:1490] = book[:, 490:1490]
        for kind, expected in ((HomeBuilding.COOKING_POT, {(0, 1)}), (HomeBuilding.FURNACE, set())):
            with self.subTest(building=kind):
                panel = self.building(kind)
                self.task.find_one = Mock(side_effect=[None, True, True])
                frames = iter([None, np.zeros_like(grid), closing, grid, "unused"])
                self.task.loop = Mock(return_value=frames)
                panel._words = Mock(side_effect=AssertionError("A visible icon needs no building name"))
                self.assertEqual(set(panel.nav.cards(panel.building)), expected)
                self.assertEqual(next(frames), "unused")

    def test_unchanged_queue_cannot_confirm_a_new_batch(self):
        panel = self.worker
        self.task.loop = Mock(return_value=[object(), object()])
        self.task.sleep = Mock()
        self.task.click = Mock()
        self.task.next_frame = Mock(return_value=object())
        panel.on_building = Mock(return_value=True)
        panel.open_recipe = Mock()
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel.count_idle_slots = Mock(return_value=3)
        panel.slot_quantity = Mock(return_value=2)
        panel._quantity_preview = Mock(return_value=(object(), 2))
        with self.assertRaises(BatchUnconfirmed):
            panel.start_batch(HOME_RECIPES[ORNAMENT], 2)
        self.assertEqual(self.task.click.call_args_list.count(call(0.820, 0.839)), 1)
        panel.slot_quantity.assert_not_called()

    def test_lost_start_reuses_one_pending_record_and_stops_on_first_queue_change(self):
        panel = self.worker
        self.task.loop = Mock(return_value=[3, 3, 3, 3, 2, 3, 3, 2, 2])
        self.task.active_time = Mock(side_effect=range(0, 90, 3))
        self.task.click = Mock()
        self.task.sleep = Mock()
        panel._quantity_preview = Mock(return_value=(3, 1))
        panel.on_building = Mock(return_value=True)
        panel.on_recipe = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel._quantity = Mock(return_value=1)
        panel.count_idle_slots = Mock(side_effect=lambda frame: frame)
        panel.slot_quantity = Mock(return_value=1)
        pending = Mock()
        batch = panel.start_batch(HOME_RECIPES[ORNAMENT], 1, before_start=pending)
        pending.assert_called_once_with(1)
        self.assertEqual(batch.quantity, 1)
        self.assertEqual(self.task.click.call_count, 3)

    def test_new_batch_reads_only_the_newly_occupied_slot(self):
        panel = self.building(HomeBuilding.MILL)
        preview, unchanged, transitioning, stable = (object() for _ in range(4))
        panel._require_building = Mock()
        panel.count_idle_slots = Mock(side_effect=[3, 3, 2, 2])
        panel.slot_quantity = Mock(return_value=1)
        panel._quantity_preview = Mock(return_value=(preview, 1))
        self.task.loop = Mock(return_value=[unchanged, transitioning, stable])
        self.task.sleep = Mock()
        self.task.click = Mock()
        started = panel.start_batch(HOME_RECIPES["tomato_sauce"], 1)
        self.assertEqual(started.quantity, 1)
        panel.slot_quantity.assert_called_once_with(stable, 1)

    def test_cancellation_during_confirmation_is_not_a_read_failure(self):
        panel = self.worker
        self.task.click = Mock()
        self.task.send_key = Mock()
        panel._quantity_preview = Mock(return_value=(object(), 1))
        panel.count_idle_slots = Mock(return_value=2)
        panel.on_building = Mock(return_value=True)

        def cancel():
            raise TaskDisabledException()
            yield

        self.task.loop = Mock(return_value=cancel())
        with self.assertRaises(TaskDisabledException):
            panel.start_batch(HOME_RECIPES[ORNAMENT], 1)
        self.assertEqual(self.task.click.call_args_list.count(call(0.820, 0.839)), 1)

    def test_workbench_and_workshop_only_search_the_recipe_tab(self):
        workbench_default = cv2.imread("ok_templates/home_recipes_workbench_default_0.png")
        workbench_merch = cv2.imread("ok_templates/home_recipes_workbench_merchandise_0.png")
        workshop_default = cv2.imread("ok_templates/home_recipes_workshop_adventure_inactive.png")
        workshop_merch = cv2.imread("ok_templates/home_recipes_workshop_merchandise_0.png")
        workshop_adv = cv2.imread("ok_templates/home_recipes_workshop_adventure_active.png")
        assert all(
            frame is not None
            for frame in (workbench_default, workbench_merch, workshop_default, workshop_merch, workshop_adv)
        )
        dark = np.zeros_like(workshop_default)
        cases = (
            (HomeBuilding.WORKBENCH, "soft_fleece_scarf", workbench_default, workbench_merch, 2, "merchandise"),
            (HomeBuilding.WORKBENCH, "large_seeking_totem", workbench_default, workshop_adv, 3, "adventure"),
            (HomeBuilding.WORKSHOP, "rite_of_justice_ornament", workshop_default, workshop_merch, 2, "merchandise"),
            (HomeBuilding.WORKSHOP, "fengrang_compass", workshop_default, workshop_adv, 3, "adventure"),
        )
        for building, recipe_key, initial, tab_frame, target_index, label in cases:
            with self.subTest(building=building, recipe_key=recipe_key):
                panel = self.building(building)
                recipe = HOME_RECIPES[recipe_key]
                panel.on_recipe = Mock(return_value=False)
                panel._search_recipe_panel = Mock(return_value=None)
                panel.on_building = Mock(side_effect=[False, True, True, True, True])
                panel._words = Mock(side_effect=AssertionError("Tab locations must not use OCR"))
                self.task.find_one = Mock(side_effect=AssertionError("Tab locations must not use templates"))
                self.task.click_box = Mock()
                self.task.click = Mock()
                # Off-building, None, dark, swallowed click, then switched target tab.
                self.task.loop = Mock(return_value=[initial, None, dark, initial, initial, tab_frame])
                with self.assertRaisesRegex(RecipeNotFoundError, "Recipe details"):
                    panel.open_recipe(initial, recipe)
                expected_click = call(*recipe_tab_pos(4, target_index), after_sleep=0.45)
                self.assertEqual(self.task.click.call_args_list, [expected_click, expected_click])
                panel._search_recipe_panel.assert_called_once_with(tab_frame, recipe)

                # Already on the target tab: zero tab clicks before searching.
                self.task.click.reset_mock()
                panel._search_recipe_panel.reset_mock()
                panel.on_building = Mock(return_value=True)
                selected = object()
                panel._search_recipe_panel.return_value = selected
                self.task.loop = Mock(return_value=[tab_frame])
                self.assertIs(panel.open_recipe(tab_frame, recipe), selected)
                self.task.click.assert_not_called()
                panel._search_recipe_panel.assert_called_once_with(tab_frame, recipe)

                # Unreadable frames time out without clicking or searching.
                self.task.click.reset_mock()
                panel._search_recipe_panel.reset_mock()
                self.task.loop = Mock(return_value=[None, dark])
                with self.assertRaisesRegex(RecipeNotFoundError, label):
                    panel.open_recipe(initial, recipe)
                self.task.click.assert_not_called()
                panel._search_recipe_panel.assert_not_called()

    def test_opening_management_failure_does_not_scroll_or_click(self):
        nav = BuildingNavigator(self.task)
        self.task.next_frame = Mock(return_value=np.zeros((1080, 1920, 3), np.uint8))
        nav.on_building = Mock(return_value=False)
        nav.list_visible = Mock(return_value=False)
        nav.queue_visible = Mock(return_value=False)
        nav.scroll = Mock()
        self.task.click_box = Mock()
        for ui_ensure in (Mock(return_value=False), Mock(side_effect=PageNotFoundError("Unknown page"))):
            self.task.ui_ensure = ui_ensure
            with self.assertRaises((WaitFailedException, PageNotFoundError)):
                nav.ensure_list()
        nav.scroll.assert_not_called()
        self.task.click_box.assert_not_called()

    def test_missing_screenshot_is_a_production_read_error(self):
        panel = self.worker
        self.task.loop = Mock(return_value=[None, None])
        scroll = Mock()
        with self.assertRaisesRegex(HomeReadError, "Screenshot timed out"):
            next(panel._scroll_views((0, 0, 1, 1), scroll, 1))
        scroll.assert_not_called()

    def test_batch_rechecks_transient_queue_reads_before_clicking_start(self):
        panel = self.worker
        preview, retry = object(), object()
        self.task.loop = Mock(return_value=[retry, object(), object()])
        panel.on_building = Mock(return_value=True)
        self.task.sleep = Mock()
        self.task.click = Mock()
        self.task.send_key = Mock()
        panel._quantity_preview = Mock(return_value=(preview, 3))
        panel._quantity = Mock(return_value=3)
        panel.on_recipe = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel.count_idle_slots = Mock(side_effect=[HomeReadError("Could not read an occupied queue slot"), 2, 1, 1])
        panel.slot_quantity = Mock(return_value=3)
        result = panel.start_batch(HOME_RECIPES[ORNAMENT], 3, selection_ok=lambda f: f is retry)
        self.assertEqual((result.quantity, result.slot), (3, 2))
        self.task.loop.assert_called_once()
        self.assertEqual(panel.count_idle_slots.call_args_list[:2], [call(preview), call(retry)])
        self.task.click.assert_called_once_with(0.820, 0.839)
        panel.slot_quantity.assert_called_once()

    def test_queue_retry_cannot_start_a_batch_when_the_preview_quantity_changes(self):
        panel = self.worker
        preview, retry = object(), object()
        self.task.loop = Mock(return_value=[retry])
        self.task.sleep = Mock()
        self.task.click = Mock()
        self.task.send_key = Mock()
        panel._quantity_preview = Mock(return_value=(preview, 3))
        panel._quantity = Mock(return_value=2)
        panel.on_recipe = Mock(return_value=True)
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel.count_idle_slots = Mock(side_effect=HomeReadError("Could not read an occupied queue slot"))
        panel.on_building = Mock(return_value=True)

        with self.assertRaisesRegex(HomeReadError, "same production quantity"):
            panel.start_batch(HOME_RECIPES[ORNAMENT], 3)
        panel.count_idle_slots.assert_called_once_with(preview)
        self.task.click.assert_not_called()

    def test_quantity_preview_waits_for_quantity_and_red_counts_to_settle(self):
        panel = self.worker
        frames = [(9, False), (3, True), (3, False), (3, False)]
        self.task.loop = Mock(return_value=frames)
        self.task.sleep = Mock()
        self.task.click = Mock()
        self.task.send_key = Mock()
        panel._quantity = lambda frame: frame[0]
        panel.has_red_ingredient_count = lambda frame: frame[1]
        self.assertEqual(panel._quantity_preview(lambda _frame: True, limit=3), (frames[-1], 3))

    def test_partial_or_unchanged_input_is_never_treated_as_a_capped_batch(self):
        panel = self.worker
        self.task.sleep = Mock()
        self.task.click = Mock()
        self.task.send_key = Mock()
        panel.has_red_ingredient_count = Mock(return_value=False)
        panel._quantity = lambda frame: frame
        self.task.active_time = Mock(side_effect=[0, 0, 0.2, 1, 1, 1.1, 2, 2, 2.1, 3, 3])
        self.task.loop = Mock(return_value=[1, 1, 1, 2, 2, 2, 2, 12, 12])
        self.assertEqual(panel._quantity_preview(lambda _: True, 12), (12, 12))
        self.assertEqual([c.args[0] for c in self.task.send_key.call_args_list], ["1", "2", "enter"] * 4)
        self.task.active_time = Mock(return_value=0.0)
        self.task.loop = Mock(return_value=[3] * 10)
        with self.assertRaises(HomeReadError):
            panel._quantity_preview(lambda _: True, 5)

    def test_red_counts_confirm_shortage_without_reading_or_changing_quantity(self):
        panel = self.worker
        frame = object()
        self.task.loop = Mock(return_value=[frame, frame])
        self.task.sleep = Mock()
        panel.has_red_ingredient_count = Mock(return_value=True)
        panel._quantity = Mock(side_effect=AssertionError("Red counts are sufficient evidence of a shortage"))
        self.assertEqual(panel._quantity_preview(lambda _frame: True), (frame, 0))
        panel._quantity.assert_not_called()

    def test_red_ingredient_count_is_detected_in_the_actual_cooking_panel(self):
        frame = fixture_frame("ingredient_shortage.png", 1225, 335)
        for size in ((1920, 1080), (1280, 720)):
            with self.subTest(size=size):
                self.assertTrue(self.worker.has_red_ingredient_count(cv2.resize(frame, size)))
        # The tomatoes themselves are red as well. Their artwork must not trigger a shortage.
        frame[492:522, 1280:1420] = 0
        self.assertFalse(self.worker.has_red_ingredient_count(frame))

    def test_new_slot_reads_quantity_with_slash_recovery(self):
        panel = self.worker
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        for reads, completed, expected in (
            (["0/28"], False, 28),
            (["019", "0/9"], False, 9),
            (["92192", "92192"], True, 92),
            (["92192", "92192"], False, None),
        ):
            with self.subTest(reads=reads, completed=completed):
                panel._text = Mock(side_effect=reads)
                self.task.find_one = Mock(return_value=object() if completed else None)
                self.task.box_of_screen = Mock()
                self.assertEqual(panel.slot_quantity(frame, 2), expected)
                self.assertEqual(panel._text.call_args_list[0].args[0].shape, frame.shape)
                if len(reads) == 2:
                    self.assertNotEqual(panel._text.call_args_list[-1].args[0].shape, frame.shape)


class ProductionScreenTest(unittest.TestCase):
    def setUp(self):
        executor = screen_executor()
        # ty: ignore[invalid-argument-type]  ok-script 3.0.27 运行时接收拆分模板配置。
        executor.feature_set = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        self.task = HomeOrderTask(executor, Mock())
        self.task.lang = get_lang_accessor("zh_CN")

    def building(self, kind):
        return ProductionPanel(BuildingNavigator(self.task), kind)

    def test_management_retries_lost_click_only_while_home_is_visible(self):
        nav = BuildingNavigator(self.task)
        home = cv2.imread("ok_templates/screenshot_20261127_220754.png")
        grid = cv2.imread("ok_templates/home_buildings_idle.png")
        # The home button appears during the transition, before it accepts input.
        frames = [home, home, None, np.zeros_like(home), home, grid, home]
        self.task.next_frame = Mock(return_value=home)
        self.task.ui_ensure = Mock(return_value=True)
        self.task.loop = Mock(return_value=iter(frames))
        self.task.active_time = Mock(side_effect=[0, 0.2, 1.1, 2.3, 3.5, 4.7, 5.9])
        self.task.click_box = Mock()
        nav.ensure_list()
        self.assertEqual([c.args[0].name for c in self.task.click_box.call_args_list], ["home_building_manage"] * 2)

    def test_templates_find_building_cells(self):
        for kind, filename, cell in (
            (HomeBuilding.WORKSHOP, "home_buildings_idle.png", (1, 2)),
            (HomeBuilding.FURNACE, "screenshot_20261127_221128.png", (1, 1)),
            (HomeBuilding.TANNING_TABLE, "screenshot_20261213_010652.png", (0, 0)),
            (HomeBuilding.SPINNING_WHEEL, "screenshot_20261213_010652.png", (0, 3)),
        ):
            with self.subTest(kind=kind):
                panel = self.building(kind)
                frame = cv2.imread(f"ok_templates/{filename}")
                self.task.loop = Mock(return_value=[frame])
                self.assertIn(cell, panel.nav.cards(panel.building))

    def test_free_slot_template_matches_all_four_furnace_slots(self):
        panel = self.building(HomeBuilding.FURNACE)
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        self.assertEqual(panel.count_idle_slots(frame), QUEUE_CAPACITY)

    def test_occupied_smeltery_needs_a_queue_and_no_conflicting_building(self):
        panel = self.building(HomeBuilding.SMELTERY)
        frame = fixture_frame("assigned_smeltery.png", 152, 312)
        self.assertTrue(panel.on_building(frame))
        self.assertFalse(self.building(HomeBuilding.FURNACE).on_building(frame))
        with patch.object(panel.nav, "queue_visible", return_value=False):
            self.assertFalse(panel.on_building(frame))
        for other in RECIPES_BY_BUILDING:
            if other != panel.building:
                self.assertFalse(self.building(other).on_building(frame), other)

    def test_returns_from_another_building_before_the_start_button_appears(self):
        panel = self.building(HomeBuilding.WORKSHOP)
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        # The title and icon can appear before the dark start button is drawn.
        frame[900:930, 1300:1600] = 230
        self.task.next_frame = Mock(return_value=frame)
        self.task.loop = Mock(return_value=[frame, None, cv2.imread("ok_templates/home_buildings_idle.png")])
        self.task.send_key = Mock()
        self.task.ui_ensure = Mock(return_value=True)

        self.assertTrue(self.building(HomeBuilding.FURNACE).on_building(frame))
        self.assertFalse(panel.on_building(frame))
        panel.nav.ensure_list()
        self.task.send_key.assert_called_once_with("esc", after_sleep=0.6)
        self.task.ui_ensure.assert_not_called()

        self.task.next_frame.return_value = cv2.imread("ok_templates/home_buildings_idle.png")
        self.task.send_key.reset_mock()
        self.task.ui_ensure.reset_mock()
        panel.nav.ensure_list()
        self.task.send_key.assert_not_called()
        self.task.ui_ensure.assert_not_called()

    def test_returns_from_detail_with_only_the_shared_queue_template(self):
        panel = self.building(HomeBuilding.WORKSHOP)
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        self.task.next_frame = Mock(return_value=frame)
        self.task.loop = Mock(return_value=[frame, None, cv2.imread("ok_templates/home_buildings_idle.png")])
        self.task.send_key = Mock()
        self.task.ui_ensure = Mock(return_value=True)

        self.assertTrue(panel.nav.queue_visible(frame))
        panel.nav.ensure_list()

        self.task.send_key.assert_called_once_with("esc", after_sleep=0.6)
        self.task.ui_ensure.assert_not_called()

    def test_furnace_recipes_use_the_first_card_row_without_a_tab(self):
        panel = self.building(HomeBuilding.FURNACE)
        self.task.lang = get_lang_accessor("ja_JP")
        frame = fixture_frame("ja_furnace.jpg", 60, 149)
        self.task.ocr = Mock(side_effect=AssertionError("Recipe verification must not use OCR"))
        self.task.click_box = Mock()
        self.task.scroll_relative = Mock()
        self.task.loop = Mock(return_value=[frame, frame])

        self.assertTrue(panel.on_building(frame))
        self.assertFalse(self.building(HomeBuilding.WORKSHOP).on_building(frame))
        self.assertTrue(panel.on_recipe(frame, HOME_RECIPES["wind_copper_ingot"]))
        self.assertFalse(panel.on_recipe(frame, HOME_RECIPES["dust_stone_brick"]))
        panel.on_recipe = Mock(side_effect=[False, False, True])
        self.assertIs(panel.open_recipe(frame, HOME_RECIPES["charcoal"]), frame)
        panel.on_recipe.assert_called_with(frame, HOME_RECIPES["charcoal"])
        self.task.click_box.assert_called_once()
        card = self.task.click_box.call_args.args[0]
        self.assertLess(card.center()[1] / 1080, 0.242)
        self.task.scroll_relative.assert_not_called()

    def test_workshop_switches_from_production_tab_to_merchandise_for_rite_of_justice(self):
        panel = self.building(HomeBuilding.WORKSHOP)
        recipe = HOME_RECIPES["rite_of_justice_ornament"]
        production_tab = cv2.imread("ok_templates/home_recipes_workshop_adventure_inactive.png")
        merchandise_tab = cv2.imread("ok_templates/home_recipes_workshop_merchandise_0.png")
        assert production_tab is not None and merchandise_tab is not None
        self.task.ocr = Mock(side_effect=AssertionError("Tab switching and card selection must not use OCR"))
        self.task.click = Mock()
        self.task.click_box = Mock()
        self.task.scroll_relative = Mock()
        self.task.loop = Mock(side_effect=[[production_tab, merchandise_tab], [merchandise_tab, merchandise_tab]])

        self.assertTrue(panel.on_building(production_tab))
        self.assertTrue(panel.on_building(merchandise_tab))
        panel.on_recipe = Mock(side_effect=[False, False, False, True])
        self.assertIs(panel.open_recipe(production_tab, recipe), merchandise_tab)
        self.task.click.assert_called_once_with(*recipe_tab_pos(4, 2), after_sleep=0.45)
        self.task.click_box.assert_called_once()
        self.task.scroll_relative.assert_not_called()
