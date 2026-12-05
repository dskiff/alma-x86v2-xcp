"""Tests for the lockfile seal in scripts/build/rpm-lock.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import contextlib
import importlib.util
import io
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "build" / "rpm-lock.py"

spec = importlib.util.spec_from_file_location("rpm_lock", SCRIPT)
rpm_lock = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rpm_lock)


class SealTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.root)
        (self.root / "rpms").mkdir()
        (self.root / "rpms" / "img.repos").write_text("baseos https://example.org/9/BaseOS/\n")
        self.packages = self.root / "packages.txt"
        self.packages.write_text("bash-5.1-1.x86_64\ngpg-pubkey-1-2\n")
        patches = [
            mock.patch.object(rpm_lock, "ROOT", str(self.root)),
            mock.patch.object(
                rpm_lock,
                "repomd",
                return_value=("100", {"group": ("repodata/c.xml", "sha256", "a" * 64)}),
            ),
            mock.patch.object(
                rpm_lock,
                "primary",
                return_value={"bash-5.1-1.x86_64": ("Packages/bash-5.1-1.x86_64.rpm", "b" * 64, "10")},
            ),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        with contextlib.redirect_stdout(io.StringIO()):
            rpm_lock.lock("img", [str(self.packages)])
        self.lockfile = self.root / "rpms" / "img.lock"

    def sealed(self):
        """sealed()'s exit status and stderr."""
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            try:
                rpm_lock.sealed(["img"])
            except SystemExit as e:
                return e.code, err.getvalue()
        return 0, err.getvalue()

    def test_lock_seals_its_output(self):
        self.assertTrue(self.lockfile.read_text().splitlines()[-1].startswith("# Seal: "))
        self.assertEqual(rpm_lock.seal_state("img"), "fresh")
        self.assertEqual(self.sealed()[0], 0)

    def test_renovate_bump_is_stale(self):
        # What Renovate's regex manager does: only a repo line's revision.
        text = self.lockfile.read_text()
        self.assertIn("/9/BaseOS/ 100\n", text)
        self.lockfile.write_text(text.replace("/9/BaseOS/ 100\n", "/9/BaseOS/ 101\n"))
        self.assertEqual(rpm_lock.seal_state("img"), "stale")
        status, err = self.sealed()
        self.assertEqual(status, 1)
        self.assertIn("rpms/img.lock is stale", err)

    def test_relock_is_fresh_again(self):
        text = self.lockfile.read_text()
        self.lockfile.write_text(text.replace("/9/BaseOS/ 100\n", "/9/BaseOS/ 101\n"))
        with contextlib.redirect_stdout(io.StringIO()):
            rpm_lock.lock("img", [str(self.packages)])
        self.assertEqual(rpm_lock.seal_state("img"), "fresh")
        # Same resolution, same file: RPM lock pushes nothing.
        self.assertEqual(self.lockfile.read_text(), text)

    def test_no_seal_is_stale(self):
        lines = self.lockfile.read_text().splitlines(keepends=True)
        self.lockfile.write_text("".join(lines[:-1]))
        self.assertEqual(rpm_lock.seal_state("img"), "stale")
        status, err = self.sealed()
        self.assertEqual(status, 1)
        self.assertIn("rpms/img.lock is stale", err)

    def test_missing_lockfile_fails_like_a_stale_one(self):
        # A new image, before RPM lock writes its first lockfile.
        self.lockfile.unlink()
        self.assertEqual(rpm_lock.seal_state("img"), "missing")
        status, err = self.sealed()
        self.assertEqual(status, 1)
        self.assertIn("rpms/img.lock doesn't exist yet", err)

    def test_line_after_the_seal_is_stale(self):
        with self.lockfile.open("a") as f:
            f.write("rpm baseos Packages/x.rpm " + "c" * 64 + " 1\n")
        self.assertEqual(rpm_lock.seal_state("img"), "stale")

    def test_fetch_refuses_an_unsealed_lockfile(self):
        lines = self.lockfile.read_text().splitlines(keepends=True)
        self.lockfile.write_text("".join(lines[:-1]))
        with (
            mock.patch.dict(os.environ, {"RPM_LOCK_ALLOW_STALE": ""}),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            rpm_lock.fetch("img", str(self.root / "out"))
        self.assertFalse((self.root / "out").exists())

    def test_fetch_refuses_a_stale_lockfile(self):
        text = self.lockfile.read_text()
        self.lockfile.write_text(text.replace("/9/BaseOS/ 100\n", "/9/BaseOS/ 101\n"))
        with (
            mock.patch.dict(os.environ, {"RPM_LOCK_ALLOW_STALE": ""}),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit),
        ):
            rpm_lock.fetch("img", str(self.root / "out"))
        self.assertFalse((self.root / "out").exists())


if __name__ == "__main__":
    unittest.main()
