"""Extend the native config editor factory for grouped choices and collapsible text."""

from collections.abc import Callable, Mapping, Sequence
from functools import wraps
from typing import Protocol, cast

from ok import og
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.tasks import config_form
from ok.ui.qt.tasks.config_editors import ConfigEditor, NumberEditor
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QMenu

from src.data.home_products import AUTO_KEY, MODE_KEY, PLAN_KEY, QUEUE_KEY
from src.gui.collapsible_text_editor import CollapsibleTextEditor
from src.gui.production_queue_editor import (
    DailyProductionEditor,
    ProductionModeEditor,
    ProductionPlanEditor,
    ProductionQueueEditor,
)
from src.gui.queue_editor import QueueOptionEditor
from src.gui.route_queue_editor import RouteQueueEditor
from src.route.store import MAP_DIFFICULTY_KEYS

type OptionGroupTree = Mapping[str, OptionGroupTree | Sequence[str]]

_PATCH_INSTALLED = False


def _app_tr(text: str) -> str:
    return og.app.tr(text) if og.app is not None else text


class GroupedDropDownEditor(ConfigEditor):
    def __init__(
        self,
        description: dict[str, str] | None,
        config: dict[str, object],
        key: str,
        groups: OptionGroupTree,
        labels: Mapping[str, str] | None = None,
    ) -> None:
        self.labels: Mapping[str, str] = labels or {}
        self.button = Button()
        super().__init__(description, config, key, self.button)
        menu = QMenu(self.button)
        self._populate_menu(menu, groups)
        menu.triggered.connect(self._select)
        self.button.setMenu(menu)
        self.update_value()

    def _populate_menu(self, parent_menu: QMenu, node: OptionGroupTree | Sequence[str]) -> None:
        if isinstance(node, Mapping):
            for label, child in node.items():
                submenu = parent_menu.addMenu(_app_tr(label))
                self._populate_menu(submenu, child)
            return
        if isinstance(node, str):
            action = parent_menu.addAction(_app_tr(self.labels.get(node, node)))
            action.setData(node)
            return
        for value in node:
            action = parent_menu.addAction(_app_tr(self.labels.get(value, value)))
            action.setData(value)

    def _select(self, action: QAction) -> None:
        value = action.data()
        if value is not None:
            self.update_config(value)
            self.update_value()

    def update_value(self) -> None:
        value = self.config[self.key]
        label_key = value if isinstance(value, str) else str(value)
        self.button.setText(_app_tr(self.labels.get(label_key, label_key)))


class UnindentedNumberEditor(NumberEditor):
    def set_indent(self, indent: bool) -> None:
        super().set_indent(False)


class _PatchableConfigForm(Protocol):
    config_editor: Callable[..., object]


class _FormClass(Protocol):
    _init_config_content: Callable[..., None]


def _daily_form_types(config_type):
    # Limit the merged row to Qt. Headless clients still receive both fields,
    # and the route form keeps its plan and interval together as sub-settings.
    spec = (config_type or {}).get(AUTO_KEY)
    if (
        isinstance(spec, dict)
        and spec.get("sub_configs") == {True: [PLAN_KEY]}
        and (config_type.get(PLAN_KEY) or {}).get("type") == "production_plan"
    ):
        return {**config_type, AUTO_KEY: {"type": "daily_production"}, PLAN_KEY: {"hidden": True}}
    return config_type


def install_cascade_dropdown_patch() -> None:
    global _PATCH_INSTALLED
    if _PATCH_INSTALLED:
        return

    original = config_form.config_editor
    original_init = config_form.ConfigForm._init_config_content

    @wraps(original_init)
    def init_content(self, task, config, default_config, config_description, config_type):
        original_init(self, task, config, default_config, config_description, _daily_form_types(config_type))
        mode = self.config_widget_by_key.get(MODE_KEY)
        queue = self.config_widget_by_key.get(QUEUE_KEY)
        if isinstance(mode, ProductionModeEditor) and isinstance(queue, ProductionQueueEditor):
            queue.value_changed.connect(mode._refresh_reset)

    @wraps(original)
    def config_editor(
        config_type: dict[str, object] | None,
        config_desc: dict[str, str] | None,
        config: dict[str, object],
        key: str,
        value: object,
        task: object,
    ) -> object:
        types = config_type or {}
        spec = types.get(key)
        if isinstance(spec, dict) and spec.get("type") == "daily_production":
            return DailyProductionEditor(config_desc, config, key)
        if isinstance(spec, dict) and spec.get("type") == "production_plan":
            return ProductionPlanEditor(config_desc, config, key)
        if isinstance(spec, dict) and spec.get("type") == "home_production_queue":
            return ProductionQueueEditor(config_desc, config, key, task)
        if isinstance(spec, dict) and spec.get("type") == "drop_down":
            queue_spec = types.get(QUEUE_KEY)
            if key == MODE_KEY and isinstance(queue_spec, dict) and queue_spec.get("type") == "home_production_queue":
                return ProductionModeEditor(config_desc, spec["options"], config, key, task)
            if key in MAP_DIFFICULTY_KEYS.values() and getattr(task, "route_config_key", None) in types:
                return QueueOptionEditor(config_desc, config, key, spec["options"])
        if isinstance(spec, dict) and spec.get("type") in ("route_queue", "patrol_queue"):
            return RouteQueueEditor(
                config_desc,
                config,
                key,
                spec["options_provider"],
                spec.get("repeat_key"),
                patrol=spec["type"] == "patrol_queue",
                cycle_time_key=spec.get("cycle_time_key"),
            )
        if isinstance(spec, dict) and spec.get("type") == "drop_down" and spec.get("option_groups"):
            groups = cast(OptionGroupTree, spec["option_groups"])
            labels = cast(Mapping[str, str] | None, spec.get("option_labels"))
            return GroupedDropDownEditor(config_desc, config, key, groups, labels)
        if isinstance(spec, dict) and spec.get("type") == "text_edit" and spec.get("collapsible"):
            return CollapsibleTextEditor(config_desc, config, key)
        if isinstance(spec, dict) and spec.get("indent") is False and type(value) is int:
            return UnindentedNumberEditor(config_desc, config, key, spec)
        return original(config_type, config_desc, config, key, value, task)

    cast(_PatchableConfigForm, config_form).config_editor = config_editor
    if original_init is config_form.ConfigContentMixin._init_config_content:
        cast(_FormClass, config_form.ConfigForm)._init_config_content = init_content
    _PATCH_INSTALLED = True
