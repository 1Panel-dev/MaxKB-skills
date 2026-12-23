"""Check the installable ZIPs without reading any developer's .env."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from zipfile import ZipFile

from scripts.package_skills import package


ROOT = Path(__file__).resolve().parents[1]
ENTRIES = {
    "maxkb-agents": ("scripts/main.py",),
    "maxkb-knowledge-maintenance": (
        "scripts/maxkb_knowledge.py",
        "scripts/client.py",
        "scripts/adapters/__init__.py",
        "scripts/adapters/v2.py",
        "scripts/adapters/v3.py",
        "references/api.md",
    ),
}


class PackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()

    def source(self, name):
        directory = self.work / "skills" / name
        for member in ("SKILL.md", ".env.example", *ENTRIES[name]):
            target = directory / member
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / "skills" / name / member, target)
        return directory

    def test_packages_are_reproducible_isolated_and_runnable(self):
        for name, resources in ENTRIES.items():
            with self.subTest(skill=name):
                source = self.source(name)
                (source / ".env").write_text("MAXKB_TOKEN=private")
                (source / "scripts" / "debug.py").write_text("private")
                (source / "_user_meta.json").write_text("{}")
                archive = package(source, self.work / "dist")
                self.assertEqual(archive.read_bytes(), package(source, self.work / "again").read_bytes())
                with ZipFile(archive) as z:
                    self.assertIsNone(z.testzip())
                    expected = {name + "/" + path for path in ("SKILL.md", ".env.example", *resources)}
                    self.assertEqual(set(z.namelist()), expected)
                    z.extractall(self.work / "installed")
                installed = self.work / "installed" / name
                script = installed / resources[0]
                # Use a foreign working directory to catch accidental relative imports or .env lookups.
                (self.work / ".env").write_text("MAXKB_API_BASE=invalid\nMAXKB_WORKSPACE_ID=wrong\n")
                env = {k: v for k, v in os.environ.items() if not k.startswith("MAXKB_")}
                result = subprocess.run(
                    [sys.executable, "-B", str(script), "--help"],
                    cwd=self.work,
                    env=env,
                    capture_output=True,
                    check=True,
                )
                self.assertTrue(result.stdout)
                shutil.copyfile(installed / ".env.example", installed / ".env")
                if name == "maxkb-agents":
                    result = subprocess.run(
                        [sys.executable, "-B", str(script), "--maxkb-version", "v3", "version"],
                        cwd=self.work,
                        env=env,
                        capture_output=True,
                        check=True,
                    )
                    self.assertEqual(json.loads(result.stdout)["data"], {"version": "v3", "source": "override"})
                else:
                    result = subprocess.run(
                        [
                            sys.executable,
                            "-B",
                            str(script),
                            "--dry-run",
                            "--knowledge-id",
                            "demo",
                            "image",
                            "import",
                            "--file-id",
                            "00000000-0000-0000-0000-000000000001",
                        ],
                        cwd=self.work,
                        env=env,
                        capture_output=True,
                        check=True,
                    )
                    plan = json.loads(result.stdout)
                    self.assertEqual(plan["method"], "PUT")
                    self.assertEqual(
                        plan["url"],
                        "https://maxkb.example/admin/api/workspace/default/knowledge/demo/document/image/batch_create",
                    )

    def test_refuse_linked_secret_and_keep_existing_good_package(self):
        source = self.source("maxkb-agents")
        out = self.work / "dist"
        archive = package(source, out)
        good = archive.read_bytes()
        template = source / ".env.example"
        template.rename(source / ".env")
        try:
            template.symlink_to(".env")
        except OSError:
            self.skipTest("Symlinks not available")
        with self.assertRaises(ValueError):
            package(source, out)
        self.assertEqual(archive.read_bytes(), good)
        self.assertEqual(list(out.iterdir()), [archive])
