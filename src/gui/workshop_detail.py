"""Version history, static source inspection and community actions for one work."""

import hashlib

from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.tabs import TabStrip
from PySide6.QtCore import QBuffer, QIODevice, QSignalBlocker, QSize, Qt, QUrl
from PySide6.QtGui import QDesktopServices, QImageReader, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)
from shiboken6 import isValid

from src.gui.workshop_dialogs import (
    LoginDialog,
    PublishDialog,
    SourceDialog,
    WorkshopDialog,
    button,
    confirm,
    plain,
    save_zip,
)
from src.workshop import package


def thumbnail(jobs, client, url, label, *, cached=None):
    """Decode only bounded raster images off the GUI thread. A missing cover does not block browsing."""
    size = label.size()
    label.setAlignment(Qt.AlignmentFlag.AlignCenter)
    label.setProperty("cover", url)

    def decode():
        if not isValid(label):
            return None
        data = cached if cached is not None else client.cover(url)
        if data.startswith(b"\x89PNG\r\n\x1a\n"):
            image_format = b"png"
        elif data.startswith(b"RIFF") and data[8:12] == b"WEBP":
            image_format = b"webp"
        else:
            return None
        buffer = QBuffer()
        buffer.setData(data)
        buffer.open(QIODevice.OpenModeFlag.ReadOnly)
        reader = QImageReader(buffer, image_format)
        reader.setAutoDetectImageFormat(False)
        dimensions = reader.size()
        if not dimensions.isValid():
            return None
        if dimensions.width() * dimensions.height() > 16_777_216:
            return None
        reader.setScaledSize(dimensions.scaled(size, Qt.AspectRatioMode.KeepAspectRatio))
        return reader.read()

    def show(image):
        if image and not image.isNull() and isValid(label) and label.property("cover") == url:
            label.setPixmap(QPixmap.fromImage(image))

    jobs.run(decode, show, lambda _: None, cover=True)


class DetailDialog(WorkshopDialog):
    def __init__(self, page, work):
        super().__init__(page, page.tr("作品详情"), 770)
        self.resize(770, 640)
        self.work = work
        self.base = f"/works/{work['id']}"
        self.comment_page = 1
        self.comments_generation = 0
        self.reactions = {}
        self.list_changed = False
        self.finished.connect(self._refresh_changed_list)
        header = QHBoxLayout()
        header.addWidget(plain(work["name"], "subtitle"), 1)
        header.addWidget(button(self.tr("复制分享码"), self._copy))
        header.addWidget(
            button(self.tr("打开网页"), lambda: QDesktopServices.openUrl(QUrl(self.client.origin + f"/w/{work['id']}")))
        )
        self.body.addLayout(header)
        self.stats = plain("", "secondary")
        self.body.addWidget(self.stats)
        strip = TabStrip()
        strip.add_tab("versions", self.tr("作品与版本历史"))
        strip.add_tab("comments", self.tr("评论"))
        strip.set_current("versions")
        self.body.addWidget(strip)
        tabs = QStackedWidget()
        strip.current_changed.connect(lambda key: tabs.setCurrentIndex(int(key == "comments")))
        self.body.addWidget(tabs, 1)
        version_page = QWidget()
        versions = QVBoxLayout(version_page)
        tabs.addWidget(version_page)
        self.version = ComboBox()
        self.version.currentIndexChanged.connect(self._version_changed)
        versions.addWidget(self.version)
        preview = QHBoxLayout()
        self.cover = plain()
        self.cover.setFixedSize(QSize(230, 170))
        self.cover.hide()
        preview.addWidget(self.cover, 0, Qt.AlignmentFlag.AlignTop)
        self.description = QPlainTextEdit()
        self.description.setReadOnly(True)
        preview.addWidget(self.description, 1)
        versions.addLayout(preview, 1)
        actions = QHBoxLayout()
        self.package_kind = plain("", "secondary")
        actions.addWidget(self.package_kind)
        self.source = button(self.tr("查看文件"), self._source)
        self.save = button(self.tr("下载 ZIP"), self._save)
        self.install = button(self.tr("安装"), self._install, primary=True)
        actions.addStretch()
        for action in (self.source, self.save, self.install):
            action.setEnabled(False)
            actions.addWidget(action)
        versions.addLayout(actions)
        comments_page = QWidget()
        tabs.addWidget(comments_page)
        self._build_comments(QVBoxLayout(comments_page))
        tabs.currentChanged.connect(lambda index: self._load_comments() if index == 1 else None)
        actions = QHBoxLayout()
        for key in ("liked", "favorited", "subscribed"):
            control = button("", lambda checked=False, field=key: self._react(field))
            actions.addWidget(control)
            self.reactions[key] = control
        self.rating = ComboBox()
        self.rating.addItem(self.tr("评分"), 0)
        for score in range(1, 6):
            self.rating.addItem("★" * score, score)
        self.rating.activated.connect(self._rate)
        actions.addWidget(self.rating)
        actions.addStretch()
        actions.addWidget(button(self.tr("举报作品"), lambda: self._report(None)))
        self.body.addLayout(actions)
        self.author_actions = QWidget()
        actions = QHBoxLayout(self.author_actions)
        actions.setContentsMargins(0, 0, 0, 0)
        actions.addStretch()
        actions.addWidget(button(self.tr("发布新版本"), self._publish))
        actions.addWidget(button(self.tr("下架作品"), self._withdraw))
        self.body.addWidget(self.author_actions)
        self._update_actions()
        self.jobs.run(lambda: self.client.get(self.base + "/versions"), self._versions)

    def _copy(self):
        code = f"AP-{self.work['id']}"
        QApplication.clipboard().setText(code)
        self.status.setText(self.tr("已复制分享码 {code}").format(code=code))

    def _versions(self, result):
        with QSignalBlocker(self.version):
            self.version.clear()
            for version in result["items"]:
                status = self.page.status_names.get(version["status"], version["status"])
                self.version.addItem(f"{version['version']}   ·   {status}   ·   {version['created_at'][:10]}", version)
                if version["id"] == self.work["version_id"]:
                    self.version.setCurrentIndex(self.version.count() - 1)
                    if version.get("cover_url"):
                        self.work = {**self.work, "cover_url": version["cover_url"]}
        self._version_changed()

    def _version_changed(self):
        # The online manifest alone cannot prove that an archive has no scripts.
        self.package_kind.clear()
        self.source.setText(self.tr("查看文件"))
        version = self.version.currentData()
        if not version:
            return
        manifest = version["manifest"]
        fields = [
            manifest["name"],
            "   ".join("#" + tag for tag in manifest.get("tags", [])),
            manifest.get("description", ""),
        ]
        chars = manifest.get("requires", {}).get("characters", [])
        route = manifest.get("route")
        if isinstance(route, dict) and "waypoint_name" in route:
            subroutes = route.get("subroutes")
            if isinstance(subroutes, list) and len(subroutes) > 1:
                fields.append(
                    f"{route.get('area_name', '')}  ·  " + self.tr("{count} 条子路线").format(count=len(subroutes))
                )
                fields.append(
                    self.tr("{segments} 段，约 {distance} 米").format(
                        segments=route.get("segments", "–"), distance=route.get("length_m", "–")
                    )
                )
                if route.get("flying"):
                    fields.append(self.tr("包含飞行路段"))
                lines = []
                for idx, sub in enumerate(subroutes, 1):
                    if not isinstance(sub, dict):
                        continue
                    title = sub.get("name") or sub.get("waypoint_name") or ""
                    area_name = sub.get("area_name") or ""
                    wp_name = sub.get("waypoint_name") or ""
                    header = f"{idx}. {title}" if title else f"{idx}."
                    loc = (
                        f"{area_name} · {wp_name}"
                        if area_name and wp_name and wp_name != title
                        else (area_name or wp_name)
                    )
                    if loc:
                        header += f"（{loc}）"
                    lines.append(
                        header
                        + "  "
                        + self.tr("{segments} 段，约 {distance} 米").format(
                            segments=sub.get("segments", "–"), distance=sub.get("length_m", "–")
                        )
                    )
                if lines:
                    fields.append(self.tr("子路线列表") + "\n" + "\n".join(lines))
            else:
                fields.append(f"{route.get('area_name', '')}  ·  {route['waypoint_name']}")
                fields.append(
                    self.tr("{segments} 段，约 {distance} 米").format(
                        segments=route.get("segments", "–"), distance=route.get("length_m", "–")
                    )
                )
                if route.get("flying"):
                    fields.append(self.tr("包含飞行路段"))
        if chars:
            fields.append(self.tr("所需角色") + "   " + ", ".join(chars))
        if manifest.get("changelog"):
            fields.append(self.tr("更新说明") + "\n" + manifest["changelog"])
        if version.get("reason"):
            fields.append(self.tr("审核说明") + "\n" + version["reason"])
        fields.append(f"{version['file_size'] / 1024:.1f} KiB\nSHA-256   {version['sha256']}")
        self.description.setPlainText("\n\n".join(field for field in fields if field))
        url = version.get("cover_url")
        self.cover.clear()
        self.cover.setProperty("cover", url)
        self.cover.setVisible(bool(url))
        if url:
            thumbnail(self.jobs, self.client, url, self.cover)
        published = version["status"] == "published" and self.work["status"] != "disabled"
        self.source.setEnabled(True)
        self.install.setEnabled(published)
        self.save.setEnabled(published)

    def _source(self):
        version = self.version.currentData()

        def inspect():
            data = self.client.source_archive(version["id"])
            if hashlib.sha256(data).hexdigest() != version["sha256"]:
                raise ValueError("Source archive SHA-256 mismatch")
            return package.inspect_package(data)

        def show(info):
            if self.version.currentData() != version:
                return
            scripted = info["scripted"]
            self.package_kind.setText(self.tr("含脚本") if scripted else self.tr("纯数据"))
            self.source.setText(self.tr("查看源码") if scripted else self.tr("查看文件"))
            SourceDialog(self.page, info).open_over(self)

        self.jobs.run(inspect, show)

    def _save(self):
        version = self.version.currentData()
        work_id = self.work["id"]
        path, _ = QFileDialog.getSaveFileName(
            self, self.tr("下载 ZIP"), f"AP-{work_id}-{version['version']}.zip", "ZIP (*.zip)"
        )
        if path:
            self.jobs.run(
                lambda: save_zip(path, self.client.download(work_id, version["id"])[0]),
                lambda _: self.status.setText(self.tr("已导出到 {path}").format(path=path)),
            )

    def _install(self):
        self.page.download(self.work["id"], self.version.currentData()["id"], self)

    def _publish(self):
        dialog = PublishDialog(self.page, work=self.work)
        dialog.accepted.connect(self.accept)
        dialog.open_over(self)

    def _withdraw(self):
        title = self.tr("下架作品")
        if confirm(self, title, self.tr("下架后无法下载，已安装的版本也会在同步后停用。")):
            self.jobs.run(lambda: self.client.post(self.base + "/withdraw"), self._withdrawn)

    def _withdrawn(self, _):
        self.page.refresh()
        self.accept()

    def _authenticated(self):
        if self.page.user:
            return True
        login = LoginDialog(self.page)
        login.accepted.connect(self._reload)
        login.open_over(self)
        return False

    def _reload(self):
        def update(work):
            self.work.update(work)
            self._update_actions()

        self.jobs.run(lambda: self.client.get(self.base), update)

    def _update_actions(self):
        work = self.work
        self.stats.setText(
            f"{self.page.kind_name(work['type'])}  ·  @{work['author']}  ·  AP-{work['id']}"
            f"  ·  ↓ {work['downloads']}   ♥ {work['likes']}   ★ {work['rating'] or '–'}"
            f" ({work['ratings']})"
        )
        self.reactions["liked"].setText(self.tr("取消点赞") if self.work["liked"] else self.tr("点赞"))
        self.reactions["favorited"].setText(self.tr("取消收藏") if self.work["favorited"] else self.tr("收藏"))
        self.reactions["subscribed"].setText(self.tr("取消订阅") if self.work["subscribed"] else self.tr("订阅"))
        self.rating.setCurrentIndex(self.work["my_rating"] or 0)
        self.author_actions.setVisible(bool(self.page.user and self.page.user["id"] == self.work["author_id"]))

    def _react(self, key):
        if self._authenticated():
            path = {"liked": "like", "favorited": "favorite", "subscribed": "subscribe"}[key]
            enabled = not self.work[key]

            def changed(result):
                if not isinstance(result, dict) or not result.get("reaction"):
                    if key == "liked" and self.work[key] != enabled:
                        self.work["likes"] += 1 if enabled else -1
                    self.work[key] = enabled
                self._reaction_changed(result)

            self.jobs.run(lambda: self.client.post(self.base + "/" + path, {"enabled": enabled}), changed)

    def _rate(self, score):
        if score and self._authenticated():
            self.jobs.run(
                lambda: self.client.post(self.base + "/rating", {"rating": score}),
                self._rated,
                lambda error: (self._update_actions(), self.error(error)),
            )
        else:
            self._update_actions()

    def _rated(self, result):
        if not isinstance(result, dict) or not result.get("reaction"):
            self._reload()
        self._reaction_changed(result)

    def _reaction_changed(self, result):
        if isinstance(result, dict) and result.get("reaction"):
            self.work.update(result["reaction"])
        self._update_actions()
        self.list_changed = True
        if not self.isVisible():
            self._refresh_changed_list()

    def _refresh_changed_list(self):
        # Coalesce interactions while the modal is open. They do not change installed versions.
        if self.list_changed and isValid(self.page):
            self.list_changed = False
            self.page.refresh_catalog()

    def _build_comments(self, layout):
        self.comments = QListWidget()
        self.comments.setWordWrap(True)
        layout.addWidget(self.comments, 1)
        row = QHBoxLayout()
        self.older = button(self.tr("下一页"), lambda: self._move_comments(1))
        self.newer = button(self.tr("上一页"), lambda: self._move_comments(-1))
        row.addWidget(self.newer)
        row.addWidget(self.older)
        row.addStretch()
        row.addWidget(button(self.tr("举报评论"), self._report_comment))
        self.delete = button(self.tr("删除评论"), self._delete)
        row.addWidget(self.delete)
        self.comments.currentItemChanged.connect(self._selection)
        self._selection(None)
        layout.addLayout(row)
        row = QHBoxLayout()
        self.comment = QLineEdit()
        self.comment.setMaxLength(1000)
        self.comment.setPlaceholderText(self.tr("写评论"))
        row.addWidget(self.comment, 1)
        row.addWidget(button(self.tr("发表评论"), self._post_comment))
        layout.addLayout(row)

    def _selection(self, item):
        user = self.page.user
        self.delete.setEnabled(
            bool(item and user and (user["admin"] or user["id"] == item.data(Qt.ItemDataRole.UserRole)["author_id"]))
        )

    def _move_comments(self, delta):
        self.comment_page += delta
        self._load_comments()

    def _load_comments(self):
        self.comments_generation += 1
        generation = self.comments_generation
        page = self.comment_page
        self.older.setEnabled(False)
        self.newer.setEnabled(page > 1)

        def render(result):
            if generation != self.comments_generation:
                return
            self.comments.clear()
            for comment in result["items"]:
                item = QListWidgetItem(f"@{comment['author']}   ·   {comment['created_at'][:10]}\n{comment['body']}")
                item.setData(Qt.ItemDataRole.UserRole, comment)
                self.comments.addItem(item)
            self.older.setEnabled(page * result["limit"] < result["total"])

        self.jobs.run(lambda: self.client.get(self.base + "/comments", page=page), render)

    def _post_comment(self):
        text = self.comment.text().strip()
        if text and self._authenticated():

            def posted(_):
                self.comment.clear()
                self.comment_page = 1
                self._load_comments()

            self.jobs.run(lambda: self.client.post(self.base + "/comments", {"body": text}), posted)

    def _delete(self):
        item = self.comments.currentItem()
        if item and confirm(self, self.tr("删除评论"), item.text()):
            comment_id = item.data(Qt.ItemDataRole.UserRole)["id"]
            self.jobs.run(lambda: self.client.delete_comment(comment_id), lambda _: self._load_comments())

    def _report_comment(self):
        item = self.comments.currentItem()
        if item:
            self._report(item.data(Qt.ItemDataRole.UserRole)["id"])

    def _report(self, comment_id):
        if not self._authenticated():
            return
        reason, ok = QInputDialog.getMultiLineText(self, self.tr("举报"), self.tr("举报原因"))
        if ok and reason.strip():
            body = {"reason": reason.strip()}
            if comment_id:
                body["comment_id"] = comment_id
            self.jobs.run(
                lambda: self.client.post(self.base + "/report", body),
                lambda _: self.status.setText(self.tr("已提交举报。")),
            )
