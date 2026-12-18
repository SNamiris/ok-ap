"""Queue plan editor and immutable runtime view. All game actions stay on TaskExecutor."""

import json
import time
from copy import deepcopy
from dataclasses import replace
from datetime import datetime

from ok import Icon
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.inputs import ComboBox, NumberBox, require_focus_for_wheel
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.table import Table
from ok.ui.qt.kit.tabs import TabStrip
from ok.ui.qt.tasks.tasks_page import start_pending, start_task, stop_task
from ok.ui.qt.widget.CustomTab import CustomTab
from ok.util.config import Config
from ok.util.file import get_relative_path
from PySide6.QtCore import QDate, QEvent, QSignalBlocker, Qt, QTime, QTimer
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QCompleter,
    QDateEdit,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLineEdit,
    QPlainTextEdit,
    QScrollArea,
    QStackedWidget,
    QTableWidgetItem,
    QTimeEdit,
    QWidget,
)

from src.account.store import account_key, account_label, get_account_list_text, parse_account_list_text
from src.core import queue_plans
from src.core.user_data import PRODUCTION_PLANS_FILE, QUEUE_PLANS_FILE
from src.data.home_orders import BACKPACK_ITEMS, ITEM_RECIPES
from src.data.home_products import BUILDINGS, CONTINUOUS, HOME_PRODUCTS
from src.gui.home_item_grid import priority_names
from src.gui.queue_group_editor import GroupEditor
from src.gui.queue_plan_dialogs import choose_plan_name, confirm_overwrite
from src.home.hatch_config import (
    COLLECT,
    FILTERED,
    HATCH_TASK,
    MODE,
    ORDERED,
    REFILL,
    SPECIAL,
    STRATEGY,
    hatch_step,
    is_hatch,
)
from src.home.terminal import terminal_store
from src.patrol.store import patrol_store
from src.route.registry import route_labels
from src.route.store import DIFFICULTIES, MAP_DIFFICULTY_KEYS, RouteStore, difficulty_options, route_store
from src.super_queue.control import cancel_start, prepare_start, set_paused
from src.super_queue.model import PRODUCTION, Member, Plan, Schedule, new_id, prepare_wakes
from src.super_queue.scheduler import History
from src.super_queue.shiny import shiny_guard
from src.super_queue.store import (
    TimingStore,
    legacy_presets,
    load_plan,
    plan_names,
    plan_revision,
    save_plan,
    select_plan,
    selected_plan,
)
from src.super_queue.wake import scheduled_slots, wake_account
from src.tasks.account_session import resolve_ledger_accounts
from src.tasks.onetime.super_queue_task import SuperQueueTask
from src.tasks.queue_members import registered, task_options

_COMPOSITE_TASKS = {"DailyTask", "HomeDailyTask", "ClaimDailyTask", "CommissionDailyTask"}


def _number(value, minimum=0, maximum=2147483647):
    return NumberBox(value, minimum, maximum)


def _check(text, value):
    check = QCheckBox(text)
    check.setChecked(value)
    return check


def _choices(entries, key=None):
    box = ComboBox()
    for value, label in entries.items():
        box.addItem(label, value)
    if key in entries:
        box.setCurrentIndex(box.findData(key))
    return box


def _stamp(stamp):
    return datetime.fromtimestamp(stamp).strftime("%m-%d %H:%M:%S") if stamp else "—"


def _folders(store):
    choices = {}
    for key in store.folders():
        try:
            # Listing or previewing a draft must not install a missing meta.py.
            plan = store.load(key, initialize_meta=False)
            if plan.runnable and (not isinstance(store, RouteStore) or plan.type_id in route_labels(plan)):
                choices[key] = plan.name
        except (OSError, ValueError, KeyError, SyntaxError):
            continue
    return choices


def _unused_difficulties(steps):
    """A later declaration replaces the current one for the same map."""
    if not any(m.kind == "difficulty" and m.enabled for m in steps):
        return set()
    areas = {}
    reachable = set()
    unused = set()
    for step in reversed(steps):
        if not step.enabled:
            continue
        if step.kind == "route":
            if step.target not in areas:
                try:
                    areas[step.target] = route_store.load(step.target, initialize_meta=False).areas
                except (OSError, ValueError, KeyError, SyntaxError):
                    areas[step.target] = ()
            reachable.update(areas[step.target])
        elif step.kind == "difficulty":
            area = int(step.target)
            if area not in reachable:
                unused.add(step.id)
            reachable.discard(area)
    return unused


class _MemberPages(QScrollArea):
    """Keep the action buttons visible when the form outgrows the window."""

    def __init__(self):
        super().__init__()
        self.stack = QStackedWidget()
        self.setWidgetResizable(True)
        self.setWidget(self.stack)
        self.stack.setAutoFillBackground(False)

    def sizeHint(self):
        return self.stack.sizeHint()


class MemberDialog(Dialog):
    def __init__(self, page, member=None, *, timed=False, group_dialog=None):
        self.page = page
        self._source_member = member
        if member is not None:
            member = hatch_step(member)
        self.member = member
        self.is_step = group_dialog is not None
        super().__init__(
            group_dialog or page,
            page.tr("编辑成员") if member else page.tr("添加成员"),
            ok_text=page.tr("确认"),
            cancel_text=page.tr("取消"),
            width=590,
        )
        m = member or Member("route", "-")
        self.tabs = TabStrip("underline")
        self.pages = _MemberPages()
        self.body.addWidget(self.tabs)
        self.body.addWidget(self.pages, 1)
        form = self.form = self._form("member", self.tr("成员"))
        self.kind = _choices({k: v for k, v in page.kinds.items() if not self.is_step or k != "group"}, m.kind)
        self.target = ComboBox()
        self.target.setSizeAdjustPolicy(ComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.label = QLineEdit(m.label)
        self.enabled = _check(self.tr("启用"), m.enabled)
        self.quantity = _number(m.options.get("quantity", 1) if m.kind == "order" else 1, 1, 99999)
        self.kiln = _check(self.tr("使用元素石炉转换"), m.kind == "order" and m.options.get("kiln", False))
        self.group = None
        self.level = ComboBox()
        self.locate = _check(self.tr("超视距定位"), m.kind == "patrol" and m.options.get("超视距定位", False))
        hatch = m.options["settings"] if is_hatch(m) else {}
        inherit = self.tr("跟随任务设置")
        self.hatch_mode = _choices(
            {"": inherit, COLLECT: self.tr("仅领取"), REFILL: self.tr("领取并补蛋")}, hatch.get(MODE, "")
        )
        self.hatch_strategy = _choices(
            {"": inherit, FILTERED: self.tr("按条件筛选"), ORDERED: self.tr("按列表顺序")}, hatch.get(STRATEGY, "")
        )
        self.hatch_special = _choices(
            {"": inherit, "on": self.tr("开启"), "off": self.tr("关闭")},
            ("on" if hatch[SPECIAL] else "off") if SPECIAL in hatch else "",
        )
        self.options = QPlainTextEdit()
        self.options.setMaximumHeight(115)
        self.hint = Label("", "secondary", word_wrap=True)
        self.hint.setTextFormat(Qt.TextFormat.PlainText)
        form.addRow(self.tr("类型"), self.kind)
        form.addRow(self.tr("目标"), self.target)
        form.addRow(self.tr("地图难度"), self.level)
        form.addRow("", self.locate)
        form.addRow(self.tr("孵化模式"), self.hatch_mode)
        form.addRow(self.tr("选蛋策略"), self.hatch_strategy)
        form.addRow(self.tr("允许特殊标志蛋"), self.hatch_special)
        form.addRow(self.tr("备注"), self.label)
        form.addRow(self.tr("下单数量"), self.quantity)
        form.addRow("", self.kiln)
        form.addRow(self.tr("参数覆盖（JSON）"), self.options)
        form.addRow("", self.enabled)
        form.addRow(self.hint)
        self.options.setPlainText(
            json.dumps(m.options, ensure_ascii=False, indent=2) if m.kind == "task" and m.options else ""
        )
        form = self.strategy = self._form("strategy", self.tr("执行策略"))
        self.cooldown = _number(m.cooldown)
        self.origin = _choices({0: self.tr("从结束起算"), 1: self.tr("从开始起算")}, int(m.from_start))
        self.retries = _number(m.retries, 0, 20)
        self.min_cycle = _number(m.min_cycle_ms)
        self.retry_interval = _number(m.retry_interval or 0)
        self.auto_retry = _check(self.tr("自动退避"), m.retry_interval is None)
        self.retry_interval.setDisabled(self.auto_retry.isChecked())
        self.auto_retry.toggled.connect(self.retry_interval.setDisabled)
        retry_row = QHBoxLayout()
        retry_row.addWidget(self.retry_interval)
        retry_row.addWidget(self.auto_retry)
        self.retry_row = retry_row
        failure = {"skip": self.tr("跳过当前"), "tail": self.tr("移到队尾"), "stop": self.tr("停止全部")}
        if self.is_step:
            failure["end_group"] = self.tr("结束任务组")
        self.failure = _choices(failure, m.on_failure)
        self.timeout = _number(m.stall_timeout)
        self.pause_error = _check(self.tr("重试耗尽后暂停队列"), m.pause_on_failure)
        form.addRow(self.tr("最短循环时间 (ms)"), self.min_cycle)
        form.addRow(self.tr("冷却（秒）"), self.cooldown)
        form.addRow(self.tr("冷却起点"), self.origin)
        form.addRow(self.tr("重试次数"), self.retries)
        form.addRow(self.tr("重试间隔（秒）"), retry_row)
        form.addRow(self.tr("失败处理"), self.failure)
        form.addRow(self.tr("无进展超时（秒，0 关闭）"), self.timeout)
        form.addRow("", self.pause_error)
        if self.is_step:
            for field in (self.cooldown, self.origin, self.pause_error):
                form.setRowVisible(field, False)
        form = self._form("schedule", self.tr("触发方式"))
        if self.is_step:
            self.tabs.item("schedule").hide()
        s = m.schedule or Schedule()
        self.mode = _choices(page.modes, s.mode if timed or m.schedule else "loop")
        self.date = QDateEdit(QDate.fromString(s.day, "yyyy-MM-dd") if s.day else QDate.currentDate())
        self.date.setCalendarPopup(True)
        self.date.setDisplayFormat("yyyy-MM-dd")
        self.date.setStyleSheet("QDateEdit::drop-down { border: 0; width: 26px; }")
        calendar = self.date.calendarWidget()
        calendar.setMinimumSize(320, 248)
        # The kit's table cell padding otherwise clips two-digit dates in Qt's calendar.
        calendar.setStyleSheet("QTableView { border: 0; border-radius: 0; } QTableView::item { padding: 0; }")
        self.clock = QTimeEdit(QTime.fromString(s.clock, "HH:mm"))
        self.clock.setDisplayFormat("HH:mm")
        for field in (self.date, self.clock):
            field.setAlignment(Qt.AlignmentFlag.AlignCenter)
            require_focus_for_wheel(field)
        self.weekday = _number(s.weekday + 1, 1, 7)
        self.interval = _number(s.interval, 1)
        self.grace = _number(s.grace)
        self.wake = _check(self.tr("允许定时拉起 ok-ap"), s.wake)
        self.wake_help = Label(
            self.tr("保存后从下次触发开始生效。需运行 Telegram 守护程序，空闲时只执行到期成员。副本默认关闭。"),
            "secondary",
            word_wrap=True,
        )
        self.wake.setEnabled(m.enabled)
        self.enabled.toggled.connect(self.wake.setEnabled)
        form.addRow(self.tr("触发方式"), self.mode)
        form.addRow(self.tr("开始日期"), self.date)
        form.addRow(self.tr("时刻"), self.clock)
        form.addRow(self.tr("星期（周一为 1）"), self.weekday)
        form.addRow(self.tr("间隔（秒）"), self.interval)
        form.addRow(self.tr("允许迟到（秒）"), self.grace)
        form.addRow(self.wake)
        form.addRow(self.wake_help)

        def adjust():
            mode = self.mode.currentData()
            form.setRowVisible(self.date, mode in ("once", "interval"))
            form.setRowVisible(self.weekday, mode == "weekly")
            form.setRowVisible(self.interval, mode == "interval")
            form.setRowVisible(self.grace, mode != "loop")
            form.setRowVisible(self.clock, mode != "loop")
            form.setRowVisible(self.wake, not self.is_step and mode != "loop")
            form.setRowVisible(self.wake_help, not self.is_step and mode != "loop")

        self.tabs.current_changed.connect(self._show_page)
        self.mode.currentIndexChanged.connect(adjust)
        adjust()
        self.error = Label("", "secondary", word_wrap=True)
        self.error.setProperty("tone", "danger")
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.hide()
        self.body.addWidget(self.error)
        self.kind.currentIndexChanged.connect(self._targets)
        self.target.currentIndexChanged.connect(self._hint)
        self.hatch_mode.currentIndexChanged.connect(self._hatch_fields)
        self.hatch_strategy.currentIndexChanged.connect(self._hatch_fields)
        self.options.textChanged.connect(self._clear_error)
        self._targets()
        self.pages.stack.installEventFilter(self)

    def _form(self, key, title):
        self.tabs.add_tab(key, title)
        page = QWidget()
        self.pages.stack.addWidget(page)
        form = QFormLayout(page)
        form.setContentsMargins(0, 4, 0, 4)
        form.setHorizontalSpacing(18)
        form.setVerticalSpacing(10)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.AllNonFixedFieldsGrow)
        return form

    def _show_page(self, key):
        self.pages.stack.setCurrentIndex(self.tabs.keys().index(key))
        self.pages.verticalScrollBar().setValue(0)

    def _fit(self):
        # The scroll area separates the form's layout requests from the dialog panel.
        self.pages.updateGeometry()
        self.body.activate()
        self.panel.setMaximumHeight(max(0, self.window().height() - 48))
        super()._fit()

    def eventFilter(self, watched, event):
        if event.type() == QEvent.Type.LayoutRequest and self.isVisible() and watched is self.pages.stack:
            self._fit()
        return super().eventFilter(watched, event)

    def tr(self, sourceText, /, disambiguation=None, n=-1):
        return self.page.tr(sourceText)

    def child_dialog(self, member):
        return MemberDialog(self.page, member, group_dialog=self)

    def _targets(self):
        kind = self.kind.currentData()
        group = kind == "group"
        if group and self.group is None:
            self.group = GroupEditor(self)
            self.form.addRow(self.group)
        selected = self.member if self.member and self.member.kind == kind else None
        try:
            if group:
                assert self.group is not None
                choices = self.group.choices(selected)
            else:
                choices = self.page.choices(kind)
                if self.is_step and kind == "task":
                    choices = {k: v for k, v in choices.items() if k.rsplit(".", 1)[-1] not in _COMPOSITE_TASKS}
                if selected and kind == "replenish" and "queue" in selected.options:
                    choices.setdefault(selected.target, selected.target)
        except (OSError, TypeError, ValueError) as exc:
            choices = {}
            self.page.message.setText(str(exc))
        with QSignalBlocker(self.target):
            self.target.clear()
            for key, label in choices.items():
                self.target.addItem(label, key)
            if selected:
                self.target.setCurrentIndex(self.target.findData("current" if group else selected.target))
        self.target.setEnabled(bool(choices))
        if self.group is not None:
            self.form.setRowVisible(self.group, group)
        self.form.setRowVisible(self.level, kind == "difficulty")
        self.form.setRowVisible(self.locate, kind == "patrol")
        self.form.setRowVisible(self.quantity, kind == "order")
        self.form.setRowVisible(self.kiln, kind == "order")
        self.form.setRowVisible(self.options, kind == "task")
        self.strategy.setRowVisible(self.min_cycle, group)
        for field in (self.retries, self.retry_row, self.failure, self.timeout):
            self.strategy.setRowVisible(field, not group)
        if self.is_step and kind == "difficulty" and not selected:
            self.failure.setCurrentIndex(self.failure.findData("end_group"))
        self._hint()

    def _hatch_fields(self):
        active = self.kind.currentData() == "daily_step" and self.target.currentData() == "hatch"
        refill = active and self.hatch_mode.currentData() == REFILL
        self.form.setRowVisible(self.hatch_mode, active)
        self.form.setRowVisible(self.hatch_strategy, refill)
        self.form.setRowVisible(self.hatch_special, refill and self.hatch_strategy.currentData() == ORDERED)

    def _hint(self):
        key = self.target.currentData()
        kind = self.kind.currentData()
        self._hatch_fields()
        self.ok_button.setEnabled(bool(key))
        self.target.setToolTip(key if key and kind in ("route", "patrol") else "")
        self._clear_error()
        self.hint.setToolTip("")
        self.form.setRowVisible(self.hint, not key or kind in ("task", "difficulty"))
        if not key:
            self.hint.setText(self.tr("没有可用目标，请检查配置。"))
        elif kind == "group":
            assert self.group is not None
            self.group.load(key)
        elif kind == "difficulty":
            self.level.clear()
            for text in difficulty_options(int(key))[1:]:
                self.level.addItem(self.tr(text), DIFFICULTIES.index(text))
            if self.member and self.member.kind == kind and self.member.target == key:
                self.level.setCurrentIndex(self.level.findData(self.member.options["level"]))
            self.hint.setText(
                self.tr("到达该地图时检查，作用到组内下一条同图设置或组尾。")
                if self.is_step
                else self.tr("仅检查当前地图。要绑定后续路线，请将它们放在同一任务组。")
            )
        elif kind == "task":
            task = registered(self.page.executor)[key]
            self.options.setPlaceholderText(json.dumps(task.default_config, ensure_ascii=False, default=str))
            self.hint.setText(self.tr("只写需要覆盖的参数。"))
            self.hint.setToolTip(self.options.placeholderText())

    def _clear_error(self):
        if self.error.isVisible():
            self.error.hide()
            self._fit()

    def validate(self):
        target = self.target.currentData()
        if not target:
            return False
        try:
            mode = self.mode.currentData()
            kind = self.kind.currentData()
            previous = self.member
            if previous and (previous.kind != kind or previous.target != target):
                previous = None
            options = previous.options.copy() if previous else {}
            children = ()
            if kind == "order":
                options = {"quantity": self.quantity.value(), "kiln": self.kiln.isChecked()}
            elif kind == "group":
                assert self.group is not None
                target = self.group.name.text().strip()
                if not target or not any(step.enabled for step in self.group.steps):
                    raise ValueError(self.tr("请填写任务组名称并启用至少一个步骤。"))
                options = self.group.options
                children = self.group.compiled_steps()
            elif kind == "difficulty":
                options = {"level": self.level.currentData()}
            elif kind == "patrol":
                options["超视距定位"] = self.locate.isChecked()
            elif kind == "daily_step" and target == "hatch":
                settings = {}
                if selected_mode := self.hatch_mode.currentData():
                    settings[MODE] = selected_mode
                    if selected_mode == REFILL and (strategy := self.hatch_strategy.currentData()):
                        settings[STRATEGY] = strategy
                        if strategy == ORDERED and (special := self.hatch_special.currentData()):
                            settings[SPECIAL] = special == "on"
                options["settings"] = settings
                # Editing a label or schedule alone must not change a legacy timing key.
                if previous and self._source_member and is_hatch(self._source_member) and options == previous.options:
                    kind, target, options = (
                        self._source_member.kind,
                        self._source_member.target,
                        self._source_member.options,
                    )
            elif kind == "replenish" and not previous:
                from src.tasks.home_production.models import production_entries

                data = queue_plans.read_plans(PRODUCTION_PLANS_FILE)[target]
                rows = data.get("queue") if isinstance(data, dict) else None
                production_entries(rows)
                options = {"queue": rows}
            elif kind == "task":
                options = json.loads(self.options.toPlainText().strip() or "{}")
                if not isinstance(options, dict):
                    raise ValueError(self.tr("参数覆盖（JSON）"))
                task_options(registered(self.page.executor)[target], options, self.page.plan.account)
            schedule = (
                None
                if self.is_step or mode == "loop"
                else Schedule(
                    mode,
                    self.clock.time().toString("HH:mm"),
                    self.date.date().toString("yyyy-MM-dd"),
                    self.weekday.value() - 1,
                    self.interval.value(),
                    self.grace.value(),
                    wake=self.wake.isChecked(),
                    wake_since=self.member.schedule.wake_since
                    if self.wake.isChecked() and self.member and self.member.schedule
                    else 0,
                )
            )
            self.member = Member(
                kind,
                target,
                id=self.member.id if self.member else new_id(),
                enabled=self.enabled.isChecked(),
                label=self.label.text().strip(),
                schedule=schedule,
                options=options,
                children=children,
                min_cycle_ms=self.min_cycle.value() if kind == "group" else 0,
                depends_on=self.member.depends_on if self.member else (),
                legacy_home_order=previous.legacy_home_order if previous else False,
                cooldown=self.cooldown.value(),
                from_start=bool(self.origin.currentData()),
                retries=self.retries.value(),
                retry_interval=None if self.auto_retry.isChecked() else self.retry_interval.value(),
                on_failure=self.failure.currentData(),
                stall_timeout=self.timeout.value(),
                pause_on_failure=self.pause_error.isChecked(),
            )
        except (OSError, KeyError, TypeError, ValueError, RuntimeError) as exc:
            self.error.setText(str(exc))
            self.error.show()
            self.tabs.set_current("member")
            self._fit()
            if self.options.isVisible():
                self.options.setFocus()
                self.pages.ensureWidgetVisible(self.options)
            return False
        return True


class SuperQueueTab(CustomTab):
    name = "超级队列"
    icon = Icon.SYNC
    add_after_default_tabs = False

    def __init__(self, plans=QUEUE_PLANS_FILE):
        super().__init__()
        self.plan = Plan()
        self.plans = plans
        self._saved_name = ""
        self._saved_plan: Plan | None = None
        self._restore_on_show = True
        self.host = None
        self.preview = None
        self._launching = None
        self._started_plan = None
        self._names = {}
        self.kinds = {
            "route": self.tr("路线"),
            "patrol": self.tr("巡游"),
            "order": self.tr("终端下单"),
            "task": self.tr("一次性任务"),
            "group": self.tr("预设任务组"),
            "difficulty": self.tr("设置地图难度"),
            "replenish": self.tr("单轮补产"),
            "daily_step": self.tr("日常步骤"),
        }
        self.shiny_policies = {
            "stop": self.tr("全局停机"),
            "risky": self.tr("冻结刷闪任务"),
            "map": self.tr("冻结对应地图"),
        }
        self.modes = {
            "loop": self.tr("循环"),
            "once": self.tr("一次"),
            "daily": self.tr("每日"),
            "weekly": self.tr("每周"),
            "interval": self.tr("固定间隔"),
        }
        self.states = {
            "running": self.tr("运行中"),
            "paused": self.tr("已暂停"),
            "stopped": self.tr("已停止"),
            "start": self.tr("运行中"),
            "wake": self.tr("正在复核"),
            "resume": self.tr("继续"),
            "waiting": self.tr("等待唤醒"),
            "yielded": self.tr("已让位"),
            "retry": self.tr("等待重试"),
            "ready": self.tr("排队中"),
            "frozen": self.tr("闪光保护"),
            "step": self.tr("步骤完成"),
            "tail": self.tr("移到队尾"),
            "cooldown": self.tr("冷却中"),
            "failed": self.tr("失败"),
            "skipped": self.tr("已跳过"),
            "overlap": self.tr("已合并"),
            "late": self.tr("已过期"),
            "pending": self.tr("已有待办"),
            "done": self.tr("已完成"),
            "materials": self.tr("原料不足，已保留请求。"),
        }
        self.vBoxLayout.setSpacing(10)
        row = QHBoxLayout()
        self.title = Label(self.tr("新方案"), "strong")
        row.addWidget(self.title, 1)
        self.addLayout(row)
        self._button(row, self.tr("新建"), lambda: self.set_plan(Plan()))
        self._button(row, self.tr("读取方案"), self._open)
        self._button(row, self.tr("保存方案"), self._save)
        self._button(row, self.tr("导入旧方案"), self._import)
        self._button(row, self.tr("队列设置"), self._settings)
        bar = QHBoxLayout()
        self.addLayout(bar)
        self.start = self._button(bar, self.tr("启动"), self._start, "primary")
        self.trial = self._button(bar, self.tr("试跑一轮"), lambda: self._start(trial=True))
        bar.addStretch()
        self.clear_protection = self._button(bar, self.tr("解除闪光保护"), self._clear_protection)
        self.pause = self._button(bar, self.tr("暂停"), self._pause)
        self.skip = self._button(bar, self.tr("跳过当前"), self._skip)
        self.stop = self._button(bar, self.tr("停止"), self._stop, "danger")
        self.status = Label("", "secondary", word_wrap=True)
        self.add_widget(self.status)
        self.tabs = TabStrip("underline")
        for key, label in (
            ("loop", self.tr("循环队列")),
            ("timed", self.tr("定时队列")),
            ("active", self.tr("运行状态")),
            ("events", self.tr("最近记录")),
        ):
            self.tabs.add_tab(key, label)
        self.add_widget(self.tabs)
        self.table = Table(0, 6)
        self.table.setMinimumHeight(210)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        # Render row numbers as ordinary cells so the themed header spans the whole table.
        self.table.setCornerButtonEnabled(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(40)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.add_widget(self.table, 1)
        row = QHBoxLayout()
        self.addLayout(row)
        self.add = self._button(row, self.tr("添加成员"), lambda: self._edit(True), "primary")
        self.change = self._button(row, self.tr("编辑"), self._edit)
        self.copy = self._button(row, self.tr("复制"), lambda: self._move("copy"))
        self.up = self._button(row, self.tr("上移"), lambda: self._move(-1))
        self.down = self._button(row, self.tr("下移"), lambda: self._move(1))
        self.remove = self._button(row, self.tr("删除"), lambda: self._move("delete"))
        self.save_group = self._button(row, self.tr("保存为预设"), self._save_group)
        row.addStretch()
        self.details = Label("", "secondary", word_wrap=True)
        self.message = Label("", "secondary", word_wrap=True)
        for widget in (self.status, self.message, self.details, self.title):
            widget.setTextFormat(Qt.TextFormat.PlainText)
        self.add_widget(self.details)
        self.add_widget(self.message)
        self.tabs.current_changed.connect(lambda *_: self._render())
        self.table.cellDoubleClicked.connect(lambda *_: self._edit())
        self.table.itemSelectionChanged.connect(self._selected)
        self.timer = QTimer(self)
        self.timer.setInterval(500)
        self.timer.timeout.connect(self._tick)
        self._render()
        self._tick()

    def _button(self, row, text, fn, variant=None):
        button = Button(text, variant=variant) if variant else Button(text)

        def call():
            try:
                self.message.clear()
                fn()
            except (OSError, KeyError, TypeError, AttributeError, ValueError, RuntimeError) as exc:
                self.message.setText(str(exc))

        button.clicked.connect(call)
        row.addWidget(button)
        return button

    def choices(self, kind):
        if kind == "task":
            if not self.executor:
                return {}
            return {
                key: (
                    f"{self.tr('预设任务组')} · {self.tr(t.name)}"
                    if type(t).__name__ in _COMPOSITE_TASKS
                    else self.tr(t.name)
                )
                for key, t in registered(self.executor).items()
                if key != HATCH_TASK
            }
        if kind == "difficulty":
            return {str(area): self.tr(key) for area, key in MAP_DIFFICULTY_KEYS.items()}
        if kind == "replenish":
            return {name: name for name in queue_plans.plan_names(PRODUCTION_PLANS_FILE)}
        if kind == "daily_step":
            return {
                "harvest": self.tr("家园收菜"),
                "add_seeds": self.tr("自动添加种子"),
                "hatch": self.tr("自动孵化"),
                "commission": self.tr("一场委托"),
                "mail": self.tr("领取邮件"),
                "shop": self.tr("免费惊喜盒"),
                "activity": self.tr("日周活跃"),
                "monthly": self.tr("大月卡"),
                "seed": self.tr("自动买种子"),
            }
        if kind == "order":
            choices = {str(key): f"{self.tr(BACKPACK_ITEMS[key].name)} · {key}" for key in ITEM_RECIPES}
            choices.update({str(key): name for key, name in priority_names(self).items()})
            return choices
        return _folders(route_store if kind == "route" else patrol_store)

    def set_plan(self, plan, name="", *, imported=False):
        self._restore_on_show = False
        self.plan = plan
        self._saved_name = name
        self._saved_plan = deepcopy(plan) if name and not imported else None
        self.title.setText(name or self.tr("新方案"))
        self._names = {}
        self._render()

    def _restore_plan(self):
        try:
            if name := selected_plan(self.plans):
                self.set_plan(load_plan(name, self.plans), name)
                return
        except (OSError, KeyError, TypeError, AttributeError, ValueError, RuntimeError, OverflowError) as exc:
            self.logger.warning(f"Could not restore the last queue plan: {exc}")
        self.set_plan(Plan())

    def _open(self):
        names = plan_names(self.plans)
        if not names:
            self.message.setText(self.tr("暂无方案。"))
            return
        name = choose_plan_name(self, names, saving=False, load_prompt=self.tr("读取方案"))
        if name:
            self.set_plan(load_plan(name, self.plans), name)
            select_plan(name, self.plans)

    def _save(self):
        names = plan_names(self.plans)
        name = choose_plan_name(self, names, saving=True, load_prompt="")
        if not name:
            return
        plan = self.plan
        if self._saved_name and self._saved_name != name:
            plan = replace(plan, id=new_id(), members=tuple(row.copy_row() for row in plan.members))
        if saved := self._write_plan(name, plan, name in names):
            self.set_plan(saved, name)
            select_plan(name, self.plans)

    def _write_plan(self, name, plan, existing):
        # Compare with what the user opened, not a newer copy fetched when saving.
        previous = self._saved_plan if self._saved_name == name else None
        if existing:
            if previous is None:
                previous = load_plan(name, self.plans)
            if not confirm_overwrite(self, name):
                return None
        revision = plan_revision(previous) if previous is not None else None
        prepared = prepare_wakes(plan, previous)
        tasks = registered(self.executor) if self.executor else {}
        for row in prepared.members:
            if not (row.enabled and row.schedule and row.schedule.wake):
                continue
            if wake_account(prepared, row) is None:
                raise ValueError(self.tr("定时拉起需要可确认的单一账号，请核对队列设置和任务参数。"))
            for step in row.children or (row,):
                if step.enabled and step.kind == "task":
                    task = tasks.get(step.target)
                    if task and task_options(task, step.options, prepared.account).get("多账户模式"):
                        raise ValueError(self.tr("多账户任务必须单独运行。"))
        if not save_plan(name, prepared, self.plans, overwrite=existing, expected_revision=revision):
            self.message.setText(self.tr("方案已变更，请重新读取或另存为新方案。"))
            return None
        return prepared

    def _save_group(self):
        group = next((m for m in self.plan.members if m.id == self._key() and m.kind == "group"), None)
        if group is None:
            return
        names = plan_names(self.plans)
        name = choose_plan_name(self, names, saving=True, load_prompt="")
        if not name:
            return
        row = replace(group.copy_row(), target=name, enabled=True, schedule=None, cooldown=0)
        preset = Plan((row,), repeat=False, production=False, shiny_policy=self.plan.shiny_policy)
        if self._write_plan(name, preset, name in names):
            self.message.setText(self.tr("已保存方案「{name}」。").format(name=name))

    def _import(self):
        skipped = []
        plans = dict(legacy_presets(get_relative_path(Config.config_folder), skipped=skipped))
        warning = self.tr("已跳过无效的旧配置或空行：{items}").format(items="、".join(skipped)) if skipped else ""
        if not plans:
            self.message.setText(warning or self.tr("暂无方案。"))
            return
        self.message.setText(warning)
        name = choose_plan_name(self, list(plans), saving=False, load_prompt=self.tr("只读导入，原配置不会更改。"))
        if not name:
            return
        draft = plans[name]
        row = draft.members[0]
        if row.kind == "group":
            row = replace(row, target=name)
        description = [name, self.tr("循环运行") if draft.repeat else self.tr("一次")]
        if row.min_cycle_ms:
            description.append(f"{self.tr('最短循环时间 (ms)')} {row.min_cycle_ms}")
        if settings := row.options.get("replenish"):
            description.append(f"{self.tr('单轮补产')} · {settings['plan']} · {settings['interval']} s")
        info = Dialog(
            self,
            self.tr("导入预览"),
            "   ·   ".join(description),
            ok_text=self.tr("导入旧方案"),
            cancel_text=self.tr("取消"),
            width=580,
        )
        info.message_label.setTextFormat(Qt.TextFormat.PlainText)
        preview = QPlainTextEdit()
        preview.setReadOnly(True)
        self._names.clear()
        lines = []
        unused = _unused_difficulties(row.children)
        for i, m in enumerate(row.children or (row,), 1):
            lines.append(f"{i}. {self._name(m)}")
            if m.kind == "task":
                lines.append(self.tr("启动时按所选账号读取手动任务设置。请核对购种和删除已读邮件选项。"))
            if m.id in unused:
                lines.append("    ⚠ " + self.tr("没有后续路线抵达该地图。"))
            if m.kind == "replenish":
                for entry in m.options["queue"]:
                    product = HOME_PRODUCTS[entry["product"]]
                    building = self.tr(BUILDINGS[entry["building"]][0])
                    item = f"    {building} · {self.tr(product.name)} × {entry.get('quantity') or 'MAX'}"
                    if product.selectable_quality:
                        item += " · " + (
                            self.tr("优先低品质") if entry.get("quality") == "low" else self.tr("优先高品质")
                        )
                    lines.append(item)
        preview.setPlainText("\n".join(lines))
        info.body.addWidget(preview)
        append = _check(self.tr("追加到当前方案，每次调度执行一轮"), bool(self.plan.members))
        info.body.addWidget(append)
        try:
            if not info.exec():
                return
            if append.isChecked():
                # Reimport selects the same placement. The Copy action deliberately allocates a new one.
                if row.id not in {m.id for m in self.plan.members}:
                    if row.kind == "replenish" and row.options.get("standalone"):
                        seconds = row.options["minutes"] * 60 if row.options["mode"] == CONTINUOUS else 0
                        row = replace(row, options={"queue": row.options["queue"]}, cooldown=seconds)
                    self.plan = replace(self.plan, members=(*self.plan.members, row))
                self.tabs.set_current("loop")
                self._render(row.id)
            else:
                self.set_plan(replace(draft, members=(row,)), name, imported=True)
            self.message.setText(self.tr("只读导入，原配置不会更改。") + warning)
        finally:
            info.deleteLater()

    def _settings(self):
        plan = self.plan
        dialog = Dialog(
            self,
            self.tr("队列设置"),
            self.tr("重新启动会保留定时记录和冷却时间。运行中编辑的方案下次启动时生效。"),
            ok_text=self.tr("确认"),
            cancel_text=self.tr("取消"),
            width=580,
        )
        form = QFormLayout()
        dialog.body.addLayout(form)
        production = _check(self.tr("随队制作"), plan.production)
        repeat = _check(self.tr("循环运行"), plan.repeat)
        shiny_policy = _choices(self.shiny_policies, plan.shiny_policy)
        threshold = _number(plan.threshold)
        account = QLineEdit(account_label(plan.account))
        names = [entry["username"] for entry in parse_account_list_text(get_account_list_text())]
        account.setCompleter(QCompleter(names, account))
        rebind = _check(self.tr("同时重新绑定家园终端"), False)
        offset = _number(plan.offset or 0, -720, 840)
        local = _check(self.tr("跟随系统时区"), plan.offset is None)
        offset.setDisabled(local.isChecked())
        local.toggled.connect(offset.setDisabled)
        limit = _number(plan.failure_limit, 1)
        delay = _number(plan.isolate_seconds, 1)
        form.addRow(repeat)
        form.addRow(self.tr("闪光保护"), shiny_policy)
        form.addRow(production)
        form.addRow(self.tr("等待超过此秒数就挂起"), threshold)
        form.addRow(self.tr("账号标识"), account)
        form.addRow(rebind)
        form.addRow(local)
        form.addRow(self.tr("UTC 偏移（分钟）"), offset)
        form.addRow(self.tr("连续失败次数"), limit)
        form.addRow(self.tr("隔离时长（秒）"), delay)
        try:
            if dialog.exec():
                updated = replace(
                    plan,
                    repeat=repeat.isChecked(),
                    shiny_policy=shiny_policy.currentData(),
                    production=production.isChecked(),
                    threshold=threshold.value(),
                    account=account_key(account.text()),
                    offset=None if local.isChecked() else offset.value(),
                    failure_limit=limit.value(),
                    isolate_seconds=delay.value(),
                )
                if rebind.isChecked() and not self._rebind(updated.account):
                    return
                self.plan = updated
                self._render()
        finally:
            dialog.deleteLater()

    def _clear_protection(self):
        holds = shiny_guard.holds()
        if not holds:
            self.message.setText(self.tr("没有生效中的闪光保护。"))
            return
        choices = {}
        for account, hold in holds.items():
            user = account_label(account) or account or self.tr("未知账号")
            areas = [self.tr(MAP_DIFFICULTY_KEYS.get(area, str(area))) for area in sorted(hold.areas)]
            choices[account] = " · ".join([user, self.shiny_policies[hold.policy], *areas])
        dialog = Dialog(
            self,
            self.tr("解除闪光保护"),
            self.tr("请确认已处理该账号的闪光奇波。解除后，等待中的任务可以继续执行。"),
            ok_text=self.tr("解除闪光保护"),
            cancel_text=self.tr("取消"),
            danger=True,
        )
        account = _choices(choices, account_key(self.plan.account))
        dialog.body.addWidget(account)
        try:
            if dialog.exec():
                key = account.currentData()
                cleared = shiny_guard.clear(key, expected=holds[key])
                self.message.setText(
                    self.tr("已解除闪光保护。") if cleared else self.tr("保护状态已变化，请重新确认。")
                )
        finally:
            dialog.deleteLater()

    def _require_idle(self):
        executor = self.executor
        if (
            self._launching
            or self._alive()
            or (
                executor
                and (
                    executor.current_job
                    or executor.exclusive_owner
                    or any(t.enabled or t.running or start_pending(t) for t in executor.onetime_tasks)
                )
            )
        ):
            raise ValueError(self.tr("请先停止正在运行的任务。"))

    def _rebind(self, account):
        self._require_idle()
        account = account_key(account)
        ledger = terminal_store.read()
        old = ledger.account
        if old == account:
            return True
        dialog = Dialog(
            self,
            self.tr("重新绑定家园终端"),
            self.tr(
                "请确认游戏账号。家园终端将从「{old}」切换到「{new}」。各账号使用独立补货规则，切换后请重新盘点。"
            ).format(old=account_label(old) or self.tr("当前账号"), new=account_label(account) or self.tr("当前账号")),
            ok_text=self.tr("确认"),
            cancel_text=self.tr("取消"),
            danger=True,
        )
        try:
            if not dialog.exec():
                return False
        finally:
            dialog.deleteLater()
        with terminal_store.edit() as current:
            try:
                resolve_ledger_accounts(current)
            except ValueError as exc:
                raise ValueError(self.tr("请核对账号与家园终端的归属。")) from exc
            try:
                current.rebind(account)
            except ValueError as exc:
                raise ValueError(self.tr("请先完成或取消家园待办再重新绑定。")) from exc
        return True

    def _key(self):
        item = self.table.item(self.table.currentRow(), 0)
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _edit(self, adding=False):
        if self.tabs.current_key() not in ("loop", "timed"):
            return
        current = next((m for m in self.plan.members if m.id == self._key()), None)
        if not adding and current is None:
            return
        dlg = MemberDialog(self, None if adding else current, timed=self.tabs.current_key() == "timed")
        try:
            if dlg.exec() and dlg.member:
                m = dlg.member
                rows = list(self.plan.members)
                if adding:
                    rows.append(m)
                else:
                    assert current is not None
                    rows[rows.index(current)] = m
                self.plan = replace(self.plan, members=tuple(rows))
                self._names = {}
                self.tabs.set_current("timed" if m.schedule else "loop")
                self._render(m.id)
        finally:
            dlg.deleteLater()

    def _move(self, op):
        rows = list(self.plan.members)
        key = self._key()
        for i, m in enumerate(rows):
            if m.id != key:
                continue
            if op == "copy":
                duplicate = m.copy_row()
                key = duplicate.id
                rows.insert(i + 1, duplicate)
            elif op == "delete":
                rows.pop(i)
            else:
                others = [
                    j for j, row in enumerate(rows) if bool(row.schedule) == bool(m.schedule) and (j - i) * op > 0
                ]
                if not others:
                    return
                j = min(others) if op == 1 else max(others)
                rows[i], rows[j] = rows[j], rows[i]
            self.plan = replace(self.plan, members=tuple(rows))
            self._render(key)
            break

    def _name(self, m):
        if m == PRODUCTION:
            return self.tr("随队制作")
        if is_hatch(m):
            try:
                config = hatch_step(m).options["settings"]
            except ValueError:
                return "⚠ " + self.tr("自动孵化")
            label = self.tr("自动孵化")
            if config.get(MODE):
                label += " · " + self.tr(config.get(STRATEGY, REFILL) if config[MODE] == REFILL else COLLECT)
            if m.label and m.label not in ("自动孵化", "自动孵蛋", self.tr("自动孵化"), m.options.get("section")):
                return f"{m.label} · {label}"
            return label
        if m.kind == "group":
            name = m.label or m.target
            if not m.label and m.target.rsplit(".", 1)[-1] in _COMPOSITE_TASKS:
                name = self.choices("task").get(m.target, m.target)
            return f"{name} · {len(m.children)}"
        if m.kind == "replenish" and "queue" in m.options:
            return f"{m.target} · {self.tr(m.options.get('mode', '单轮补产'))}"
        if m.kind == "daily_step" and m.target == "replenish":
            return f"{self.tr('单轮补产')} · {m.options.get('name', '')}"
        if m.kind not in self._names:
            self._names[m.kind] = self.choices(m.kind)
        label = self._names[m.kind].get(m.target, "⚠ " + m.target)
        if m.kind == "difficulty":
            label += " · " + self.tr(DIFFICULTIES[m.options["level"]])
        if m.kind == "patrol" and m.options.get("超视距定位"):
            label += " · " + self.tr("超视距定位")
        return f"{m.label} · {label}" if m.label else label

    def _render(self, key=None):
        key = key or self._key()
        page = self.tabs.current_key()
        editing = page in ("loop", "timed")
        for button in (self.add, self.change, self.copy, self.remove, self.up, self.down):
            button.setVisible(editing)
        self.tabs.set_count("loop", sum(m.schedule is None for m in self.plan.members) or None)
        self.tabs.set_count("timed", sum(m.schedule is not None for m in self.plan.members) or None)
        active = self._alive()
        state = self.preview
        if editing:
            plan = replace(self.plan, account=account_key(self.plan.account))
            if not active or (state and state.plan != plan):
                state = None
            history = state.history if state else TimingStore(plan).load()
        else:
            plan = state.plan if state else self.plan
            history = state.history if state else {}
        members = {m.id: m for m in plan.members}
        if plan.production:
            members[PRODUCTION.id] = PRODUCTION
        rows = []
        if page == "events":
            headers = [self.tr("成员"), self.tr("时间"), self.tr("状态"), self.tr("详情")]
            if state:
                for stamp, uid, result, detail in reversed(state.events):
                    name = self._name(members[uid]) if uid in members else self.tr("单轮补产")
                    rows.append((uid, [name, _stamp(stamp), self.states.get(result, result), detail]))
        else:
            headers = [self.tr("成员"), self.tr("类型"), self.tr("触发方式"), self.tr("下次运行"), self.tr("状态")]
            now = time.time()
            for uid, m in members.items():
                if editing and (m == PRODUCTION or bool(m.schedule) != (page == "timed")):
                    continue
                h = history.get(uid)
                run = state.runs.get(uid) if h and state else None
                result = run.phase if run else h.result if h else ""
                mode = self.modes["loop" if plan.repeat else "once"]
                eligible = h.eligible_at(m) if h else 0
                if state and plan.repeat and m.min_cycle_ms and h and h.start is not None and h.end is not None:
                    eligible = max(eligible, h.start + m.min_cycle_ms / 1000)
                due = eligible if eligible > now else None
                if s := m.schedule:
                    mode = f"{self.modes[s.mode]} · {s.clock}"
                    if s.wake:
                        mode += " · " + self.tr("定时拉起")
                    latest, due = scheduled_slots(m, h or History(), now, plan.offset, wake=s.wake and state is None)
                    if latest is not None:
                        due = latest
                if run:
                    due = run.due if run.phase in ("retry", "waiting") else None
                elif not active and not editing:
                    due = None
                status = self.states.get(result, "—") if m.enabled else self.tr("已禁用")
                if m.enabled and not result and h and h.start is not None:
                    status = self.tr("上次开始 {time}").format(time=_stamp(h.start))
                rows.append(
                    (
                        uid,
                        [
                            self._name(m),
                            self.kinds.get(m.kind, self.tr("制作")),
                            mode,
                            _stamp(due) if m.enabled else "—",
                            status,
                        ],
                    )
                )
        headers.insert(0, "#")
        self.table.setRowCount(0)
        self.table.setColumnCount(len(headers))
        self.table.setHorizontalHeaderLabels(headers)
        self.table.setRowCount(len(rows))
        for row, (uid, values) in enumerate(rows):
            for column, value in enumerate((str(row + 1), *values)):
                item = QTableWidgetItem(value)
                item.setData(Qt.ItemDataRole.UserRole, uid)
                if column == 0:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                else:
                    item.setToolTip(value)
                self.table.setItem(row, column, item)
            if uid == key:
                self.table.selectRow(row)
        if rows and self.table.currentRow() < 0:
            self.table.selectRow(0)
        self._selected()

    def _selected(self):
        key = self._key()
        for button in (self.change, self.copy, self.remove, self.up, self.down):
            button.setEnabled(bool(key))
        state = self.preview
        h = state.history.get(key) if state else None
        run = state.runs.get(key) if state else None
        parts = []
        self.save_group.hide()
        if h and self.tabs.current_key() == "active":
            if h.detail:
                parts.append(h.detail)
            if run:
                parts.append(self.tr("重试次数") + f" {run.attempts} · {run.active:.0f} s")
        elif self.tabs.current_key() in ("loop", "timed"):
            m = next((m for m in self.plan.members if m.id == key), None)
            if m:
                if m.kind == "group":
                    self.save_group.show()
                    parts.append(f"{self.tr('最短循环时间 (ms)')} {m.min_cycle_ms}")
                    parts.append(
                        " → ".join(self._name(child) for child in m.children[:5])
                        + (" …" if len(m.children) > 5 else "")
                    )
                else:
                    parts.append(f"{self.tr('冷却（秒）')} {m.cooldown} · {self.tr('重试次数')} {m.retries}")
            if self.plan.production:
                parts.append(f"{self.tr('随队制作')} · {self.plan.threshold} s")
        self.details.setText("   |   ".join(parts))

    def _alive(self):
        t = self.host
        return bool(t and not t.single_kind and (start_pending(t) or t.enabled or t.running))

    def _start(self, *, trial=False):
        if not self.executor:
            return
        plan = self.plan
        self._require_idle()
        t = self.host = self.get_task(SuperQueueTask)
        self._launching = prepare_start(t, plan, trial=trial, pending=start_pending)
        self._started_plan = plan
        try:
            self.preview = None
            self._render()
            start_task(t, self)
        finally:
            self.timer.start()
            self._tick()

    def _pause(self):
        t = self.host
        if self.executor and t and self._alive() and t.running:
            owner = t.preset_owner or t
            set_paused(t, not (owner.paused or self.executor.paused), guard=shiny_guard)
            self._tick()

    def _skip(self):
        if self.host and self._alive() and self.preview:
            if self.host.request_skip(self.preview.action_token):
                self.message.setText(self.tr("已请求跳过，等待安全位置。"))
            else:
                self.message.setText(self.tr("当前步骤已变化或无法跳过。"))

    def _stop(self):
        if self.host and self._alive():
            stop_task(self.host.preset_owner or self.host)
            self._tick()

    def _tick(self):
        if self.executor and self.host is None:
            self.host = self.get_task(SuperQueueTask)
        t = self.host
        active = self._alive()
        if t and self._launching and self._launching != t.queue_request_id:
            self._launching = None
            self._started_plan = None
        if t and self._launching and not active:
            cancel_start(t, self._launching)
            self._launching = None
            self._started_plan = None
            self.message.setText(t.info_get(t.tr("Error")) or self.tr("已停止"))
        if t and t.snapshot is not self.preview:
            self.preview = t.snapshot
            self._render()
        paused = bool(t and self.executor and active and ((t.preset_owner or t).paused or self.executor.paused))
        self.start.setEnabled(not active)
        self.trial.setEnabled(not active)
        self.stop.setEnabled(active)
        self.pause.setEnabled(bool(t and active and t.running))
        self.pause.setText(self.tr("继续") if paused else self.tr("暂停"))
        s = self.preview
        current = next((k for k, r in s.runs.items() if r.phase == "running"), None) if s else None
        token = s.action_token if s and current and active and not paused else ""
        self.skip.setEnabled(bool(t and token and t.current_action_token() == token))
        status = self.tr("已停止")
        if active and t:
            status = self.tr("排队中") if not t.running else self.tr("已暂停") if paused else self.tr("运行中")
        if active and t and s:
            if t.wake_active:
                status += "   ·   " + self.tr("定时拉起")
            m = next((m for m in s.plan.members if m.id == current), PRODUCTION)
            label = self._name(m) if current else "—"
            if current and m.children:
                run = s.runs[current]
                action = next((step for step in m.children if step.id == run.action_id), None)
                if action:
                    label += " → " + self._name(action)
            status += f"   ·   {s.plan.account or self.tr('当前账号')}   ·   {self.tr('轮次')} {s.cycle}   ·   {label}"
            if current and not paused:
                now = time.time()
                priority = 2 if s.runs[current].entry == "wake" else int(bool(m.schedule))
                if priority < 2 and any(r.phase == "waiting" and r.due <= now for r in s.runs.values()):
                    status += "   ·   " + self.tr("已到期，等待安全位置。")
                elif s.runs[current].entry != "start":
                    status += "   ·   " + self.states[s.runs[current].entry]
            if not current and t.wait_message:
                status += "   ·   " + t.wait_message
            if s.plan.production:
                status += "   ·   " + self.tr("随队制作")
            if not t.trial and not t.preset_owner and self._started_plan and self._started_plan != self.plan:
                status += "   ·   " + self.tr("当前方案已修改，下次启动时生效。")
        self.status.setText(status)
        if not active and not self.isVisible():
            self.timer.stop()

    def showEvent(self, event):
        super().showEvent(event)
        if self._restore_on_show:
            self._restore_plan()
        else:
            self._names = {}
            self._render()
        self._tick()
        self.timer.start()

    def hideEvent(self, event):
        super().hideEvent(event)
        if not self._alive():
            self.timer.stop()
