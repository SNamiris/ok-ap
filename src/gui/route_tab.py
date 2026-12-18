from concurrent.futures import CancelledError
from typing import cast

from ok import Icon, TaskDisabledException
from ok.core.events import communicate
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.tasks.tasks_page import start_pending, start_task, stop_task
from ok.ui.qt.widget.CustomTab import CustomTab
from PySide6.QtCore import QEvent, QObject, QSignalBlocker, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QHBoxLayout, QLineEdit, QListWidget, QListWidgetItem, QSizePolicy

from src.data.game_map import map_catalog
from src.route.base_scheduler import RoutePause
from src.route.registry import route_labels
from src.route.store import DisconnectedSegment, route_store
from src.route.task import RecordingControl, TaskEventBus
from src.super_queue.model import new_id
from src.tasks.onetime.run_route_task import RunRouteTask
from src.tasks.onetime.super_queue_task import SuperQueueTask


def remove_from_current_queue(tab, preset, key):
    """Remove all occurrences from the manual launcher's current queue only."""
    task = tab.get_task(preset) if tab.executor else None
    if task is None or task.config is None:
        return
    queue = task.config.get(preset.route_config_key)
    if isinstance(queue, list) and key in queue:
        task.config[preset.route_config_key] = [item for item in queue if item != key]


def start_single_route(task, tab, key, *, kind="route"):
    """Run the editor selection once, including when startup waits for the game."""
    if task.enabled or task.running or start_pending(task):
        return
    request_id = task.queue_request_id = new_id()
    task.pending_plan = None
    task.trial = False
    task.single_kind = kind
    task.single_route_key = key

    def clear_request(changed):
        if changed is not task:
            return
        if task.queue_request_id != request_id:
            cast(TaskEventBus, communicate).task.disconnect(clear_request)
            return
        if not task.single_route_key or (not task.enabled and not start_pending(task)):
            task.single_route_key = None
            if not task.enabled and not task.running:
                task.single_kind = ""
                task.queue_request_id = None
            cast(TaskEventBus, communicate).task.disconnect(clear_request)

    cast(TaskEventBus, communicate).task.connect(clear_request)
    try:
        start_task(task, tab)
    finally:
        clear_request(task)


class _RouteSignals(QObject):
    progress = Signal(str, str)
    finished = Signal(object, object)


class _NewRouteDialog(Dialog):
    def __init__(self, page):
        super().__init__(
            page,
            page.tr("新建路线"),
            page.tr("请先在游戏中站到起始传送点旁。"),
            ok_text=page.tr("创建路线"),
            cancel_text=page.tr("取消"),
        )
        self.name_edit = QLineEdit()
        self.name_edit.setAccessibleName(page.tr("路线名称"))
        self.body.addWidget(Label(page.tr("路线名称")))
        self.body.addWidget(self.name_edit)
        self.route_type = ComboBox()
        self.route_type.setAccessibleName(page.tr("路线类型"))
        for key, spec in page.route_task.new_route_types.items():
            self.route_type.addItem(page.tr(spec["name"]), key)
        self.body.addWidget(Label(page.tr("路线类型")))
        self.body.addWidget(self.route_type)
        self.ok_button.setEnabled(False)
        self.name_edit.textChanged.connect(lambda: self.ok_button.setEnabled(self.validate()))
        self.name_edit.returnPressed.connect(self.accept)

    def validate(self):
        return bool(self.name_edit.text().strip() and self.route_type.currentData())


class _NewSubrouteDialog(Dialog):
    def __init__(self, page):
        super().__init__(
            page,
            page.tr("新增子路线"),
            page.tr("请先在游戏中站到新子路线的起始传送点旁。"),
            ok_text=page.tr("添加子路线"),
            cancel_text=page.tr("取消"),
        )
        self.name_edit = QLineEdit()
        self.name_edit.setAccessibleName(page.tr("子路线名称"))
        self.name_edit.setPlaceholderText(page.tr("可选，留空使用传送点名称"))
        self.body.addWidget(Label(page.tr("子路线名称")))
        self.body.addWidget(self.name_edit)
        self.name_edit.returnPressed.connect(self.accept)
        QTimer.singleShot(0, self.name_edit.setFocus)


class _SourceListPicker(Dialog):
    """Shared ordered picker for merging works or importing sub-routes."""

    def __init__(self, page, title, message, choices, *, ok_text, minimum_items, with_name=False, types=None):
        super().__init__(page, title, message, ok_text=ok_text, cancel_text=page.tr("取消"))
        self._minimum_items = minimum_items
        self.name_edit = None
        if with_name:
            self.name_edit = QLineEdit()
            self.name_edit.setAccessibleName(page.tr("路线名称"))
            self.name_edit.setPlaceholderText(page.tr("路线名称"))
            self.body.addWidget(Label(page.tr("路线名称")))
            self.body.addWidget(self.name_edit)
            self.name_edit.textChanged.connect(self._update_buttons)
            QTimer.singleShot(0, self.name_edit.setFocus)
        self.route_type = None
        if types:
            self.route_type = ComboBox()
            self.route_type.setAccessibleName(page.tr("路线类型"))
            for key, spec in types.items():
                self.route_type.addItem(page.tr(spec["name"]), key)
            self.body.addWidget(Label(page.tr("路线类型")))
            self.body.addWidget(self.route_type)
        picker = QHBoxLayout()
        self.source = ComboBox()
        self.source.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        for key, label in choices:
            self.source.addItem(label, key)
        picker.addWidget(self.source, 1)
        self.append_button = Button(page.tr("添加"))
        self.append_button.clicked.connect(self._add)
        self.append_button.setEnabled(bool(choices))
        picker.addWidget(self.append_button)
        self.body.addLayout(picker)
        self.selected = QListWidget()
        self.selected.setMaximumHeight(180)
        self.selected.currentRowChanged.connect(self._update_buttons)
        self.body.addWidget(self.selected)
        order = QHBoxLayout()
        self.up = Button(page.tr("上移"))
        self.down = Button(page.tr("下移"))
        self.remove = Button(page.tr("移除"))
        self.up.clicked.connect(lambda: self._move(-1))
        self.down.clicked.connect(lambda: self._move(1))
        self.remove.clicked.connect(self._remove)
        for btn in (self.up, self.down, self.remove):
            order.addWidget(btn)
        order.addStretch()
        self.body.addLayout(order)
        self._update_buttons()

    def _add(self):
        key = self.source.currentData()
        if not key:
            return
        item = QListWidgetItem(self.source.currentText())
        item.setData(Qt.ItemDataRole.UserRole, key)
        self.selected.addItem(item)
        self.selected.setCurrentRow(self.selected.count() - 1)
        self._update_buttons()

    def _move(self, offset):
        row = self.selected.currentRow()
        target = row + offset
        if not (0 <= row < self.selected.count() and 0 <= target < self.selected.count()):
            return
        item = self.selected.takeItem(row)
        self.selected.insertItem(target, item)
        self.selected.setCurrentRow(target)
        self._update_buttons()

    def _remove(self):
        row = self.selected.currentRow()
        if row >= 0:
            self.selected.takeItem(row)
            self._update_buttons()

    def keys(self) -> list[str]:
        return [self.selected.item(i).data(Qt.ItemDataRole.UserRole) for i in range(self.selected.count())]

    def _update_buttons(self, *_):
        row = self.selected.currentRow()
        count = self.selected.count()
        self.up.setEnabled(row > 0)
        self.down.setEnabled(0 <= row < count - 1)
        self.remove.setEnabled(row >= 0)
        name_ok = self.name_edit is None or bool(self.name_edit.text().strip())
        type_ok = self.route_type is None or bool(self.route_type.currentData())
        self.ok_button.setEnabled(name_ok and type_ok and count >= self._minimum_items)


class MergeRoutesDialog(_SourceListPicker):
    def __init__(self, page, title, message, choices, *, ok_text, types=None):
        super().__init__(page, title, message, choices, ok_text=ok_text, minimum_items=2, with_name=True, types=types)


class ImportSubroutesDialog(_SourceListPicker):
    def __init__(self, page, title, message, choices, *, ok_text):
        super().__init__(page, title, message, choices, ok_text=ok_text, minimum_items=1, with_name=False)


class RouteTab(CustomTab):
    name = "路线管理"
    icon = Icon.GAME
    add_after_default_tabs = False

    def __init__(self, store=route_store):
        super().__init__()
        self.store = store
        self.route = self.job = self.control = None
        self.subroute_index = 0
        self.type_labels = {}
        self.phase = "idle"
        self.signals = _RouteSignals()
        self.signals.progress.connect(self._progress)
        self.signals.finished.connect(self._finished)
        row = QHBoxLayout()
        row.addWidget(Label(self.tr("路线"), "subtitle"))
        self.routes = ComboBox()
        self.routes.setAccessibleName(self.tr("路线"))
        self.routes.currentIndexChanged.connect(self._select)
        row.addWidget(self.routes, 1)
        self.new = Button(self.tr("新建路线"))
        self.new.clicked.connect(self._new)
        row.addWidget(self.new)
        self.merge = Button(self.tr("合并路线"))
        self.merge.clicked.connect(self._merge)
        row.addWidget(self.merge)
        self.share = Button(self.tr("分享"))
        self.share.clicked.connect(self._share)
        row.addWidget(self.share)
        self.run_button = Button(self.tr("运行路线"), variant="primary")
        self.run_button.setToolTip(self.tr("仅运行所选路线一次。多路线和循环请在「超级队列」中设置。"))
        self.run_button.clicked.connect(self._run_route)
        row.addWidget(self.run_button)
        self.addLayout(row)
        details = QHBoxLayout()
        self.route_type = ComboBox()
        self.route_type.setAccessibleName(self.tr("路线类型"))
        self.route_type.activated.connect(self._change_type)
        details.addWidget(self.route_type)
        self.origin = Label("", "secondary", word_wrap=True)
        self.origin.setTextFormat(Qt.TextFormat.PlainText)
        details.addWidget(self.origin, 1)
        self.addLayout(details)
        sub_row = QHBoxLayout()
        sub_row.addWidget(Label(self.tr("子路线")))
        self.subroutes = ComboBox()
        self.subroutes.setAccessibleName(self.tr("子路线"))
        self.subroutes.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.subroutes.currentIndexChanged.connect(self._select_subroute)
        sub_row.addWidget(self.subroutes, 1)
        self.add_subroute = Button(self.tr("新增子路线"))
        self.add_subroute.clicked.connect(self._new_subroute)
        sub_row.addWidget(self.add_subroute)
        self.import_subroute = Button(self.tr("导入"))
        self.import_subroute.setToolTip(self.tr("从已有路线导入子路线到当前路线"))
        self.import_subroute.clicked.connect(self._import_subroute)
        sub_row.addWidget(self.import_subroute)
        self.subroute_up = Button("↑")
        self.subroute_up.setToolTip(self.tr("上移子路线"))
        self.subroute_up.clicked.connect(lambda: self._move_subroute(-1))
        sub_row.addWidget(self.subroute_up)
        self.subroute_down = Button("↓")
        self.subroute_down.setToolTip(self.tr("下移子路线"))
        self.subroute_down.clicked.connect(lambda: self._move_subroute(1))
        sub_row.addWidget(self.subroute_down)
        self.rename_subroute = Button(self.tr("重命名"))
        self.rename_subroute.clicked.connect(self._rename_subroute)
        sub_row.addWidget(self.rename_subroute)
        self.remove_subroute = Button(self.tr("删除"))
        self.remove_subroute.clicked.connect(self._remove_subroute)
        sub_row.addWidget(self.remove_subroute)
        self.addLayout(sub_row)
        self.config_error = Label("", "secondary", word_wrap=True)
        self.config_error.setTextFormat(Qt.TextFormat.PlainText)
        self.config_error.hide()
        self.add_widget(self.config_error)
        self.add_widget(
            Label(
                self.tr("站在当前子路线的起始传送点或上一点，点击「录制下一段」。保存时的角色坐标就是新终点。"),
                "secondary",
                word_wrap=True,
            )
        )
        self.segments = QListWidget()
        self.segments.setAccessibleName(self.tr("途径点"))
        self.segments.currentRowChanged.connect(self._buttons)
        self.add_widget(self.segments)
        line = QHBoxLayout()
        self.append = Button(self.tr("录制下一段"))
        self.redo = Button(self.tr("重录所选段"))
        self.preview = Button(self.tr("回放所选段"))
        self.append.clicked.connect(self._append_segment)
        self.redo.clicked.connect(lambda: self._record(self.segments.currentRow()))
        self.preview.clicked.connect(self._preview)
        for button in (self.append, self.redo, self.preview):
            line.addWidget(button)
        line.addStretch()
        self.open_folder = Button(self.tr("打开路线目录"))
        self.open_folder.clicked.connect(self._open_folder)
        line.addWidget(self.open_folder)
        self.delete = Button(self.tr("删除路线"))
        self.delete.clicked.connect(self._delete_route)
        line.addWidget(self.delete)
        self.addLayout(line)
        self.add_widget(
            Label(
                self.tr("普通路线使用内置策略。录制、回放和运行自定义路线时会执行 meta.py，请确认脚本可信。"),
                "secondary",
                word_wrap=True,
            )
        )
        controls = QHBoxLayout()
        self.save = Button(self.tr("结束并保存"), variant="primary")
        self.cancel = Button(self.tr("取消"))
        self.save.clicked.connect(self._save_recording)
        self.cancel.clicked.connect(self._cancel)
        for button in (self.save, self.cancel):
            controls.addWidget(button)
        controls.addStretch()
        self.addLayout(controls)
        self.message = Label("", "secondary", word_wrap=True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.add_widget(self.message)
        self.vBoxLayout.addStretch()
        self._buttons()

    @property
    def route_task(self):
        return self.get_task(SuperQueueTask) if self.executor else None

    def _busy(self, task):
        executor = self.executor
        # Cancellation clears current_task before the shared host finishes cleanup.
        return task is not None and (
            task.enabled
            or task.running
            or (executor is not None and executor.current_task is task)
            or start_pending(task)
        )

    def _running_selection(self, task):
        if not self.route or not self._busy(task):
            return False
        if getattr(task, "single_kind", "route") != "route":
            return False
        key = task.running_route_key or task.single_route_key
        return key == self.route.directory.name

    def _current_subroute(self):
        if not self.route or not (0 <= self.subroute_index < len(self.route.subroutes)):
            return None
        return self.route.subroutes[self.subroute_index]

    def _subroute_label(self, index, sub):
        area = map_catalog()[sub.area_id]
        waypoint = area.waypoint(sub.waypoint_id)
        title = sub.name or self.tr(waypoint.name)
        return f"{index + 1}. {title} · {self.tr(area.name)} ({len(sub.points)})"

    def _refresh(self, selected=None, index=None, subroute=None):
        previous_key = self.routes.currentData()
        selected = selected or previous_key
        if subroute is None and selected == previous_key:
            subroute = self.subroute_index
        self.routes.blockSignals(True)
        try:
            self.routes.clear()
            for key in self.store.folders():
                try:
                    route = self.store.load(key)
                    self.routes.addItem(route.name, key)
                except (OSError, ValueError, KeyError) as exc:
                    self.message.setText(str(exc))
            if self.routes.count():
                self.routes.setCurrentIndex(max(0, self.routes.findData(selected)))
        finally:
            self.routes.blockSignals(False)
        self._select(subroute=subroute or 0)
        if index is not None and 0 <= index < self.segments.count():
            self.segments.setCurrentRow(index)

    def showEvent(self, event):
        super().showEvent(event)
        cast(TaskEventBus, communicate).task.connect(self._buttons)
        if self.job is None:
            self._refresh()

    def hideEvent(self, event):
        cast(TaskEventBus, communicate).task.disconnect(self._buttons)
        super().hideEvent(event)

    def changeEvent(self, event):
        super().changeEvent(event)
        # Returning from an external editor should pick up new types and syntax fixes.
        if (
            event.type() == QEvent.Type.ActivationChange
            and self.isVisible()
            and self.isActiveWindow()
            and self.route
            and self.phase == "idle"
        ):
            self._show_types()
            self._buttons()

    def _show_types(self):
        self.type_labels = {}
        self.config_error.hide()
        self.origin.clear()
        self.route_type.clear()
        self.route_type.hide()
        route = self.route
        sub = self._current_subroute()
        if not route or not sub:
            return
        try:
            self.type_labels = route_labels(route)
        except (OSError, ValueError, SyntaxError) as exc:
            self.config_error.setText(
                self.tr("无法加载 {path}。请检查路线配置。{error}").format(path=route.meta_file, error=exc)
            )
            self.config_error.show()

        area = map_catalog()[sub.area_id]
        waypoint = area.waypoint(sub.waypoint_id)
        x, z = sub.origin
        label = self.tr("初始传送点 · {name}").format(name=self.tr(waypoint.name))
        name = self.type_labels.get(route.type_id)
        if name and len(self.type_labels) == 1:
            label = f"{self.tr(name)} · {label}"
        elif self.type_labels:
            for type_id, entry in self.type_labels.items():
                self.route_type.addItem(self.tr(entry), type_id)
            self.route_type.setCurrentIndex(self.route_type.findData(route.type_id))
            self.route_type.show()
            if not name:
                kind = self.tr("暂不支持此路线类型（{type}）").format(type=route.type_id)
                label = f"{kind} · {label}"
        text = f"{label} ({x:.1f}, {z:.1f})"
        if len(route.subroutes) > 1:
            text += "  ·  " + self.tr("{count} 条子路线 · 共 {points} 段").format(
                count=len(route.subroutes), points=len(route.points)
            )
        self.origin.setText(text)

    def _select(self, *_args, subroute=0):
        self.route = None
        self.subroute_index = 0
        self.segments.clear()
        with QSignalBlocker(self.subroutes):
            self.subroutes.clear()
        key = self.routes.currentData()
        if key:
            try:
                self.route = route = self.store.load(key)
                with QSignalBlocker(self.subroutes):
                    for idx, sub in enumerate(route.subroutes):
                        self.subroutes.addItem(self._subroute_label(idx, sub), idx)
                    self.subroute_index = max(0, min(subroute, len(route.subroutes) - 1))
                    self.subroutes.setCurrentIndex(self.subroute_index)
            except (OSError, ValueError, KeyError) as exc:
                self.message.setText(str(exc))
        self._load_subroute_segments()

    def _select_subroute(self, index):
        if self.route is None or not 0 <= index < len(self.route.subroutes):
            return
        self.subroute_index = index
        self._load_subroute_segments()

    def _load_subroute_segments(self):
        self.segments.clear()
        sub = self._current_subroute()
        if sub is not None:
            for number, point in enumerate(sub.points, 1):
                x, z = point.xz
                self.segments.addItem(self.tr("途径点 {number}（{x:.1f}, {z:.1f}）").format(number=number, x=x, z=z))
        self._show_types()
        if self.segments.count():
            self.segments.setCurrentRow(self.segments.count() - 1)
        self._buttons()

    def _change_type(self, index):
        type_id = self.route_type.itemData(index)
        if not self.route or type_id == self.route.type_id:
            return
        if self.phase != "idle" or self._busy(self.route_task) or type_id not in self.type_labels:
            self.route_type.setCurrentIndex(self.route_type.findData(self.route.type_id))
            return
        try:
            self.route = self.store.set_type(self.route, type_id)
            self.message.setText(self.tr("已保存路线。"))
            self._show_types()
            self._buttons()
        except (OSError, ValueError, KeyError) as exc:
            self.message.setText(str(exc))
            self._refresh(index=self.segments.currentRow())

    def _buttons(self, *_):
        idle = self.phase == "idle"
        task = self.route_task
        busy = self._busy(task)
        running = self._running_selection(task)
        available = idle and not busy and task is not None
        editable = available and self.route is not None and self.route.type_id in self.type_labels
        local_idle = idle and not busy and self.route is not None
        selected = self.segments.currentRow() >= 0
        sub_count = len(self.route.subroutes) if self.route is not None else 0
        self.new.setEnabled(available and bool(task.new_route_types))
        self.merge.setEnabled(idle and not busy and (task is None or bool(task.new_route_types)))
        self.share.setEnabled(local_idle)
        self.route_type.setEnabled(available and bool(self.type_labels))
        self.open_folder.setEnabled(self.route is not None)
        self.run_button.setText(self.tr("停止路线") if running else self.tr("运行路线"))
        self.run_button.setEnabled((idle and running) or (editable and self.route.runnable))
        self.delete.setEnabled(local_idle)
        self.routes.setEnabled(idle)
        self.subroutes.setEnabled(idle and self.route is not None)
        self.add_subroute.setEnabled(editable)
        self.import_subroute.setEnabled(local_idle)
        self.subroute_up.setEnabled(local_idle and self.subroute_index > 0)
        self.subroute_down.setEnabled(local_idle and 0 <= self.subroute_index < sub_count - 1)
        self.rename_subroute.setEnabled(local_idle)
        self.remove_subroute.setEnabled(local_idle and sub_count > 1)
        self.segments.setEnabled(idle)
        self.append.setEnabled(editable)
        self.redo.setEnabled(editable and selected)
        self.preview.setEnabled(editable and selected)
        self.save.setVisible(self.phase == "recording")
        self.cancel.setVisible(not idle)

    def _share(self):
        from src.gui.workshop_tab import share_work

        if self.route is None:
            return
        share_work(self, self.route.directory, "route")

    def _run_route(self):
        task = self.route_task
        executor = self.executor
        if not task or not executor or not self.route or not self.route.runnable or self.job is not None:
            return
        key = self.route.directory.name
        # The scheduler finishes any in-progress trigger check before starting the route.
        if self._running_selection(task):
            stop_task(task)
        elif (
            self._busy(task)
            or executor.current_job
            or executor.exclusive_owner
            or executor.current_task in executor.onetime_tasks
        ):
            self.message.setText(self.tr("请先停止正在运行的任务。"))
        elif self.route.type_id in self.type_labels:
            self.message.clear()
            start_single_route(task, self, key)
        self._buttons()

    def _open_folder(self):
        if self.route:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.route.directory.resolve())))

    def _delete_route(self):
        route = self.route
        if route is None or self.job is not None:
            return
        key = route.directory.name
        dialog = Dialog(
            self,
            self.tr("删除路线"),
            self.tr("将「{name}」和已录制的全部路段移到回收站？").format(name=route.name),
            ok_text=self.tr("删除路线"),
            cancel_text=self.tr("取消"),
            danger=True,
        )
        try:
            if not dialog.exec():
                return
        finally:
            dialog.deleteLater()
        task = self.route_task
        if self._busy(task):
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return
        try:
            self.store.delete(key)
        except (OSError, ValueError) as exc:
            self.message.setText(self.tr("删除路线失败。{error}").format(error=exc))
            return
        remove_from_current_queue(self, RunRouteTask, key)
        self._refresh()
        self.message.setText(self.tr("已将「{name}」移到回收站。").format(name=route.name))

    @Slot(str, str)
    def _progress(self, phase, text):
        self.phase = phase
        self.message.setText(text)
        self._buttons()

    def _launch(self, action, text):
        if self.job is not None:
            return
        if self.executor is None or getattr(self.executor.device_manager, "capture_method", None) is None:
            self.message.setText(self.tr("请先连接游戏窗口，再截图。"))
            return
        task = self.route_task
        if task is None:
            return
        if self._busy(task) or self.executor.current_task or self.executor.current_job or self.executor.exclusive_owner:
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return
        control = self.control = RecordingControl()
        signals = self.signals
        self.destroyed.connect(control.cancel.set)

        def work():
            return action(task, control)

        try:
            self._progress("working", text)
            self.job = self.executor.submit(work, name="Route editor")
            self.job.future.add_done_callback(lambda f: RouteTab._done(f, signals))
        except Exception as exc:
            self._finished(None, exc)

    @staticmethod
    def _done(future, signals):
        try:
            result = future.result()
        except Exception as exc:
            signals.finished.emit(None, exc)
        else:
            signals.finished.emit(result, None)

    @Slot(object, object)
    def _finished(self, result, error):
        if self.control:
            self.destroyed.disconnect(self.control.cancel.set)
        self.job = self.control = None
        added_subroute = bool(
            result
            and self.route
            and result.directory == self.route.directory
            and len(result.subroutes) > len(self.route.subroutes)
        )
        if isinstance(error, RoutePause):
            text = str(error)
        elif isinstance(error, (TaskDisabledException, CancelledError)):
            text = self.tr("已取消。")
        elif isinstance(error, DisconnectedSegment):
            text = self.tr("新终点离下一段起点太远，已保留原路段。请在下一段起点附近结束录制。")
        elif error:
            text = str(error)
        elif added_subroute:
            text = self.tr("子路线已添加，可点击「录制下一段」。")
        elif result and not result.points:
            text = self.tr("路线已创建，可点击「录制下一段」。")
        elif result:
            text = self.tr("已保存路线。")
        else:
            text = self.tr("已到达本段终点。")
        self._progress("idle", text)
        sub_index = self.subroute_index
        index = self.segments.currentRow()
        if added_subroute:
            sub_index = len(result.subroutes) - 1
            index = 0
        elif result and self.route and result.directory == self.route.directory:
            prev_sub = self._current_subroute()
            next_sub = result.subroutes[sub_index] if 0 <= sub_index < len(result.subroutes) else None
            if prev_sub and next_sub and len(next_sub.points) > len(prev_sub.points):
                index = len(next_sub.points) - 1
        elif result:
            sub_index = 0
            index = 0
        self._refresh(result.directory.name if result else None, index, subroute=sub_index)

    def _runnable_choices(self):
        choices = []
        for key in self.store.folders():
            try:
                route = self.store.load(key)
                if route.runnable:
                    area_names = "、".join(self.tr(map_catalog()[a].name) for a in route.areas)
                    suffix = (
                        self.tr("{count} 条子路线 · {points} 段").format(
                            count=len(route.subroutes), points=len(route.points)
                        )
                        if len(route.subroutes) > 1
                        else self.tr("{points} 段").format(points=len(route.points))
                    )
                    choices.append((key, f"{route.name} · {area_names} ({suffix})"))
            except (OSError, ValueError, KeyError):
                continue
        return choices

    def _new(self):
        dialog = _NewRouteDialog(self)
        try:
            if not dialog.exec():
                return
            name = dialog.name_edit.text().strip()
            type_id = dialog.route_type.currentData()
        finally:
            dialog.deleteLater()
        self._launch(
            lambda task, control: task.create_route(name, type_id, self.store, control=control),
            self.tr("正在读取初始传送点…"),
        )

    def _new_subroute(self):
        route = self.route
        if route is None:
            return
        dialog = _NewSubrouteDialog(self)
        try:
            if not dialog.exec():
                return
            name = dialog.name_edit.text().strip()
        finally:
            dialog.deleteLater()
        self._launch(
            lambda task, control: task.add_subroute(route, name=name, store=self.store, control=control),
            self.tr("正在读取初始传送点…"),
        )

    def _merge(self):
        if self.phase != "idle" or self._busy(self.route_task):
            return
        choices = self._runnable_choices()
        if len(choices) < 2:
            self.message.setText(self.tr("请先准备至少两条可运行的路线。"))
            return
        types = self.route_task.new_route_types if self.route_task else SuperQueueTask.new_route_types
        dialog = MergeRoutesDialog(
            self,
            self.tr("合并路线"),
            self.tr("按顺序添加两条以上路线，复制其路段合并为一条新路线。原路线保持不变。"),
            choices,
            ok_text=self.tr("合并路线"),
            types=types,
        )
        try:
            if not dialog.exec():
                return
            assert dialog.name_edit is not None and dialog.route_type is not None
            name = dialog.name_edit.text().strip()
            type_id = dialog.route_type.currentData()
            keys = dialog.keys()
        finally:
            dialog.deleteLater()
        try:
            merged = self.store.merge(name, keys, type_id=type_id)
            self.message.setText(self.tr("已合并为路线「{name}」。").format(name=merged.name))
            self._refresh(merged.directory.name, subroute=0)
        except (OSError, ValueError, KeyError) as exc:
            self.message.setText(str(exc))

    def _import_subroute(self):
        if self.route is None or self.phase != "idle" or self._busy(self.route_task):
            return
        choices = self._runnable_choices()
        if not choices:
            self.message.setText(self.tr("没有可导入的路线。"))
            return
        dialog = ImportSubroutesDialog(
            self,
            self.tr("导入子路线"),
            self.tr("按顺序选择要复制到当前路线的已有路线。原路线保持不变。"),
            choices,
            ok_text=self.tr("导入"),
        )
        try:
            if not dialog.exec():
                return
            keys = dialog.keys()
        finally:
            dialog.deleteLater()
        before = len(self.route.subroutes)
        try:
            updated = self.store.import_subroutes(self.route, keys)
            self.message.setText(self.tr("已导入 {count} 条子路线。").format(count=len(updated.subroutes) - before))
            self._refresh(updated.directory.name, subroute=before)
        except (OSError, ValueError, KeyError) as exc:
            self.message.setText(str(exc))
            self._refresh()

    def _move_subroute(self, offset):
        if self.route is None or self.phase != "idle" or self._busy(self.route_task):
            return
        index = self.subroute_index
        target = index + offset
        if not 0 <= target < len(self.route.subroutes):
            return
        order = list(range(len(self.route.subroutes)))
        order.insert(target, order.pop(index))
        try:
            updated = self.store.reorder_subroutes(self.route, order)
            self.message.setText(self.tr("已保存路线。"))
            self._refresh(updated.directory.name, subroute=target)
        except (OSError, ValueError, KeyError) as exc:
            self.message.setText(str(exc))
            self._refresh()

    def _rename_subroute(self):
        sub = self._current_subroute()
        if self.route is None or sub is None or self.phase != "idle" or self._busy(self.route_task):
            return
        dialog = Dialog(
            self,
            self.tr("重命名子路线"),
            self.tr("留空使用传送点名称。"),
            ok_text=self.tr("保存"),
            cancel_text=self.tr("取消"),
        )
        field = QLineEdit(sub.name)
        field.selectAll()
        dialog.body.addWidget(field)
        QTimer.singleShot(0, field.setFocus)
        try:
            if not dialog.exec():
                return
            name = field.text().strip()
        finally:
            dialog.deleteLater()
        try:
            updated = self.store.rename_subroute(self.route, self.subroute_index, name)
            self.message.setText(self.tr("已保存路线。"))
            self._refresh(updated.directory.name, index=self.segments.currentRow(), subroute=self.subroute_index)
        except (OSError, ValueError, KeyError) as exc:
            self.message.setText(str(exc))
            self._refresh()

    def _remove_subroute(self):
        sub = self._current_subroute()
        if self.route is None or sub is None or len(self.route.subroutes) <= 1:
            return
        if self.phase != "idle" or self._busy(self.route_task):
            return
        title = sub.name or self.tr(map_catalog()[sub.area_id].waypoint(sub.waypoint_id).name)
        dialog = Dialog(
            self,
            self.tr("删除子路线"),
            self.tr("从路线中移除子路线「{name}」及其 {count} 个路段？").format(name=title, count=len(sub.points)),
            ok_text=self.tr("删除"),
            cancel_text=self.tr("取消"),
            danger=True,
        )
        try:
            if not dialog.exec():
                return
        finally:
            dialog.deleteLater()
        try:
            updated = self.store.remove_subroute(self.route, self.subroute_index)
            self.message.setText(self.tr("已删除子路线「{name}」。").format(name=title))
            next_sub = min(self.subroute_index, len(updated.subroutes) - 1)
            self._refresh(updated.directory.name, subroute=next_sub)
        except (OSError, ValueError, KeyError) as exc:
            self.message.setText(str(exc))
            self._refresh()

    def _append_segment(self):
        sub = self._current_subroute()
        if self.route is not None and sub is not None:
            self._record(len(sub.points))

    def _record(self, index):
        route = self.route
        sub_index = self.subroute_index
        if sub_index:
            self._launch(
                lambda task, control: task.edit_segment(
                    route, index, control, self.signals.progress.emit, self.store, subroute=sub_index
                ),
                self.tr("正在确认录制起点…"),
            )
        else:
            self._launch(
                lambda task, control: task.edit_segment(route, index, control, self.signals.progress.emit, self.store),
                self.tr("正在确认录制起点…"),
            )

    def _preview(self):
        index, route, sub_index = self.segments.currentRow(), self.route, self.subroute_index
        if sub_index:
            self._launch(
                lambda task, control: task.preview_segment(route, index, control=control, subroute=sub_index),
                self.tr("正在确认起点并回放…"),
            )
        else:
            self._launch(
                lambda task, control: task.preview_segment(route, index, control=control),
                self.tr("正在确认起点并回放…"),
            )

    def _save_recording(self):
        if self.control is not None:
            self.control.save.set()
        self.save.hide()

    def _cancel(self):
        if self.job and self.control:
            self.control.cancel.set()
            self.job.cancel()
