"""Shared controls for the production, route and patrol queues."""

from ok import og
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.icons import icon_file
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.theme import theme
from ok.ui.qt.tasks.config_editors import ConfigEditor
from PySide6.QtCore import QCoreApplication, Qt
from PySide6.QtWidgets import QHBoxLayout, QMenu, QPushButton, QSizePolicy, QVBoxLayout, QWidget


def _tr(text):
    return og.app.tr(text) if og.app is not None else text


def queue_style():
    colors = theme.tokens()
    accent = theme.accent().name()
    arrow = icon_file("chevron-down", colors["text_secondary"], 1.45)
    return f"""
        .QPushButton, QPushButton#queueChoice {{ background: {colors["control"]}; border: 1px solid {colors["border_strong"]}; border-radius: 8px; }}
        .QPushButton:hover, QPushButton#queueChoice:hover {{ background-color: {colors["control_hover"]}; }}
        .QPushButton:focus, QPushButton#queueChoice:focus {{ border-color: {accent}; }}
        .QPushButton:disabled, QPushButton#queueChoice:disabled {{ color: {colors["text_disabled"]}; border-color: {colors["border"]}; background: transparent; }}
        QPushButton#queueChoice {{ text-align: left; padding: 0 8px;
            background-image: url("{arrow}"); background-position: right center; background-repeat: no-repeat; background-origin: content; }}
        QMenu {{ menu-scrollable: 1; }}
    """


def _popup(button, menu):
    menu.aboutToHide.connect(menu.deleteLater)
    menu.popup(button.mapToGlobal(button.rect().bottomLeft()))
    return menu


class QueueActions(QHBoxLayout):
    """Keep the common actions inline, creating the overflow button only on narrow rows."""

    def __init__(self, move):
        super().__init__()
        self.setContentsMargins(0, 0, 0, 0)
        self.setSpacing(4)
        self.more = None
        self.buttons = []
        for symbol, label, offset in (("↑", "上移", -1), ("↓", "下移", 1), ("×", "移除", 0)):
            button = QPushButton(symbol)
            button.setFixedSize(30, 30)
            button.setToolTip(_tr(label))
            button.clicked.connect(lambda checked=False, step=offset: move(step))
            self.addWidget(button)
            self.buttons.append(button)

    def show_menu(self):
        anchor = self.more or self.buttons[-1]
        menu = QMenu(anchor)
        for button in self.buttons:
            menu.addAction(button.toolTip(), button.click).setEnabled(button.isEnabled())
        return _popup(anchor, menu)

    def set_compact(self, compact):
        if compact and self.more is None:
            self.more = QPushButton("⋯")
            self.more.setFixedSize(30, 30)
            self.more.setToolTip(QCoreApplication.translate("TasksPage", "More actions"))
            self.more.clicked.connect(self.show_menu)
            self.addWidget(self.more)
            self.more.setEnabled(self.buttons[-1].isEnabled())
        if self.more is not None:
            self.more.setVisible(compact)
            for button in self.buttons:
                button.setVisible(not compact)

    def refresh(self, name, index, count, editable=True, *, removable=True):
        enabled = (index > 0, index + 1 < count, removable)
        for button, allowed in zip(self.buttons, enabled, strict=True):
            button.setAccessibleName(f"{button.toolTip()} · {name}")
            button.setEnabled(editable and allowed)
        if self.more is not None:
            self.more.setEnabled(editable and any(enabled))


class QueueChoice(QPushButton):
    """Rows share their choices and create actions only while the popup is open."""

    def __init__(self, choices, key, placeholder, select, *, before_open=None, empty_message=""):
        super().__init__()
        self.setObjectName("queueChoice")
        self.setFixedHeight(36)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMinimumWidth(1)
        self.placeholder = placeholder
        self.empty_message = empty_message
        self._select = select
        self._before_open = before_open
        self.set_choices(choices, key)
        self.clicked.connect(self.show_menu)

    def show_menu(self):
        if self._before_open:
            self._before_open()
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        metrics = menu.fontMetrics()
        for key, name in self.choices.items():
            label = metrics.elidedText(name, Qt.TextElideMode.ElideRight, 460)
            action = menu.addAction(label.replace("&", "&&"))
            action.setToolTip(name)
            action.setData(key)
            action.setCheckable(True)
            action.setChecked(key == self.key)
        if self.unavailable:
            menu.addAction(self.unavailable).setEnabled(False)
        if not self.choices and self.empty_message:
            menu.addAction(self.empty_message).setEnabled(False)
        menu.triggered.connect(lambda action: self._select(action.data()))
        return _popup(self, menu)

    def set_choices(self, choices, key, *, unavailable=""):
        self.choices = choices
        self.unavailable = unavailable
        self.select(key)

    def select(self, key):
        self.key = key if isinstance(key, str) and key in self.choices else None
        if self.key is not None:
            self.unavailable = ""
        self.label = self.choices.get(self.key, self.unavailable or self.placeholder)
        self.setToolTip(self.label if self.choices or self.unavailable else self.empty_message or self.label)
        self.setAccessibleName(self.label)
        self._fit_text()

    def _fit_text(self):
        text = self.fontMetrics().elidedText(self.label, Qt.TextElideMode.ElideRight, max(0, self.width() - 44))
        self.setText(text.replace("&", "&&"))

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._fit_text()


class QueueOptionEditor(ConfigEditor):
    """A single config option using the same on-demand menu as the queue rows."""

    def __init__(self, description, config, key, options, *, placeholder="", empty_message="", before_open=None):
        panel = QWidget()
        self.column = QVBoxLayout(panel)
        self.column.setContentsMargins(0, 0, 0, 0)
        self.column.setSpacing(6)
        self.choice = QueueChoice(
            {option: _tr(option) for option in options},
            config.get(key),
            placeholder,
            self._select,
            before_open=before_open,
            empty_message=empty_message,
        )
        self.column.addWidget(self.choice)
        super().__init__(description, config, key, panel)
        self._apply_theme()
        theme.changed.connect(self._apply_theme)

    def _apply_theme(self):
        self.setStyleSheet(queue_style())

    def _select(self, value):
        self.choice.select(value)
        self.update_config(value)

    def update_value(self):
        self.choice.select(self.config.get(self.key))


class QueueEditor(ConfigEditor):
    """Full-width queue layout with a common toolbar and status message."""

    def __init__(self, description, config, key, *, add_text, variant="secondary"):
        super().__init__(description, config, key)
        root = self._row_layout
        text = root.itemAt(0)
        assert text is not None
        column = text.layout()
        assert isinstance(column, QVBoxLayout)
        root.removeItem(self._control_box)
        # SettingRow computes height at the full column width, including wrapped descriptions.
        self.description_label.setMaximumWidth(self.maximumWidth())
        column.setSpacing(7)
        self.rows = QVBoxLayout()
        self.rows.setSpacing(6)
        actions = QHBoxLayout()
        self.add_button = Button(add_text, variant=variant)
        actions.addWidget(self.add_button)
        self.save_button = Button(_tr("保存方案"))
        self.save_button.clicked.connect(lambda: self._choose_plan(saving=True))
        actions.addWidget(self.save_button)
        self.load_button = Button(_tr("读取方案"))
        self.load_button.clicked.connect(lambda: self._choose_plan(saving=False))
        actions.addWidget(self.load_button)
        actions.addStretch()
        self.message = Label("", "secondary", word_wrap=True)
        self.message.setTextFormat(Qt.TextFormat.PlainText)
        column.addLayout(self.rows)
        column.addLayout(actions)
        column.addWidget(self.message)
        self.message.hide()
        self._apply_theme()
        theme.changed.connect(self._apply_theme)

    def _apply_theme(self):
        self.setStyleSheet(queue_style())

    def _show_message(self, text):
        self.message.setText(text)
        self.message.show()

    def _choose_plan(self, *, saving):
        raise NotImplementedError
