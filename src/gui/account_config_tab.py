from __future__ import annotations

import copy
from collections import OrderedDict
from collections.abc import Mapping

from ok import BaseTask, ConfigOption, Icon
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import SettingRow
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.settings.config_section import ConfigSection
from ok.ui.qt.widget.CustomTab import CustomTab
from PySide6.QtWidgets import QHBoxLayout, QTextEdit, QVBoxLayout, QWidget

from src.account.context import coerce_value
from src.account.store import (
    AccountOverridesStore,
    account_names,
    load_overrides,
    sync_account_list_text,
    update_overrides,
)
from src.core.base_game_task import TaskConfigValue

_EDITOR_CARD_CACHE_MAX = 16


def _edit_account(account_id: str, edit) -> AccountOverridesStore:
    """A second instance may have removed the selection since the page was opened."""

    def apply(latest):
        if account_id in latest["account_registry"]:
            edit(latest)
        return latest

    return update_overrides(apply)


class InMemoryConfig(dict[str, TaskConfigValue]):
    """A lightweight config object used by ConfigSection for account overrides."""

    def __init__(self, initial: Mapping[str, TaskConfigValue], defaults: Mapping[str, TaskConfigValue]):
        super().__init__(copy.deepcopy(dict(initial)))
        self.default = copy.deepcopy(dict(defaults))
        self.initial = copy.deepcopy(dict(initial))

    def get_default(self, key: str) -> TaskConfigValue:
        return self.default.get(key)

    def has_user_config(self) -> bool:
        return any(not str(key).startswith("_") for key in self.keys())


class AccountConfigTab(CustomTab):
    def __init__(self):
        super().__init__()
        self._loaded_once = False
        self._building = False

        self.overrides_data: AccountOverridesStore = {
            "account_registry": {},
            "inactive_account_ids": {},
            "accounts": {},
        }
        self.task_map: dict[str, BaseTask] = {}
        self.current_virtual_config: InMemoryConfig | None = None
        self.current_task = None
        self.current_account_id = ""
        self.current_account_name = ""
        self.current_editor_card = None
        self._editor_cards: OrderedDict[str, ConfigSection] = OrderedDict()

        self._build_ui()

    @property
    def name(self):
        # MainWindow 会对 tab 的 name 统一调用 self.app.tr(name)，
        # 这里必须返回源 key（"账号配置"）而非已翻译文本。
        return "账号配置"

    @property
    def add_after_default_tabs(self):
        return False

    @property
    def icon(self):
        return Icon.PEOPLE

    def showEvent(self, event):
        super().showEvent(event)
        if not self._loaded_once and self.executor is not None:
            self._loaded_once = True
            self.refresh_from_source()
        elif self.executor is not None:
            self.sync_from_source()

    # ---------- UI ----------
    def _build_ui(self):
        header = QWidget()
        header_layout = QVBoxLayout(header)
        header_layout.setContentsMargins(0, 0, 0, 0)
        header_layout.setSpacing(6)
        tip = Label(self.tr("按账号和任务配置独立参数。先保存账号列表，再选择账号和任务。"))
        tip.setWordWrap(True)
        header_layout.addWidget(tip)
        self.add_card(self.tr("账号配置中心"), header)

        base_widget = QWidget()
        base_layout = QVBoxLayout(base_widget)
        base_layout.setContentsMargins(0, 0, 0, 0)
        base_layout.setSpacing(8)

        account_list_row = SettingRow(self.tr("账号列表"), self.tr("每行一个账号名，无需密码"), control_width=420)
        self.account_list_edit = QTextEdit()
        self.account_list_edit.setFixedWidth(420)
        self.account_list_edit.setMinimumHeight(120)
        self.account_list_edit.setPlaceholderText(self.tr("账号A\n账号B"))
        account_list_row.set_control(self.account_list_edit)
        base_layout.addWidget(account_list_row)

        base_action_row = SettingRow(self.tr("账号列表操作"))
        self.save_base_button = Button(self.tr("保存账号列表"), variant="primary")
        base_action_row.set_control(self.save_base_button)
        base_layout.addWidget(base_action_row)

        self.add_card(self.tr("账号基础设置"), base_widget)

        selector_widget = QWidget()
        selector_layout = QVBoxLayout(selector_widget)
        selector_layout.setContentsMargins(0, 0, 0, 0)
        selector_layout.setSpacing(8)

        account_selector_row = SettingRow(self.tr("账号"), self.tr("从已保存的账号列表中选择"), control_width=220)
        self.account_selector = ComboBox()
        self.account_selector.setMinimumWidth(220)
        account_selector_row.set_control(self.account_selector)
        selector_layout.addWidget(account_selector_row)

        task_selector_row = SettingRow(self.tr("任务"), self.tr("选择任务后自动渲染属性控件"), control_width=280)
        self.task_selector = ComboBox()
        self.task_selector.setMinimumWidth(280)
        task_selector_row.set_control(self.task_selector)
        selector_layout.addWidget(task_selector_row)

        action_row = QWidget()
        action_layout = QHBoxLayout(action_row)
        action_layout.addWidget(Label(self.tr("账号任务覆盖操作"), "strong"))
        action_layout.addStretch(1)
        self.save_current_config_button = Button(self.tr("保存当前账号配置"), variant="primary")
        self.clear_task_override_button = Button(self.tr("清空当前任务覆盖"))
        self.clear_account_override_button = Button(self.tr("清空当前账号全部覆盖"))
        action_layout.addWidget(self.save_current_config_button)
        action_layout.addWidget(self.clear_task_override_button)
        action_layout.addWidget(self.clear_account_override_button)
        selector_layout.addWidget(action_row)

        self.add_card(self.tr("账号任务选择"), selector_widget)

        status_widget = QWidget()
        status_layout = QVBoxLayout(status_widget)
        status_layout.setContentsMargins(0, 0, 0, 0)
        status_layout.setSpacing(4)
        self.status_label = Label(self.tr("就绪"))
        self.status_label.setWordWrap(True)
        status_layout.addWidget(self.status_label)
        self.add_card(self.tr("状态"), status_widget)

        editor_widget = QWidget()
        self.editor_layout = QVBoxLayout(editor_widget)
        self.editor_layout.setContentsMargins(0, 0, 0, 0)
        self.editor_layout.setSpacing(8)
        self.editor_empty_label = Label(self.tr("请先选择账号与任务"))
        self.editor_layout.addWidget(self.editor_empty_label)
        self.add_card(self.tr("任务属性配置"), editor_widget)

        self.save_base_button.clicked.connect(self.save_base_settings)
        self.account_selector.currentTextChanged.connect(self.on_account_changed)
        self.task_selector.currentTextChanged.connect(self.on_task_changed)
        self.save_current_config_button.clicked.connect(self.save_current_account_config)
        self.clear_task_override_button.clicked.connect(self.clear_current_task_override)
        self.clear_account_override_button.clicked.connect(self.clear_current_account_overrides)

    def _set_status(self, text: str):
        self.status_label.setText(text)

    # ---------- 数据 ----------
    def sync_from_source(self):
        self._building = True
        try:
            self.overrides_data = load_overrides()
            self.rebuild_account_selector()
            self.rebuild_task_selector()
            self.render_task_editor()
        finally:
            self._building = False

    def refresh_from_source(self):
        self.sync_from_source()

    def _collect_tasks(self):
        if self.executor is None:
            return []
        tasks = []
        seen = set()
        for task in list(getattr(self.executor, "onetime_tasks", [])) + list(
            getattr(self.executor, "trigger_tasks", [])
        ):
            # Parameter overrides are independent of how a task is launched.
            if not getattr(task, "supports_account_overrides", False) and not getattr(
                task, "sub_task_default_config", None
            ):
                continue
            class_name = task.__class__.__name__
            if class_name in seen:
                continue
            seen.add(class_name)
            tasks.append(task)
        return tasks

    def _current_task(self):
        display = self.task_selector.currentText().strip()
        return self.task_map.get(display)

    # ---------- 选择器 ----------
    def rebuild_account_selector(self, keep_selection: bool = True):
        current_id = self.account_selector.currentData() if keep_selection else None
        names = account_names(self.overrides_data)
        self.account_list_edit.setPlainText("\n".join(names.values()))
        self.account_selector.blockSignals(True)
        try:
            self.account_selector.clear()
            for uid, name in names.items():
                self.account_selector.addItem(name, uid)
            if current_id in names:
                self.account_selector.setCurrentIndex(self.account_selector.findData(current_id))
        finally:
            self.account_selector.blockSignals(False)

    def rebuild_task_selector(self, keep_selection: bool = True):
        task_map = {}
        displays = []
        for task in self._collect_tasks():
            display = f"{self.tr(task.name)} ({task.__class__.__name__})"
            task_map[display] = task
            displays.append(display)

        self.task_selector.blockSignals(True)
        try:
            current_displays = [self.task_selector.itemText(i) for i in range(self.task_selector.count())]
            if current_displays != displays:
                self.task_selector.clear()
                for display in displays:
                    self.task_selector.addItem(display)
            self.task_map = task_map
        finally:
            self.task_selector.blockSignals(False)

    # ---------- 渲染 ----------
    def on_account_changed(self, _):
        if self._building:
            return
        self._save_pending_changes()
        self.render_task_editor()

    def on_task_changed(self, _):
        if self._building:
            return
        self._save_pending_changes()
        self.render_task_editor()

    def _config_key_set(self, task, attribute: str) -> set[str]:
        value = getattr(task, attribute, None)
        if isinstance(value, str):
            return {value}
        if isinstance(value, (list, tuple, set)):
            return {str(key) for key in value}
        return set()

    def _editor_card_key(self, account_id: str, task_class: str) -> str:
        return f"{account_id}::{task_class}"

    def _evict_editor_cache(self):
        while len(self._editor_cards) > _EDITOR_CARD_CACHE_MAX:
            self._editor_cards.popitem(last=False)

    def _build_virtual_config(self, task, account_id: str):
        accounts = self.overrides_data.get("accounts") or {}
        account_map = accounts.get(account_id, {})
        task_class = task.__class__.__name__
        task_override = account_map.get(task_class, {}) if isinstance(account_map, dict) else {}

        blacklist = self._config_key_set(task, "account_config_blacklist")
        whitelist = self._config_key_set(task, "account_config_whitelist")

        defaults: dict[str, TaskConfigValue] = {}
        initial: dict[str, TaskConfigValue] = {}
        editable_keys: list[str] = []
        for key, default_value in (task.default_config or {}).items():
            if key in blacklist or str(key).startswith("_"):
                continue
            if key in whitelist or isinstance(default_value, (bool, int, float, str, list)):
                base = (task.config or {}).get(key, default_value)
                value = coerce_value(base, task_override.get(key, base))
                defaults[key] = default_value
                initial[key] = value
                editable_keys.append(key)

        return InMemoryConfig(initial, defaults), editable_keys

    def render_task_editor(self):
        if self.current_editor_card is not None:
            self.current_editor_card.hide()
            self.current_editor_card = None
        self.current_virtual_config = None
        self.current_task = None
        self.current_account_id = ""
        self.current_account_name = ""

        account_id = self.account_selector.currentData()
        account_name = self.account_selector.currentText()
        task = self._current_task()
        if not account_id or task is None:
            self.editor_empty_label.setText(self.tr("请先选择账号与任务"))
            self.editor_empty_label.show()
            return

        task_class = task.__class__.__name__
        cache_key = self._editor_card_key(account_id, task_class)

        virtual_config, editable_keys = self._build_virtual_config(task, account_id)
        if cache_key in self._editor_cards:
            card = self._editor_cards[cache_key]
            if card.config == card.config.initial and card.config != virtual_config:
                self._editor_cards.pop(cache_key)
                card.deleteLater()
        if cache_key in self._editor_cards:
            card = self._editor_cards[cache_key]
            self._editor_cards.move_to_end(cache_key)
            card.show()
            self.editor_layout.addWidget(card)
            self.current_virtual_config = card.config
            self.current_task = task
            self.current_account_id = account_id
            self.current_account_name = account_name
            self.current_editor_card = card
            self.editor_empty_label.hide()
            return

        if not editable_keys:
            self.editor_empty_label.setText(self.tr("该任务暂无可编辑配置项"))
            self.editor_empty_label.show()
            return
        self.editor_empty_label.hide()

        config_description = dict(task.config_description or {})
        config_type = dict(task.config_type or {})
        config_type = {key: value for key, value in config_type.items() if key in editable_keys}

        option = ConfigOption(
            task.name,
            description=self.tr("只保存修改过的参数。其余参数沿用任务设置。"),
            config_description=config_description,
            config_type=config_type,
        )
        card = ConfigSection(virtual_config, option)
        card.title_label.setText(f"{self.tr(task.name)} - {account_name or account_id}")
        card.show()
        self.editor_layout.addWidget(card)

        self._editor_cards[cache_key] = card
        self._evict_editor_cache()

        self.current_virtual_config = card.config
        self.current_task = task
        self.current_account_id = account_id
        self.current_account_name = account_name
        self.current_editor_card = card

    # ---------- 保存 / 清空 ----------
    def _apply_current_task_override(self) -> bool:
        if self.current_virtual_config is None or self.current_task is None or not self.current_account_id:
            return False

        # Merge only edits into the latest snapshot. Neither an untouched default nor a
        # concurrently edited field may be overwritten when switching accounts.
        config = self.current_virtual_config
        edits = {
            key: copy.deepcopy(config[key])
            for key, original in config.initial.items()
            if key in config and config[key] != original
        }
        if not edits:
            return False
        accounts = self.overrides_data.setdefault("accounts", {})
        account_map = accounts.setdefault(self.current_account_id, {})
        values = account_map.setdefault(type(self.current_task).__name__, {})
        changed = any(key not in values or values[key] != value for key, value in edits.items())
        values.update(edits)
        return changed

    def _save_pending_changes(self, show_status: bool = False) -> bool:
        if self.current_virtual_config is None or self.current_task is None:
            return False
        # Browsing an account must not silently pin global values as overrides.
        if self.current_virtual_config == self.current_virtual_config.initial:
            if show_status:
                self._set_status(self.tr("当前账号配置没有变化"))
            return False
        changed = False

        def merge(latest):
            nonlocal changed
            self.overrides_data = latest
            changed = self._apply_current_task_override()

        self.overrides_data = _edit_account(self.current_account_id, merge)
        self.current_virtual_config.initial = copy.deepcopy(dict(self.current_virtual_config))
        if self.current_account_id not in self.overrides_data["account_registry"]:
            self.rebuild_account_selector()
            self.render_task_editor()
            return False
        if show_status:
            account = self.current_account_name or self.current_account_id
            message = self.tr("已保存当前账号配置" if changed else "当前账号配置没有变化")
            self._set_status(f"{message}：{account}")
        return changed

    def save_base_settings(self):
        self._save_pending_changes()
        account_list = self.account_list_edit.toPlainText().strip()
        summary = sync_account_list_text(account_list)
        self.overrides_data = load_overrides()
        self.rebuild_account_selector()
        self.render_task_editor()
        self._set_status(
            self.tr("账号列表已保存（新建 {created}，复用 {reused}）").format(
                created=summary.get("created_count", 0),
                reused=summary.get("reused_count", 0),
            )
        )

    def save_current_account_config(self):
        if not self.current_account_id:
            self._set_status(self.tr("请先选择账号"))
            return
        self._save_pending_changes(show_status=True)

    def clear_current_task_override(self):
        account_id = self.account_selector.currentData()
        task = self._current_task()
        if not account_id or task is None:
            self._set_status(self.tr("请先选择账号与任务"))
            return
        task_class = task.__class__.__name__

        def clear_task(latest):
            accounts = latest["accounts"]
            account_map = accounts.get(account_id, {})
            account_map.pop(task_class, None)
            if not account_map:
                accounts.pop(account_id, None)

        self.overrides_data = _edit_account(account_id, clear_task)
        self._editor_cards.pop(self._editor_card_key(account_id, task_class), None)
        if account_id not in self.overrides_data["account_registry"]:
            self.rebuild_account_selector()
            self.render_task_editor()
            return
        self.render_task_editor()
        self._set_status(
            self.tr("已清空：{account} / {task} 覆盖").format(
                account=self.current_account_name or account_id, task=task.name
            )
        )

    def clear_current_account_overrides(self):
        account_id = self.account_selector.currentData()
        if not account_id:
            self._set_status(self.tr("请先选择账号"))
            return

        def clear_account(latest):
            latest["accounts"].pop(account_id, None)

        self.overrides_data = _edit_account(account_id, clear_account)
        keys_to_remove = [k for k in self._editor_cards if k.startswith(f"{account_id}::")]
        for k in keys_to_remove:
            self._editor_cards.pop(k, None)
        if account_id not in self.overrides_data["account_registry"]:
            self.rebuild_account_selector()
            self.render_task_editor()
            return
        self.render_task_editor()
        self._set_status(
            self.tr("已清空账号全部覆盖：{account}").format(account=self.current_account_name or account_id)
        )
