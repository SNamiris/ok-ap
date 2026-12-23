"""Offscreen terminal buttons, saved rules and order progress on an isolated account."""

from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok.ui.qt.kit.inputs import NumberBox
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QLineEdit, QTableWidget

from src.core.i18n import SUPPORTED_LOCALES, ensure_mo_compiled, mo_path_for, read_mo
from src.data.home_forging import EQUIPMENT_TARGETS_BY_ID, forging_recipe_label
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, PARTICLE_IDS, TERMINAL_RECIPES
from src.gui.home_item_grid import KEY, RecipeModel, backpack_item_names, matches_item, priority_names
from src.gui.home_terminal_tab import ComboBox, Dialog, HomeTerminalTab
from src.home.planner import PARTICLES
from src.home.production import BatchUnconfirmed
from src.home.terminal import Rule, Slot, TerminalState
from src.tasks.onetime.home_inventory_task import HomeInventoryTask
from tests.test_terminal_dispatch import BOARD, WOOD, TerminalQueueFixture


class TerminalResultTests(TerminalQueueFixture):
    @classmethod
    def setUpClass(cls):
        cls.qt = QApplication.instance() or QApplication(["terminal-result", "-platform", "offscreen"])

    def setUp(self):
        super().setUp()
        self.production.active_time = self.host.active_time
        self.enterContext(patch("src.gui.home_terminal_tab.start_pending", return_value=False))
        self.start = self.enterContext(patch("src.gui.home_terminal_tab.start_task", side_effect=self.start_task))
        self.tab = HomeTerminalTab()
        self.addCleanup(self.close_tab)
        self.tab.executor = self.executor
        self.tab.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.tab.show()
        self.tab.tabs.set_current("details")
        self.assertIs(self.tab.store, self.home)

    def close_tab(self):
        self.tab.timer.stop()
        self.tab.close()
        self.tab.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def start_task(self, task, tab):
        task.info_clear()
        task.running = True
        self.executor.current_task = task

    def click_round(self):
        task = self.production
        self.assertTrue(self.tab.single_round_button.isEnabled(), self.tab.message.text())
        self.start.reset_mock()
        self.tab.single_round_button.click()
        self.start.assert_called_once_with(task, self.tab)
        self.assertTrue(task.single_round_requested)
        self.assertTrue(self.tab.stop.isVisible())
        self.assertFalse(self.tab.single_round_button.isEnabled())
        try:
            outcome = task.run()
        finally:
            task.running = False
            self.executor.current_task = None
            self.tab.timer.timeout.emit()
        self.assertFalse(self.tab.stop.isVisible())
        self.assertFalse(task.single_round_requested)
        self.assertEqual(outcome.status, "completed")
        ((_, result),) = outcome.results
        self.assertEqual(task.last_round_result, result)
        return result

    def test_only_current_page_builds_rows_and_reuses_them_until_the_ledger_changes(self):
        self.assertEqual(self.tab.equip_grid.model().rowCount(), 0)
        self.tab.tabs.set_current("inventory")
        with (
            patch.object(self.tab, "_update_details", wraps=self.tab._update_details) as details,
            patch.object(self.tab.rules, "populate", wraps=self.tab.rules.populate) as rules,
            patch.object(self.tab.grid, "populate", wraps=self.tab.grid.populate) as inventory,
        ):
            with self.home.edit() as state:
                state.set_rules([Rule(BOARD, 10)])
            self.tab.timer.timeout.emit()
            self.tab.hide()
            self.tab.show()
            self.tab.tabs.set_current("equipment")
            self.assertEqual(self.tab.equip_grid.model().rowCount(), len(EQUIPMENT_TARGETS_BY_ID))
            self.tab.tabs.set_current("inventory")
            inventory.assert_not_called()
            details.assert_not_called()
            rules.assert_not_called()
            self.tab.tabs.set_current("rules")
            self.assertEqual(self.tab.rules.rowCount(), 1)
            self.tab.tabs.set_current("details")
            self.assertEqual(self.tab.history.rowCount(), 1)
            self.tab.tabs.set_current("rules")
            self.tab.hide()
            self.tab.show()
            rules.assert_called_once()
            details.assert_called_once()

    def test_visible_cards_load_icons_and_stock_changes_keep_selection_and_scroll(self):
        self.tab.resize(860, 630)
        self.tab.tabs.set_current("inventory")
        with self.home.edit() as state:
            state.snapshot({BOARD: 2})
        self.tab.timer.timeout.emit()
        grid = self.tab.grid
        model = grid.model()
        self.qt.processEvents()
        grid.grab()
        for job in tuple(grid._loading.values()):
            job.result(timeout=5)
        grid._finish_icons()
        self.assertFalse(grid.card_icon(BOARD).isNull())
        self.assertLess(len(grid._icons), model.rowCount())
        self.assertEqual(model.rowCount(), len(BACKPACK_ITEMS) + len(FOOD_PRIORITIES))
        first = model.index(0, 0)
        self.assertEqual(first.data(KEY), BOARD)
        selected = model.index(100, 0)
        grid.setCurrentIndex(selected)
        grid.scrollTo(selected)
        before = grid.verticalScrollBar().value()
        self.assertGreater(before, 0)
        resets, changes = [], []
        model.modelReset.connect(lambda: resets.append(1))
        model.dataChanged.connect(lambda *_: changes.append(1))
        for expected_delta in (5, 0):
            with self.home.edit() as state:
                state.snapshot({BOARD: 7})
            self.tab.timer.timeout.emit()
            self.assertEqual(first.data(KEY + 1)[:2], (7, expected_delta))
            self.assertIn("7", first.data(Qt.ItemDataRole.ToolTipRole))
            self.assertEqual(grid.currentIndex(), selected)
            self.assertEqual(grid.verticalScrollBar().value(), before)
        self.assertEqual(resets, [])
        self.assertEqual(len(changes), 2)

    def test_grade_is_displayed_once_and_never_changes_rule_keys_or_search(self):
        self.tab.tabs.set_current("inventory")
        grid = self.tab.grid
        self.assertEqual(self.tab.names[1400601], "普通派派粉")
        self.assertEqual(self.tab._item_name(1000001), "普通的星结卡")
        self.assertEqual(self.tab._item_name(-1), "元素微粒")
        self.assertNotIn("★", self.tab._item_name(next(iter(FOOD_PRIORITIES))))
        self.tab.search.setText("★")
        self.assertEqual(grid.model().rowCount(), 0)
        self.tab.search.setText("因子果树种子")
        self.assertEqual(grid.model().rowCount(), 5)
        for row in range(5):
            index = grid.model().index(row, 0)
            self.assertEqual(index.data(), "因子果树种子")
            label = f"因子果树种子  {BACKPACK_ITEMS[index.data(KEY)].grade}★"
            self.assertEqual(index.data(Qt.ItemDataRole.AccessibleTextRole), label)
            self.assertEqual(index.data(Qt.ItemDataRole.ToolTipRole).split("  ·  ")[0], label)

        def create(dialog):
            search = dialog.findChild(QLineEdit)
            recipes, _ = dialog.findChildren(ComboBox)
            search.setText("★")
            self.assertEqual(recipes.count(), 0)
            self.assertFalse(dialog.ok_button.isEnabled())
            search.setText("臻品派派粉")
            self.assertEqual(recipes.currentData(), 1400605)
            self.assertEqual(recipes.currentText(), "臻品派派粉  5★")
            return True

        self.tab.tabs.set_current("rules")
        with patch.object(Dialog, "exec", autospec=True, side_effect=create):
            self.tab.add_rule.click()
        self.assertEqual(self.home.read().rules[0].item, 1400605)
        cell = self.tab.rules.item(0, 1)
        assert cell is not None
        self.assertEqual(cell.toolTip(), "臻品派派粉  5★")
        self.tab.tabs.set_current("details")
        self.assertEqual(self.tab.history.item(0, 0).text(), "臻品派派粉  5★")
        building = next(iter(TERMINAL_RECIPES[1400605].buildings))
        batch = Slot(building.value, 0, 1400605, 2, 0, 10)
        self.assertEqual(self.tab._review_description(batch)[0], "臻品派派粉  5★ × 2")

    def test_translated_short_names_remain_searchable_after_full_name_lookup(self):
        ensure_mo_compiled()
        for locale in SUPPORTED_LOCALES:
            translations = read_mo(mo_path_for(locale))
            widget = SimpleNamespace(locale=locale, tr=lambda name: translations.get(name, name))
            with self.subTest(locale=locale), patch("src.gui.home_item_grid.og", app=widget):
                names, short_names = backpack_item_names(widget)
                names.update(priority_names(widget))
                model = RecipeModel(self.tab, names, short_names)
                chinese = locale.startswith("zh")
                model.filter_items("", chinese)
                labels = {model.index(i, 0).data() for i in range(model.rowCount())}
                self.assertEqual(len(labels), len(TERMINAL_RECIPES))
                for key in (1400601, 9001001):
                    raw = BACKPACK_ITEMS[key].name
                    base = translations[raw[2:]]
                    self.assertEqual(names[key], translations.get(raw, base))
                    model.filter_items(base, chinese)
                    self.assertIn(key, model.keys)

    def test_particle_totals_only_use_complete_scans_and_never_debit_the_saved_stacks(self):
        state = TerminalState()
        state.snapshot({303001: 33})
        self.assertIsNone(state.particle_total)
        self.assertNotIn(PARTICLES, state.preview(303004, 1).missing)
        counts = {**dict.fromkeys(PARTICLE_IDS, 0), 303001: 33, 700: 6, 705: 4}
        state.snapshot(counts)
        self.assertFalse(state.delta)
        state.request(303004, 10)
        self.assertEqual(state.schedule().used[PARTICLES], 10)
        self.assertEqual(state.preview(303004, 1).missing, {PARTICLES: 1})
        self.assertEqual(state.stock, counts)
        self.assertNotIn(PARTICLES, state.stock)
        state.snapshot({**counts, 700: 0, 705: 0})
        plan = state.schedule()
        self.assertEqual(plan.missing, {PARTICLES: 10})
        self.assertFalse(plan.used)
        self.assertEqual(state.preview(303004, 11).missing, {PARTICLES: 11})
        self.assertFalse(state.schedule(particles=10).missing)
        state.stale = True
        self.assertIsNone(state.particle_total)
        self.assertNotIn(PARTICLES, state.schedule().missing)

    def test_particle_preview_only_counts_available_stock_as_used(self):
        self.tab.tabs.set_current("inventory")
        grid = self.tab.grid
        cards = grid.model()
        rows = []

        def preview(dialog):
            if box := dialog.findChild(NumberBox):
                box.setValue(10)
                return True
            table = dialog.findChild(QTableWidget)
            assert table is not None
            for row in range(table.rowCount()):
                if table.item(row, 0).data(KEY) == PARTICLES:
                    rows.append((table.item(row, 1).text(), table.item(row, 3).text()))
            return False

        for stock, expected in ((None, ("—", "—")), (0, ("—", "10")), (4, ("4", "6")), (10, ("10", "—"))):
            with self.subTest(stock=stock):
                counts = {303001: 60}
                if stock is not None:
                    counts.update(dict.fromkeys(PARTICLE_IDS, 0))
                    counts[700] = stock
                with self.home.edit() as state:
                    state.snapshot(counts)
                self.sleep(1)
                self.tab.timer.timeout.emit()
                (card,) = cards.match(cards.index(0, 0), KEY, 303004, 1, Qt.MatchFlag.MatchExactly)
                rows.clear()
                with patch.object(Dialog, "exec", autospec=True, side_effect=preview):
                    grid.clicked.emit(card)
                self.assertEqual(rows, [expected])
                self.assertFalse(self.home.read().pending)

    def test_particle_ledger_round_trip_preserves_zero_counts_and_deltas(self):
        with self.home.edit() as state:
            state.snapshot({**dict.fromkeys(PARTICLE_IDS, 0), 700: 100, 705: 250})
        self.assertEqual(self.home.read().particle_total, 350)
        with self.home.edit() as state:
            state.snapshot({**dict.fromkeys(PARTICLE_IDS, 0), 700: 140, 705: 200})
        loaded = self.home.read()
        self.assertEqual(loaded.delta, {700: 40, 705: -50})
        self.assertEqual(loaded.particle_total, 340)
        self.assertTrue(PARTICLE_IDS.issubset(loaded.stock))
        self.assertTrue(PARTICLE_IDS.isdisjoint(TERMINAL_RECIPES))

    def test_inventory_modes_and_pinyin_keep_priority_recipes_and_exclude_them_from_stock(self):
        self.tab.tabs.set_current("inventory")
        model = self.tab.grid.model()
        self.tab.mode.setCurrentIndex(1)
        self.assertEqual(model.rowCount(), len(TERMINAL_RECIPES))
        priority = next(iter(FOOD_PRIORITIES))
        (index,) = model.match(model.index(0, 0), KEY, priority, 1, Qt.MatchFlag.MatchExactly)
        self.assertNotIn(self.tab.tr("上次盘点"), index.data(Qt.ItemDataRole.ToolTipRole))
        self.tab.mode.setCurrentIndex(2)
        self.assertEqual(model.rowCount(), 0)
        with self.home.edit() as state:
            state.snapshot({WOOD: 23, BOARD: 1})
        self.tab.timer.timeout.emit()
        self.assertEqual([model.index(i, 0).data(KEY) for i in range(model.rowCount())], [WOOD, BOARD])
        self.tab.grid.setCurrentIndex(model.index(1, 0))
        self.tab.search.setText("r木b")
        self.assertEqual(model.rowCount(), 1)
        self.assertEqual(model.index(0, 0).data(KEY), BOARD)
        self.assertEqual(self.tab.grid.currentIndex().data(KEY), BOARD)
        self.assertTrue(matches_item("软木板", "ＲＵＡＮ ｍｕｂ", chinese=True))
        self.assertFalse(matches_item("软木板", "rmb", chinese=False))
        self.tab.search.setText("no-such-item")
        self.assertEqual(model.rowCount(), 0)
        with patch.object(Dialog, "exec", return_value=False) as show:
            self.press_return(self.tab.grid)
            show.assert_not_called()
        self.tab.search.clear()
        self.assertEqual(self.tab.grid.currentIndex().data(KEY), BOARD)

    @staticmethod
    def press_return(grid):
        event = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier)
        QCoreApplication.sendEvent(grid, event)

    def test_equipment_filters_keyboard_order_and_progress_use_confirmed_starts(self):
        key = 50016
        target = EQUIPMENT_TARGETS_BY_ID[key]
        self.tab.tabs.set_current("equipment")
        self.tab.equip_slot.setCurrentIndex(self.tab.equip_slot.findData(target.slot))
        self.tab.equip_group.setCurrentIndex(self.tab.equip_group.findData(target.group_name))
        self.tab.search.setText(target.item.name)
        grid = self.tab.equip_grid
        model = grid.model()
        self.assertEqual(model.rowCount(), 1)
        index = model.index(0, 0)
        self.assertEqual(index.data(KEY), key)
        self.assertEqual(index.data(KEY + 1)[0], self.tab.tr(target.slot_name))
        recipe = target.candidates[0]
        self.assertIn(self.tab.tr(forging_recipe_label(recipe.recipe)), index.data(Qt.ItemDataRole.ToolTipRole))

        def order(dialog):
            dialog.findChild(NumberBox).setValue(3)
            return True

        grid.setCurrentIndex(index)
        with patch.object(Dialog, "exec", autospec=True, side_effect=order):
            self.press_return(grid)
        self.assertEqual(self.tab.tabs.current_key(), "details")
        self.assertEqual(self.tab.history.item(0, 2).text(), "0 / 3")
        with self.home.edit() as state:
            batch = state.reserve_equipment_start(key, 2, recipe=recipe.recipe_key, duration=120)
        self.tab.timer.timeout.emit()
        self.tab.tabs.set_current("equipment")
        self.assertEqual(model.index(0, 0).data(KEY + 1)[2:], (self.tab.tr("批次待核对"), "warning"))
        with self.home.edit() as state:
            state.confirm_equipment_start(batch, 2)
        self.tab.timer.timeout.emit()
        self.assertEqual(model.index(0, 0).data(KEY + 1)[::2], (self.tab.tr("已开工"), "2 / 3"))
        self.tab.tabs.set_current("details")
        self.assertEqual(self.tab.history.item(0, 2).text(), "2 / 3")
        self.start.assert_not_called()

    def test_production_buttons_request_connection_only_for_an_idle_matching_session(self):
        self.executor.device_manager.capture_method = None
        with self.home.edit() as state:
            state.set_rules([Rule(BOARD, None)])
        self.tab.timer.timeout.emit()

        for button, single in ((self.tab.single_round_button, True), (self.tab.continue_button, False)):
            with self.subTest(single=single):
                self.assertTrue(button.isEnabled())
                self.start.reset_mock()
                # A task or account can change between the last UI refresh and the click.
                with patch.object(self.executor, "current_task", self.child):
                    button.click()
                with patch("src.gui.home_terminal_tab.session_account", return_value="other"):
                    button.click()
                self.start.assert_not_called()
                self.assertIsNone(self.production.requested_store)

                button.click()
                self.start.assert_called_once_with(self.production, self.tab)
                self.assertIs(self.production.requested_store, self.home)
                self.assertEqual(self.production.single_round_requested, single)
                self.production.running = False
                self.executor.current_task = None
                self.tab.timer.timeout.emit()

    def test_terminal_refresh_runs_a_full_scan_despite_the_old_rule_only_setting(self):
        task = HomeInventoryTask(self.executor, self.app)
        task.ensure_main = Mock()
        task.active_time = self.host.active_time
        task.config = {"仅检查补货规则": True}
        self.executor.onetime_tasks.append(task)
        self.executor.get_task_by_class.side_effect = {type(t): t for t in self.executor.onetime_tasks}.__getitem__
        self.tab.tabs.set_current("inventory")
        self.live[WOOD] = 42
        self.tab.refresh.click()
        self.start.assert_called_once_with(task, self.tab)
        try:
            self.assertTrue(task.run())
        finally:
            task.running = False
            self.executor.current_task = None
            self.tab.timer.timeout.emit()
        self.assertIsNone(task.requested_store)
        self.assertFalse(self.tab.stop.isVisible())
        self.claim.assert_called_once_with(task)
        self.bag_scan.assert_called_once_with()
        self.assertEqual(self.home.read().stock, {WOOD: 42})
        self.assertEqual(task.config, {"仅检查补货规则": True})
        with self.assertRaisesRegex(ValueError, "家园终端"):
            task.run()

    def test_saved_stock_rule_obeys_gap_materials_and_minimum_before_starting(self):
        def create(dialog):
            search = dialog.findChild(QLineEdit)
            recipes, building = dialog.findChildren(ComboBox)
            self.assertEqual(recipes.count(), len(TERMINAL_RECIPES))
            search.setText("no-such-recipe")
            self.assertEqual((recipes.count(), building.count()), (0, 0))
            self.assertFalse(dialog.ok_button.isEnabled())
            search.setText("ruanmub")
            self.assertEqual(recipes.currentData(), BOARD)
            self.assertFalse(recipes.itemIcon(0).pixmap(24, 24).isNull())
            self.assertEqual(building.count(), 1 + len(TERMINAL_RECIPES[BOARD].buildings))
            target, minimum = dialog.findChildren(NumberBox)
            target.setValue(100)
            minimum.setValue(10)
            return True

        self.tab.tabs.set_current("rules")
        with patch.object(Dialog, "exec", autospec=True, side_effect=create):
            self.tab.add_rule.click()
        (rule,) = self.home.read().rules
        self.assertEqual((rule.item, rule.target_stock, rule.min_order_quantity), (BOARD, 100, 10))
        self.start.assert_not_called()
        self.tab.tabs.set_current("details")

        # First the gap, then the affordable batch is below the saved minimum.
        for have, possible, expected in ((95, 40, 0), (60, 8, 0), (60, 25, 25)):
            with self.subTest(have=have, possible=possible):
                self.live[BOARD], self.live[WOOD] = have, possible * 3
                result = self.click_round()
                state = self.home.read()
                self.assertEqual(state.results[rule.rule_id].status, "queued" if expected else "minimum")
                self.assertEqual(state.running[BOARD], expected)
                self.assertEqual(self.starts, [(BOARD, expected)] if expected else [])
                self.assertEqual(self.live[WOOD], (possible - expected) * 3)
                self.assertEqual(result.result, "done" if expected else "pending")
                self.assertIn(result.detail or "已完成", self.tab.message.text())

        self.live[WOOD] = 45
        self.assertEqual(self.click_round().result, "pending")
        self.assertEqual(self.home.read().results[rule.rule_id].status, "waiting")
        self.assertEqual(self.starts, [(BOARD, 25)])
        self.assertEqual(self.live[WOOD], 45)

    def test_discarding_an_unconfirmed_tail_preserves_the_first_batch_and_retries_only_the_gap(self):
        self.live[WOOD] = 1503
        self.tab.tabs.set_current("inventory")
        cards = self.tab.grid.model()
        (card,) = cards.match(cards.index(0, 0), KEY, BOARD, 1, Qt.MatchFlag.MatchExactly)

        def choose(dialog):
            if box := dialog.findChild(NumberBox):
                box.setValue(501)
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=choose):
            self.tab.grid.clicked.emit(card)
        self.start.assert_not_called()
        self.assertEqual(self.tab.tabs.current_key(), "details")
        self.assertEqual(self.home.read().pending[0].quantity, 501)

        submit = self.worker.enqueue

        def lose_tail(batch, before_start):
            if not self.starts:
                return submit(batch, before_start)
            self.worker.idle_slot = 1
            before_start(batch.quantity, batch.seconds)
            raise BatchUnconfirmed("no visible response to the last click")

        with patch.object(self.worker, "enqueue", side_effect=lose_tail):
            self.assertEqual(self.click_round().result, "pending")
        self.assertEqual(self.tab.history.item(0, 2).text(), "500 / 501")
        self.assertIn("冻结", self.tab.history.item(0, 3).text())

        def discard(dialog):
            (choice,) = dialog.findChildren(ComboBox)
            choice.setCurrentIndex(choice.findData("discard"))
            return True

        with patch.object(Dialog, "exec", autospec=True, side_effect=discard):
            self.tab.review_button.click()
        self.assertEqual(self.home.read().running, {BOARD: 500})
        self.assertEqual(self.tab.history.item(0, 2).text(), "500 / 501")
        self.assertEqual(self.tab.history.item(0, 5).text(), "1")
        self.assertEqual(self.starts, [(BOARD, 500)])
        self.worker.finish()
        self.assertEqual(self.click_round().result, "done")
        self.assertEqual(self.starts, [(BOARD, 500), (BOARD, 1)])
        self.assertEqual((self.live[WOOD], self.live[BOARD]), (0, 500))
        self.assertEqual(self.tab.history.item(0, 2).text(), "501 / 501")
