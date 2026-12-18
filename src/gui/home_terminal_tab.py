"""Backpack browser, crafting monitor and replenishment rules."""

from datetime import datetime

from ok import Icon
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.icons import icon
from ok.ui.qt.kit.inputs import ComboBox, NumberBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.table import Table
from ok.ui.qt.kit.tabs import TabItem, TabStrip
from ok.ui.qt.kit.theme import theme
from ok.ui.qt.tasks.tasks_page import start_pending, start_task, stop_task, task_status
from ok.ui.qt.widget.CustomTab import CustomTab
from PySide6.QtCore import QSize, Qt, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QSizePolicy,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.data.home_forging import (
    EQUIPMENT_OPTION_GROUPS,
    EQUIPMENT_SLOTS,
    EQUIPMENT_TARGETS_BY_ID,
    FORGING_OPTION_LABELS,
    forging_recipe_label,
)
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, TERMINAL_RECIPES, stock_count
from src.data.lang import get_lang_accessor
from src.gui.home_item_grid import KEY, EquipmentGrid, ItemGrid, item_icon, matches_item, priority_names
from src.home.planner import PARTICLES
from src.home.terminal import (
    MAX_EQUIP_QUANTITY,
    MAX_QUANTITY,
    MIN_EQUIP_QUANTITY,
    EquipRequest,
    Rule,
    TerminalState,
    terminal_store,
)
from src.tasks.onetime.home_inventory_task import HomeInventoryTask, HomeProductionTask

_DANGER_EQUIP_STATUSES = frozenset({"原材料不足", "该套装或难度尚未解锁", "未找到配方", "未找到建筑"})
_WARNING_EQUIP_STATUSES = frozenset({"批次待核对", "队列被占用", "无法读取锻造铺界面"})


def _restore_default_cursors(parent):
    # Keep the UI kit's hand cursor on navigation tabs.
    for widget in parent.findChildren(QWidget):
        if not isinstance(widget, TabItem) and widget.cursor().shape() == Qt.CursorShape.PointingHandCursor:
            widget.unsetCursor()


def _table(*headers):
    table = Table(0, len(headers))
    table.setHorizontalHeaderLabels(list(headers))
    table.verticalHeader().hide()
    table.verticalHeader().setDefaultSectionSize(46)
    table.setIconSize(QSize(32, 32))
    table.setWordWrap(False)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    header = table.horizontalHeader()
    header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
    header.setMinimumSectionSize(96)
    return table


def _row(table, key, name, *values, role=None):
    row = table.rowCount()
    table.insertRow(row)
    for column, value in enumerate((name, *values)):
        item = QTableWidgetItem(str(value))
        item.setData(KEY, key)
        item.setToolTip(str(value))
        if not column and (key in BACKPACK_ITEMS or key in FOOD_PRIORITIES or key in EQUIPMENT_TARGETS_BY_ID):
            item.setIcon(item_icon(key))
        if column:
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        if role and column == len(values):
            item.setForeground(theme.color(role))
        table.setItem(row, column, item)


class HomeTerminalTab(CustomTab):
    name = "家园终端"
    icon = Icon.GAME
    add_after_default_tabs = False

    def __init__(self, store=terminal_store):
        super().__init__()
        self.store = store
        self.state = TerminalState()
        self._updating = None
        self._completed_before_update = 0
        self._review_after_scan = None
        self.names = {}
        for key, item in BACKPACK_ITEMS.items():
            name = item.name
            if item.grade and name.startswith(("普通", "优质", "卓越", "完美", "臻品")):
                name = name[2:]
            self.names[key] = self.tr(name) + (f"  {item.grade}★" if item.grade else "")
        self.names.update(priority_names(self))
        self.equip_names = {key: self.tr(target.item.name) for key, target in EQUIPMENT_TARGETS_BY_ID.items()}
        self.vBoxLayout.setSpacing(12)
        self.tabs = TabStrip("underline")
        self.tabs.add_tab("inventory", self.tr("道具"))
        self.tabs.add_tab("equipment", self.tr("装备"))
        self.tabs.add_tab("details", self.tr("制作详情"))
        self.tabs.add_tab("rules", self.tr("请求管理"))
        self.add_widget(self.tabs)

        toolbar = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setClearButtonEnabled(True)
        self.search.addAction(icon("search"), QLineEdit.ActionPosition.LeadingPosition)
        toolbar.addWidget(self.search, 1)
        self.mode = ComboBox([self.tr("全部物品"), self.tr("可制作"), self.tr("有库存")])
        toolbar.addWidget(self.mode)
        self.equip_slot = ComboBox()
        self.equip_slot.addItem(self.tr("全部部位"), 0)
        for slot_id, slot_name in EQUIPMENT_SLOTS.items():
            self.equip_slot.addItem(self.tr(slot_name), slot_id)
        toolbar.addWidget(self.equip_slot)
        self.equip_group = ComboBox()
        self._refresh_equip_groups()
        toolbar.addWidget(self.equip_group)
        toolbar.addStretch(0)
        self.add_rule = Button(self.tr("新增请求"), icon="plus")
        self.add_rule.clicked.connect(lambda: self._rule_dialog())
        toolbar.addWidget(self.add_rule)
        self.continue_button = Button(self.tr("制作"))
        self.continue_button.clicked.connect(lambda: self._launch(False))
        toolbar.addWidget(self.continue_button)
        self.cancel_button = Button(self.tr("取消待办"))
        self.cancel_button.clicked.connect(self._cancel)
        toolbar.addWidget(self.cancel_button)
        self.refresh = Button(self.tr("更新背包库存"), icon="refresh", variant="primary")
        self.refresh.clicked.connect(lambda: self._launch(True))
        toolbar.addWidget(self.refresh)
        self.stop = Button(self.tr("停止"), variant="danger")
        self.stop.clicked.connect(self._stop)
        toolbar.addWidget(self.stop)
        self.addLayout(toolbar)
        self.caption = Label("", "secondary", word_wrap=True)
        self.add_widget(self.caption)
        self.pages = QStackedWidget()
        self.add_widget(self.pages, 1)
        self.grid = ItemGrid()
        self.grid.itemClicked.connect(self._choose)
        self.pages.addWidget(self.grid)
        self.equip_grid = EquipmentGrid()
        self.equip_grid.itemClicked.connect(lambda item: self._equip_dialog(item.data(KEY)))
        self.pages.addWidget(self.equip_grid)
        self.search.textChanged.connect(self._on_search_changed)
        self.mode.currentIndexChanged.connect(self._filter)
        self.equip_slot.currentIndexChanged.connect(self._on_equip_slot_changed)
        self.equip_group.currentIndexChanged.connect(lambda _: self._filter_equip())

        details = QWidget()
        layout = QVBoxLayout(details)
        layout.setContentsMargins(0, 0, 0, 0)
        self.details = _table(self.tr("物品"), self.tr("库存"), self.tr("制作中"), self.tr("排队中"), self.tr("状态"))
        self.details.cellDoubleClicked.connect(lambda row, _: self._edit_table_equip(self.details, row))
        layout.addWidget(self.details, 3)
        layout.addWidget(Label(self.tr("制作请求"), "strong"))
        self.history = _table(self.tr("物品"), self.tr("来源"), self.tr("已入包 / 请求"), self.tr("状态"))
        self.history.cellDoubleClicked.connect(lambda row, _: self._edit_table_equip(self.history, row))
        layout.addWidget(self.history, 2)
        self.pages.addWidget(details)
        self.rules = _table(self.tr("物品"), self.tr("库存"), self.tr("低于"), self.tr("下单数量"), self.tr("状态"), "")
        self.rules.cellDoubleClicked.connect(lambda row, _: self._rule_dialog(self.rules.item(row, 0).data(KEY)))
        self.pages.addWidget(self.rules)

        self.message = Label("", "secondary", word_wrap=True)
        self.add_widget(self.message)
        self.tabs.current_changed.connect(self._page)
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._tick)
        _restore_default_cursors(self)
        self._tick(force=True)

    @property
    def chinese(self):
        return get_lang_accessor(self).locale.startswith("zh")

    def _search_placeholder(self, key=None):
        if key == "equipment":
            return self.tr("搜索装备、套装、全拼或首字母") if self.chinese else self.tr("搜索装备或套装")
        return self.tr("搜索物品、全拼或首字母") if self.chinese else self.tr("搜索物品")

    def showEvent(self, event):
        super().showEvent(event)
        self.search.setPlaceholderText(self._search_placeholder(self.tabs.current_key()))
        self._tick(force=True)
        self.timer.start()

    def hideEvent(self, event):
        super().hideEvent(event)
        if not self._busy:
            self.timer.stop()

    @property
    def _busy(self):
        return self._updating is not None

    @staticmethod
    def _active(task):
        return task.enabled or task.running or start_pending(task)

    def _track_update(self, task):
        self._updating = task
        self._completed_before_update = task.completed_runs
        self.message.setText(self.tr("排队中"))

    def _refresh_equip_groups(self):
        previous = self.equip_group.currentData() if self.equip_group.count() else ""
        slot_id = self.equip_slot.currentData() or 0
        if slot_id in EQUIPMENT_SLOTS:
            available = list(EQUIPMENT_OPTION_GROUPS[EQUIPMENT_SLOTS[slot_id]])
        else:
            available = list(dict.fromkeys(g for sub in EQUIPMENT_OPTION_GROUPS.values() for g in sub))
        self.equip_group.blockSignals(True)
        self.equip_group.clear()
        self.equip_group.addItem(self.tr("全部套装"), "")
        for group_name in available:
            self.equip_group.addItem(self.tr(group_name), group_name)
        if previous and previous in available:
            self.equip_group.setCurrentIndex(available.index(previous) + 1)
        else:
            self.equip_group.setCurrentIndex(0)
        self.equip_group.blockSignals(False)

    def _on_equip_slot_changed(self):
        self._refresh_equip_groups()
        self._filter_equip()

    def _on_search_changed(self):
        current = self.tabs.current_key()
        if current == "equipment":
            self._filter_equip()
        elif current == "inventory":
            self._filter()

    def _tick(self, force=False):
        review = None
        completed = False
        was_production = False
        stopped_error = None
        was_stopped = False
        if not self._busy and self.executor:
            # Also follow updates launched from the one-time tasks page.
            for task in self.executor.onetime_tasks:
                if (
                    isinstance(task, (HomeInventoryTask, HomeProductionTask))
                    and self._active(task)
                    and not vars(task).get("queue_context")
                ):
                    self._track_update(task)
                    force = True
                    break
        if self._updating and not self._active(self._updating):
            task = self._updating
            self._updating = None
            was_production = isinstance(task, HomeProductionTask)
            if was_production:
                task.requested_store = None
            completed = task.completed_runs != self._completed_before_update
            if completed:
                review = self._review_after_scan
            else:
                was_stopped = True
                stopped_error = task.info_get(task.tr("Error"))
                if stopped_error:
                    self.message.setText(stopped_error)
                else:
                    self.message.setText(self.tr("已停止。再次生产前请更新库存。"))
            self._review_after_scan = None
            force = True
        if not self._busy and not self.isVisible():
            self.timer.stop()
        try:
            state = self.store.read()
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            self.message.setText(self.tr("无法读取家园终端数据。{error}").format(error=error))
            self.pages.setEnabled(False)
            self.refresh.setEnabled(False)
            return
        if was_production and was_stopped and any(r.needs_review for r in state.equip_requests):
            self.message.setText(self.tr("请先在游戏中核对锻造队列，再点击「制作」确认。"))
        elif was_stopped and not stopped_error:
            if was_production and not (state.pending or state.running or state.uncertain) and state.equip_requests:
                self.message.setText(self.tr("已停止。未完成的装备请求已保留。"))
            else:
                self.message.setText(self.tr("已停止。再次生产前请更新库存。"))
        if self._updating:
            task = self._updating
            if task.running and not task.paused:
                equip_active = isinstance(task, HomeProductionTask) and (
                    any(r.in_flight or r.status == "制作中" for r in state.equip_requests)
                    or (
                        bool(state.equip_requests)
                        and not (
                            state.pending or state.running or state.slots or state.uncertain or state.deliver_after
                        )
                    )
                )
                if equip_active:
                    if any(r.in_flight or r.status == "制作中" for r in state.equip_requests):
                        self.message.setText(self.tr("正在锻造目标装备…"))
                    else:
                        self.message.setText(self.tr("正在盘点并锻造目标装备…"))
                else:
                    self.message.setText(
                        self.tr("正在执行生产计划…") if state.running else self.tr("正在收集并扫描背包…")
                    )
            elif status := task_status(task, self.executor):
                self.message.setText(status[0])
        elif completed:
            if was_production and state.equip_requests:
                if state.pending:
                    self.message.setText(self.tr("部分请求原料不足或未解锁，已保留请求。"))
                elif len(state.equip_requests) == 1 and state.equip_requests[0].status:
                    self.message.setText(
                        self.tr("{status}，已保留装备请求。").format(status=self.tr(state.equip_requests[0].status))
                    )
                else:
                    self.message.setText(self.tr("部分装备未能完成，已保留请求。"))
            else:
                self.message.setText(self.tr("原料不足，已保留请求。") if state.pending else self.tr("已完成"))
        if force or self.state != state or not self.pages.isEnabled():
            refresh_grid = not self.grid.count() or self.state.updated != state.updated
            refresh_equip = (
                not self.equip_grid.count()
                or self.state.equip_stock != state.equip_stock
                or self.state.equip_requests != state.equip_requests
            )
            self.state = state
            self.pages.setEnabled(True)
            self.refresh.setEnabled(True)
            if refresh_grid:
                self.grid.populate(self.names, state, self.tr("可制作"), self.tr("库存"))
                if self.tabs.current_key() != "inventory":
                    self.grid.filter_items(self.search.text(), self.chinese, self.mode.currentIndex())
            if refresh_equip:
                self.equip_grid.populate(self.equip_names, state, self.tr)
                if self.tabs.current_key() != "equipment":
                    self._filter_equip(update_caption=False)
            self.tabs.set_count("details", (len(state.pending) + len(state.equip_requests)) or None)
            self.tabs.set_count("rules", len(state.rules) or None)
            self._update_details()
            self._update_rules()
            self._page(self.tabs.current_key())
        owned = self.executor and any(
            getattr(t, "owns_game", False) is True and self._active(t) for t in self.executor.onetime_tasks
        )
        self.continue_button.setEnabled(
            bool(
                (state.pending or state.running or state.equip_requests)
                and not (self._busy or owned or state.uncertain)
            )
        )
        self.refresh.setEnabled(not owned)
        self.continue_button.setText(self.tr("队列运行中") if owned and not self._busy else self.tr("制作"))
        if review and self.isVisible() and self.tabs.current_key() == "inventory":
            key, quantity, kiln = review
            if self._plan_dialog(key, quantity, kiln):
                self._choose_quantity(key, quantity, kiln)

    def _page(self, key):
        self.pages.setCurrentIndex(self.tabs.keys().index(key))
        self.search.setVisible(key in ("inventory", "equipment"))
        if key in ("inventory", "equipment"):
            self.search.setPlaceholderText(self._search_placeholder(key))
        self.mode.setVisible(key == "inventory")
        self.equip_slot.setVisible(key == "equipment")
        self.equip_group.setVisible(key == "equipment")
        self.add_rule.setVisible(key == "rules")
        self.cancel_button.setVisible(
            key == "details"
            and bool(
                self.state.pending
                or self.state.running
                or self.state.uncertain
                or self.state.delivery
                or self.state.equip_requests
            )
            and not self._busy
        )
        self.refresh.setVisible(not self._busy and key != "equipment")
        self.stop.setVisible(self._busy)
        if key == "inventory":
            self._filter()
        elif key == "equipment":
            self._filter_equip()
        elif key == "rules":
            self.caption.setText(self.tr("更新库存时，低于阈值就按设定数量下单。同一物品有待办时不重复下单。"))
        elif self.state.slots and self.state.next_check and not self.state.uncertain:
            self.caption.setText(
                self.tr("预计核对背包时间 {time}").format(
                    time=datetime.fromtimestamp(self.state.next_check).strftime("%m-%d %H:%M:%S")
                )
            )
        elif self.state.delivery_orders and not self.state.deliver_after:
            self.caption.setText(self.tr("订单未全部确认交付，请核对看板和终端预留。"))
        elif (
            self.state.delivery and not self.state.deliver_after and not self.state.running and not self.state.uncertain
        ):
            self.caption.setText(self.tr("已下单，待制作后再次交付。"))
        elif self.state.uncertain or (self.state.running and not self._busy):
            self.caption.setText(self.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        elif self.state.requests and self.state.equip_requests:
            self.caption.setText(self.tr("道具按背包净增量确认；装备在开工盘点的起始件数基础上按新增入包件数核销。"))
        elif self.state.requests:
            self.caption.setText(self.tr("入包数量按相邻两次背包库存的净增量确认。"))
        elif self.state.equip_requests:
            self.caption.setText(
                self.tr("装备在开工盘点的起始件数基础上按新增入包件数核销。双击装备行可修改数量或删除。")
            )
        else:
            self.caption.setText(self.tr("还没有制作请求。请在道具或装备页选择目标。"))

    def _filter(self):
        count = self.grid.filter_items(self.search.text(), self.chinese, self.mode.currentIndex())
        status = self.tr("共 {count} 种物品").format(count=count) if count else self.tr("没有匹配的物品")
        if not self.state.updated or self.state.stale:
            stamp = self.tr("请先更新背包库存。")
        else:
            stamp = self.tr("上次更新 {time}").format(
                time=datetime.fromtimestamp(self.state.updated).strftime("%m-%d %H:%M")
            )
        self.caption.setText("   ·   ".join((status, stamp, "+ " + self.tr("可制作"))))

    def _filter_equip(self, *, update_caption=True):
        slot_id = self.equip_slot.currentData() or 0
        group_name = self.equip_group.currentData() or ""
        count = self.equip_grid.filter_items(self.search.text(), self.chinese, slot_id, group_name)
        if not update_caption:
            return
        status = self.tr("共 {count} 件装备").format(count=count) if count else self.tr("没有匹配的装备")
        self.caption.setText("   ·   ".join((status, self.tr("制作时按目标部位自动盘点"), "+ " + self.tr("可制作"))))

    def _item_name(self, key):
        return self.tr("元素微粒") if key == PARTICLES else self.names[key]

    def _equip_status(self, req: EquipRequest) -> tuple[str, str]:
        if req.needs_review:
            return self.tr("批次待核对"), "warning"
        if req.in_flight > 0 or req.status == "制作中":
            return self.tr("制作中"), "accent"
        if req.status in _DANGER_EQUIP_STATUSES:
            return self.tr(req.status), "danger"
        if req.status in _WARNING_EQUIP_STATUSES:
            return self.tr(req.status), "warning"
        if req.status:
            return self.tr(req.status), "text_secondary"
        return self.tr("排队中"), "text_secondary"

    def _update_details(self):
        self.details.setRowCount(0)
        self.history.setRowCount(0)
        state = self.state
        plan = state.schedule()
        production = plan.production
        for key in dict.fromkeys(
            [*state.uncertain, *state.running, *plan.targets, *production, *plan.missing, *plan.used, *state.delivery]
        ):
            busy = state.running[key]
            queued = max(0, max(production[key], plan.targets[key]) - busy - state.uncertain[key])
            if state.uncertain[key]:
                status, role = self.tr("批次待核对"), "warning"
            elif busy:
                status, role = self.tr("制作中"), "accent"
            elif plan.missing[key]:
                status, role = self.tr("缺少 {count}").format(count=plan.missing[key]), "danger"
            elif queued:
                status, role = self.tr("排队中"), "text_secondary"
            elif key == PARTICLES:
                status, role = self.tr("开工前核对"), "text_secondary"
            else:
                status, role = self.tr("已备齐"), "success"
            if reserved := state.delivery[key]:
                reservation = self.tr("订单预留 {count}").format(count=reserved)
                if key in state.running or key in state.uncertain or queued or plan.missing[key]:
                    status += " · " + reservation
                else:
                    status, role = reservation, "warning" if not state.deliver_after else "text_secondary"
            _row(
                self.details,
                key,
                self._item_name(key),
                stock_count(state.stock, key) if key != PARTICLES else "—",
                busy or "—",
                queued or "—",
                status,
                role=role,
            )
        for req in state.equip_requests:
            known = req.current if req.checked else state.equip_stock.get(req.item)
            known_text = known if known is not None else "—"
            queued = max(0, req.remaining - req.in_flight) or "—"
            status, role = self._equip_status(req)
            detail_status = status
            if req.recipe:
                recipe_label = self.tr(FORGING_OPTION_LABELS.get(req.recipe, req.recipe))
                detail_status = f"{status} · {recipe_label}"
            _row(
                self.details,
                req.item,
                self.equip_names[req.item],
                known_text,
                req.in_flight or "—",
                queued,
                detail_status,
                role=role,
            )
        sources = {
            "manual": self.tr("手动"),
            "queue": self.tr("超级队列"),
            "board": self.tr("家园订单"),
            "rule": self.tr("自动补货"),
        }
        for req in reversed(state.requests):
            _row(
                self.history,
                req.item,
                self.names[req.item],
                sources[req.source],
                f"{req.done} / {req.quantity}",
                self.tr("制作中") if state.running[req.item] else self.tr("排队中"),
                role="text_secondary",
            )
        for req in reversed(state.equip_requests):
            status, role = self._equip_status(req)
            _row(
                self.history,
                req.item,
                self.equip_names[req.item],
                self.tr("装备锻造"),
                f"{req.done} / {req.quantity}",
                status,
                role=role,
            )

    def _edit_table_equip(self, table, row):
        cell = table.item(row, 0)
        if cell is not None:
            key = cell.data(KEY)
            if isinstance(key, int) and key in EQUIPMENT_TARGETS_BY_ID:
                self._equip_dialog(key)

    def _equip_dialog(self, key):
        account = self.state.account
        if isinstance(self._updating, HomeProductionTask):
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return
        target = EQUIPMENT_TARGETS_BY_ID[key]
        existing = next((r for r in self.state.equip_requests if r.item == key), None)
        if existing and existing.needs_review:
            self.message.setText(self.tr("请先在游戏中核对锻造队列，再点击「制作」确认。"))
            return
        known = existing.current if (existing is not None and existing.checked) else self.state.equip_stock.get(key)
        initial_qty = existing.quantity if existing is not None else MIN_EQUIP_QUANTITY
        dialog = Dialog(
            self,
            self.tr("编辑装备请求") if existing is not None else self.tr("装备制作"),
            ok_text=self.tr("确认下单"),
            cancel_text=self.tr("取消"),
            width=540,
        )
        if existing is not None:
            dialog.add_button("delete", self.tr("删除"), variant="danger")

        heading = QHBoxLayout()
        art = Label()
        art.setPixmap(item_icon(key).pixmap(48, 48))
        heading.addWidget(art)
        meta_col = QVBoxLayout()
        meta_col.setSpacing(2)
        meta_col.addWidget(Label(self.equip_names[key], "strong"))
        stock_hint = (
            self.tr("上次盘点 {count}").format(count=known)
            if known is not None
            else self.tr("制作时按目标部位自动盘点")
        )
        subtitle_parts = [self.tr(target.slot_name), self.tr(target.group_name), stock_hint]
        if existing is not None and existing.done:
            subtitle_parts.append(
                self.tr("已入包 {done} / {quantity}").format(done=existing.done, quantity=existing.quantity)
            )
        meta_col.addWidget(Label("  ·  ".join(subtitle_parts), "secondary", word_wrap=True))
        heading.addLayout(meta_col, 1)
        dialog.body.addLayout(heading)

        dialog.body.addWidget(Label(self.tr("制作数量"), "strong"))
        number = NumberBox(initial_qty, MIN_EQUIP_QUANTITY, MAX_EQUIP_QUANTITY)
        number.spin_box.setAccessibleName(self.tr("制作数量"))
        for sign in (1, -1):
            row = QHBoxLayout()
            for step in (1, 5, 10, 50):
                button = Button(f"{step * sign:+}", size="small")
                button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
                button.clicked.connect(lambda _, n=step * sign, box=number: box.setValue(box.value() + n))
                row.addWidget(button, 1)
            dialog.body.addLayout(row)
            if sign == 1:
                dialog.body.addWidget(number)
        dialog.body.addWidget(
            Label(
                self.tr("在开工盘点的起始件数基础上新增制作，新入包满设定件数即停，不消耗织造图谱。"),
                "secondary",
                word_wrap=True,
            )
        )

        table = _table(self.tr("配方"), self.tr("掉率"), self.tr("微粒消耗"))
        for cand in target.candidates:
            rate = f"{cand.weight_bps / 100:.2f}".rstrip("0").rstrip(".") + "%"
            _row(table, None, self.tr(forging_recipe_label(cand.recipe)), rate, cand.particle_cost)
        table.setFixedHeight(min(240, max(100, table.rowCount() * 46 + 44)))
        dialog.body.addWidget(table)

        def focus(box=number):
            box.spin_box.setFocus()
            box.spin_box.selectAll()

        QTimer.singleShot(0, dialog, focus)
        _restore_default_cursors(dialog)
        try:
            accepted = dialog.exec()
            if not accepted and dialog.choice != "delete":
                return
            if isinstance(self._updating, HomeProductionTask):
                self.message.setText(self.tr("请先停止正在运行的任务。"))
                return
            with self.store.edit(account=account) as state:
                current = next((r for r in state.equip_requests if r.item == key), None)
                if current != existing:
                    self.message.setText(self.tr("运行记录已变化，请重新核对。"))
                    return
                if accepted:
                    state.request_equipment(key, int(number.value()))
                else:
                    state.remove_equipment_request(key)
            if accepted:
                self.tabs.set_current("details")
            self._tick(force=True)
        except BlockingIOError:
            self.message.setText(self.tr("请先停止正在运行的任务。"))
        except (OSError, ValueError) as error:
            self.message.setText(str(error))
        finally:
            dialog.deleteLater()

    def _update_rules(self):
        self.rules.setRowCount(0)
        for key, rule in self.state.rules.items():
            count = stock_count(self.state.stock, key) if self.state.updated else "—"
            _row(
                self.rules,
                key,
                self.names[key],
                count,
                rule.threshold,
                rule.quantity,
                self.tr("启用") if rule.enabled else self.tr("停用"),
                "",
                role=None,
            )
            edit = Button(self.tr("编辑"), variant="subtle", size="small")
            edit.unsetCursor()
            edit.clicked.connect(lambda _, k=key: self._rule_dialog(k))
            self.rules.setCellWidget(self.rules.rowCount() - 1, 5, edit)

    def _rule_dialog(self, key=None):
        account = self.state.account
        rule = self.state.rules.get(key, Rule(10, 10))
        dialog = Dialog(
            self,
            self.tr("编辑请求") if key else self.tr("新增请求"),
            ok_text=self.tr("保存"),
            cancel_text=self.tr("取消"),
            width=460,
        )
        choices = ComboBox()
        if key is None:
            search = QLineEdit()
            search.setPlaceholderText(self._search_placeholder("inventory"))
            search.setClearButtonEnabled(True)
            dialog.body.addWidget(search)
            chinese = self.chinese

            def filter_choices(text):
                choices.clear()
                for k in TERMINAL_RECIPES:
                    if k not in self.state.rules and (
                        matches_item(self.names[k], text, chinese=chinese)
                        or (
                            chinese and k in BACKPACK_ITEMS and matches_item(BACKPACK_ITEMS[k].name, text, chinese=True)
                        )
                    ):
                        choices.addItem(item_icon(k), self.names[k], k)
                dialog.ok_button.setEnabled(bool(choices.count()))

            search.textChanged.connect(filter_choices)
            filter_choices("")
            choices.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            dialog.body.addWidget(choices)
        else:
            dialog.body.addWidget(Label(self.names[key], "strong"))
            dialog.add_button("delete", self.tr("删除"), variant="danger")
        form = QFormLayout()
        threshold = NumberBox(rule.threshold, 1, MAX_QUANTITY)
        quantity = NumberBox(rule.quantity, 1, MAX_QUANTITY)
        enabled = QCheckBox(self.tr("启用"))
        enabled.setChecked(rule.enabled)
        kiln = QCheckBox(self.tr("使用元素石炉转换"))
        kiln.setChecked(rule.kiln)
        form.addRow(self.tr("库存低于"), threshold)
        form.addRow(self.tr("下单数量"), quantity)
        form.addRow("", enabled)
        form.addRow("", kiln)
        dialog.body.addLayout(form)
        _restore_default_cursors(dialog)
        try:
            if dialog.exec():
                with self.store.edit(account=account) as state:
                    state.rules[key or choices.currentData()] = Rule(
                        int(threshold.value()), int(quantity.value()), enabled.isChecked(), kiln.isChecked()
                    )
            elif dialog.choice == "delete":
                with self.store.edit(account=account) as state:
                    state.rules.pop(key, None)
            self._tick()
        except (OSError, ValueError) as error:
            self.message.setText(str(error))
        finally:
            dialog.deleteLater()

    def _choose(self, item):
        key = item.data(KEY)
        if key not in TERMINAL_RECIPES:
            self.message.setText(self.names[key] + "  ·  " + self.tr("此物品没有家园制作配方。"))
            return
        self._choose_quantity(key, 1, False)

    def _choose_quantity(self, key, quantity, allow_kiln):
        while True:
            dialog = Dialog(self, self.tr("选择数量"), ok_text=self.tr("下一页"), cancel_text=self.tr("取消"))
            heading = QHBoxLayout()
            art = Label()
            art.setPixmap(item_icon(key).pixmap(48, 48))
            heading.addWidget(art)
            heading.addWidget(Label(self.names[key], "strong"), 1)
            dialog.body.addLayout(heading)
            number = NumberBox(quantity, 1, MAX_QUANTITY)
            number.spin_box.setAccessibleName(self.tr("制作数量"))
            for sign in (1, -1):
                row = QHBoxLayout()
                for step in (1, 10, 100, 1000):
                    button = Button(f"{step * sign:+}", size="small")
                    button.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
                    button.clicked.connect(lambda _, n=step * sign, box=number: box.setValue(box.value() + n))
                    row.addWidget(button, 1)
                dialog.body.addLayout(row)
                if sign == 1:
                    dialog.body.addWidget(number)
            kiln = QCheckBox(self.tr("使用元素石炉转换"))
            kiln.setChecked(allow_kiln)
            dialog.body.addWidget(kiln)

            def focus(box=number):
                box.spin_box.setFocus()
                box.spin_box.selectAll()

            QTimer.singleShot(0, dialog, focus)
            _restore_default_cursors(dialog)
            accepted = dialog.exec()
            quantity = int(number.value())
            allow_kiln = kiln.isChecked()
            dialog.deleteLater()
            if not accepted or not self._plan_dialog(key, quantity, allow_kiln):
                break

    def _plan_dialog(self, key, quantity, kiln=False):
        state = self.state
        needs_refresh = not state.updated or state.stale or bool(state.uncertain or (state.running and not state.slots))
        title = self.tr("生产计划")
        description = f"{self.names[key]}  ×  {quantity:,}"
        dialog = Dialog(self, title, description, ok_text=self.tr("确认下单"), cancel_text=self.tr("取消"), width=650)
        dialog.add_button("back", self.tr("上一步"))
        if needs_refresh:
            dialog.body.addWidget(Label(self.tr("请先更新背包库存。"), "secondary"))
            dialog.ok_button.setText(self.tr("更新背包库存"))
            dialog.ok_button.setEnabled(not self._busy)
            _restore_default_cursors(dialog)
            accepted = dialog.exec()
            dialog.deleteLater()
            if accepted:
                self._launch(True)
                if self._updating:
                    self._review_after_scan = key, quantity, kiln
            return dialog.choice == "back"

        plan = state.preview(key, quantity, kiln=kiln)
        production = plan.production
        table = _table(self.tr("物品"), self.tr("使用库存"), self.tr("需制作"), self.tr("缺少"))
        for k in dict.fromkeys([*plan.missing, key, *production, *plan.used]):
            _row(
                table,
                k,
                self._item_name(k),
                plan.used[k] or "—",
                production[k] or "—",
                plan.missing[k] or "—",
                role="danger" if plan.missing[k] else "text_tertiary",
            )
        table.setFixedHeight(min(max(146, self.window().height() - 310), table.rowCount() * 46 + 54))
        dialog.body.addWidget(table)
        if key in FOOD_PRIORITIES:
            dialog.body.addWidget(
                Label(self.tr("由游戏按优先级选料，成品不限星级，各星级合计入包。"), "secondary", word_wrap=True)
            )
        elif len(TERMINAL_RECIPES[key].products) > 1:
            dialog.body.addWidget(
                Label(
                    self.tr("优先使用同星食材，必要时精确混星。仅在预览星级符合要求且无升星概率时开工。"),
                    "secondary",
                    word_wrap=True,
                )
            )
        if plan.missing:
            dialog.body.addWidget(Label(self.tr("原料不足，无法开始生产。"), "secondary"))
            dialog.ok_button.setEnabled(False)
        elif plan.used[PARTICLES]:
            dialog.body.addWidget(Label(self.tr("元素微粒将在开工前核对。"), "secondary"))
        _restore_default_cursors(dialog)
        accepted = dialog.exec()
        dialog.deleteLater()
        if accepted:
            self._submit(key, quantity, plan, kiln, account=state.account)
        return dialog.choice == "back"

    def _submit(self, key, quantity, plan, kiln=False, *, account=None):
        try:
            with self.store.edit(account=self.state.account if account is None else account) as state:
                if (
                    not state.updated
                    or state.stale
                    or state.uncertain
                    or (state.running and not state.slots)
                    or state.preview(key, quantity, kiln=kiln) != plan
                    or plan.missing
                ):
                    self.message.setText(self.tr("库存或请求已变化，请重新确认计划。"))
                    return
                state.request(key, quantity, kiln=kiln)
        except (OSError, ValueError) as error:
            self.message.setText(str(error))
            return
        self.tabs.set_current("details")
        self._tick(force=True)

    def _cancel(self):
        account = self.state.account
        if self._busy or (
            self.executor
            and (
                self.executor.current_job
                or self.executor.current_task
                or any(self._active(t) for t in self.executor.onetime_tasks)
            )
        ):
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return
        dialog = Dialog(
            self,
            self.tr("取消待办"),
            self.tr("清除所有未完成请求和待核对记录？游戏内已开工的批次会继续生产。"),
            ok_text=self.tr("确认"),
            cancel_text=self.tr("取消"),
            danger=True,
        )
        _restore_default_cursors(dialog)
        try:
            if dialog.exec():
                with self.store.edit(account=account) as state:
                    state.cancel_pending()
                self._tick(force=True)
        except (ValueError, OSError) as error:
            self.message.setText(str(error))
        finally:
            dialog.deleteLater()

    def _ready(self):
        executor = self.executor
        if executor is None or getattr(executor.device_manager, "capture_method", None) is None:
            self.message.setText(self.tr("请先连接游戏窗口。"))
            return False
        if (
            self._busy
            or executor.current_task
            or executor.current_job
            or executor.exclusive_owner
            or any(self._active(t) for t in executor.onetime_tasks)
        ):
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return False
        return True

    def _review_forge(self):
        account = self.state.account
        pending = [r for r in self.store.read().equip_requests if r.needs_review]
        if not pending:
            return True
        dialog = Dialog(
            self,
            self.tr("批次待核对"),
            self.tr("上次锻造未能确认开工。请核对游戏中的锻造队列，确认后将收取并重新盘点装备。")
            + "\n"
            + "、".join(self.equip_names[r.item] for r in pending),
            ok_text=self.tr("已核对"),
            cancel_text=self.tr("取消"),
        )
        try:
            if not dialog.exec() or not self._ready():
                return False
            with self.store.edit(account=account) as state:
                current = [r for r in state.equip_requests if r.needs_review]
                if current != pending:
                    self.message.setText(self.tr("运行记录已变化，请重新核对。"))
                    return False
                for entry in current:
                    entry.status = ""
                    entry.in_flight = 0
            return True
        finally:
            dialog.deleteLater()

    def _launch(self, refresh):
        if self.executor is None:
            self.message.setText(self.tr("请先连接游戏窗口。"))
            return
        if self._busy:
            return
        task = self.get_task(HomeInventoryTask if refresh else HomeProductionTask)
        try:
            if refresh:
                if (
                    self.executor.current_job
                    or self.executor.exclusive_owner
                    or any(
                        getattr(t, "owns_game", False) is True and self._active(t) for t in self.executor.onetime_tasks
                    )
                ):
                    self.message.setText(self.tr("请先停止正在运行的任务。"))
                    return
            elif self._ready() and self._review_forge():
                task.requested_store = self.store
            else:
                return
            self._track_update(task)
            if not self._active(task):
                start_task(task, self)
            self._page(self.tabs.current_key())
            self.timer.start()
        except Exception as error:
            if isinstance(task, HomeProductionTask):
                task.requested_store = None
            self._updating = None
            self.message.setText(str(error))

    def _stop(self):
        if self._updating:
            self._review_after_scan = None
            stop_task(self._updating)
