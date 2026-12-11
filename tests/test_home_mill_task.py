import logging
import unittest
from pathlib import Path
from unittest.mock import Mock, call

import cv2
import numpy as np
from ok import Box, TaskDisabledException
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
from src.tasks.onetime.home_mill_task import HomeMillTask, Slot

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

    def test_ocr_isolates_title_from_category_and_stock_and_reads_abbreviated_cost(self):
        source = fixture("home_orders/ja_furnace.jpg", 60, 149)
        for size in ((1280, 720), (1920, 1080), (2560, 1440)):
            with self.subTest(size=size):
                frame = cv2.resize(source, size)
                self.assertEqual(
                    [word.name for word in self.task._words(frame, mill._DETAIL_TITLE)], ["風銅インゴット"]
                )
                self.assertEqual(self.task._ingredient_amounts(frame), (10100, 3))
                self.assertEqual(self.task._quantity(frame), 1)
                self.assertEqual(self.task._queue(frame), EMPTY)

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
        self.assertEqual(task._quantity(frame), 1)
        self.assertEqual(task._ingredient_amounts(frame), (2100, 3))

    def test_completion_banner_without_progress_fraction(self):
        frame = fixture("home_mill/ja_just_finished.jpg", 280, 535)
        words = self.task._words(frame, mill._QUEUE_BOX)
        self.assertTrue(any(self.task._matches("crafted", word.name) for word in words))

    def test_mill_picker_reads_plain_stock_and_skips_insufficient_quality(self):
        frame = fixture("home_mill/ja_picker.jpg", 300, 246)
        task = self.task
        self.assertTrue(task._in_picker(frame))
        closed = fixture("home_mill/ja_mill.jpg", 176, 144)
        task.loop = Mock(side_effect=[[frame], [frame], [frame], [closed]])
        self.assertTrue(task._pick_material("product_wheat_flour", 3))
        self.assertAlmostEqual(task.click.call_args_list[1].args[0], 658, delta=4)
        self.assertEqual(task.click.call_args_list[-1], call(*mill._PICKER_CONFIRM))
        task.click.reset_mock()
        task.config["优先高品质食材"] = True
        task.loop.side_effect = [[frame], [frame], [frame]]
        # 最右侧仅有 16 个。需要 20 个时应选择倒数第二格，未高亮则不能确认。
        with self.assertRaises(RuntimeError):
            task._pick_material("product_wheat_flour", 20)
        self.assertAlmostEqual(task.click.call_args_list[1].args[0], 1100, delta=4)
        self.assertNotIn(call(*mill._PICKER_CONFIRM), task.click.call_args_list)

    def test_picker_uses_real_stock_positions_and_confirms_only_the_highlighted_slot(self):
        frame = fixture("home_orders/ja_material_choice.jpg", 300, 246)
        task = self.task
        self.assertTrue(task._in_picker(frame))
        closed = cv2.imread(str(ROOT / "ok_templates/screenshot_20261127_222930.png"))
        task._in_mill = Mock(side_effect=lambda f: f is closed)
        task.loop = Mock(side_effect=[[frame], [frame], [frame], [closed]])
        self.assertTrue(task._pick_material("product_wheat_flour", 3))
        self.assertAlmostEqual(task.click.call_args_list[1].args[0], 878, delta=4)
        self.assertEqual(task.click.call_args_list[-1], call(*mill._PICKER_CONFIRM))
        task.click.reset_mock()
        task.config["优先高品质食材"] = True
        task.loop = Mock(return_value=[frame])
        # 画面仍选中左边，不能替用户确认错误品质。
        with self.assertRaises(RuntimeError):
            task._pick_material("product_wheat_flour", 3)
        self.assertAlmostEqual(task.click.call_args_list[1].args[0], 1026, delta=4)
        self.assertNotIn(call(*mill._PICKER_CONFIRM), task.click.call_args_list)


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

    def test_material_counts_and_unreadable_stock(self):
        self.assertEqual(mill._amounts("１２，３４５ ／ １，０００"), (12345, 1000))
        self.assertEqual(mill._amounts("1.5萬/2"), (15000, 2))
        self.assertEqual(mill._amounts("1.5K", unit_cost=3), (1500, 3))
        self.assertEqual(mill._amounts("2/5", unit_cost=3), (2, 5))
        for invalid in ("", "23", "0/0", "1,2/3", "3/"):
            self.assertIsNone(mill._amounts(invalid))
        task = self.task
        task._find_recipe = Mock(return_value=Box(510, 250, 22, 22))
        task._select_recipe = Mock(return_value=True)
        task._pick_material = Mock(return_value=True)
        task._detail_matches = Mock(return_value=True)
        task._quantity = Mock(return_value=1)
        with self.assertRaises(RuntimeError):
            task.produce_recipe("product_salt", 4)
        task.ocr.return_value = [Box(1260, 390, 40, 22, name="0/1")]
        self.assertFalse(task.produce_recipe("product_salt", 4))
        self.assertNotIn(call(*mill._START_BUTTON), task.click.call_args_list)

    def test_unconfirmed_start_is_not_repeated_or_counted(self):
        task = self.task
        task.config["生产数量取最大"] = False
        task._find_recipe = Mock(return_value=Box(510, 250, 22, 22))
        task._select_recipe = Mock(return_value=True)
        task._pick_material = Mock(return_value=True)
        task._detail_matches = Mock(return_value=True)
        task._ingredient_amounts = Mock(return_value=(20, 1))
        task._quantity = Mock(return_value=1)
        task._queue = Mock(side_effect=[EMPTY, None])
        with self.assertRaises(mill.MillQueueUnconfirmedError):
            task._produce(["product_salt"], 4)
        self.assertEqual(task.click.call_args_list.count(call(*mill._START_BUTTON)), 1)
        self.assertEqual(task.total_started, 0)

    def test_single_unit_start_needs_quantity_one_and_new_occupied_row(self):
        task = self.task
        task.config["生产数量取最大"] = False
        task._find_recipe = Mock(return_value=Box(510, 250, 22, 22))
        task._select_recipe = Mock(return_value=True)
        task._pick_material = Mock(return_value=True)
        task._detail_matches = Mock(return_value=True)
        task._ingredient_amounts = Mock(return_value=(20, 1))
        task._queue = Mock(side_effect=[EMPTY, (Slot.BUSY, *EMPTY[1:])])
        task.ocr.return_value = [Box(1450, 820, 20, 22, name="10")]
        with self.assertRaises(RuntimeError):
            task.produce_recipe("product_salt", 4)
        self.assertNotIn(call(*mill._START_BUTTON), task.click.call_args_list)
        task.ocr.return_value = [Box(1450, 820, 20, 22, name="1")]
        self.assertTrue(task.produce_recipe("product_salt", 4))
        self.assertNotIn(call(*mill._QUANTITY_MAX), task.click.call_args_list)
        self.assertEqual(task.click.call_args_list[-1], call(*mill._START_BUTTON))

    def test_max_preview_requires_updated_quantity_and_matching_material_cost(self):
        task = self.task
        for quantity, stock, expected in (
            (100, (31300, 300), True),
            (5, (16, 15), True),
            (1, (5, 3), True),
            (1, (16, 3), False),
            (5, (16, 3), False),
            (5, (14, 15), False),
            (None, (16, 15), False),
        ):
            with self.subTest(quantity=quantity, stock=stock):
                task._quantity = Mock(return_value=quantity)
                task._ingredient_amounts = Mock(return_value=stock)
                self.assertEqual(task._batch_matches(self.frame, 3, True), expected)

    def test_unrecognized_material_popup_does_not_confirm_the_default_quality(self):
        with self.assertRaises(RuntimeError):
            self.task._pick_material("product_wheat_flour", 3)
        self.task.send_key.assert_not_called()
        self.task.click.assert_called_once_with(*mill._INGREDIENT)

    def test_rotation_advances_only_after_confirmed_starts_and_can_refill(self):
        task = self.task
        task.produce_recipe = Mock(return_value=True)
        keys = ["a", "b", "c"]
        self.assertEqual(task._produce(keys, 2), 2)
        self.assertEqual(task._produce(keys, 0), 0)
        self.assertEqual(task._produce(keys, 4), 4)
        self.assertEqual([c.args[0] for c in task.produce_recipe.call_args_list], list("abcabc"))
        self.assertEqual(task.total_started, 6)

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
