import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from ok.util.config import Config

from src.account import store
from src.core.config_migration import migrate_config_file_keys, migrate_hatch_config
from src.home.hatch_config import COLLECT, FILTERED, HATCH_KEYS, HOME_KEYS, MODE, ORDERED, REFILL, SPECIAL, STRATEGY
from src.tasks.onetime.home_daily_task import HomeDailyTask
from src.tasks.onetime.home_hatch_task import HomeHatchTask


class HatchMigrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(Config, "config_folder", str(self.root)))
        self.enterContext(patch.object(store, "_STORE_PATH", str(self.root / "accounts.json")))
        self.enterContext(patch.object(store, "_LEGACY_STORE_PATH", str(self.root / "old_accounts.json")))
        self.enterContext(patch.object(store, "_CACHE_MTIME", store._UNSET))
        self.enterContext(patch.object(store, "_CACHE_DATA", store._new_store()))
        self.home = self.root / "HomeDailyTask.json"
        self.hatch = self.root / "HomeHatchTask.json"
        self.incubate = self.root / "HomeIncubateTask.json"

    def test_clean_install_and_legacy_task_keys(self):
        migrate_hatch_config()
        self.assertFalse(self.hatch.exists())
        self.home.write_text('{"自动孵化桩": false, "自动买种子": true}', encoding="utf8")
        self.hatch.write_text('{"孵化带特殊标志的蛋": true}', encoding="utf8")
        migrate_config_file_keys("HomeDailyTask", HOME_KEYS)
        migrate_config_file_keys("HomeHatchTask", HATCH_KEYS)
        self.assertIs(json.loads(self.home.read_text("utf8"))["自动孵化"], False)
        self.assertIs(json.loads(self.hatch.read_text("utf8"))[SPECIAL], True)

    def test_global_settings_preserve_current_selection_and_legacy_priority(self):
        self.incubate.write_text('{"孵化带特殊标志的蛋": true}', encoding="utf8")
        for flags, mode, strategy in (
            ({"自动孵蛋": False}, COLLECT, FILTERED),
            ({"自动孵蛋": True}, REFILL, ORDERED),
            ({"孵蛋": True}, REFILL, FILTERED),
            ({"孵蛋": True, "自动孵蛋": True}, REFILL, FILTERED),
        ):
            with self.subTest(flags=flags):
                self.home.write_text(json.dumps(flags), encoding="utf8")
                self.hatch.write_text("{}", encoding="utf8")
                migrate_hatch_config()
                self.assertEqual(
                    json.loads(self.hatch.read_text("utf8")), {MODE: mode, STRATEGY: strategy, SPECIAL: True}
                )
        self.hatch.write_text(json.dumps({MODE: COLLECT, SPECIAL: False, STRATEGY: ORDERED}), encoding="utf8")
        before = {p: p.read_bytes() for p in self.root.glob("*.json")}
        migrate_hatch_config()
        self.assertEqual({p: p.read_bytes() for p in self.root.glob("*.json")}, before)

    def test_per_account_settings_survive_migration_and_can_be_cleared(self):
        self.home.write_text('{"自动孵蛋": true, "孵蛋": true}', encoding="utf8")
        store.set_account_task_overrides(
            "a", "HomeDailyTask", {"自动孵化桩": False, "孵蛋": "关闭", "自动买种子": True}
        )
        store.set_account_task_overrides("a", "HomeIncubateTask", {"孵化带特殊标志的蛋": "开启"})
        store.set_account_task_overrides("b", "HomeDailyTask", {"孵蛋": False, "自动孵蛋": False})
        store.set_account_task_overrides("b", "HomeHatchTask", {SPECIAL: False})
        store.set_account_task_overrides("c", "HomeIncubateTask", {"孵化带特殊标志的蛋": True})
        migrate_hatch_config()
        self.assertEqual(
            store.get_account_task_overrides("a", "HomeDailyTask"), {"自动孵化": False, "自动买种子": True}
        )
        self.assertEqual(
            store.get_account_task_overrides("a", "HomeHatchTask"), {MODE: REFILL, STRATEGY: ORDERED, SPECIAL: True}
        )
        self.assertEqual(
            store.get_account_task_overrides("b", "HomeHatchTask"), {MODE: COLLECT, STRATEGY: FILTERED, SPECIAL: False}
        )
        self.assertEqual(store.get_account_task_overrides("c", "HomeHatchTask"), {SPECIAL: True})
        store.remove_account_task_overrides("a", "HomeHatchTask")
        migrate_hatch_config()
        self.assertFalse(store.get_account_task_overrides("a", "HomeHatchTask"))

    def test_loading_either_task_first_migrates_before_framework_pruning(self):
        for hatch_first in (True, False):
            with self.subTest(hatch_first=hatch_first):
                self.home.write_text('{"自动孵化桩": false, "自动孵蛋": true, "自动添加种子": true}', encoding="utf8")
                self.incubate.write_text('{"孵化带特殊标志的蛋": true}', encoding="utf8")
                self.hatch.write_text("{}", encoding="utf8")
                app = SimpleNamespace(tr=str)
                home = HomeDailyTask(Mock(), app)
                hatch = HomeHatchTask(Mock(), app)
                for task in (hatch, home) if hatch_first else (home, hatch):
                    task.load_config()
                self.assertEqual(dict(home.config), {"自动孵化": False, "自动买种子": False, "自动添加种子": True})
                self.assertEqual(dict(hatch.config), {MODE: REFILL, STRATEGY: ORDERED, SPECIAL: True})
                hatch.config[MODE] = COLLECT
                hatch.config[SPECIAL] = False
                home.load_config()
                hatch.load_config()
                self.assertEqual(hatch.config[MODE], COLLECT)
                self.assertFalse(hatch.config[SPECIAL])
