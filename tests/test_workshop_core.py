import hashlib
import json
import os
import shutil
import stat
import subprocess
import sys
import unittest
from contextlib import chdir, redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile, ZipInfo

from PIL import Image

from src.combat import registry
from src.core.local_meta import strategy_package
from src.core.user_data import COMBAT_DIR
from src.data.game_map import map_catalog
from src.route.registry import route_labels, route_scheduler
from src.route.store import RoutePose, RouteStore
from src.workshop import installer, package, store

META = """from pathlib import Path
from src.combat import DefaultScheduler
Path('executed').touch()

def helper():
    from .rotation import number
    return number

META = {'name': '测试', 'scheduler': DefaultScheduler, 'chars': (None, None, None), 'read': helper}
"""


def archive(entries):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as output:
        for name, data in entries:
            output.writestr(name, data)
    return buffer.getvalue()


class WorkshopCoreTest(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(root))
        self.folder = Path("source")
        self.folder.mkdir()
        (self.folder / "meta.py").write_text(META, encoding="utf-8")
        (self.folder / "rotation.py").write_text("number = 1", encoding="utf-8")
        self.manifest = package.suggest_manifest(self.folder, "combat")
        self.data = package.build_package(self.folder, self.manifest)

    def release(self, number):
        version = f"{number}.0.0"
        data = package.build_package(self.folder, {**self.manifest, "version": version})
        return data, {
            "work_id": 5,
            "version_id": number,
            "version": version,
            "type": "combat",
            "sha256": hashlib.sha256(data).hexdigest(),
            "file_size": len(data),
        }

    def trust(self, row):
        info = installer.inspect_installed(row["id"])
        self.assertEqual(info["path"], row["path"])
        installer.set_trust(row["id"], info["digest"])

    def assert_blocked(self, row):
        with self.assertRaises(ValueError), registry.load_plan(row["directory"]):
            self.fail("An unapproved workshop package ran")

    def test_offline_install_requires_review_and_browsing_never_executes(self):
        self.assertEqual(self.manifest["name"], "测试")
        self.assertEqual(package.build_package(self.folder, self.manifest), self.data)
        Path("work.zip").write_bytes(self.data)
        with patch.object(sys, "argv", ["package", "validate", "work.zip"]), redirect_stdout(StringIO()) as output:
            package.main()
        self.assertIn("rotation.py", json.loads(output.getvalue())["files"])
        row = installer.install(self.data)
        self.assertIsNone(row["work_id"])
        self.assertFalse(row["trusted"])
        self.assertEqual(registry.plan_labels()[row["directory"]], "测试")
        info = installer.inspect_installed(row["id"])
        self.assertEqual(info["path"], row["path"])
        self.assertIn("rotation.py", info["sources"])
        self.assert_blocked(row)
        self.trust(row)
        self.assertFalse(Path("executed").exists())
        with registry.load_plan(row["directory"]) as meta:
            self.assertEqual(meta["read"](), 1)
        another = installer.install(self.data)
        self.assertNotEqual(row["id"], another["id"])
        self.assert_blocked(another)

    def test_legacy_approval_survives_sync_and_is_dropped_on_update(self):
        row = installer.install(*self.release(1))
        with store.locked_state() as state:
            item = state["items"][row["id"]]
            item.pop("scripted", None)  # Before data-only packages every installation had a script.
            item["trusted_digest"] = item["digest"]
            store.save(state)
        installer.apply_updates([{"work_id": 5, "version_id": 1, "revoked": False}])
        self.assertTrue(installer.installed()[0]["trusted"])
        with registry.load_plan(row["directory"]) as meta:
            self.assertEqual(meta["read"](), 1)
        installer.install(*self.release(2))
        self.assertNotIn("trusted_digest", store.STATE.read_text(encoding="utf-8"))
        self.assert_blocked(row)

    def test_zip_cover_change_keeps_the_authors_files_and_original_manifest_bytes(self):
        source = archive([("manifest.json", json.dumps(self.manifest)), ("meta.py", META), ("notes.txt", "hi")])
        custom = BytesIO()
        Image.new("RGB", (30, 30), "red").save(custom, format="PNG")
        changed = package.replace_cover(source, custom.getvalue())
        _, files = package.read_package(changed)
        self.assertEqual(files.pop("cover.png"), custom.getvalue())
        self.assertEqual(files, package.read_package(source)[1])
        self.assertEqual(package.replace_cover(changed, custom.getvalue()), changed)
        self.assertFalse(Path("executed").exists())

    def test_snapshot_includes_late_imports_and_edits_require_fresh_approval(self):
        row = installer.install(*self.release(1))
        self.trust(row)
        key = row["id"]
        folder = row["path"]
        helper = folder / "rotation.py"
        (folder / "__pycache__").mkdir()
        (folder / "__pycache__" / "unused.pyc").write_bytes(b"ignored")
        with registry.load_plan(row["directory"]) as meta:
            with self.assertRaises(ValueError):
                installer.uninstall(key)
            with self.assertRaises(ValueError):
                installer.install(*self.release(2))
            helper.write_text("number = 2", encoding="utf-8")
            self.assertEqual(meta["read"](), 1)
        self.assertTrue(Path("executed").exists())
        edited = installer.installed()[0]
        self.assertTrue(edited["modified"])
        self.assertFalse(edited["trusted"])
        self.assert_blocked(row)
        reviewed = installer.inspect_installed(key)["digest"]
        helper.write_text("number = 3", encoding="utf-8")
        with self.assertRaises(ValueError):
            installer.set_trust(key, reviewed)
        self.assert_blocked(row)
        self.trust(row)
        with registry.load_plan(row["directory"]) as meta:
            self.assertEqual(meta["read"](), 3)
        installer.set_trust(key, None)
        self.assertFalse(installer.installed()[0]["trusted"])
        self.assert_blocked(row)

    def test_invalid_local_edit_is_rejected_before_executing_meta(self):
        row = installer.install(*self.release(1))
        (row["path"] / "rotation.py").write_text("invalid (", encoding="utf-8")
        with store.locked_state() as state:
            item = state["items"][row["id"]]
            digest = store.digest(store.snapshot(row["id"], item))
        with self.assertRaisesRegex(ValueError, "Invalid Python source"):
            installer.set_trust(row["id"], digest)
        # Even a stale or imported approval cannot bypass the runtime package checks.
        with store.locked_state() as state:
            state["items"][row["id"]]["trusted_digest"] = digest
            store.save(state)
        with self.assertRaisesRegex(ValueError, "Invalid Python source"), registry.load_plan(row["directory"]):
            self.fail("Invalid package ran")
        self.assertFalse(Path("executed").exists())
        installer.uninstall(row["id"], preserve=True)

    def test_backup_update_rollback_and_selected_uninstall(self):
        row = installer.install(*self.release(1))
        key = row["id"]
        registry.select_plan(row["directory"])
        self.trust(row)
        (row["path"] / "notes.txt").write_bytes(b"my notes")
        (self.folder / "rotation.py").write_text("number = 2", encoding="utf-8")
        with self.assertRaises(ValueError):
            installer.install(*self.release(2))
        updated = installer.install(*self.release(2), preserve=True)
        self.assertEqual(updated["path"], row["path"])
        self.assertFalse(updated["trusted"])
        self.assert_blocked(updated)
        self.trust(updated)
        self.assertTrue(updated["can_rollback"])
        self.assertEqual(next(store.BACKUPS.glob("*/notes.txt")).read_bytes(), b"my notes")
        with registry.load_plan(registry.selected_plan()) as meta:
            self.assertEqual(meta["read"](), 2)
        with store.locked_state() as state:
            old = state["items"][key]["history"][0]
            self.assertNotIn("trusted_digest", old)
            old["trusted_digest"] = old["digest"]
            store.save(state)
        restored = installer.rollback(key)
        self.assertEqual(restored["version_id"], 1)
        self.assertFalse(restored["trusted"])
        self.assert_blocked(restored)
        self.trust(restored)
        with registry.load_plan(registry.selected_plan()) as meta:
            self.assertEqual(meta["read"](), 1)
        self.assertEqual(registry.selected_plan(), row["directory"])
        installer.uninstall(key)
        self.assertEqual(registry.selected_plan(), "")
        self.assertFalse(row["path"].exists())
        self.assertEqual(installer.installed(), [])

    def test_revocation_covers_history_and_local_reimport(self):
        row = installer.install(*self.release(1))
        installer.install(*self.release(2))
        installer.install(*self.release(3))
        self.assertEqual([v["version_id"] for v in installer.tracked_versions()], [1, 2, 3])
        self.trust(row)
        installer.apply_updates([{"work_id": 5, "version_id": number, "revoked": True} for number in (2, 3)])
        self.assertTrue(installer.installed()[0]["revoked"])
        with self.assertRaises(ValueError):
            self.trust(row)
        with self.assertRaises(ValueError):
            installer.install(*self.release(3))
        with self.assertRaises(ValueError), registry.load_plan(row["directory"]):
            self.fail("Revoked work ran")
        self.assertEqual(installer.rollback(row["id"])["version_id"], 1)
        with self.assertRaises(ValueError):
            installer.install(self.release(3)[0])

    def test_restoring_a_disabled_work_requires_fresh_trust(self):
        row = installer.install(*self.release(1))
        self.trust(row)
        update = {"work_id": 5, "version_id": 1}
        installer.apply_updates([{**update, "revoked": True}])
        installer.apply_updates([])
        self.assertTrue(installer.installed()[0]["revoked"])
        installer.apply_updates([{**update, "revoked": False}])
        restored = installer.installed()[0]
        self.assertFalse(restored["revoked"])
        self.assertFalse(restored["trusted"])
        self.assert_blocked(row)
        self.trust(row)
        with registry.load_plan(row["directory"]) as meta:
            self.assertEqual(meta["read"](), 1)

    def test_two_services_can_use_identical_ids_and_archives(self):
        first, second = "https://first.example", "https://second.example"
        data, release = self.release(1)
        a = installer.install(data, {**release, "origin": first})
        b = installer.install(data, {**release, "origin": second})
        self.assertNotEqual(a["id"], b["id"])
        self.trust(b)
        self.assert_blocked(a)
        installer.apply_updates([{"work_id": 5, "version_id": 1, "revoked": True}], first)
        rows = {row["origin"]: row for row in installer.installed()}
        self.assertTrue(rows[first]["revoked"])
        self.assertFalse(rows[second]["revoked"])
        self.assertTrue(rows[second]["trusted"])
        with registry.load_plan(b["directory"]) as meta:
            self.assertEqual(meta["read"](), 1)
        self.assertEqual(installer.tracked_versions(second), [{"work_id": 5, "version_id": 1}])
        self.assertEqual(installer.tracked_versions("https://third.example"), [])

    def test_edit_during_staging_aborts_update_and_keeps_edit(self):
        row = installer.install(*self.release(1))
        notes = row["path"] / "notes.txt"

        def edit(directory, files):
            package.write_files(directory, files)
            notes.write_bytes(b"late edit")

        with patch.object(store, "write_files", side_effect=edit), self.assertRaises(ValueError):
            installer.install(*self.release(2))
        self.assertEqual(notes.read_bytes(), b"late edit")
        self.assertEqual(installer.installed()[0]["version_id"], 1)

    def test_failed_commit_restores_previous_files_and_version(self):
        row = installer.install(*self.release(1))
        self.trust(row)
        with patch.object(store, "save", side_effect=OSError("disk full")), self.assertRaises(OSError):
            installer.install(*self.release(2))
        current = installer.installed()[0]
        self.assertTrue(current["trusted"])
        self.assertFalse(current["modified"])
        with registry.load_plan(row["directory"]) as meta:
            self.assertEqual(meta["read"](), 1)
        self.assertEqual(current["version_id"], 1)
        self.assertFalse(store.JOURNAL.exists())
        with patch.object(store, "_recover", side_effect=OSError("interrupted cleanup")), self.assertRaises(OSError):
            installer.install(*self.release(2))
        self.assertTrue(store.JOURNAL.exists())
        self.assertEqual(installer.installed()[0]["version_id"], 2)
        self.assertFalse(installer.installed()[0]["trusted"])
        self.assertFalse(store.JOURNAL.exists())

    def test_copied_packages_stay_blocked_and_plain_local_plans_work(self):
        row = installer.install(self.data)
        self.trust(row)
        shutil.copytree(row["path"], COMBAT_DIR / "copy")
        (COMBAT_DIR / "copy" / package.MARKER).unlink()
        with self.assertRaises(ValueError), registry.load_plan("copy"):
            self.fail("Copied package ran")
        (row["path"] / package.MARKER).unlink()
        (row["path"] / "manifest.json").unlink()
        with self.assertRaises((OSError, ValueError)), registry.load_plan(row["directory"]):
            self.fail("Damaged installation ran")
        self.assertFalse(Path("executed").exists())
        shutil.copytree(self.folder, COMBAT_DIR / "local")
        with registry.load_plan("local") as meta:
            self.assertEqual(meta["read"](), 1)

    def test_static_character_alias_and_class(self):
        (self.folder / "meta.py").write_text(
            "from .rotation import Custom as Fighter\nMETA = {'chars': (Fighter, None, None)}", encoding="utf-8"
        )
        (self.folder / "rotation.py").write_text(
            "from src.char.starborn import Starborn as Hero\nclass Custom(Hero): pass", encoding="utf-8"
        )
        manifest = package.suggest_manifest(self.folder, "combat")
        self.assertEqual(manifest["requires"]["characters"], ["Starborn"])

    def test_rejects_invalid_release_paths_links_metadata_and_syntax(self):
        data, release = self.release(1)
        with self.assertRaises(ValueError):
            installer.install(data, {**release, "sha256": "f" * 64})
        link = ZipInfo("link.py")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        entries = [("manifest.json", json.dumps(self.manifest)), ("meta.py", META)]
        # ZipFile normalizes backslashes when writing on Windows. Preserve the raw member name.
        raw = archive([*entries, ("a/b.py", "text")]).replace(b"a/b.py", b"a\\b.py")
        with self.assertRaises(ValueError):
            package.inspect_package(raw)
        for path in (
            "../x.py",
            "C:/x.py",
            "aux.py",
            "x.py.",
            ".hidden.py",
            "META.PY",
            "meta.py/sub.py",
            "__pycache__/x.py",
            "x.exe",
            "route.json",
            link,
        ):
            with self.subTest(path=path), self.assertRaises(ValueError):
                package.inspect_package(archive([*entries, (path, "text")]))
        with self.assertRaises(ValueError):
            package.inspect_package(archive(entries[:1]))
        with self.assertRaises(ValueError):
            package.inspect_package(archive([entries[0], ("meta.py", "META = {}")]))
        with self.assertRaises(ValueError):
            package.inspect_package(archive([*entries, ("bad.py", "invalid (")]))
        self.assertFalse(Path("executed").exists())

    def test_route_map_validation_trust_and_manager_delete(self):
        area = map_catalog()[100000]
        waypoint = area.waypoint(1000003)
        source = RouteStore(Path("routes"))
        route = source.create("北线", area, waypoint, waypoint.spawn_xz, type_id="shiny")
        x, z = route.origin
        source.save_segment(route, 0, [RoutePose((x, z), False), RoutePose((x + 23, z), False)])
        route.meta_file.write_text(
            "from src.route.shiny_scheduler import ShinyScheduler\n"
            "META = {'name': 'custom hunt', 'scheduler': ShinyScheduler}\n",
            encoding="utf-8",
        )
        manifest = package.suggest_manifest(route.directory, "route")
        data = package.build_package(route.directory, manifest)
        details = package.inspect_package(data)
        self.assertEqual(details["manifest"]["route"]["length_m"], 23)
        Path("route.zip").write_bytes(data)
        result = subprocess.run(
            [sys.executable, "-m", "src.workshop.package", "validate", "route.zip"],
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
            capture_output=True,
            timeout=45,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)["sha256"], details["sha256"])
        with Image.open(BytesIO(details["cover"])) as cover:
            self.assertEqual(cover.size, (960, 540))
        self.assertTrue(package.has_auto_cover(details["manifest"]))
        custom = BytesIO()
        Image.new("RGB", (40, 40), "blue").save(custom, format="PNG")
        replaced = package.inspect_package(package.replace_cover(data, custom.getvalue()))
        self.assertFalse(package.has_auto_cover(replaced["manifest"]))
        self.assertEqual(replaced["cover"], custom.getvalue())
        self.assertNotIn("cover.webp", replaced["files"])
        row = installer.install(data)
        routes = RouteStore()
        installed = routes.load(row["directory"])
        self.assertIn("shiny", route_labels(installed))
        with self.assertRaises(ValueError):
            routes.delete(row["directory"])
        with self.assertRaises(ValueError), route_scheduler(installed):
            self.fail("Untrusted route ran")
        self.trust(row)
        with route_scheduler(installed), self.assertRaises(ValueError):
            installer.uninstall(row["id"])
        installed.meta_file.unlink()
        with self.assertRaises(ValueError), route_scheduler(routes.load(row["directory"])):
            self.fail("A missing workshop script was silently replaced with a builtin")
        self.assertFalse(installed.meta_file.exists())
        (route.directory / "0001.jsonl").write_text("{}\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            package.build_package(route.directory, manifest)
        route.meta_file.unlink()
        (route.directory / "helper.py").write_text("pass", encoding="utf-8")
        with self.assertRaises(ValueError):
            package.build_package(route.directory, manifest)

    def test_multi_subroute_route_and_patrol_packages_validate_and_stay_backwards_compatible(self):
        from src.patrol.store import PatrolPoint, PatrolStore

        a1, a2 = map_catalog()[100000], map_catalog()[200000]
        w1, w2 = a1.waypoint(1000003), a2.waypoint(2000001)
        source = RouteStore(Path("routes_multi"))
        r1 = source.create("北线", a1, w1, w1.spawn_xz, type_id="shiny")
        r1 = source.save_segment(
            r1, 0, [RoutePose(r1.origin, False), RoutePose((r1.origin[0] + 20, r1.origin[1]), False)]
        )
        r2 = source.create("南线", a2, w2, w2.spawn_xz, type_id="shiny")
        r2 = source.save_segment(
            r2, 0, [RoutePose(r2.origin, False), RoutePose((r2.origin[0] + 30, r2.origin[1]), False)]
        )
        merged = source.merge("双图路线", [r1.directory.name, r2.directory.name], type_id="shiny")
        manifest = package.suggest_manifest(merged.directory, "route")
        data = package.build_package(merged.directory, manifest)
        details = package.inspect_package(data)
        summary = details["manifest"]["route"]
        self.assertEqual(summary["segments"], 2)
        self.assertEqual(summary["length_m"], 50)
        self.assertEqual(len(summary["subroutes"]), 2)
        self.assertEqual(summary["area_name"], f"{a1.name}、{a2.name}")
        with Image.open(BytesIO(details["cover"])) as cover:
            self.assertEqual(cover.size, (960, 540))
        row = installer.install(data)
        installed = RouteStore().load(row["directory"])
        self.assertEqual(len(installed.subroutes), 2)
        self.assertEqual(installed.subroutes[1].area_id, 200000)
        self.assertFalse(row["scripted"])
        with strategy_package("route", row["path"]) as (meta, _):
            self.assertIsNone(meta)

        # Stray root .jsonl inside a multi-subroute route archive must be rejected.
        bad_entries = [(name, raw) for name, raw in package._unpack(data).items()]
        bad_entries.append(("0001.jsonl", b"{}\n"))
        with self.assertRaises(ValueError):
            package.inspect_package(archive(bad_entries))

        # Multi-subroute patrol package builds, validates, installs and loads cleanly.
        pstore = PatrolStore(Path("patrols_multi"))
        p1 = pstore.create("巡游A", 100000, 1000003)
        p1 = pstore.update(p1, points=(PatrolPoint(p1.origin[0] + 15, p1.origin[1]),))
        p2 = pstore.create("巡游B", 200000, 2000001)
        p2 = pstore.update(p2, points=(PatrolPoint(p2.origin[0] + 25, p2.origin[1]),))
        pmerged = pstore.merge("合集巡游", [p1.directory.name, p2.directory.name])
        pdata = package.build_package(pmerged.directory, package.suggest_manifest(pmerged.directory, "patrol"))
        pdetails = package.inspect_package(pdata)
        self.assertEqual(len(pdetails["manifest"]["route"]["subroutes"]), 2)
        self.assertEqual(pdetails["manifest"]["route"]["length_m"], 40)
        with Image.open(BytesIO(pdetails["cover"])) as cover:
            self.assertEqual(cover.size, (960, 540))
        prow = installer.install(pdata)
        pinstalled = PatrolStore().load(prow["directory"])
        self.assertEqual(len(pinstalled.subroutes), 2)
        self.assertFalse(prow["scripted"])
        with strategy_package("patrol", prow["path"]) as (meta, source):
            self.assertIsNone(meta)
            self.assertTrue((source / "patrol.json").is_file())
