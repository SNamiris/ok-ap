"""Edit product priorities and production quantities in the task settings."""

from ok import og
from ok.core.events import communicate
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox, NumberBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.theme import MONO_FONT_FAMILY
from ok.ui.qt.tasks.config_editors import ConfigEditor
from PySide6.QtCore import QCoreApplication, QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QActionGroup
from PySide6.QtWidgets import QHBoxLayout, QMenu, QSizePolicy, QVBoxLayout, QWidget

from src.core import queue_plans
from src.core.user_data import PRODUCTION_PLANS_FILE
from src.data.home_products import (
    BUILDINGS,
    HOME_PRODUCTS,
    MAX_REQUESTED_QUANTITY,
    empty_production_row,
)
from src.gui.queue_plan_dialogs import choose_plan_name, confirm_overwrite
from src.tasks.home_orders.interface import OrderReadError

QUANTITY_STYLE = (
    f"QSpinBox, QLineEdit {{ font-family: {MONO_FONT_FAMILY}; font-size: 16px; font-weight: 600; }}"
    "QLineEdit { padding: 0; }"
)


def _tr(text):
    return og.app.tr(text) if og.app is not None else text


class _PlanChoice(ComboBox):
    def __init__(self, reload_options):
        super().__init__()
        self.reload_options = reload_options

    def showPopup(self):
        self.reload_options()
        super().showPopup()


class ProductionPlanEditor(ConfigEditor):
    """Refresh names on opening the menu, including newly saved plans."""

    def __init__(self, description, config, key):
        self.choice = _PlanChoice(self.update_value)
        self.choice.setPlaceholderText(_tr("选择生产方案"))
        super().__init__(description, config, key, self.choice)
        self.choice.currentIndexChanged.connect(self._select)
        self.update_value()

    def update_value(self):
        selected = self.config.get(self.key, "")
        with QSignalBlocker(self.choice):
            self.choice.clear()
            try:
                names = queue_plans.plan_names(PRODUCTION_PLANS_FILE)
            except (OSError, ValueError):
                names = []
            for name in names:
                self.choice.addItem(name, name)
            if selected and selected not in names:
                self.choice.addItem(_tr("不可用 · {route}").format(route=selected), selected)
            self.choice.setCurrentIndex(self.choice.findData(selected) if selected else -1)
            self.choice.setToolTip(self.choice.currentText() or _tr("请先在生产队列保存方案。"))

    def _select(self):
        if self.choice.currentData():
            self.update_config(self.choice.currentData())


class _ProductChoice(ComboBox):
    def __init__(self, building, product):
        super().__init__()
        self.setPlaceholderText(_tr("选择产品"))
        self.setAccessibleName(self.placeholderText())
        self.setMinimumWidth(68)
        self.setStyleSheet("QComboBox { padding-left: 7px; } QComboBox::drop-down { width: 22px; }")
        self.setSizeAdjustPolicy(ComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.menu = QMenu(self)
        self.menu.aboutToHide.connect(self.hidePopup)
        self.action_group = QActionGroup(self)
        self.actions_by_product = {}
        for key, (name, _) in BUILDINGS.items():
            submenu = self.menu.addMenu(_tr(name))
            for product_key, recipe in HOME_PRODUCTS.items():
                if key in recipe.buildings:
                    action = submenu.addAction(_tr(recipe.name))
                    action.setData((key, product_key))
                    action.setCheckable(True)
                    self.action_group.addAction(action)
                    self.actions_by_product[key, product_key] = action
        self.addItem("")
        self.select_product(building, product)

    def showPopup(self):
        self.menu.popup(self.mapToGlobal(self.rect().bottomLeft()))

    def select_product(self, building, product):
        self.selection = (building, product)
        building_name = _tr(BUILDINGS[building][0]) if building in BUILDINGS else building
        action = self.actions_by_product.get(self.selection)
        if action is not None:
            action.setChecked(True)
            name = action.text()
        elif product:
            recipe = HOME_PRODUCTS.get(product)
            name = _tr("不可用 · {product}").format(product=_tr(recipe.name) if recipe else product)
        else:
            name = self.placeholderText()
        label = f"{building_name} / {name}" if building_name else name
        self.setItemText(0, label)
        self.setCurrentIndex(0 if building or product else -1)
        self.setToolTip(label)
        self.setAccessibleDescription(label)


class _ProductionRow(QWidget):
    def __init__(self, editor, index, value, length):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.editor = editor
        self.index = index
        product = value.get("product")
        self.product = _ProductChoice(value.get("building", ""), product if isinstance(product, str) else "")
        self.product.action_group.triggered.connect(self._select_product)

        body = QVBoxLayout(self)
        body.setContentsMargins(0, 0, 0, 0)
        body.setSpacing(3)
        self.selection = QHBoxLayout()
        body.addLayout(self.selection)
        self.selection.setContentsMargins(0, 0, 0, 0)
        self.selection.setSpacing(6)
        self.rank = Label(str(index + 1), "secondary")
        self.rank.setFixedWidth(max(16, self.rank.fontMetrics().horizontalAdvance(str(length))))
        self.selection.addWidget(self.rank)
        self.selection.addWidget(self.product, 1)
        amount = value.get("quantity")
        self.quantity_field = NumberBox(amount if type(amount) is int else 0, minimum=0, maximum=MAX_REQUESTED_QUANTITY)
        self.quantity_field.setFixedWidth(144)
        self.quantity = self.quantity_field.spin_box
        self.quantity.setSpecialValueText("MAX")
        self.quantity.setAccessibleName(_tr("生产数量"))
        self.quantity.setToolTip(_tr("生产数量"))
        self.quantity.setStyleSheet(QUANTITY_STYLE)
        # Use the NumberBox buttons as presets instead of single-step controls.
        for button, label, limit in (
            (self.quantity_field.minus_button, "MIN", 1),
            (self.quantity_field.plus_button, "MAX", 0),
        ):
            button.clicked.disconnect()
            button.clicked.connect(lambda checked=False, value=limit: self.quantity.setValue(value))
            button.set_icon(None)
            button.setText(label)
            button.setStyleSheet("QLabel#buttonText { font-size: 11px; }")
            button.setFixedSize(40, 34)
            if (layout := button.layout()) is not None:
                layout.setContentsMargins(4, 0, 4, 0)
            button.setToolTip(f"{label} · {limit}" if limit else "MAX")
            button.setAccessibleName(button.toolTip())
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.setAutoRepeat(False)
        self.quantity_field.valueChanged.connect(lambda quantity: editor._edit(self, quantity=quantity or None))
        if (number_input := self.quantity.lineEdit()) is not None:
            number_input.textChanged.connect(editor._refresh_add_button)
        self.selection.addWidget(self.quantity_field)

        self.row_actions = QWidget()
        actions = QHBoxLayout(self.row_actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(self.selection.spacing())
        self.move_up = self._action(actions, "↑", "上移", -1)
        self.move_down = self._action(actions, "↓", "下移", 1)
        self.remove = self._action(actions, "×", "移除", 0)
        self.selection.addWidget(self.row_actions)

        self.more_button = Button("⋯", size="small")
        self.more_button.setFixedWidth(30)
        if (layout := self.more_button.layout()) is not None:
            layout.setContentsMargins(5, 0, 5, 0)
        more_label = QCoreApplication.translate("TasksPage", "More actions")
        self.more_button.setToolTip(more_label)
        self.more_button.setAccessibleName(f"{more_label} {self.index + 1}")
        self.more_menu = QMenu(self.more_button)
        self.menu_actions = tuple(
            (button, self.more_menu.addAction(button.toolTip(), button.click))
            for button in (self.move_up, self.move_down, self.remove)
        )
        self.more_button.clicked.connect(
            lambda: self.more_menu.exec(self.more_button.mapToGlobal(self.more_button.rect().bottomLeft()))
        )
        self.selection.addWidget(self.more_button)
        self.more_button.hide()

        self.quality = ComboBox()
        self.quality.setAccessibleName(f"{_tr('食材品质')} {index + 1}")
        self.quality.addItem(_tr("优先高品质"), "high")
        self.quality.addItem(_tr("优先低品质"), "low")
        self.quality.setCurrentIndex(self.quality.findData(value.get("quality", "high")))
        self.quality.currentIndexChanged.connect(lambda: editor._edit(self, quality=self.quality.currentData()))
        body.addWidget(self.quality, 0, Qt.AlignmentFlag.AlignLeft)

    def has_product(self):
        return self.product.selection in self.product.actions_by_product

    def is_complete(self):
        return self.has_product() and self.quantity.hasAcceptableInput()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        preferred_width = 136
        fixed_width = self.rank.width() + self.quantity_field.width()
        actions_width = self.row_actions.minimumSizeHint().width()
        actions_inline = self.width() >= fixed_width + preferred_width + actions_width + 3 * 6
        self.selection.setSpacing(6 if actions_inline else 4)
        self.row_actions.setVisible(actions_inline)
        self.more_button.setVisible(not actions_inline)
        if actions_inline:
            self.product.setMinimumWidth(preferred_width)
        else:
            available = self.width() - fixed_width - self.more_button.width() - 3 * self.selection.spacing()
            self.product.setMinimumWidth(min(preferred_width, max(44, available)))

    def _action(self, layout, symbol, label, offset):
        button = Button(symbol, size="small")
        button.setFixedWidth(32)
        button.setToolTip(_tr(label))
        button.setAccessibleName(f"{_tr(label)} {self.index + 1}")
        button.clicked.connect(lambda: self.editor._move(self, offset))
        layout.addWidget(button)
        return button

    def _select_product(self, action):
        if self.editor._can_edit(self):
            building, product = action.data()
            self.product.select_product(building, product)
            self.editor._edit(self, building=building, product=product)

    def refresh(self, editable):
        recipe = HOME_PRODUCTS.get(self.product.selection[1])
        self.quality.setVisible(bool(recipe and recipe.selectable_quality))
        self.quality.setEnabled(editable)
        self.product.setEnabled(editable)
        self.quantity_field.setEnabled(editable and self.has_product())
        # NumberBox normally disables the decrement button at zero. Here zero is MAX.
        self.quantity_field.minus_button.setEnabled(self.quantity.value() != 1)
        self.quantity_field.plus_button.setEnabled(self.quantity.value() != 0)
        self.move_up.setEnabled(editable and 0 < self.index < len(self.editor._saved_rows))
        self.move_down.setEnabled(editable and self.index + 1 < len(self.editor._saved_rows))
        self.remove.setEnabled(editable and (len(self.editor._entries) > 1 or any(self.product.selection)))
        for button, action in self.menu_actions:
            action.setEnabled(button.isEnabled())
        self.more_button.setEnabled(any(action.isEnabled() for _, action in self.menu_actions))


class ProductionQueueEditor(ConfigEditor):
    def __init__(self, description, config, key, task):
        super().__init__(description, config, key)
        self.task = task
        self.plans_file = PRODUCTION_PLANS_FILE
        self._entries = []
        self._saved_rows = list(config.get(key) or [])
        self._adding_row = False
        root = self._row_layout
        text = root.itemAt(0)
        assert text is not None
        column = text.layout()
        assert isinstance(column, QVBoxLayout)
        root.removeItem(self._control_box)
        self.title_label.setText(_tr("产品队列"))
        self.rows = QVBoxLayout()
        self.rows.setSpacing(6)
        actions = QHBoxLayout()
        self.add_button = Button(_tr("新增"))
        self.add_button.clicked.connect(self._append)
        actions.addWidget(self.add_button)
        self.save_button = Button(_tr("保存方案"))
        self.save_button.clicked.connect(lambda: self._choose_plan(saving=True))
        actions.addWidget(self.save_button)
        self.load_button = Button(_tr("读取方案"))
        self.load_button.clicked.connect(lambda: self._choose_plan(saving=False))
        actions.addWidget(self.load_button)
        actions.addStretch()
        self.reset_progress = Button(_tr("重置定量进度"), size="small")
        self.reset_progress.clicked.connect(self._reset_target)
        self.message = Label("", "secondary", word_wrap=True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        column.addLayout(self.rows)
        column.addLayout(actions)
        column.addWidget(self.reset_progress, 0, Qt.AlignmentFlag.AlignLeft)
        column.addWidget(self.message)
        self.timer = QTimer(self, interval=350)
        self.timer.timeout.connect(self._refresh_controls)
        self.update_value()

    def showEvent(self, event):
        super().showEvent(event)
        self._refresh_controls()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def _show_message(self, text):
        self.message.setText(text)
        self.message.show()

    def _reset_target(self):
        if self.task.enabled:
            return
        dialog = Dialog(
            self,
            _tr("重置定量进度"),
            _tr("确认已核对游戏内的批次？下次将从零排产。"),
            ok_text=_tr("确认"),
            cancel_text=_tr("取消"),
            danger=True,
        )
        try:
            if dialog.exec() and not self.task.enabled:
                self.task.clear_progress()
                self._show_message(_tr("已重置当前队列的定量进度。"))
        except (OrderReadError, OSError, ValueError) as exc:
            self._show_message(str(exc))
        finally:
            dialog.deleteLater()

    def _choose_plan(self, *, saving):
        if self.task.enabled:
            return
        self.message.hide()
        try:
            rows = list(self._saved_rows)
            if saving:
                if self._adding_row:
                    rows.append(empty_production_row())
                self.task.production_entries(rows)
            names = queue_plans.plan_names(self.plans_file)
            if not saving and not names:
                self._show_message(_tr("尚未保存生产方案。"))
                return
            name = choose_plan_name(self, names, saving=saving, load_prompt=_tr("读取后将替换当前生产队列。"))
            if not name or self.task.enabled:
                return
            if saving:
                self._save_plan(name, rows)
            else:
                self._load_plan(name)
        except OrderReadError as exc:
            self._show_message(str(exc))
        except ValueError:
            self._show_message(_tr("生产方案格式有误，请检查 {path}。").format(path=self.plans_file))
        except (OSError, KeyError) as exc:
            self._show_message(_tr("无法访问生产方案。{error}").format(error=exc))

    def _save_plan(self, name, rows):
        plan = {"queue": rows}
        if not queue_plans.save_plan(self.plans_file, name, plan):
            if not confirm_overwrite(self, name):
                return
            queue_plans.save_plan(self.plans_file, name, plan, overwrite=True)
        self._show_message(_tr("已保存方案「{name}」。").format(name=name))

    def _load_plan(self, name):
        plan = queue_plans.read_plans(self.plans_file)[name]
        rows = plan.get("queue") if isinstance(plan, dict) else None
        try:
            self.task.production_entries(rows)
        except OrderReadError as exc:
            raise ValueError("Invalid production plan") from exc
        self.update_config(rows)
        self._clear_progress()
        self.update_value()
        self._show_message(_tr("已读取方案「{name}」。").format(name=name))

    def _clear_progress(self):
        if not self.task.enabled and (self.task.production_progress or self.task.info):
            self.task.info_clear()
            # ok-script creates its signals dynamically.
            communicate.task.emit(self.task)  # ty: ignore[missing-attribute]

    def _sync_config(self):
        rows = list(self.config.get(self.key) or [])
        if rows != self._saved_rows:
            self._saved_rows = rows
            self.message.hide()
            self._clear_progress()

    def _append(self):
        if not self._can_append():
            return
        self.message.hide()
        self._adding_row = True
        self._rebuild_rows()
        self._entries[-1].product.setFocus()

    def _can_edit(self, row):
        return not self.task.enabled and row.index < len(self._entries) and self._entries[row.index] is row

    def _edit(self, entry, **changes):
        if not self._can_edit(entry):
            return
        rows = list(self._saved_rows)
        index = entry.index
        if index == len(rows):
            rows.append(empty_production_row())
            self._adding_row = False
        row = rows[index] if isinstance(rows[index], dict) else {}
        rows[index] = {**row, **changes}
        self.update_config(rows)
        self._sync_config()
        self._refresh_controls()

    def _move(self, entry, offset):
        if not self._can_edit(entry):
            return
        rows = list(self._saved_rows)
        index = entry.index
        if index == len(rows):
            if offset:
                return
            self._adding_row = False
        elif not offset or 0 <= index + offset < len(rows):
            row = rows.pop(index)
            if offset:
                rows.insert(index + offset, row)
            self.update_config(rows)
            self._sync_config()
        self._rebuild_rows()

    def _can_append(self):
        return not self.task.enabled and all(entry.is_complete() for entry in self._entries)

    def _refresh_add_button(self):
        self.add_button.setEnabled(self._can_append())

    def _refresh_controls(self):
        editable = not self.task.enabled
        self._refresh_add_button()
        self.save_button.setEnabled(editable)
        self.load_button.setEnabled(editable)
        self.reset_progress.setEnabled(editable and bool(self._saved_rows))
        for entry in self._entries:
            entry.refresh(editable)

    def update_value(self):
        self.message.hide()
        self._adding_row = False
        self._sync_config()
        self._rebuild_rows()

    def _rebuild_rows(self):
        self._entries.clear()
        while (item := self.rows.takeAt(0)) is not None:
            if (widget := item.widget()) is not None:
                widget.hide()
                widget.deleteLater()
        values = list(self._saved_rows)
        if self._adding_row or not values:
            values.append(empty_production_row())
        for index, value in enumerate(values):
            entry = _ProductionRow(self, index, value if isinstance(value, dict) else {}, len(values))
            self._entries.append(entry)
            self.rows.addWidget(entry)
        self._refresh_controls()
