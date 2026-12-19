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


@unittest.skipUnless(POWERSHELL, "PowerShell Core required")
class TestReleaseAssets(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.output = self.directory / "output"
        self.dist = self.directory / "pyappify_dist"
        self.dist.mkdir()

    def build(self):
        manifest = {"update": {"sources": [{"type": "github", "repo": "SNamiris/ok-ap"}]}}
        for region in ("China", "Global"):
            base = f"ok-ap-win32-{region}"
            (self.dist / f"{base}-setup.exe").write_bytes(b"git installer")
            (self.dist / f"{base}-setup-http-update.exe").write_bytes(b"http installer")
            full = self.dist / f"{base}-full-v1.2.3.zip"
            with ZipFile(full, "w") as archive:
                archive.writestr("ok-ap/data/apps/ok-ap/pyappify-package.json", json.dumps(manifest))
                archive.writestr("ok-ap/ok-ap.cmd", "@echo off\n")
                archive.writestr("ok-ap/ok-ap-updater.cmd", "@echo off\n")
                archive.writestr("ok-ap/ok-ap.exe", b"launcher")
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
