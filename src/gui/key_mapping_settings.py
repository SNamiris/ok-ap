"""在设置页用局部 Qt 键盘事件录入单键，不安装全局键盘钩子。"""

from ok import og
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import Card
from ok.ui.qt.kit.labels import Label
from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QKeyEvent, QKeySequence
from PySide6.QtWidgets import QGridLayout, QSizePolicy, QVBoxLayout, QWidget

from src.interaction.key_mapping import KEYS, SIDE_VKS, key_mapping, normalize_key

_BY_VK = {vk: name for name, (_, _, vk) in KEYS.items() if name not in SIDE_VKS}
_BY_VK.update({vk: name for name, vk in SIDE_VKS.items()})


def captured_key(event: QKeyEvent) -> str | None:
    vk, scan = event.nativeVirtualKey(), event.nativeScanCode()
    if vk == 16:
        return "rshift" if scan == 0x36 else "shift"
    if vk in (17, 18):
        return ("r" if scan > 0xFF else "") + ("ctrl" if vk == 17 else "alt")
    if vk:
        return _BY_VK.get(vk)
    # Qt 合成事件或没有 Windows 虚拟键的平台。
    key = Qt.Key(event.key())
    name = normalize_key((key.name or "").removeprefix("Key_"))
    if name not in KEYS:
        name = normalize_key(QKeySequence(event.key()).toString())
    if event.modifiers() & Qt.KeyboardModifier.KeypadModifier and "num" + name in KEYS:
        return "num" + name
    return name if name in KEYS else None


def display_key(name: str) -> str:
    if len(name) == 1:
        return name.upper()
    if name in SIDE_VKS:
        right = name.startswith("r")
        return ("R " if right else "L ") + name.removeprefix("r").title()
    return KEYS[name][1].removeprefix("Arrow")


class KeyButton(Button):
    captured = Signal(str)

    def __init__(self, title, prompt, key):
        super().__init__()
        self.setAccessibleName(title)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.prompt = prompt
        self.key = key
        self.listening = False
        self.clicked.connect(self.toggle_capture)
        self.finish()

    def toggle_capture(self):
        if self.listening:
            self.finish()
            return
        self.setFocus()
        self.listening = True
        self.set_variant("primary")
        self.setText(self.prompt)

    def finish(self):
        self.listening = False
        self.set_variant("secondary")
        self.setText(display_key(self.key) if self.key else "—")

    def focusOutEvent(self, event):
        self.finish()
        super().focusOutEvent(event)

    def event(self, event):
        # 在 QWidget 的焦点切换和快捷键处理前接收 Tab、Esc、空格等键。
        if event.type() == QEvent.Type.KeyPress and event.isAutoRepeat():
            return True
        if getattr(self, "listening", False):
            if event.type() == QEvent.Type.ShortcutOverride:
                event.accept()
                return True
            if event.type() == QEvent.Type.KeyPress:
                self.captured.emit(captured_key(event) or "")
                return True
        return super().event(event)


class KeyMappingSettings(QWidget):
    def tr(self, sourceText: str, disambiguation: str | None = None, n: int = -1) -> str:
        return og.app.tr(sourceText) if og.app is not None else sourceText

    def __init__(self):
        super().__init__()
        self.title = self.tr("按键映射")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.addWidget(Label(self.title, "subtitle"))
        card = Card(look="inset")
        layout.addWidget(card)
        body = QVBoxLayout(card)
        body.setContentsMargins(18, 14, 18, 14)
        body.setSpacing(12)
        body.addWidget(
            Label(
                self.tr(
                    "添加映射后，依次按下程序默认键和游戏中的实际键。例如将 F 改为 G，就先按 F，再按 G。"
                    "点击已有按键可重新录入，修改自动保存。请避开启动和停止等全局快捷键。"
                ),
                "secondary",
                word_wrap=True,
            )
        )
        self.grid = QGridLayout()
        self.grid.setColumnStretch(0, 1)
        self.grid.setColumnStretch(2, 1)
        self.grid.setSpacing(8)
        body.addLayout(self.grid)
        self.source_title = self.tr("程序按键")
        self.target_title = self.tr("实际按键")
        self.grid.addWidget(Label(self.source_title, "strong"), 0, 0, Qt.AlignmentFlag.AlignCenter)
        self.grid.addWidget(Label(self.target_title, "strong"), 0, 2, Qt.AlignmentFlag.AlignCenter)
        self.error = Label("", word_wrap=True)
        self.error.hide()
        body.addWidget(self.error)
        self.add_button = Button(self.tr("添加映射"), variant="primary")
        self.add_button.clicked.connect(lambda: self.add_row())
        body.addWidget(self.add_button, 0, Qt.AlignmentFlag.AlignLeft)
        for source, target in key_mapping.bindings().items():
            self.add_row(source, target)

    def show_error(self, message=""):
        self.error.setText(message)
        self.error.setVisible(bool(message))

    def save(self, bindings):
        try:
            key_mapping.save(bindings)
        except OSError as exc:
            self.show_error(self.tr("无法保存按键映射。") + " " + str(exc))
            return False
        self.show_error()
        return True

    def add_row(self, source="", target=""):
        self.show_error()
        prompt = self.tr("请按键")
        left = KeyButton(self.source_title, prompt, source)
        right = KeyButton(self.target_title, prompt, target)
        remove = Button(self.tr("删除"), variant="subtle")
        widgets = (left, Label("→"), right, remove)
        row = self.grid.rowCount()
        for col, widget in enumerate(widgets):
            self.grid.addWidget(widget, row, col)

        def record(button, name):
            if not name:
                self.show_error(self.tr("暂不支持这个键，请按其他键。"))
                return
            bindings = key_mapping.bindings()
            editing = bool(left.key and right.key)
            if editing:
                bindings.pop(left.key)
            new_source = name if button is left else left.key
            new_target = name if button is right else right.key
            if new_source in bindings:
                self.show_error(self.tr("这个程序按键已有映射，请修改对应行。"))
                return
            if new_source == new_target:
                self.show_error(self.tr("请按不同的键。要恢复默认按键，请删除这一行。"))
                return
            self.show_error()
            if new_source and new_target:
                bindings[new_source] = new_target
                if not self.save(bindings):
                    return
                if not editing:
                    self.add_button.setEnabled(True)
            button.key = name
            button.finish()
            if not new_source or not new_target:
                (right if new_source else left).toggle_capture()

        def delete():
            if left.key and right.key:
                bindings = key_mapping.bindings()
                del bindings[left.key]
                if not self.save(bindings):
                    return
            else:
                self.add_button.setEnabled(True)
            self.show_error()
            for widget in widgets:
                self.grid.removeWidget(widget)
                widget.deleteLater()

        left.captured.connect(lambda name: record(left, name))
        right.captured.connect(lambda name: record(right, name))
        remove.clicked.connect(delete)
        if not source:
            self.add_button.setEnabled(False)
            left.toggle_capture()
