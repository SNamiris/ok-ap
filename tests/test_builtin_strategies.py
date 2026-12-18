"""No user scripts are needed to identify, select or start built-in behaviors."""

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from src.core import local_meta, strategies
from src.core.strategies import builtin_strategy, legacy_template, uses_builtin


class BuiltinStrategies(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.meta = self.folder / "meta.py"

    def test_registry_limits_selection_and_identifies_risks(self):
        from src.patrol import PatrolScheduler
        from src.route.collect_scheduler import CollectScheduler
        from src.route.shiny_scheduler import ShinyScheduler

        for kind, key, cls, dangerous in (
            ("route", "shiny", ShinyScheduler, True),
            ("route", "collect", CollectScheduler, False),
            ("patrol", "", PatrolScheduler, False),
        ):
            entry = builtin_strategy(kind, key)
            self.assertIs(entry.scheduler, cls)
            self.assertTrue(entry.retry_safe)
            self.assertEqual(entry.may_kill_special_kibo, dangerous)
        for kind, key in (("combat", ""), ("patrol", "shiny"), ("route", ""), ("route", "extra.Local")):
            with self.assertRaises(ValueError):
                builtin_strategy(kind, key)

    def test_missing_script_is_read_only_and_does_not_load_a_package(self):
        for kind in ("route", "patrol"):
            verify = Mock()
            with (
                patch.object(local_meta, "_load", side_effect=AssertionError),
                local_meta.strategy_package(kind, self.folder, before_load=verify) as (meta, source),
            ):
                self.assertIsNone(meta)
                self.assertEqual(source, self.folder)
                verify.assert_called_once_with(False, self.folder)
            self.assertFalse(list(self.folder.iterdir()))

    def test_historical_bodies_are_exact_except_formatting_and_comments(self):
        for kind in ("route", "patrol"):
            old = (Path(strategies.__file__).parents[1] / kind / "default_meta.py").read_bytes()
            self.assertTrue(legacy_template(kind, old))
            self.assertTrue(legacy_template(kind, b"\xef\xbb\xbf# note\r\n" + old))
            self.assertFalse(legacy_template(kind, old + b"\nEXTRA = True\n"))
            self.meta.write_bytes(old)
            self.assertTrue(uses_builtin(kind, self.folder))
            # A script in a work downloaded as code still goes through normal code review.
            self.assertFalse(uses_builtin(kind, self.folder, managed=True))
            with (
                patch.object(local_meta, "_load", side_effect=AssertionError),
                local_meta.strategy_package(kind, self.folder) as (meta, _),
            ):
                self.assertIsNone(meta)
        self.assertFalse(legacy_template("patrol", old.replace(b"cruise_speed = 12", b"cruise_speed = 13")))
        self.assertFalse(legacy_template("route", b"\xff"))

    def test_static_inspection_and_failed_guard_do_not_run_code(self):
        self.meta.write_text("raise AssertionError('must never run')", encoding="utf-8")
        self.assertFalse(uses_builtin("route", self.folder))
        verify = Mock(side_effect=ValueError("frozen"))
        with (
            self.assertRaisesRegex(ValueError, "frozen"),
            local_meta.strategy_package("route", self.folder, before_load=verify),
        ):
            self.fail("entry was allowed")
        verify.assert_called_once_with(True, self.folder)

    def test_script_reloads_relative_imports_and_cleans_up_even_after_error(self):
        (self.folder / "helper.py").write_text("VALUE = 1", encoding="utf-8")
        for value in (10, 20):
            self.meta.write_text(
                f'from .helper import VALUE\nMETA = {{"value": VALUE + {value}, "package": __name__}}\n',
                encoding="utf-8",
            )
            with (
                self.assertRaisesRegex(RuntimeError, "cancelled"),
                local_meta.strategy_package("route", self.folder) as (meta, source),
            ):
                self.assertEqual(meta["value"], 1 + value)
                self.assertEqual(source, self.folder)
                package = meta["package"]
                self.assertIn(package + ".helper", sys.modules)
                raise RuntimeError("cancelled")
            self.assertNotIn(package, sys.modules)
            self.assertNotIn(package + ".helper", sys.modules)

    def test_same_size_helper_edit_does_not_reuse_old_bytecode(self):
        self.meta.write_text("from .actions import VALUE\nMETA = {'name': VALUE}", encoding="utf-8")
        helpers = self.folder / "actions"
        helpers.mkdir()
        (helpers / "__init__.py").write_text("from .rotation import VALUE", encoding="utf-8")
        source = helpers / "rotation.py"
        original = list(sys.meta_path)
        for value in ("first", "after"):
            source.write_text(f"VALUE = {value!r}", encoding="utf-8")
            os.utime(source, (1700000000, 1700000000))
            with local_meta.strategy_package("route", self.folder) as (meta, _):
                self.assertEqual(meta["name"], value)
            self.assertEqual(sys.meta_path, original)

    def test_retry_identity_follows_strategy_and_relative_imports_across_snapshots(self):
        first, second = self.folder / "one", self.folder / "two"
        for folder in (first, second):
            (folder / "actions").mkdir(parents=True)
            (folder / "meta.py").write_text("from .actions.step import action", encoding="utf-8")
            (folder / "actions/step.py").write_text("action = 1", encoding="utf-8")
            (folder / "route.json").write_text(folder.name, encoding="utf-8")
        identity = strategies.strategy_identity
        current = identity("route", first, True, type_id="collect")
        self.assertEqual(current, identity("route", second, True, type_id="collect"))
        self.assertNotEqual(current, identity("route", second, True, type_id="shiny"))
        self.assertNotEqual(current, identity("route", second, False, type_id="collect"))
        (second / "actions/step.py").write_text("action = 2", encoding="utf-8")
        self.assertNotEqual(current, identity("route", second, True, type_id="collect"))

    def test_desktop_attempts_migration_before_starting_an_opted_in_bridge(self):
        from src import globals as hook

        app = SimpleNamespace(start_controller=Mock(), config={"supported_resolution": {"min_size": (1, 1)}})
        events = []

        def migrate():
            events.append("migrate")
            raise OSError("sensitive path")

        with (
            patch.object(hook, "og", SimpleNamespace(app=app)),
            patch.object(hook, "install_startup_patches"),
            patch.dict(hook.os.environ, OK_AP_REMOTE_BRIDGE="1"),
            patch("src.core.strategy_migration.migrate_defaults", side_effect=migrate),
            patch("src.remote.local_bridge.start_bridge", side_effect=lambda *_: events.append("bridge")),
            self.assertLogs(hook.__name__, level="WARNING") as logs,
        ):
            hook.Globals(Mock())
        self.assertEqual(events, ["migrate", "bridge"])
        self.assertNotIn("sensitive path", str(logs.output))
