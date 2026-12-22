import hashlib
import json
import os
import shutil
import subprocess
import tempfile
import textwrap
import unittest
from pathlib import Path
from zipfile import ZipFile

from src.core.i18n import SUPPORTED_LOCALES, compile_all, mo_path_for

ROOT = Path(__file__).resolve().parents[1]
POWERSHELL = shutil.which("pwsh")


def workflow_step_script(step_id):
    # Read the actual step without adding a YAML dependency to release tests.
    lines = (ROOT / ".github/workflows/release.yml").read_text(encoding="utf-8").splitlines()
    step_start = lines.index(f"        id: {step_id}")
    script_start = lines.index("        run: |", step_start) + 1
    script_lines = []
    for line in lines[script_start:]:
        if line and not line.startswith("          "):
            break
        script_lines.append(line)
    return textwrap.dedent("\n".join(script_lines)) + "\n"


class TestReleaseInputs(unittest.TestCase):
    def test_deploy_includes_generated_catalogs_without_sources(self):
        entries = (ROOT / "deploy.txt").read_text(encoding="utf-8").splitlines()
        self.assertIn("i18n", entries)
        self.assertNotIn("i18n_src", entries)


@unittest.skipUnless(POWERSHELL, "PowerShell Core required")
class TestReleaseAssets(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.directory / "output"
        self.dist = self.directory / "pyappify_dist"
        self.dist.mkdir()

    def build(self, *, global_catalog_overrides=None, repo="SNamiris/ok-ap"):
        # Build from the checked-in JSON, with no tracked or pre-existing MO files.
        out = self.directory / "i18n"
        compile_all(out_dir=out)
        manifest = {"update": {"sources": [{"type": "github", "repo": repo}]}}
        app = "ok-ap/data/apps/ok-ap"
        for region in ("China", "Global"):
            base = f"ok-ap-win32-{region}"
            (self.dist / f"{base}-setup.exe").write_bytes(b"git installer")
            (self.dist / f"{base}-setup-http-update.exe").write_bytes(b"http installer")
            full = self.dist / f"{base}-full-v1.2.3.zip"
            with ZipFile(full, "w") as archive:
                archive.writestr(f"{app}/pyappify-package.json", json.dumps(manifest))
                archive.writestr("ok-ap/ok-ap.cmd", "@echo off\n")
                archive.writestr("ok-ap/ok-ap-updater.cmd", "@echo off\n")
                archive.writestr("ok-ap/ok-ap.exe", b"launcher")
                # Exercise both app layouts and a dependency with its own translations.
                root = f"{app}/working" if region == "China" else app
                archive.writestr(f"{app}/python/Lib/site-packages/lib/i18n/es_ES/LC_MESSAGES/ok.mo", b"third-party")
                catalogs = {
                    f"{locale}/LC_MESSAGES/ok.mo": mo_path_for(locale, out).read_bytes() for locale in SUPPORTED_LOCALES
                }
                if region == "Global" and global_catalog_overrides:
                    catalogs.update(global_catalog_overrides)
                for path, contents in catalogs.items():
                    if contents is not None:
                        archive.writestr(f"{root}/i18n/{path}", contents)
            index = {
                "app": "ok-ap",
                "platform": "win32",
                "profile": region,
                "version": "v1.2.3",
                "full": {
                    "file": full.name,
                    "size": full.stat().st_size,
                    "sha256": hashlib.sha256(full.read_bytes()).hexdigest(),
                },
            }
            (self.dist / f"{base}-update.json").write_text(json.dumps(index), encoding="utf-8")

    def run_step(self, step="prepare_assets"):
        script = self.directory / f"{step}.ps1"
        script.write_text("$ErrorActionPreference = 'Stop'\n" + workflow_step_script(step), encoding="utf-8")
        env = dict(
            os.environ,
            VERSION="v1.2.3",
            RELEASE_TAG="v1.2.3",
            GITHUB_REPOSITORY="SNamiris/ok-ap",
            GITHUB_OUTPUT=str(self.output),
        )
        if step == "verify_assets":
            outputs = dict(line.split("=", 1) for line in self.output.read_text(encoding="utf-8").splitlines())
            self.assertEqual(outputs["zip_version"], "v1.2.3")
            env["EXPECTED_HASHES"] = outputs["hashes"]
        assert POWERSHELL is not None
        return subprocess.run(
            [POWERSHELL, "-NoProfile", "-NonInteractive", "-File", str(script)],
            cwd=self.directory,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=30,
        )

    def test_both_regions_keep_names_and_detect_damage_after_artifact_download(self):
        self.build()
        result = self.run_step()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        expected = {
            f"ok-ap-win32-{region}-{suffix}"
            for region in ("China", "Global")
            for suffix in (
                "setup-v1.2.3.exe",
                "setup-v1.2.3-http-update.exe",
                "full-v1.2.3.zip",
                "update.json",
            )
        }
        self.assertEqual({file.name for file in self.dist.iterdir()}, expected)
        result = self.run_step("verify_assets")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        (self.dist / "ok-ap-win32-China-setup-v1.2.3-http-update.exe").write_bytes(b"truncated")
        result = self.run_step("verify_assets")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unexpected or corrupt release asset", result.stderr)

    def test_rejects_missing_catalog(self):
        self.build(global_catalog_overrides={"zh_TW/LC_MESSAGES/ok.mo": None})
        result = self.run_step()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("zh_TW/LC_MESSAGES/ok.mo", result.stderr)

    def test_rejects_empty_catalog(self):
        self.build(global_catalog_overrides={"ko_KR/LC_MESSAGES/ok.mo": b""})
        result = self.run_step()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("ko_KR/LC_MESSAGES/ok.mo", result.stderr)

    def test_rejects_stale_catalog_even_with_valid_zip_hash(self):
        self.build(global_catalog_overrides={"en_US/LC_MESSAGES/ok.mo": b"old catalog"})
        result = self.run_step()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Stale i18n catalog", result.stderr)
        self.assertIn("en_US/LC_MESSAGES/ok.mo", result.stderr)

    def test_rejects_leftover_spanish_catalog(self):
        self.build(global_catalog_overrides={"es_ES/LC_MESSAGES/ok.po": b"obsolete"})
        result = self.run_step()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unexpected locale es_ES", result.stderr)

    def test_rejects_wrong_update_source(self):
        self.build(repo="other/ok-ap")
        result = self.run_step()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Unexpected update source", result.stderr)
