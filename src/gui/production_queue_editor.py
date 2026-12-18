"""Edit the production queue by building and recipe in task settings."""

from ok import og
from ok.core.events import communicate
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import require_focus_for_wheel
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.theme import MONO_FONT_FAMILY, theme
from ok.ui.qt.tasks.config_editors import SwitchEditor
from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import QFrame, QHBoxLayout, QMenu, QPushButton, QSizePolicy, QSpinBox, QVBoxLayout, QWidget

from src.account.session import session_account
from src.account.store import account_label
from src.core import queue_plans
from src.core.user_data import PRODUCTION_PLANS_FILE
from src.data.home_products import (
    BUILDINGS,
    HOME_PRODUCTS,
    MAX_REQUESTED_QUANTITY,
    MODE_KEY,
    PLAN_KEY,
    QUEUE_KEY,
    TARGET,
    empty_production_row,
)
from src.gui.queue_editor import QueueActions, QueueChoice, QueueEditor, QueueOptionEditor, queue_style
from src.gui.queue_plan_dialogs import choose_plan_name, confirm_overwrite
from src.home.reading import HomeReadError
from src.tasks.home_production.progress import PendingStart, pending_starts

QUANTITY_STYLE = (
    f"QSpinBox, QLineEdit {{ font-family: {MONO_FONT_FAMILY}; font-size: 16px; font-weight: 600; }}"
    "QSpinBox { padding: 0 3px; } QLineEdit { padding: 0; }"
)


def _tr(text):
    return og.app.tr(text) if og.app is not None else text


def _load_plan_choices(choice, selected):
    try:
        names = {name: name for name in queue_plans.plan_names(PRODUCTION_PLANS_FILE)}
    except (OSError, ValueError):
        names = {}
    missing = _tr("不可用 · {route}").format(route=selected) if selected and selected not in names else ""
    choice.set_choices(names, selected, unavailable=missing)


class DailyProductionEditor(SwitchEditor):
    """Keep the production plan beside the daily switch, or under the text on narrow forms."""

    def __init__(self, description, config, key):
        super().__init__(description, config, key)
        self.choice = QueueChoice(
            {},
            None,
            _tr("选择生产方案"),
            self._select,
            before_open=self._refresh_plans,
            empty_message=_tr("请先在生产队列保存方案。"),
        )
        self.choice.setFixedHeight(32)
        self.choice.setAccessibleDescription(_tr("生产方案"))
        text = self._row_layout.itemAt(0)
        assert text is not None
        column = text.layout()
        assert isinstance(column, QVBoxLayout)
        self._text_column = column
        self._row_layout.setSpacing(16)
        self._control_box.setSpacing(12)
        self._control_box.insertWidget(1, self.choice)
        self.choice.hide()
        self._apply_theme()
        theme.changed.connect(self._apply_theme)
        self.value_changed.connect(self._sync_plan)

    def _apply_theme(self):
        self.choice.setStyleSheet(queue_style())

    def _refresh_plans(self):
        _load_plan_choices(self.choice, self.config.get(PLAN_KEY, ""))

    def _select(self, name):
        self.config[PLAN_KEY] = name
        self.choice.select(name)

    def _sync_plan(self):
        enabled = self.switch_button.isChecked()
        if enabled and self.isVisible():
            self._refresh_plans()
        self.choice.setVisible(enabled)

    def update_value(self):
        super().update_value()
        if self.isVisible():
            self._sync_plan()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_plan()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() == self.width():
            return
        if self.width() < 500:
            if self._text_column.indexOf(self.choice) < 0:
                self._text_column.addWidget(self.choice, 0, Qt.AlignmentFlag.AlignLeft)
            self.choice.setFixedWidth(min(240, max(1, self.width() - 110)))
        else:
            if self._control_box.indexOf(self.choice) < 0:
                self._control_box.insertWidget(1, self.choice)
            self.choice.setFixedWidth(min(208, round(self.width() * 0.28)))


class ProductionPlanEditor(QueueOptionEditor):
    """Read the plan names only when automatic production is on or the menu opens."""

    def __init__(self, description, config, key):
        super().__init__(
            description,
            config,
            key,
            (),
            placeholder=_tr("选择生产方案"),
            before_open=self.update_value,
            empty_message=_tr("请先在生产队列保存方案。"),
        )

    def showEvent(self, event):
        super().showEvent(event)
        self.update_value()

    def update_value(self):
        if self.isVisible():
            _load_plan_choices(self.choice, self.config.get(self.key, ""))


class ProductionModeEditor(QueueOptionEditor):
    """Keep checkpoint controls with the mode that uses them."""

    def __init__(self, description, options, config, key, task):
        super().__init__(description, config, key, options)
        self.task = task
        self.reset_progress = Button(_tr("重置定量进度"), size="small")
        self.column.addWidget(self.reset_progress, 0, Qt.AlignmentFlag.AlignRight)
        self.review_start = Button(_tr("核对上次开工"), size="small")
        self.column.addWidget(self.review_start, 0, Qt.AlignmentFlag.AlignRight)
        self.message = Label("", "secondary", word_wrap=True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.column.addWidget(self.message)
        self.reset_progress.clicked.connect(self._reset_target)
        self.review_start.clicked.connect(self._review_start)
        self.value_changed.connect(self._mode_changed)
        self._mode_changed()

    def update_value(self):
        super().update_value()
        self._mode_changed()

    def _mode_changed(self):
        self.message.hide()
        target = self.config.get(self.key) == TARGET
        self.reset_progress.setVisible(target)
        self._refresh_reset()

    def _can_reset(self):
        return self.config.get(self.key) == TARGET and self._can_review() and bool(self.config.get(QUEUE_KEY))

    def _refresh_reset(self, *_):
        self.reset_progress.setEnabled(self._can_reset())
        review = False
        if self.isVisible() and self._can_review():
            try:
                review = bool(pending_starts())
            except (OSError, ValueError) as exc:
                self._show_message(str(exc))
        self.review_start.setVisible(review)

    def _can_review(self):
        executor = self.task.executor
        return not (self.task.enabled or executor.current_job or executor.current_task or executor.exclusive_owner)

    @staticmethod
    def _start_label(record: PendingStart):
        account = account_label(record.account) or _tr("本机会话")
        building = _tr(BUILDINGS[record.building][0]) if record.building in BUILDINGS else record.building
        if record.number is not None:
            building += f" #{record.number}"
        product = _tr(HOME_PRODUCTS[record.product].name) if record.product in HOME_PRODUCTS else record.product
        slot = _tr("工位 {index}").format(index=record.index + 1)
        return f"{account} · {building} · {slot} · {product} × {record.quantity or 'MAX'}"

    def _review_start(self):
        if not self._can_review():
            return
        try:
            records = pending_starts()
            if not records:
                return
            record = records[0]
            if len(records) > 1:
                menu = QMenu(self.review_start)
                try:
                    options = {menu.addAction(self._start_label(r)): r for r in records}
                    selected = menu.exec(self.review_start.mapToGlobal(self.review_start.rect().bottomLeft()))
                    if selected is None:
                        return
                    record = options[selected]
                finally:
                    menu.deleteLater()
            dialog = Dialog(
                self,
                _tr("核对上次开工"),
                self._start_label(record) + "\n" + _tr("已核对游戏内的批次？确认后将解除该产品的开工保护。"),
                ok_text=_tr("确认"),
                cancel_text=_tr("取消"),
                danger=True,
            )
            try:
                if dialog.exec() and self._can_review() and record in pending_starts(record.account):
                    record.clear()
                    self._show_message(_tr("已解除上次开工保护。"))
            finally:
                dialog.deleteLater()
        except (OSError, ValueError) as exc:
            self._show_message(str(exc))
        finally:
            self._refresh_reset()

    def showEvent(self, event):
        super().showEvent(event)
        communicate.task.connect(self._refresh_reset)  # ty: ignore[missing-attribute]
        self._mode_changed()

    def hideEvent(self, event):
        communicate.task.disconnect(self._refresh_reset)  # ty: ignore[missing-attribute]
        super().hideEvent(event)

    def _show_message(self, text):
        self.message.setText(text)
        self.message.show()

    def _reset_target(self):
        if not self._can_reset():
            return
        account = session_account(self.task)
        label = account_label(account) or _tr("本机会话")
        dialog = Dialog(
            self,
            _tr("重置定量进度"),
            label + "\n" + _tr("确认已核对游戏内的批次？下次将从零排产。"),
            ok_text=_tr("确认"),
            cancel_text=_tr("取消"),
            danger=True,
        )
        try:
            if dialog.exec() and self._can_reset() and session_account(self.task) == account:
                self.task.clear_progress()
                self._show_message(_tr("已重置当前队列的定量进度。"))
        except (HomeReadError, OSError, ValueError) as exc:
            self._show_message(str(exc))
        finally:
            dialog.deleteLater()


class _RecipeRow(QWidget):
    def __init__(self, group, value):
        super().__init__()
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.group = group
        self.value = value  # None is a draft. It never enters the task config or a saved plan.
        row = value or {}
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(0, 0, 0, 0)
        self.body.setSpacing(3)
        self.selection = QHBoxLayout()
        self.selection.setSpacing(5)
        self.body.addLayout(self.selection)
        product = row.get("product")
        placeholder = _tr("选择配方")
        if product and (not isinstance(product, str) or product not in group.products):
            recipe = HOME_PRODUCTS.get(product) if isinstance(product, str) else None
            placeholder = _tr("不可用 · {product}").format(product=_tr(recipe.name) if recipe else product)
        self.product = QueueChoice(group.products, product, placeholder, lambda key: self._edit(product=key))
        self.selection.addWidget(self.product, 1)

        self.quantity = QSpinBox()
        require_focus_for_wheel(self.quantity)
        self.quantity.setButtonSymbols(QSpinBox.ButtonSymbols.NoButtons)
        self.quantity.setKeyboardTracking(False)
        self.quantity.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.quantity.setMaximum(MAX_REQUESTED_QUANTITY)
        self.quantity.setAccessibleName(_tr("生产数量"))
        self.quantity.setToolTip(_tr("生产数量"))
        self.quantity.setFixedWidth(69)
        self.selection.addWidget(self.quantity)
        self.max_button = QPushButton("MAX")
        self.max_button.setObjectName("productionMax")
        self.max_button.setCheckable(True)
        self.max_button.setFixedSize(50, 26)
        self.max_button.setAccessibleName(f"{_tr('生产数量')} · MAX")
        self.selection.addWidget(self.max_button)
        amount = row.get("quantity")
        self._last_quantity = amount if type(amount) is int else 1
        self.max_button.setChecked(amount is None)
        self._display_quantity()
        self.max_button.toggled.connect(self._toggle_max)
        self.quantity.valueChanged.connect(lambda quantity: self._edit(quantity=quantity))
        if (number_input := self.quantity.lineEdit()) is not None:
            number_input.textChanged.connect(group.editor._refresh_add_buttons)

        self.quality = QueueChoice(
            {"high": _tr("优先高品质"), "low": _tr("优先低品质")},
            row.get("quality", "high"),
            _tr("食材品质"),
            lambda key: self._edit(quality=key),
        )
        self.quality.setFixedWidth(
            max(self.quality.fontMetrics().horizontalAdvance(text) for text in self.quality.choices.values()) + 46
        )
        self.selection.addWidget(self.quality)
        self.controls = QueueActions(lambda offset: self.group.move_recipe(self, offset))
        self.selection.addLayout(self.controls)

    def _display_quantity(self):
        if self.value is None:
            with QSignalBlocker(self.max_button):
                self.max_button.setChecked(self.group.editor.config.get(MODE_KEY) != TARGET)
        maximum = self.max_button.isChecked()
        with QSignalBlocker(self.quantity):
            self.quantity.setSpecialValueText("—" if maximum else "")
            self.quantity.setMinimum(0 if maximum else 1)
            self.quantity.setValue(0 if maximum else self._last_quantity)
        self.quantity.setEnabled(not maximum)

    def _toggle_max(self, maximum):
        if maximum:
            self._last_quantity = self.quantity.value()
        self._display_quantity()
        self._edit(quantity=None if maximum else self.quantity.value())
        if not maximum:
            self.quantity.setFocus()
            self.quantity.selectAll()

    def _edit(self, **changes):
        if not self.group.can_edit() or self not in self.group.entries:
            return
        if "product" in changes:
            self.product.select(changes["product"])
        if self.product.key is None:
            return
        if "quality" in changes:
            self.quality.select(changes["quality"])
        if self.value is None:
            # The user can change mode between adding a draft and choosing its recipe.
            self._display_quantity()
            self.value = {
                **empty_production_row(),
                "building": self.group.key,
                "quantity": self.quantity.value() or None,
            }
        self.value = {**self.value, **changes}
        if "product" in changes:
            self.refresh(self.group.entries.index(self), True)
        self.group.editor._commit(structural=False)

    def is_complete(self):
        return self.product.key is not None and (self.max_button.isChecked() or self.quantity.hasAcceptableInput())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != self.width():
            # Wait until the parent layout has finished positioning the other rows.
            QTimer.singleShot(0, self, self._arrange)

    def _arrange(self):
        recipe = HOME_PRODUCTS.get(self.product.key)
        show_quality = bool(recipe and recipe.selectable_quality)
        # Keep the recipe legible when the task sidebar gets narrow.
        available = self.width() - self.quantity.width() - self.max_button.width() - 124 - 3 * self.selection.spacing()
        quality_width = self.quality.width() + self.selection.spacing()
        inline = not show_quality or available >= quality_width + 30
        if inline and self.selection.indexOf(self.quality) < 0:
            self.selection.insertWidget(3, self.quality)
        elif not inline and self.body.indexOf(self.quality) < 0:
            self.body.addWidget(self.quality, 0, Qt.AlignmentFlag.AlignLeft)
        self.quality.setVisible(show_quality)
        self.controls.set_compact(available - (quality_width if show_quality and inline else 0) < 98)

    def refresh(self, index, editable):
        name = self.product.label
        self.product.setEnabled(editable)
        can_edit_amount = editable and self.product.key is not None
        self.max_button.setEnabled(can_edit_amount)
        self.quantity.setEnabled(can_edit_amount and not self.max_button.isChecked())
        self.quality.setEnabled(editable)
        self.controls.refresh(name, index, len(self.group.entries), editable)
        self._arrange()


def _move_item(items, layout, item, offset):
    index = items.index(item)
    if offset and not 0 <= index + offset < len(items):
        return
    items.pop(index)
    layout.removeWidget(item)
    if offset:
        items.insert(index + offset, item)
        layout.insertWidget(index + offset, item)
    else:
        item.hide()
        item.deleteLater()


class _BuildingGroup(QFrame):
    def __init__(self, editor, key):
        super().__init__()
        self.setObjectName("productionBuilding")
        self.products = {k: _tr(recipe.name) for k, recipe in HOME_PRODUCTS.items() if key in recipe.buildings}
        self.editor = editor
        self.key = key
        self.name = _tr(BUILDINGS[key][0]) if key in BUILDINGS else key or _tr("选择建筑")
        self.entries = []
        body = QVBoxLayout(self)
        body.setContentsMargins(10, 10, 10, 10)
        body.setSpacing(8)
        header = QHBoxLayout()
        header.setSpacing(6)
        body.addLayout(header)
        self.toggle = Button(icon="chevron-down", variant="tonal", size="small")
        self.toggle.setCheckable(True)
        self.toggle.toggled.connect(self._collapse)
        header.addWidget(self.toggle)
        header.addStretch()
        self.add_button = Button(_tr("新增配方"), size="small")
        self.add_button.clicked.connect(lambda: editor._append_recipe(self))
        header.addWidget(self.add_button)
        self.controls = QueueActions(lambda offset: editor._move_group(self, offset))
        header.addLayout(self.controls)
        self.contents = QWidget()
        self.rows = QVBoxLayout(self.contents)
        self.rows.setContentsMargins(0, 0, 0, 0)
        self.rows.setSpacing(6)
        body.addWidget(self.contents)

    def can_edit(self):
        return not self.editor.task.enabled and self in self.editor._groups

    def _collapse(self, collapsed):
        self.contents.setVisible(not collapsed)
        self.toggle.set_icon("chevron-right" if collapsed else "chevron-down")

    def _update_title(self):
        self.toggle.setText(f"{self.name}  ({len(self.entries)})")

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.oldSize().width() != self.width():
            QTimer.singleShot(0, self, self._arrange_header)

    def _arrange_header(self):
        self.controls.set_compact(
            self.contentsRect().width() - 20 < self.toggle.sizeHint().width() + self.add_button.sizeHint().width() + 124
        )

    def append(self, value):
        entry = _RecipeRow(self, value)
        self.entries.append(entry)
        self.rows.addWidget(entry)
        return entry

    def move_recipe(self, entry, offset):
        if not self.can_edit() or entry not in self.entries:
            return
        if len(self.entries) == 1 and offset == 0:
            self.editor._move_group(self, 0)
            return
        _move_item(self.entries, self.rows, entry, offset)
        self.editor._commit()

    def refresh(self, index, editable):
        self._update_title()
        self.controls.refresh(self.name, index, len(self.editor._groups), editable)
        for position, entry in enumerate(self.entries):
            entry.refresh(position, editable)


class ProductionQueueEditor(QueueEditor):
    def __init__(self, description, config, key, task):
        super().__init__(description, config, key, add_text=_tr("新增建筑"), variant="tonal")
        self.task = task
        self.plans_file = PRODUCTION_PLANS_FILE
        self._groups = []
        self._running = None
        self._saved_rows = list(config.get(key) or [])
        self.title_label.setText(_tr("产品队列"))
        self.rows.setSpacing(10)
        self.building_menu = QMenu(self.add_button)
        for key_name, (name, _) in BUILDINGS.items():
            self.building_menu.addAction(_tr(name)).setData(key_name)
        self.building_menu.triggered.connect(lambda action: self._append_building(action.data()))
        self.add_button.clicked.connect(
            lambda: self.building_menu.popup(self.add_button.mapToGlobal(self.add_button.rect().bottomLeft()))
        )

    def _apply_theme(self):
        colors = theme.tokens()
        background = colors["control_pressed"] if theme.is_dark() else "#F7F8FA"
        accent = theme.accent().name()
        self.setStyleSheet(
            queue_style()
            + QUANTITY_STYLE
            + f"""
            QFrame#productionBuilding {{ background: {background}; border: 1px solid {colors["border"]}; border-radius: 12px; }}
            QPushButton#productionMax {{ border-radius: 13px; font-size: 11px; font-weight: 600; }}
            QPushButton#productionMax:checked:enabled {{ background: {accent}; border-color: {accent}; color: white; }}
            """
        )

    def _check_running(self, task=None):
        if task is not None and task is not self.task:
            return
        if self._running != self.task.enabled:
            self._refresh_controls()

    def showEvent(self, event):
        super().showEvent(event)
        communicate.task.connect(self._check_running)  # ty: ignore[missing-attribute]
        # The framework builds forms even when the running task opens on the info tab.
        if self._running is None:
            self.update_value()
        else:
            self._check_running()

    def hideEvent(self, event):
        communicate.task.disconnect(self._check_running)  # ty: ignore[missing-attribute]
        super().hideEvent(event)

    def _choose_plan(self, *, saving):
        if self.task.enabled:
            return
        self.message.hide()
        try:
            rows = list(self._saved_rows)
            if saving:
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
        except HomeReadError as exc:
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
        except HomeReadError as exc:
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

    def _commit(self, *, structural=True):
        # Keep the saved row order for progress keys. The scheduler groups visits at runtime.
        rows = [entry.value for group in self._groups for entry in group.entries if entry.value is not None]
        if rows != self._saved_rows:
            self.update_config(rows)
            self._sync_config()
        if structural:
            self._refresh_controls()
        else:
            self._refresh_add_buttons()

    def _group_for_append(self, key):
        if not self._groups or self._groups[-1].key != key:
            group = _BuildingGroup(self, key)
            self._groups.append(group)
            self.rows.addWidget(group)
        return self._groups[-1]

    def _append_building(self, key):
        if self._can_append():
            self._append_recipe(self._group_for_append(key))

    def _append_recipe(self, group):
        if not group.can_edit() or not self._can_append():
            return
        self.message.hide()
        group.toggle.setChecked(False)
        entry = group.append(None)
        self._refresh_controls()
        entry.product.setFocus()

    def _move_group(self, group, offset):
        if not group.can_edit():
            return
        if not offset and sum(entry.value is not None for entry in group.entries) > 1:
            dialog = Dialog(
                self,
                _tr("移除建筑"),
                _tr("确认移除「{building}」下的所有配方？").format(building=group.name),
                ok_text=_tr("移除"),
                cancel_text=_tr("取消"),
                danger=True,
            )
            try:
                if not dialog.exec() or not group.can_edit():
                    return
            finally:
                dialog.deleteLater()
        _move_item(self._groups, self.rows, group, offset)
        # Moving/removing a group can bring two sections of the same building together.
        for index in range(len(self._groups) - 1, 0, -1):
            left, right = self._groups[index - 1], self._groups[index]
            if left.key == right.key:
                for entry in right.entries:
                    entry.group = left
                    left.entries.append(entry)
                    left.rows.addWidget(entry)
                left.toggle.setChecked(False)
                _move_item(self._groups, self.rows, right, 0)
        self._commit()

    def _can_append(self):
        return not self.task.enabled and all(entry.is_complete() for group in self._groups for entry in group.entries)

    def _refresh_add_buttons(self):
        ready = self._can_append()
        self.add_button.setEnabled(ready)
        self.save_button.setEnabled(ready and bool(self._saved_rows))
        for group in self._groups:
            group.add_button.setEnabled(ready)

    def _refresh_controls(self):
        self._running = self.task.enabled
        editable = not self._running
        self._refresh_add_buttons()
        self.load_button.setEnabled(editable)
        for index, group in enumerate(self._groups):
            group.refresh(index, editable)

    def update_value(self):
        self.message.hide()
        self._sync_config()
        if self._groups and self._saved_rows == [entry.value for group in self._groups for entry in group.entries]:
            self._check_running()
            return
        self._groups.clear()
        while (item := self.rows.takeAt(0)) is not None:
            if (widget := item.widget()) is not None:
                widget.hide()
                widget.deleteLater()
        for value in self._saved_rows:
            row = value if isinstance(value, dict) else {}
            key = row.get("building")
            self._group_for_append(key if isinstance(key, str) else "").append(row)
        self._refresh_controls()
