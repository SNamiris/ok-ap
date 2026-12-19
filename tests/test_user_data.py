import json
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import numpy as np
from ok.util.config import Config

from src.account import store as accounts
from src.config import config
from src.core.user_data import ACCOUNT_OVERRIDES_FILE
from src.data.char_templates import CharTemplateStore
from src.super_queue.scheduler import Done
from src.tasks.daily.daily_summary import summarize_group
from src.tasks.onetime.daily_task import DailyTask


class TestUserData(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(chdir(root))
        self.enterContext(
            patch.multiple(
                accounts,
                _STORE_PATH=str(root / ACCOUNT_OVERRIDES_FILE),
                _CACHE_MTIME=object(),
                _CACHE_DATA={},
                _TASK_DEFAULTS={},
            )
        )

    def test_first_start_preserves_registrations_and_replaces_legacy_values_with_defaults(self):
        first, inactive = "acc_123456789abc", "acc_abcdef456789"
        path = Path(ACCOUNT_OVERRIDES_FILE)
        path.parent.mkdir(parents=True)
        original = {
            "account_registry": {first: {"username": "first"}},
            "inactive_account_ids": {"retired": inactive},
            "accounts": {
                first: {"DailyTask": {"自动买种子": True}},
                inactive: {"HomeHatchTask": {"孵化模式": "领取并补蛋"}},
            },
        }
        old_bytes = json.dumps(original, ensure_ascii=False).encode("utf-8-sig")
        path.write_bytes(old_bytes)
        self.assertEqual(accounts.registered_accounts(), {first: "first"})
        self.assertEqual(accounts.get_account_task_overrides(first, "DailyTask"), {})
        self.assertEqual(path.read_bytes(), old_bytes)
        defaults = {"DailyTask": {"自动买种子": False}, "HomeHatchTask": {"孵化模式": "仅领取"}}
        with patch.object(Path, "read_bytes", side_effect=PermissionError), self.assertRaises(PermissionError):
            accounts.initialize_task_settings(defaults)
        self.assertEqual(path.read_bytes(), old_bytes)
        self.assertFalse(accounts.get_task_defaults("DailyTask"))
        current = accounts.initialize_task_settings(defaults)
        self.assertEqual(current["accounts"], {first: defaults, inactive: defaults})
        self.assertEqual(current["inactive_account_ids"], original["inactive_account_ids"])
        self.assertEqual(json.loads(path.read_bytes()), {"task_settings_version": 1, **current})
        (backup,) = path.parent.glob(f"{path.name}.legacy-*.bak")
        self.assertEqual(backup.read_bytes(), old_bytes)
        with patch.object(accounts, "_atomic_write_json", side_effect=AssertionError):
            self.assertEqual(accounts.initialize_task_settings(defaults), current)
        accounts.sync_account_list_text("retired\nsecond")
        self.assertEqual(accounts.resolve_account_id("retired"), inactive)
        second = accounts.resolve_account_id("second")
        self.assertEqual(accounts.read_account_snapshot()["accounts"][second], defaults)
        self.assertEqual(list(path.parent.glob(f"{path.name}.legacy-*.bak")), [backup])

    def test_account_settings_are_independent_and_reset_to_the_current_template(self):
        defaults = {"DailyTask": {"自动孵化": True, "自动买种子": False}, "Route": {"顺序": ["a"]}}
        accounts.initialize_task_settings(defaults)
        first = accounts.resolve_account_id("first", create_if_missing=True)
        second = accounts.resolve_account_id("second", create_if_missing=True)
        defaults["Route"]["顺序"].append("b")
        snapshot = accounts.load_overrides()
        selected = snapshot["accounts"][first]["Route"]["顺序"]
        assert isinstance(selected, list)
        selected.append("c")
        self.assertEqual(snapshot["accounts"][second]["Route"]["顺序"], ["a"])
        self.assertEqual(accounts.get_account_task_overrides(first, "Route"), {"顺序": ["a"]})
        self.assertEqual(accounts.get_task_defaults("Route"), {"顺序": ["a"]})
        accounts.set_account_task_overrides(first, "DailyTask", {"自动孵化": False})
        accounts.set_account_task_overrides(first, "Route", {"顺序": []})
        accounts.sync_account_list_text("second")
        with self.assertRaises(accounts.UnregisteredAccountError):
            accounts.reset_account_settings(first)
        defaults["DailyTask"]["一键家园订单"] = False
        defaults["OtherTask"] = {"enabled": True}
        accounts.initialize_task_settings(defaults)
        accounts.sync_account_list_text("second\nfirst")
        self.assertEqual(accounts.resolve_account_id("first"), first)
        current = accounts.read_account_snapshot()["accounts"]
        self.assertEqual(current[first]["DailyTask"], {"自动孵化": False, "自动买种子": False, "一键家园订单": False})
        self.assertEqual(current[first]["OtherTask"], {"enabled": True})
        self.assertEqual(current[first]["Route"], {"顺序": []})
        self.assertEqual(current[second]["Route"], {"顺序": ["a"]})
        reset = accounts.reset_account_settings(first, "DailyTask")["accounts"]
        self.assertEqual(reset[first]["DailyTask"], defaults["DailyTask"])
        self.assertEqual(reset[first]["Route"], {"顺序": []})
        accounts.reset_account_settings(first)
        self.assertEqual(accounts.load_overrides(force=True)["accounts"][first], defaults)
        self.assertEqual(accounts.read_account_snapshot()["accounts"][second], current[second])

    def test_startup_and_concurrent_account_edits_keep_latest_settings(self):
        accounts.sync_account_list_text("first\nsecond")
        first, second = accounts.registered_accounts()
        defaults = {"DailyTask": {"自动孵化": True, "自动买种子": False}}

        def edit(uid, key, value):
            def apply(data):
                data["accounts"][uid]["DailyTask"][key] = value
                return data

            accounts.update_overrides(apply)

        accounts.initialize_task_settings(defaults)
        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [
                pool.submit(edit, first, "自动孵化", False),
                pool.submit(edit, first, "自动买种子", True),
                pool.submit(edit, second, "自动买种子", True),
                pool.submit(accounts.initialize_task_settings, defaults),
            ]
            for future in futures:
                future.result(timeout=5)
        current = accounts.read_account_snapshot()["accounts"]
        self.assertEqual(current[first]["DailyTask"], {"自动孵化": False, "自动买种子": True})
        self.assertEqual(current[second]["DailyTask"], {"自动孵化": True, "自动买种子": True})

    def test_framework_locations_and_project_feature_writes(self):
        self.assertEqual(config["config_folder"], "configs")
        self.assertEqual(config["screenshots_folder"], "screenshots")
        folders = ("configs", "logs", "screenshots", "ok_tasks", "ok_import")
        for folder in folders:
            Path(folder).mkdir()
            (Path(folder) / "existing").write_bytes(b"keep")
        with patch.object(Config, "config_folder", config["config_folder"]):
            Config("DailyTask", {"setting": 1})
        accounts.load_overrides()
        templates = CharTemplateStore()
        self.assertEqual(templates.templates(), ())
        self.assertFalse(Path("user_data").exists())

        accounts.sync_account_list_text("demo")
        (key,) = templates.add([(np.zeros((56, 56, 3), dtype=np.uint8), "Starborn")])
        task = DailyTask(Mock(), Mock(tr=str))
        task.config = dict(task.default_config)
        task.log_info = Mock()
        task.write_summary(summarize_group(task.summary_sections, {"家园每日": [Done()]}, account_user="demo"))

        data = Path("user_data")
        self.assertEqual({p.name for p in data.iterdir()}, {"char", "configs", "reports"})
        self.assertEqual({p.name for p in (data / "configs").iterdir()}, {"account_scoped_overrides.json"})
        self.assertTrue((data / "char" / f"{key}.png").is_file())
        self.assertEqual(json.loads((data / "char/bindings.json").read_bytes()), {key: "Starborn"})
        (report,) = (data / "reports").rglob("*.txt")
        content = report.read_text("utf-8")
        self.assertIn("账号: demo", content)
        self.assertIn("成功任务:\n  家园每日", content)
        self.assertTrue(Path("configs/DailyTask.json").is_file())
        for folder in folders:
            self.assertFalse(Path(folder).is_symlink() or Path(folder).is_junction())
            self.assertEqual((Path(folder) / "existing").read_bytes(), b"keep")
