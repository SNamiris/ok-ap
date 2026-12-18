"""Exercise the real Qt dialogs and installer in an isolated working directory."""

import hashlib
import time
import unittest
from contextlib import chdir
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

import requests
from ok.ui.qt.kit.theme import Theme, theme
from PIL import Image
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QLabel, QPushButton

from src.data.game_map import map_catalog
from src.gui.workshop_detail import DetailDialog
from src.gui.workshop_dialogs import Jobs, LoginDialog, PublishDialog, SourceDialog, SubmissionDialog
from src.gui.workshop_tab import InstalledDialog, WorkshopTab
from src.patrol.store import PatrolPoint, PatrolStore
from src.route.store import RoutePose, RouteStore
from src.workshop import installer, package, store

META = """from src.combat import DefaultScheduler
raise RuntimeError("Browsing must not execute shared Python")
META = {"name": "测试作品", "scheduler": DefaultScheduler, "chars": (None, None, None)}
"""


class WorkshopUiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(["workshop-test", "-platform", "offscreen"])

    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        self.confirm = self.enterContext(patch("src.gui.workshop_tab.confirm", return_value=False))
        self.folder = Path("user_data/combat/demo")
        self.folder.mkdir(parents=True)
        (self.folder / "meta.py").write_text(META, encoding="utf-8")
        manifest = package.suggest_manifest(self.folder, "combat")
        self.data = package.build_package(self.folder, manifest)
        self.work = {
            "id": 13,
            "version_id": 2,
            "version": "1.0.0",
            "name": "测试作品",
            "type": "combat",
            "tags": ["测试"],
            "author": "demo",
            "author_id": 1,
            "downloads": 1,
            "likes": 2,
            "ratings": 1,
            "rating": 5,
            "status": "published",
            "liked": False,
            "favorited": False,
            "subscribed": False,
            "my_rating": 0,
            "manifest": manifest,
            "cover_url": None,
        }
        self.version = {
            "id": 2,
            "work_id": 13,
            "status": "published",
            "manifest": manifest,
            "version": "1.0.0",
            "created_at": "2026-01-01",
            "file_size": len(self.data),
            "sha256": hashlib.sha256(self.data).hexdigest(),
        }
        self.user = {"id": 1, "login": "demo", "admin": False}
        self.client = Mock(origin="https://example.org")
        self.client.get.side_effect = self.get
        self.client.catalog.side_effect = lambda **params: {**self.get("/works", **params), "viewer": self.user}
        self.client.updates.return_value = []
        self.client.download.return_value = (
            self.data,
            {
                **self.version,
                "version_id": 2,
                "type": "combat",
                "origin": self.client.origin,
            },
        )
        self.client.source_archive.return_value = self.data
        self.page = WorkshopTab(self.client)
        self.page.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen)
        self.page.resize(850, 700)
        self.page.show()
        self.addCleanup(self.close_page)
        self.wait(lambda: self.page.cards.count() == 1 and self.page.user)

    def get(self, path, **params):
        if path == "/me":
            return self.user
        if path == "/works":
            return {"items": [self.work], "total": 1}
        if path == "/works/13":
            return self.work
        if path == "/works/13/versions":
            return {"items": [self.version]}
        if path == "/works/13/comments":
            return {"items": [], "total": 0, "limit": 20}
        raise AssertionError(path)

    def wait(self, condition):
        deadline = time.monotonic() + 8
        while True:
            self.app.processEvents()
            QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
            if condition():
                return
            if time.monotonic() > deadline:
                self.fail("Qt operation timed out. " + self.page.notice.text() + " " + self.page.sync_status.text())
            time.sleep(0.01)

    def close_page(self):
        self.wait(lambda: all(not job.callbacks for job in self.page.findChildren(Jobs)))
        self.page.close()
        self.page.deleteLater()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    def dialog(self, cls):
        return next((child for child in self.page.findChildren(cls) if child.isVisible()), None)

    def wait_installed(self):
        self.wait(lambda: self.page.managing_installed and self.page.isEnabled() and not self.page.jobs.callbacks)
        self.confirm.assert_not_called()
        self.assertIsNone(self.dialog(DetailDialog))
        self.assertIsNone(self.dialog(InstalledDialog))
        self.assertIsNone(self.dialog(SourceDialog))
        self.assertIn("安装完成。请在管理中查看源码，确认可信后再运行。", self.page.notice.text())

    def test_search_install_review_and_withdraw_trust(self):
        self.page.query.setText("AP-13")
        self.page._reset()
        self.wait(lambda: self.page.cards.count() == 1)
        self.client.catalog.assert_any_call(scope="all", sort="updated", q="AP-13", page=1, limit=12)
        detail = DetailDialog(self.page, self.work)
        detail.open()
        self.wait(detail.install.isEnabled)
        self.assertTrue(detail.author_actions.isVisible())
        detail.install.click()
        self.wait_installed()
        self.client.download.assert_called_once_with(13, 2)
        self.client.source_archive.assert_not_called()
        row = installer.installed()[0]
        self.assertEqual(self.page.local_status(row), "未信任")
        self.assertTrue(any("含脚本" in label.text() for label in self.page.findChildren(QLabel)))
        manage = InstalledDialog(self.page, row)
        manage.open()
        actions = {control.text(): control for control in manage.findChildren(QPushButton)}
        self.assertEqual(set(actions), {"打开目录", "查看源码", "查看并信任", "作品详情", "卸载", "关闭"})
        actions["查看源码"].click()
        self.wait(lambda: self.dialog(SourceDialog))
        source = self.dialog(SourceDialog)
        self.assertIn("must not execute", source.editor.toPlainText())
        self.assertTrue(source.editor.isReadOnly())
        self.assertNotIn("信任此版本", [control.text() for control in source.findChildren(QPushButton)])
        source.reject()
        actions["查看并信任"].click()
        self.wait(lambda: self.dialog(SourceDialog))
        source = self.dialog(SourceDialog)
        self.assertIn(installer.inspect_installed(row["id"])["digest"], source.status.text())
        source.reject()
        self.assertFalse(installer.installed()[0]["trusted"])
        actions["查看并信任"].click()
        self.wait(lambda: self.dialog(SourceDialog))
        source = self.dialog(SourceDialog)
        next(control for control in source.findChildren(QPushButton) if control.text() == "信任此版本").click()
        self.wait(lambda: self.dialog(InstalledDialog) is None and not self.page.jobs.callbacks)
        approved = installer.installed()[0]
        self.assertEqual(self.page.local_status(approved), "已信任")
        manage = InstalledDialog(self.page, approved)
        manage.open()
        next(control for control in manage.findChildren(QPushButton) if control.text() == "取消信任").click()
        self.wait(lambda: self.dialog(InstalledDialog) is None and not self.page.jobs.callbacks)
        self.assertFalse(installer.installed()[0]["trusted"])

    def test_review_cannot_approve_an_edit_made_while_reading_source(self):
        row = installer.install(self.data)
        manage = InstalledDialog(self.page, row)
        manage.open()
        manage._review()
        self.wait(lambda: self.dialog(SourceDialog))
        (row["path"] / "helper.py").write_text("x = 2", encoding="utf-8")
        self.dialog(SourceDialog).accept()
        self.wait(lambda: manage.isEnabled() and not self.page.jobs.callbacks)
        self.assertIn(store.CHANGED, manage.status.text())
        self.assertFalse(installer.installed()[0]["trusted"])
        manage.reject()

    def test_source_preview_is_optional_when_reinstalling_from_details(self):
        row = installer.install(*self.client.download.return_value)
        installer.set_trust(row["id"], installer.inspect_installed(row["id"])["digest"])
        detail = DetailDialog(self.page, self.work)
        detail.open()
        self.wait(detail.install.isEnabled)
        self.assertEqual(detail.package_kind.text(), "")
        detail.source.click()
        self.wait(lambda: self.dialog(SourceDialog))
        self.assertEqual(detail.package_kind.text(), "含脚本")
        self.assertEqual(detail.source.text(), "查看源码")
        source = self.dialog(SourceDialog)
        self.assertIn("must not execute", source.editor.toPlainText())
        self.assertNotIn("信任此版本", [control.text() for control in source.findChildren(QPushButton)])
        source.reject()
        detail.install.click()
        self.wait_installed()
        self.client.download.assert_called_once_with(13, 2)
        self.assertEqual(installer.installed(), [row])

    def data_route(self):
        area = map_catalog()[100000]
        waypoint = area.waypoint(1000003)
        routes = RouteStore()
        route = routes.create("采集", area, waypoint, waypoint.spawn_xz, type_id="collect")
        x, z = route.origin
        return routes.save_segment(route, 0, [RoutePose((x, z), False), RoutePose((x + 12, z), False)])

    def test_share_and_install_data_only_works_without_script_approval(self):
        route = self.data_route()
        patrols = PatrolStore()
        patrol = patrols.create("巡游", 100000, 1000003)
        patrol = patrols.update(patrol, points=(PatrolPoint(patrol.origin[0] + 15, patrol.origin[1]),))
        for kind, plan in (("route", route), ("patrol", patrol)):
            with self.subTest(kind=kind):
                self.assertFalse((plan.directory / "meta.py").exists())
                form = PublishDialog(self.page, plan.directory, kind)
                form.open()
                self.wait(form.export.isEnabled)
                self.assertEqual(form.name.text(), plan.name)
                destination = Path(f"{kind}.zip")
                form._pack(str(destination))
                self.wait(form.isEnabled)
                self.assertTrue(destination.is_file(), form.status.text())
                info = package.inspect_package(destination.read_bytes())
                self.assertFalse(info["scripted"])
                self.assertNotIn("meta.py", info["files"])
                preview = SubmissionDialog(form, info, destination.stat().st_size)
                self.assertTrue(any("纯数据" in label.text() for label in preview.findChildren(QLabel)))
                self.assertIn(f"{kind}.json", preview.files.toPlainText())
                preview.reject()
                form.reject()
                with patch("src.gui.workshop_tab.QFileDialog.getOpenFileName", return_value=(str(destination), "")):
                    self.page._import()
                    self.wait(lambda: self.page.isEnabled() and not self.page.jobs.callbacks)
                self.assertIn("无需授权", self.page.notice.text())
                row = next(item for item in installer.installed() if item["type"] == kind)
                self.assertEqual(self.page.local_status(row), "纯数据")
                self.assertEqual(self.page.local_status({**row, "revoked": True}), "已撤销")
                manage = InstalledDialog(self.page, row)
                manage.open()
                actions = {control.text(): control for control in manage.findChildren(QPushButton)}
                self.assertEqual(set(actions), {"打开目录", "查看文件", "卸载", "关闭"})
                actions["查看文件"].click()
                self.wait(lambda: self.dialog(SourceDialog))
                dialog = self.dialog(SourceDialog)
                self.assertEqual(dialog.windowTitle(), "查看文件")
                self.assertTrue(dialog.editor.isReadOnly())
                self.assertCountEqual(dialog.editor.toPlainText().splitlines(), info["files"])
                self.assertNotIn("信任此版本", [control.text() for control in dialog.findChildren(QPushButton)])
                dialog.reject()
                manage.reject()
                self.assertFalse((plan.directory / "meta.py").exists())
        self.client.download.assert_not_called()
        self.client.post.assert_not_called()

    def preview_route(self):
        route = self.data_route()
        manifest = package.suggest_manifest(route.directory, "route")
        archive = package.build_package(route.directory, manifest)
        self.work.update(type="route", manifest=manifest)
        self.version.update(manifest=manifest, file_size=len(archive), sha256=hashlib.sha256(archive).hexdigest())
        return route, archive

    def test_rollback_to_data_restores_data_label_and_drops_approval_prompt(self):
        route, archive = self.preview_route()
        release = {**self.version, "origin": self.client.origin, "type": "route", "version_id": 2}
        installer.install(archive, release)
        route.meta_file.write_text(
            "from src.route.collect_scheduler import CollectScheduler\n"
            "META = {'name': 'custom', 'scheduler': CollectScheduler}\n",
            encoding="utf-8",
        )
        manifest = {**package.suggest_manifest(route.directory, "route"), "version": "1.1.0"}
        updated = package.build_package(route.directory, manifest)
        release.update(
            version_id=3, version="1.1.0", file_size=len(updated), sha256=hashlib.sha256(updated).hexdigest()
        )
        row = installer.install(updated, release)
        self.assertEqual(self.page.local_status(row), "未信任")
        manage = InstalledDialog(self.page, row)
        manage.open()
        actions = {control.text(): control for control in manage.findChildren(QPushButton)}
        self.assertIn("查看并信任", actions)
        actions["回退版本"].click()
        self.wait(lambda: self.dialog(InstalledDialog) is None and not self.page.jobs.callbacks)
        self.assertIn("无需授权", self.page.notice.text())
        self.assertEqual(self.page.local_status(installer.installed()[0]), "纯数据")

    def test_remote_kind_is_known_only_after_inspecting_the_selected_archive(self):
        _, archive = self.preview_route()
        self.client.source_archive.return_value = archive
        detail = DetailDialog(self.page, self.work)
        detail.open()
        self.wait(detail.install.isEnabled)
        self.assertEqual(detail.package_kind.text(), "")
        self.assertEqual(detail.source.text(), "查看文件")
        self.client.source_archive.assert_not_called()
        detail.source.click()
        self.wait(lambda: self.dialog(SourceDialog))
        self.assertEqual(detail.package_kind.text(), "纯数据")
        dialog = self.dialog(SourceDialog)
        self.assertIn("route.json", dialog.editor.toPlainText())
        self.assertNotIn("meta.py", dialog.editor.toPlainText())
        dialog.reject()
        alternate = {**self.version, "id": 3, "version": "1.1.0"}
        detail.version.addItem("1.1.0", alternate)
        detail.version.setCurrentIndex(1)
        self.assertEqual(detail.package_kind.text(), "")
        detail.reject()

    def test_late_data_preview_does_not_label_a_different_version(self):
        _, archive = self.preview_route()
        pending = Event()
        self.client.source_archive.side_effect = lambda _id: archive if pending.wait(5) else None
        detail = DetailDialog(self.page, self.work)
        detail.open()
        self.wait(detail.install.isEnabled)
        try:
            detail.source.click()
            detail.version.addItem("1.1.0", {**self.version, "id": 3, "version": "1.1.0"})
            detail.version.setCurrentIndex(1)
        finally:
            pending.set()
        self.wait(lambda: not detail.jobs.callbacks)
        self.assertIsNone(self.dialog(SourceDialog))
        self.assertEqual(detail.package_kind.text(), "")
        detail.reject()

    def test_publishing_prefill_export_and_offline_import(self):
        form = PublishDialog(self.page, self.folder, "combat")
        form.open()
        self.wait(form.export.isEnabled)
        self.assertEqual(form.name.text(), "测试作品")
        self.assertEqual(form.version.text(), "1.0.0")
        destination = str(Path("export.zip").resolve())
        form._pack(destination)
        self.wait(lambda: form.isEnabled() and Path(destination).exists())
        form.reject()
        with patch("src.gui.workshop_tab.QFileDialog.getOpenFileName", return_value=(destination, "")):
            self.page._import()
            self.wait_installed()
        self.assertIsNone(installer.installed()[0]["work_id"])
        self.assertFalse(installer.installed()[0]["trusted"])
        self.client.download.assert_not_called()

    def test_device_login_and_interactions(self):
        self.page.set_user(None)
        self.client.device.return_value = {
            "device_code": "demo",
            "user_code": "TEST",
            "interval": 5,
            "expires_in": 600,
            "verification_url": "https://example.org/device",
        }
        self.client.poll.return_value = {"token": "sample", "user": self.user}
        with patch("src.gui.workshop_dialogs.QDesktopServices.openUrl", return_value=True) as browser:
            login = LoginDialog(self.page)
            login.open()
            self.wait(lambda: login.device)
            self.assertEqual(login.code.text(), "TEST")
            browser.assert_called_once()
            login._poll()
            self.wait(lambda: self.page.user)
        self.client.save_login.assert_called_once_with("sample")
        detail = DetailDialog(self.page, self.work)
        detail.open()
        self.wait(detail.install.isEnabled)
        detail.reactions["favorited"].click()
        self.wait(lambda: detail.work["favorited"])
        self.client.post.assert_called_with("/works/13/favorite", {"enabled": True})
        detail.comment.setText("很好用")
        detail._post_comment()
        self.wait(lambda: not detail.comment.text())
        self.client.post.assert_called_with("/works/13/comments", {"body": "很好用"})
        detail.reject()

    def test_only_visible_covers_load_and_refresh_bypasses_listing_cache(self):
        self.page.resize(850, 460)
        rows = [{**self.work, "id": i, "cover_url": f"/api/v1/versions/{i}/cover"} for i in range(1, 13)]
        self.client.catalog.side_effect = None
        self.client.catalog.return_value = {"items": rows, "total": len(rows), "viewer": self.user}
        self.client.covers.return_value = {}
        self.page.refresh()
        self.client.invalidate.assert_called_once()
        self.wait(lambda: self.client.covers.called)
        first = self.client.covers.call_args.args[0]
        self.assertIn(rows[0]["cover_url"], first)
        self.assertNotIn(rows[-1]["cover_url"], first)
        scroll = self.page.verticalScrollBar()
        scroll.setValue(scroll.maximum())
        self.wait(lambda: rows[-1]["cover_url"] in self.client.covers.call_args.args[0])
        self.assertEqual(self.page.timer.interval(), 2 * 60 * 60 * 1000)

    def test_cover_and_version_submission(self):
        buffer = BytesIO()
        Image.new("RGB", (160, 90), "#557799").save(buffer, format="WEBP")
        self.client.cover.return_value = buffer.getvalue()
        self.version["cover_url"] = "/api/v1/versions/2/cover"
        detail = DetailDialog(self.page, self.work)
        detail.open()
        self.wait(lambda: not detail.cover.pixmap().isNull())
        detail._publish()
        form = self.dialog(PublishDialog)
        self.wait(lambda: form.source.count() > 1)
        form.source.setCurrentIndex(1)
        self.wait(form.submit.isEnabled)
        self.assertEqual(form.version.text(), "1.0.1")
        self.client.post.return_value = {"work_id": 13}
        with patch("src.gui.workshop_dialogs.QApplication.clipboard") as clipboard:
            form.submit.click()
            self.wait(lambda: self.dialog(SubmissionDialog))
            preview = self.dialog(SubmissionDialog)
            self.assertTrue(preview.proceed.isEnabled())
            self.client.post.assert_not_called()
            preview.proceed.click()
            self.wait(lambda: self.page.scope.currentData() == "mine")
            clipboard.return_value.setText.assert_called_once_with("AP-13")
        path, data = self.client.post.call_args.args
        self.assertEqual(path, "/works/13/versions")
        info = package.inspect_package(data)
        self.assertEqual(info["manifest"]["version"], "1.0.1")
        self.assertEqual(info["cover"], buffer.getvalue())

    def test_update_keeps_legacy_custom_cover_and_allows_replacement_or_reset(self):
        store = PatrolStore()
        plan = store.create("巡游", 100000, 1000003)
        plan = store.update(plan, points=(PatrolPoint(plan.origin[0] + 15, plan.origin[1]),))
        manifest = package.suggest_manifest(plan.directory, "patrol")
        url = "/api/v1/versions/2/cover"
        work = {**self.work, "type": "patrol", "manifest": manifest, "cover_url": url}
        # A custom WebP can have exactly the same dimensions as a generated map.
        original = BytesIO()
        Image.new("RGB", (960, 540), "#557799").save(original, format="WEBP")
        self.client.cover.return_value = original.getvalue()
        form = PublishDialog(self.page, plan.directory, "patrol", work)
        form.open()
        self.wait(form.export.isEnabled)

        def export(name):
            path = Path(name)
            form._pack(str(path))
            self.wait(form.isEnabled)
            self.assertTrue(path.exists(), form.status.text())
            return package.inspect_package(path.read_bytes())

        kept = export("kept.zip")
        self.assertEqual(kept["cover"], original.getvalue())
        self.assertEqual(kept["manifest"]["route"]["length_m"], 15)
        self.assertNotIn("auto_cover", kept["manifest"]["route"])
        replacement = Path("replacement.png")
        Image.new("RGB", (40, 30), "red").save(replacement)
        with patch("src.gui.workshop_dialogs.QFileDialog.getOpenFileName", return_value=(str(replacement), "")):
            form._cover()
        self.assertEqual(export("replaced.zip")["cover"], replacement.read_bytes())
        next(control for control in form.findChildren(QPushButton) if control.text() == "清除").click()
        default = export("map.zip")
        self.assertNotEqual(default["cover"], original.getvalue())
        self.assertTrue(default["manifest"]["route"]["auto_cover"])
        form.reject()

        work["manifest"] = default["manifest"]
        form = PublishDialog(self.page, plan.directory, "patrol", work)
        form.open()
        self.wait(form.export.isEnabled)
        self.assertEqual(export("updated.zip")["cover"], default["cover"])
        self.client.cover.assert_called_once_with(url)

    def test_update_does_not_silently_drop_unavailable_cover(self):
        work = {**self.work, "cover_url": "/api/v1/versions/2/cover"}
        self.client.cover.return_value = b""
        form = PublishDialog(self.page, self.folder, "combat", work)
        form.open()
        self.wait(form.submit.isEnabled)
        form.submit.click()
        self.wait(form.submit.isEnabled)
        self.assertIn("封面", form.status.text())
        self.assertIsNone(self.dialog(SubmissionDialog))
        self.client.post.assert_not_called()

    def test_zip_update_can_keep_original_cover_or_submit_unchanged_zip(self):
        original = BytesIO()
        Image.new("RGB", (80, 45), "blue").save(original, format="PNG")
        self.client.cover.return_value = original.getvalue()
        work = {**self.work, "cover_url": "/api/v1/versions/2/cover"}
        manifest = {**package.suggest_manifest(self.folder, "combat"), "version": "1.2.3"}
        data = package.build_package(self.folder, manifest)
        path = Path("update.zip")
        path.write_bytes(data)
        form = PublishDialog(self.page, work=work)
        form.open()
        with (
            patch("src.gui.workshop_dialogs.QFileDialog.getOpenFileName", return_value=(str(path), "")),
            patch.object(form, "_upload") as upload,
        ):
            for keep in (True, False):
                if not keep:
                    form.keep_cover.click()
                form._submit_zip()
                self.wait(lambda: self.dialog(SubmissionDialog))
                self.dialog(SubmissionDialog).proceed.click()
                self.wait(lambda: self.dialog(SubmissionDialog) is None)
                submitted = upload.call_args.args[0]
                if keep:
                    info = package.inspect_package(submitted)
                    self.assertEqual(info["cover"], original.getvalue())
                    self.assertEqual(info["manifest"]["version"], "1.2.3")
                else:
                    self.assertEqual(submitted, data)
        self.client.cover.assert_called_once_with(work["cover_url"])
        self.assertEqual(path.read_bytes(), data)

    def test_submission_preview_theme_full_list_and_safe_default(self):
        self.addCleanup(theme.set_theme, theme.mode)
        form = PublishDialog(self.page, self.folder, "combat")
        form.open()
        self.wait(form.submit.isEnabled)
        files = [f"{n:04}.jsonl" for n in range(1, 201)] + ["manifest.json", "meta.py", "route.json"]
        info = {"manifest": {"type": "route", "name": "浮蝶", "version": "1.0.0"}, "files": files}
        form.setEnabled(False)
        form._packed(None, self.data, info)
        preview = self.dialog(SubmissionDialog)
        self.assertEqual(preview.cancel.text(), self.page.tr("取消"))
        self.assertEqual(preview.proceed.text(), self.page.tr("提交审核"))
        self.assertTrue(preview.cancel.isDefault())
        self.assertTrue(preview.files.isReadOnly())
        shown = preview.files.toPlainText().splitlines()
        self.assertEqual(shown[0], "meta.py")
        self.assertCountEqual(shown, files)
        for mode in (Theme.DARK, Theme.LIGHT):
            theme.set_theme(mode)
            self.app.processEvents()
            self.assertEqual(preview.grab().toImage().pixelColor(6, 6), theme.color("window"))
            self.assertEqual(preview.files.palette().text().color(), theme.color("text"))
            self.assertGreater(preview.files.verticalScrollBar().maximum(), 0)
        self.app.sendEvent(preview, QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Return, Qt.KeyboardModifier.NoModifier))
        self.wait(lambda: self.dialog(SubmissionDialog) is None)
        self.assertTrue(form.submit.isEnabled())
        self.client.post.assert_not_called()

    def test_upload_network_errors_show_guidance_and_keep_form_editable(self):
        form = PublishDialog(self.page, self.folder, "combat")
        form.open()
        self.wait(form.submit.isEnabled)
        for error, guidance in (
            (requests.ConnectTimeout, "请检查网络或代理设置后重试"),
            (requests.ReadTimeout, "请先确认操作结果"),
            (requests.ConnectionError, "请检查网络或代理设置"),
        ):
            with self.subTest(error=error):
                self.client.post.side_effect = error("HTTPSConnectionPool")
                form._upload(self.data)
                self.wait(form.submit.isEnabled)
                self.assertIn(guidance, form.status.text())
                self.assertNotIn("HTTPSConnectionPool", form.status.text())
                self.assertEqual(form.name.text(), "测试作品")

    def test_update_sync_and_revocation(self):
        row = installer.install(*self.client.download.return_value)
        installer.set_trust(row["id"], installer.inspect_installed(row["id"])["digest"])
        self.wait(lambda: not self.page.checking)
        self.client.updates.return_value = [
            {"work_id": 13, "version_id": 2, "revoked": True, "latest": {"id": 3, "version": "1.1.0"}},
        ]
        self.page.show_scope("installed")
        self.page.refresh()
        self.wait(lambda: not self.page.checking and self.page.cards.count() == 1)
        row = installer.installed()[0]
        self.assertTrue(self.page.has_update(row))
        self.assertTrue(row["revoked"])
        self.assertIn("已撤销", self.page.local_status(row))
        self.assertFalse(row["trusted"])
        manage = InstalledDialog(self.page, row)
        manage.open()
        self.assertNotIn("查看并信任", [control.text() for control in manage.findChildren(QPushButton)])
        manage.reject()

    def test_update_actions_fit_narrow_viewport(self):
        self.wait(lambda: not self.page.checking)
        installer.install(*self.client.download.return_value)
        self.client.updates.return_value = [
            {"work_id": 13, "version_id": 2, "revoked": False, "latest": {"id": 3, "version": "1.1.0"}},
        ]
        self.page.refresh()
        self.wait(lambda: not self.page.checking)
        self.page.manage_installed.click()
        self.wait(lambda: self.page.cards.count() == 1)
        self.page.resize(500, 700)
        viewport = self.page.viewport()
        assert viewport is not None
        # Wrapping the header can defer the scroll area's resize to a second layout pass.
        self.wait(lambda: self.page.view.width() == viewport.width())
        item = self.page.cards.itemAt(0)
        assert item is not None
        card = item.widget()
        assert card is not None
        actions = {control.text(): control for control in card.findChildren(QPushButton)}
        for name in ("更新", "管理"):
            control = actions[name]
            rect = control.rect()
            rect.moveTopLeft(control.mapTo(viewport, rect.topLeft()))
            self.assertTrue(viewport.rect().contains(rect), (name, rect, viewport.rect()))

    def test_repeated_update_clicks_start_one_download_without_prescanning(self):
        self.wait(lambda: not self.page.jobs.callbacks)
        row = installer.install(*self.client.download.return_value)
        self.page.updates = {(13, 2): {"id": 3, "version": "1.1.0"}, (14, 4): {"id": 5, "version": "1.1.0"}}
        self.page._card(row, True)
        self.page._card({**row, "work_id": 14, "version_id": 4}, True)
        updates = [control for control in self.page.findChildren(QPushButton) if control.text() == "更新"]
        self.assertEqual(len(updates), 2)
        release = Event()

        def download(work_id, version_id):
            release.wait(5)
            return self.client.download.return_value

        self.client.download.side_effect = download
        with patch.object(installer, "installed", wraps=installer.installed) as scan:
            try:
                updates[0].click()
                updates[0].click()
                updates[1].click()
                self.wait(lambda: self.client.download.called)
                self.assertFalse(self.page.isEnabled())
                scan.assert_not_called()
            finally:
                release.set()
            self.wait_installed()
        self.client.download.assert_called_once_with(13, 3)

    def test_update_can_retry_after_download_and_package_failures(self):
        self.wait(lambda: not self.page.jobs.callbacks)
        data, version = self.client.download.return_value
        original = installer.install(data, version)
        self.client.download.side_effect = [ValueError("download failed"), (b"bad", version), (data, version)]
        for error in ("download failed", "Invalid ZIP"):
            self.page.download(13, 2, self.page)
            self.wait(lambda: not self.page.jobs.callbacks)
            self.assertIn(error, self.page.notice.text())
            self.assertTrue(self.page.isEnabled())
            self.assertEqual(installer.installed(), [original])
        self.page.download(13, 2, self.page)
        self.wait_installed()
        self.assertEqual(installer.installed(), [original])

    def test_installed_button_checks_on_open_and_updates_component(self):
        self.wait(lambda: not self.page.checking)
        self.page.hide()
        installer.install(self.data)
        online = installer.install(*self.client.download.return_value)
        installer.set_trust(online["id"], installer.inspect_installed(online["id"])["digest"])
        latest = {"id": 3, "version": "1.1.0"}
        self.client.updates.side_effect = lambda versions: [
            {**version, "revoked": False, "latest": latest} for version in versions
        ]
        self.page.last_sync = time.monotonic() - self.page.update_cache_seconds
        self.page.show()
        self.wait(lambda: self.page.manage_installed.text() == "管理已安装 (1)")

        self.page.page_size = 1
        self.page.manage_installed.click()
        self.wait(lambda: self.page.cards.count() == 1)
        self.assertEqual(self.page.scope.findData("installed"), -1)
        self.assertTrue(self.page.next.isEnabled())
        first_item = self.page.cards.itemAt(0)
        assert first_item is not None
        first_card = first_item.widget()
        assert first_card is not None
        self.assertTrue(any("可更新  1.0.0 → 1.1.0" in label.text() for label in first_card.findChildren(QLabel)))
        actions = {control.text(): control for control in first_card.findChildren(QPushButton)}
        self.assertEqual(set(actions), {"更新", "管理"})
        actions["管理"].click()
        manage = self.dialog(InstalledDialog)
        self.assertIsNotNone(manage)
        self.assertFalse(any(control.text().startswith("更新") for control in manage.findChildren(QPushButton)))
        manage.reject()

        manifest = self.version["manifest"]
        assert isinstance(manifest, dict)
        upgraded = package.build_package(self.folder, {**manifest, "version": latest["version"]})
        self.client.download.return_value = (
            upgraded,
            {
                **self.client.download.return_value[1],
                "version_id": latest["id"],
                "version": latest["version"],
                "file_size": len(upgraded),
                "sha256": hashlib.sha256(upgraded).hexdigest(),
            },
        )
        self.page.page_size = 12
        # An edit made after the card was rendered must be backed up at install time.
        notes = online["path"] / "notes.txt"
        notes.write_bytes(b"before update")
        actions["更新"].click()
        self.wait_installed()
        self.assertEqual(self.page.cards.count(), 2)
        self.assertEqual(self.page.manage_installed.text(), "管理已安装")
        updated = next(row for row in installer.installed() if row["work_id"] == 13)
        self.assertFalse(self.page.has_update(updated))
        self.assertFalse(updated["trusted"])
        self.assertEqual(updated["version"], "1.1.0")
        self.assertEqual(updated["id"], online["id"])
        self.assertEqual(next(store.BACKUPS.glob("*/notes.txt")).read_bytes(), b"before update")
        for index in range(self.page.cards.count()):
            item = self.page.cards.itemAt(index)
            assert item is not None
            card = item.widget()
            assert card is not None
            self.assertEqual([control.text() for control in card.findChildren(QPushButton)], ["管理"])
        manage = InstalledDialog(self.page, updated)
        manage.open()
        notes.write_bytes(b"before rollback")
        next(control for control in manage.findChildren(QPushButton) if control.text() == "回退版本").click()
        self.wait(lambda: self.dialog(InstalledDialog) is None and not self.page.jobs.callbacks)
        self.confirm.assert_not_called()
        self.assertIn(online, installer.installed())
        self.assertCountEqual(
            [path.read_bytes() for path in store.BACKUPS.glob("*/notes.txt")], [b"before update", b"before rollback"]
        )
        self.page.back_to_browse.click()
        self.wait(lambda: self.page.cards.count() == 1 and not self.page.managing_installed)

    def test_uninstall_still_confirms_file_deletion(self):
        row = installer.install(self.data)
        manage = InstalledDialog(self.page, row)
        manage.open()
        manage._uninstall()
        self.confirm.assert_called_once()
        self.assertTrue(row["path"].exists())
        self.confirm.return_value = True
        manage._uninstall()
        self.wait(lambda: self.dialog(InstalledDialog) is None and not self.page.jobs.callbacks)
        self.assertFalse(row["path"].exists())

    def test_update_check_failure_keeps_installed_management_available(self):
        self.wait(lambda: not self.page.checking)
        installer.install(*self.client.download.return_value)
        self.client.updates.side_effect = ValueError("offline")
        self.page.refresh()
        self.wait(lambda: not self.page.checking)
        self.assertIn("offline", self.page.sync_status.text())
        self.assertEqual(self.page.manage_installed.text(), "管理已安装")
        self.page.manage_installed.click()
        self.wait(lambda: self.page.cards.count() == 1)

    def test_detail_dialog_displays_subroutes_summary(self):
        base_manifest = self.work["manifest"]
        assert isinstance(base_manifest, dict)
        manifest = {
            **base_manifest,
            "type": "route",
            "route": {
                "area": 100000,
                "area_name": "新芽山谷、弗利斯城邦",
                "waypoint": 1000003,
                "waypoint_name": "森之节点",
                "segments": 3,
                "length_m": 120,
                "flying": True,
                "type": "shiny",
                "subroutes": [
                    {
                        "name": "北线",
                        "area": 100000,
                        "area_name": "新芽山谷",
                        "waypoint": 1000003,
                        "waypoint_name": "森之节点",
                        "segments": 1,
                        "length_m": 40,
                        "flying": False,
                    },
                    {
                        "name": "南线",
                        "area": 200000,
                        "area_name": "弗利斯城邦",
                        "waypoint": 2000001,
                        "waypoint_name": "城邦节点",
                        "segments": 2,
                        "length_m": 80,
                        "flying": True,
                    },
                ],
            },
        }
        self.work["type"] = "route"
        self.work["manifest"] = manifest
        self.version["manifest"] = manifest
        detail = DetailDialog(self.page, self.work)
        detail.open()
        self.wait(detail.install.isEnabled)
        text = detail.description.toPlainText()
        self.assertIn("2 条子路线", text)
        self.assertIn("1. 北线", text)
        self.assertIn("2. 南线", text)
        detail.reject()
