"""Portable route and patrol packages are classified by their files, without importing Python."""

import json
import sys
import unittest
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zipfile import ZipFile

from PIL import Image

from src.data.game_map import map_catalog
from src.patrol.store import Patrol, PatrolPoint
from src.route.store import RoutePose, RouteStore
from src.workshop import package

SOURCE = Path(__file__).resolve().parents[1] / "src"
CUSTOM = b"raise AssertionError('must never import')\nfrom .helper import Scheduler\nMETA = {'scheduler': Scheduler}\n"


def pack(files):
    buffer = BytesIO()
    with ZipFile(buffer, "w") as archive:
        for name, data in files.items():
            archive.writestr(name, data)
    return buffer.getvalue()


class DataPackageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        source = RouteStore(self.root / "routes")
        area = map_catalog()[100000]
        waypoint = area.waypoint(1000003)
        route = source.create("收集北线", area, waypoint, waypoint.spawn_xz, type_id="collect")
        x, z = route.origin
        source.save_segment(route, 0, [RoutePose((x, z), False), RoutePose((x + 21, z), False)])
        patrol = Patrol(self.root / "patrol", "测试巡游", area.id, waypoint.id, (PatrolPoint(x + 18, z),))
        patrol.directory.mkdir()
        (patrol.directory / "patrol.json").write_text(json.dumps(patrol.document()), encoding="utf-8")
        self.folders = {"route": route.directory, "patrol": patrol.directory}
        cover = BytesIO()
        Image.new("RGB", (8, 8), "green").save(cover, format="PNG")
        self.cover = cover.getvalue()

    def build(self, kind):
        folder = self.folders[kind]
        return package.build_package(folder, package.suggest_manifest(folder, kind), self.cover)

    def test_data_round_trip_and_cli_are_read_only(self):
        for kind, folder in self.folders.items():
            with self.subTest(kind=kind), patch.object(package, "_source", side_effect=AssertionError):
                before = package.folder_files(folder)
                self.assertNotIn("meta.py", before)
                data = self.build(kind)
                self.assertEqual(self.build(kind), data)
                info, files = package.read_package(data)
                self.assertEqual(info["manifest"]["type"], kind)
                self.assertEqual(info["manifest"]["route"]["type"], "collect" if kind == "route" else "patrol")
                self.assertEqual(info["manifest"]["name"], json.loads(before[f"{kind}.json"])["name"])
                self.assertEqual(info["sources"], {})
                self.assertFalse(info["scripted"])
                self.assertFalse(package.has_scripts(files))
                self.assertEqual(set(files), {*before, "manifest.json", "cover.png"})
                path = self.root / f"{kind}.zip"
                path.write_bytes(data)
                with patch.object(sys, "argv", ["package", "validate", str(path)]), redirect_stdout(StringIO()) as log:
                    package.main()
                self.assertFalse(json.loads(log.getvalue())["scripted"])
                self.assertEqual(package.folder_files(folder), before)

    def test_export_only_omits_lone_defaults_from_unmanaged_folders(self):
        for kind, folder in self.folders.items():
            with self.subTest(kind=kind):
                default = (SOURCE / kind / "default_meta.py").read_bytes()
                meta = folder / "meta.py"
                meta.write_bytes(default)
                info = package.inspect_package(self.build(kind))
                self.assertNotIn("meta.py", info["files"])
                self.assertEqual(meta.read_bytes(), default)
                helper = folder / "helper.py"
                helper.write_bytes(b"raise AssertionError('do not import')")
                details, files = package.read_package(self.build(kind))
                self.assertTrue(details["scripted"])
                self.assertEqual(files["meta.py"], default)
                self.assertIn("helper.py", details["sources"])
                helper.unlink()
                (folder / package.MARKER).write_text("existing-workshop-package", encoding="ascii")
                details, files = package.read_package(self.build(kind))
                self.assertTrue(details["scripted"])
                self.assertEqual(files["meta.py"], default)
                self.assertNotIn(package.MARKER, files)

    def test_unknown_route_type_requires_a_script_and_never_executes_it(self):
        folder = self.folders["route"]
        route_file = folder / "route.json"
        route = json.loads(route_file.read_bytes())
        route_file.write_text(json.dumps({**route, "type": "my-route"}), encoding="utf-8")
        with self.assertRaises(ValueError):
            self.build("route")
        (folder / "meta.py").write_bytes(CUSTOM)
        (folder / "helper.py").write_bytes(b"raise RuntimeError('do not import')")
        details, files = package.read_package(self.build("route"))
        self.assertEqual(details["manifest"]["route"]["type"], "my-route")
        self.assertEqual(files["meta.py"], CUSTOM)
        self.assertTrue(details["scripted"])
        self.assertEqual(set(details["sources"]), {"meta.py", "helper.py"})
        with self.assertRaises(ValueError):
            package.inspect_package(pack({k: v for k, v in files.items() if not k.endswith(".py")}))

    def test_code_detection_ignores_manifest_claims_and_rejects_orphans(self):
        for kind in self.folders:
            info, files = package.read_package(self.build(kind))
            for declaration in (True, False):
                files["manifest.json"] = json.dumps({**info["manifest"], "scripted": declaration}).encode()
                self.assertFalse(package.inspect_package(pack(files))["scripted"])
                scripted = {**files, "meta.py": CUSTOM, "helper.py": b"pass"}
                self.assertTrue(package.inspect_package(pack(scripted))["scripted"])
            for name in ("helper.py", "assets/extra.PY", "child/meta.py", "META.PY", "meta.py/part.json"):
                with self.subTest(kind=kind, name=name), self.assertRaises(ValueError):
                    package.inspect_package(pack({**files, name: b"pass"}))
        self.assertTrue(package.has_scripts({"extra/module.Py": b""}))
        self.assertFalse(package.has_scripts({"meta.py.txt": b""}))

    def test_validate_work_layout_and_required_entry_points(self):
        for kind, other in (("route", "patrol"), ("patrol", "route")):
            info, files = package.read_package(self.build(kind))
            with self.assertRaises(ValueError):
                package.inspect_files({**files, "module.pyc": b""})
            for invalid in (f"{other}.json", f"{other}.JSON"):
                with self.subTest(kind=kind, invalid=invalid), self.assertRaises(ValueError):
                    package.inspect_package(pack({**files, invalid: b"{}"}))
            fields = {"manifest.json": json.dumps({**info["manifest"], "type": "combat"}).encode()}
            with self.assertRaises(ValueError):
                package.inspect_package(pack(fields))
            with self.assertRaises(ValueError):
                package.inspect_package(
                    pack({**fields, "meta.py": b"META = {'scheduler': F, 'chars': (0, 1, 2)}", f"{kind}.json": b"{}"})
                )
            del files[f"{kind}.json"]
            with self.assertRaises(ValueError):
                package.inspect_package(pack(files))

    def test_patrol_data_rejects_invalid_speed_but_legacy_script_options_remain_available(self):
        _, files = package.read_package(self.build("patrol"))
        plan = json.loads(files["patrol.json"])
        plan["options"]["cruise_speed"] = -2
        files["patrol.json"] = json.dumps(plan).encode()
        with self.assertRaises(ValueError):
            package.inspect_package(pack(files))
        self.assertTrue(package.inspect_package(pack({**files, "meta.py": CUSTOM, "helper.py": b"pass"}))["scripted"])
