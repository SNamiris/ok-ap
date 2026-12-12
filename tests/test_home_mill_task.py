import logging
import unittest
from pathlib import Path
from unittest.mock import Mock, call

import cv2
import numpy as np
from ok import Box, FinishedException, TaskDisabledException
from ok.feature.FeatureSet import FeatureSet
from onnxocr.onnx_paddleocr import ONNXPaddleOcr

from src.config import config
from src.data.feature_list import FeatureList
from src.data.lang import get_lang_accessor
from src.data.page import (
    page_home,
    page_home_building,
    page_home_building_crafting_table,
    page_home_building_pot,
    page_main,
)
from src.tasks.onetime import home_mill_task as mill
from src.tasks.onetime.home_building_task import HomeBuildingTask
from src.tasks.onetime.home_mill_task import HomeMillTask
from src.tasks.onetime.home_production_task import _QUEUE_BOX, _START_BUTTON, Slot

ROOT = Path(__file__).resolve().parents[1]
EMPTY = (Slot.IDLE,) * 4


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
    task = HomeMillTask(executor, Mock())
    task.lang = get_lang_accessor("en_US")
    task.config = dict(task.default_config)
    task.tr = lambda message: message
    task.click = Mock()
    task.send_key = Mock()
    task.sleep = Mock()
    task.info_set = Mock()
    return task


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
        self.task.executor.ocr_lib.return_value = self.ocr
        self.task.executor.feature_set = self.templates

    def test_shared_two_row_scan_finds_mill_without_scrolling_and_returns_to_main(self):
        task = self.task
        self.assertIsInstance(task, HomeBuildingTask)
        task.config["先执行家园每日收菜"] = False
        grid = cv2.imread(str(ROOT / "ok_templates/home_buildings_idle.png"))
        assert grid is not None
        task.next_frame = Mock(return_value=grid)
        task.executor.frame = None
        task.loop = Mock(return_value=[None, grid])
        task.scroll_relative = Mock()
        task.ui_ensure = Mock()
        task.wait_click_feature = Mock()
        task.click_box = Mock()
        task.wait_until = Mock(side_effect=lambda condition, **kw: kw["pre_action"]())
        task._collect = Mock(return_value=EMPTY)
        task._produce = Mock(return_value=0)
        task.run()
        task.scroll_relative.assert_not_called()
        self.assertEqual(task.wait_click_feature.call_args.args[0], FeatureList.home_building_manage)
        self.assertEqual(task.wait_until.call_args.args[0], task.is_building_open)
        tile = task.click_box.call_args.args[0]
        self.assertEqual(tile.name, FeatureList.home_building_mill)
        self.assertEqual(tile.center(), (292, 525))
        task._produce.assert_called_once()
        task.send_key.assert_called_once_with("esc", after_sleep=1)
        self.assertEqual(
            task.ui_ensure.call_args_list,
            [
                call(page_home),
                call(page_home_building),
                call(page_home_building),
                call(page_main),
            ],
        )

    def test_scrolled_grid_icon_cannot_be_mistaken_for_open_mill(self):
        grid = cv2.imread(str(ROOT / "ok_templates/home_buildings_idle.png"))
        assert grid is not None
        # 模拟第一列图标滚进详情判定区，右侧建筑管理标识仍在。
        grid[:, :1500] = np.roll(grid[:, :1500], -105, axis=0)
        self.assertTrue(self.task._ui_page_appear_in_frame(page_home_building, grid))
        self.assertFalse(self.task._in_mill(grid))
        grid[:, 1500:] = 0
        self.task.executor.frame = grid
        self.assertTrue(self.task.is_building_open())
        self.assertFalse(self.task._in_mill(None))

    def test_open_waits_for_book_animation_before_allowing_another_click(self):
        frame = fixture("home_mill/ja_mill.jpg", 176, 144)
        self.task.executor.frame = np.zeros_like(frame)
        self.task.loop = Mock(return_value=[None, frame])
        self.assertTrue(self.task.is_building_open())
        self.task.click.assert_not_called()

    def test_other_building_pages_still_match_and_are_not_the_mill(self):
        for name, page in (
            ("20260920_201332", page_home_building_pot),
            ("20261127_222930", page_home_building_crafting_table),
        ):
            frame = cv2.imread(str(ROOT / f"ok_templates/screenshot_{name}.png"))
            self.assertTrue(self.task._ui_page_appear_in_frame(page, frame))
            self.assertFalse(self.task._in_mill(frame))
            self.assertEqual(self.task._queue(frame), EMPTY)

    def test_ocr_isolates_title_from_category_and_stock(self):
        source = fixture("home_orders/ja_furnace.jpg", 60, 149)
        for size in ((1280, 720), (1920, 1080), (2560, 1440)):
            with self.subTest(size=size):
                frame = cv2.resize(source, size)
                self.assertEqual(
                    [word.name for word in self.task._words(frame, mill._DETAIL_TITLE)], ["風銅インゴット"]
                )
                self.assertEqual(self.task._queue(frame), EMPTY)

    def test_idle_icons_recover_missing_queue_text_on_second_pass(self):
        frame = cv2.imread(str(ROOT / "ok_templates/screenshot_20261127_222930.png"))
        self.task._words = Mock(return_value=[])
        self.assertIsNone(self.task._queue(frame))
        self.assertEqual(self.task._queue(frame, enlarge=True), EMPTY)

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
        self.assertEqual(task._queue(frame), (Slot.READY, Slot.READY, Slot.BUSY, Slot.IDLE))
        self.assertFalse(mill._material_insufficient(frame))

    def test_completion_banner_without_progress_fraction(self):
        frame = fixture("home_mill/ja_just_finished.jpg", 280, 535)
        words = self.task._words(frame, _QUEUE_BOX)
        self.assertTrue(any(self.task._matches("crafted", word.name) for word in words))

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
        task.config["优先高品质食材"] = True
        # 第一张已选中，第四、第五档的库存低于单份用量。
        self.assertEqual(task._rank_material_choices(frame, mill._material_choices(frame), 100), [2, 1])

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

        task.click.side_effect = click
        task.next_frame = Mock(side_effect=lambda: current)
        task.loop = Mock(side_effect=lambda *args, **kwargs: iter((current,)))
        task._detail_matches = Mock(return_value=True)
        task.ocr = Mock(side_effect=AssertionError("确认所选品质时不需要识别库存"))
        left, right = mill._material_choices(picker)
        self.assertIs(task._confirm_material_choice("product_wheat_flour", *left), closed)
        self.assertAlmostEqual(task.click.call_args_list[0].args[0], 878, delta=4)
        self.assertEqual(task.click.call_args_list[-1], call(*mill._PICKER_CONFIRM))
        task.click.reset_mock()
        current = picker
        # 画面仍选中左边，不能替用户确认错误品质。
        with self.assertRaises(RuntimeError):
            task._confirm_material_choice("product_wheat_flour", *right)
        self.assertAlmostEqual(task.click.call_args_list[0].args[0], 1026, delta=4)
        self.assertNotIn(call(*mill._PICKER_CONFIRM), task.click.call_args_list)

    def test_picker_closes_unchanged_highlighted_quality_after_unaccepted_confirm(self):
        picker = fixture("home_mill/ja_picker.jpg", 300, 246)
        x, y = mill._material_choices(picker)[0]
        task = self.task
        task.loop = Mock(return_value=[picker])
        task.next_frame = Mock(return_value=picker)
        task._wait_material_recipe = Mock(return_value=None)
        task._close_picker = Mock()

        self.assertIsNone(task._confirm_material_choice("product_wheat_flour", x, y))
        task._close_picker.assert_called_once_with()
        self.assertEqual(task.click.call_args_list, [call(x, y - 54), call(*mill._PICKER_CONFIRM)])


class MillProductionTests(unittest.TestCase):
    def setUp(self):
        self.task = task_for_test()
        self.frame = np.full((1080, 1920, 3), 230, np.uint8)
        self.task.next_frame = Mock(return_value=self.frame)
        self.task.loop = Mock(return_value=[self.frame])
        self.task._in_mill = Mock(return_value=True)
        self.task._in_picker = Mock(return_value=False)
        self.task.ocr = Mock(return_value=[])
        self.task._product_offset = 0
        self.task.total_started = 0

    def test_split_recipe_and_quality_title_match_across_locales_without_crossing_columns(self):
        task = self.task
        task.ocr.return_value = [
            Box(551, 250, 40, 20, name="面粉"),
            Box(504, 249, 44, 20, name="金麥"),
            Box(900, 250, 20, 20, name="盐"),
        ]
        self.assertEqual(task._find_recipe("product_wheat_flour").name, "金麥面粉")
        self.assertEqual(task._find_recipe("product_salt").name, "盐")
        task.ocr.return_value = [Box(1270, 214, 55, 23, name="优质"), Box(1325, 215, 55, 22, name="紅茄醬")]
        self.assertTrue(task._detail_matches(self.frame, "product_tomato_sauce"))
        self.assertFalse(task._matches("product_salt", "石盐"))
        self.assertFalse(task._matches("product_salt", "Salsa de tomate", suffix=True))
        self.assertTrue(task._matches("product_wheat_flour", "Ｇｏｌｄ Wheat Flour"))

    def test_gray_card_skips_but_missing_card_retries_then_reports_failure(self):
        task = self.task
        self.frame[:] = 195
        task.ocr.return_value = [Box(510, 250, 22, 22, name="盐")]
        self.assertIsNone(task._find_recipe("product_salt"))
        task.ocr.return_value = []
        task.loop.return_value = [None, self.frame, self.frame]
        task._in_mill.side_effect = lambda f: f is not None
        with self.assertRaises(RuntimeError):
            task._find_recipe("product_salt")
        self.assertGreater(task.ocr.call_args.kwargs["frame"].shape[0], self.frame.shape[0])
        task.click.assert_not_called()

    def test_enlarged_ocr_maps_split_card_back_to_screen(self):
        task = self.task
        task.ocr.side_effect = [[], [Box(100, 200, 80, 40, name="金麦"), Box(182, 200, 80, 40, name="面粉")]]
        task.loop.return_value = [self.frame, self.frame]
        card = task._find_recipe("product_wheat_flour")
        self.assertEqual(card.center(), (552, 261))

    def test_queue_uses_distinct_rows_merging_split_progress_and_ready_text(self):
        task = self.task
        words = [
            Box(330, 567, 20, 20, name="１"),
            Box(352, 567, 32, 20, name="／１"),
            Box(330, 601, 80, 20, name="製作完成！"),
            Box(330, 688, 48, 20, name="2/10"),
            Box(330, 783, 62, 20, name="空 閒 中"),
            Box(330, 885, 62, 20, name="Idle"),
        ]
        task.ocr.return_value = words
        self.assertEqual(task._queue(self.frame), (Slot.READY, Slot.BUSY, Slot.IDLE, Slot.IDLE))
        task.ocr.assert_called_once()
        words[-1] = words[-2]
        self.assertIsNone(task._queue(self.frame))
        words[-1] = Box(330, 885, 62, 20, name="0/0")
        self.assertIsNone(task._queue(self.frame))
        self.assertIsNone(task._queue(None))

    def test_idle_icons_only_fill_their_own_rows_and_conflicts_require_a_new_frame(self):
        task = self.task
        task._words = Mock(return_value=[Box(330, 585, 48, 20, name="2/10"), Box(330, 688, 48, 20, name="1/1")])
        third = Box(234, 769, 54, 55)
        fourth = Box(234, 869, 54, 55)
        task.find_feature = Mock(return_value=[third, fourth])
        self.assertEqual(task._queue(self.frame, enlarge=True), (Slot.BUSY, Slot.READY, Slot.IDLE, Slot.IDLE))
        task.find_feature.return_value = [third, third]
        self.assertIsNone(task._queue(self.frame, enlarge=True))
        task.find_feature.return_value = [Box(234, 570, 54, 55), third, fourth]
        self.assertIsNone(task._queue(self.frame, enlarge=True))

    def test_collect_follows_shifted_slots_and_requires_positive_confirmation(self):
        task = self.task
        task._queue = Mock(side_effect=[(Slot.READY, Slot.READY, *EMPTY[2:]), (Slot.READY, *EMPTY[1:]), EMPTY])
        self.assertEqual(task._collect(), EMPTY)
        self.assertEqual(task.click.call_args_list, [call(0.132, 0.553)] * 2)
        task._queue.side_effect = [(Slot.READY, *EMPTY[1:]), None]
        with self.assertRaises(RuntimeError):
            task._collect()

    def test_one_collection_can_free_several_slots_including_a_just_finished_batch(self):
        task = self.task
        full = (Slot.READY, Slot.READY, Slot.READY, Slot.BUSY)
        task._queue = Mock(side_effect=[full, full, EMPTY])
        task.loop.return_value = [self.frame, self.frame]
        self.assertEqual(task._collect(), EMPTY)
        task.click.assert_called_once_with(0.132, 0.553)

    def test_queue_progress_parser_requires_a_complete_fraction(self):
        self.assertEqual(mill._amounts("１２，３４５ ／ １，０００"), (12345, 1000))
        self.assertEqual(mill._amounts("1.5萬/2"), (15000, 2))
        for invalid in ("", "23", "0/0", "1,2/3", "3/"):
            self.assertIsNone(mill._amounts(invalid))

    def test_gray_product_does_not_start_or_open_the_picker(self):
        task = self.task
        task._find_recipe = Mock(return_value=None)
        self.assertIsNone(task.produce_recipe("product_salt", 4))
        task.click.assert_not_called()

    def test_unconfirmed_start_is_not_repeated_or_counted(self):
        task = self.task
        task.config["生产数量取最大"] = False
        task._find_recipe = Mock(return_value=Box(510, 250, 22, 22))
        task._select_recipe = Mock(return_value=True)
        task._retry_materials = Mock()
        task._detail_matches = Mock(return_value=True)
        task._queue = Mock(side_effect=[EMPTY, None])
        with self.assertRaises(mill.MillQueueUnconfirmedError):
            task._produce(["product_salt"], 4)
        self.assertEqual(task.click.call_args_list.count(call(*_START_BUTTON)), 1)
        self.assertEqual(task.total_started, 0)
        task._retry_materials.assert_not_called()

    def test_single_unit_start_requires_a_verified_free_slot_without_reading_quantity(self):
        task = self.task
        task.config["生产数量取最大"] = False
        task._find_recipe = Mock(return_value=Box(510, 250, 22, 22))
        task._select_recipe = Mock(return_value=True)
        task._retry_materials = Mock()
        task._detail_matches = Mock(return_value=True)
        occupied = (Slot.BUSY, *EMPTY[1:])
        task._queue = Mock(return_value=occupied)
        with self.assertRaises(mill.MillQueueUnconfirmedError):
            task.produce_recipe("product_salt", 4)
        self.assertNotIn(call(*_START_BUTTON), task.click.call_args_list)
        task.click.reset_mock()
        task._queue.side_effect = [EMPTY, occupied]
        self.assertEqual(task.produce_recipe("product_salt", 4), 3)
        self.assertEqual(task.click.call_args_list, [call(*mill._QUANTITY_MIN), call(*_START_BUTTON)])
        task.ocr.assert_not_called()
        task._retry_materials.assert_not_called()

    def test_max_start_confirms_new_occupied_rows_without_reading_quantity(self):
        task = self.task
        task._find_recipe = Mock(return_value=Box(510, 250, 22, 22))
        task._select_recipe = Mock(return_value=True)
        task._retry_materials = Mock()
        task._detail_matches = Mock(return_value=True)
        task._queue = Mock(side_effect=[EMPTY, (Slot.BUSY, Slot.READY, *EMPTY[2:])])
        self.assertEqual(task.produce_recipe("product_salt", 4, use_max=True), 2)
        self.assertIn(call(*mill._QUANTITY_MAX), task.click.call_args_list)
        self.assertEqual(task.click.call_args_list[-1], call(*_START_BUTTON))
        self.assertNotIn(call(*mill._INGREDIENT), task.click.call_args_list)
        task.ocr.assert_not_called()
        task._retry_materials.assert_not_called()

    def test_current_quality_starts_once_before_trying_alternatives_on_an_unchanged_queue(self):
        task = self.task
        task._find_recipe = Mock(return_value=Box(510, 250, 22, 22))
        task._select_recipe = Mock(return_value=True)
        task._detail_matches = Mock(return_value=True)
        task._queue = Mock(return_value=EMPTY)
        task.loop.return_value = [self.frame] * 3
        events = Mock()
        task._retry_materials = Mock(return_value=2)
        events.attach_mock(task.click, "click")
        events.attach_mock(task._retry_materials, "retry")

        self.assertEqual(task.produce_recipe("product_wheat_flour", 4, use_max=False), 2)
        self.assertEqual(
            events.mock_calls,
            [
                call.click(*mill._QUANTITY_MIN),
                call.click(*_START_BUTTON),
                call.retry("product_wheat_flour", {0, 1, 2, 3}, False),
            ],
        )

    def test_completed_old_slot_is_not_new_production(self):
        task = self.task
        task._detail_matches = Mock(return_value=True)
        task.loop.return_value = [self.frame, self.frame]
        task._queue = Mock(side_effect=[(Slot.BUSY, *EMPTY[1:]), (Slot.READY, *EMPTY[1:])])

        self.assertIsNone(task._start_production("product_salt", {1, 2, 3}))
        task.click.assert_called_once_with(*_START_BUTTON)

    def test_enqueue_requires_a_stable_unchanged_queue_before_retrying(self):
        task = self.task
        task._detail_matches = Mock(return_value=True)
        for snapshots in ([EMPTY, EMPTY, None], [EMPTY, None, EMPTY]):
            with self.subTest(snapshots=snapshots):
                task.loop.return_value = [self.frame] * len(snapshots)
                task._queue = Mock(side_effect=snapshots)
                with self.assertRaises(mill.MillQueueUnconfirmedError):
                    task._start_production("product_salt", {0, 1, 2, 3})

    def test_old_slot_disappearing_makes_submission_ambiguous(self):
        task = self.task
        task._detail_matches = Mock(return_value=True)
        task._queue = Mock(return_value=(Slot.IDLE, Slot.BUSY, Slot.BUSY, Slot.IDLE))

        with self.assertRaises(mill.MillQueueUnconfirmedError):
            task._start_production("product_salt", {1, 2, 3})

    def test_unrecognized_material_popup_does_not_confirm_the_default_quality(self):
        with self.assertRaises(RuntimeError):
            self.task._open_material_picker("product_wheat_flour")
        self.task.send_key.assert_not_called()
        self.task.click.assert_called_once_with(*mill._INGREDIENT)

    def test_material_ranking_prioritizes_known_stock_and_skips_shortages(self):
        task = self.task
        choices = [(658, 490), (805, 490), (953, 490), (1101, 490), (1248, 490)]
        task._slot_selected = Mock(side_effect=lambda frame, x, y: x == choices[0][0])
        task._words = Mock(
            return_value=[
                Box(choices[index][0] - 10, 480, 20, 20, name=stock)
                for index, stock in ((0, "30"), (1, "1/3"), (3, "7"), (4, "3/3"))
            ]
        )
        for prefer_high, expected in ((False, [3, 4, 2]), (True, [4, 3, 2])):
            with self.subTest(prefer_high=prefer_high):
                task.config["优先高品质食材"] = prefer_high
                self.assertEqual(task._rank_material_choices(self.frame, choices, 3), expected)

    def test_unreadable_stock_falls_back_to_actual_quality_positions(self):
        task = self.task
        task._words = Mock(return_value=[])
        for choices, selected_index in (
            ([(878, 490), (1026, 490)], 0),
            ([(658, 490), (805, 490), (953, 490), (1101, 490), (1248, 490)], 2),
        ):
            task._slot_selected = Mock(side_effect=lambda frame, x, y: x == choices[selected_index][0])
            for prefer_high in (False, True):
                with self.subTest(count=len(choices), prefer_high=prefer_high):
                    task.config["优先高品质食材"] = prefer_high
                    expected = [i for i in range(len(choices)) if i != selected_index]
                    if prefer_high:
                        expected.reverse()
                    self.assertEqual(task._rank_material_choices(self.frame, choices, None), expected)

    def test_retry_recovers_the_unit_cost_only_in_the_ingredient_detail(self):
        task = self.task
        task._wait_queue = Mock(return_value=EMPTY)
        task._wait_material_recipe = Mock(return_value=self.frame)
        choices = [(878, 490), (1026, 490)]
        task._open_material_picker = Mock(return_value=(self.frame, choices))
        task._rank_material_choices = Mock(return_value=[])
        task._close_picker = Mock()
        for text, cost in (("60913", 3), ("609l3", 3), ("609|3", 3), ("１.５万１３", 3), ("15/2", 2), ("23", None)):
            with self.subTest(text=text):
                task._words = Mock(return_value=[Box(0, 0, 10, 10, name=text)])
                self.assertIsNone(task._retry_materials("product_wheat_flour", {0, 1, 2, 3}, True))
                task._rank_material_choices.assert_called_with(self.frame, choices, cost)
        self.assertIsNone(mill._amounts("60913"))
        self.assertEqual(mill._material_stock_rank("113", 3), 0)

    def test_retry_tries_every_unreadable_alternative_once(self):
        task = self.task
        key = "product_wheat_flour"
        before = {0, 1, 2, 3}
        choices = [(658, 490), (805, 490), (953, 490), (1101, 490), (1248, 490)]
        task._wait_material_recipe = Mock(return_value=self.frame)
        task._open_material_picker = Mock(return_value=(self.frame, choices))
        task._slot_selected = Mock(side_effect=lambda frame, x, y: x == choices[2][0])
        task._confirm_material_choice = Mock(return_value=self.frame)
        task._wait_queue = Mock(return_value=EMPTY)
        task._start_production = Mock(return_value=None)

        self.assertIsNone(task._retry_materials(key, before, True))
        alternatives = [choices[index] for index in (0, 1, 3, 4)]
        self.assertEqual(task._confirm_material_choice.call_args_list, [call(key, *choice) for choice in alternatives])
        self.assertEqual(task._open_material_picker.call_count, len(alternatives))
        self.assertEqual(task._start_production.call_args_list, [call(key, before)] * len(alternatives))

    def test_late_enqueue_suppresses_the_alternative_submission(self):
        task = self.task
        key = "product_wheat_flour"
        choices = [(878, 490), (1026, 490)]
        task._wait_material_recipe = Mock(return_value=self.frame)
        task._open_material_picker = Mock(return_value=(self.frame, choices))
        task._slot_selected = Mock(side_effect=lambda frame, x, y: x == choices[0][0])
        task._confirm_material_choice = Mock(return_value=self.frame)
        task._wait_queue = Mock(side_effect=[EMPTY, (Slot.BUSY, *EMPTY[1:])])
        task._start_production = Mock()

        self.assertEqual(task._retry_materials(key, {0, 1, 2, 3}, False), 3)
        task._confirm_material_choice.assert_called_once_with(key, *choices[1])
        task._start_production.assert_not_called()

    def test_late_enqueue_is_recognized_even_if_there_are_no_alternative_materials(self):
        task = self.task
        task._wait_material_recipe = Mock(return_value=self.frame)
        task._open_material_picker = Mock(return_value=(None, []))
        task._wait_queue = Mock(side_effect=[EMPTY, (Slot.READY, *EMPTY[1:])])
        task._start_production = Mock()

        self.assertEqual(task._retry_materials("product_salt", {0, 1, 2, 3}, False), 3)
        task._start_production.assert_not_called()

    def test_unknown_initial_quality_does_not_retry_a_possible_duplicate(self):
        task = self.task
        task._wait_material_recipe = Mock(return_value=self.frame)
        task._wait_queue = Mock(return_value=EMPTY)
        task._open_material_picker = Mock(return_value=(self.frame, [(878, 490), (1026, 490)]))
        task._slot_selected = Mock(return_value=False)
        task._close_picker = Mock()
        task._confirm_material_choice = Mock()

        with self.assertRaises(RuntimeError):
            task._retry_materials("product_wheat_flour", {0, 1, 2, 3}, False)
        task._close_picker.assert_called_once_with()
        task._confirm_material_choice.assert_not_called()

    def test_rotation_advances_only_after_confirmed_starts_and_can_refill(self):
        task = self.task
        task.produce_recipe = Mock(side_effect=lambda key, free: free - 1)
        keys = ["a", "b", "c"]
        self.assertEqual(task._produce(keys, 2), 2)
        self.assertEqual(task._produce(keys, 0), 0)
        self.assertEqual(task._produce(keys, 4), 4)
        self.assertEqual([c.args[0] for c in task.produce_recipe.call_args_list], list("abcabc"))
        self.assertEqual(task.total_started, 6)

    def test_production_uses_actual_remaining_slots_including_a_filled_queue(self):
        task = self.task
        task.produce_recipe = Mock(side_effect=[2, 0])
        self.assertEqual(task._produce(["a", "b"], 4), 2)
        self.assertEqual(task.produce_recipe.call_args_list, [call("a", 4), call("b", 2)])
        self.assertEqual(task.total_started, 2)

    def test_loop_stays_inside_mill_and_does_not_wait_on_newly_emptied_queue(self):
        task = self.task
        task.config.update({"先执行家园每日收菜": False, "循环执行": True})
        task.ui_ensure = Mock(return_value=True)
        task._collect = Mock(side_effect=[(Slot.BUSY,) * 4, EMPTY, EMPTY, EMPTY])
        task._produce = Mock(return_value=0)
        task.process_building()
        self.assertEqual(task._produce.call_count, 2)
        task.ui_ensure.assert_not_called()
        task.send_key.assert_not_called()
        task.loop.assert_not_called()

    def test_missing_mill_does_not_silently_succeed(self):
        task = self.task
        task.config["先执行家园每日收菜"] = False
        task._in_mill.return_value = False
        task.ui_ensure = Mock()
        task.wait_click_feature = Mock()
        task._find_row_buildings = Mock(return_value={})
        task._scroll_to_next_row_at_end = Mock(return_value=True)
        task._mill_found = True
        with self.assertRaisesRegex(RuntimeError, "未在建筑管理中找到磨坊"):
            task.run()
        self.assertEqual(task.ui_ensure.call_args_list[-1], call(page_main))

    def test_stop_propagates_without_cleanup_clicks(self):
        task = self.task
        task._in_mill.return_value = False
        task.get_task_by_class = Mock(side_effect=TaskDisabledException())
        with self.assertRaises(TaskDisabledException):
            task.run()
        task.click.assert_not_called()
        task.send_key.assert_not_called()

    def test_unconfirmed_queue_returns_to_main_and_reads_fresh_slots_on_reentry(self):
        task = self.task
        task.ui_ensure = Mock()
        task.ensure_main = Mock()
        task._claim_home_daily = Mock()
        task._leave_interrupted_mill = Mock()
        task.wait_click_feature = Mock()
        task.wait_until = Mock()
        task._find_row_buildings = Mock(return_value={(1, 0): Box(249, 484, 87, 82)})
        occupied = (Slot.BUSY, *EMPTY[1:])
        task._collect = Mock(side_effect=[EMPTY, occupied, occupied])
        task._produce = Mock(side_effect=[mill.MillQueueUnconfirmedError("unreadable after start"), 0])
        events = Mock()
        events.attach_mock(task.ui_ensure, "navigate")
        events.attach_mock(task.ensure_main, "ensure_main")
        events.attach_mock(task._collect, "collect")
        events.attach_mock(task._produce, "produce")

        task.run()

        keys = [key for _, key in mill.PRODUCTS]
        self.assertEqual(
            events.mock_calls,
            [
                call.navigate(page_home),
                call.navigate(page_home_building),
                call.collect(),
                call.produce(keys, 4),
                call.ensure_main(time_out=30),
                call.navigate(page_home),
                call.navigate(page_home_building),
                call.collect(),
                call.produce(keys, 3),
                call.collect(),
                call.navigate(page_home_building),
                call.navigate(page_main),
            ],
        )
        task._claim_home_daily.assert_called_once_with()
        task._leave_interrupted_mill.assert_called_once_with()

    def test_missing_mill_after_queue_recovery_reports_failure(self):
        task = self.task
        task.config["先执行家园每日收菜"] = False
        task.ui_ensure = Mock()
        task.ensure_main = Mock()
        task._leave_interrupted_mill = Mock()
        task.wait_click_feature = Mock()
        task.wait_until = Mock()
        task._find_row_buildings = Mock(side_effect=[{(1, 0): Box(249, 484, 87, 82)}, {}])
        task._scroll_to_next_row_at_end = Mock(return_value=True)
        task._collect = Mock(side_effect=mill.MillQueueUnconfirmedError("unreadable queue"))

        with self.assertRaisesRegex(RuntimeError, "未在建筑管理中找到磨坊"):
            task.run()

        task._collect.assert_called_once_with()
        task.ensure_main.assert_called_once_with(time_out=30)

    def test_queue_recovery_stops_after_two_retries(self):
        task = self.task
        task.ensure_main = Mock()
        owner = Mock(spec=HomeBuildingTask, logger=Mock())
        failures = [mill.MillQueueUnconfirmedError(str(attempt)) for attempt in range(3)]
        run_once = Mock(side_effect=failures)

        with self.assertRaises(mill.MillQueueUnconfirmedError) as raised:
            task.run_with_queue_recovery(run_once, owner=owner)

        self.assertIs(raised.exception, failures[-1])
        self.assertEqual(run_once.call_count, 3)
        self.assertEqual(owner.ensure_main.call_args_list, [call(time_out=30)] * 2)
        task.ensure_main.assert_not_called()

    def test_queue_recovery_propagates_stop_and_finish(self):
        task = self.task
        task.ensure_main = Mock()
        task._leave_interrupted_mill = Mock()
        for stop in (TaskDisabledException(), FinishedException()):
            with self.subTest(stop=type(stop)):
                task._collect = Mock(side_effect=stop)
                with self.assertRaises(type(stop)):
                    task.run_with_queue_recovery(task.process_building)
                task._collect.assert_called_once_with()
        task.ensure_main.assert_not_called()
        task._leave_interrupted_mill.assert_not_called()

    def test_interrupted_picker_closes_before_daily_claim_and_navigation(self):
        task = self.task
        task._in_picker.side_effect = [True, False]
        task.ui_ensure = Mock(return_value=True)
        task.get_task_by_class = Mock()
        task.wait_click_feature = Mock()
        task._find_row_buildings = Mock(return_value={(1, 0): Box(249, 484, 87, 82)})
        task.wait_until = Mock()
        task._collect = Mock(return_value=EMPTY)
        task._produce = Mock(return_value=0)
        events = Mock()
        events.attach_mock(task.click, "click")
        events.attach_mock(task.send_key, "send_key")
        events.attach_mock(task.get_task_by_class.return_value.claim, "claim")
        events.attach_mock(task.ui_ensure, "navigate")
        task.run()
        self.assertEqual(
            events.mock_calls,
            [
                call.click(*mill._PICKER_CLOSE),
                call.send_key("esc", after_sleep=1),
                call.navigate(page_home_building),
                call.claim(),
                call.navigate(page_home),
                call.navigate(page_home_building),
                call.send_key("esc", after_sleep=1),
                call.navigate(page_home_building),
                call.navigate(page_main),
            ],
        )
