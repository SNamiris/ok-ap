import json
import logging
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import cv2
from ok import Box, og
from ok.feature.FeatureSet import FeatureSet
from ok.ui.qt.tasks import config_form
from ok.util.config import Config
from onnxocr.onnx_paddleocr import ONNXPaddleOcr
from PySide6.QtWidgets import QApplication

from src.config import config
from src.core.config_migration import migrate_config_file_keys, migrate_config_values
from src.core.detector.hit import Hit
from src.data.feature_list import FeatureList
from src.data.lang import get_lang_accessor
from src.data.page import page_main
from src.patches import cascade_dropdown_patch
from src.tasks.onetime import home_kitchen_task as kitchen
from src.tasks.onetime import home_recipe_task as recipes
from src.tasks.onetime.home_kitchen_task import DISHES, HomeKitchenTask
from src.tasks.onetime.home_production_task import _START_BUTTON, Slot

ROOT = Path(__file__).resolve().parents[1]
JUICE = FeatureList.food_tomato_juice
STEW = FeatureList.food_warm_stew
PASTA = FeatureList.food_tomato_pasta


def build_task(task_class=HomeKitchenTask):
    executor = Mock(config=config, locale="zh_CN", pause_start=None, text_fix={}, ocr_po_translation=None)
    executor.method.width, executor.method.height = 1920, 1080
    executor.device_manager.supported_ratio = 16 / 9
    executor.blocked_by_pause.return_value = False
    task = task_class(executor, Mock())
    task.lang = get_lang_accessor("en_US")
    task.config = dict(task.default_config)
    task.tr = lambda message: message
    task.sleep = Mock()
    task.click = Mock()
    task.send_key = Mock()
    task.ui_ensure = Mock()
    task.info_set = Mock()
    task.log_warning = Mock()
    return task


class KitchenScreenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ocr = ONNXPaddleOcr(
            logger=logging.getLogger(__name__), use_angle_cls=False, use_npu=False, use_openvino=True
        )
        # ty: ignore[invalid-argument-type]  ok-script 3.0.23 接受拆分模板。
        cls.features = FeatureSet(debug=False, coco_json=None, **config["template_matching"])
        cls.menu = cv2.imread(str(ROOT / "ok_templates/料理菜单.png"))

    def setUp(self):
        self.task = build_task()
        self.task.executor.ocr_lib.return_value = self.ocr
        self.task.executor.feature_set = self.features

    def test_find_kitchen_on_bottom_row_and_distinguish_cooking_pot(self):
        grid = cv2.imread(str(ROOT / "ok_templates/home_buildings_idle.png"))
        self.task.loop = Mock(return_value=[grid])
        found = self.task._find_row_buildings()
        self.assertEqual([hit.name for hit in found.values()], [FeatureList.home_building_kitchen])
        self.assertFalse(self.task._in_building(grid))
        self.task.next_frame = Mock(return_value=grid)
        self.task.loop = Mock(return_value=[])  # 图标扫描已超时，仍需核对建筑管理页标识。
        fallback = self.task._find_row_buildings()
        x, y = fallback[1, 2].center()
        self.assertTrue(939 <= x < 1060 and 760 <= y < 876)
        pot = cv2.imread(str(ROOT / "ok_templates/screenshot_20260920_201332.png"))
        self.assertFalse(self.task._in_building(pot))

    def test_real_menu_at_multiple_scales(self):
        task = self.task
        assert self.menu is not None
        for width in (1280, 1920, 2560, 3840):
            with self.subTest(width=width):
                height = width * 9 // 16
                task.executor.method.width, task.executor.method.height = width, height
                frame = cv2.resize(self.menu, (width, height))
                self.assertTrue(task._in_building(frame))
                self.assertEqual(task._queue(frame), (Slot.BUSY,) * 4)
                self.assertIs(task._quality(frame), False)
                self.assertTrue(task._tab_active(frame, kitchen._ALL))
                self.assertFalse(task._tab_active(frame, kitchen._RECENT))
                self.assertFalse(task._detail_matches(frame, JUICE))
                for dish in DISHES:
                    hits = task.find_feature(dish, box=task.box_of_screen(*recipes._GRID), frame=frame, threshold=0.78)
                    self.assertEqual(len(hits), 1, dish)
                    expected = self.features.get_box_by_name(frame, dish)
                    self.assertAlmostEqual(hits[0].x, expected.x, delta=2)
                    self.assertAlmostEqual(hits[0].y, expected.y, delta=2)

    def test_countdown_confirms_busy_slot_when_ocr_loses_the_slash(self):
        # 4K 出错帧：放大后第一格 0/3 读成 013，第二批已在等待，后两格仍空闲。
        assert self.menu is not None
        progress = [
            Box(596, 1138, 88, 56, name="013"),
            Box(601, 1337, 105, 57, name="0/31"),
            Box(600, 1400, 194, 53, name="等待中"),
            Box(612, 1564, 144, 53, name="空闲中"),
            Box(619, 1762, 144, 53, name="空闲中"),
        ]
        self.task._words = Mock(return_value=progress)
        self.assertIsNone(self.task._queue(self.menu))
        timer = Box(590, 1202, 256, 50, name="01分08秒")
        progress.append(timer)
        for text in ("01分08秒", "©01分07秒"):
            timer.name = text
            self.assertEqual(self.task._queue(self.menu), (Slot.BUSY, Slot.BUSY, Slot.IDLE, Slot.IDLE))
        progress.append(Box(612, 1170, 144, 53, name="空闲中"))
        self.assertIsNone(self.task._queue(self.menu))

    def test_title_prefixes_and_unambiguous_quality(self):
        for dish, label in DISHES.items():
            name = label.split(" · ")[1]
            self.task._words = Mock(return_value=[Box(0, 0, 160, 28, name=f"卓越{name}")])
            self.assertTrue(self.task._detail_matches(self.menu, dish))
        self.task._words = Mock(return_value=[Box(0, 0, 160, 28, name="優先高品質食材")])
        self.assertIs(self.task._quality(self.menu), True)
        self.task._words.return_value.append(Box(0, 0, 160, 28, name="优先低品质食材"))
        self.assertIsNone(self.task._quality(self.menu))
        self.task._words.return_value = []
        self.assertIsNone(self.task._quality(self.menu))


class KitchenFlowTests(unittest.TestCase):
    def setUp(self):
        self.task = task = build_task()
        self.frame = object()
        task.next_frame = Mock(return_value=self.frame)
        task.loop = Mock(return_value=[self.frame, self.frame])
        task._in_building = Mock(return_value=True)
        task._detail_matches = Mock(return_value=True)
        self.enterContext(patch.object(recipes, "is_workshop", return_value=True))
        task.config["料理队列"] = [JUICE.value]
        task._select_recipe = Mock(return_value=True)
        self.high = True
        self.free = 4
        self.submissions = []
        self.outcomes = iter([True])

        def click(*pos):
            if pos == kitchen._TOGGLE:
                self.high = not self.high
            elif pos == _START_BUTTON:
                self.submissions.append((task._select_recipe.call_args.args[0], self.high))
                if next(self.outcomes):
                    self.free -= 1

        task.click.side_effect = click
        task._quality = Mock(side_effect=lambda frame: self.high)
        task._queue = Mock(side_effect=lambda frame, **kw: (Slot.BUSY,) * (4 - self.free) + (Slot.IDLE,) * self.free)

    def test_two_failures_then_next_dish_and_stop_at_last_free_slot(self):
        self.free = 1
        self.outcomes = iter([False, False, True])
        self.task.config["料理队列"] = [JUICE.value, STEW.value, PASTA.value]
        self.task.run()
        self.assertEqual(self.submissions, [(JUICE, True)] * 2 + [(STEW, True)])
        self.assertEqual(self.task._select_recipe.call_args_list, [call(JUICE), call(STEW)])
        cycle = [call(*kitchen._TOGGLE), call(*kitchen._TOGGLE), call(*kitchen._MAX), call(*_START_BUTTON)]
        self.assertEqual(self.task.click.call_args_list, cycle * 3)
        self.task.log_warning.assert_called_once()
        self.task.info_set.assert_called_with("已排产", 1)
        self.task.ui_ensure.assert_called_once_with(page_main)

    def test_preference_is_aligned_before_double_toggle_in_both_directions(self):
        for prefer in (False, True):
            with self.subTest(prefer=prefer):
                self.free = 1
                self.high = not prefer
                self.task.config["料理队列"] = [f"{JUICE.value}:{'high' if prefer else 'low'}"]
                self.outcomes = iter([False, True])
                self.task.click.reset_mock()
                self.task.run()
                self.assertEqual(self.submissions[-2:], [(JUICE, prefer)] * 2)
                self.assertEqual(self.task.click.call_args_list.count(call(*kitchen._TOGGLE)), 5)
                self.assertEqual(self.task.click.call_args_list.count(call(*kitchen._MAX)), 2)

    def test_first_dish_fills_all_slots_without_reselecting_and_refreshes_every_batch(self):
        self.task.config["料理队列"] = [STEW.value, JUICE.value]
        self.outcomes = iter([True] * 4)
        self.task.run()
        self.assertEqual(self.submissions, [(STEW, True)] * 4)
        self.task._select_recipe.assert_called_once_with(STEW)
        cycle = [call(*kitchen._TOGGLE), call(*kitchen._TOGGLE), call(*kitchen._MAX), call(*_START_BUTTON)]
        self.assertEqual(self.task.click.call_args_list, cycle * 4)
        self.task.info_set.assert_called_with("已排产", 4)
        self.task.log_warning.assert_not_called()

    def test_success_resets_failures_and_next_dish_starts_only_after_two_more_failures(self):
        self.task.config["料理队列"] = [f"{STEW.value}:low", f"{JUICE.value}:high"]
        self.outcomes = iter([True, False, True, False, False, True, True])
        self.task.run()
        self.assertEqual(self.submissions, [(STEW, False)] * 5 + [(JUICE, True)] * 2)
        self.assertEqual(self.task._select_recipe.call_args_list, [call(STEW), call(JUICE)])
        self.task.info_set.assert_called_with("已排产", 4)

    def test_duplicate_dish_can_use_low_quality_only_after_high_failed_twice(self):
        self.free = 2
        self.task.config["料理队列"] = [f"{STEW.value}:high", f"{STEW.value}:low"]
        self.outcomes = iter([True, False, False, True])
        self.task.run()
        self.assertEqual(self.submissions, [(STEW, True)] * 3 + [(STEW, False)])
        self.assertEqual(self.task.click.call_args_list.count(call(*kitchen._TOGGLE)), 9)
        self.task.info_set.assert_called_with("已排产", 2)

    def test_reselects_same_dish_if_recent_reordered_after_start(self):
        self.free = 2
        self.task.config["料理队列"] = [STEW.value, JUICE.value]
        self.outcomes = iter([True, True])
        self.task.next_frame.side_effect = [self.frame, None]
        self.task._in_building.side_effect = lambda frame: frame is not None
        self.task.run()
        self.assertEqual(self.task._select_recipe.call_args_list, [call(STEW), call(STEW)])
        self.assertEqual(self.submissions, [(STEW, True)] * 2)

    def test_queue_does_not_wrap_after_last_dish_fails_with_empty_slots(self):
        self.task.config["料理队列"] = [STEW.value, JUICE.value]
        self.outcomes = iter([True, False, False, False, False])
        self.task.run()
        self.assertEqual(self.submissions, [(STEW, True)] * 3 + [(JUICE, True)] * 2)
        self.assertEqual(self.free, 3)

    def test_no_production_when_full_or_not_configured(self):
        self.free = 0
        self.task.run()
        self.task._select_recipe.assert_not_called()
        self.task.click.assert_not_called()
        self.task.next_frame.reset_mock()
        for queue in ([], [""], [JUICE.value, "missing"], [f"{STEW.value}:invalid"]):
            self.task.config["料理队列"] = queue
            with self.assertRaises(ValueError):
                self.task.run()
        self.task.next_frame.assert_not_called()

    def test_missed_toggle_never_clicks_max_or_start(self):
        self.task.click.side_effect = None
        self.task.run()
        self.assertEqual(self.task.click.call_args_list, [call(*kitchen._TOGGLE)] * 2)

    def test_wrong_preference_or_recipe_after_max_cannot_start(self):
        for change in ("quality", "dish"):
            with self.subTest(change=change):
                self.task._detail_matches.return_value = True
                self.task.click.reset_mock()

                def click(*pos):
                    if pos == kitchen._TOGGLE:
                        self.high = not self.high
                    elif pos == kitchen._MAX:
                        if change == "quality":
                            self.high = False
                        else:
                            self.task._detail_matches.return_value = False

                self.task.click.side_effect = click
                self.task.run()
                self.assertIn(call(*kitchen._MAX), self.task.click.call_args_list)
                self.assertNotIn(call(*_START_BUTTON), self.task.click.call_args_list)

    def test_delayed_first_submission_does_not_send_a_second(self):
        self.free = 1
        self.outcomes = iter([False])
        initial = self.task.click.side_effect

        def click(*pos):
            initial(*pos)
            if pos == kitchen._MAX and self.submissions:
                self.free = 0

        self.task.click.side_effect = click
        self.task.run()
        self.assertEqual(self.submissions, [(JUICE, True)])
        self.task.info_set.assert_called_with("已排产", 1)

    def test_bad_enlarged_read_returns_to_original_scale_without_resubmitting(self):
        self.task.click.side_effect = None
        self.task.loop.return_value = [self.frame] * 3
        self.task._queue.side_effect = [None, None, (Slot.BUSY, Slot.BUSY, Slot.IDLE, Slot.IDLE)]
        self.assertEqual(self.task._start_production(None, {1, 2, 3}), 2)
        self.assertEqual([c.kwargs["enlarge"] for c in self.task._queue.call_args_list], [False, True, False])
        self.task.click.assert_called_once_with(*_START_BUTTON)

    def test_unreadable_slots_after_submission_stop_without_retry(self):
        self.task._queue.side_effect = lambda *a, **kw: None if self.submissions else (Slot.IDLE,) * 4
        with self.assertRaisesRegex(RuntimeError, "工位"):
            self.task.run()
        self.assertEqual(len(self.submissions), 1)

    def test_missing_recipe_skips_to_next(self):
        self.free = 1
        self.task.config["料理队列"] = [PASTA.value, STEW.value]
        self.task._select_recipe.side_effect = [False, True]
        self.task.run()
        self.assertEqual(self.submissions, [(STEW, True)])

    def test_recent_first_then_scroll_all_only_on_miss(self):
        task = self.task
        task._open_tab = Mock()
        task.scroll_relative = Mock()
        card = Box(660, 416, 64, 50)
        task.find_one = Mock(return_value=card)
        task.detect_with_scroll = Mock()
        self.assertTrue(HomeKitchenTask._select_recipe(task, STEW))
        task._open_tab.assert_called_once_with(kitchen._RECENT)
        task.detect_with_scroll.assert_not_called()
        task._open_tab.reset_mock()
        task.find_one.return_value = None
        task.detect_with_scroll.side_effect = [None, Hit.from_box(card)]
        self.assertTrue(HomeKitchenTask._select_recipe(task, STEW))
        self.assertEqual(task._open_tab.call_args_list, [call(kitchen._RECENT), call(kitchen._ALL)])
        self.assertEqual(task.detect_with_scroll.call_count, 2)
        task.click.assert_called_with(*card.center())


class KitchenSettingsTests(unittest.TestCase):
    def test_legacy_quality_is_migrated_once_without_changing_row_order(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(Config, "config_folder", str(folder)))
        path = folder / "HomeKitchenTask.json"
        for high in (False, True):
            with self.subTest(high=high):
                legacy = {"优先高品质食材": high, "料理队列": [JUICE.value, "", STEW.value, JUICE.value]}
                path.write_text(json.dumps(legacy), encoding="utf-8")
                migrate_config_file_keys("HomeKitchenTask", getattr(HomeKitchenTask, "config_key_migrations", {}))
                migrate_config_values("HomeKitchenTask", HomeKitchenTask.config_value_migrations)
                quality = "high" if high else "low"
                expected = [f"{JUICE.value}:{quality}", "", f"{STEW.value}:{quality}", f"{JUICE.value}:{quality}"]
                self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["料理队列"], expected)
                task = HomeKitchenTask(Mock(), Mock())
                task.load_config()
                self.assertEqual(task.config["料理队列"], expected)
                self.assertNotIn("优先高品质食材", task.config)

    def test_registered_beside_mill_and_queue_persists(self):
        tasks = [entry[1] for entry in config["onetime_tasks"]]
        self.assertEqual(tasks[tasks.index("HomeMillTask") + 1], "HomeKitchenTask")
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        self.enterContext(patch.object(og, "app", SimpleNamespace(tr=str)))
        self.enterContext(patch.object(Config, "config_folder", self.enterContext(TemporaryDirectory())))
        self.enterContext(patch.object(config_form, "config_editor", config_form.config_editor))
        self.enterContext(patch.object(cascade_dropdown_patch, "_PATCH_INSTALLED", False))
        cascade_dropdown_patch.install_cascade_dropdown_patch()
        task = HomeKitchenTask(Mock(), og.app)
        task.load_config()
        form = config_form.ConfigForm(task, task.config, task.default_config, task.config_description, task.config_type)
        self.addCleanup(form.close)
        form.show()
        app.processEvents()
        editor = form.config_widget_by_key["料理队列"]
        self.assertNotIn("优先高品质食材", form.config_widget_by_key)
        first = editor.rows.itemAt(0).widget()
        self.assertEqual(first.combo.count(), 8)
        self.assertEqual(first.combo.placeholderText(), "选择料理")
        self.assertEqual(first.combo.currentIndex(), -1)
        self.assertFalse(first.quality.isEnabled())
        first.combo.setCurrentIndex(first.combo.findData(JUICE.value))
        self.assertTrue(first.quality.isEnabled())
        self.assertEqual(first.quality.currentData(), "high")
        first.quality.setCurrentIndex(first.quality.findData("low"))
        self.assertEqual(task.config["料理队列"], [f"{JUICE.value}:low"])
        editor.add_button.click()
        second = editor.rows.itemAt(1).widget()
        second.combo.setCurrentIndex(second.combo.findData(STEW.value))
        self.assertEqual(second.quality.currentData(), "high")
        second.up.click()
        self.assertEqual(task.config["料理队列"], [f"{STEW.value}:high", f"{JUICE.value}:low"])
        self.assertEqual(first.quality.currentData(), "high")
        self.assertEqual(second.quality.currentData(), "low")
        editor.add_button.click()
        third = editor.rows.itemAt(2).widget()
        third.combo.setCurrentIndex(third.combo.findData(STEW.value))
        third.quality.setCurrentIndex(third.quality.findData("low"))
        second.remove.click()
        self.assertEqual(first.quality.currentData(), "high")
        self.assertEqual(second.quality.currentData(), "low")
        again = HomeKitchenTask(Mock(), og.app)
        again.load_config()
        self.assertEqual(again.config["料理队列"], [f"{STEW.value}:high", f"{STEW.value}:low"])
        self.assertNotIn("优先高品质食材", again.config)
        form.reset_clicked()
        self.assertEqual(task.config["料理队列"], [])
        self.assertEqual(first.quality.currentData(), "high")
        self.assertFalse(first.quality.isEnabled())
