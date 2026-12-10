"""Exercise the real Qt dialogs and installer in an isolated working directory."""

import hashlib
import time
import unittest
from contextlib import chdir
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from ok.ui.qt.kit.theme import Theme, theme
from PIL import Image
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from src.gui.workshop_detail import DetailDialog
from src.gui.workshop_dialogs import Jobs, LoginDialog, PublishDialog, SourceDialog, SubmissionDialog
from src.gui.workshop_tab import InstalledDialog, WorkshopTab
from src.workshop import installer, package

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

    def test_search_details_install_review_and_revoke_trust(self):
        self.page.query.setText("AP-13")
        self.page._reset()
        self.wait(lambda: self.page.cards.count() == 1)
        self.client.catalog.assert_any_call(scope="all", sort="updated", q="AP-13", page=1, limit=12)
        detail = DetailDialog(self.page, self.work)
        detail.open()
        self.wait(detail.install.isEnabled)
        self.assertTrue(detail.author_actions.isVisible())
        detail.source.click()
        self.wait(lambda: self.dialog(SourceDialog))
        source = self.dialog(SourceDialog)
        self.assertIn("must not execute", source.editor.toPlainText())
        source.reject()
        detail.install.click()
        self.wait(lambda: self.dialog(InstalledDialog))
        self.assertFalse(installer.installed()[0]["trusted"])
        self.dialog(InstalledDialog)._review()
        self.wait(lambda: self.dialog(SourceDialog))
        self.dialog(SourceDialog).accept()
        self.wait(lambda: self.dialog(InstalledDialog) is None)
        row = installer.installed()[0]
        self.assertTrue(row["trusted"])
        manage = InstalledDialog(self.page, row)
        manage.open()
        manage._trust(None)
        self.wait(lambda: self.dialog(InstalledDialog) is None)
        self.assertFalse(installer.installed()[0]["trusted"])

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
        with (
            patch("src.gui.workshop_tab.QFileDialog.getOpenFileName", return_value=(destination, "")),
            patch("src.gui.workshop_tab.confirm", return_value=True),
        ):
            self.page._import()
            self.wait(lambda: self.dialog(InstalledDialog))
        self.assertIsNone(installer.installed()[0]["work_id"])
        self.assertFalse(installer.installed()[0]["trusted"])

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
        self.assertEqual(package.inspect_package(data)["manifest"]["version"], "1.0.1")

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
        self.assertFalse(row["trusted"])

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
