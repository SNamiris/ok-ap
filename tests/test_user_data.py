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
        self.enterContext(
            patch.multiple(
                accounts,
                _STORE_PATH=str(root / ACCOUNT_OVERRIDES_FILE),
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
