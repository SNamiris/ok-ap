import logging
import unittest
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
from ok import og
from ok.feature.FeatureSet import FeatureSet
from ok.ui.qt.tasks import config_form
from ok.util.config import Config
from onnxocr.onnx_paddleocr import ONNXPaddleOcr
from PySide6.QtWidgets import QApplication

from src.config import config
from src.data.feature_list import FeatureList
from src.data.page import page_main
from src.patches import cascade_dropdown_patch
from src.tasks.onetime.home_production_task import _START_BUTTON, Slot
from src.tasks.onetime.home_recipe_task import _GRID, RecipeChoice
from src.tasks.onetime.home_workshop_task import _GOODS_TAB, GOODS, HomeWorkshopTask
from tests.test_home_kitchen_task import ROOT, build_task

SOFT = FeatureList.goods_softwood_plank
HARD = FeatureList.goods_hardwood_plank
WINDOW = FeatureList.goods_stained_glass


class WorkshopScreenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ocr = ONNXPaddleOcr(
            logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True
        )
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 接受拆分模板。
        cls.features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        top = cv2.imread(str(ROOT / "ok_templates/home_workshop_goods_top.png"))
        bottom = cv2.imread(str(ROOT / "ok_templates/home_workshop_goods_bottom.png"))
        assert top is not None and bottom is not None
        cls.top, cls.bottom = top, bottom

    def setUp(self):
        self.task = build_task(HomeWorkshopTask)
        self.task.executor.ocr_lib.return_value = self.ocr
        self.task.executor.feature_set = self.features

    def test_building_icon_and_name_fallback(self):
        task = self.task
        grid = cv2.imread(str(ROOT / "ok_templates/home_buildings_idle.png"))
        task.loop = Mock(return_value=[grid])
        self.assertEqual([b.name for b in task._find_row_buildings().values()], [FeatureList.home_building_workshop])
        task.loop = Mock(return_value=[])
        task.next_frame = Mock(return_value=grid)
        (station,) = task._find_row_buildings().values()
        x, y = station.center()
        self.assertTrue(935 <= x < 1065 and 457 <= y < 566)
        self.assertFalse(task._in_building(grid))
        kitchen = cv2.imread(str(ROOT / "ok_templates/料理菜单.png"))
        self.assertFalse(task._in_building(kitchen))
        self.assertFalse(task._tab_active(kitchen, _GOODS_TAB))

    def test_all_cards_both_scroll_positions_and_selected_titles(self):
        task = self.task
        keys = list(GOODS)
        self.assertEqual(len(keys), 24)
        for width in (1280, 1920, 2560, 3840):
            height = width * 9 // 16
            task.executor.method.width, task.executor.method.height = width, height
            grid = task.box_of_screen(*_GRID)
            for source, selected, visible in ((self.top, SOFT, keys[:20]), (self.bottom, WINDOW, keys[5:])):
                with self.subTest(width=width, selected=selected):
                    frame = cv2.resize(source, (width, height))
                    self.assertTrue(task._queue_visible(frame, selected))
                    self.assertTrue(task._choice_ready(frame, RecipeChoice(selected)))
                    self.assertFalse(task._detail_matches(frame, HARD))
                    self.assertEqual(task._queue(frame), (Slot.BUSY,) * 4)
                    for key in keys:
                        hit = task.find_one(key, frame=frame, box=grid, threshold=task._card_threshold(key))
                        if key not in visible:
                            self.assertIsNone(hit, key)
                            continue
                        self.assertIsNotNone(hit, key)
                        row, col = divmod(visible.index(key), 5)
                        x, y = hit.center()
                        self.assertAlmostEqual(x / width, (1178 + 254 * col) / 3840, delta=0.007, msg=key)
                        first_row = 648 if selected == SOFT else 713
                        self.assertAlmostEqual(y / height, (first_row + 311 * row) / 2160, delta=0.01, msg=key)

    def test_scroll_to_last_row_and_back_without_confusing_the_boards(self):
        task = self.task
        top = cv2.resize(self.top, (1920, 1080))
        bottom = cv2.resize(self.bottom, (1920, 1080))
        task.next_frame = Mock(return_value=top)
        task.loop = Mock(side_effect=lambda *a, **kw: [task.next_frame()])

        def scroll(x, y, count, **kwargs):
            task.next_frame.return_value = top if count > 0 else bottom

        task.scroll_relative = Mock(side_effect=scroll)
        task.scroll = Mock(side_effect=scroll)
        self.assertTrue(task._select_recipe(WINDOW))
        task.scroll.assert_called_once()
        self.assertTrue(task._select_recipe(SOFT))
        self.assertEqual(task.scroll_relative.call_count, 2)
        self.assertEqual(task.click.call_args_list[::2], [call(*_GOODS_TAB)] * 2)
        self.assertNotIn(call(*_START_BUTTON), task.click.call_args_list)

    def test_real_full_queue_only_returns_to_main(self):
        task = self.task
        frame = cv2.resize(self.top, (1920, 1080))
        task.config["商品队列"] = [SOFT.value]
        task.next_frame = Mock(return_value=frame)
        task.loop = Mock(return_value=[frame])
        task.run()
        task.click.assert_not_called()
        task.ui_ensure.assert_called_once_with(page_main)


class WorkshopFlowTests(unittest.TestCase):
    def setUp(self):
        self.task = task = build_task(HomeWorkshopTask)
        task.config["商品队列"] = [HARD.value, WINDOW.value]
        task.next_frame = Mock(return_value=object())
        task.loop = Mock(return_value=[object(), object()])
        task._in_building = Mock(return_value=True)
        task._tab_active = Mock(return_value=True)
        task._text_matches = Mock(return_value=True)
        task._select_recipe = Mock(return_value=True)
        self.enterContext(patch("src.tasks.onetime.home_recipe_task.is_workshop", return_value=True))
        self.slots = [Slot.BUSY, Slot.IDLE, Slot.IDLE, Slot.IDLE]
        task._queue = Mock(side_effect=lambda *a, **kw: tuple(self.slots))
        self.outcomes = iter([True] * 3)
        self.sent = []

        def click(*pos):
            if pos == _START_BUTTON:
                self.sent.append(task._select_recipe.call_args.args[0])
                if next(self.outcomes):
                    self.slots[self.slots.index(Slot.IDLE)] = Slot.BUSY

        task.click.side_effect = click

    def test_collect_and_repeat_max_then_fall_back_after_two_failed_attempts(self):
        self.outcomes = iter([True, False, False, True, True])
        self.task._queue.side_effect = lambda *a, **kw: (
            tuple(self.slots) if self.task.click.called else (Slot.READY, Slot.BUSY, Slot.IDLE, Slot.IDLE)
        )
        self.task.run()
        self.assertEqual(self.sent, [HARD, HARD, HARD, WINDOW, WINDOW])
        self.assertEqual(self.task._select_recipe.call_args_list, [call(HARD), call(WINDOW)])
        self.assertEqual(self.task.click.call_args_list[0], call(0.132, 0.553))
        batch = [call(*self.task.MAX_BUTTON), call(*_START_BUTTON)]
        self.assertEqual(self.task.click.call_args_list[1:], batch * 5)
        self.task.info_set.assert_called_with("已排产", 3)

    def test_missing_recipe_and_exhausted_queue_do_not_loop(self):
        self.task._select_recipe.side_effect = [False, True]
        self.outcomes = iter([False, False])
        self.task.run()
        self.assertEqual(self.sent, [WINDOW, WINDOW])
        self.assertEqual(self.task.log_warning.call_count, 2)

    def test_wrong_title_or_tab_after_max_cannot_start(self):
        for check in (self.task._text_matches, self.task._tab_active):
            with self.subTest(check=check):
                self.task.config["商品队列"] = [HARD.value]
                self.task.click.reset_mock()
                check.side_effect = lambda *a, **kw: not self.task.click.called
                self.task.run()
                self.task.click.assert_called_once_with(*self.task.MAX_BUTTON)
                check.side_effect = None
        self.assertEqual(self.sent, [])

    def test_late_confirmation_prevents_resubmission(self):
        self.slots = [Slot.BUSY] * 3 + [Slot.IDLE]
        self.outcomes = iter([False])
        send = self.task.click.side_effect

        def click(*pos):
            send(*pos)
            if pos == self.task.MAX_BUTTON and self.sent:
                self.slots[-1] = Slot.BUSY

        self.task.click.side_effect = click
        self.task.run()
        self.assertEqual(self.sent, [HARD])
        self.task.info_set.assert_called_with("已排产", 1)

    def test_unreadable_queue_after_start_never_resubmits(self):
        self.task._queue.side_effect = lambda *a, **kw: None if self.sent else tuple(self.slots)
        with self.assertRaisesRegex(RuntimeError, "工作室工位"):
            self.task.run()
        self.assertEqual(self.sent, [HARD])

    def test_invalid_queue_fails_before_input(self):
        for values in ([], [""], [SOFT.value, "missing"], [HARD.value + ":high"], [None], "invalid"):
            with self.subTest(values=values):
                self.task.config["商品队列"] = values
                with self.assertRaises(ValueError):
                    self.task.run()
        self.task.next_frame.assert_not_called()
        self.task.click.assert_not_called()


class WorkshopSettingsTests(unittest.TestCase):
    def test_registered_goods_queue_can_reorder_persist_and_reset(self):
        tasks = [entry[1] for entry in config["onetime_tasks"]]
        self.assertEqual(tasks[tasks.index("HomeKitchenTask") + 1], "HomeWorkshopTask")
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        self.enterContext(patch.object(og, "app", SimpleNamespace(tr=str)))
        self.enterContext(patch.object(Config, "config_folder", self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.object(config_form, "config_editor", config_form.config_editor))
        self.enterContext(patch.object(cascade_dropdown_patch, "_PATCH_INSTALLED", False))
        cascade_dropdown_patch.install_cascade_dropdown_patch()
        task = HomeWorkshopTask(Mock(), og.app)
        task.load_config()
        form = config_form.ConfigForm(task, task.config, task.default_config, task.config_description, task.config_type)
        self.addCleanup(form.close)
        form.show()
        app.processEvents()
        editor = form.config_widget_by_key["商品队列"]
        first = editor.rows.itemAt(0).widget()
        self.assertIsNone(first.quality)
        self.assertEqual(first.combo.count(), 24)
        self.assertEqual(first.combo.placeholderText(), "选择商品")
        first.combo.setCurrentIndex(first.combo.findData(SOFT.value))
        editor.add_button.click()
        second = editor.rows.itemAt(1).widget()
        second.combo.setCurrentIndex(second.combo.findData(WINDOW.value))
        second.up.click()
        again = HomeWorkshopTask(Mock(), og.app)
        again.load_config()
        self.assertEqual(again.config["商品队列"], [WINDOW.value, SOFT.value])
        second.remove.click()
        self.assertEqual(task.config["商品队列"], [WINDOW.value])
        form.reset_clicked()
        self.assertEqual(task.config["商品队列"], [])
