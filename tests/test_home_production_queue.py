import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import Mock, call, patch

import cv2
import numpy as np
from ok.ui.qt.tasks import config_form
from ok.ui.qt.tasks.tasks_page import TaskDetail
from ok.util.config import Config
from PySide6.QtWidgets import QApplication, QMenu, QSpinBox

from src.config import config
from src.data.feature_list import FeatureList
from src.data.home_products import (
    BUILDINGS,
    CONTINUOUS,
    COOKING_POT,
    COOKING_SHOP,
    ELEMENTAL_KILN,
    FURNACE,
    HOME_PRODUCTS,
    MAX_REQUESTED_QUANTITY,
    MILL,
    MODE_KEY,
    ONCE,
    QUEUE_KEY,
    SMELTERY,
    TARGET,
    WORKBENCH,
    WORKSHOP,
    empty_production_row,
)
from src.data.lang import get_lang_accessor
from src.gui import production_queue_editor
from src.patches import cascade_dropdown_patch
from src.tasks.home_orders.interface import OrderInterface, OrderReadError, QueueSlot
from src.tasks.home_production.interface import (
    QUANTITY_ROW_Y,
    RECIPE_GRID,
)
from src.tasks.home_production.models import ProductionEntry, TrackedSlot
from src.tasks.home_production.navigator import (
    QUEUE_WORDS,
    ObservedQueue,
    ProductionStation,
)
from src.tasks.home_production.scheduler import ProductionScheduler
from src.tasks.onetime.home_production_queue_task import HomeProductionQueueTask
from tests import test_home_order_task as order_fixtures

ORNAMENT = "spirit_horn_ornament"
WORKSHOP_STATION = ProductionStation(WORKSHOP, 19)


class ProductionQueueTests(unittest.TestCase):
    def setUp(self):
        executor = Mock(config=config, locale="zh_CN", pause_start=None, text_fix={}, ocr_po_translation=None)
        self.task = HomeProductionQueueTask(executor, Mock(tr=str))
        self.task.config = {}
        self.task.lang = get_lang_accessor("zh_CN")
        self.task.tr = lambda message: message
        self.info_updates = Mock()
        self.task.info_set = self.info_updates
        self.scheduler = ProductionScheduler(self.task)
        self.task._active_station = WORKSHOP_STATION

    @property
    def queue_config(self):
        return cast("dict[str, list[dict[str, str | int]]]", self.task.config)

    def test_independent_task_catalog_and_row(self):
        self.assertIn(
            ["src.tasks.onetime.home_production_queue_task", "HomeProductionQueueTask"], config["onetime_tasks"]
        )
        self.assertEqual(self.task.default_config[QUEUE_KEY], [])
        self.assertEqual(len(BUILDINGS), 14)
        self.assertEqual(len(HOME_PRODUCTS), 117)
        self.assertEqual(HOME_PRODUCTS["charcoal"].buildings, (FURNACE, SMELTERY))
        self.assertEqual(HOME_PRODUCTS["void_iron_ingot"].buildings, (SMELTERY,))
        self.assertEqual(HOME_PRODUCTS["hardwood"].buildings, (ELEMENTAL_KILN,))
        self.assertEqual(HOME_PRODUCTS["wheat_flour"].buildings, (MILL,))
        self.assertEqual(HOME_PRODUCTS["golden_wheat_bread"].buildings, (COOKING_POT, COOKING_SHOP))
        self.assertEqual(HOME_PRODUCTS["rolled_omelette"].buildings, (COOKING_SHOP,))
        for key, (name, _) in BUILDINGS.items():
            self.assertTrue(self.task._production_match(key, name))
        for key, product in HOME_PRODUCTS.items():
            self.assertTrue(self.task._production_match(key, product.name))
        self.queue_config[QUEUE_KEY] = [{"building": WORKSHOP, "product": ORNAMENT, "quantity": 3}]
        self.assertEqual(self.task._configured_entries(), [ProductionEntry(WORKSHOP, ORNAMENT, 3)])

    def test_blank_and_incompatible_selections(self):
        rows = self.queue_config[QUEUE_KEY] = [empty_production_row()]
        with self.assertRaisesRegex(OrderReadError, "选择建筑"):
            self.task._configured_entries()
        rows[0].update(building=WORKBENCH, product=ORNAMENT)
        with self.assertRaisesRegex(OrderReadError, "选择产品"):
            self.task._configured_entries()
        rows[0].update(product="softwood_board")
        self.assertIsNone(self.task._configured_entries()[0].quantity)
        rows[0].update(quantity=MAX_REQUESTED_QUANTITY)
        self.assertEqual(self.task._configured_entries()[0].quantity, MAX_REQUESTED_QUANTITY)
        rows[0].update(quantity=MAX_REQUESTED_QUANTITY + 1)
        with self.assertRaisesRegex(OrderReadError, "无效"):
            self.task._configured_entries()

    def test_single_pass_skips_full_station_and_dispatches_other_building(self):
        task = self.task
        first = ProductionEntry(WORKSHOP, ORNAMENT, None)
        second = ProductionEntry(WORKBENCH, "softwood_board", None)
        bench = ProductionStation(WORKBENCH, 3)
        task._discover_stations = Mock(return_value={WORKSHOP: [WORKSHOP_STATION], WORKBENCH: [bench]})
        task._open_station = Mock()
        task._open_product = Mock()
        task._has_red_ingredient_count = Mock(return_value=False)
        task.loop = Mock(return_value=[None, None])
        task.sleep = Mock()
        self.scheduler._make_room = Mock(side_effect=[(None, False), (object(), False), (None, False)])
        self.scheduler._enqueue_on_station = Mock(return_value=True)
        self.scheduler.run([first, second])
        self.scheduler._enqueue_on_station.assert_called_once_with(second, bench)
        task.sleep.assert_not_called()

    def test_mill_max_rows_rotate_but_numbers_and_workshop_keep_priority(self):
        mill = ProductionStation(MILL, 14)
        rows = [ProductionEntry(MILL, key, None, quality="low") for key in ("wheat_flour", "tomato_sauce")]
        rows.extend([ProductionEntry(WORKSHOP, ORNAMENT, None), ProductionEntry(MILL, "salt", 3)])
        self.scheduler._schedule_on_station = Mock()
        self.scheduler._pass(rows, {MILL: [mill], WORKSHOP: [WORKSHOP_STATION]})
        calls = self.scheduler._schedule_on_station.call_args_list
        self.assertEqual(
            calls[:4], [call(rows[0], mill), call(rows[1], mill), call(rows[2], WORKSHOP_STATION), call(rows[3], mill)]
        )
        self.assertEqual(calls[4:], [call(rows[0], mill), call(rows[1], mill)] * 3)

    def test_low_quality_row_checks_materials_before_max(self):
        task = self.task
        entry = ProductionEntry(COOKING_SHOP, "tomato_juice", None, quality="low")
        station = ProductionStation(COOKING_SHOP, 12)
        task._open_station = Mock()
        self.scheduler._make_room = Mock(return_value=(object(), False))
        task._open_product = Mock()
        task._refresh_quality = Mock()
        task._has_red_ingredient_count = Mock(return_value=True)
        task._enqueue_batch = Mock()
        self.scheduler._dispatch(entry, [station])
        task._refresh_quality.assert_called_once_with(station, entry.product, "low", task._open_product.return_value)
        task._enqueue_batch.assert_not_called()
        self.assertTrue(entry.out_of_materials)

    def test_pending_click_is_journalled_before_confirmation_and_committed_after(self):
        task = self.task
        entry = ProductionEntry(WORKSHOP, ORNAMENT, 9)
        journal = Mock()
        self.scheduler.progress = journal
        self.scheduler._queues[WORKSHOP_STATION] = []
        self.scheduler._require_station = Mock()
        task._observed_slot = Mock(return_value=(QueueSlot(0.54, 0, 4), 314))
        task.active_time = Mock(side_effect=[0.0, 0.7])

        def wait(check, label):
            self.assertFalse(check(None))
            self.assertTrue(check(None))

        def enqueue(remaining, *, before_start, after_start, **kw):
            self.assertEqual(remaining, 9)
            before_start(4)
            journal.save.assert_called_once_with(pending=[ORNAMENT, 4])
            self.assertEqual(entry.scheduled, 0)
            after_start(4)
            return 4

        task._wait_view = Mock(side_effect=wait)
        task._enqueue_batch = enqueue
        self.scheduler._enqueue_on_station(entry, WORKSHOP_STATION)
        self.assertEqual(journal.save.call_args_list, [call(pending=[ORNAMENT, 4]), call()])
        self.assertEqual(entry.scheduled, 4)

    def test_mill_and_cooking_recipe_details_allow_the_games_quality_in_the_title(self):
        for building, product, title in (
            (MILL, "tomato_sauce", "普通の潤いトマトソース"),
            (COOKING_POT, "golden_wheat_bread", "臻品金麦面包"),
            (COOKING_SHOP, "rolled_omelette", "くるくる卵焼き（上質）"),
        ):
            with self.subTest(product=product):
                station = self.task._active_station = ProductionStation(building, 1)
                self.task._on_building = Mock(return_value=True)
                self.task._text = Mock(return_value=title)
                self.assertTrue(self.task._on_product(None, station, product))

    def test_quality_only_refreshes_for_shortage_or_wrong_preference(self):
        task = self.task
        station = ProductionStation(COOKING_POT, 3)
        task._on_product = Mock(return_value=True)
        task.sleep = Mock()
        task._quality_control = Mock(side_effect=lambda frame: (frame, 0.685, 0.51))
        task._quantity = Mock(side_effect=AssertionError("Quality must leave the quantity alone"))
        for target, opposite in (("high", "low"), ("low", "high")):
            for initial, shortage, changes in (
                (target, False, []),
                (target, True, [opposite, target]),
                (opposite, False, [target]),
            ):
                with self.subTest(target=target, initial=initial, shortage=shortage):
                    task.click = Mock()
                    task._has_red_ingredient_count = Mock(return_value=shortage)
                    task.loop = Mock(side_effect=[[change] for change in changes])
                    result = task._refresh_quality(station, "golden_wheat_bread", target, initial)
                    self.assertEqual(result, target)
                    self.assertEqual(task.click.call_count, len(changes))

    def test_ordinary_recipe_with_red_ingredients_skips_max(self):
        task = self.task
        entry = ProductionEntry(WORKSHOP, ORNAMENT, 10)
        frame = object()
        task._open_station = Mock()
        self.scheduler._make_room = Mock(return_value=(frame, False))
        task._open_product = Mock(return_value=frame)
        task._refresh_quality = Mock()
        task._has_red_ingredient_count = Mock(return_value=True)
        task._enqueue_batch = Mock()

        self.scheduler._schedule_on_station(entry, WORKSHOP_STATION)
        task._open_product.assert_called_once_with(WORKSHOP_STATION, ORNAMENT, frame=frame)
        task._has_red_ingredient_count.assert_called_once_with(frame)
        task._refresh_quality.assert_not_called()
        task._enqueue_batch.assert_not_called()
        self.assertEqual(entry.reason, "原材料不足以再制作 1 件")

    @staticmethod
    def _pick(field, key):
        menu = field.show_menu()
        try:
            next(action for action in menu.actions() if action.data() == key).trigger()
        finally:
            menu.close()

    def test_editor_removal_and_native_reset_clear_saved_queue_and_old_progress(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        with (
            TemporaryDirectory() as folder,
            patch.object(Config, "config_folder", folder),
            patch.object(config_form, "config_editor", config_form.config_editor),
            patch.object(cascade_dropdown_patch, "_PATCH_INSTALLED", False),
        ):
            cascade_dropdown_patch.install_cascade_dropdown_patch()
            self.task.load_config()
            row = {**empty_production_row(), "building": WORKSHOP, "product": ORNAMENT}
            self.queue_config[QUEUE_KEY] = [row]
            self.task._publish_progress([ProductionEntry(WORKSHOP, ORNAMENT, 1, scheduled=1)])
            self.task.info["1. 灵角摆饰"] = "1 / 1"
            detail = TaskDetail()
            detail.show_task(self.task, is_trigger=False)
            detail.show()
            self.addCleanup(detail.hide)
            self.addCleanup(app.processEvents)
            self.addCleanup(detail.deleteLater)
            assert detail.form is not None
            editor = detail.form.config_widget_by_key[QUEUE_KEY]
            group = editor._groups[0]
            self.assertEqual(group.entries[0].quantity.value(), 0)
            group.add_button.click()
            self.assertEqual(len(group.entries), 2)
            self.assertEqual(self.queue_config[QUEUE_KEY], [row])
            self.assertFalse(editor.add_button.isEnabled())
            self.assertFalse(editor.save_button.isEnabled())
            group.entries[1].controls.buttons[2].click()
            self.assertEqual(self.task.info["1. 灵角摆饰"], "1 / 1")

            group.entries[0].controls.buttons[2].click()
            self.assertEqual(self.queue_config[QUEUE_KEY], [])
            self.assertFalse(self.task.info)
            self.assertFalse(editor._groups)
            buildings = {action.data(): action for action in editor.building_menu.actions()}
            self.assertEqual(list(buildings), list(BUILDINGS))
            self.assertEqual([buildings[key].text() for key in (WORKBENCH, WORKSHOP)], ["工作台", "工作室"])
            for key in (MILL, COOKING_POT, COOKING_SHOP, FURNACE, WORKBENCH):
                buildings[key].trigger()
                draft = editor._groups[0].entries[0]
                choices = draft.product.show_menu()
                self.assertEqual(
                    {action.data() for action in choices.actions()},
                    {product for product, recipe in HOME_PRODUCTS.items() if key in recipe.buildings},
                )
                choices.close()
                draft.controls.buttons[2].click()
            changes = []
            editor.value_changed.connect(changes.append)
            buildings[WORKSHOP].trigger()
            placeholder = editor._groups[0].entries[0]
            self.assertIsNone(placeholder.product.key)
            self.assertEqual(self.queue_config[QUEUE_KEY], [])
            self._pick(placeholder.product, ORNAMENT)
            self.assertEqual(changes, [[row]])
            self.assertEqual(placeholder.product.toolTip(), "灵角摆饰")
            self.assertTrue(placeholder.quality.isHidden())
            self.assertEqual(placeholder.quantity.buttonSymbols(), QSpinBox.ButtonSymbols.NoButtons)
            self.assertTrue(placeholder.max_button.isChecked())
            self.assertFalse(placeholder.quantity.isEnabled())
            self.assertIsNone(self.queue_config[QUEUE_KEY][0]["quantity"])
            placeholder.max_button.click()
            self.assertTrue(placeholder.quantity.isEnabled())
            self.assertEqual(placeholder.quantity.minimum(), 1)
            self.assertEqual(self.queue_config[QUEUE_KEY][0]["quantity"], 1)
            placeholder.quantity.setValue(MAX_REQUESTED_QUANTITY)
            placeholder.max_button.click()
            self.assertTrue(placeholder.max_button.isChecked())
            self.assertFalse(placeholder.quantity.isEnabled())
            self.assertIsNone(self.queue_config[QUEUE_KEY][0]["quantity"])
            placeholder.max_button.click()
            self.assertEqual(placeholder.quantity.value(), MAX_REQUESTED_QUANTITY)
            self.assertEqual(self.queue_config[QUEUE_KEY][0]["quantity"], MAX_REQUESTED_QUANTITY)
            self.task._publish_progress([ProductionEntry(WORKSHOP, ORNAMENT, 1, scheduled=1)])
            self.task.info["1. 灵角摆饰"] = "1 / 1"
            detail.reset_button.click()
            placeholder.quantity.setValue(2)
            path = Path(folder, "HomeProductionQueueTask.json")
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))[QUEUE_KEY], [])
            self.assertEqual(self.task.production_progress, ())
            self.assertFalse(self.task.info)
            self.assertFalse(editor._groups)
            self.assertTrue(editor.add_button.isEnabled())

    def test_progress_reset_lives_in_target_mode_and_respects_confirmation(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        with (
            TemporaryDirectory() as folder,
            patch.object(Config, "config_folder", folder),
            patch.object(config_form, "config_editor", config_form.config_editor),
            patch.object(cascade_dropdown_patch, "_PATCH_INSTALLED", False),
            patch.object(production_queue_editor, "Dialog") as dialog,
            patch.object(self.task, "clear_progress") as clear,
        ):
            cascade_dropdown_patch.install_cascade_dropdown_patch()
            self.task.load_config()
            form = config_form.ConfigForm(
                self.task,
                self.task.config,
                self.task.default_config,
                self.task.config_description,
                self.task.config_type,
            )
            self.addCleanup(app.processEvents)
            self.addCleanup(form.deleteLater)
            form.show()
            self.addCleanup(form.hide)
            mode = form.config_widget_by_key[MODE_KEY]
            queue = form.config_widget_by_key[QUEUE_KEY]
            button = mode.reset_progress
            self.assertTrue(mode.isAncestorOf(button))
            self.assertTrue(button.isHidden())
            self._pick(mode.choice, TARGET)
            self.assertFalse(button.isHidden())
            self.assertFalse(button.isEnabled())
            self.assertFalse(form.config_widget_by_key["进度标识"].isHidden())
            queue._append_building(MILL)
            draft = queue._groups[0].entries[0]
            self._pick(draft.product, "wheat_flour")
            self.assertFalse(draft.max_button.isChecked())
            self.assertEqual(self.queue_config[QUEUE_KEY][0]["quantity"], 1)
            self.assertTrue(button.isEnabled())
            notify = production_queue_editor.communicate.task.emit  # ty: ignore[missing-attribute]
            with patch.object(HomeProductionQueueTask, "enabled", True):
                notify(self.task)
                self.assertFalse(button.isEnabled())
                self.assertFalse(queue.add_button.isEnabled())
            notify(self.task)
            self.assertTrue(button.isEnabled())
            self.assertTrue(queue.add_button.isEnabled())
            dialog.return_value.exec.return_value = False
            button.click()
            clear.assert_not_called()
            dialog.return_value.exec.return_value = True
            button.click()
            clear.assert_called_once_with()
            self.assertIn("已重置", mode.message.text())
            for selected in (CONTINUOUS, ONCE):
                self._pick(mode.choice, selected)
                self.assertTrue(button.isHidden())
                self.assertTrue(mode.message.isHidden())
                self.assertEqual(self.queue_config[QUEUE_KEY][0]["quantity"], 1)
                mode._reset_target()
                clear.assert_called_once_with()
            draft.max_button.click()
            self._pick(mode.choice, TARGET)
            self.assertTrue(draft.max_button.isChecked())
            self.assertIsNone(self.queue_config[QUEUE_KEY][0]["quantity"])
            self._pick(mode.choice, ONCE)
            queue._groups[0].add_button.click()
            pending = queue._groups[0].entries[1]
            self._pick(mode.choice, TARGET)
            self._pick(pending.product, "corn_flour")
            self.assertFalse(pending.max_button.isChecked())
            self.assertEqual(self.queue_config[QUEUE_KEY][1]["quantity"], 1)
            form.reset_clicked()
            self.assertTrue(button.isHidden())
            self.assertFalse(queue._groups)

    def test_grouped_recipe_editing_preserves_order_and_scopes_actions(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        flour = {"building": MILL, "product": "wheat_flour", "quantity": 4, "quality": "low"}
        goods = {"building": WORKSHOP, "product": ORNAMENT, "quantity": 5}
        mash = {"building": MILL, "product": "moon_potato_mash", "quantity": None}
        self.queue_config[QUEUE_KEY] = [flour, goods, mash]
        editor = production_queue_editor.ProductionQueueEditor(None, self.task.config, QUEUE_KEY, self.task)
        self.addCleanup(app.processEvents)
        self.addCleanup(editor.deleteLater)
        editor.show()
        self.addCleanup(editor.hide)
        first, second, last = editor._groups
        self.assertEqual([g.key for g in editor._groups], [MILL, WORKSHOP, MILL])
        self.assertEqual(first.entries[0].quality.key, "low")
        first.toggle.click()
        self.assertTrue(first.contents.isHidden())
        self.assertEqual(self.queue_config[QUEUE_KEY], [flour, goods, mash])
        first.add_button.click()
        self.assertFalse(first.contents.isHidden())
        draft = first.entries[1]
        self.assertFalse(draft.quantity.isEnabled())
        self.assertFalse(draft.max_button.isEnabled())
        self.assertFalse(editor.save_button.isEnabled())
        self.assertEqual(self.queue_config[QUEUE_KEY], [flour, goods, mash])
        self._pick(draft.product, "corn_flour")
        draft.max_button.click()
        draft.quantity.setValue(23)
        self._pick(draft.quality, "low")
        corn = {"building": MILL, "product": "corn_flour", "quantity": 23, "quality": "low"}
        self.assertEqual(self.queue_config[QUEUE_KEY], [flour, corn, goods, mash])
        self.assertFalse(draft.controls.buttons[1].isEnabled())
        draft.controls.buttons[0].click()
        self.assertEqual(self.queue_config[QUEUE_KEY], [corn, flour, goods, mash])
        last.controls.buttons[0].click()
        self.assertEqual(editor._groups, [first, second])
        self.assertEqual(len(first.entries), 3)
        self.assertEqual(self.queue_config[QUEUE_KEY], [corn, flour, mash, goods])
        first.entries[2].controls.buttons[0].click()
        self.assertEqual(self.queue_config[QUEUE_KEY], [corn, mash, flour, goods])
        first.controls.buttons[1].click()
        self.assertEqual(self.queue_config[QUEUE_KEY], [goods, corn, mash, flour])
        with patch.object(production_queue_editor, "Dialog") as dialog:
            dialog.return_value.exec.return_value = False
            first.controls.buttons[2].click()
            self.assertEqual(self.queue_config[QUEUE_KEY], [goods, corn, mash, flour])
            dialog.return_value.exec.return_value = True
            first.controls.buttons[2].click()
            self.assertEqual(self.queue_config[QUEUE_KEY], [goods])
            self.assertEqual(editor._groups, [second])

    def test_swapping_middle_buildings_merges_both_pairs_and_keeps_recipes_editable(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        rows = [
            {"building": MILL, "product": "wheat_flour", "quantity": 4},
            {"building": WORKSHOP, "product": ORNAMENT, "quantity": 5},
            {"building": MILL, "product": "moon_potato_mash", "quantity": None},
            {"building": WORKSHOP, "product": "softwood_board", "quantity": 7},
        ]
        self.queue_config[QUEUE_KEY] = rows
        editor = production_queue_editor.ProductionQueueEditor(None, self.task.config, QUEUE_KEY, self.task)
        self.addCleanup(app.processEvents)
        self.addCleanup(editor.deleteLater)
        editor.show()
        self.addCleanup(editor.hide)
        editor._groups[1].controls.buttons[1].click()
        mill, workshop = editor._groups
        self.assertEqual([len(mill.entries), len(workshop.entries)], [2, 2])
        self.assertEqual(self.queue_config[QUEUE_KEY], [rows[0], rows[2], rows[1], rows[3]])
        workshop.entries[1].quantity.setValue(12)
        self.assertEqual(self.queue_config[QUEUE_KEY][-1], {**rows[3], "quantity": 12})
        editor.update_value()
        self.assertEqual([len(group.entries) for group in editor._groups], [2, 2])

    def test_editor_defers_popups_and_only_refreshes_groups_on_state_changes(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        self.queue_config[QUEUE_KEY] = [
            {"building": COOKING_SHOP, "product": product, "quantity": 2}
            for product in ("rolled_omelette", "golden_wheat_bread")
        ]
        editor = production_queue_editor.ProductionQueueEditor(None, self.task.config, QUEUE_KEY, self.task)
        self.addCleanup(app.processEvents)
        self.addCleanup(editor.deleteLater)
        self.addCleanup(editor.hide)
        self.assertFalse(editor._groups)
        editor.show()
        group = editor._groups[0]
        first, second = group.entries
        self.assertIs(first.product.choices, second.product.choices)
        self.assertFalse(group.findChildren(QMenu))
        with patch.object(group, "refresh", wraps=group.refresh) as refresh:
            editor._check_running()
            first.max_button.click()
            editor.update_value()
            self.assertIs(editor._groups[0], group)
            refresh.assert_not_called()
            with patch.object(HomeProductionQueueTask, "enabled", True):
                editor._check_running()
                editor._check_running()
                refresh.assert_called_once()
                self.assertFalse(second.product.isEnabled())
            editor._check_running()
            self.assertTrue(second.product.isEnabled())
        self._pick(second.product, next(reversed(group.products)))
        self.assertEqual(self.queue_config[QUEUE_KEY][1]["product"], next(reversed(group.products)))

    def test_grouped_recipes_fit_after_narrow_and_wide_resizes(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        self.queue_config[QUEUE_KEY] = [
            {"building": MILL, "product": product, "quantity": 10}
            for product in ("wheat_flour", "corn_flour", "moon_potato_mash")
        ] + [
            {"building": WORKSHOP, "product": ORNAMENT, "quantity": 12},
            {"building": COOKING_SHOP, "product": "rolled_omelette", "quantity": 1},
        ]
        description = {QUEUE_KEY: "Choose a building and add recipes by priority. Enter a fixed quantity or use MAX."}
        editor = production_queue_editor.ProductionQueueEditor(description, self.task.config, QUEUE_KEY, self.task)
        self.addCleanup(app.processEvents)
        self.addCleanup(editor.deleteLater)
        self.addCleanup(editor.hide)
        editor.show()
        group = editor._groups[0]
        group.name = "Mill"
        group.add_button.setText("Add")
        group._update_title()
        for width, compact in ((720, False), (390, True), (720, False)):
            editor.resize(width, 520)
            for _ in range(18):
                app.processEvents()
            for building in editor._groups:
                self.assertGreaterEqual(building.height(), building.minimumSizeHint().height())
            for entry in group.entries:
                self.assertTrue(group.contents.rect().contains(entry.geometry()))
                self.assertEqual(entry.controls.more is not None and entry.controls.more.isVisible(), compact)
                self.assertTrue(entry.quality.isVisible())
                self.assertEqual(entry.quality.y() > entry.product.y(), compact)
                self.assertFalse(entry.quality.geometry().intersects(entry.controls.geometry()))
                self.assertTrue(entry.rect().contains(entry.controls.geometry()))
                self.assertTrue(entry.rect().contains(entry.quality.geometry()))
        group.toggle.click()
        self.assertFalse(group.contents.isVisible())
        group.toggle.click()
        self.assertTrue(group.contents.isVisible())

    def test_named_plan_restores_priority_and_quantity_after_reset(self):
        app = QApplication.instance() or QApplication(["test", "-platform", "offscreen"])
        with (
            TemporaryDirectory() as folder,
            patch.object(Config, "config_folder", folder),
            patch.object(production_queue_editor, "PRODUCTION_PLANS_FILE", Path(folder, "production_plans.json")),
            patch.object(production_queue_editor, "choose_plan_name", return_value="常用"),
        ):
            self.task.load_config()
            self.queue_config[QUEUE_KEY] = [
                {"building": WORKSHOP, "product": ORNAMENT, "quantity": 2},
                {"building": WORKBENCH, "product": "softwood_board", "quantity": 5},
            ]
            editor = production_queue_editor.ProductionQueueEditor(None, self.task.config, QUEUE_KEY, self.task)
            self.addCleanup(app.processEvents)
            self.addCleanup(editor.deleteLater)
            editor.show()
            self.addCleanup(editor.hide)
            editor.load_button.click()
            self.assertEqual(editor.message.text(), "尚未保存生产方案。")
            menu = editor._groups[1].controls.show_menu()
            menu.actions()[0].trigger()
            menu.close()
            saved = list(self.queue_config[QUEUE_KEY])
            self.assertEqual(saved[0]["product"], "softwood_board")
            editor.save_button.click()
            self.assertEqual(json.loads(editor.plans_file.read_text(encoding="utf-8")), {"常用": {"queue": saved}})

            editor._groups[0].entries[0].quantity.setValue(10)
            with patch.object(production_queue_editor, "confirm_overwrite", return_value=False) as confirm:
                editor.save_button.click()
                confirm.assert_called_once_with(editor, "常用")
            self.assertEqual(json.loads(editor.plans_file.read_text(encoding="utf-8")), {"常用": {"queue": saved}})
            cast(Config, self.task.config).reset_to_default()
            editor.update_value()
            self.assertEqual(self.queue_config[QUEUE_KEY], [])
            editor.load_button.click()
            self.assertEqual(self.queue_config[QUEUE_KEY], saved)
            self.assertEqual(editor._groups[0].entries[0].quantity.value(), 5)
            self.assertEqual(editor._groups[1].entries[0].quantity.value(), 2)
            self.task._publish_progress([ProductionEntry(WORKBENCH, "softwood_board", 5, scheduled=5)])
            editor.load_button.click()
            self.assertEqual(self.task.production_progress, ())
            self.assertEqual(editor._groups[0].entries[0].quantity.value(), 5)

            editor.plans_file.write_text('{"常用":{"queue":[]}}', encoding="utf-8")
            editor.load_button.click()
            self.assertIn("格式有误", editor.message.text())
            self.assertEqual(self.queue_config[QUEUE_KEY], saved)

    def test_building_numbers_identify_a_busy_tile_without_its_name(self):
        words = [("NO.9", 0.13, 0.195), ("NO.13", 0.13, 0.479), ("NO.18", 0.31, 0.763)]
        target = self.task._grid_tile_target(words, 14)
        self.assertEqual(self.task._grid_tile_at(words, *target), 14)
        self.assertIsNone(self.task._grid_tile_target(words, 18))

    def test_recipe_card_may_show_only_the_first_line(self):
        self.task._words = Mock(
            side_effect=[
                [("皮制加多利摆", 0.285, 0.335), ("件", 0.276, 0.36)],
                [("凝质晶球", 0.500, 0.335)],
            ]
        )
        self.assertEqual(list(self.task._recipe_cards(None, "leather_kadori_ornament")), [(0.285, 0.335)])

    def test_cooking_recipe_can_straddle_the_center_of_the_grid(self):
        self.task._words = Mock(return_value=[("小份波波饼", 0.442, 0.786)])
        self.assertEqual(list(self.task._recipe_cards(None, "small_popo_cake", compact=True)), [(0.442, 0.786)])
        self.task._words.assert_called_once_with(None, RECIPE_GRID)

    def test_cooking_recipe_rechecks_two_labels_merged_by_ocr(self):
        self.task._words = Mock(
            side_effect=[
                [("金麦腿扒千层双色派派糖", 0.339, 0.825)],
                [("金麦腿扒千层", 0.307, 0.825)],
                [("双色派派糖", 0.374, 0.825)],
            ]
        )
        cards = self.task._recipe_cards(None, "wheat_and_thigh_layers", tabbed=True, compact=True)
        self.assertEqual(list(cards), [(0.307, 0.825)])

    def test_workbench_reads_a_recipe_name_split_between_ocr_columns(self):
        self.task._words = Mock(
            side_effect=[
                [("软", 0.431, 0.389)],
                [("或围巾", 0.446, 0.389)],
                [("软绒围巾", 0.440, 0.389)],
            ]
        )
        self.assertEqual(list(self.task._recipe_cards(None, "soft_fleece_scarf", tabbed=True)), [(0.440, 0.389)])

    def test_cooking_uses_visible_cards_before_searching_all(self):
        task = self.task
        station = ProductionStation(COOKING_SHOP, 21)
        product = "wheat_and_thigh_layers"
        recent, all_recipes, selected = object(), object(), object()
        task._open_station = Mock(return_value=recent)
        task._on_product = Mock(return_value=False)
        task._select_visible_recipe = Mock(return_value=selected)
        task._words = Mock(return_value=[("近期", 0.294, 0.204), ("全部", 0.370, 0.204)])
        task.click = Mock()
        task.next_frame = Mock(return_value=all_recipes)
        task._search_recipe_panel = Mock(return_value=selected)
        self.assertIs(task._open_product(station, product, frame=recent), selected)
        task._select_visible_recipe.assert_called_once_with(recent, station, product, tabbed=True)
        task._search_recipe_panel.assert_not_called()
        task.click.assert_not_called()
        task._select_visible_recipe.return_value = None
        self.assertIs(task._open_product(station, product, frame=recent), selected)
        task._open_station.assert_not_called()
        task.click.assert_called_once_with(0.370, 0.204 - 0.033, after_sleep=0.45)
        task._search_recipe_panel.assert_called_once_with(
            all_recipes, station, product, tabbed=True, title_checked=False
        )

        task._search_recipe_panel.reset_mock()
        task._words.return_value = [("近期", 0.294, 0.204)]
        with self.assertRaisesRegex(OrderReadError, "All recipes tab"):
            task._open_product(station, product)
        task._search_recipe_panel.assert_not_called()

    def test_cooking_quantity_retries_with_more_margin_when_ocr_misses_the_digit(self):
        self.task._text = Mock(side_effect=["", "1"])
        self.assertEqual(self.task._quantity(None), 1)
        self.assertEqual(
            self.task._text.call_args_list,
            [call(None, (0.730, 0.747, 0.797, 0.789)), call(None, (0.730, 0.735, 0.798, 0.789))],
        )

    def test_cooking_pot_discovery_uses_the_name_instead_of_the_shared_icon(self):
        self.task.find_feature = Mock()
        words = [("烹饪锅", 0.11, 0.39), ("料理铺", 0.20, 0.67)]
        self.assertEqual(list(self.task._building_targets(None, words, COOKING_POT)), [(0.169, 0.467)])
        self.task.find_feature.assert_not_called()

    def test_discovery_finds_a_busy_cooking_shop_without_visible_text(self):
        task = self.task
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        task._building_pages = Mock(return_value=[frame])
        task._words = Mock(return_value=[("NO.23", 0.497, 0.488), ("工作中", 0.172, 0.654)])
        task.box_of_screen = Mock()
        task.find_feature = Mock(return_value=[Mock(center=Mock(return_value=(304, 628)))])
        self.assertEqual(task._discover_stations([COOKING_SHOP]), {COOKING_SHOP: [ProductionStation(COOKING_SHOP, 21)]})
        task.find_feature.assert_called_once_with(
            FeatureList.home_building_kitchen, frame=frame, box=task.box_of_screen.return_value, threshold=0.76
        )

    def test_elemental_kiln_prefers_fusion_for_regular_items(self):
        task = self.task
        station = ProductionStation(ELEMENTAL_KILN, 6)
        initial, fusion, selected = object(), object(), object()
        task._open_station = Mock(return_value=initial)
        task._on_product = Mock(return_value=False)
        task._words = Mock(return_value=[("元素转化", 0.290, 0.206), ("素材融合", 0.375, 0.206)])
        task.click = Mock()
        task.next_frame = Mock(return_value=fusion)
        task._search_recipe_panel = Mock(return_value=selected)
        self.assertIs(task._open_product(station, "bright_tin_ore"), selected)
        task.click.assert_called_once_with(0.375, 0.206 - 0.033, after_sleep=0.45)
        task._search_recipe_panel.assert_called_once_with(
            fusion, station, "bright_tin_ore", tabbed=True, title_checked=False
        )

    def test_collecting_a_finished_row_tracks_shifted_slots_with_different_icons(self):
        self.scheduler._queues[WORKSHOP_STATION] = [
            TrackedSlot(QueueSlot(0.540, 3, 3), 123, owned=True),
            TrackedSlot(QueueSlot(0.632, 1, 4), 123, owned=True),
            TrackedSlot(QueueSlot(0.724, 0, 2), 456),
        ]
        moved_icon = (1 << 24) - 1
        current = [(QueueSlot(0.540, 3, 4), moved_icon), (QueueSlot(0.632, 2, 2), 456)]
        with self.assertRaisesRegex(OrderReadError, "recorded production slots"):
            self.scheduler._align_slots(WORKSHOP_STATION, current)
        self.scheduler._update_queue(
            WORKSHOP_STATION, self.scheduler._align_slots(WORKSHOP_STATION, current, collected_index=0)
        )
        expected = [TrackedSlot(*current[0], owned=True), TrackedSlot(*current[1])]
        self.assertEqual(self.scheduler._queues[WORKSHOP_STATION], expected)
        self.scheduler._update_queue(WORKSHOP_STATION, self.scheduler._align_slots(WORKSHOP_STATION, current))
        self.assertEqual(self.scheduler._queues[WORKSHOP_STATION], expected)

    def test_unchanged_queue_cannot_confirm_a_new_batch(self):
        task = self.task
        task._open_station = Mock()
        task._open_product = Mock()
        task._has_red_ingredient_count = Mock(return_value=False)
        self.scheduler._make_room = Mock(return_value=(object(), False))
        previous = [(QueueSlot(0.540, 2, 2), 123)]
        task._observed_queue = Mock(return_value=ObservedQueue(previous, True))
        self.scheduler._require_station = Mock()
        task._words = Mock(return_value=[("2/2", 0.18, 0.540), ("空闲中", 0.18, 0.632)])

        def wait_for_view(check, label):
            self.assertEqual(label, "new production slot")
            self.assertFalse(check(None))
            raise OrderReadError("Timed out")

        task._wait_view = Mock(side_effect=wait_for_view)

        def enqueue(amount, *, queue_ready, before_start, after_start, **kwargs):
            self.assertEqual(amount, 2)
            self.assertTrue(queue_ready(None))
            before_start(amount)
            after_start(amount)

        task._enqueue_batch = Mock(side_effect=enqueue)
        entry = ProductionEntry(WORKSHOP, ORNAMENT, 2)
        self.scheduler._dispatch(entry, [WORKSHOP_STATION, ProductionStation(WORKSHOP, 20)])
        self.assertTrue(entry.uncertain)
        self.assertEqual(entry.scheduled, 0)
        task._enqueue_batch.assert_called_once()
        task._observed_queue.assert_called_once_with(None)
        self.scheduler._require_station.assert_called_once_with(None, WORKSHOP_STATION)
        task._words.assert_called_once_with(None, QUEUE_WORDS)

    def test_new_batch_waits_for_its_icon_even_if_the_old_slot_is_unreadable(self):
        task = self.task
        station = ProductionStation(MILL, 14)
        entry = ProductionEntry(MILL, "tomato_sauce", 1)
        older_active = QueueSlot(0.540, 0, 1), 123
        self.scheduler._queues[station] = [TrackedSlot(*older_active, owned=True)]
        finished = QueueSlot(0.632, 1, 1)
        stable_icon = (1 << 20) - 1
        self.scheduler._require_station = Mock()
        task._words = Mock(side_effect=[[("O1", 0.18, 0.540), (f"{done}/1", 0.18, 0.632)] for done in (0, 0, 0, 1)])
        task._queue_slot_icon = Mock(side_effect=[0, stable_icon, stable_icon, stable_icon])
        task.active_time = Mock(side_effect=[0, 0.2, 0.4, 0.8])

        def wait_for_view(check, label):
            self.assertEqual(label, "new production slot")
            self.assertEqual([check(None) for _ in range(4)], [False, False, False, True])

        def enqueue(amount, *, before_start, after_start, **_kwargs):
            before_start(amount)
            after_start(amount)
            return amount

        task._wait_view = Mock(side_effect=wait_for_view)
        task._enqueue_batch = Mock(side_effect=enqueue)
        self.assertTrue(self.scheduler._enqueue_on_station(entry, station))
        self.assertEqual(entry.scheduled, 1)
        self.assertEqual(
            self.scheduler._queues[station],
            [TrackedSlot(*older_active, owned=True), TrackedSlot(finished, stable_icon, owned=True)],
        )

    def test_queue_reads_progress_and_free_slot_from_the_same_ocr(self):
        task = self.task
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        for idle_y, expected_free in ((0.632, True), (0.724, False)):
            with self.subTest(idle_y=idle_y):
                task._words = Mock(return_value=[("0/2", 0.18, 0.540), ("空闲中", 0.18, idle_y)])
                observation = task._observed_queue(frame)
                self.assertEqual([slot for slot, _ in observation.slots], [QueueSlot(0.540, 0, 2)])
                self.assertEqual(observation.has_free_slot, expected_free)
                task._words.assert_called_once_with(frame, QUEUE_WORDS)

    def test_waits_for_a_preexisting_batch_to_finish_when_the_queue_is_full(self):
        task = self.task
        self.scheduler._refresh_queue = Mock(return_value=(object(), False))
        task.click = Mock()
        self.scheduler._queues[WORKSHOP_STATION] = [
            TrackedSlot(QueueSlot(0.540, 1, 3), 123),
            TrackedSlot(QueueSlot(0.632, 0, 4), 123),
            TrackedSlot(QueueSlot(0.724, 0, 2), 456),
            TrackedSlot(QueueSlot(0.816, 0, 6), 789),
        ]
        self.assertEqual(self.scheduler._make_room(WORKSHOP_STATION), (None, False))
        task.click.assert_not_called()
        self.assertTrue(self.scheduler._can_wait_for_slot(WORKSHOP_STATION))

    def test_one_click_confirms_multiple_finished_batches_collected_at_the_mill(self):
        task = self.task
        station = ProductionStation(MILL, 14)
        slot = QueueSlot(0.540, 3, 3)
        self.scheduler._queues[station] = [
            TrackedSlot(slot, 123),
            TrackedSlot(QueueSlot(0.632, 1, 4), 123, owned=True),
            TrackedSlot(QueueSlot(0.724, 2, 2), 456, owned=True),
            TrackedSlot(QueueSlot(0.816, 0, 6), 789),
        ]
        full = [(row.slot, row.icon) for row in self.scheduler._queues[station]]
        remaining = [(QueueSlot(0.540, 2, 4), (1 << 24) - 1), (QueueSlot(0.632, 0, 6), 789)]
        frames = [object() for _ in range(5)]
        task.loop = Mock(side_effect=[frames[:1], frames[1:]])
        self.scheduler._observe_at_station = Mock(
            side_effect=[
                ObservedQueue(full, False),
                ObservedQueue(full, False),
                ObservedQueue(remaining, False),
                ObservedQueue(remaining[:1], True),
                ObservedQueue(remaining, True),
            ]
        )
        task._active_station = station
        task.sleep = Mock()
        task.click = Mock()

        self.assertEqual(self.scheduler._make_room(station), (frames[-1], True))
        task.click.assert_called_once_with(0.132, slot.y + 0.012)
        self.assertEqual(
            self.scheduler._queues[station], [TrackedSlot(*remaining[0], owned=True), TrackedSlot(*remaining[1])]
        )

    def test_priority_fills_other_instances_before_next_product(self):
        task = self.task
        first = ProductionEntry(WORKBENCH, "softwood_board", 2)
        second = ProductionEntry(WORKSHOP, ORNAMENT, 1)
        bench1, bench2 = ProductionStation(WORKBENCH, 1), ProductionStation(WORKBENCH, 2)
        task._configured_entries = Mock(return_value=[first, second])
        task._discover_stations = Mock(return_value={WORKBENCH: [bench1, bench2], WORKSHOP: [WORKSHOP_STATION]})
        task.loop = Mock(return_value=[None])
        task.next_frame = Mock()
        task._open_station = Mock()
        task._open_product = Mock()
        task._has_red_ingredient_count = Mock(return_value=False)
        self.scheduler._make_room = Mock(
            side_effect=[(object(), False), (None, False), (object(), False), (object(), False)]
        )

        def enqueue(entry, _station):
            entry.scheduled += 1
            return True

        self.scheduler._enqueue_on_station = Mock(side_effect=enqueue)
        self.scheduler.run(task._configured_entries(), TARGET)
        self.assertEqual(
            self.scheduler._enqueue_on_station.call_args_list,
            [
                call(first, bench1),
                call(first, bench2),
                call(second, WORKSHOP_STATION),
            ],
        )

    def test_shared_building_queue_error_is_reported_for_the_next_recipe(self):
        task = self.task
        station = ProductionStation(COOKING_SHOP, 21)
        task._open_station = Mock()
        self.scheduler._make_room = Mock(side_effect=OrderReadError("Could not read an occupied queue slot"))
        for product in ("wheat_and_thigh_layers", "warming_stew"):
            entry = ProductionEntry(COOKING_SHOP, product, 1)
            self.scheduler._dispatch(entry, [station])
            self.assertEqual(entry.reason, "无法读取建筑队列")
        self.scheduler._make_room.assert_called_once_with(station)

    def test_progress_counts_confirmed_quantities_and_stops_at_the_scheduled_goal(self):
        task = self.task
        self.queue_config[QUEUE_KEY] = [{"building": WORKSHOP, "product": ORNAMENT, "quantity": 2}]
        task._discover_stations = Mock(return_value={WORKSHOP: [WORKSHOP_STATION]})
        self.scheduler._refresh_queue = Mock()
        task.sleep = Mock()
        task.loop = Mock(return_value=[None, None, None])

        for batch_size, partial_updates in ((1, ["1 / 2 · 已排产"]), (2, [])):
            with self.subTest(batch_size=batch_size):

                def dispatch(entry, _stations):
                    self.assertTrue(entry.needs_batch)
                    entry.scheduled += batch_size
                    self.scheduler._queues[WORKSHOP_STATION] = [
                        TrackedSlot(QueueSlot(0.54, 0, batch_size), 123, owned=True)
                    ]

                self.scheduler._dispatch = Mock(side_effect=dispatch)
                self.info_updates.reset_mock()
                task.sleep.reset_mock()
                self.scheduler.run(task._configured_entries(), TARGET)
                self.assertEqual(task.sleep.call_count, len(partial_updates))
                self.assertEqual(
                    [event.args[1] for event in self.info_updates.call_args_list],
                    ["0 / 2 · 待生产", *partial_updates, "2 / 2 · ✓ 已排产"],
                )
        self.scheduler._refresh_queue.assert_not_called()

    def test_run_retries_a_full_queue_with_preexisting_progress(self):
        task = self.task
        station = ProductionStation(COOKING_SHOP, 21)
        entry = ProductionEntry(COOKING_SHOP, "wheat_and_thigh_layers", 80)
        task._configured_entries = Mock(return_value=[entry])
        task._discover_stations = Mock(return_value={COOKING_SHOP: [station]})
        task.loop = Mock(return_value=[None, None])
        task.sleep = Mock()

        def dispatch(current, _stations):
            if not current.scheduled:
                self.scheduler._queues[station] = [
                    TrackedSlot(QueueSlot(0.540, 4, 31), 123),
                    TrackedSlot(QueueSlot(0.632, 0, 5), 123, owned=True),
                    TrackedSlot(QueueSlot(0.724, 0, 32), 456, owned=True),
                    TrackedSlot(QueueSlot(0.816, 0, 42), 789, owned=True),
                ]
                current.scheduled = 79
            else:
                current.scheduled += 1

        self.scheduler._dispatch = Mock(side_effect=dispatch)
        self.scheduler.run(task._configured_entries(), TARGET)

        self.assertEqual(entry.scheduled, 80)
        task.sleep.assert_called_once_with(8)

    def test_large_target_uses_a_numeric_goal_and_stops_scheduling_at_it(self):
        entry = ProductionEntry(WORKSHOP, ORNAMENT, MAX_REQUESTED_QUANTITY, scheduled=12)
        self.task._publish_progress([entry])
        self.assertEqual(self.task.production_progress[0][1:3], (f"12 / {MAX_REQUESTED_QUANTITY}", "已排产"))
        self.assertTrue(entry.needs_batch)
        entry.scheduled = MAX_REQUESTED_QUANTITY
        self.assertFalse(entry.needs_batch)

    def test_station_search_checks_the_current_building_page_before_scrolling(self):
        task = self.task
        page = object()
        task.next_frame = Mock(return_value=page)
        task._active_station = None
        task.ui_ensure = Mock(return_value=True)
        task._scroll_views = Mock()
        with patch("src.tasks.home_production.navigator.is_workshop", return_value=False):
            pages = task._building_pages(try_current=True)
            self.assertIs(next(pages), page)
            pages.close()
        task._scroll_views.assert_not_called()

    def test_opening_management_failure_does_not_scroll_or_click(self):
        task = self.task
        task._active_station = None
        task.next_frame = Mock(return_value=object())
        task.ui_ensure = Mock(return_value=False)
        task._building_scroll = Mock()
        task.click = Mock()
        with (
            patch("src.tasks.home_production.navigator.is_workshop", return_value=False),
            self.assertRaises(OrderReadError),
        ):
            task._open_station(WORKSHOP_STATION)
        task._building_scroll.assert_not_called()
        task.click.assert_not_called()

    def test_missing_screenshot_is_a_production_read_error(self):
        task = self.task
        task.next_frame = Mock(return_value=None)
        task.ui_ensure = Mock()
        scroll = Mock()

        with self.assertRaisesRegex(OrderReadError, "Screenshot timed out"):
            next(task._building_pages())
        task.ui_ensure.assert_not_called()
        with self.assertRaisesRegex(OrderReadError, "Screenshot timed out"):
            next(task._scroll_views((0, 0, 1, 1), scroll, 1))
        scroll.assert_not_called()

    def test_max_batches_respect_the_remaining_target_and_never_open_materials(self):
        task = self.task
        frame = object()
        for remaining, previews, expected, extra_clicks, keys in (
            (700, [(frame, 500)], 500, [], []),
            (
                3,
                [(frame, 26), (frame, 3)],
                3,
                [call(0.765, QUANTITY_ROW_Y)],
                [call("3"), call("enter", after_sleep=0.4)],
            ),
            (10, [(frame, 1)], 1, [], []),
            (3, [(frame, 0)], 0, [], []),
            (
                3,
                [(frame, 26), (frame, 0)],
                0,
                [call(0.765, QUANTITY_ROW_Y)],
                [call("3"), call("enter", after_sleep=0.4)],
            ),
        ):
            with self.subTest(remaining=remaining, previews=previews):
                task._wait_quantity_preview = Mock(side_effect=previews)
                task._detail = Mock(side_effect=AssertionError("Material details must stay closed"))
                task.next_frame = Mock(return_value=frame)
                task.click = Mock()
                task.send_key = Mock()
                before, after = Mock(), Mock()
                actual = task._enqueue_batch(
                    remaining,
                    verify=Mock(return_value=True),
                    queue_ready=Mock(return_value=True),
                    before_start=before,
                    after_start=after,
                )
                self.assertEqual(actual, expected)
                clicks = [call(0.865, QUANTITY_ROW_Y, after_sleep=0.4), *extra_clicks]
                if expected:
                    clicks.append(call(0.820, 0.839))
                    before.assert_called_once_with(expected)
                    after.assert_called_once_with(expected)
                else:
                    before.assert_not_called()
                    after.assert_not_called()
                self.assertEqual(task.click.call_args_list, clicks)
                self.assertEqual(task.send_key.call_args_list, keys)
                task._detail.assert_not_called()

    def test_batch_rechecks_transient_queue_reads_before_clicking_start(self):
        task = self.task
        preview, retry = object(), object()
        task.loop = Mock(return_value=[retry])
        task.sleep = Mock()
        task.click = Mock()
        task._wait_quantity_preview = Mock(return_value=(preview, 3))
        task._quantity = Mock(return_value=3)
        task._has_red_ingredient_count = Mock(return_value=False)
        queue_ready = Mock(side_effect=[OrderReadError("Could not read an occupied queue slot"), True])
        before, after = Mock(), Mock()

        result = task._enqueue_batch(
            3,
            verify=lambda frame: frame is retry,
            before_start=before,
            queue_ready=queue_ready,
            after_start=after,
        )

        self.assertEqual(result, 3)
        task.loop.assert_called_once()
        self.assertEqual(queue_ready.call_args_list, [call(preview), call(retry)])
        self.assertEqual(task.click.call_args_list, [call(0.865, QUANTITY_ROW_Y, after_sleep=0.4), call(0.820, 0.839)])
        before.assert_called_once_with(3)
        after.assert_called_once_with(3)

    def test_queue_retry_cannot_start_a_batch_when_the_preview_quantity_changes(self):
        task = self.task
        preview, retry = object(), object()
        task.loop = Mock(return_value=[retry])
        task.sleep = Mock()
        task.click = Mock()
        task._wait_quantity_preview = Mock(return_value=(preview, 3))
        task._quantity = Mock(return_value=2)
        task._has_red_ingredient_count = Mock(return_value=False)
        queue_ready = Mock(side_effect=OrderReadError("Could not read an occupied queue slot"))
        before, after = Mock(), Mock()

        with self.assertRaisesRegex(OrderReadError, "same production quantity"):
            task._enqueue_batch(
                3,
                verify=lambda _frame: True,
                before_start=before,
                queue_ready=queue_ready,
                after_start=after,
            )

        queue_ready.assert_called_once_with(preview)
        task.click.assert_called_once_with(0.865, QUANTITY_ROW_Y, after_sleep=0.4)
        before.assert_not_called()
        after.assert_not_called()

    def test_quantity_preview_waits_for_quantity_and_red_counts_to_settle(self):
        task = self.task
        frames = [(9, False), (3, True), (3, False), (3, False)]
        task.loop = Mock(return_value=frames)
        task.sleep = Mock()
        task._quantity = lambda frame: frame[0]
        task._has_red_ingredient_count = lambda frame: frame[1]
        self.assertEqual(task._wait_quantity_preview(lambda _frame: True, limit=3), (frames[-1], 3))

    def test_red_counts_confirm_shortage_without_reading_or_changing_quantity(self):
        task = self.task
        frame = object()
        task.loop = Mock(return_value=[frame, frame])
        task.sleep = Mock()
        task._has_red_ingredient_count = Mock(return_value=True)
        task._quantity = Mock(side_effect=AssertionError("Red counts are sufficient evidence of a shortage"))
        self.assertEqual(task._wait_quantity_preview(lambda _frame: True), (frame, 0))
        task._quantity.assert_not_called()

    def test_red_ingredient_count_is_detected_in_the_actual_cooking_panel(self):
        frame = order_fixtures.fixture_frame("ingredient_shortage.png", 1225, 335)
        for size in ((1920, 1080), (1280, 720)):
            with self.subTest(size=size):
                self.assertTrue(self.task._has_red_ingredient_count(cv2.resize(frame, size)))
        # The tomatoes themselves are red as well. Their artwork must not trigger a shortage.
        frame[492:522, 1280:1420] = 0
        self.assertFalse(self.task._has_red_ingredient_count(frame))

    def test_completed_count_recovery_is_scoped_to_the_production_queue(self):
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        words = [("92192", 0.18, 0.540), ("制作完成！", 0.19, 0.569), ("空闲中", 0.19, 0.633)]

        def read_words(_frame, region):
            return words if region == QUEUE_WORDS else [("92192", 0.18, 0.540)]

        with patch.object(OrderInterface, "_words", side_effect=read_words):
            self.assertEqual(self.task._queue(frame), [QueueSlot(0.540, 92, 92)])
            words[1] = ("01分22秒", 0.19, 0.569)
            self.assertNotIn(("92/92", 0.18, 0.540), self.task._words(frame, QUEUE_WORDS))

    def test_busy_slot_with_a_misread_slash_is_read_again_at_a_larger_size(self):
        frame = np.zeros((1080, 1920, 3), dtype=np.uint8)
        words = [("5/12", 0.17, 0.540), ("0/28", 0.17, 0.632), ("019", 0.17, 0.724), ("空闲中", 0.18, 0.828)]

        def read_words(image, region):
            if region == QUEUE_WORDS:
                return words
            self.assertEqual(region, (0, 0, 1, 1))
            self.assertEqual(image.shape, (72, 176, 3))
            return [("0/9", 0.5, 0.5)]

        with patch.object(OrderInterface, "_words", side_effect=read_words):
            observation = self.task._observed_queue(frame)
        self.assertEqual([slot.total for slot, _ in observation.slots], [12, 28, 9])
        self.assertTrue(observation.has_free_slot)


class ProductionScreenTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        order_fixtures.JapaneseOrderScreenTests.setUpClass()

    def setUp(self):
        current = order_fixtures.JapaneseOrderScreenTests()
        current.setUp()
        self.task = HomeProductionQueueTask(current.task.executor, Mock())
        self.task.lang = get_lang_accessor("zh_CN")

    def test_building_discovery_reads_workshop_number_on_the_original_management_screen(self):
        task = self.task
        frame = cv2.imread("ok_templates/home_buildings_idle.png")
        task._building_pages = Mock(return_value=[frame])
        task.find_feature = Mock(return_value=[])
        station = ProductionStation(WORKSHOP, 7)
        self.assertEqual(task._discover_stations([WORKSHOP]), {WORKSHOP: [station]})

    def test_furnace_recipes_use_the_first_card_row_without_a_tab(self):
        task = self.task
        task.lang = get_lang_accessor("ja_JP")
        frame = order_fixtures.fixture_frame("ja_furnace.jpg", 60, 149)
        station = ProductionStation(FURNACE, 1)
        task._active_station = station
        task._open_station = Mock(return_value=frame)
        task.click = Mock()
        task.scroll_relative = Mock()
        task._wait_view = Mock(return_value=frame)

        self.assertTrue(task._on_product(frame, station, "wind_copper_ingot"))
        task._on_product = Mock(wraps=task._on_product)
        self.assertIs(task._open_product(station, "charcoal"), frame)
        task._on_product.assert_called_once_with(frame, station, "charcoal")
        task.click.assert_called_once()
        _, y = task.click.call_args.args
        self.assertLess(y, 0.242)
        task.scroll_relative.assert_not_called()
