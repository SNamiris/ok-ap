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
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self._store_path = str(root / "account_scoped_overrides.json")
        self.enterContext(mock.patch.object(store, "_STORE_PATH", self._store_path))
        self.enterContext(mock.patch.object(store, "_CACHE_MTIME", store._UNSET))
        self.enterContext(mock.patch.object(store, "_CACHE_DATA", store._new_store()))

    def _write_store(self, data):
        Path(self._store_path).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def test_load_overrides_empty(self):
        result = store.load_overrides()
        self.assertEqual(result, store._new_store())
        self.assertEqual(store.registered_accounts(), {})
        self.assertFalse(Path(self._store_path).exists())

    def test_read_only_snapshot_uses_only_its_path_and_registered_ids(self):
        path = Path(self._store_path).with_name("other.json")
        uid = "acc_0123456789ab"
        data = {
            "account_registry": {uid: {"username": "first", "aliases": ["before"]}},
            "accounts": {
                uid: {"Task": {"count": 2}},
                "first": {"Task": {"count": 7}},
                "before": {"Task": {"count": 9}},
            },
        }
        original = json.dumps(data).encode("utf-8-sig")
        path.write_bytes(original)
        with (
            mock.patch.object(store, "_register", side_effect=AssertionError),
            mock.patch.object(store, "_write_lock", side_effect=AssertionError),
        ):
            self.assertEqual(store.read_account_snapshot(), store._new_store())
            snapshot = store.read_account_snapshot(path)
            self.assertEqual(snapshot["accounts"], {uid: {"Task": {"count": 2}}})
            self.assertEqual(snapshot["account_registry"], {uid: {"username": "first"}})
            with self.assertRaises(store.UnregisteredAccountError):
                store.resolve_registered_account("before", snapshot)
            snapshot["account_registry"].clear()
            self.assertEqual(store.registered_accounts(path), {uid: "first"})
            self.assertEqual(list(path.parent.iterdir()), [path])
            self.assertEqual(path.read_bytes(), original)
            self.assertIs(store._CACHE_MTIME, store._UNSET)

    def test_snapshot_invalid_input_does_not_move_or_repair(self):
        path = Path(self._store_path)
        for invalid in (b"not json", b"\xff", b"[]", b'{"account_registry": []}', b'{"accounts": null}'):
            with self.subTest(invalid=invalid):
                path.write_bytes(invalid)
                with self.assertRaises(ValueError):
                    store.read_account_snapshot()
                self.assertEqual(path.read_bytes(), invalid)
                self.assertFalse(list(path.parent.glob("*.corrupt*")))
        with (
            mock.patch.object(store, "open", side_effect=PermissionError("locked"), create=True),
            self.assertRaises(PermissionError),
        ):
            store.read_account_snapshot()

    def test_snapshot_matches_fresh_overrides_and_does_not_share_nested_data(self):
        uid = store.resolve_account_id("first", create_if_missing=True)
        store.set_account_task_overrides(uid, "Task", {"items": ["a"]})
        expected = store.load_overrides()
        actual = store.read_account_snapshot()
        self.assertEqual(actual, expected)
        actual["accounts"][uid]["Task"]["items"] = ["b"]
        self.assertEqual(store.load_overrides(), expected)
        self.assertEqual(store.read_account_snapshot(), expected)

    def test_snapshot_cannot_repair_or_overwrite_a_broken_identity(self):
        uid = "acc_00000000000a"
        for record in ({"aliases": ["old"]}, {"username": 123}, {"username": " "}, "name", {"username": "a,b"}):
            self._write_store({"account_registry": {uid: record}})
            with self.subTest(record=record), self.assertRaises(ValueError):
                store.read_account_snapshot()
        Path(self._store_path).write_text(f'{{"account_registry":{{"{uid}":"a","{uid}":"b"}}}}', encoding="utf-8")
        with self.assertRaises(ValueError):
            store.read_account_snapshot()

    def test_only_unique_current_names_and_safe_ids_can_be_selected(self):
        first, second, third = "acc_00000000000a", "acc_00000000000b", "acc_00000000000c"
        self._write_store(
            {
                "account_registry": {
                    first: {"username": "first"},
                    second: {"username": "same"},
                    third: {"username": "same"},
                }
            }
        )
        data = store.read_account_snapshot()
        for key in (first, " first "):
            self.assertEqual(store.resolve_registered_account(key, data), first)
        for key in (second, third, "same"):
            with self.subTest(key=key), self.assertRaises(ValueError) as error:
                store.resolve_registered_account(key, data)
            self.assertNotIsInstance(error.exception, store.UnregisteredAccountError)
        self.assertEqual(store.registered_accounts(), {first: "first"})
        for uid in ("../bad", "acc_00000000000F", "acc_1", first + " ", None):
            with self.subTest(uid=uid):
                self.assertFalse(store.is_account_id(uid))
                self._write_store({"account_registry": {uid: {"username": "name"}}})
                with self.assertRaises(ValueError):
                    store.read_account_snapshot()

    def test_sync_account_list_text_creates_accounts(self):
        summary = store.sync_account_list_text("user1\nuser2\nuser3")
        self.assertEqual(summary["created_count"], 3)
        self.assertEqual(summary["reused_count"], 0)

    def test_sync_account_list_text_reuses_existing(self):
        store.sync_account_list_text("user1\nuser2")
        summary = store.sync_account_list_text("user1\nuser2\nuser3")
        self.assertEqual(summary["created_count"], 1)
        self.assertEqual(summary["reused_count"], 2)

    def test_removal_revokes_selection_and_readding_reuses_id_and_settings(self):
        store.sync_account_list_text("first\nfirst\nsecond")
        uid = store.resolve_account_id("first")
        second = store.resolve_account_id("second")
        store.set_account_task_overrides(uid, "Task", {"count": 2})
        self.assertEqual(list(store.registered_accounts().values()), ["first", "second"])
        store.sync_account_list_text("second")
        self.assertEqual(store.registered_accounts(), {second: "second"})
        self.assertEqual(store.resolve_account_id("first"), "")
        self.assertEqual(store.read_account_snapshot()["inactive_account_ids"], {"first": uid})
        self.assertEqual(store.get_account_task_overrides(uid, "Task"), {})
        for key in ("first", uid):
            with self.assertRaises(store.UnregisteredAccountError):
                store.resolve_registered_account(key, store.read_account_snapshot())
        with self.assertRaises(store.UnregisteredAccountError):
            AccountScope.load(uid)
        summary = store.sync_account_list_text("first")
        self.assertEqual(summary["reused_count"], 1)
        self.assertEqual(store.resolve_account_id("first"), uid)
        self.assertEqual(store.get_account_task_overrides(uid, "Task"), {"count": 2})
        self.assertEqual(store.registered_accounts(), {uid: "first"})

    def test_reordering_the_only_roster_is_persisted_without_changing_ids(self):
        store.sync_account_list_text("first\nsecond")
        before = store.registered_accounts()
        store.sync_account_list_text("second\nfirst")
        self.assertEqual(list(store.registered_accounts()), list(reversed(before)))
        self.assertEqual(list(store.registered_accounts().values()), ["second", "first"])
        self.assertNotIn("account_list_text", json.loads(Path(self._store_path).read_bytes()))

    def test_only_plain_usernames_are_registered(self):
        summary = store.sync_account_list_text("first,secret\nsecond，secret\nacc_0123456789ab\n valid ")
        self.assertEqual(summary["invalid_count"], 3)
        self.assertEqual(list(store.registered_accounts().values()), ["valid"])
        self.assertNotIn("secret", Path(self._store_path).read_text("utf-8"))

    def test_name_keyed_overrides_and_labels_never_create_accounts(self):
        self._write_store({"accounts": {"first": {"Task": {"count": 3}}}})
        original = Path(self._store_path).read_bytes()
        self.assertEqual(store.load_overrides(force=True), store._new_store())
        for key in ("first", "acc_0123456789ab"):
            with self.assertRaises(store.UnregisteredAccountError):
                store.set_account_task_overrides(key, "Task", {"count": 2})
            with self.assertRaises(store.UnregisteredAccountError):
                store.remove_account_task_overrides(key, "Task")
            with self.assertRaises(ValueError):
                AccountScope.load(key)
        self.assertEqual(Path(self._store_path).read_bytes(), original)
        self.assertEqual(store.registered_accounts(), {})

    def test_resolve_account_id(self):
        store.sync_account_list_text("testuser")
        account_id = store.resolve_account_id("testuser")
        self.assertTrue(account_id)
        self.assertTrue(account_id.startswith("acc_"))

    def test_resolve_account_id_not_found(self):
        self.assertEqual(store.resolve_account_id("nonexistent"), "")

    def test_execution_requires_a_stable_id_and_freezes_one_snapshot(self):
        class Task:
            default_config = {"count": 1, "items": []}
            config = {"count": 2}

        uid = store.resolve_account_id("first", create_if_missing=True)
        store.set_account_task_overrides(uid, "Task", {"count": 4, "items": ["a"]})
        with self.assertRaises(ValueError):
            AccountScope.load("first")
        data = store.read_account_snapshot()
        scope = AccountScope.from_snapshot(uid, data)
        items = data["accounts"][uid]["Task"]["items"]
        assert isinstance(items, list)
        items.append("b")
        self.assertEqual((scope.account_id, scope.username), (uid, "first"))
        self.assertEqual(scope.config_for(Task()), {"count": 4, "items": ["a"]})
        self.assertEqual(scope.config_for(Task(), {"count": 5})["count"], 5)
        self.assertEqual(AccountScope.load("").config_for(Task()), {"count": 2, "items": []})
        with mock.patch("src.account.context.deepcopy", side_effect=AssertionError):
            plain = AccountScope.from_snapshot(uid, data, use_overrides=False)
        self.assertEqual((plain.account_id, plain.username), (uid, "first"))
        self.assertIsNone(plain.lookup)
        self.assertEqual(plain.config_for(Task()), {"count": 2, "items": []})

    def test_account_overrides_skip_private_unknown_and_excluded_settings(self):
        class Task:
            default_config = {"生成汇总文件": False, "_private": False, "count": 1}
            account_config_blacklist = {"生成汇总文件"}
            config = {"count": 2}

        uid = store.resolve_account_id("first", create_if_missing=True)
        store.set_account_task_overrides(
            uid, "Task", {"生成汇总文件": True, "_private": True, "unknown": True, "count": "3"}
        )
        self.assertEqual(AccountScope.load(uid).config_for(Task()), {**Task.default_config, "count": 3})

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
                "inactive_account_ids": MappingProxyType(expected["inactive_account_ids"]),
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
        data = {"account_registry": {"acc_0123456789ab": {"username": "测试用户"}}}
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8-sig")
        path.write_bytes(raw)

        self.assertEqual(store.load_overrides(force=True)["account_registry"], data["account_registry"])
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
