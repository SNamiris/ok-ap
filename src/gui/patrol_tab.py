"""Patrol editor and live monitor. Game operations run on the framework executor."""

from dataclasses import replace
from datetime import datetime, timedelta

from ok import Icon
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.tasks.tasks_page import start_pending, stop_task
from ok.ui.qt.widget.CustomTab import CustomTab
from PySide6.QtCore import QSignalBlocker, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QListWidget,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from src.core.user_data import REPORTS_DIR
from src.data.game_map import map_catalog
from src.gui.patrol_map import PatrolMap
from src.gui.route_tab import ImportSubroutesDialog, MergeRoutesDialog, remove_from_current_queue, start_single_route
from src.patrol.store import PatrolPoint, PatrolSubroute, departures, patrol_store
from src.tasks.onetime.run_patrol_task import RunPatrolTask
from src.tasks.onetime.super_queue_task import SuperQueueTask


class PatrolTab(CustomTab):
    name = "巡游管理"
    icon = Icon.GAME
    add_after_default_tabs = False
    captured = Signal(object, object)

    def __init__(self, store=patrol_store):
        super().__init__()
        self.store = store
        self.plan = self.job = None
        self.subroute_index = 0
        self._task = None
        self.vBoxLayout.setSpacing(10)

        def button(row, title, action, *, primary=False):
            control = Button(title, variant="primary") if primary else Button(title)
            control.clicked.connect(action)
            row.addWidget(control)
            return control

        header = QHBoxLayout()
        self.plans = ComboBox()
        self.plans.setAccessibleName(self.tr("巡游路线"))
        self.plans.currentIndexChanged.connect(self._select)
        header.addWidget(self.plans, 1)
        self.new = button(header, self.tr("新建巡游"), self._new)
        self.merge = button(header, self.tr("合并巡游"), self._merge)
        self.share = button(header, self.tr("分享"), self._share)
        self.run_button = button(header, self.tr("运行巡游"), self._run, primary=True)
        self.addLayout(header)

        sub_row = QHBoxLayout()
        sub_row.addWidget(Label(self.tr("子路线")))
        self.subroutes = ComboBox()
        self.subroutes.setAccessibleName(self.tr("子路线"))
        self.subroutes.currentIndexChanged.connect(self._select_subroute)
        sub_row.addWidget(self.subroutes, 1)
        self.add_subroute = button(sub_row, self.tr("新增子路线"), self._new_subroute)
        self.import_subroute = button(sub_row, self.tr("导入"), self._import_subroute)
        self.import_subroute.setToolTip(self.tr("从已有巡游导入子路线到当前巡游"))
        self.subroute_up = button(sub_row, "↑", lambda: self._move_subroute(-1))
        self.subroute_up.setToolTip(self.tr("上移子路线"))
        self.subroute_down = button(sub_row, "↓", lambda: self._move_subroute(1))
        self.subroute_down.setToolTip(self.tr("下移子路线"))
        self.rename_subroute = button(sub_row, self.tr("重命名"), self._rename_subroute)
        self.remove_subroute = button(sub_row, self.tr("删除"), self._remove_subroute)
        self.addLayout(sub_row)

        origin = QHBoxLayout()
        self.areas, self.starts = ComboBox(), ComboBox()
        for area in map_catalog().values():
            if departures(area):
                self.areas.addItem(self.tr(area.name), area.id)
        self.areas.currentIndexChanged.connect(self._area)
        self.areas.activated.connect(self._change_area)
        self.starts.activated.connect(self._change_start)
        origin.addWidget(Label(self.tr("地图")))
        origin.addWidget(self.areas, 1)
        origin.addWidget(Label(self.tr("起始传送点")))
        origin.addWidget(self.starts, 2)
        self.start_height = QLineEdit()
        self.start_height.setAccessibleName(self.tr("起点升降（米）"))
        self.start_height.setPlaceholderText("meta.py")
        self.start_height.setToolTip(self.tr("留空使用 meta.py 的起点升降，默认上升 12 米。"))
        self.start_height.setClearButtonEnabled(True)
        self.start_height.setMaximumWidth(200)
        self.start_height.editingFinished.connect(self._edit_start_height)
        origin.addWidget(Label(self.tr("起点升降（米）")))
        origin.addWidget(self.start_height)
        self.addLayout(origin)
        self.status = Label("", word_wrap=True)
        self.status.setTextFormat(Qt.TextFormat.PlainText)
        self.add_widget(self.status)

        split = QSplitter(Qt.Orientation.Horizontal)
        split.setStyleSheet("QSplitter::handle { background: transparent; }")
        left = QWidget()
        layout = QVBoxLayout(left)
        layout.setContentsMargins(0, 0, 0, 0)
        self.canvas = PatrolMap()
        self.canvas.add_point.connect(lambda x, z: self._append(PatrolPoint(x, z)))
        self.canvas.select_start.connect(self._pick_start)
        self.canvas.select_subroute.connect(self._pick_subroute)
        layout.addWidget(self.canvas, 1)
        tools = QHBoxLayout()
        button(tools, "−", lambda: self.canvas.zoom_by(0.8))
        button(tools, "+", lambda: self.canvas.zoom_by(1.25))
        button(tools, self.tr("全图"), lambda: self.canvas.fit(False))
        button(tools, self.tr("查看路线"), lambda: self.canvas.fit())
        tools.addStretch()
        layout.addLayout(tools)
        split.addWidget(left)

        right = QWidget()
        right.setMaximumWidth(370)
        panel = QVBoxLayout(right)
        panel.setContentsMargins(6, 0, 0, 0)
        self.summary = Label("")
        panel.addWidget(self.summary)
        self.points = QListWidget()
        self.points.setAccessibleName(self.tr("途径点"))
        self.points.currentRowChanged.connect(self._point)
        self.canvas.select_point.connect(self.points.setCurrentRow)
        panel.addWidget(self.points, 1)
        reorder = QHBoxLayout()
        self.up = button(reorder, self.tr("上移"), lambda: self._move(-1))
        self.down = button(reorder, self.tr("下移"), lambda: self._move(1))
        self.remove = button(reorder, self.tr("移除"), self._remove)
        panel.addLayout(reorder)
        form = QFormLayout()
        self.coords = []
        for label, limit in (("X", 1e7), ("Z", 1e7), (self.tr("到点升降（米）"), 1000)):
            field = QDoubleSpinBox()
            field.setRange(-limit, limit)
            field.setDecimals(2)
            field.setKeyboardTracking(False)
            field.valueChanged.connect(self._edit)
            self.coords.append(field)
            form.addRow(label, field)
        panel.addLayout(form)
        panel.addWidget(
            Label(self.tr("正数上升，负数下降。高度按坐骑速度估算，可在 meta.py 校准。"), "secondary", word_wrap=True)
        )
        self.capture = button(panel, self.tr("从游戏添加途径点"), self._capture)
        split.addWidget(right)
        split.setStretchFactor(0, 1)
        split.setSizes([660, 270])
        split.setChildrenCollapsible(False)
        self.add_widget(split, 1)
        self.hint = Label("", "secondary", word_wrap=True)
        self.add_widget(self.hint)
        self.message = Label("", "secondary", word_wrap=True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        self.message.hide()
        self.add_widget(self.message)
        footer = QHBoxLayout()
        self.open_folder = button(footer, self.tr("打开巡游目录"), self._open_plan)
        self.reports = button(footer, self.tr("巡游报告"), self._reports)
        footer.addStretch()
        self.rename = button(footer, self.tr("重命名"), self._rename)
        self.delete = button(footer, self.tr("删除巡游"), self._delete)
        self.addLayout(footer)
        for combo in (self.plans, self.subroutes, self.areas, self.starts):
            combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.captured.connect(self._captured)
        self.timer = QTimer(self)
        self.timer.setInterval(200)
        self.timer.timeout.connect(self._sync)
        self._area()
        self._buttons()

    @property
    def task(self):
        if self._task is None and self.executor:
            self._task = self.get_task(SuperQueueTask)
        return self._task

    def showEvent(self, event):
        super().showEvent(event)
        self._task = None
        if not self.job:
            self._refresh()
        self._sync()
        self.timer.start()

    def hideEvent(self, event):
        self.timer.stop()
        super().hideEvent(event)

    def _busy(self):
        task = self.task
        # The patrol report is saved after current_task is cleared.
        return bool(
            task
            and self.executor
            and (task.enabled or task.running or start_pending(task) or self.executor.current_task is task)
        )

    def _current_subroute(self):
        if self.plan and 0 <= self.subroute_index < len(self.plan.subroutes):
            return self.plan.subroutes[self.subroute_index]
        return None

    def _subroute_label(self, index, sub):
        area = sub.area
        wp = area.waypoint(sub.waypoint_id)
        title = sub.name or self.tr(wp.name)
        return f"{index + 1}. {title} · {self.tr(area.name)} ({len(sub.points)})"

    def _populate_subroutes(self):
        with QSignalBlocker(self.subroutes):
            self.subroutes.clear()
            if self.plan:
                for idx, sub in enumerate(self.plan.subroutes):
                    self.subroutes.addItem(self._subroute_label(idx, sub), idx)
                self.subroute_index = max(0, min(self.subroute_index, len(self.plan.subroutes) - 1))
                self.subroutes.setCurrentIndex(self.subroute_index)
            else:
                self.subroute_index = 0

    def _refresh(self, key=None, *, subroute=None):
        previous = self.plans.currentData()
        key = key or previous
        if subroute is None and key == previous:
            subroute = self.subroute_index
        with QSignalBlocker(self.plans):
            self.plans.clear()
            for folder in self.store.folders():
                try:
                    self.plans.addItem(self.store.load(folder).name, folder)
                except (OSError, ValueError) as exc:
                    self.message.setText(str(exc))
            self.plans.setCurrentIndex(max(0, self.plans.findData(key)))
        self._select(subroute=subroute or 0)

    def _select(self, *_args, subroute=0):
        self.plan = self.canvas.progress = None
        self.subroute_index = 0
        key = self.plans.currentData()
        if key:
            try:
                self.plan = self.store.load(key)
                self.subroute_index = max(0, min(subroute, len(self.plan.subroutes) - 1))
            except (OSError, ValueError) as exc:
                self.message.setText(str(exc))
        self._populate_subroutes()
        self._load_subroute(0, fit=True)

    def _select_subroute(self, index):
        if not self.plan or not 0 <= index < len(self.plan.subroutes):
            return
        self.subroute_index = index
        self._load_subroute(0, fit=True)

    def _pick_subroute(self, index):
        if self.plan and 0 <= index < len(self.plan.subroutes):
            self.subroutes.setCurrentIndex(index)

    def _load_subroute(self, point_index, *, fit=False):
        sub = self._current_subroute()
        if sub:
            with QSignalBlocker(self.areas):
                self.areas.setCurrentIndex(self.areas.findData(sub.area_id))
        self._area()
        self._list(point_index)
        if fit:
            self.canvas.fit()

    def _area(self):
        area = map_catalog()[self.areas.currentData()]
        self.canvas.set_area(area)
        self.starts.clear()
        for p in departures(area):
            self.starts.addItem(f"{self.tr(p.name)} · {p.id}", p.id)
        sub = self._current_subroute()
        if sub and sub.area_id == area.id:
            self.starts.setCurrentIndex(self.starts.findData(sub.waypoint_id))

    def _change_area(self):
        sub = self._current_subroute()
        area_id = self.areas.currentData()
        if not self.plan or not sub or sub.points or area_id == sub.area_id:
            return
        first_wp = departures(map_catalog()[area_id])[0].id
        self._save_subroute(0, area_id=area_id, waypoint_id=first_wp)
        self._load_subroute(0, fit=True)

    def _pick_start(self, key):
        self.starts.setCurrentIndex(self.starts.findData(key))

    def _change_start(self):
        if self.plan:
            self._save_subroute(self.points.currentRow(), waypoint_id=self.starts.currentData())
            self.canvas.fit()

    def _list(self, index):
        self.canvas.plan = self.plan
        self.canvas.subroute = self.subroute_index
        sub = self._current_subroute()
        height = sub.start_height if sub else None
        self.start_height.setText("" if height is None else f"{height:+}")
        points = sub.points if sub else ()
        if self.plan and len(self.plan.subroutes) > 1:
            self.summary.setText(
                self.tr("本子路线 {sub_count} 点 · 共 {count} 点 · {distance:.0f} 米").format(
                    sub_count=len(points), count=len(self.plan.points), distance=self.plan.distance
                )
            )
        else:
            self.summary.setText(
                self.tr("{count} 个途径点 · {distance:.0f} 米").format(
                    count=len(points), distance=self.plan.distance if self.plan else 0
                )
            )
        with QSignalBlocker(self.points):
            self.points.clear()
            for _ in points:
                self.points.addItem("")
            self._label_points(self.canvas.progress)
            self.points.setCurrentRow(min(index, len(points) - 1))
        self._point(self.points.currentRow())

    def _label_points(self, progress):
        # Outbound and return segments can cover each other on the map.
        sub = self._current_subroute()
        if not self.plan or not sub:
            return
        offset = self.plan.subroute_offset(self.subroute_index)
        for i, point in enumerate(sub.points):
            global_i = offset + i
            prefix = ""
            if progress:
                prefix = "✓  " if global_i in progress.completed else "▶  " if global_i == progress.segment else "·  "
            height = f"  {point.height:+g} m" if point.height else ""
            self.points.item(i).setText(f"{prefix}{i + 1}    {point.x:.1f}, {point.z:.1f}{height}")

    def _point(self, index):
        self.canvas.selected = index
        self.canvas.update()
        sub = self._current_subroute()
        point = sub.points[index] if sub and 0 <= index < len(sub.points) else PatrolPoint(0, 0)
        for field, value in zip(self.coords, (point.x, point.z, point.height), strict=True):
            with QSignalBlocker(field):
                field.setValue(value)
        self._buttons()

    def _buttons(self):
        self.message.setVisible(bool(self.message.text()))
        running = self._busy()
        idle = not running and self.job is None
        edit = idle and self.plan is not None
        sub = self._current_subroute()
        sub_points = sub.points if sub else ()
        sub_count = len(self.plan.subroutes) if self.plan else 0
        index = self.points.currentRow()
        self.plans.setEnabled(idle)
        self.new.setEnabled(idle)
        self.merge.setEnabled(idle)
        self.subroutes.setEnabled(edit)
        self.add_subroute.setEnabled(edit)
        self.import_subroute.setEnabled(edit)
        self.subroute_up.setEnabled(edit and self.subroute_index > 0)
        self.subroute_down.setEnabled(edit and 0 <= self.subroute_index < sub_count - 1)
        self.rename_subroute.setEnabled(edit)
        self.remove_subroute.setEnabled(edit and sub_count > 1)
        self.areas.setEnabled(idle and (not self.plan or not sub_points))
        self.starts.setEnabled(idle)
        self.canvas.editable = idle
        self.capture.setEnabled(edit and self.task is not None)
        self.start_height.setEnabled(edit)
        self.up.setEnabled(edit and index > 0)
        self.down.setEnabled(bool(edit and 0 <= index < len(sub_points) - 1))
        self.remove.setEnabled(edit and index >= 0)
        for field in self.coords:
            field.setEnabled(edit and index >= 0)
        self.share.setEnabled(bool(edit and self.plan.runnable))
        self.rename.setEnabled(edit)
        self.delete.setEnabled(edit)
        self.open_folder.setEnabled(self.plan is not None)
        running = running and getattr(self.task, "single_kind", "patrol") == "patrol"
        self.run_button.setText(self.tr("停止巡游") if running else self.tr("运行巡游"))
        self.run_button.setEnabled(bool(running or (edit and self.plan.runnable and self.task)))

    def _save(self, index, **changes):
        if not self.plan or self._busy() or self.job:
            return
        try:
            self.plan = self.store.update(self.plan, **changes)
            self.canvas.progress = None
            self.message.clear()
            self._populate_subroutes()
            self._list(index)
        except (OSError, ValueError) as exc:
            self.message.setText(str(exc))
            self._refresh()

    def _save_subroute(self, index, **changes):
        sub = self._current_subroute()
        if not self.plan or not sub:
            return
        subs = list(self.plan.subroutes)
        subs[self.subroute_index] = replace(sub, **changes)
        self._save(index, subroutes=tuple(subs))

    def _append(self, point):
        sub = self._current_subroute()
        if self.plan and sub:
            self._save_subroute(len(sub.points), points=(*sub.points, point))

    def _edit_start_height(self):
        sub = self._current_subroute()
        if not self.plan or not sub:
            return
        text = self.start_height.text().strip()
        try:
            height = float(text.replace(",", ".")) if text else None
            if height is not None and not -1000 <= height <= 1000:
                raise ValueError
        except ValueError:
            self.message.setText(self.tr("起点升降请输入 −1000 到 1000 之间的米数，或留空。"))
            self._list(self.points.currentRow())
            return
        if height != sub.start_height:
            self._save_subroute(self.points.currentRow(), start_height=height)

    def _move(self, offset):
        sub = self._current_subroute()
        if not self.plan or not sub:
            return
        i = self.points.currentRow()
        points = list(sub.points)
        points.insert(i + offset, points.pop(i))
        self._save_subroute(i + offset, points=tuple(points))

    def _remove(self):
        sub = self._current_subroute()
        if not self.plan or not sub:
            return
        i = self.points.currentRow()
        points = sub.points
        self._save_subroute(i, points=points[:i] + points[i + 1 :])

    def _edit(self):
        i = self.points.currentRow()
        sub = self._current_subroute()
        if not self.plan or not sub or i < 0:
            return
        points = list(sub.points)
        changes = {
            key: field.value()
            for key, field in zip(("x", "z", "height"), self.coords, strict=True)
            if field.value() != round(getattr(points[i], key), 2)
        }
        if changes:
            points[i] = replace(points[i], **changes)
            self._save_subroute(i, points=tuple(points))

    def _runnable_choices(self):
        choices = []
        for folder in self.store.folders():
            try:
                plan = self.store.load(folder)
                if plan.runnable:
                    area_names = "、".join(self.tr(map_catalog()[a].name) for a in plan.areas)
                    suffix = (
                        self.tr("{count} 条子路线 · {points} 点").format(
                            count=len(plan.subroutes), points=len(plan.points)
                        )
                        if len(plan.subroutes) > 1
                        else self.tr("{points} 点").format(points=len(plan.points))
                    )
                    choices.append((folder, f"{plan.name} · {area_names} ({suffix})"))
            except (OSError, ValueError):
                continue
        return choices

    def _new_subroute(self):
        if not self.plan or self._busy() or self.job:
            return
        dialog = Dialog(self, self.tr("新增子路线"), "", ok_text=self.tr("添加子路线"), cancel_text=self.tr("取消"))
        name, areas, starts = QLineEdit(), ComboBox(), ComboBox()
        name.setPlaceholderText(self.tr("子路线名称（可选，留空使用传送点名称）"))
        for i in range(self.areas.count()):
            areas.addItem(self.areas.itemText(i), self.areas.itemData(i))
        areas.setCurrentIndex(self.areas.currentIndex())

        def refresh():
            starts.clear()
            for p in departures(map_catalog()[areas.currentData()]):
                starts.addItem(f"{self.tr(p.name)} · {p.id}", p.id)

        areas.currentIndexChanged.connect(refresh)
        refresh()
        starts.setCurrentIndex(starts.findData(self.starts.currentData()))
        for widget in (name, areas, starts):
            dialog.body.addWidget(widget)
        QTimer.singleShot(0, name.setFocus)
        try:
            if dialog.exec():
                new_sub = PatrolSubroute(areas.currentData(), starts.currentData(), (), name.text().strip())
                new_index = len(self.plan.subroutes)
                self.plan = self.store.update(self.plan, subroutes=(*self.plan.subroutes, new_sub))
                self.canvas.progress = None
                self.message.clear()
                self.subroute_index = new_index
                self._populate_subroutes()
                self._load_subroute(0, fit=True)
        except (OSError, ValueError) as exc:
            self.message.setText(str(exc))
            self._refresh()
        finally:
            dialog.deleteLater()

    def _merge(self):
        if self._busy() or self.job:
            return
        choices = self._runnable_choices()
        if len(choices) < 2:
            self.message.setText(self.tr("请先准备至少两条可运行的巡游路线。"))
            self._buttons()
            return
        dialog = MergeRoutesDialog(
            self,
            self.tr("合并巡游"),
            self.tr("按顺序添加两条以上巡游，复制其途径点合并为一条新巡游。原巡游保持不变。"),
            choices,
            ok_text=self.tr("合并巡游"),
        )
        try:
            if not dialog.exec():
                return
            assert dialog.name_edit is not None
            name = dialog.name_edit.text().strip()
            keys = dialog.keys()
        finally:
            dialog.deleteLater()
        try:
            merged = self.store.merge(name, keys)
            self.message.clear()
            self._refresh(merged.directory.name, subroute=0)
        except (OSError, ValueError) as exc:
            self.message.setText(str(exc))
            self._buttons()

    def _import_subroute(self):
        if not self.plan or self._busy() or self.job:
            return
        choices = self._runnable_choices()
        if not choices:
            self.message.setText(self.tr("没有可导入的巡游路线。"))
            self._buttons()
            return
        dialog = ImportSubroutesDialog(
            self,
            self.tr("导入子路线"),
            self.tr("按顺序选择要复制到当前巡游的已有巡游。原巡游保持不变。"),
            choices,
            ok_text=self.tr("导入"),
        )
        try:
            if not dialog.exec():
                return
            keys = dialog.keys()
        finally:
            dialog.deleteLater()
        before = len(self.plan.subroutes)
        try:
            self.plan = self.store.import_subroutes(self.plan, keys)
            self.canvas.progress = None
            self.message.clear()
            self.subroute_index = before
            self._populate_subroutes()
            self._load_subroute(0, fit=True)
        except (OSError, ValueError) as exc:
            self.message.setText(str(exc))
            self._refresh()

    def _move_subroute(self, offset):
        if not self.plan or self._busy() or self.job:
            return
        i = self.subroute_index
        target = i + offset
        if not 0 <= target < len(self.plan.subroutes):
            return
        subs = list(self.plan.subroutes)
        subs.insert(target, subs.pop(i))
        self.subroute_index = target
        self._save(self.points.currentRow(), subroutes=tuple(subs))

    def _rename_subroute(self):
        sub = self._current_subroute()
        if not self.plan or not sub or self._busy() or self.job:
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
            if dialog.exec():
                self._save_subroute(self.points.currentRow(), name=field.text().strip())
        finally:
            dialog.deleteLater()

    def _remove_subroute(self):
        sub = self._current_subroute()
        if not self.plan or not sub or len(self.plan.subroutes) <= 1 or self._busy() or self.job:
            return
        title = sub.name or self.tr(sub.area.waypoint(sub.waypoint_id).name)
        dialog = Dialog(
            self,
            self.tr("删除子路线"),
            self.tr("从巡游中移除子路线「{name}」及其 {count} 个途径点？").format(name=title, count=len(sub.points)),
            ok_text=self.tr("删除"),
            cancel_text=self.tr("取消"),
            danger=True,
        )
        dialog.message_label.setTextFormat(Qt.TextFormat.PlainText)
        QTimer.singleShot(0, dialog.cancel_button.setFocus)
        try:
            if not dialog.exec():
                return
        finally:
            dialog.deleteLater()
        subs = tuple(s for idx, s in enumerate(self.plan.subroutes) if idx != self.subroute_index)
        self.subroute_index = min(self.subroute_index, len(subs) - 1)
        self._save(0, subroutes=subs)
        self._load_subroute(0, fit=True)

    def _new(self):
        # Always let the user choose the map, including when another patrol is selected.
        dialog = Dialog(self, self.tr("新建巡游"), "", ok_text=self.tr("创建路线"), cancel_text=self.tr("取消"))
        name, areas, starts = QLineEdit(), ComboBox(), ComboBox()
        name.setPlaceholderText(self.tr("路线名称"))
        for i in range(self.areas.count()):
            areas.addItem(self.areas.itemText(i), self.areas.itemData(i))
        areas.setCurrentIndex(self.areas.currentIndex())

        def refresh():
            starts.clear()
            for p in departures(map_catalog()[areas.currentData()]):
                starts.addItem(f"{self.tr(p.name)} · {p.id}", p.id)

        areas.currentIndexChanged.connect(refresh)
        refresh()
        starts.setCurrentIndex(starts.findData(self.starts.currentData()))
        for widget in (name, areas, starts):
            dialog.body.addWidget(widget)
        dialog.ok_button.setEnabled(False)
        name.textChanged.connect(lambda text: dialog.ok_button.setEnabled(bool(text.strip())))
        QTimer.singleShot(0, name.setFocus)
        try:
            if dialog.exec():
                plan = self.store.create(name.text(), areas.currentData(), starts.currentData())
                self.message.clear()
                self._refresh(plan.directory.name)
        except (OSError, ValueError) as exc:
            self.message.setText(str(exc))
        finally:
            dialog.deleteLater()

    def _rename(self):
        if not self.plan:
            return
        dialog = Dialog(
            self, self.tr("重命名"), self.tr("路线名称"), ok_text=self.tr("保存"), cancel_text=self.tr("取消")
        )
        name = QLineEdit(self.plan.name)
        name.selectAll()
        name.textChanged.connect(lambda text: dialog.ok_button.setEnabled(bool(text.strip())))
        dialog.body.addWidget(name)
        QTimer.singleShot(0, name.setFocus)
        try:
            if dialog.exec() and name.text().strip():
                self._save(self.points.currentRow(), name=name.text().strip())
                if self.plan:
                    self.plans.setItemText(self.plans.currentIndex(), self.plan.name)
        finally:
            dialog.deleteLater()

    def _delete(self):
        plan = self.plan
        if not plan:
            return
        dialog = Dialog(
            self,
            self.tr("删除巡游"),
            self.tr("将巡游「{name}」及其配置移到回收站？").format(name=plan.name),
            ok_text=self.tr("删除巡游"),
            cancel_text=self.tr("取消"),
            danger=True,
        )
        dialog.message_label.setTextFormat(Qt.TextFormat.PlainText)
        QTimer.singleShot(0, dialog.cancel_button.setFocus)
        try:
            if not dialog.exec():
                return
        finally:
            dialog.deleteLater()
        if self._busy():
            return
        try:
            self.store.delete(plan)
            remove_from_current_queue(self, RunPatrolTask, plan.directory.name)
            self._refresh()
        except (OSError, ValueError) as exc:
            self.message.setText(str(exc))

    def _share(self):
        if not self.plan:
            return
        from src.gui.workshop_tab import share_work

        share_work(self, self.plan.directory, "patrol")

    def _open_plan(self):
        if self.plan:
            self._open(self.plan.directory)

    def _open(self, path):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path.resolve())))

    def _reports(self):
        folder = REPORTS_DIR / "patrol"
        if self.canvas.progress and self.canvas.progress.report:
            folder = self.canvas.progress.report
        folder.mkdir(parents=True, exist_ok=True)
        self._open(folder)

    def _available(self):
        executor = self.executor
        if not executor:
            return False
        if executor.current_job or executor.exclusive_owner or executor.current_task in executor.onetime_tasks:
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return False
        self.message.clear()
        return True

    def _capture(self):
        sub = self._current_subroute()
        if not self.executor or not self.plan or not sub or not self._available():
            return
        task, area_id = self.task, sub.area_id
        try:
            self.message.setText(self.tr("正在读取游戏位置…"))
            self.job = self.executor.submit(lambda: task.capture_point(area_id), name="Patrol editor")
            self.job.future.add_done_callback(self._done)
        except Exception as exc:
            self._captured(None, exc)
        self._buttons()

    def _done(self, future):
        try:
            point = future.result()
        except Exception as exc:
            self.captured.emit(None, exc)
        else:
            self.captured.emit(point, None)

    @Slot(object, object)
    def _captured(self, point, error):
        self.job = None
        if error:
            self.message.setText(self.tr(str(error)))
        else:
            self._append(point)
            self.canvas.fit()
        self._buttons()

    def _run(self):
        task = self.task
        if self._busy():
            if getattr(task, "single_kind", "patrol") == "patrol":
                stop_task(task)
        elif self.plan and self._available():
            task.progress = None
            start_single_route(task, self, self.plan.directory.name, kind="patrol")
        self._sync()

    def _sync(self):
        task = self.task
        progress = task.progress if task else None
        if progress and self._busy() and self.plans.currentData() != progress.plan.directory.name:
            self._refresh(progress.plan.directory.name)
        previous = self.canvas.progress
        if (
            progress
            and self.plan
            and progress.plan.directory.name == self.plan.directory.name
            and replace(progress.plan, directory=self.plan.directory) == self.plan
        ):
            target_sub = progress.subroute
            if target_sub is None and progress.segment is not None and 0 <= progress.segment < len(self.plan.points):
                target_sub = self.plan.subroute_of(progress.segment)[0]
            if (
                target_sub is not None
                and target_sub != self.subroute_index
                and 0 <= target_sub < len(self.plan.subroutes)
            ):
                self.subroute_index = target_sub
                with QSignalBlocker(self.subroutes):
                    self.subroutes.setCurrentIndex(target_sub)
                self._load_subroute(0, fit=True)
            if previous is None or (progress.state == "running" and previous.state != "running"):
                self.canvas.request_color()
            self.canvas.progress = progress
            if (
                not previous
                or previous.segment != progress.segment
                or previous.completed != progress.completed
                or previous.subroute != progress.subroute
            ):
                self._label_points(progress)
            legend = self.tr("绿色已完成 · 橙色当前段 · 虚线待巡游 · 蓝点为玩家 · 黄星为小地图定位 · 粉星为视野发现处")
            if any(item.source == "field" for item in progress.discoveries):
                legend += " · " + self.tr("青星为画面测距定位")
            self.hint.setText(legend)
            states = {
                "starting": self.tr("正在传送"),
                "running": self.tr("巡游中"),
                "completed": self.tr("已完成"),
                "yielded": self.tr("已让位"),
                "stopped": self.tr("已停止"),
                "failed": self.tr("失败"),
            }
            status = states[progress.state]
            if progress.state == "failed" and progress.failed_subroutes is None and self._busy():
                status = "↻ " + self.tr("巡游中")
            parts = [status, f"{len(progress.completed)}/{len(self.plan.points)}"]
            if len(self.plan.subroutes) > 1 and target_sub is not None:
                parts.append(
                    self.tr("子路线 {current}/{total}").format(current=target_sub + 1, total=len(self.plan.subroutes))
                )
            if progress.segment is not None:
                parts.append(self.tr("第 {number} 段").format(number=progress.segment + 1))
            if progress.position:
                x, z = progress.position
                parts.append(f"X {x:.1f}  Z {z:.1f}")
            parts.append(f"{self.tr('特殊奇波')} {len(progress.discoveries)}")
            if progress.remaining is not None:
                eta = datetime.now() + timedelta(seconds=progress.remaining)
                parts.append(self.tr("预计完成 {time}").format(time=eta.strftime("%H:%M:%S")))
            if progress.error:
                parts.append(progress.error)
            self.status.setText("   ·   ".join(parts))
            self.status.show()
            self.canvas.update()
        else:
            self.canvas.progress = None
            if previous:
                self._label_points(None)
                self.canvas.update()
            self.status.clear()
            self.status.hide()
            self.hint.setText(
                self.tr("点击地图追加途径点，拖动平移，滚轮缩放。修改自动保存。")
                if self.plan
                else self.tr("选择地图和传送点，再新建巡游。绿色圆点是可选起点。")
            )
        self._buttons()
