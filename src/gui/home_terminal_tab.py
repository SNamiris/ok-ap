"""Backpack browser, crafting monitor and replenishment rules."""

from dataclasses import replace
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
    QListView,
    QSizePolicy,
    QStackedWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from src.account.session import session_account
from src.account.store import registered_accounts
from src.data.home_buildings import HomeBuilding
from src.data.home_forging import (
    EQUIPMENT_OPTION_GROUPS,
    EQUIPMENT_SLOTS,
    EQUIPMENT_TARGETS_BY_ID,
    FORGING_OPTION_LABELS,
    forging_recipe_label,
)
from src.data.home_orders import BACKPACK_ITEMS, FOOD_PRIORITIES, TERMINAL_RECIPES, output_ids, stock_count
from src.data.lang import get_lang_accessor
from src.gui.home_item_grid import (
    KEY,
    EquipmentGrid,
    ItemGrid,
    RecipeModel,
    backpack_item_names,
    equipment_progress,
    graded_name,
    item_icon,
    priority_names,
)
from src.gui.home_rule_table import RuleTable, fit_recipe_column
from src.home.account_ledger import ledger_for
from src.home.grouping import group_by_building
from src.home.planner import PARTICLES, Plan
from src.home.terminal import (
    MAX_EQUIP_QUANTITY,
    MAX_QUANTITY,
    MIN_EQUIP_QUANTITY,
    EquipRequest,
    LedgerConflictError,
    Request,
    Rule,
    RuleResult,
    TerminalState,
    TerminalStore,
)
from src.super_queue.scheduler import Done
from src.tasks.account_session import QueueEnvironment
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


def _row(table, key, name, *values, role=None, status_column=None, row_id=None):
    row = table.rowCount()
    table.insertRow(row)
    for column, value in enumerate((name, *values)):
        item = QTableWidgetItem(str(value))
        item.setData(KEY, key)
        if row_id is not None:
            item.setData(KEY + 1, row_id)
        item.setToolTip(str(value))
        if not column and (key in BACKPACK_ITEMS or key in FOOD_PRIORITIES or key in EQUIPMENT_TARGETS_BY_ID):
            item.setIcon(item_icon(key))
        if column:
            item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        if role and column == (len(values) if status_column is None else status_column):
            item.setForeground(theme.color(role))
        table.setItem(row, column, item)


class HomeTerminalTab(CustomTab):
    name = "家园终端"
    icon = Icon.GAME
    add_after_default_tabs = False

    def __init__(self):
        super().__init__()
        self._store: TerminalStore | None = None
        self.state = TerminalState()
        self._updating = None
        self._update_store = None
        self._completed_before_update = 0
        self._single_round = False
        self._rules_view: tuple[TerminalStore, TerminalState] | None = None
        self._dirty_pages = {"inventory", "equipment", "details"}
        self.names, self._short_names = backpack_item_names(self)
        self.names.update(priority_names(self))
        self.equip_names = {key: self.tr(target.item.name) for key, target in EQUIPMENT_TARGETS_BY_ID.items()}
        self.vBoxLayout.setSpacing(12)
        self._account_names = {}
        self.account_picker = ComboBox()
        self.execution_label = Label("", "strong")
        self.execution_label.setTextFormat(Qt.TextFormat.PlainText)
        accounts = QHBoxLayout()
        accounts.addWidget(Label(self.tr("查看账号"), "secondary"))
        accounts.addWidget(self.account_picker, 1)
        accounts.addWidget(Label(self.tr("执行账号"), "secondary"))
        accounts.addWidget(self.execution_label, 1)
        self.addLayout(accounts)
        self.account_picker.currentIndexChanged.connect(self._switch_view)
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
        self.single_round_button = Button(self.tr("单轮制作"), icon="bolt", variant="tonal")
        self.single_round_button.hide()
        self.single_round_button.clicked.connect(lambda: self._launch(False, single_round=True))
        toolbar.addWidget(self.single_round_button)
        self.continue_button = Button(self.tr("循环制作"))
        self.continue_button.hide()
        self.continue_button.clicked.connect(lambda: self._launch(False))
        toolbar.addWidget(self.continue_button)
        self.review_button = Button(self.tr("手动核对"))
        self.review_button.clicked.connect(self._manual_review)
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
        self.grid = ItemGrid(self._short_names)
        self.grid.clicked.connect(self._choose)
        self.pages.addWidget(self.grid)
        self.equip_grid = EquipmentGrid()
        self.equip_grid.clicked.connect(lambda item: self._equip_dialog(item.data(KEY)))
        self.pages.addWidget(self.equip_grid)
        self.search.textChanged.connect(self._on_search_changed)
        self.mode.currentIndexChanged.connect(self._filter)
        self.equip_slot.currentIndexChanged.connect(self._on_equip_slot_changed)
        self.equip_group.currentIndexChanged.connect(lambda _: self._filter_equip())

        details = QWidget()
        layout = QVBoxLayout(details)
        layout.setContentsMargins(0, 0, 0, 0)
        self.prepare_inventory = QCheckBox(self.tr("制作前收取产物并盘点背包"))
        self.prepare_inventory.setChecked(True)
        self.prepare_inventory.setToolTip(
            self.tr("每轮先收取制作和牧场产物，再扫描常规背包。关闭后只用现场能核实的数量，不等下一轮。")
        )
        self.prepare_inventory.clicked.connect(self._set_preparation)
        preparation = QHBoxLayout()
        preparation.addWidget(self.prepare_inventory, 1)
        preparation.addWidget(self.review_button)
        layout.addLayout(preparation)
        self.details = _table(
            self.tr("物品"), self.tr("上次盘点"), self.tr("制作中"), self.tr("排队中"), self.tr("状态")
        )
        self.details.cellDoubleClicked.connect(lambda row, _: self._edit_table_equip(self.details, row))
        layout.addWidget(self.details, 3)
        layout.addWidget(Label(self.tr("制作请求"), "strong"))
        self.history = _table(
            self.tr("配方"),
            self.tr("来源"),
            self.tr("已开工 / 请求"),
            self.tr("状态"),
            self.tr("制作中"),
            self.tr("待排"),
            self.tr("建筑"),
        )
        header = self.history.horizontalHeader()
        header.setMinimumSectionSize(68)
        header.moveSection(6, 0)
        header.moveSection(4, 6)
        fit_recipe_column(self.history, 0)
        self.history.cellDoubleClicked.connect(lambda row, _: self._edit_table_equip(self.history, row))
        layout.addWidget(self.history, 2)
        self.pages.addWidget(details)
        self.rules = RuleTable(self.tr)
        self.rules.editRequested.connect(self._rule_dialog)
        self.rules.moveRequested.connect(self._move_rule)
        self.rules.dragCancelled.connect(self._update_rules)
        self.pages.addWidget(self.rules)

        self.message = Label("", "secondary", word_wrap=True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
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

    def _queue_environment(self) -> QueueEnvironment | None:
        if self.executor:
            for task in self.executor.onetime_tasks:
                environment = getattr(task, "environment", None)
                if isinstance(environment, QueueEnvironment):
                    return environment
        return None

    def _game_owned(self):
        if self._queue_environment() is not None:
            return True
        return self.executor and any(
            getattr(t, "owns_game", False) is True and self._active(t) for t in self.executor.onetime_tasks
        )

    def _switch_view(self):
        if not self._busy:
            self.message.setText("")
        self._tick(force=True)

    @property
    def store(self) -> TerminalStore:
        if self._store is None:
            raise ValueError(self.tr("请核对账号与家园终端的归属。"))
        return self._store

    def _view_account(self):
        selected = self.account_picker.currentData()
        if selected is not None:
            return selected
        environment = self._queue_environment()
        return environment.scope.account_id if environment else session_account(self.executor)

    def _read_view(self):
        names = {"": self.tr("本机会话"), **registered_accounts()}
        if names != self._account_names:
            selected = self.account_picker.currentData()
            self._account_names = names
            self.account_picker.blockSignals(True)
            try:
                self.account_picker.clear()
                self.account_picker.addItem(self.tr("跟随执行账号"), None)
                for key, label in names.items():
                    self.account_picker.addItem(label, key)
                if selected is not None:
                    if selected not in names:
                        self.account_picker.addItem(selected, selected)
                    self.account_picker.setCurrentIndex(self.account_picker.findData(selected))
            finally:
                self.account_picker.blockSignals(False)
        environment = self._queue_environment()
        executing = environment.scope.account_id if environment else session_account(self.executor)
        self.execution_label.setText(names.get(executing, executing))
        selected = self.account_picker.currentData()
        account = executing if selected is None else selected
        if account not in names:
            raise ValueError(self.tr("请核对账号与家园终端的归属。"))
        store = environment.home_store if environment and executing == account else ledger_for(account)
        state = store.read()
        if state.account != account:
            raise ValueError(self.tr("请核对账号与家园终端的归属。"))
        self._store = store
        return state

    def _edit_view(self, account):
        # A modal can outlive a queue block. Never redirect a pending edit to a new owner.
        if not self.pages.isEnabled() or self._view_account() != account:
            raise ValueError(self.tr("运行记录已变化，请重新核对。"))
        return self.store.edit(account=account)

    def _set_preparation(self, enabled):
        reviewed = self.state
        try:
            if not self._idle():
                return
            with self._edit_view(reviewed.account) as current:
                if current.prepare_inventory != reviewed.prepare_inventory:
                    raise LedgerConflictError(self.tr("运行记录已变化，请重新核对。"))
                current.prepare_inventory = enabled
        except (OSError, ValueError) as error:
            self.message.setText(str(error))
        finally:
            self._tick(force=True)

    @staticmethod
    def _needs_full_scan(state):
        return bool((state.uncertain and not state.starting) or (state.running and not state.slots))

    @staticmethod
    def _review_equipment(state):
        return next((r for r in state.equip_requests if r.needs_review), None)

    def _can_produce(self, state):
        return state.has_production_work and not self._needs_full_scan(state) and not state.starting

    def _review_hint(self, state):
        if self._needs_full_scan(state):
            return self.tr("有批次尚未核实入包，请检查游戏后更新库存。")
        if state.starting:
            return self.tr("批次待核对") + " · " + self.tr("手动核对")
        if state.has_frozen:
            return self.tr("部分物品已冻结，请手动核对开工结果。")
        if self._review_equipment(state):
            return self.tr("请在制作详情中手动核对锻造是否已开工。")
        return ""

    def _track_update(self, task):
        self._updating = task
        self._update_store = task.active_store or task.requested_store
        self._completed_before_update = task.completed_runs
        self._single_round = isinstance(task, HomeProductionTask) and task.single_round_requested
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
        completed = False
        was_production = False
        was_single_round = False
        round_result = None
        stopped_error = None
        was_stopped = False
        update_store = self._update_store
        if self._updating and not self._active(self._updating):
            task = self._updating
            self._updating = None
            self._update_store = None
            was_production = isinstance(task, HomeProductionTask)
            was_single_round, self._single_round = self._single_round, False
            task.requested_store = None
            if was_production:
                task.single_round_requested = False
            completed = task.completed_runs != self._completed_before_update
            was_stopped = not completed
            if was_production and completed:
                round_result = task.last_round_result
            if was_stopped or was_production:
                stopped_error = task.info_get(task.tr("Error"))
                if stopped_error:
                    self.message.setText(stopped_error)
            force = True
        if not self._busy and not self.isVisible():
            self.timer.stop()
        try:
            state = self._read_view()
        except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
            self._store = None
            self.message.setText(self.tr("无法读取家园终端数据。{error}").format(error=error))
            self.pages.setEnabled(False)
            self.pages.hide()
            self.caption.hide()
            self.tabs.set_count("details", None)
            self.tabs.set_count("rules", None)
            self.stop.setVisible(self._busy)
            self.add_rule.setEnabled(False)
            self.cancel_button.setEnabled(False)
            self.refresh.setEnabled(False)
            self.continue_button.setEnabled(False)
            self.single_round_button.setEnabled(False)
            self.review_button.setEnabled(False)
            return
        if self._busy or completed or was_stopped:
            try:
                if update_store is None:
                    update_store = ledger_for(session_account(self.executor))
                    if self._busy:
                        self._update_store = update_store
                activity = state if update_store is self.store else update_store.read()
                self._show_activity(
                    activity,
                    completed,
                    was_production,
                    was_stopped,
                    stopped_error,
                    was_single_round,
                    result=round_result,
                )
            except (OSError, ValueError) as error:
                self.message.setText(self.tr("无法读取家园终端数据。{error}").format(error=error))
        self._display(state, force)

    def _round_status(self, result: Done, state):
        if result.result == "materials":
            # A blocked loop can also mean a locked recipe, a full building or unreadable stock.
            reasons = []
            for row in [*state.pending, *(rule for rule in state.rules if rule.enabled)]:
                key = row.rule_id if isinstance(row, Rule) else row.id
                outcome = state.results.get(key)
                if outcome and (
                    outcome.detail or outcome.status not in ("stock", "ready", "pending", "queued", "done")
                ):
                    reasons.append(self._result_status(outcome, row if isinstance(row, Rule) else None)[0])
            for req in state.equip_requests:
                if req.remaining and req.status and req.status != "制作中":
                    reasons.append(self._equip_status(req)[0])
            if reasons:
                return " · ".join(dict.fromkeys(reasons))
        return result.detail or {
            "done": self.tr("已完成"),
            "pending": self.tr("本轮没有可排产的请求。"),
            "skipped": self.tr("已跳过"),
            "materials": self.tr("原料不足，已保留请求。"),
            "failed": self.tr("失败"),
        }.get(result.result, self.tr("待核对"))

    def _show_activity(
        self, state, completed, was_production, was_stopped, stopped_error, was_single_round=False, *, result=None
    ):
        if stopped_error:
            return
        if was_stopped:
            hint = self._review_hint(state) if was_production else ""
            self.message.setText(hint or self.tr("已停止"))
            return
        if self._updating:
            task = self._updating
            if task.running and not task.paused:
                if self._single_round:
                    self.message.setText(self.tr("正在单轮制作…"))
                elif isinstance(task, HomeProductionTask):
                    if until := getattr(task, "waiting_until", 0):
                        self.message.setText(
                            self.tr("循环制作 · 等待工位空闲或前置材料完成，下次制作 {time}").format(
                                time=datetime.fromtimestamp(until).strftime("%m-%d %H:%M:%S")
                            )
                        )
                    else:
                        self.message.setText(self.tr("正在循环制作…"))
                else:
                    self.message.setText(self.tr("正在收集并扫描背包…"))
            elif status := task_status(task, self.executor):
                self.message.setText(status[0])
        elif completed and was_production:
            mode = self.tr("单轮制作") if was_single_round else self.tr("循环制作")
            status = self._round_status(result, state) if result is not None else self.tr("待核对")
            self.message.setText(" · ".join(dict.fromkeys(filter(None, (mode, status, self._review_hint(state))))))
        elif completed:
            self.message.setText(self.tr("已完成"))

    def _display(self, state, force):
        changed = self.state != state
        if (
            force
            or changed
            or not self.pages.isEnabled()
            or (self.tabs.current_key() == "rules" and self._rules_view and self._rules_view[0] is not self._store)
        ):
            if (
                self.state.account != state.account
                or self.state.updated != state.updated
                or self.state.stock != state.stock
                or self.state.delta != state.delta
                or self.state.stale != state.stale
            ):
                self._dirty_pages.add("inventory")
            if self.state.equip_requests != state.equip_requests:
                self._dirty_pages.add("equipment")
            if changed:
                self._dirty_pages.add("details")
                self.state = state
            self.prepare_inventory.setChecked(state.prepare_inventory)
            self.pages.setEnabled(True)
            self.pages.show()
            self.caption.show()
            self.add_rule.setEnabled(True)
            self.cancel_button.setEnabled(True)
            pending_reviews = sum(not slot.allocations for slot in state.pending_starts)
            self.tabs.set_count("details", (len(state.pending) + len(state.equip_requests) + pending_reviews) or None)
            self.tabs.set_count("rules", len(state.rules) or None)
            self._page(self.tabs.current_key())
        elif self.tabs.current_key() == "details":
            # The first deadline can pass without a ledger write or a page change.
            self._update_details_caption()
        owned = self._game_owned()
        environment = self._queue_environment()
        executable = state.account == (environment.scope.account_id if environment else session_account(self.executor))
        warning = self.tr("查看其他账号不会切换游戏账号。请切回执行账号后再运行任务。") if not executable else ""
        self.account_picker.setToolTip(warning)
        idle = not (owned or self._occupied())
        self.prepare_inventory.setEnabled(idle)
        available = executable and idle and self._can_produce(state)
        self.single_round_button.setEnabled(available)
        self.continue_button.setEnabled(available)
        self.single_round_button.setToolTip(
            warning or self.tr("按启用的规则、道具请求和锻造次数制作一轮，不等待出炉。")
        )
        self.continue_button.setToolTip(
            warning or self.tr("有可推进的需求时继续制作。MAX 可能持续消耗原料，可随时停止。")
        )
        self.review_button.setEnabled(idle)
        review = state.starting or state.interrupted_forge
        self.refresh.setEnabled(executable and not owned and not self._busy and not review)
        self.refresh.setToolTip(
            warning
            or (
                self.tr("请先核对开工结果，再更新库存。")
                if review
                else self.tr("收集家园产物，盘点常规道具并更新补货规则状态。")
            )
        )

    def _page(self, key):
        self.pages.setCurrentIndex(self.tabs.keys().index(key))
        self.search.setVisible(key in ("inventory", "equipment"))
        if key in ("inventory", "equipment"):
            self.search.setPlaceholderText(self._search_placeholder(key))
        self.mode.setVisible(key == "inventory")
        self.equip_slot.setVisible(key == "equipment")
        self.equip_group.setVisible(key == "equipment")
        self.add_rule.setVisible(key == "rules")
        self.single_round_button.setVisible(key == "details")
        self.continue_button.setVisible(key == "details")
        self.review_button.setVisible(
            key == "details"
            and not self._busy
            and bool(self.state.pending_starts or self._review_equipment(self.state))
        )
        self.cancel_button.setVisible(
            key == "details"
            and bool(
                self.state.pending
                or self._needs_full_scan(self.state)
                or self.state.delivery
                or any(
                    (r.legacy and not r.cancelled) or r.remaining > r.pending_count for r in self.state.equip_requests
                )
            )
            and not self._busy
        )
        self.refresh.setVisible(not self._busy and key != "equipment")
        self.stop.setVisible(self._busy)
        # While hidden a running task still needs status and launch guards, but no table or card layout.
        if not self.isVisible() or not self.pages.isEnabled():
            return
        if key == "inventory":
            self._filter()
        elif key == "equipment":
            self._filter_equip()
        elif key == "rules":
            self._update_rules()
            self.caption.setText(self.tr("拖动左侧手柄调整补货顺序，双击编辑。MAX 按可用原料和空位补产。"))
        else:
            if "details" in self._dirty_pages:
                self._update_details()
                self._dirty_pages.remove("details")
            self._update_details_caption()

    def _update_details_caption(self):
        parts = [self._details_caption()]
        if self.state.has_frozen and not self.state.starting and (deadline := self._deadline_caption()):
            parts.append(deadline)
        if self.state.last_verified:
            stamp = datetime.fromtimestamp(self.state.last_verified).strftime("%m-%d %H:%M:%S")
            parts.append(self.tr("上次核验 {time}").format(time=stamp))
        self.caption.setText("   ·   ".join(parts))

    def _details_caption(self):
        state = self.state
        if hint := self._review_hint(state):
            return hint
        if deadline := self._deadline_caption():
            return deadline
        if state.delivery_orders and not state.deliver_after:
            return self.tr("订单未全部确认交付，请核对看板和终端预留。")
        if state.deliver_after:
            return self.tr("待交付 {count} 单").format(count=state.deliver_after)
        if state.delivery and not state.deliver_after and not state.running:
            return self.tr("已下单，待制作后再次交付。")
        if state.equip_requests:
            return self.tr("装备按确认开工的锻造次数计数。双击装备行可编辑请求。")
        if state.requests or state.running or state.delivery or any(r.enabled for r in state.rules):
            return self.tr("启动制作时核实库存和原料，按确认开工量记录进度。")
        if state.delivered:
            return self.tr("已完成")
        return self.tr("还没有制作请求。请在道具或装备页选择目标。")

    def _deadline_caption(self):
        deadlines = [slot.finish_at for slot in self.state.slots]
        deadlines.extend(
            r.finish_at for r in self.state.equip_requests if r.in_flight and r.finish_at and not r.needs_review
        )
        if not deadlines:
            return ""
        earliest = datetime.fromtimestamp(min(deadlines))
        if earliest <= datetime.now():
            return self.tr("预计已有批次完成，等待收取")
        return self.tr("预计最早完成 {time}").format(time=earliest.strftime("%m-%d %H:%M:%S"))

    def _filter(self):
        filters = self.search.text(), self.chinese, self.mode.currentIndex()
        if "inventory" in self._dirty_pages:
            craft = self.tr("可制作") if self.state.updated and not self.state.stale else self.tr("开工时检查")
            count = self.grid.populate(self.names, self.state, craft, self.tr("上次盘点"), *filters)
            self._dirty_pages.remove("inventory")
        else:
            count = self.grid.filter_items(*filters)
        status = self.tr("共 {count} 种物品").format(count=count) if count else self.tr("没有匹配的物品")
        parts = [status, "+ " + self.tr("可制作")]
        if self.state.updated:
            stamp = datetime.fromtimestamp(self.state.updated).strftime("%m-%d %H:%M")
            parts.append(self.tr("上次盘点") + " " + stamp)
        if not self.state.updated or self.state.stale:
            parts.append(self.tr("启动制作时核实库存和原料，按确认开工量记录进度。"))
        self.caption.setText("   ·   ".join(parts))

    def _filter_equip(self):
        filters = (
            self.search.text(),
            self.chinese,
            self.equip_slot.currentData() or 0,
            self.equip_group.currentData() or "",
        )
        if "equipment" in self._dirty_pages:
            count = self.equip_grid.populate(self.equip_names, self.state, self.tr, *filters)
            self._dirty_pages.remove("equipment")
        else:
            count = self.equip_grid.filter_items(*filters)
        status = self.tr("共 {count} 件装备").format(count=count) if count else self.tr("没有匹配的装备")
        self.caption.setText("   ·   ".join((status, "+ " + self.tr("登记锻造次数"))))

    def _item_name(self, key):
        return self.tr("元素微粒") if key == PARTICLES else graded_name(key, self.names[key])

    def _equip_status(self, req: EquipRequest) -> tuple[str, str]:
        if req.needs_review:
            count = f" × {req.pending_count}" if req.pending_count else ""
            return (self.tr("已冻结，待核对") if req.frozen_finish_at else self.tr("批次待核对")) + count, "warning"
        if req.legacy:
            return self.tr("请重新填写锻造次数"), "warning"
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
        self.history.clearSpans()
        self.history.setRowCount(0)
        state = self.state
        fresh = state.updated and not state.stale
        if fresh:
            plan = state.schedule()
        else:
            # A missing snapshot says nothing about material shortages or what is available.
            plan = Plan()
            for req, share, rest in state.fixed_orders(state.stock):
                plan.targets[req.item] += share + rest
        production = plan.production
        review = {slot.item for slot in state.pending_starts}
        slots = [*state.slots, *state.pending_starts]
        for key in dict.fromkeys(
            [
                *sorted(review),
                *state.uncertain,
                *state.running,
                *plan.targets,
                *production,
                *plan.missing,
                *plan.used,
                *state.delivery,
                *state.delivered,
            ]
        ):
            busy = state.running[key]
            # Both schedule() and fixed_orders() already exclude assigned slots.
            queued = max(production[key], plan.targets[key])
            if state.is_frozen(key):
                status, role = self.tr("已冻结，待核对"), "warning"
            elif key in review or state.uncertain[key]:
                status, role = self.tr("批次待核对"), "warning"
            elif busy:
                status, role = self.tr("制作中"), "accent"
            elif plan.missing[key]:
                status, role = self.tr("缺少 {count}").format(count=plan.missing[key]), "danger"
            elif queued and not fresh:
                status, role = self.tr("开工时检查"), "text_secondary"
            elif queued:
                status, role = self.tr("排队中"), "text_secondary"
            elif state.delivered[key]:
                status, role = "", "success"
            elif key == PARTICLES:
                status, role = self.tr("开工前核对"), "text_secondary"
            else:
                status, role = self.tr("已备齐"), "success"
            if reserved := state.delivery[key]:
                reservation = self.tr("订单预留 {count}").format(count=reserved)
                if key in review or key in state.running or key in state.uncertain or queued or plan.missing[key]:
                    status += " · " + reservation
                else:
                    status, role = reservation, "warning" if not state.deliver_after else "text_secondary"
            if delivered := state.delivered[key]:
                status = " · ".join(filter(None, (status, self.tr("已交付 {count}").format(count=delivered))))
            count = state.particle_total if key == PARTICLES else stock_count(state.stock, key)
            _row(
                self.details,
                key,
                self._item_name(key),
                count if state.updated and count is not None else "—",
                busy or "—",
                queued or "—",
                status,
                role=role,
            )
        self.details.setColumnHidden(1, self.details.rowCount() == 0 and bool(state.equip_requests))
        for req in state.equip_requests:
            status, role = self._equip_status(req)
            if not req.legacy:
                status += " · " + equipment_progress(req, self.tr)
            _row(
                self.details,
                req.item,
                self.equip_names[req.item],
                "—",
                req.in_flight - req.pending_count or "—",
                max(0, req.remaining - req.pending_count) or "—",
                status,
                role=role,
            )
            if req.recipe:
                recipe_label = self.tr(FORGING_OPTION_LABELS.get(req.recipe, req.recipe))
                self.details.item(self.details.rowCount() - 1, 4).setToolTip(f"{status} · {recipe_label}")
        self._update_history(slots)

    def _result_status(self, result: RuleResult, rule=None):
        count = result.quantity
        if result.status == "minimum" and rule is not None:
            text = (
                self.tr("可做 {count}，未满 {minimum}")
                if result.detail == "capacity"
                else self.tr("缺口 {count}，未满 {minimum}")
            )
            return text.format(count=count, minimum=rule.min_order_quantity), "warning"
        if result.status == "ready":
            return self.tr("缺口 {count}").format(count=count), "accent"
        if result.status == "waiting" and result.detail == "in_flight":
            return self.tr("制作中"), "accent"
        if result.status == "pending" and rule is not None and rule.target_stock is None:
            return self.tr("按现料和空位制作"), "text_secondary"
        if result.status == "queued" and not result.detail:
            return self.tr("已排产 {count}").format(count=count), "accent"
        partial = result.status in ("queued", "done") and result.detail
        reason = result.detail if partial else result.status
        label, role = {
            "pending": (self.tr("待查料"), "text_secondary"),
            "stock": (self.tr("已备齐"), "success"),
            "full": (self.tr("工位已满"), "warning"),
            "materials": (self.tr("原材料不足"), "danger"),
            "unavailable": (self.tr("配方或建筑不可用"), "warning"),
            "unknown": (self.tr("无法识别"), "warning"),
            "conflict": (self.tr("生产与家园待办冲突"), "warning"),
            "review": (self.tr("批次待核对"), "warning"),
            "waiting": (self.tr("等待前置"), "text_secondary"),
            "done": (self.tr("已完成"), "success"),
        }.get(reason, (self.tr("待核对"), "warning"))
        if partial and reason == "minimum" and rule is not None:
            label = f"{self.tr('最小下单数量')} {rule.min_order_quantity}"
        if partial and result.status == "done":
            label = f"{self.tr('已完成')} × {count} · {label}"
        elif count and result.status not in ("stock", "minimum", "done"):
            label = self.tr("已排产 {count}").format(count=count) + " · " + label
        return label, role

    def _rule_status(self, rule):
        if not rule.enabled:
            return self.tr("停用"), "text_secondary"
        if self.state.is_frozen(rule.item):
            return self.tr("已冻结，待核对"), "warning"
        if result := self.state.results.get(rule.rule_id):
            if result.status in ("pending", "ready", "unknown", "waiting", "stock", "minimum") and not result.detail:
                # A passive inventory check cannot verify the identity of a previous batch.
                outputs = set(output_ids(rule.item))
                slots = [slot for slot in self.state.slots if not outputs.isdisjoint(output_ids(slot.item))]
                starting = self.state.starting
                if starting and not outputs.isdisjoint(output_ids(starting.item)):
                    return self.tr("批次待核对"), "warning"
                if slots:
                    return self.tr("制作中"), "accent"
            return self._result_status(result, rule)
        return self.tr("启用"), "success"

    def _station_name(self, slot):
        label = self.tr(HomeBuilding(slot.building).display_name)
        return f"{label} #{slot.instance}" if slot.instance else label

    def _update_history(self, slots):
        state = self.state
        sources = {
            "manual": self.tr("手动"),
            "queue": self.tr("超级队列"),
            "board": self.tr("家园订单"),
            "rule": self.tr("自动补货"),
        }
        allocations = {}
        unconfirmed = {slot.id for slot in state.pending_starts}
        for slot in slots:
            for request_id, units in slot.allocations.items():
                allocations.setdefault(request_id, []).append((slot, units))

        # A new check can coexist with an older in-flight batch of the same rule.
        # Keep the latter's actual counts attached to the original request ID.
        positions = {r.rule_id: i for i, r in enumerate(state.rules, 1)}
        bound = {r.rule_id for r in state.pending if r.rule_id}
        requests = sorted(state.pending, key=lambda r: {"board": 0, "rule": 2}.get(r.source, 1))
        rows: list[Request | Rule] = [*requests]
        for rule in state.rules:
            result = state.results.get(rule.rule_id)
            if rule.enabled and (
                rule.rule_id not in bound or (result and (result.detail or result.status not in ("queued", "done")))
            ):
                rows.append(rule)

        def preferred(row):
            if isinstance(row, Request) and row.id in allocations:
                return allocations[row.id][0][0].building
            result = state.results.get(row.id if isinstance(row, Request) else row.rule_id)
            if result and result.building in TERMINAL_RECIPES[row.item].buildings:
                return result.building
            return row.building

        for building, group in group_by_building(rows, item=lambda r: r.item, preferred=preferred):
            start = self.history.rowCount()
            estimated = self.tr("预计") + " · " + self.tr(HomeBuilding(building).display_name)
            for row in group:
                location = estimated
                source = sources[row.source] if isinstance(row, Request) else sources["rule"]
                if row.rule_id in positions:
                    source += f" · {positions[row.rule_id]}"
                if isinstance(row, Rule):
                    row_id = row.rule_id
                    progress = self.tr("目标库存") + " " + str(row.target_stock or "MAX")
                    busy = queued = "—"
                    status, role = self._rule_status(row)
                else:
                    row_id = row.id
                    batches = allocations.get(row_id, [])
                    confirmed = sum(n for slot, n in batches if slot.id not in unconfirmed)
                    scheduled = row.done + row.unreceived + confirmed
                    progress = f"{scheduled} / {row.quantity}"
                    busy = confirmed or "—"
                    queued = max(0, row.remaining - sum(n for _, n in batches)) or "—"
                    if batches:
                        location = "\n".join(f"{self._station_name(slot)} × {n}" for slot, n in batches)
                    if state.is_frozen(row.item):
                        status, role = self.tr("已冻结，待核对"), "warning"
                    elif any(slot is state.starting for slot, _ in batches):
                        status, role = self.tr("批次待核对"), "warning"
                    elif result := state.results.get(row_id):
                        status, role = self._result_status(result)
                    elif scheduled:
                        status, role = self.tr("已排产 {count}").format(count=scheduled), "accent"
                    else:
                        status, role = self.tr("已登记"), "text_secondary"
                _row(
                    self.history,
                    row.item,
                    self._item_name(row.item),
                    source,
                    progress,
                    status,
                    busy,
                    queued,
                    location,
                    role=role,
                    status_column=3,
                    row_id=row_id,
                )
                index = self.history.rowCount() - 1
                cell = self.history.item(index, 6)
                cell.setBackground(theme.color("surface_alt"))
                if "\n" in location:
                    self.history.setRowHeight(
                        index, max(46, 12 + self.history.fontMetrics().lineSpacing() * len(location.splitlines()))
                    )
            if len(group) > 1 and all(
                self.history.item(i, 6).text() == estimated for i in range(start, self.history.rowCount())
            ):
                self.history.setSpan(start, 6, len(group), 1)
        for req in state.equip_requests:
            status, role = self._equip_status(req)
            _row(
                self.history,
                req.item,
                self.equip_names[req.item],
                self.tr("装备锻造"),
                "—" if req.legacy else f"{req.started} / {req.quantity}",
                status,
                req.in_flight - req.pending_count or "—",
                max(0, req.remaining - req.pending_count) or "—",
                self.tr(HomeBuilding.FORGE.display_name),
                role=role,
                status_column=3,
                row_id=req.id,
            )

    def _edit_table_equip(self, table, row):
        cell = table.item(row, 0)
        if cell is not None:
            key = cell.data(KEY)
            if isinstance(key, int) and key in EQUIPMENT_TARGETS_BY_ID:
                self._equip_dialog(key)

    def _equip_dialog(self, key):
        account = self.state.account
        if self._busy or self._game_owned():
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return
        target = EQUIPMENT_TARGETS_BY_ID[key]
        existing = next((r for r in self.state.equip_requests if r.item == key), None)
        if existing and existing.needs_review:
            self.message.setText(self.tr("请在制作详情中手动核对锻造是否已开工。"))
            return
        editing = existing if existing and existing.remaining else None
        legacy = existing is not None and existing.legacy
        minimum = max(MIN_EQUIP_QUANTITY, editing.started) if editing else MIN_EQUIP_QUANTITY
        dialog = Dialog(
            self,
            self.tr("编辑装备请求") if editing else self.tr("登记锻造次数"),
            ok_text=self.tr("确认下单"),
            cancel_text=self.tr("取消"),
            width=540,
        )
        if editing or legacy:
            dialog.add_button("delete", self.tr("删除"), variant="danger")

        heading = QHBoxLayout()
        art = Label()
        art.setPixmap(item_icon(key).pixmap(48, 48))
        heading.addWidget(art)
        meta_col = QVBoxLayout()
        meta_col.setSpacing(2)
        meta_col.addWidget(Label(self.equip_names[key], "strong"))
        subtitle_parts = [self.tr(target.slot_name), self.tr(target.group_name)]
        if existing is not None:
            subtitle_parts.append(equipment_progress(existing, self.tr))
            if not editing and not legacy:
                subtitle_parts.append(self.tr("本次登记将创建新请求。"))
        meta_col.addWidget(Label("  ·  ".join(subtitle_parts), "secondary", word_wrap=True))
        heading.addLayout(meta_col, 1)
        dialog.body.addLayout(heading)

        dialog.body.addWidget(Label(self.tr("锻造次数"), "strong"))
        number = NumberBox(editing.quantity if editing else minimum, minimum, MAX_EQUIP_QUANTITY)
        number.spin_box.setAccessibleName(self.tr("锻造次数"))
        if legacy:
            # The old target measured drops. Require fresh input even when the user wants one attempt.
            number.setRange(0, MAX_EQUIP_QUANTITY)
            number.setValue(0)
            number.spin_box.setKeyboardTracking(True)
            dialog.ok_button.setEnabled(False)
            number.valueChanged.connect(lambda value: dialog.ok_button.setEnabled(value >= minimum))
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
                self.tr(
                    "每次确认开工计一次，不保证获得所选装备，不消耗织造图谱。随队制作、路线和日常等自动入口也会执行已登记的锻造次数。"
                ),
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
        # Keep confirmation reachable when the warning wraps or a recipe has many variants.
        dialog.panel.adjustSize()
        overflow = dialog.panel.height() + 48 - self.window().height()
        if overflow > 0:
            table.setFixedHeight(max(96, table.height() - overflow))

        def focus(box=number):
            box.spin_box.setFocus()
            box.spin_box.selectAll()

        QTimer.singleShot(0, dialog, focus)
        _restore_default_cursors(dialog)
        try:
            accepted = dialog.exec()
            if not accepted and dialog.choice != "delete":
                return
            if accepted and number.value() < minimum:
                return
            if self._busy or self._game_owned():
                self.message.setText(self.tr("请先停止正在运行的任务。"))
                return
            with self._edit_view(account) as state:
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
        if self._store is None:
            return
        if self._rules_view and self._rules_view[0] is self.store and self._rules_view[1] is self.state:
            return
        if self.rules.dragging and self._rules_view is not None:
            if self._rules_view[0] is self.store:
                return
            self.message.setText(self.tr("运行记录已变化，请重新核对。"))
            self.rules.cancel_drag()
            return
        self._rules_view = self.store, self.state
        self.rules.populate(self.state, self._item_name, self._rule_status)

    def _save_rules(self, view, rules, selected=None):
        store, reviewed = view
        try:
            if self._store is not store or self._view_account() != reviewed.account:
                raise ValueError(self.tr("运行记录已变化，请重新核对。"))
            if rules == reviewed.rules:
                return
            with self._edit_view(reviewed.account) as state:
                # Compare the entire ordered list, including settings. Other ledger progress is independent.
                if state.rules != reviewed.rules:
                    raise ValueError(self.tr("运行记录已变化，请重新核对。"))
                state.set_rules(rules)
        except (OSError, ValueError) as error:
            self._tick(force=True)
            self.message.setText(
                self.tr("运行记录已变化，请重新核对。") if isinstance(error, LedgerConflictError) else str(error)
            )
            return
        self._tick(force=True)
        if selected and self._store is store:
            self.rules.select_rule(selected)

    def _move_rule(self, rule_id, destination):
        view = self._rules_view
        if view is None:
            return
        rules = view[1].rules.copy()
        source = next((i for i, rule in enumerate(rules) if rule.rule_id == rule_id), None)
        if source is None or not 0 <= destination < len(rules) or source == destination:
            return
        rules.insert(destination, rules.pop(source))
        self._save_rules(view, rules, rule_id)

    def _rule_dialog(self, rule_id=None):
        view = self._rules_view
        if view is None:
            return
        rules = view[1].rules.copy()
        rule = next((r for r in rules if r.rule_id == rule_id), None)
        if rule_id is not None and rule is None:
            return
        dialog = Dialog(
            self,
            self.tr("编辑请求") if rule else self.tr("新增请求"),
            ok_text=self.tr("保存"),
            cancel_text=self.tr("取消"),
            width=510,
        )
        choices = ComboBox()
        building = ComboBox()
        building.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        target = NumberBox(rule.target_stock if rule and rule.target_stock else 10, 1, MAX_QUANTITY)
        minimum = NumberBox(rule.min_order_quantity if rule else 1, 1, MAX_QUANTITY)
        target.spin_box.setAccessibleName(self.tr("目标库存"))
        minimum.spin_box.setAccessibleName(self.tr("最小下单数量"))
        maximum = QCheckBox("MAX")
        maximum.setChecked(bool(rule and rule.target_stock is None))
        enabled = QCheckBox(self.tr("启用"))
        enabled.setChecked(rule is None or rule.enabled)
        warning = Label(self.tr("最小下单数量不能超过目标库存。"), "strong", word_wrap=True)
        warning.setStyleSheet(f"color: {theme.color('danger').name()};")

        def validate():
            target.setDisabled(maximum.isChecked())
            invalid = not maximum.isChecked() and minimum.value() > target.value()
            warning.setVisible(invalid)
            dialog.ok_button.setEnabled(not invalid and building.currentIndex() >= 0)

        def update_buildings():
            item = rule.item if rule else choices.currentData()
            building.clear()
            if item is not None:
                building.addItem(self.tr("自动"), "")
                for station in TERMINAL_RECIPES[item].buildings:
                    building.addItem(self.tr(station.display_name), station.value)
                if rule and rule.building:
                    building.setCurrentIndex(building.findData(rule.building))
            validate()

        if rule is None:
            search = QLineEdit()
            search.setPlaceholderText(self._search_placeholder("inventory"))
            search.setClearButtonEnabled(True)
            dialog.body.addWidget(search)
            chinese = self.chinese
            recipes = RecipeModel(choices, self.names, self._short_names)
            choices.setModel(recipes)
            view_list = choices.view()
            if isinstance(view_list, QListView):
                view_list.setUniformItemSizes(True)

            def filter_choices(text):
                choices.blockSignals(True)
                try:
                    recipes.filter_items(text, chinese)
                    choices.setCurrentIndex(0 if choices.count() else -1)
                finally:
                    choices.blockSignals(False)
                update_buildings()

            choices.currentIndexChanged.connect(update_buildings)
            search.textChanged.connect(filter_choices)
            filter_choices("")
            choices.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
            dialog.body.addWidget(choices)
        else:
            dialog.body.addWidget(Label(self._item_name(rule.item), "strong"))
            dialog.add_button("delete", self.tr("删除"), variant="danger")
            update_buildings()
        form = QFormLayout()
        target_row = QHBoxLayout()
        target_row.addWidget(target, 1)
        target_row.addWidget(maximum)
        form.addRow(self.tr("建筑"), building)
        form.addRow(self.tr("目标库存"), target_row)
        form.addRow(self.tr("最小下单数量"), minimum)
        form.addRow("", enabled)
        dialog.body.addLayout(form)
        dialog.body.addWidget(warning)
        dialog.body.addWidget(
            Label(
                self.tr("本轮可补数量不足时跳过，达到时按实际可补数量制作"),
                "secondary",
                word_wrap=True,
            )
        )
        for box in (target, minimum):
            box.spin_box.setKeyboardTracking(True)
            box.valueChanged.connect(validate)
        maximum.toggled.connect(validate)
        _restore_default_cursors(dialog)
        try:
            if dialog.exec():
                if not dialog.ok_button.isEnabled():
                    return
                original = rule or Rule(choices.currentData())
                updated = replace(
                    original,
                    target_stock=None if maximum.isChecked() else int(target.value()),
                    min_order_quantity=int(minimum.value()),
                    building=building.currentData(),
                    enabled=enabled.isChecked(),
                )
                if rule:
                    rules[rules.index(rule)] = updated
                else:
                    rules.append(updated)
                self._save_rules(view, rules, updated.rule_id)
            elif rule and dialog.choice == "delete":
                rules.remove(rule)
                self._save_rules(view, rules)
        finally:
            dialog.deleteLater()

    def _choose(self, item):
        key = item.data(KEY)
        if key not in TERMINAL_RECIPES:
            self.message.setText(self._item_name(key) + "  ·  " + self.tr("此物品没有家园制作配方。"))
            return
        self._choose_quantity(key, 1, False)

    def _choose_quantity(self, key, quantity, allow_kiln):
        account = self.state.account
        while True:
            dialog = Dialog(self, self.tr("选择数量"), ok_text=self.tr("下一页"), cancel_text=self.tr("取消"))
            heading = QHBoxLayout()
            art = Label()
            art.setPixmap(item_icon(key).pixmap(48, 48))
            heading.addWidget(art)
            heading.addWidget(Label(self._item_name(key), "strong"), 1)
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
            if not accepted:
                break
            if self.state.account != account:
                self.message.setText(self.tr("运行记录已变化，请重新核对。"))
                break
            if not self._plan_dialog(key, quantity, allow_kiln):
                break

    def _plan_dialog(self, key, quantity, kiln=False):
        state = self.state
        if self._busy or self._game_owned():
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return False
        if self._needs_full_scan(state) or state.starting or state.is_frozen(key):
            self.message.setText(self._review_hint(state))
            return False
        title = self.tr("生产计划")
        description = f"{self._item_name(key)}  ×  {quantity:,}"
        dialog = Dialog(self, title, description, ok_text=self.tr("确认下单"), cancel_text=self.tr("取消"), width=650)
        dialog.add_button("back", self.tr("上一步"))
        if state.updated and not state.stale:
            plan = state.preview(key, quantity, kiln=kiln)
            production = plan.production
            table = _table(self.tr("物品"), self.tr("使用库存"), self.tr("需制作"), self.tr("缺少"))
            for k in dict.fromkeys([*plan.missing, key, *production, *plan.used]):
                used = plan.used[k]
                if k == PARTICLES:
                    # The planner tracks total particle demand, even before the kiln can verify the stacks.
                    used = used - plan.missing[k] if state.particle_total is not None else None
                _row(
                    table,
                    k,
                    self._item_name(k),
                    used or "—",
                    production[k] or "—",
                    plan.missing[k] or "—",
                    role="warning" if plan.missing[k] else "text_tertiary",
                )
            table.setFixedHeight(min(max(146, self.window().height() - 310), table.rowCount() * 46 + 54))
            dialog.body.addWidget(table)
            if plan.used[PARTICLES]:
                dialog.body.addWidget(Label(self.tr("元素微粒将在开工前核对。"), "secondary"))
            hint = self.tr("用量根据上次盘点估算。即使缺料也可登记，开工时再检查。")
        else:
            hint = self.tr("可以直接登记制作请求，开工时检查原料。")
        dialog.body.addWidget(Label(hint, "secondary", word_wrap=True))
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
        _restore_default_cursors(dialog)
        accepted = dialog.exec()
        dialog.deleteLater()
        if accepted:
            self._submit(key, quantity, state, kiln)
        return dialog.choice == "back"

    def _submit(self, key, quantity, reviewed: TerminalState, kiln=False):
        if self._busy or self._game_owned():
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return
        try:
            with self._edit_view(reviewed.account) as state:
                if state != reviewed or self._needs_full_scan(state) or state.starting or state.is_frozen(key):
                    self.message.setText(self.tr("库存或请求已变化，请重新确认计划。"))
                    return
                state.request(key, quantity, kiln=kiln)
        except (OSError, ValueError) as error:
            self.message.setText(str(error))
            return
        self.tabs.set_current("details")
        self.message.setText(self.tr("已登记"))
        self._tick(force=True)

    def _occupied(self):
        return self._busy or (
            self.executor
            and (
                self.executor.current_job
                or self.executor.current_task
                or self.executor.exclusive_owner
                or any(self._active(t) for t in self.executor.onetime_tasks)
            )
        )

    def _idle(self):
        if self._occupied():
            self.message.setText(self.tr("请先停止正在运行的任务。"))
            return False
        return True

    def _review_description(self, batch) -> tuple[str, str]:
        if isinstance(batch, EquipRequest):
            product = self.equip_names[batch.item]
            if batch.pending_count:
                product += f" × {batch.pending_count}"
            location = self.tr("装备锻造")
            if batch.recipe:
                location += " · " + self.tr(FORGING_OPTION_LABELS.get(batch.recipe, batch.recipe))
            return product, location
        label = self.tr("工位 {index}").format(index=batch.index + 1)
        return f"{self._item_name(batch.item)} × {batch.quantity:,}", f"{self._station_name(batch)} · {label}"

    def _manual_review(self):
        reviewed = self.state
        batches = [*reviewed.pending_starts, *(r for r in reviewed.equip_requests if r.needs_review)]
        if not batches or not self._idle():
            return
        descriptions = [self._review_description(batch) for batch in batches]
        description = " · ".join(descriptions[0]) if len(batches) == 1 else self.tr("选择要核对的批次")
        dialog = Dialog(
            self,
            self.tr("手动核对"),
            description,
            ok_text=self.tr("确认"),
            cancel_text=self.tr("取消"),
            width=540,
        )
        picker = None
        if len(batches) > 1:
            picker = ComboBox()
            for product, _ in descriptions:
                picker.addItem(product)
            dialog.body.addWidget(picker)
            location = Label(descriptions[0][1], "secondary", word_wrap=True)
            dialog.body.addWidget(location)
        instructions = self.tr("请确认本批是否已开工。无法确认整批结果时，请取消。")
        dialog.body.addWidget(Label(instructions, "secondary", word_wrap=True))
        result = ComboBox()
        result.addItem(self.tr("选择核对结果"), None)
        result.addItem(self.tr("确认已开工"), "started")
        result.addItem(self.tr("确认未开工"), "discard")
        dialog.body.addWidget(result)
        warning = Label(self.tr("确认未开工后，下次制作可能重新排产。"), "secondary", word_wrap=True)
        warning.hide()
        dialog.body.addWidget(warning)
        dialog.ok_button.setEnabled(False)

        def selection_changed():
            dialog.ok_button.setEnabled(result.currentData() is not None)
            warning.setVisible(result.currentData() == "discard")
            dialog.panel.adjustSize()

        result.currentIndexChanged.connect(selection_changed)
        if picker is not None:

            def batch_changed(index):
                location.setText(descriptions[index][1] if index >= 0 else "")
                result.setCurrentIndex(0)
                dialog.panel.adjustSize()

            picker.currentIndexChanged.connect(batch_changed)
        _restore_default_cursors(dialog)
        try:
            if not dialog.exec() or result.currentData() is None or not self._idle():
                return
            index = picker.currentIndex() if picker is not None else 0
            if not 0 <= index < len(batches):
                return
            batch = batches[index]
            with self._edit_view(reviewed.account) as state:
                if state != reviewed:
                    self.message.setText(self.tr("运行记录已变化，请重新核对。"))
                    return
                choice = result.currentData()
                if isinstance(batch, EquipRequest):
                    state.resolve_equipment_start(batch.item, started=choice == "started")
                elif state.starting and state.starting.id == batch.id:
                    if choice == "started":
                        state.start_slot(state.starting, manual=True)
                    else:
                        state.discard_start(state.starting.id)
                else:
                    state.resolve_frozen(batch.id, started=choice == "started")
            self.message.setText(self.tr("已核对"))
            self._tick(force=True)
        except (ValueError, OSError) as error:
            self.message.setText(str(error))
        finally:
            dialog.deleteLater()

    def _cancel(self):
        reviewed = self.state
        if not self._idle():
            return
        dialog = Dialog(
            self,
            self.tr("取消待办"),
            self.tr("取消未完成的请求？已开工的批次会继续生产，相关工位记录将保留。"),
            ok_text=self.tr("确认"),
            cancel_text=self.tr("取消"),
            danger=True,
        )
        _restore_default_cursors(dialog)
        try:
            if dialog.exec() and self._idle():
                with self._edit_view(reviewed.account) as state:
                    if state != reviewed:
                        self.message.setText(self.tr("运行记录已变化，请重新核对。"))
                        return
                    state.cancel_pending()
                self._tick(force=True)
        except (ValueError, OSError) as error:
            self.message.setText(str(error))
        finally:
            dialog.deleteLater()

    def _launch(self, refresh, *, single_round=False):
        if self.executor is None:
            self.message.setText(self.tr("请先连接游戏窗口。"))
            return
        if self._busy or not self.pages.isEnabled():
            return
        if self.state.account != session_account(self.executor):
            self.message.setText(self.tr("查看其他账号不会切换游戏账号。请切回执行账号后再运行任务。"))
            return
        task = self.get_task(HomeInventoryTask if refresh else HomeProductionTask)
        try:
            store = self.store
            state = store.read()
            if state.account != self.state.account or state.account != self._view_account():
                self.message.setText(self.tr("运行记录已变化，请重新核对。"))
                return
            if refresh:
                if state.starting or state.interrupted_forge:
                    self.message.setText(self.tr("请先核对开工结果，再更新库存。"))
                    return
                if (
                    self.executor.current_job
                    or self.executor.exclusive_owner
                    or self._game_owned()
                    or self._active(task)
                ):
                    self.message.setText(self.tr("请先停止正在运行的任务。"))
                    return
            elif not self._can_produce(state):
                self._tick(force=True)
                self.message.setText(self._review_hint(state))
                return
            elif not self._idle() or self._game_owned():
                return
            if self.store is not store or state.account != session_account(self.executor):
                self.message.setText(self.tr("请核对账号与家园终端的归属。"))
                return
            if not refresh:
                task.single_round_requested = single_round
            task.requested_store = store
            self._track_update(task)
            self.single_round_button.setEnabled(False)
            self.continue_button.setEnabled(False)
            # Native standby has no capture backend until the framework starts the task.
            start_task(task, self)
            if not self._active(task):
                # The task page can reject a start without throwing (e.g. a cancelled alert).
                self._tick(force=True)
                return
            self._page(self.tabs.current_key())
            self.timer.start()
        except Exception as error:
            if isinstance(task, (HomeInventoryTask, HomeProductionTask)) and not self._active(task):
                task.requested_store = None
                if isinstance(task, HomeProductionTask):
                    task.single_round_requested = False
            self._single_round = False
            self._updating = None
            self._update_store = None
            self._tick(force=True)
            self.message.setText(str(error))

    def _stop(self):
        if self._updating:
            task = self._updating
            stop_task(task)
            if not self._active(task):
                task.requested_store = None
                if isinstance(task, HomeProductionTask):
                    task.single_round_requested = False
