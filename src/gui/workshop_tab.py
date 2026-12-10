"""Browse community works and manage local installations without loading any shared code."""

from pathlib import Path

from ok.ui.qt.kit.cards import Card
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.widget.CustomTab import CustomTab
from PySide6.QtCore import QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QFileDialog, QHBoxLayout, QLineEdit, QVBoxLayout
from shiboken6 import isValid

from src.gui.workshop_detail import DetailDialog, thumbnail
from src.gui.workshop_dialogs import (
    Jobs,
    LoginDialog,
    PublishDialog,
    SourceDialog,
    WorkshopDialog,
    button,
    confirm,
    plain,
    read_archive,
)
from src.workshop import installer
from src.workshop.client import WorkshopClient


def share_work(owner, directory, kind):
    page = owner.window().findChild(WorkshopTab)
    if page and page.client:
        owner.window().switch_to(page)
        PublishDialog(page, directory, kind).open()


def _sync(client):
    items = client.updates(installer.tracked_versions(origin=client.origin))
    if items:
        installer.apply_updates(items, origin=client.origin)
    return {item["work_id"]: item["latest"] for item in items}


class InstalledDialog(WorkshopDialog):
    def __init__(self, page, row):
        super().__init__(page, row["name"], 540)
        self.resize(540, 340)
        self.row = row
        self.uid = row["id"]
        self.status.setText(page.local_status(row))
        self.body.addWidget(plain(f"{row['name']}   {row['version']}", "subtitle"))
        self.body.addWidget(plain(str(row["path"]), "secondary"))
        actions = QHBoxLayout()
        actions.addWidget(button(self.tr("打开目录"), self._folder))
        actions.addWidget(button(self.tr("查看源码"), self._inspect))
        if row["trusted"]:
            actions.addWidget(button(self.tr("取消信任"), lambda: self._trust(None)))
        elif not row["revoked"]:
            actions.addWidget(button(self.tr("查看并信任"), self._review, primary=True))
        self.body.addLayout(actions)
        if row["work_id"] and row["origin"] == page.client.origin:
            latest = page.updates.get(row["work_id"])
            self.body.addWidget(button(self.tr("作品详情"), self._online))
            if page.has_update(row):
                self.body.addWidget(
                    button(
                        self.tr("更新") + "  " + latest["version"],
                        lambda: page.download(row["work_id"], latest["id"], self),
                        primary=True,
                    )
                )
        self.body.addStretch()
        actions = QHBoxLayout()
        if row["can_rollback"]:
            actions.addWidget(button(self.tr("回退版本"), self._rollback))
        actions.addWidget(button(self.tr("卸载"), self._uninstall))
        actions.addStretch()
        actions.addWidget(button(self.tr("关闭"), self.reject))
        self.body.addLayout(actions)

    def _online(self):
        self.jobs.run(lambda: self.client.get(f"/works/{self.row['work_id']}"), self._details)

    def _details(self, work):
        self.accept()
        DetailDialog(self.page, work).open()

    def _folder(self):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(self.row["path"]).resolve())))

    def _inspect(self):
        self.jobs.run(
            lambda: installer.inspect_installed(self.uid), lambda info: SourceDialog(self.page, info).open_over(self)
        )

    def _review(self):
        def show(info):
            SourceDialog(self.page, info, lambda: self._trust(info["digest"])).open_over(self)

        self.jobs.run(lambda: installer.inspect_installed(self.uid), show)

    def _trust(self, digest):
        self._change(lambda: installer.set_trust(self.uid, digest))

    def _rollback(self):
        if self.page.confirm_change(self, self.tr("回退版本"), self.row):
            self._change(lambda: installer.rollback(self.uid, preserve=self.row["modified"]))

    def _uninstall(self):
        if self.page.confirm_change(self, self.tr("卸载"), self.row, remove=True):
            self._change(lambda: installer.uninstall(self.uid, preserve=self.row["modified"]))

    def _change(self, action):
        self.setEnabled(False)
        self.page.jobs.run(action, self._changed, self._failed)

    def _failed(self, error):
        if isValid(self):
            self.setEnabled(True)
            self.error(error)

    def _changed(self, _):
        if isValid(self):
            self.accept()
            self.page.refresh()


class WorkshopTab(CustomTab):
    name = "创意工坊"
    icon = "grid"
    add_after_default_tabs = False
    page_size = 12

    def __init__(self, client=None):
        super().__init__()
        self.user = None
        self.updates = {}
        self.checking = False
        self.pending_covers = []
        self.generation = 0
        self.page_number = 1
        self.jobs = Jobs(self, self.error)
        self.status_names = {
            "pending": self.tr("待审核"),
            "published": self.tr("已发布"),
            "rejected": self.tr("未通过"),
            "revoked": self.tr("已撤销"),
            "disabled": self.tr("已下架"),
        }
        self.notice = plain("", "secondary")
        self.notice.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        try:
            self.client = client or WorkshopClient()
        except ValueError as exc:
            self.client = None
            self.add_widget(self.notice)
            self.error(str(exc))
            return
        header = QHBoxLayout()
        header.addWidget(plain(self.tr("创意工坊"), "subtitle"))
        header.addStretch()
        self.login = button(self.tr("使用 GitHub 登录"), self._login)
        header.addWidget(self.login)
        header.addWidget(button(self.tr("导入 ZIP"), self._import, icon="download"))
        header.addWidget(button(self.tr("分享作品"), lambda: PublishDialog(self).open(), primary=True, icon="plus"))
        self.addLayout(header)
        filters = QHBoxLayout()
        self.scope = ComboBox()
        for key, label in (
            ("all", self.tr("浏览作品")),
            ("installed", self.tr("已安装")),
            ("mine", self.tr("我的投稿")),
            ("favorites", self.tr("我的收藏")),
            ("subscriptions", self.tr("我的订阅")),
        ):
            self.scope.addItem(label, key)
        self.kind = ComboBox()
        self.kind.addItem(self.tr("全部类型"), "")
        for key in ("route", "patrol", "combat"):
            self.kind.addItem(self.kind_name(key), key)
        self.sort = ComboBox()
        for key, label in (
            ("updated", self.tr("最近更新")),
            ("downloads", self.tr("下载最多")),
            ("likes", self.tr("点赞最多")),
            ("rating", self.tr("评分最高")),
        ):
            self.sort.addItem(label, key)
        for selector in (self.scope, self.kind, self.sort):
            selector.currentIndexChanged.connect(self._reset)
            filters.addWidget(selector)
        filters.addStretch()
        filters.addWidget(button(self.tr("刷新"), self.refresh, icon="refresh"))
        self.addLayout(filters)
        search = QHBoxLayout()
        self.query = QLineEdit()
        self.query.setPlaceholderText(self.tr("作品名、作者、标签或分享码 AP-123"))
        self.query.returnPressed.connect(self._reset)
        search.addWidget(self.query, 1)
        self.tag = QLineEdit()
        self.tag.setPlaceholderText(self.tr("精确标签"))
        self.tag.setMaximumWidth(140)
        self.tag.returnPressed.connect(self._reset)
        search.addWidget(self.tag)
        search.addWidget(button(self.tr("搜索"), self._reset, icon="search"))
        self.addLayout(search)
        self.add_widget(self.notice)
        self.sync_status = plain("", "secondary")
        self.sync_status.hide()
        self.add_widget(self.sync_status)
        self.cards = QVBoxLayout()
        self.cards.setSpacing(10)
        self.addLayout(self.cards)
        paging = QHBoxLayout()
        self.previous = button(self.tr("上一页"), lambda: self._move(-1))
        self.next = button(self.tr("下一页"), lambda: self._move(1))
        self.count = plain("", "secondary")
        paging.addWidget(self.previous)
        paging.addWidget(self.count)
        paging.addStretch()
        paging.addWidget(self.next)
        self.addLayout(paging)
        self.vBoxLayout.setSpacing(12)
        self.vBoxLayout.addStretch()
        # Revocations apply even when the user never opens this tab.
        self.timer = QTimer(self)
        self.timer.timeout.connect(self._check_updates)
        self.timer.start(2 * 60 * 60 * 1000)
        QTimer.singleShot(0, self, self._check_updates)
        self.cover_timer = QTimer(self)
        self.cover_timer.setSingleShot(True)
        self.cover_timer.setInterval(60)
        self.cover_timer.timeout.connect(self._visible_covers)
        self.verticalScrollBar().valueChanged.connect(self._schedule_covers)
        self.verticalScrollBar().rangeChanged.connect(self._schedule_covers)

    def kind_name(self, kind):
        if kind == "patrol":
            return self.tr("巡游")
        return self.tr("路线") if kind == "route" else self.tr("战斗方案")

    def showEvent(self, event):
        super().showEvent(event)
        if not self.client:
            return
        self._load()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._schedule_covers()

    def _schedule_covers(self):
        if getattr(self, "pending_covers", None):
            self.cover_timer.start()

    def _visible_covers(self):
        if not self.isVisible():
            return
        visible, waiting = [], []
        for url, label in self.pending_covers:
            if isValid(label):
                (waiting if label.visibleRegion().isEmpty() else visible).append((url, label))
        self.pending_covers = waiting
        if not visible:
            return
        generation = self.generation

        def show(images):
            if generation != self.generation:
                return
            for url, label in visible:
                if isValid(label) and url in images:
                    thumbnail(self.jobs, self.client, url, label, cached=images[url])

        client = self.client
        if client is None:
            return
        urls = [url for url, _ in visible]
        self.jobs.run(lambda: client.covers(urls), show, lambda _: None, cover=True)

    def set_user(self, user):
        self.user = user if user and user.get("login") else None
        self.login.setText(
            self.tr("退出登录") + "  @" + self.user["login"] if self.user else self.tr("使用 GitHub 登录")
        )

    def _login(self):
        if not self.user:
            LoginDialog(self).open()
        elif confirm(self, self.tr("退出登录"), "@" + self.user["login"]):

            def clear(error=None):
                self.set_user(None)
                self.show_scope("all")
                if error:
                    self.error(error)

            client = self.client
            if client is not None:
                self.jobs.run(client.logout, clear, clear)

    def message(self, text):
        self.notice.setText(text)
        self.notice.setVisible(bool(text))

    def error(self, message):
        self.message(self.tr("操作失败。{error}").format(error=message))

    def refresh(self):
        self.refresh_catalog()
        self._check_updates()

    def refresh_catalog(self):
        if self.client is not None:
            self.client.invalidate()
        self._load()

    def _check_updates(self):
        if self.checking:
            return
        self.checking = True
        self.jobs.run(lambda: _sync(self.client), self._synced, self._sync_failed)

    def _synced(self, updates):
        self.checking = False
        self.updates = updates
        self.sync_status.hide()
        if self.scope.currentData() == "installed":
            self._load(clear_message=False)

    def _sync_failed(self, error):
        self.checking = False
        self.sync_status.setText(self.tr("未能同步更新和撤销状态。{error}").format(error=error))
        self.sync_status.show()

    def show_scope(self, scope):
        with QSignalBlocker(self.scope), QSignalBlocker(self.kind):
            self.scope.setCurrentIndex(self.scope.findData(scope))
            self.kind.setCurrentIndex(0)
        self.query.clear()
        self.tag.clear()
        self._reset()

    def _reset(self):
        self.page_number = 1
        self._load()

    def _move(self, delta):
        self.page_number += delta
        self._load()

    def _load(self, *, clear_message=True):
        self.generation += 1
        generation = self.generation
        local = self.scope.currentData() == "installed"
        self.sort.setVisible(not local)
        self.next.setEnabled(False)
        self.previous.setEnabled(self.page_number > 1)
        if clear_message:
            self.message("")
        self.count.setText(self.tr("正在读取作品…"))
        self.pending_covers.clear()
        while self.cards.count():
            item = self.cards.takeAt(0)
            card = item.widget() if item is not None else None
            if card is not None:
                card.hide()
                card.deleteLater()
        query_text = self.query.text().strip()
        tag_text = self.tag.text().strip()
        kind_filter = self.kind.currentData()
        page_num = self.page_number
        page_limit = self.page_size
        params = {
            "scope": self.scope.currentData(),
            "type": kind_filter,
            "sort": self.sort.currentData(),
            "q": query_text,
            "tag": tag_text,
            "page": page_num,
            "limit": page_limit,
        }
        client = self.client

        def load():
            if not local:
                if client is None:
                    return {"items": [], "total": 0, "viewer": None}
                return client.catalog(**{k: v for k, v in params.items() if v})
            query = query_text.casefold()
            rows = [
                row
                for row in installer.installed()
                if (not kind_filter or kind_filter == row["type"])
                and (not tag_text or tag_text in row["manifest"].get("tags", []))
                and query
                in " ".join(
                    (row["name"], row["directory"], f"AP-{row['work_id']}", *row["manifest"].get("tags", []))
                ).casefold()
            ]
            start = (page_num - 1) * page_limit
            return {"items": rows[start : start + page_limit], "total": len(rows)}

        def render(result):
            if self.generation != generation:
                return
            if not local:
                self.set_user(result["viewer"])
            total = result["total"]
            if not result["items"] and self.page_number > 1:
                self._reset()
                return
            for item in result["items"]:
                self._card(item, local)
            self.count.setText(self.tr("第 {page} 页，共 {total} 项").format(page=self.page_number, total=total))
            self.next.setEnabled(self.page_number * self.page_size < total)
            self.verticalScrollBar().setValue(0)
            self._schedule_covers()

        def failed(error):
            if self.generation == generation:
                self.count.clear()
                self.error(error)

        self.jobs.run(load, render, failed)

    def has_update(self, row):
        latest = self.updates.get(row["work_id"])
        if (
            self.client is None
            or row["origin"] != self.client.origin
            or not latest
            or latest["id"] == row["version_id"]
        ):
            return False
        return row["revoked"] or tuple(map(int, latest["version"].split("."))) > tuple(
            map(int, row["version"].split("."))
        )

    def local_status(self, row):
        state = self.tr("已信任") if row["trusted"] else self.tr("未信任")
        if row["revoked"]:
            state = self.tr("已撤销")
        if row["modified"]:
            state += "  ·  " + self.tr("本地已修改")
        if self.has_update(row):
            state += "  ·  " + self.tr("可更新") + "  " + self.updates[row["work_id"]]["version"]
        return state

    def _card(self, item, local):
        card = Card()
        row = QHBoxLayout(card)
        row.setContentsMargins(16, 12, 16, 12)
        row.setSpacing(14)
        if not local and item.get("cover_url"):
            cover = plain()
            cover.setFixedSize(112, 78)
            row.addWidget(cover)
            self.pending_covers.append((item["cover_url"], cover))
        text = QVBoxLayout()
        text.addWidget(plain(f"{item['name']}   {item['version']}", "strong"))
        category = self.kind_name(item["type"])
        if local:
            text.addWidget(plain(category + "  ·  " + self.local_status(item), "secondary"))
            source = f"{item['origin']}  ·  AP-{item['work_id']}" if item["work_id"] else item["directory"]
            text.addWidget(plain(source, "secondary"))
            action = button(self.tr("管理"), lambda: InstalledDialog(self, item).open())
        else:
            status = self.status_names.get(item["status"], item["status"])
            text.addWidget(plain(f"{category}  ·  @{item['author']}  ·  AP-{item['id']}  ·  {status}", "secondary"))
            tags = "  ".join("#" + tag for tag in item["tags"])
            text.addWidget(
                plain(
                    f"↓ {item['downloads']}     ♥ {item['likes']}     ★ {item['rating'] or '–'}"
                    f" ({item['ratings']})     {tags}",
                    "secondary",
                )
            )
            action = button(self.tr("作品详情"), lambda: DetailDialog(self, item).open())
        row.addLayout(text, 1)
        row.addWidget(action)
        self.cards.addWidget(card)

    def confirm_change(self, parent, title, row, *, remove=False):
        message = f"{row['name']}   {row['version']}\n"
        if remove:
            if row.get("type") == "combat":
                message += self.tr("将删除本地文件。若正在使用此战斗方案，将恢复内置方案。")
            else:
                message += self.tr("将删除本地文件。")
        else:
            message += self.tr("将替换当前文件。安装后需重新查看源码并信任。")
        if row["modified"]:
            message += "\n" + self.tr("本地修改将备份到 user_data/workshop/backups。")
        return confirm(parent, title, message)

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(self, self.tr("导入 ZIP"), "", "ZIP (*.zip)")
        if not path:
            return

        def ready(result):
            data, info = result
            manifest = info["manifest"]
            message = f"{manifest['name']}   {manifest['version']}\nSHA-256   {info['sha256']}\n"
            if confirm(self, self.tr("导入 ZIP"), message + self.tr("离线包将独立安装，无法同步更新和撤销状态。")):
                self._install(lambda: installer.install(data), self)

        self.jobs.run(lambda: read_archive(path), ready)

    def download(self, work_id, version_id, parent):
        client = self.client
        if client is None:
            return
        origin = client.origin

        def ready(rows):
            row = next((r for r in rows if r["work_id"] == work_id and r["origin"] == origin), None)
            if row and not self.confirm_change(parent, self.tr("安装"), row):
                return

            def install():
                data, release = client.download(work_id, version_id)
                return installer.install(data, release, preserve=bool(row and row["modified"]))

            self._install(install, parent)

        parent.jobs.run(installer.installed, ready)

    def _install(self, operation, parent):
        parent.setEnabled(False)
        message = self.tr("正在安装…")
        if parent is self:
            self.message(message)
        else:
            parent.status.setText(message)

        def failed(error):
            target = parent if isValid(parent) else self
            target.setEnabled(True)
            target.error(error)

        def installed(row):
            if isValid(parent):
                parent.setEnabled(True)
                if parent is not self:
                    parent.accept()
            self.show_scope("installed")
            self.message(self.tr("安装完成。请在管理中查看源码，确认可信后再运行。"))
            self._check_updates()
            InstalledDialog(self, row).open()

        self.jobs.run(operation, installed, failed)
