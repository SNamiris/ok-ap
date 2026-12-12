"""一次性任务的有序选择列表，以及路线和巡游的方案管理。"""

from ok import og
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.tasks.config_editors import ConfigEditor
from ok.util.config import Config
from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QStandardItemModel
from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget

from src.core.user_data import PATROL_PLANS_FILE
from src.route import store


def _tr(text: str) -> str:
    return og.app.tr(text) if og.app is not None else text


class _QueueChoice(ComboBox):
    def __init__(self, editor):
        super().__init__()
        self.empty_message = editor.empty_message
        self.provider = editor.provider
        self.setPlaceholderText(_tr(editor.placeholder))
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(80)

    def showPopup(self):
        self.refresh(self.provider(), self.currentData())
        super().showPopup()

    def refresh(self, choices, selected):
        # Opening the menu or returning from route management must never silently
        # substitute the first available route for a missing one.
        with QSignalBlocker(self):
            self.clear()
            for key, label in choices.items():
                self.addItem(label, key)
            model = self.model()
            if selected and selected not in choices:
                self.addItem(_tr("不可用 · {route}").format(route=selected), selected)
                if isinstance(model, QStandardItemModel):
                    item = model.item(self.count() - 1)
                    if item is not None:
                        item.setEnabled(False)
            if not choices:
                self.addItem(_tr(self.empty_message))
                if isinstance(model, QStandardItemModel):
                    item = model.item(self.count() - 1)
                    if item is not None:
                        item.setEnabled(False)
            self.setCurrentIndex(self.findData(selected) if selected else -1)
            self.setToolTip(self.currentText() or (self.placeholderText() if choices else self.itemText(0)))


class _QueueRow(QWidget):
    def __init__(self, editor, index):
        super().__init__()
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(Label(str(index + 1), "secondary"))
        self.combo = _QueueChoice(editor)
        label = _tr(editor.item_label)
        self.combo.setAccessibleName(f"{label} {index + 1}")
        self.combo.currentIndexChanged.connect(lambda: editor._select(index, self))
        layout.addWidget(self.combo, 1)
        self.quality = None
        if editor.quality_labels:
            self.quality = ComboBox()
            self.quality.setAccessibleName(f"{_tr('食材品质')} {index + 1}")
            for key, text in editor.quality_labels.items():
                self.quality.addItem(_tr(text), key)
            self.quality.currentIndexChanged.connect(lambda: editor._select(index, self))
            layout.addWidget(self.quality)

        def action(symbol, label, offset):
            button = Button(symbol, size="small")
            button.setToolTip(_tr(label))
            button.setAccessibleName(f"{_tr(label)} {index + 1}")
            button.clicked.connect(lambda: editor._edit(index, offset))
            layout.addWidget(button)
            return button

        self.up = action("↑", "上移", -1)
        self.down = action("↓", "下移", 1)
        self.remove = action("×", "移除", 0)


class OrderedQueueEditor(ConfigEditor):
    def __init__(
        self, description, config, key, provider, *, item_label, placeholder, empty_message="", quality_labels=None
    ):
        super().__init__(description, config, key)
        self.provider = provider
        self.quality_labels = quality_labels
        self.item_label = item_label
        self.placeholder = placeholder
        self.empty_message = empty_message
        # Use the full width below the title so long names can be elided.
        root_layout = self.layout()
        first_item = root_layout.itemAt(0) if root_layout is not None else None
        column = first_item.layout() if first_item is not None else None
        if root_layout is not None:
            root_layout.removeItem(self._control_box)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(6)
        actions = QHBoxLayout()
        self.add_button = Button(_tr("新增"))
        self.add_button.clicked.connect(self._append)
        actions.addWidget(self.add_button)
        self._add_plan_actions(actions)
        actions.addStretch()
        self.message = Label("", "secondary", word_wrap=True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        if isinstance(column, QVBoxLayout):
            column.addLayout(self.rows)
            column.addLayout(actions)
            column.addWidget(self.message)
        self.message.hide()
        self.update_value()

    def _add_plan_actions(self, actions):
        """路线类任务额外提供保存和读取方案。"""

    def showEvent(self, event):
        super().showEvent(event)
        self.update_value()

    def _values(self):
        # Leave a blank selector for the first entry, including after a reset.
        return [key if isinstance(key, str) else "" for key in self.config.get(self.key, [])] or [""]

    def _save(self, values):
        self.message.hide()
        self.update_config([] if values == [""] else values)

    def _append(self):
        self._save([*self._values(), ""])
        self.update_value()
        item = self.rows.itemAt(self.rows.count() - 1)
        row = item.widget() if item is not None else None
        if isinstance(row, _QueueRow):
            row.combo.setFocus()

    def _select(self, index, row):
        values = self._values()
        value = row.combo.currentData() or ""
        if row.quality is not None:
            row.quality.setEnabled(bool(value))
            if value:
                value = f"{value}:{row.quality.currentData()}"
        values[index] = value
        row.combo.setToolTip(row.combo.currentText())
        row.remove.setEnabled(bool(values[index]) or len(values) > 1)
        self._save(values)

    def _edit(self, index, offset):
        values = self._values()
        value = values.pop(index)
        if offset:
            values.insert(index + offset, value)
        self._save(values)
        self.update_value()

    def update_value(self):
        self.message.hide()
        values = self._values()
        choices = self.provider()
        while self.rows.count() > len(values):
            item = self.rows.takeAt(self.rows.count() - 1)
            row = item.widget() if item is not None else None
            if row is not None:
                row.hide()
                row.deleteLater()
        for index, value in enumerate(values):
            if index == self.rows.count():
                self.rows.addWidget(_QueueRow(self, index))
            item = self.rows.itemAt(index)
            row = item.widget() if item is not None else None
            if isinstance(row, _QueueRow):
                if row.quality is not None:
                    # 菜名和食材偏好作为一个队列项移动，重复的菜名可以有不同偏好。
                    value, separator, quality = value.partition(":")
                    with QSignalBlocker(row.quality):
                        row.quality.setCurrentIndex(row.quality.findData(quality if separator else "high"))
                        row.quality.setEnabled(bool(value))
                row.combo.refresh(choices, value)
                row.up.setEnabled(index > 0)
                row.down.setEnabled(index + 1 < len(values))
                row.remove.setEnabled(bool(value) or len(values) > 1)


class RouteQueueEditor(OrderedQueueEditor):
    def __init__(self, description, config, key, provider, repeat_key, *, patrol=False, cycle_time_key=None):
        self.repeat_key = repeat_key
        self.cycle_time_key = cycle_time_key
        self.patrol = patrol
        self.plans_file = PATROL_PLANS_FILE if self.patrol else store.ROUTE_PLANS_FILE
        super().__init__(
            description,
            config,
            key,
            provider,
            item_label="巡游" if patrol else "路线",
            placeholder="请选择巡游路线" if patrol else "选择路线",
            empty_message="请先在巡游管理中添加途径点。" if patrol else "请先在路线管理中录制路线，再选择路线。",
        )

    def _add_plan_actions(self, actions):
        self.save_button = Button(_tr("保存方案"))
        self.save_button.clicked.connect(lambda: self._choose_plan(saving=True))
        actions.addWidget(self.save_button)
        self.load_button = Button(_tr("读取方案"))
        self.load_button.clicked.connect(lambda: self._choose_plan(saving=False))
        actions.addWidget(self.load_button)

    def _show_message(self, text):
        self.message.setText(text)
        self.message.show()

    def _plan_name(self, names, saving):
        title = self.save_button.text() if saving else self.load_button.text()
        if saving:
            prompt = _tr("输入新方案名称，或选择要覆盖的方案。")
        elif self.patrol:
            prompt = _tr("读取后将替换当前巡游队列。")
        else:
            prompt = _tr("读取后将替换当前路线队列、地图难度和循环设置。")
        dialog = Dialog(self, title, prompt, ok_text=title, cancel_text=_tr("取消"))
        choice = ComboBox(names)
        choice.setAccessibleName(_tr("方案名称"))
        if saving:
            choice.setEditable(True)
            choice.setInsertPolicy(ComboBox.InsertPolicy.NoInsert)
            choice.setCurrentIndex(-1)
            dialog.ok_button.setEnabled(False)
            choice.currentTextChanged.connect(lambda text: dialog.ok_button.setEnabled(bool(text.strip())))
        dialog.body.addWidget(choice)
        QTimer.singleShot(0, choice.setFocus)
        try:
            return choice.currentText().strip() if dialog.exec() else ""
        finally:
            dialog.deleteLater()

    def _choose_plan(self, *, saving):
        self.message.hide()
        if saving:
            for position, key in enumerate(self._values(), 1):
                if not key:
                    text = (
                        _tr("请为队列第 {number} 项选择巡游。")
                        if self.patrol
                        else _tr("请为队列第 {number} 项选择路线。")
                    )
                    self._show_message(text.format(number=position))
                    return
        try:
            names = store.route_plan_names(path=self.plans_file)
            if not saving and not names:
                self._show_message(_tr("尚未保存巡游方案。") if self.patrol else _tr("尚未保存路线方案。"))
                return
            name = self._plan_name(names, saving)
            if not name:
                return
            if saving:
                self._save_plan(name)
            else:
                self._load_plan(name)
        except ValueError:
            self._show_message(_tr("路线方案格式有误，请检查 {path}。").format(path=self.plans_file))
        except (OSError, KeyError) as exc:
            self._show_message(_tr("无法访问路线方案。{error}").format(error=exc))

    def _save_plan(self, name):
        queue = self._values()
        repeat = self.config.get(self.repeat_key, False) if self.repeat_key else False
        min_cycle_ms = self.config.get(self.cycle_time_key, 0) if self.cycle_time_key else None
        levels = None if self.patrol else store.configured_difficulties(self.config)
        options = {"path": self.plans_file, "min_cycle_ms": min_cycle_ms, "map_difficulties": levels}
        if not store.save_route_plan(name, queue, repeat, **options):
            dialog = Dialog(
                self,
                _tr("保存方案"),
                _tr("覆盖已有方案「{name}」？").format(name=name),
                ok_text=_tr("覆盖"),
                cancel_text=_tr("取消"),
                danger=True,
            )
            dialog.message_label.setTextFormat(Qt.TextFormat.PlainText)
            try:
                if not dialog.exec():
                    return
            finally:
                dialog.deleteLater()
            store.save_route_plan(name, queue, repeat, overwrite=True, **options)
        self._show_message(_tr("已保存方案「{name}」。").format(name=name))

    def _load_plan(self, name):
        plan = store.load_route_settings(name, path=self.plans_file)
        queue = plan["queue"]
        changes = {self.key: queue}
        if self.cycle_time_key:
            changes[self.cycle_time_key] = plan.get("min_cycle_ms", 0)
        if not self.patrol:
            levels = plan.get("map_difficulties", {})
            for area, key in store.MAP_DIFFICULTY_KEYS.items():
                changes[key] = store.DIFFICULTIES[levels.get(str(area), 0)]
        if self.repeat_key:
            changes[self.repeat_key] = plan["repeat"]
        self.config.update(changes)
        if isinstance(self.config, Config):
            self.config.save_file()
        self.update_value()
        parent = self.parentWidget()
        if parent is not None:
            for editor in parent.findChildren(ConfigEditor):
                if editor is not self and editor.config is self.config and editor.key in changes:
                    editor.update_value()
                    editor.value_changed.emit(changes[editor.key])
        self.value_changed.emit(queue)
        self._show_message(_tr("已读取方案「{name}」。").format(name=name))
