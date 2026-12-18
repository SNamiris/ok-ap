import json
import unittest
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
        self.legacy = root / "configs" / "account_scoped_overrides.json"
        self.stored = root / ACCOUNT_OVERRIDES_FILE
        self.enterContext(
            patch.multiple(
                accounts,
                _STORE_PATH=str(self.stored),
                _CACHE_MTIME=object(),
                _CACHE_DATA={},
            )
        )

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
        task = object.__new__(DailyTask)
        task.name = "DailyTask"
        task.config = {}
        task.log_info = Mock()
        task.tr = Mock(side_effect=str)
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

    def test_account_registration_never_reads_or_moves_framework_files(self):
        self.legacy.parent.mkdir()
        self.legacy.write_text('{"accounts":{"alice":{"DailyTask":{"size":3}}}}', encoding="utf-8")
        original = self.legacy.read_bytes()
        sibling = self.legacy.with_name("devices.json")
        sibling.write_bytes(b"original")
        self.assertEqual(accounts.read_account_snapshot(), accounts._new_store())
        self.assertEqual(accounts.load_overrides(), accounts._new_store())
        accounts.sync_account_list_text("alice\nbob")
        self.assertEqual(accounts.get_account_task_overrides("alice", "DailyTask"), {})
        self.assertEqual(list(accounts.registered_accounts().values()), ["alice", "bob"])
        self.assertTrue(self.stored.is_file())
        self.assertEqual(self.legacy.read_bytes(), original)
        self.assertEqual(sibling.read_bytes(), b"original")

    def test_default_char_store_migrates_portraits_and_bindings_together(self):
        old = CharTemplateStore(Path("user_data/chara"))
        portrait = np.zeros((56, 56, 3), dtype=np.uint8)
        named, default = old.add([(portrait, "Starborn"), (portrait, None)])
        old.index.write_text(json.dumps({named: "Starborn", default: "BaseChara"}), encoding="utf-8")
        files = {path.name: path.read_bytes() for path in old.directory.iterdir()}

        current = CharTemplateStore()
        with patch.object(Path, "rename", side_effect=PermissionError), self.assertRaises(PermissionError):
            current.templates()
        self.assertFalse(current.directory.exists())
        self.assertTrue(old.index.is_file())

        self.assertEqual(
            [(t.uuid, t.char_name) for t in current.templates()], [(named, "Starborn"), (default, "BaseChar")]
        )
        self.assertFalse(old.directory.exists())
        self.assertEqual({path.name: path.read_bytes() for path in current.directory.iterdir()}, files)
        current.bind(named, "Starborn")
        self.assertEqual(json.loads(current.index.read_bytes()), {named: "Starborn", default: "BaseChar"})

    def test_existing_char_store_takes_precedence_when_both_directories_exist(self):
        portrait = np.zeros((56, 56, 3), dtype=np.uint8)
        current = CharTemplateStore()
        (new_key,) = current.add([(portrait, "Starborn")])
        old = CharTemplateStore(Path("user_data/chara"))
        (old_key,) = old.add([(portrait, None)])
        self.assertEqual([t.uuid for t in CharTemplateStore().templates()], [new_key])
        self.assertEqual([t.uuid for t in old.templates()], [old_key])
