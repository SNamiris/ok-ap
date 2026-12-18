"""Desktop sign-in, package review and publishing. No workshop code runs in these dialogs."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from time import monotonic

import requests
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.theme import theme
from PySide6.QtCore import QIODevice, QObject, QSaveFile, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QFontDatabase
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
)
from shiboken6 import isValid

from src.core.user_data import COMBAT_DIR, PATROL_DIR, ROUTE_DIR
from src.workshop import package

_WORKERS = ThreadPoolExecutor(max_workers=5, thread_name_prefix="workshop")
_COVERS = ThreadPoolExecutor(max_workers=3, thread_name_prefix="workshop-cover")


class Jobs(QObject):
    """Deliver results on the owning Qt thread, even if a page is replaced while work is pending."""

    done = Signal(int, object, str)

    def __init__(self, parent, on_error):
        super().__init__(parent)
        self.on_error = on_error
        # Resolve translations on the UI thread before dispatching work.
        self.connect_timeout = parent.tr("多次连接创意工坊超时。请检查网络或代理设置后重试。")
        self.read_timeout = parent.tr("等待创意工坊响应超时。请先确认操作结果，避免重复提交。")
        self.connection_error = parent.tr("与创意工坊的连接异常。请检查网络或代理设置。")
        self.callbacks = {}
        self.sequence = 0
        self.done.connect(self._finish, Qt.ConnectionType.QueuedConnection)

    def run(self, operation, success, failure=None, *, cover=False):
        self.sequence += 1
        key = self.sequence
        self.callbacks[key] = (success, failure or self.on_error)

        def deliver(future):
            try:
                value, error = future.result(), ""
            except requests.ConnectTimeout:
                value, error = None, self.connect_timeout
            except requests.ReadTimeout:
                value, error = None, self.read_timeout
            except requests.ConnectionError:
                value, error = None, self.connection_error
            except Exception as exc:
                value, error = None, str(exc) or type(exc).__name__
            if isValid(self):
                # The owning window can close between isValid and emit.
                with suppress(RuntimeError):
                    self.done.emit(key, value, error)

        pool = _COVERS if cover else _WORKERS
        pool.submit(operation).add_done_callback(deliver)

    @Slot(int, object, str)
    def _finish(self, key, result, error):
        success, failure = self.callbacks.pop(key)
        try:
            if error:
                failure(error)
            else:
                success(result)
        except Exception as exc:
            self.on_error(str(exc) or type(exc).__name__)


def plain(text="", role="body"):
    label = Label("", role, word_wrap=True)
    label.setTextFormat(Qt.TextFormat.PlainText)
    label.setText(text)
    return label


def button(text, handler, *, primary=False, icon=None):
    control = Button(text, icon=icon, variant="primary" if primary else "secondary")
    control.clicked.connect(handler)
    return control


class ThemedDialog(QDialog):
    def __init__(self, parent):
        super().__init__(parent)
        self.setObjectName("workshopDialog")
        self._apply_theme()
        theme.changed.connect(self._apply_theme)

    def _apply_theme(self):
        # A separate dialog needs an opaque background even when the main window uses Mica.
        background = theme.color("window").name()
        self.setPalette(theme.palette())
        self.setStyleSheet(theme.stylesheet() + f"\nQDialog#workshopDialog {{ background: {background}; }}")


class ConfirmDialog(ThemedDialog):
    """Keep the dialog background, text and actions on the same kit theme."""

    def __init__(self, parent, title, action):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(22, 20, 22, 18)
        layout.setSpacing(18)
        self.content = QVBoxLayout()
        self.content.setSpacing(10)
        layout.addLayout(self.content, 1)
        actions = QHBoxLayout()
        actions.addStretch()
        self.cancel = button(self.tr("取消"), self.reject)
        self.proceed = button(action, self.accept, primary=True)
        for control in (self.cancel, self.proceed):
            control.setMinimumWidth(88)
            actions.addWidget(control)
        layout.addLayout(actions)
        self.cancel.setDefault(True)
        self.cancel.setFocus()

    def tr(self, sourceText: str, disambiguation: str | None = None, n: int = -1) -> str:
        parent = self.parentWidget()
        return parent.tr(sourceText) if parent is not None else super().tr(sourceText, disambiguation, n)


def confirm(parent, title, message):
    box = ConfirmDialog(parent, title, title)
    if len(message) > 240 or message.count("\n") > 6:
        text = QPlainTextEdit()
        text.setReadOnly(True)
        text.setPlainText(message)
    else:
        text = plain(message)
        text.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
    box.content.addWidget(text)
    try:
        return box.exec() == QDialog.DialogCode.Accepted
    finally:
        box.deleteLater()


class SubmissionDialog(ConfirmDialog):
    def __init__(self, parent, info, size):
        super().__init__(parent, parent.tr("确认投稿"), parent.tr("提交审核"))
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(540, 440)
        manifest = info["manifest"]
        self.content.addWidget(plain(manifest["name"], "title"))
        kind = self.tr("含脚本") if info.get("scripted", True) else self.tr("纯数据")
        summary = [parent.page.kind_name(manifest["type"]), kind, manifest["version"]]
        if parent.work:
            summary.append(f"AP-{parent.work['id']}")
        self.content.addWidget(plain("   ·   ".join(summary), "secondary"))
        self.content.addSpacing(4)
        files = info["files"]
        heading = self.tr("投稿文件（{count} 个）").format(count=len(files))
        self.content.addWidget(plain(f"{heading}    ZIP  {size / 1024:,.1f} KiB", "strong"))
        # Keep the scheduler and manifest visible even on routes with hundreds of segments.
        first = ("meta.py", "manifest.json", "route.json", "patrol.json", "cover.webp", "cover.png")
        ordered = [name for name in first if name in files] + [name for name in files if name not in first]
        self.files = QPlainTextEdit()
        self.files.setReadOnly(True)
        self.files.setAccessibleName(heading)
        self.files.setPlainText("\n".join(ordered))
        self.content.addWidget(self.files, 1)
        self.content.addWidget(plain(self.tr("审核通过后，所有人都可以下载这些文件。请确认其中没有隐私信息。")))


def save_zip(path, data):
    output = QSaveFile(str(path))
    if not output.open(QIODevice.OpenModeFlag.WriteOnly) or output.write(data) != len(data) or not output.commit():
        raise OSError(output.errorString())


def read_archive(path, *, cover=None):
    with Path(path).open("rb") as stream:
        data = stream.read(package.MAX_ARCHIVE + 1)
    if cover is not None:
        data = package.replace_cover(data, cover)
    return data


def _local_works(kind):
    entries = []
    for category, root in (("route", ROUTE_DIR), ("patrol", PATROL_DIR), ("combat", COMBAT_DIR)):
        if kind and category != kind:
            continue
        entry = "meta.py" if category == "combat" else f"{category}.json"
        for path in sorted(root.glob(f"*/{entry}")):
            if path.is_file() and not (path.is_symlink() or path.parent.is_symlink() or path.parent.is_junction()):
                entries.append((category, path.parent))
    return entries


class WorkshopDialog(ThemedDialog):
    def __init__(self, page, title, width=660):
        super().__init__(page)
        self.page = page
        self.client = page.client
        self.setWindowTitle(title)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.resize(width, 480)
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(20, 18, 20, 18)
        self.body.setSpacing(12)
        self.status = plain("", "secondary")
        self.status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.body.addWidget(self.status)
        self.jobs = Jobs(self, self.error)

    def tr(self, sourceText: str, disambiguation: str | None = None, n: int = -1) -> str:
        return self.page.tr(sourceText)

    def open_over(self, parent):
        self.setParent(parent, self.windowFlags())
        self.open()

    def error(self, message):
        self.status.setText(self.tr("操作失败。{error}").format(error=message))


class LoginDialog(WorkshopDialog):
    def __init__(self, page):
        super().__init__(page, page.tr("使用 GitHub 登录"), 420)
        self.resize(420, 260)
        self.device = None
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._poll)
        self.finished.connect(self.timer.stop)
        self.status.setText(self.tr("正在申请登录码…"))
        self.code = plain("", "title")
        self.code.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.body.addWidget(self.code)
        self.open_button = button(self.tr("打开浏览器"), self._open)
        self.open_button.setEnabled(False)
        self.body.addWidget(self.open_button)
        self.body.addStretch()
        self.body.addWidget(button(self.tr("取消"), self.reject))
        self.jobs.run(self.client.device, self._ready)

    def _ready(self, data):
        if not self.isVisible():
            return
        self.device = data
        self.expires = monotonic() + int(data["expires_in"])
        self.timer.setInterval(max(2, int(data["interval"])) * 1000)
        self.code.setText(data["user_code"])
        self.status.setText(self.tr("在浏览器中使用 GitHub 登录，核对下方登录码后授权。"))
        self.open_button.setEnabled(True)
        self._open()
        self.timer.start()

    def _open(self):
        if self.device is None:
            return
        if not QDesktopServices.openUrl(QUrl(self.device["verification_url"])):
            self.status.setText(self.device["verification_url"])

    def _poll(self):
        if self.device is None:
            return
        if monotonic() >= self.expires:
            self.error(self.tr("登录码已过期，请重新登录。"))
            return
        code = self.device["device_code"]
        self.jobs.run(lambda: self.client.poll(code), self._received)

    def _received(self, result):
        if not self.isVisible():
            return
        if result.get("pending"):
            self.timer.start()
            return
        self.client.save_login(result["token"])
        self.page.set_user(result["user"])
        self.page.refresh()
        self.accept()


class SourceDialog(WorkshopDialog):
    chunk_size = 64 * 1024

    def __init__(self, page, info, trust=None):
        scripted = info.get("scripted", True)
        super().__init__(page, page.tr("查看源码") if scripted else page.tr("查看文件"), 810)
        self.resize(810, 650)
        self.sources = info["sources"]
        summary = f"{info['manifest']['name']}   {info['manifest']['version']}"
        if info.get("digest"):
            summary += "\n" + self.tr("本地文件摘要") + "   SHA-256   " + info["digest"]
        else:
            summary += "\nZIP   SHA-256   " + info["sha256"]
        self.status.setText(summary)
        if not scripted:
            self.body.addWidget(plain(self.tr("纯数据作品使用内置策略，无需授权。")))
            self.editor = QPlainTextEdit()
            self.editor.setReadOnly(True)
            self.editor.setPlainText("\n".join(info["files"]))
            self.body.addWidget(self.editor, 1)
            self.body.addWidget(button(self.tr("关闭"), self.reject))
            return
        self.files = ComboBox()
        self.files.addItems(sorted(self.sources, key=lambda path: (path != "meta.py", path)))
        self.body.addWidget(self.files)
        self.editor = QPlainTextEdit()
        self.editor.setReadOnly(True)
        self.editor.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.editor.setFont(QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont))
        self.body.addWidget(self.editor, 1)
        pages = QHBoxLayout()
        self.previous = button(self.tr("上一页"), lambda: self._part(self.part - 1))
        self.next = button(self.tr("下一页"), lambda: self._part(self.part + 1))
        self.position = plain("", "secondary")
        pages.addWidget(self.previous)
        pages.addWidget(self.position)
        pages.addWidget(self.next)
        pages.addStretch()
        self.body.addLayout(pages)
        self.files.currentTextChanged.connect(lambda: self._part(0))
        self._part(0)
        if trust is None or not info.get("digest") or not self.sources:
            self.body.addWidget(button(self.tr("关闭"), self.reject))
            return
        self.body.addWidget(
            plain(self.tr("此作品会在本机执行 Python 代码。请检查源码，仅在信任作者和当前内容时授权。"))
        )
        actions = QHBoxLayout()
        actions.addStretch()
        cancel = button(self.tr("取消"), self.reject)
        cancel.setDefault(True)
        cancel.setFocus()
        actions.addWidget(cancel)
        actions.addWidget(button(self.tr("信任此版本"), self.accept, primary=True))
        self.body.addLayout(actions)
        self.accepted.connect(trust)

    def _part(self, index):
        # Bound the size of each document Qt must lay out on the GUI thread.
        source = self.sources.get(self.files.currentText(), "")
        self.part = index
        start = index * self.chunk_size
        self.editor.setPlainText(source[start : start + self.chunk_size])
        count = max(1, (len(source) + self.chunk_size - 1) // self.chunk_size)
        self.position.setText(f"{index + 1} / {count}")
        for control in (self.previous, self.next, self.position):
            control.setVisible(count > 1)
        self.previous.setEnabled(index > 0)
        self.next.setEnabled(index + 1 < count)


class PublishDialog(WorkshopDialog):
    """One form for exporting locally, submitting a new work and updating an existing work."""

    def __init__(self, page, directory=None, kind=None, work=None):
        super().__init__(page, page.tr("分享作品"))
        self.work = work
        self.generation = 0
        self.source = ComboBox()
        self.source.addItem(self.tr("选择本地作品"), None)
        self.name = QLineEdit()
        self.version = QLineEdit()
        self.version.setPlaceholderText("1.0.0")
        self.tags = QLineEdit()
        self.characters = QLineEdit()
        self.description = QPlainTextEdit()
        self.description.setMaximumHeight(100)
        self.changelog = QPlainTextEdit()
        self.changelog.setMaximumHeight(72)
        self.cover = QLineEdit()
        self.cover.setReadOnly(True)
        self.cover.setPlaceholderText(self.tr("可选。路线和巡游默认生成地图预览。"))
        self.original_cover = work.get("cover_url") if work and not package.has_auto_cover(work["manifest"]) else None
        self.keep_cover = QCheckBox(self.tr("沿用原封面（含 ZIP 投稿）"))
        self.keep_cover.toggled.connect(self._keep_cover_changed)
        self.keep_cover.setChecked(bool(self.original_cover))
        cover_row = QHBoxLayout()
        cover_row.addWidget(self.cover, 1)
        cover_row.addWidget(button(self.tr("选择封面"), self._cover))
        cover_row.addWidget(button(self.tr("清除"), self._clear_cover))
        form = QFormLayout()
        form.addRow(self.tr("本地作品"), self.source)
        form.addRow(self.tr("作品名称"), self.name)
        form.addRow(self.tr("版本"), self.version)
        form.addRow(self.tr("标签（逗号分隔）"), self.tags)
        form.addRow(self.tr("角色类名（逗号分隔）"), self.characters)
        form.addRow(self.tr("作品介绍"), self.description)
        form.addRow(self.tr("更新说明"), self.changelog)
        form.addRow(self.tr("封面"), cover_row)
        if self.original_cover:
            form.addRow("", self.keep_cover)
        self.body.addLayout(form)
        self.body.addWidget(plain(self.tr("提交前请核对文件列表和脚本内容。所有版本都需审核。"), "secondary"))
        actions = QHBoxLayout()
        actions.addWidget(button(self.tr("取消"), self.reject))
        actions.addWidget(button(self.tr("从 ZIP 投稿"), self._submit_zip))
        actions.addStretch()
        self.export = button(self.tr("导出 ZIP"), self._export)
        self.submit = button(self.tr("提交审核"), self._submit, primary=True)
        actions.addWidget(self.export)
        actions.addWidget(self.submit)
        self.body.addLayout(actions)
        self._enable(False)
        self.source.currentIndexChanged.connect(self._source_changed)
        if work:
            self.status.setText(self.tr("发布新版本") + f"  AP-{work['id']}  ·  {work['name']}")

        def list_sources(entries):
            for category, path in entries:
                self.source.addItem(f"{page.kind_name(category)}  ·  {path.name}", (category, path))
                if directory and category == kind and path.absolute() == Path(directory).absolute():
                    self.source.setCurrentIndex(self.source.count() - 1)

        self.jobs.run(lambda: _local_works(work["type"] if work else None), list_sources)

    def _enable(self, enabled):
        self.export.setEnabled(enabled)
        self.submit.setEnabled(enabled)

    def _source_changed(self):
        self.generation += 1
        generation = self.generation
        self._enable(False)
        if not self.source.currentData():
            return
        kind, folder = self.source.currentData()
        if not self.work:
            self.cover.clear()
        self.status.setText(self.tr("正在读取作品…"))

        def fill(manifest):
            if generation != self.generation:
                return
            if self.work:
                characters = manifest.get("requires", {}).get("characters")
                manifest = dict(self.work["manifest"])
                if characters:
                    manifest["requires"] = {"characters": characters}
                major, minor, patch = manifest["version"].split(".")
                self.version.setText(f"{major}.{minor}.{int(patch) + 1}")
                self.status.setText(self.tr("发布新版本") + f"  AP-{self.work['id']}  ·  {self.work['name']}")
            else:
                self.version.setText(manifest.get("version", "1.0.0"))
                self.status.clear()
            self.name.setText(manifest["name"])
            self.tags.setText(", ".join(manifest.get("tags", [])))
            self.characters.setText(", ".join(manifest.get("requires", {}).get("characters", [])))
            self.description.setPlainText(manifest.get("description", ""))
            self.changelog.setPlainText("" if self.work else manifest.get("changelog", ""))
            self._enable(True)

        self.jobs.run(lambda: package.suggest_manifest(folder, kind), fill)

    def _cover(self):
        path, _ = QFileDialog.getOpenFileName(self, self.tr("选择封面"), "", "PNG / WebP (*.png *.webp)")
        if path:
            self.keep_cover.setChecked(False)
            self.cover.setText(path)

    def _clear_cover(self):
        self.keep_cover.setChecked(False)
        self.cover.clear()

    def _keep_cover_changed(self, checked):
        if checked:
            self.cover.clear()
        self.cover.setPlaceholderText(
            self.tr("沿用原封面") if checked else self.tr("可选。路线和巡游默认生成地图预览。")
        )

    def _export(self):
        path, _ = QFileDialog.getSaveFileName(self, self.tr("导出 ZIP"), "work.zip", "ZIP (*.zip)")
        if path:
            self._pack(path)

    def _submit(self):
        if not self.page.user:
            LoginDialog(self.page).open_over(self)
            return
        self._pack(None)

    def _submit_zip(self):
        if not self.page.user:
            LoginDialog(self.page).open_over(self)
            return
        path, _ = QFileDialog.getOpenFileName(self, self.tr("从 ZIP 投稿"), "", "ZIP (*.zip)")
        if path:
            self._pack(None, archive=path)

    def _manifest(self, kind):
        def fields(text):
            return [part.strip() for part in text.replace("，", ",").split(",") if part.strip()]

        return {
            "schema_version": 1,
            "api_version": 1,
            "type": kind,
            "name": self.name.text().strip(),
            "version": self.version.text().strip(),
            "tags": fields(self.tags.text()),
            "requires": {"characters": fields(self.characters.text())},
            "description": self.description.toPlainText().strip(),
            "changelog": self.changelog.toPlainText().strip(),
        }

    def _pack(self, destination, *, archive=None):
        if not archive:
            kind, folder = self.source.currentData()
            manifest = self._manifest(kind)
        cover = self.cover.text() if not archive or self.work else ""
        original = self.original_cover if self.keep_cover.isChecked() else None
        unavailable = self.tr("无法读取原封面。请重试、选择新封面或清除封面。")
        client = self.client

        def build():
            image = None
            if cover:
                with Path(cover).open("rb") as stream:
                    image = stream.read(2 * 1024 * 1024 + 1)
            elif original:
                image = client.cover(original)
                if not image:
                    raise ValueError(unavailable)
            data = read_archive(archive, cover=image) if archive else package.build_package(folder, manifest, image)
            return data, package.inspect_package(data)

        self.setEnabled(False)
        self.status.setText(self.tr("正在打包…"))
        self.jobs.run(build, lambda result: self._packed(destination, *result))

    def error(self, message):
        self.setEnabled(True)
        super().error(message)

    def _packed(self, destination, data, info):
        if destination:
            self.jobs.run(lambda: save_zip(destination, data), lambda _: self._exported(destination))
            return
        if self.work and info["manifest"]["type"] != self.work["type"]:
            self.error(self.tr("新版本的作品类型必须与原作品一致。"))
            return
        self.setEnabled(True)
        self.status.clear()
        preview = SubmissionDialog(self, info, len(data))
        preview.accepted.connect(lambda: self._upload(data))
        preview.open()

    def _upload(self, data):
        self.setEnabled(False)
        self.status.setText(self.tr("正在上传…"))
        path = f"/works/{self.work['id']}/versions" if self.work else "/works"
        self.jobs.run(lambda: self.client.post(path, data), self._submitted)

    def _exported(self, destination):
        self.setEnabled(True)
        self.status.setText(self.tr("已导出到 {path}").format(path=destination))

    def _submitted(self, version):
        code = f"AP-{version['work_id']}"
        QApplication.clipboard().setText(code)
        self.page.show_scope("mine")
        self.page.message(self.tr("已提交审核，分享码 {code} 已复制。").format(code=code))
        self.accept()
