from collections import Counter, defaultdict

from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import Card
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.widget.CustomTab import CustomTab
from PySide6.QtCore import QSignalBlocker, Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QGridLayout, QHBoxLayout, QStyle, QVBoxLayout

from src.combat import registry
from src.combat.team_manager import team_manager
from src.gui.character_tab import portrait_pixmap


class CombatTab(CustomTab):
    name = "战斗方案"
    icon = "gear"
    add_after_default_tabs = False

    def __init__(self, manager=team_manager):
        super().__init__()
        self.manager = manager
        self.active_key = None

        header = QHBoxLayout()
        header.addWidget(Label(self.tr("战斗方案"), "subtitle"))
        self.selector = ComboBox()
        self.selector.setAccessibleName(self.tr("战斗方案"))
        self.selector.currentIndexChanged.connect(self._select)
        header.addWidget(self.selector, 1)
        refresh = Button(self.tr("刷新"))
        refresh.clicked.connect(self.refresh)
        header.addWidget(refresh)
        self.share = Button(self.tr("分享"))
        self.share.setEnabled(False)
        self.share.clicked.connect(self._share)
        header.addWidget(self.share)
        folder = Button(self.tr("打开方案目录"))
        folder.clicked.connect(self._open_folder)
        header.addWidget(folder)
        settings = QVBoxLayout()
        settings.setSpacing(8)
        settings.addLayout(header)
        settings.addWidget(
            Label(self.tr("自动战斗、委托每日和刷闪共用此方案，切换后从下一场战斗生效。"), "secondary", word_wrap=True)
        )
        settings.addWidget(
            Label(self.tr("查看所选方案和入战时会执行其 meta.py，请只选择可信方案。"), "secondary", word_wrap=True)
        )
        self.addLayout(settings)
        self.error = Label(word_wrap=True)
        self.error.setTextFormat(Qt.TextFormat.PlainText)
        self.error.hide()
        self.add_widget(self.error)
        requirements = QVBoxLayout()
        requirements.setSpacing(12)
        requirements.addWidget(Label(self.tr("所需角色"), "subtitle"))
        self.characters = QVBoxLayout()
        self.characters.setSpacing(8)
        requirements.addLayout(self.characters)
        self.warning = Label(self.tr("缺少可用的头像模板。请在「角色管理」中截图并绑定对应角色。"), word_wrap=True)
        self.warning.hide()
        requirements.addWidget(self.warning)
        self.addLayout(requirements)
        self.vBoxLayout.addStretch()

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh()

    def _error(self, text):
        self.error.setText(text)
        self.error.show()

    def _share(self):
        from src.gui.workshop_tab import share_work

        if not self.active_key:
            return
        share_work(self, registry.COMBAT_DIR / self.active_key, "combat")

    def _open_folder(self):
        try:
            registry.COMBAT_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._error(f"{self.tr('无法打开方案目录。')} {exc}")
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(registry.COMBAT_DIR.resolve()))):
            self._error(self.tr("无法打开方案目录。"))

    def refresh(self):
        self._clear_characters()
        self.error.hide()
        self.active_key = None
        self.share.setEnabled(False)
        with QSignalBlocker(self.selector):
            self.selector.clear()
            try:
                labels = registry.plan_labels()
                labels[""] = self.tr(labels[""])
                counts = Counter(labels.values())
                for key, name in labels.items():
                    self.selector.addItem(f"{name} ({key})" if key and counts[name] > 1 else name, key)
                self.active_key = registry.selected_plan()
                self.share.setEnabled(bool(self.active_key))
                self.selector.setCurrentIndex(self.selector.findData(self.active_key))
                self._show_plan(self.active_key, save=False)
            except Exception as exc:
                self.selector.setCurrentIndex(self.selector.findData(self.active_key))
                self._error(self.tr("加载战斗方案失败。{error}").format(error=exc))

    def _select(self):
        key = self.selector.currentData()
        if key is None:
            return
        try:
            self._show_plan(key, save=True)
        except Exception as exc:
            with QSignalBlocker(self.selector):
                self.selector.setCurrentIndex(self.selector.findData(self.active_key))
            self._error(self.tr("切换战斗方案失败。{error}").format(error=exc))

    def _show_plan(self, key, *, save):
        with registry.load_plan(key) as meta:
            _, required = registry.validate_meta(meta, self.manager.factory)
        if save:
            registry.select_plan(key)
            self.active_key = key
            self.share.setEnabled(bool(key))
        self.error.hide()
        self._clear_characters()
        if not required:
            self.characters.addWidget(Label(self.tr("此方案不限角色。"), "secondary"))
            return
        portraits = defaultdict(list)
        try:
            for template in self.manager.store.templates():
                if template.image is not None:
                    portraits[template.char_name].append(template.image)
        except (OSError, ValueError) as exc:
            self._error(self.tr("读写角色模板失败。{error}").format(error=exc))
            return
        for name in required:
            self._add_character(name, portraits[name])
        self.warning.setVisible(any(not portraits[name] for name in required))

    def _clear_characters(self):
        self.warning.hide()
        while self.characters.count():
            item = self.characters.takeAt(0)
            widget = item.widget() if item is not None else None
            if widget is not None:
                widget.hide()
                widget.deleteLater()

    def _add_character(self, name, images):
        card = Card()
        row = QHBoxLayout(card)
        row.setContentsMargins(14, 10, 18, 10)
        row.setSpacing(12)
        if images:
            previews = QGridLayout()
            previews.setSpacing(4)
            for index, image in enumerate(images):
                preview = Label()
                preview.setFixedSize(48, 48)
                preview.setPixmap(
                    portrait_pixmap(image).scaled(
                        preview.size(),
                        Qt.AspectRatioMode.KeepAspectRatio,
                        Qt.TransformationMode.SmoothTransformation,
                    )
                )
                previews.addWidget(preview, index // 4, index % 4)
            row.addLayout(previews)
            status = self.tr("已绑定头像模板")
        else:
            preview = Label()
            preview.setFixedSize(48, 48)
            preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
            icon = self.style().standardIcon(QStyle.StandardPixmap.SP_MessageBoxWarning)
            preview.setPixmap(icon.pixmap(24, 24))
            row.addWidget(preview)
            status = self.tr("缺少头像模板")
        title = Label(self.tr(self.manager.factory.display_msgid(name)), "strong")
        title.setTextFormat(Qt.TextFormat.PlainText)
        row.addWidget(title, 1)
        row.addWidget(Label(status, "secondary"))
        self.characters.addWidget(card)
