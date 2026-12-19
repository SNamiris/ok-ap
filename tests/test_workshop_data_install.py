"""Exercise workshop trust and version changes using temporary routes."""

import hashlib
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory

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
        self.folder = route.directory

    def release(self, number=1, *, scripted=False):
        version = f"{number}.0.0"
        entry = self.folder / "meta.py"
        if scripted:
            entry.write_bytes(SCRIPT)
        else:
            entry.unlink(missing_ok=True)
        manifest = package.suggest_manifest(self.folder, "route")
        data = package.build_package(self.folder, {**manifest, "version": version})
        return data, {
            "work_id": 18,
            "version_id": number,
            "version": version,
            "type": "route",
            "sha256": hashlib.sha256(data).hexdigest(),
            "file_size": len(data),
        }

    def assert_blocked(self, folder):
        with self.assertRaises(ValueError):
            store.check_execution(folder)
        with self.assertRaises(ValueError), strategy_package("route", folder):
            self.fail("Unapproved package was loaded")

    def test_data_route_uses_a_leased_snapshot_and_respects_revocation(self):
        data, release = self.release()
        row = installer.install(data, release)
        offline = installer.install(data)
        key, folder = row["id"], row["path"]
        details = installer.inspect_installed(key)
        self.assertFalse(row["scripted"] or row["trusted"] or details["sources"])
        with self.assertRaises(ValueError):
            installer.set_trust(key, details["digest"])
        with strategy_package("route", folder) as (meta, snapshot):
            self.assertIsNone(meta)
            self.assertNotEqual(snapshot.resolve(), folder.resolve())
            self.assertEqual((snapshot / "0001.jsonl").read_bytes(), (self.folder / "0001.jsonl").read_bytes())
            with self.assertRaises(ValueError):
                installer.uninstall(key)
        self.assertFalse(snapshot.exists())

        update = {"work_id": 18, "version_id": 1}
        installer.apply_updates([{**update, "revoked": True}])
        self.assert_blocked(folder)
        self.assert_blocked(offline["path"])
        with self.assertRaises(ValueError):
            installer.install(data)
        installer.apply_updates([{**update, "revoked": False}])
        store.check_execution(folder)
        installer.uninstall(key)
        self.assertFalse(folder.exists())

    def test_script_review_is_bound_to_the_installed_version_even_after_rollback(self):
        row = installer.install(*self.release(1, scripted=True))
        key, folder = row["id"], row["path"]
        details = installer.inspect_installed(key)
        self.assertTrue(details["scripted"])
        self.assertIn("meta.py", details["sources"])
        self.assert_blocked(folder)
        installer.set_trust(key, details["digest"])
        self.assertFalse(Path("executed").exists())
        with strategy_package("route", folder) as (meta, _):
            self.assertIsNotNone(meta)
            self.assertEqual(meta["name"], "custom")
        self.assertTrue(Path("executed").is_file())
        Path("executed").unlink()

        updated = installer.install(*self.release(2, scripted=True))
        self.assertEqual(updated["id"], key)
        with self.assertRaises(ValueError):
            installer.set_trust(key, details["digest"])
        self.assert_blocked(folder)
        restored = installer.rollback(key)
        self.assertEqual(restored["version_id"], 1)
        self.assertFalse(restored["trusted"])
        self.assert_blocked(folder)
        self.assertFalse(Path("executed").exists())
