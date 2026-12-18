import json
import tempfile
import unittest
from pathlib import Path
from types import MappingProxyType
from unittest import mock

from src.account import store
from src.account.context import AccountScope


class TestAccountScopeStore(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.mkdtemp()
        self._store_path = str(Path(self._tmpdir) / "account_scoped_overrides.json")
        self._patcher = mock.patch.object(store, "_STORE_PATH", self._store_path)
        self._patcher.start()
        self.enterContext(mock.patch.object(store, "_LEGACY_STORE_PATH", str(Path(self._tmpdir) / "old.json")))
        self.enterContext(mock.patch.object(store, "_CACHE_MTIME", store._UNSET))
        self.enterContext(mock.patch.object(store, "_CACHE_DATA", store._new_store()))

    def tearDown(self):
        self._patcher.stop()
        import shutil

        shutil.rmtree(self._tmpdir, ignore_errors=True)

    def _write_store(self, data):
        Path(self._store_path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_load_overrides_empty(self):
        result = store.load_overrides()
        self.assertEqual(result["account_list_text"], "")
        self.assertEqual(result["account_registry"], {})
        self.assertEqual(result["accounts"], {})

    def test_sync_account_list_text_creates_accounts(self):
        summary = store.sync_account_list_text("user1\nuser2\nuser3")
        self.assertEqual(summary["created_count"], 3)
        self.assertEqual(summary["reused_count"], 0)

    def test_sync_account_list_text_reuses_existing(self):
        store.sync_account_list_text("user1\nuser2")
        summary = store.sync_account_list_text("user1\nuser2\nuser3")
        self.assertEqual(summary["created_count"], 1)
        self.assertEqual(summary["reused_count"], 2)

    def test_roster_is_not_the_identity_registry(self):
        store.sync_account_list_text("first\nfirst\nsecond")
        uid = store.account_key("first")
        self.assertEqual(store.get_account_list_text(), "first\nsecond")
        store.sync_account_list_text("second")
        self.assertEqual(store.get_account_list_text(), "second")
        self.assertEqual(store.account_label(uid), "first")
        store.sync_account_list_text("first")
        self.assertEqual(store.account_key("first"), uid)

    def test_legacy_identity_survives_reloads_and_missing_id_never_reads_another_account(self):
        self._write_store({"accounts": {"first": {"HomeDailyTask": {"自动孵蛋": True}}}})
        uid = store.account_key("first", store.load_overrides(force=True))
        self.assertEqual(store.account_key("first", store.load_overrides(force=True)), uid)
        self.assertEqual(store.get_account_task_overrides("unknown-id", "HomeDailyTask", account_name="first"), {})
        self.assertEqual(store.get_account_task_overrides(uid, "HomeDailyTask"), {"自动孵蛋": True})

    def test_ambiguous_name_is_never_resolved_by_sort_order(self):
        self._write_store({"account_registry": {"one": "same", "two": "same"}})
        with self.assertRaises(ValueError):
            store.account_key("same", store.load_overrides(force=True))

    def test_resolve_account_id(self):
        store.sync_account_list_text("testuser")
        account_id = store.resolve_account_id("testuser")
        self.assertTrue(account_id)
        self.assertTrue(account_id.startswith("acc_"))

    def test_resolve_account_id_not_found(self):
        self.assertEqual(store.resolve_account_id("nonexistent"), "")

    def test_login_snapshot_checks_identity_even_when_overrides_are_disabled(self):
        uid = store.resolve_account_id("first", create_if_missing=True)
        store.set_account_task_overrides(uid, "Task", {"count": 4})
        with self.assertRaisesRegex(ValueError, "identity changed"):
            AccountScope.load(uid, username="second", independent=False)
        scope = AccountScope.load(uid, username="first", independent=False)
        self.assertEqual((scope.account_id, scope.username), (uid, "first"))
        self.assertIsNone(scope.lookup)

    def test_account_cannot_change_which_login_or_global_controls_are_used(self):
        class Task:
            default_config = {
                "多账户模式": True,
                "多账户独立配置": True,
                "账号列表": "first",
                "生成汇总文件": False,
                "_private": False,
                "count": 1,
            }
            account_config_blacklist = {"生成汇总文件"}
            config = {"count": 2}

        store.set_account_task_overrides(
            "first",
            "Task",
            {
                "多账户模式": False,
                "多账户独立配置": False,
                "账号列表": "second",
                "生成汇总文件": True,
                "_private": True,
                "unknown": True,
                "count": "3",
            },
        )
        scope = AccountScope.load("first")
        self.assertEqual(scope.config_for(Task()), {**Task.default_config, "count": 3})

    def test_set_and_get_task_overrides(self):
        store.sync_account_list_text("user1")
        account_id = store.resolve_account_id("user1")
        store.set_account_task_overrides(account_id, "TestTask", {"key1": "value1"})
        overrides = store.get_account_task_overrides(account_id, "TestTask")
        self.assertEqual(overrides["key1"], "value1")

    def test_remove_task_overrides(self):
        store.sync_account_list_text("user1")
        account_id = store.resolve_account_id("user1")
        store.set_account_task_overrides(account_id, "TestTask", {"key1": "value1"})
        store.remove_account_task_overrides(account_id, "TestTask")
        overrides = store.get_account_task_overrides(account_id, "TestTask")
        self.assertEqual(overrides, {})

    def test_atomic_write(self):
        store.sync_account_list_text("user1")
        self.assertTrue(Path(self._store_path).exists())
        data = json.loads(Path(self._store_path).read_text(encoding="utf-8"))
        self.assertIn("account_registry", data)

    def test_save_read_only_mappings_preserves_registry_and_overrides(self):
        store.sync_account_list_text("user1")
        key = store.resolve_account_id("user1")
        store.set_account_task_overrides(key, "TestTask", {"items": ["first", "second"]})
        expected = store.load_overrides(force=True)
        task = MappingProxyType(expected["accounts"][key]["TestTask"])
        data = MappingProxyType(
            {
                "account_list_text": expected["account_list_text"],
                "account_registry": MappingProxyType({key: MappingProxyType(expected["account_registry"][key])}),
                "accounts": MappingProxyType({key: MappingProxyType({"TestTask": task})}),
            }
        )

        self.assertEqual(store.save_overrides(data), expected)
        self.assertEqual(store.load_overrides(force=True), expected)

    def test_invalid_save_leaves_existing_store_intact(self):
        store.sync_account_list_text("user1")
        path = Path(self._store_path)
        original = path.read_bytes()
        self.assertRaises(TypeError, store.save_overrides, [])
        self.assertEqual(path.read_bytes(), original)

    def test_corrupt_file_backup(self):
        Path(self._store_path).write_text("NOT JSON {{{", encoding="utf-8")
        with self.assertRaises(RuntimeError):
            store.load_overrides(force=True)
        self.assertTrue(Path(f"{self._store_path}.corrupt").exists())

    def test_load_overrides_accepts_utf8_bom_without_moving_valid_file(self):
        path = Path(self._store_path)
        raw = json.dumps({"account_list_text": "测试用户"}, ensure_ascii=False).encode("utf-8-sig")
        path.write_bytes(raw)

        self.assertEqual(store.load_overrides(force=True)["account_list_text"], "测试用户")
        self.assertEqual(path.read_bytes(), raw)
        self.assertFalse(path.with_suffix(".json.corrupt").exists())
        store.set_account_task_overrides("测试用户", "TestTask", {"count": 2})
        self.assertEqual(store.get_account_task_overrides("测试用户", "TestTask"), {"count": 2})

    def test_invalid_utf8_is_backed_up_during_update_without_running_updater(self):
        path = Path(self._store_path)
        raw = b'{"account_list_text":"\xff"}'
        path.write_bytes(raw)
        updater = mock.Mock()

        with self.assertRaisesRegex(RuntimeError, "已备份到"):
            store.update_overrides(updater)

        updater.assert_not_called()
        self.assertFalse(path.exists())
        self.assertEqual(path.with_suffix(".json.corrupt").read_bytes(), raw)

    def test_second_corrupt_file_does_not_overwrite_existing_backup(self):
        path = Path(self._store_path)
        first_backup = path.with_suffix(".json.corrupt")
        path.write_bytes(b'{"accounts": {"old":')
        with self.assertRaisesRegex(RuntimeError, "已备份到"):
            store.load_overrides(force=True)

        path.write_bytes(b"[]")
        with self.assertRaisesRegex(RuntimeError, "已备份到") as error:
            store.load_overrides(force=True)

        self.assertFalse(path.exists())
        self.assertEqual(first_backup.read_bytes(), b'{"accounts": {"old":')
        backups = list(path.parent.glob("account_scoped_overrides.json.corrupt-*"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), b"[]")
        self.assertIn(str(backups[0]), str(error.exception))

    def test_failed_backup_leaves_original_and_reports_failure(self):
        path = Path(self._store_path)
        path.write_bytes(b"not JSON")
        with (
            mock.patch.object(store.os, "replace", side_effect=PermissionError("locked")),
            self.assertRaisesRegex(RuntimeError, "备份失败") as error,
        ):
            store.load_overrides(force=True)

        self.assertNotIn("已备份到", str(error.exception))
        self.assertEqual(path.read_bytes(), b"not JSON")
        self.assertEqual(list(path.parent.glob("*.corrupt*")), [])

    def test_read_permission_error_is_not_treated_as_corruption(self):
        path = Path(self._store_path)
        path.write_bytes(b"{}")
        with (
            mock.patch.object(store, "open", side_effect=PermissionError("locked"), create=True),
            self.assertRaises(PermissionError),
        ):
            store.load_overrides(force=True)

        self.assertEqual(path.read_bytes(), b"{}")
        self.assertEqual(list(path.parent.glob("*.corrupt*")), [])


if __name__ == "__main__":
    unittest.main()
