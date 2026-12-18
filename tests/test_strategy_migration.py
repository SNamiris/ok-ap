"""Use synthetic local packages only. The migrator must never import their Python."""

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.core import strategy_migration as migration
from src.data.game_map import map_catalog

SOURCE = Path(__file__).resolve().parents[1] / "src"
SHINY = (
    '"""旧版默认模板"""\r\n'
    "from src.route.shiny_scheduler import ShinyScheduler\r\n"
    'META = {"shiny": {"name": "刷闪", "scheduler": ShinyScheduler}}\r\n'
).encode("utf-8-sig")
PATROL = (SOURCE / "patrol/default_meta.py").read_bytes()


class TemplateMigrationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())) / "数据副本"
        self.backups = self.root / migration.BACKUPS
        self.enterContext(patch("src.core.local_meta._load", side_effect=AssertionError("unexpected Python import")))

    def create(self, kind="route", key="一", source=SHINY, **fields):
        folder = self.root / kind / key
        folder.mkdir(parents=True)
        if kind == "route":
            doc = {
                "version": 3,
                "type": "shiny",
                "name": "北线",
                "area": 100000,
                "waypoint": 1000003,
                "options": {},
                "origin": map_catalog()[100000].waypoint(1000003).spawn_xz,
            }
        else:
            doc = {"version": 1, "name": "南线", "area": 200000, "waypoint": 2000001, "points": []}
        (folder / f"{kind}.json").write_text(json.dumps({**doc, **fields}), encoding="utf-8")
        if source is not None:
            (folder / "meta.py").write_bytes(source)
        return folder

    def snapshot(self):
        return {file.relative_to(self.root): file.read_bytes() for file in self.root.rglob("*") if file.is_file()}

    def cli(self, *flags):
        output = io.StringIO()
        with redirect_stdout(output):
            self.assertEqual(migration.main(["--user-data", str(self.root), *flags]), 0)
        return json.loads(output.getvalue())

    def test_unconfigured_and_new_directories_are_read_only(self):
        self.assertEqual(self.cli()["eligible"], 0)
        self.assertEqual(migration.migrate_defaults(self.root).migrated, 0)
        self.assertEqual(self.cli("--restore")["restored"], 0)
        self.assertFalse(self.root.exists())
        self.create(source=None)
        self.create("patrol", source=None)
        initial = self.snapshot()
        self.assertEqual(self.cli("--apply")["migrated"], 0)
        self.assertFalse(self.backups.exists())
        self.assertEqual(self.snapshot(), initial)

    def test_preview_migration_restore_and_explicit_reapplication_are_idempotent(self):
        route = self.create()
        self.create(key="二", source=(SOURCE / "route/default_meta.py").read_bytes(), type="collect")
        self.create("patrol", source=PATROL)
        self.create("combat", source=SHINY)
        (route / "notes.txt").write_bytes(b"keep me")
        initial = self.snapshot()
        self.assertEqual(self.cli()["eligible"], 3)
        self.assertEqual(self.snapshot(), initial)
        self.assertFalse(self.backups.exists())
        self.assertEqual(migration.migrate_defaults(self.root).migrated, 3)
        self.assertEqual(len(list(self.backups.rglob("*.bak"))), 3)
        after = self.snapshot()
        self.assertEqual(self.cli("--apply")["migrated"], 0)
        self.assertEqual(self.snapshot(), after)
        for path, data in initial.items():
            if path.name == "meta.py" and path.parts[0] in {"route", "patrol"}:
                self.assertNotIn(path, after)
            else:
                self.assertEqual(after[path], data)
        self.assertEqual(self.cli("--restore")["restored"], 3)
        self.assertEqual(migration.migrate_defaults(self.root).migrated, 0)
        self.assertEqual(self.cli("--restore")["restored"], 0)
        for path, data in initial.items():
            self.assertEqual((self.root / path).read_bytes(), data)
        self.assertEqual(self.cli("--apply")["migrated"], 3)
        self.assertEqual(self.snapshot(), after)

    def test_custom_packages_managed_sources_and_invalid_data_never_migrate(self):
        self.create(key="用户模板", source=SHINY + b"raise RuntimeError('do not execute')\n")
        self.create("patrol", source=PATROL.replace(b"cruise_speed = 12", b"cruise_speed = 14"))
        self.create(key="workshop-00000000-0000-0000-0000-000000000001")
        (self.create(key="工坊") / ".ok-ap-workshop").touch()
        (self.create(key="导入") / "manifest.json").write_bytes(b"{}")
        (self.create(key="自定义模块") / "helper.py").write_bytes(b"raise RuntimeError")
        self.create(key="未知类型", type="other")
        self.create(key="错误版本", version=2)
        self.create("patrol", key="错误版本", source=PATROL, version=True)
        (self.create(key="损坏") / "route.json").write_bytes(b"{")
        (self.create(key="断段") / "0002.jsonl").write_bytes(b"unexpected")
        self.create(key="语法错误", source=b"def")
        initial = self.snapshot()
        self.assertEqual(self.cli("--apply")["migrated"], 0)
        self.assertEqual(self.snapshot(), initial)
        self.assertFalse(self.backups.exists())

    def test_hard_linked_templates_are_skipped(self):
        folder = self.create()
        linked = self.root.parent / "hardlink"
        os.link(folder / "meta.py", linked)
        self.assertEqual(self.cli("--apply")["migrated"], 0)
        self.assertEqual(linked.read_bytes(), SHINY)
        self.assertTrue((folder / "meta.py").exists())
        self.assertFalse(self.backups.exists())

    def test_directory_links_are_never_followed_in_either_direction(self):
        def link_to(path: Path, destination: Path):
            if os.name == "nt":
                import _winapi

                _winapi.CreateJunction(str(destination), str(path))
            else:
                path.symlink_to(destination, target_is_directory=True)

        folder = self.create()
        outside = self.root.parent / "outside"
        outside.mkdir()
        link = self.root / "route/别名"
        link_to(link, folder)
        link_to(self.backups, outside)
        self.assertEqual(self.cli("--apply")["migrated"], 0)
        self.assertEqual(list(outside.iterdir()), [])
        if os.name == "nt":
            self.backups.rmdir()
        else:
            self.backups.unlink()
        link_to(folder / "subroutes", outside)
        self.assertEqual(self.cli("--apply")["migrated"], 0)
        self.assertEqual((folder / "meta.py").read_bytes(), SHINY)

    def test_restore_does_not_overwrite_scripts_replaced_plans_or_changed_backups(self):
        edited = self.create(key="脚本")
        replaced = self.create(key="换目录")
        damaged = self.create(key="备份")
        self.assertEqual(self.cli("--apply")["migrated"], 3)
        (edited / "meta.py").write_bytes(b"# mine")
        path = replaced / "route.json"
        path.write_text(json.dumps({**json.loads(path.read_bytes()), "name": "other"}), encoding="utf-8")
        backup = next((self.backups / "route" / damaged.name).glob("*.bak"))
        backup.write_bytes(SHINY + b"# changed")
        before = self.snapshot()
        self.assertEqual(self.cli("--restore")["restored"], 0)
        self.assertEqual(self.snapshot(), before)

    def test_write_failure_and_concurrent_edit_leave_source_in_place(self):
        meta = self.create() / "meta.py"
        with patch.object(migration, "_write_new", side_effect=PermissionError):
            self.assertEqual(migration.migrate_defaults(self.root).errors, 1)
        self.assertEqual(meta.read_bytes(), SHINY)
        original = migration._write_new

        def edit_after_backup(destination, content):
            original(destination, content)
            meta.write_bytes(b"# changed between snapshot and migration")

        with patch.object(migration, "_write_new", side_effect=edit_after_backup):
            self.assertEqual(migration.migrate_defaults(self.root).errors, 1)
        self.assertEqual(meta.read_bytes(), b"# changed between snapshot and migration")
        self.assertEqual(next(self.backups.rglob("*.bak")).read_bytes(), SHINY)

    def test_editor_save_at_rename_and_at_restore_publication_is_preserved(self):
        meta = self.create() / "meta.py"
        publish = migration._publish

        def edit_at_rename(path, destination):
            if path == meta:
                path.write_bytes(b"# concurrent save")
            return publish(path, destination)

        with patch.object(migration, "_publish", side_effect=edit_at_rename):
            self.assertEqual(migration.migrate_defaults(self.root).errors, 1)
        self.assertEqual(meta.read_bytes(), b"# concurrent save")
        meta.unlink()

        def edit_at_restore(source, destination):
            if destination == meta:
                meta.write_bytes(b"# newer save")
            return publish(source, destination)

        with patch.object(migration, "_publish", side_effect=edit_at_restore):
            self.assertEqual(migration.restore_defaults(self.root).errors, 1)
        self.assertEqual(meta.read_bytes(), b"# newer save")
        self.assertEqual(next(self.backups.rglob("*.bak")).read_bytes(), SHINY)

    def test_interruption_after_backup_is_recoverable_with_explicit_apply(self):
        meta = self.create() / "meta.py"
        with patch.object(migration, "_check", side_effect=SystemExit), self.assertRaises(SystemExit):
            migration.migrate_defaults(self.root)
        self.assertEqual(meta.read_bytes(), SHINY)
        self.assertEqual(next(self.backups.rglob("*.bak")).read_bytes(), SHINY)
        self.assertEqual(self.cli("--apply")["migrated"], 1)
        self.assertFalse(meta.exists())
        self.assertEqual(self.cli("--restore")["restored"], 1)
        self.assertEqual(meta.read_bytes(), SHINY)

    def test_interruption_after_rename_keeps_exact_backup_and_any_unexpected_edit(self):
        meta = self.create() / "meta.py"
        publish = migration._publish

        def interrupted(source, destination):
            publish(source, destination)
            if source == meta:
                raise SystemExit

        with patch.object(migration, "_publish", side_effect=interrupted), self.assertRaises(SystemExit):
            migration.migrate_defaults(self.root)
        self.assertFalse(meta.exists())
        moved = next(self.backups.rglob("*.pending"))
        self.assertEqual(moved.read_bytes(), SHINY)
        moved.write_bytes(b"# unsaved edit")
        self.assertEqual(migration.restore_defaults(self.root).errors, 1)
        self.assertEqual(moved.read_bytes(), b"# unsaved edit")
        self.assertFalse(meta.exists())
        moved.write_bytes(SHINY)
        self.assertEqual(self.cli("--restore")["restored"], 1)
        self.assertEqual(meta.read_bytes(), SHINY)
        self.assertFalse(moved.exists())
        self.assertEqual(migration.migrate_defaults(self.root).migrated, 0)
