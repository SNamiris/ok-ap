"""Ordered route and patrol queues with named plans."""

from ok import og
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.tasks.config_editors import ConfigEditor
from ok.util.config import Config
from PySide6.QtWidgets import QHBoxLayout, QWidget

from src.core.user_data import PATROL_PLANS_FILE
from src.gui.queue_editor import QueueActions, QueueChoice, QueueEditor
from src.gui.queue_plan_dialogs import choose_plan_name, confirm_overwrite
from src.route import store


def _tr(text: str) -> str:
    return og.app.tr(text) if og.app is not None else text


class _QueueRow(QWidget):
    def __init__(self, editor, index):
        super().__init__()
        self.index = index
        self.title = f"{editor.item_label} {index + 1}"
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(Label(str(index + 1), "secondary"))
        self.choice = QueueChoice(
            {},
            None,
            editor.placeholder,
            lambda key: editor._select(self, key),
            before_open=editor.refresh_choices,
            empty_message=editor.empty_message,
        )
        layout.addWidget(self.choice, 1)
        self.controls = QueueActions(lambda offset: editor._edit(index, offset))
        layout.addLayout(self.controls)

    def refresh(self, choices, key, count):
        missing = _tr("不可用 · {route}").format(route=key) if key and key not in choices else ""
        self.choice.set_choices(choices, key, unavailable=missing)
        self.choice.setAccessibleName(f"{self.title} · {self.choice.label}")
        self.controls.refresh(self.title, self.index, count, removable=bool(key) or count > 1)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.controls.set_compact(self.width() < 300)


class RouteQueueEditor(QueueEditor):
    def __init__(self, description, config, key, provider, repeat_key, *, patrol=False, cycle_time_key=None):
        super().__init__(description, config, key, add_text=_tr("新增"))
        self.provider = provider
        self.repeat_key = repeat_key
        self.cycle_time_key = cycle_time_key
        self.patrol = patrol
        self.plans_file = PATROL_PLANS_FILE if patrol else store.ROUTE_PLANS_FILE
        self.item_label = _tr("巡游") if patrol else _tr("路线")
        self.placeholder = _tr("请选择巡游路线") if patrol else _tr("选择路线")
        self.empty_message = (
            _tr("请先在巡游管理中添加途径点。") if patrol else _tr("请先在路线管理中录制路线，再选择路线。")
        )
        self._choices = None
        self._shown = []
        self.add_button.clicked.connect(self._append)

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_choices()

    def refresh_choices(self):
        # Recheck availability after editing a route or when opening a menu. Local
        # edits use the same names without re-reading manifests or segment headers.
        choices = self.provider()
        changed = choices != self._choices
        if changed:
            self._choices = choices
        self._sync_rows(self._values(), refresh_labels=changed)

    def _values(self):
        # Leave a blank selector for the first entry, including after a reset.
        return [key if isinstance(key, str) else "" for key in self.config.get(self.key, [])] or [""]

    def _save(self, values):
        self.message.hide()
        self.update_config([] if values == [""] else values)
        self._sync_rows(self._values())

    def _append(self):
        self._save([*self._values(), ""])
        item = self.rows.itemAt(self.rows.count() - 1)
        row = item.widget() if item is not None else None
        if isinstance(row, _QueueRow):
            row.choice.setFocus()

    def _select(self, row, key):
        item = self.rows.itemAt(row.index)
        if item is None or item.widget() is not row:
            return
        values = self._values()
        values[row.index] = key
        self._save(values)

    def _edit(self, index, offset):
        values = self._values()
        if not 0 <= index < len(values) or not 0 <= index + offset < len(values):
            return
        value = values.pop(index)
        if offset:
            values.insert(index + offset, value)
        self._save(values)

    def update_value(self):
        self.message.hide()
        if self._choices is not None:
            self._sync_rows(self._values())

    def _sync_rows(self, values, *, refresh_labels=False):
        previous = self._shown
        if not refresh_labels and previous == values:
            return
        while self.rows.count() > len(values):
            item = self.rows.takeAt(self.rows.count() - 1)
            row = item.widget() if item is not None else None
            if row is not None:
                row.hide()
                row.deleteLater()
        for index, value in enumerate(values):
            # Moving the end of the list changes which row can move down.
            last_changed = (index == len(previous) - 1) != (index == len(values) - 1)
            if index == self.rows.count():
                self.rows.addWidget(_QueueRow(self, index))
            elif not refresh_labels and not last_changed and value == previous[index]:
                continue
            item = self.rows.itemAt(index)
            row = item.widget() if item is not None else None
            if isinstance(row, _QueueRow):
                row.refresh(self._choices, value, len(values))
        self._shown = list(values)

    def _plan_name(self, names, saving):
        prompt = (
            _tr("读取后将替换当前巡游队列。") if self.patrol else _tr("读取后将替换当前路线队列、地图难度和循环设置。")
        )
        return choose_plan_name(self, names, saving=saving, load_prompt=prompt)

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
            if not confirm_overwrite(self, name):
                return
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
        self.refresh_choices()
        parent = self.parentWidget()
        if parent is not None:
            for editor in parent.findChildren(ConfigEditor):
                if editor is not self and editor.config is self.config and editor.key in changes:
                    editor.update_value()
                    editor.value_changed.emit(changes[editor.key])
        self.value_changed.emit(queue)
        self._show_message(_tr("已读取方案「{name}」。").format(name=name))
