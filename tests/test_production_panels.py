"""Real production panels and mill ingredient selection at several resolutions."""

import logging
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok import Box
from ok.feature.FeatureSet import FeatureSet
from onnxocr.onnx_paddleocr import ONNXPaddleOcr

from src.config import config
from src.data.home_buildings import HomeBuilding
from src.data.home_products import HOME_PRODUCTS
from src.data.lang import get_lang_accessor
from src.home.buildings import BuildingNavigator
from src.home.production import ProductionPanel
from src.home.reading import HomeReadError
from src.tasks.home_production import mill
from src.tasks.home_production.handlers import handler_for
from src.tasks.home_production.models import ProductionEntry
from src.tasks.home_production.navigator import MATCH_HEIGHT, ProductionStation
from src.tasks.home_production.reading import SlotState, parse_stock, ratio
from src.tasks.onetime.home_production_queue_task import HomeProductionQueueTask

ROOT = Path(__file__).resolve().parents[1]


def fixture(filename, x, y):
    frame = np.zeros((1080, 1920, 3), np.uint8)
    section = cv2.imread(str(ROOT / "tests/fixtures" / filename))
    assert section is not None
    h, w = section.shape[:2]
    frame[y : y + h, x : x + w] = section
    return frame


def task_for_test():
    executor = Mock(config=config, locale="en_US", pause_start=None, text_fix={}, ocr_po_translation=None)
    executor.method.width, executor.method.height = 1920, 1080
    executor.device_manager.supported_ratio = 16 / 9
    executor.blocked_by_pause.return_value = False
    task = HomeProductionQueueTask(executor, Mock())
    task.lang = get_lang_accessor("en_US")
    task.config = dict(task.default_config)
    task.tr = lambda message: message
    task.click = Mock()
    task.send_key = Mock()
    task.sleep = Mock()
    task.info_set = Mock()
    return mill.MillHandler(task)


class MillScreenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ocr = ONNXPaddleOcr(
            logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True
        )
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 允许拆分模板不传 COCO。
        cls.templates = FeatureSet(debug=False, coco_json=None, **config["template_matching"])

    def setUp(self):
        self.task = task_for_test()
        self.task.ui.executor.ocr_lib.return_value = self.ocr
        self.task.ui.executor.feature_set = self.templates

    def test_unified_recognition_and_quantity(self):
        task = self.task.ui
        counts = {
            "softwood_board": [(10, 20), (0, 100), (0, 100), (0, 100)],
            "stained_glass_ornament": [(13, 20), (0, 100), (0, 100), (0, 100)],
            "charcoal_grilled_meat": [(2, 14), (0, 6), (0, 19), (0, 19)],
            "tomato_sauce": [(1, 1), (1, 1), (0, 1)],
        }
        for width in (1280, 1920, 2560, 3840):
            height = width * 9 // 16
            task.executor.method.width, task.executor.method.height = width, height
            for building, filename, product in (
                ("workshop", "home_workshop_goods_top.png", "softwood_board"),
                ("workshop", "home_workshop_goods_bottom.png", "stained_glass_ornament"),
                ("cooking_shop", "料理菜单.png", "charcoal_grilled_meat"),
                ("mill", "", "tomato_sauce"),
            ):
                with self.subTest(product=product, width=width):
                    source = (
                        cv2.imread(str(ROOT / "ok_templates" / filename))
                        if filename
                        else fixture("home_mill/ja_mill.jpg", 176, 144)
                    )
                    assert source is not None
                    frame = cv2.resize(source, (width, height))
                    station = task._active_station = ProductionStation(building, None)
                    self.assertTrue(task._on_building(frame, building))
                    self.assertTrue(task._on_product(frame, station, product))
                    self.assertTrue(
                        handler_for(task, building).verify(
                            station, ProductionEntry(building, product, 1, quality="low"), frame
                        )
                    )
                    self.assertEqual(task._quantity(frame), 1)
                    queue = task._observed_queue(frame)
                    self.assertEqual([(slot.done, slot.total) for slot in queue.slots], counts[product])
                    self.assertEqual(queue.free_slot, 3 if building == "mill" else None)
                    self.assertEqual(task._free_slot(frame), queue.free_slot)
                    # Hide the entire progress fraction. Occupancy must still be
                    # distinguishable from the idle fourth row in the mill.
                    for slot in queue.slots:
                        frame[
                            round((slot.y - 0.017) * height) : round((slot.y + 0.018) * height),
                            round(0.154 * width) : round(0.222 * width),
                        ] = 0
                    self.assertEqual(
                        [task._slot_occupied(frame, i) for i in range(4)], [True, True, True, building != "mill"]
                    )
                    self.assertEqual(task._observed_queue(frame).free_slot, queue.free_slot)
                    self.assertEqual(task._free_slot(frame), queue.free_slot)

    def test_failed_digit_ocr_does_not_hide_a_free_slot_on_the_next_visit(self):
        task = self.task.ui
        frame = fixture("home_mill/ja_mill.jpg", 176, 144)
        reader = Mock()
        reader.ocr.side_effect = [RuntimeError("digit OCR failed"), [[("待機中", 1.0)]]]
        task.executor.ocr_lib.return_value = reader
        task.log_warning = Mock()
        queue = task._observed_queue(frame)
        self.assertEqual(queue.free_slot, 3)
        self.assertIsNone(queue.collectible)
        task.log_warning.assert_called_once()

    def test_idle_and_blank_slots_never_confirm_max(self):
        task = self.task.ui
        idle = fixture("home_orders/ja_furnace.jpg", 60, 149)
        for frame in (idle, np.zeros_like(idle)):
            self.assertFalse(any(task._slot_occupied(frame, index) for index in range(4)))

    def test_cooking_preview_keeps_both_digits_of_seventeen(self):
        task = self.task.ui
        terminal = ProductionPanel(BuildingNavigator(task), HomeBuilding.COOKING_SHOP)
        source = fixture("home/cooking_quantity_17.png", 1380, 784)
        for width in (1280, 1920, 2560, 3840):
            with self.subTest(width=width):
                height = width * 9 // 16
                task.executor.method.width, task.executor.method.height = width, height
                frame = cv2.resize(source, (width, height))
                task.loop = Mock(return_value=[frame, frame])
                _, quantity = task._wait_quantity_preview(lambda _: True)
                self.assertEqual(quantity, 17)
                self.assertEqual(terminal._quantity(frame), 17)

    def test_single_cooking_slot_reads_the_real_zero_and_seven_at_each_resolution(self):
        task = self.task.ui
        terminal = ProductionPanel(BuildingNavigator(task), HomeBuilding.COOKING_SHOP)
        source = np.zeros((2160, 3840, 3), dtype=np.uint8)
        field = cv2.imread(str(ROOT / "tests/fixtures/home/cooking_count_4k.png"))
        assert field is not None
        source[1527:1603, 591:852] = field
        for width in (1280, 1920, 2560, 3840):
            with self.subTest(width=width):
                frame = cv2.resize(source, (width, width * 9 // 16))
                observed = task._observed_slot(frame, 2)
                assert observed is not None
                self.assertEqual((observed.done, observed.total), (0, 7))
                self.assertEqual(terminal.slot_progress(frame, 2), ("0", 7))
                self.assertEqual(terminal.slot_quantity(frame, 2), 7)

    def test_slot_states_survive_mixed_occupied_idle_and_banner_frames(self):
        task = self.task.ui
        mill_frame = fixture("home_mill/ja_mill.jpg", 176, 144)
        mill_frame[565:602, 296:418] = 0
        banner = fixture("home_mill/ja_just_finished.jpg", 280, 535)
        rows = task._queue_rows(mill_frame)
        self.assertIs(rows[0], SlotState.OCCUPIED)
        self.assertIs(rows[3], SlotState.IDLE)
        self.assertIs(task._queue_rows(banner)[0], SlotState.UNKNOWN)

    def test_idle_labels_exclude_the_badge_on_lower_queue_rows(self):
        task = self.task.ui
        source = cv2.imread(str(ROOT / "ok_templates/screenshot_20261127_222930.png"))
        assert source is not None
        for width in (1280, 1920, 2560, 3840):
            with self.subTest(width=width):
                task.executor.method.width, task.executor.method.height = width, width * 9 // 16
                rows = task._queue_rows(cv2.resize(source, (width, width * 9 // 16)))
                self.assertEqual(list(rows.values()), [SlotState.IDLE] * 4)

    def test_workshop_icon_fallback_matches_without_a_title_and_rejects_other_buildings(self):
        task = self.task.ui
        task._text = Mock(return_value="")
        for width in (1280, 1920, 2560, 3840):
            height = width * 9 // 16
            task.executor.method.width, task.executor.method.height = width, height
            for filename in ("home_workshop_goods_top.png", "home_workshop_goods_bottom.png", "料理菜单.png"):
                with self.subTest(width=width, filename=filename):
                    source = cv2.imread(str(ROOT / "ok_templates" / filename))
                    assert source is not None
                    frame = cv2.resize(source, (width, height))
                    self.assertEqual(task._on_building(frame, "workshop"), filename.startswith("home_workshop"))

    def test_4k_building_matches_return_original_screen_positions_without_ocr(self):
        task = self.task.ui
        task.executor.method.width, task.executor.method.height = 3840, 2160
        source = cv2.imread(str(ROOT / "ok_templates" / "home_buildings_idle.png"))
        assert source is not None
        frame = cv2.resize(source, (3840, 2160))
        for building, center in (("mill", (585, 1050)), ("workshop", (2000, 1023)), ("cooking_shop", (1999, 1636))):
            with self.subTest(building=building):
                [(x, y)] = task._building_targets(frame, [], building)
                self.assertAlmostEqual(x * 3840, center[0], delta=2)
                self.assertAlmostEqual(y * 2160, center[1], delta=2)

    def test_template_cards(self):
        task = self.task.ui
        keys = [
            "softwood_board",
            "chick_woodcarving",
            "mini_wolf_god_figurine",
            "leather_kadori_ornament",
            "floating_tone_wind_chime",
            "cipher_ring_ornament",
            "condensed_crystal_orb",
            "soft_fleece_scarf",
            "colorful_feather_crown",
            "hardwood_board",
            "forest_mirror_wooden_drum",
            "carved_jewelry_box",
            "light_feather_tin_crown",
            "patchwork_leather_landscape",
            "guli_stove",
            "rite_of_justice_ornament",
            "jointed_rockhoof_toy",
            "condensed_glow_pendant",
            "new_sprout_incense",
            "spirit_horn_ornament",
            "sharp_beak_seal",
            "carousel_music_box",
            "silver_garden_sculpture",
            "stained_glass_ornament",
        ]
        dishes = [k for k, v in HOME_PRODUCTS.items() if v.feature and v.feature.value.startswith("food_")]
        self.assertEqual(len(dishes), 8)
        self.assertEqual(len(keys), 24)
        for width in (1280, 1920, 2560, 3840):
            height = width * 9 // 16
            task.executor.method.width, task.executor.method.height = width, height
            grid = task.box_of_screen(0.248, 0.224, 0.633, 0.865)
            for filename, all_keys, visible in (
                ("home_workshop_goods_top.png", keys, keys[:20]),
                ("home_workshop_goods_bottom.png", keys, keys[5:]),
                ("料理菜单.png", dishes, dishes),
            ):
                source = cv2.imread(str(ROOT / "ok_templates" / filename))
                assert source is not None
                frame = cv2.resize(source, (width, height))
                for key in all_keys:
                    with self.subTest(width=width, filename=filename, key=key):
                        hit = task.find_one(
                            HOME_PRODUCTS[key].feature,
                            box=grid,
                            threshold=0.87 if key.endswith("_board") else 0.78,
                            frame=frame,
                            target_height=MATCH_HEIGHT,
                        )
                        if key not in visible:
                            self.assertIsNone(hit)
                            continue
                        self.assertIsNotNone(hit)
                        if key in keys:
                            row, col = divmod(visible.index(key), 5)
                            x, y = hit.center()
                            self.assertAlmostEqual(x / width, (1178 + 254 * col) / 3840, delta=0.007)
                            self.assertAlmostEqual(
                                y / height, ((648 if visible[0] == keys[0] else 713) + 311 * row) / 2160, delta=0.01
                            )

    def test_japanese_mill_cards_detail_and_mixed_queue(self):
        frame = fixture("home_mill/ja_mill.jpg", 176, 144)
        task = self.task
        self.assertTrue(task._in_mill(frame))
        cards = task._words(frame, mill._RECIPE_GRID)
        for _, key in mill.PRODUCTS:
            with self.subTest(key=key):
                matches = [word for word in cards if task._matches(key, word.name)]
                self.assertEqual(len(matches), 1)
                self.assertFalse(task._card_dimmed(frame, matches[0]))
        self.assertTrue(task._detail_matches(frame, "product_tomato_sauce"))
        self.assertEqual(len(task.ui._observed_queue(frame).slots), 3)
        self.assertFalse(mill._material_insufficient(frame))

    def test_completion_banner_without_progress_fraction(self):
        frame = fixture("home_mill/ja_just_finished.jpg", 280, 535)
        words = self.task._words(frame, (0.149, 0.500, 0.237, 0.874))
        self.assertTrue(any(self.task._matches("crafted", word.name) for word in words))
        with self.assertRaises(HomeReadError):
            self.task.ui._free_slot(frame)

    def test_material_choices_find_real_cards_in_different_layouts_and_resolutions(self):
        for filename, expected in (
            ("home_mill/ja_picker.jpg", (658, 805, 953, 1101, 1248)),
            ("home_orders/ja_material_choice.jpg", (878, 1026)),
        ):
            source = fixture(filename, 300, 246)
            for width in (1280, 1920, 3840):
                with self.subTest(filename=filename, width=width):
                    frame = cv2.resize(source, (width, width * 9 // 16))
                    slots = mill._material_choices(frame)
                    self.assertEqual(len(slots), len(expected))
                    for (x, _), center in zip(slots, expected, strict=True):
                        self.assertAlmostEqual(x * 1920 / width, center, delta=5)

    def test_real_picker_stock_is_associated_with_its_own_quality(self):
        frame = fixture("home_mill/ja_picker.jpg", 300, 246)
        task = self.task
        # 第一张已选中，第四、第五档的库存低于单份用量。
        choices = mill._material_choices(frame)
        self.assertEqual(task._rank_material_choices(frame, choices, 100, 0, True, "high"), [2, 1, 0])

    def test_red_material_warning_ignores_the_red_ingredient_icon(self):
        frame = fixture("home_mill/ja_mill.jpg", 176, 144)
        self.assertFalse(mill._material_insufficient(frame))
        frame[389:418, 1264:1331] = 230
        cv2.putText(frame, "1", (1280, 412), cv2.FONT_HERSHEY_SIMPLEX, 0.8, (65, 75, 230), 2)
        self.assertTrue(mill._material_insufficient(frame))

    def test_picker_confirms_only_the_highlighted_slot(self):
        picker = fixture("home_orders/ja_material_choice.jpg", 300, 246)
        closed = fixture("home_mill/ja_mill.jpg", 176, 144)
        task = self.task
        self.assertTrue(task._in_picker(picker))
        current = picker

        def click(*coordinates):
            nonlocal current
            if coordinates == mill._PICKER_CONFIRM:
                current = closed

        task.ui.click.side_effect = click
        task.ui.next_frame = Mock(side_effect=lambda: current)
        task.ui.loop = Mock(side_effect=lambda *args, **kwargs: iter((current,)))
        task._detail_matches = Mock(return_value=True)
        task.ui.ocr = Mock(side_effect=AssertionError("确认所选品质时不需要识别库存"))
        left, right = mill._material_choices(picker)
        self.assertIs(task._confirm_material_choice("product_wheat_flour", *left), closed)
        self.assertAlmostEqual(task.ui.click.call_args_list[0].args[0], 878, delta=4)
        self.assertEqual(task.ui.click.call_args_list[-1], call(*mill._PICKER_CONFIRM))
        task.ui.click.reset_mock()
        current = picker
        # 画面仍选中左边，不能替用户确认错误品质。
        with self.assertRaises(RuntimeError):
            task._confirm_material_choice("product_wheat_flour", *right)
        self.assertAlmostEqual(task.ui.click.call_args_list[0].args[0], 1026, delta=4)
        self.assertNotIn(call(*mill._PICKER_CONFIRM), task.ui.click.call_args_list)

    def test_picker_closes_unchanged_highlighted_quality_after_unaccepted_confirm(self):
        picker = fixture("home_mill/ja_picker.jpg", 300, 246)
        x, y = mill._material_choices(picker)[0]
        task = self.task
        task.ui.loop = Mock(return_value=[picker])
        task.ui.next_frame = Mock(return_value=picker)
        task._wait_material_recipe = Mock(return_value=None)
        task._close_picker = Mock()

        self.assertIsNone(task._confirm_material_choice("product_wheat_flour", x, y))
        task._close_picker.assert_called_once_with()
        self.assertEqual(task.ui.click.call_args_list, [call(x, y - 54), call(*mill._PICKER_CONFIRM)])


class MillProductionTests(unittest.TestCase):
    def test_stock_retains_units_and_distinguishes_a_missing_cost_from_zero(self):
        for text, expected in (
            ("１．２Ｋ ／ ３", ("1.2K", 3)),
            ("4.6万∕1", ("4.6万", 1)),
            ("２萬⁄１０", ("2萬", 10)),
            ("1,234 / 1,200", ("1234", 1200)),
            ("4/6", ("4", 6)),
            ("0/3", ("0", 3)),
            ("3M", ("3M", None)),
            ("0", ("0", None)),
            ("1213", ("1213", None)),
            ("?", None),
            ("10/0", None),
            ("1.2/3", None),
            ("1,2/3", None),
        ):
            with self.subTest(text=text):
                self.assertEqual(parse_stock(text), expected)
                self.assertEqual(ratio(text), expected if expected and expected[1] is not None else None)

    def setUp(self):
        self.task = task_for_test()
        self.frame = np.full((1080, 1920, 3), 230, np.uint8)
        self.task.ui.next_frame = Mock(return_value=self.frame)
        self.task.ui.loop = Mock(return_value=[self.frame])
        self.task._in_mill = Mock(return_value=True)
        self.task._in_picker = Mock(return_value=False)
        self.task.ui.ocr = Mock(return_value=[])

    def test_split_recipe_and_quality_title_match_across_locales_without_crossing_columns(self):
        task = self.task
        task.ui.ocr.return_value = [
            Box(551, 250, 40, 20, name="面粉"),
            Box(504, 249, 44, 20, name="金麥"),
            Box(900, 250, 20, 20, name="盐"),
        ]
        self.assertEqual(task._find_recipe("product_wheat_flour").name, "金麥面粉")
        self.assertEqual(task._find_recipe("product_salt").name, "盐")
        task.ui.ocr.return_value = [Box(1270, 214, 55, 23, name="优质"), Box(1325, 215, 55, 22, name="紅茄醬")]
        self.assertTrue(task._detail_matches(self.frame, "product_tomato_sauce"))
        self.assertFalse(task._matches("product_salt", "石盐"))
        self.assertFalse(task._matches("product_salt", "Salsa de tomate", suffix=True))
        self.assertTrue(task._matches("product_wheat_flour", "Ｇｏｌｄ Wheat Flour"))

    def test_gray_card_skips_but_missing_card_retries_then_reports_failure(self):
        task = self.task
        self.frame[:] = 195
        task.ui.ocr.return_value = [Box(510, 250, 22, 22, name="盐")]
        self.assertIsNone(task._find_recipe("product_salt"))
        task.ui.ocr.return_value = []
        task.ui.loop.return_value = [None, self.frame, self.frame]
        task._in_mill.side_effect = lambda f: f is not None
        with self.assertRaises(RuntimeError):
            task._find_recipe("product_salt")
        self.assertGreater(task.ui.ocr.call_args.kwargs["frame"].shape[0], self.frame.shape[0])
        task.ui.click.assert_not_called()

    def test_enlarged_ocr_maps_split_card_back_to_screen(self):
        task = self.task
        task.ui.ocr.side_effect = [[], [Box(100, 200, 80, 40, name="金麦"), Box(182, 200, 80, 40, name="面粉")]]
        task.ui.loop.return_value = [self.frame, self.frame]
        card = task._find_recipe("product_wheat_flour")
        self.assertEqual(card.center(), (552, 261))

    def test_unrecognized_material_popup_does_not_confirm_the_default_quality(self):
        with self.assertRaises(RuntimeError):
            self.task._open_material_picker("product_wheat_flour")
        self.task.ui.send_key.assert_not_called()
        self.task.ui.click.assert_called_once_with(*mill._INGREDIENT)

    def test_fixed_material_rechecks_recipe_after_missed_escape_and_unknown_frame(self):
        task = self.task
        detail, unknown, closed = object(), object(), object()
        task.ui.loop.return_value = [detail, None, unknown, detail, closed]
        task._in_mill.side_effect = lambda f: f is closed
        task._detail_matches = Mock(return_value=True)
        with patch.object(mill, "is_detail", side_effect=lambda f: f is detail):
            self.assertIsNone(task._open_material_picker("product_salt"))
        self.assertEqual(task.ui.send_key.call_args_list, [call("esc", after_sleep=0.4)] * 2)
        task._detail_matches.assert_called_once_with(closed, "product_salt")

    def test_fixed_material_missing_recipe_after_escape_is_an_error(self):
        task = self.task
        task.ui.loop.return_value = [self.frame, None]
        with patch.object(mill, "is_detail", return_value=True), self.assertRaises(HomeReadError):
            task._open_material_picker("product_salt")
        task.ui.send_key.assert_called_once_with("esc", after_sleep=0.4)

    def test_unreadable_selection_closes_the_picker_before_the_next_recipe(self):
        task = self.task
        task.ui._quality_control = Mock(return_value=None)
        task._wait_material_recipe = Mock(return_value=self.frame)
        task._in_picker.side_effect = [True, True, False]
        with self.assertRaises(HomeReadError):
            task.prepare(ProductionStation("mill", 22), ProductionEntry("mill", "wheat_flour", None), self.frame)
        self.assertEqual(
            task.ui.click.call_args_list,
            [call(*mill._QUANTITY_MIN), call(*mill._INGREDIENT), call(*mill._PICKER_CLOSE)],
        )

    def test_material_read_failure_is_not_reported_as_missing_stock(self):
        task = self.task
        task.ui._quality_control = Mock(return_value=None)
        task._open_material_picker = Mock(return_value=None)
        task._wait_material_recipe = Mock(side_effect=[self.frame, None])
        with self.assertRaises(HomeReadError):
            task.prepare(ProductionStation("mill", 22), ProductionEntry("mill", "wheat_flour", None), self.frame)

    def test_prepare_uses_the_ranked_order_even_when_the_current_material_is_available(self):
        task = self.task
        choices = [(658, 490), (805, 490), (953, 490)]
        task.ui._quality_control = Mock(return_value=None)
        task._open_material_picker = Mock(return_value=(self.frame, choices, 0))
        task._wait_material_recipe = Mock(return_value=self.frame)
        task._words = Mock(side_effect=[[], [Box(795, 480, 20, 20, name="120/3")]])
        task._confirm_material_choice = Mock(return_value=self.frame)
        task.prepare(ProductionStation("mill", 22), ProductionEntry("mill", "wheat_flour", None), self.frame)
        task._confirm_material_choice.assert_called_once_with("product_wheat_flour", *choices[1])

    def test_material_ranking_prioritizes_known_stock_and_skips_shortages(self):
        task = self.task
        choices = [(658, 490), (805, 490), (953, 490), (1101, 490), (1248, 490)]
        task._words = Mock(
            return_value=[
                Box(choices[index][0] - 10, 480, 20, 20, name=stock)
                for index, stock in ((0, "30"), (1, "1/3"), (3, "7"), (4, "3/3"))
            ]
        )
        for quality, expected in (("low", [0, 3, 4, 2]), ("high", [4, 3, 0, 2])):
            with self.subTest(quality=quality):
                self.assertEqual(task._rank_material_choices(self.frame, choices, 3, 0, True, quality), expected)

    def test_picker_does_not_invent_a_cost_from_merged_digits(self):
        task = self.task
        choices = [(658, 490), (805, 490)]
        task._words = Mock(return_value=[Box(1280, 400, 40, 20, name="1213")])
        task._open_material_picker = Mock(return_value=(self.frame, choices, 0))
        task._rank_material_choices = Mock(return_value=[1])
        task._confirm_material_choice = Mock(return_value=self.frame)
        self.assertIs(task._choose_material("product_wheat_flour", "high", self.frame), self.frame)
        task._rank_material_choices.assert_called_once_with(self.frame, choices, None, 0, True, "high")

    def test_picker_ranks_abbreviations_without_equating_unknown_and_empty_stock(self):
        for text, cost, expected in (
            ("1.2K/3", None, 0),
            ("4.6万", 46000, 0),
            ("１．２Ｍ", 1200001, None),
            ("4/6", None, None),
            ("0", None, None),
            ("5", None, 1),
            ("?", None, 2),
        ):
            with self.subTest(text=text):
                self.assertEqual(mill._material_stock_rank(text, cost), expected)

    def test_unreadable_stock_falls_back_to_actual_quality_positions(self):
        task = self.task
        task._words = Mock(return_value=[])
        for choices, selected_index in (
            ([(878, 490), (1026, 490)], 0),
            ([(658, 490), (805, 490), (953, 490), (1101, 490), (1248, 490)], 2),
        ):
            for prefer_high in (False, True):
                with self.subTest(count=len(choices), prefer_high=prefer_high):
                    quality = "high" if prefer_high else "low"
                    expected = [i for i in range(len(choices)) if i != selected_index]
                    if prefer_high:
                        expected.reverse()
                    self.assertEqual(
                        task._rank_material_choices(self.frame, choices, None, selected_index, False, quality), expected
                    )
