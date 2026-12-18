"""Exercise workshop trust, edits and version changes without importing any user files."""

import hashlib
import json
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from src.core.local_meta import strategy_package
from src.data.game_map import map_catalog
from src.route.store import RoutePose, RouteStore
from src.workshop import installer, package, store

SCRIPT = b"""from pathlib import Path
from src.route.collect_scheduler import CollectScheduler
Path('executed').touch()
META = {'name': 'custom', 'scheduler': CollectScheduler}
"""


class DataInstallationTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(chdir(self.enterContext(TemporaryDirectory())))
        area = map_catalog()[100000]
        point = area.waypoint(1000003)
        source = RouteStore(Path("source"))
        route = source.create("north", area, point, point.spawn_xz, type_id="collect")
        x, z = route.origin
        source.save_segment(route, 0, [RoutePose((x, z), False), RoutePose((x + 21, z), False)])
        self.data = {name: (route.directory / name).read_bytes() for name in ("route.json", "0001.jsonl")}
        self.manifest = package.suggest_manifest(route.directory, "route")

    def release(self, number=1, script=None):
        version = f"{number}.0.0"
        files = self.data.copy()
        if script is not None:
            files["meta.py"] = script
        data = package._pack(files, {**self.manifest, "version": version})
        return data, {
            "work_id": 18,
            "version_id": number,
            "version": version,
            "type": "route",
            "sha256": hashlib.sha256(data).hexdigest(),
            "file_size": len(data),
        }

    def assert_blocked(self, folder):
        with self.assertRaises((OSError, ValueError)):
            store.check_execution(folder)
        with self.assertRaises((OSError, ValueError)), strategy_package("route", folder):
            self.fail("Invalid package was loaded")

    def test_data_requires_no_approval_and_uses_a_leased_snapshot(self):
        row = installer.install(self.release()[0])
        key, folder = row["id"], row["path"]
        details = installer.inspect_installed(key)
        self.assertFalse(row["scripted"] or row["trusted"] or details["scripted"])
        self.assertEqual(details["sources"], {})
        with self.assertRaises(ValueError):
            installer.set_trust(key, details["digest"])
        self.assertNotIn("trusted_digest", store.STATE.read_text(encoding="utf-8"))
        store.check_execution(folder)
        with (
            patch("src.core.local_meta._load", side_effect=AssertionError),
            strategy_package("route", folder) as (meta, source),
        ):
            self.assertIsNone(meta)
            self.assertFalse((source / "meta.py").exists())
            self.assertNotEqual(source.resolve(), folder.resolve())
            with self.assertRaises(ValueError):
                installer.uninstall(key)
            routes = RouteStore()
            routes.set_type(routes.load(row["directory"]), "shiny")
            self.assertEqual((source / "route.json").read_bytes(), self.data["route.json"])
        self.assertFalse(source.exists())
        changed = installer.installed()[0]
        self.assertTrue(changed["modified"])
        self.assertFalse(changed["scripted"])
        with strategy_package("route", folder) as (meta, source):
            self.assertIsNone(meta)
            self.assertEqual(json.loads((source / "route.json").read_bytes())["type"], "shiny")
        (folder / "0001.jsonl").write_bytes(b"{}\n")
        self.assert_blocked(folder)
        installer.uninstall(key, preserve=True)
        self.assertTrue(next(store.BACKUPS.glob("*/route.json")).is_file())

    def test_script_added_after_preflight_requires_its_own_review(self):
        row = installer.install(self.release()[0])
        key, folder = row["id"], row["path"]
        store.check_execution(folder)
        (folder / "meta.py").write_bytes(SCRIPT)
        self.assertTrue(installer.installed()[0]["scripted"])
        self.assert_blocked(folder)
        details = installer.inspect_installed(key)
        self.assertTrue(details["scripted"])
        installer.set_trust(key, details["digest"])
        store.check_execution(folder)
        self.assertFalse(Path("executed").exists())
        with strategy_package("route", folder) as (meta, _):
            self.assertIsNotNone(meta)
            self.assertEqual(meta["name"], "custom")
        self.assertTrue(Path("executed").exists())
        (folder / "helper.PY").write_bytes(b"pass")
        self.assert_blocked(folder)
        (folder / "meta.py").unlink()
        self.assert_blocked(folder)
        with self.assertRaises(ValueError):
            installer.inspect_installed(key)

    def test_observed_reversion_to_data_invalidates_approval_even_if_identical_code_returns(self):
        for observer in ("list", "inspect", "preflight", "execute", "approve"):
            with self.subTest(observer=observer):
                row = installer.install(self.release()[0])
                key, folder = row["id"], row["path"]
                entry = folder / "meta.py"
                entry.write_bytes(SCRIPT)
                approved = installer.inspect_installed(key)["digest"]
                installer.set_trust(key, approved)
                entry.unlink()
                if observer == "list":
                    self.assertFalse(next(r for r in installer.installed() if r["id"] == key)["scripted"])
                elif observer == "inspect":
                    self.assertFalse(installer.inspect_installed(key)["scripted"])
                elif observer == "preflight":
                    store.check_execution(folder)
                elif observer == "execute":
                    with strategy_package("route", folder) as (meta, _):
                        self.assertIsNone(meta)
                else:
                    with self.assertRaises(ValueError):
                        installer.set_trust(key, approved)
                self.assertNotIn("trusted_digest", json.loads(store.STATE.read_bytes())["items"][key])
                entry.write_bytes(SCRIPT)
                self.assert_blocked(folder)
                self.assertFalse(Path("executed").exists())
                installer.uninstall(key, preserve=True)

    def test_observed_script_edits_and_missing_files_revoke_approval_before_restoration(self):
        for changed in (None, SCRIPT + b"\n# changed\n"):
            with self.subTest(missing=changed is None):
                row = installer.install(self.release(script=SCRIPT)[0])
                key, folder = row["id"], row["path"]
                installer.set_trust(key, installer.inspect_installed(key)["digest"])
                entry = folder / "meta.py"
                if changed is None:
                    entry.unlink()
                else:
                    entry.write_bytes(changed)
                self.assert_blocked(folder)
                entry.write_bytes(SCRIPT)
                self.assert_blocked(folder)
                self.assertFalse(Path("executed").exists())

    def test_unchanged_data_and_approved_scripts_remain_read_only(self):
        plain = installer.install(self.release()[0])
        scripted = installer.install(self.release(script=SCRIPT)[0])
        installer.set_trust(scripted["id"], installer.inspect_installed(scripted["id"])["digest"])
        with patch.object(store, "save", side_effect=AssertionError):
            self.assertEqual([row["trusted"] for row in installer.installed()], [False, True])
            for row in (plain, scripted):
                installer.inspect_installed(row["id"])
                store.check_execution(row["path"])
        self.assertFalse(Path("executed").exists())

    def test_rejected_uninstall_preserves_registration_after_detecting_a_reverted_edit(self):
        row = installer.install(self.release()[0])
        key, folder = row["id"], row["path"]
        entry = folder / "meta.py"
        entry.write_bytes(SCRIPT)
        installer.set_trust(key, installer.inspect_installed(key)["digest"])
        entry.unlink()
        (folder / "notes.txt").write_text("local edit", encoding="utf-8")
        with self.assertRaises(ValueError):
            installer.uninstall(key)
        self.assertNotIn("trusted_digest", json.loads(store.STATE.read_bytes())["items"][key])
        (folder / "notes.txt").unlink()
        entry.write_bytes(SCRIPT)
        self.assert_blocked(folder)

    def test_legacy_default_script_cannot_become_a_data_package_by_losing_its_entry(self):
        template = Path(__file__).parents[1] / "src/route/default_meta.py"
        row = installer.install(self.release(script=template.read_bytes())[0])
        key, folder = row["id"], row["path"]
        with store.locked_state() as state:
            del state["items"][key]["scripted"]
            store.save(state)
        self.assertTrue(installer.installed()[0]["scripted"])
        self.assert_blocked(folder)
        installer.set_trust(key, installer.inspect_installed(key)["digest"])
        with strategy_package("route", folder) as (meta, _):
            self.assertIsNotNone(meta)
            self.assertIn("collect", meta)
        (folder / "meta.py").unlink()
        self.assert_blocked(folder)
        self.assertFalse(installer.installed()[0]["trusted"])
        with self.assertRaises(ValueError):
            installer.inspect_installed(key)

    def test_data_and_script_upgrades_and_rollbacks_recompute_the_mode(self):
        first = installer.install(*self.release())
        key, folder = first["id"], first["path"]
        store.check_execution(folder)
        second = installer.install(*self.release(2, SCRIPT))
        self.assertEqual(second["id"], key)
        self.assertTrue(second["scripted"])
        self.assert_blocked(folder)
        installer.set_trust(key, installer.inspect_installed(key)["digest"])
        self.assertTrue(installer.installed()[0]["trusted"])
        third = installer.install(*self.release(3))
        self.assertFalse(third["scripted"] or third["trusted"])
        store.check_execution(folder)
        with store.locked_state() as state:
            old = state["items"][key]["history"][-1]
            old["trusted_digest"] = old["digest"]
            old["scripted"] = False
            store.save(state)
        rollback = installer.rollback(key)
        self.assertTrue(rollback["scripted"])
        self.assertFalse(rollback["trusted"])
        self.assert_blocked(folder)
        self.assertFalse(installer.rollback(key)["scripted"])
        store.check_execution(folder)
        self.assertFalse(Path("executed").exists())

    def test_revocation_and_missing_registration_block_data(self):
        data, release = self.release()
        row = installer.install(data, release)
        offline = installer.install(data)
        update = {"work_id": 18, "version_id": 1}
        installer.apply_updates([{**update, "revoked": True}])
        self.assert_blocked(row["path"])
        self.assert_blocked(offline["path"])
        installer.apply_updates([{**update, "revoked": False}])
        store.check_execution(row["path"])
        (row["path"] / package.MARKER).unlink()
        self.assert_blocked(row["path"])
        with store.locked_state() as state:
            del state["items"][offline["id"]]
            store.save(state)
        self.assert_blocked(offline["path"])

    def test_failed_script_update_restores_the_original_data_snapshot(self):
        row = installer.install(*self.release())
        with patch.object(store, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            installer.install(*self.release(2, SCRIPT))
        current = installer.installed()[0]
        self.assertFalse(current["modified"] or current["scripted"] or current["trusted"])
        self.assertEqual(current["version_id"], 1)
        self.assertFalse((row["path"] / "meta.py").exists())
        store.check_execution(row["path"])
        self.assertFalse(Path("executed").exists())

    def test_data_snapshot_requires_an_intact_installation_record(self):
        row = installer.install(self.release()[0])
        with store.locked_state() as state:
            original = state["items"][row["id"]]
        for field, invalid in (("sha256", None), ("digest", "broken"), ("type", []), ("scripted", 0)):
            with self.subTest(field=field):
                with store.locked_state() as state:
                    state["items"][row["id"]] = {**original, field: invalid}
                    store.save(state)
                self.assert_blocked(row["path"])
