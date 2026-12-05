"""Tests for the lockfile seal and grammar in scripts/build/rpm-lock.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import contextlib
import hashlib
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


def reseal(body: str) -> str:
    """body with a fresh seal, as if rpm-lock.py lock had written it."""
    return body + f"# Seal: {hashlib.sha256(body.encode()).hexdigest()}\n"


class ValidateTest(unittest.TestCase):
    """rpm-lock.py validate, which RPM lock push runs on a lock run's artifact."""

    REPOS = "# a comment\nbaseos https://example.org/9/BaseOS/\nepel   https://example.org/epel/9\n"
    BODY = (
        "# header\n"
        "repo baseos https://example.org/9/BaseOS/ 100\n"
        "repo epel https://example.org/epel/9/ 7\n"
        f"comps baseos repodata/c.xml.gz {'a' * 64}\n"
        f"rpm baseos Packages/bash-5.1-1.x86_64.rpm {'b' * 64} 10\n"
        f"rpm epel Packages/z/zstd-1.5-1.el9.x86_64.rpm {'c' * 64} 11\n"
    )

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.repos = self.dir / "img.repos"
        self.repos.write_text(self.REPOS)
        self.lock = self.dir / "img.lock"

    def validate(self, data):
        """validate()'s exit status and stderr for a lockfile's contents."""
        self.lock.write_bytes(data.encode() if isinstance(data, str) else data)
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            try:
                rpm_lock.validate(str(self.lock), str(self.repos))
            except SystemExit as e:
                return e.code, err.getvalue()
        return 0, err.getvalue()

    def assertRejects(self, data, message):
        status, err = self.validate(data)
        self.assertEqual(status, 1, err)
        self.assertIn(message, err)

    def test_accepts_a_lockfile_as_lock_writes_it(self):
        self.assertEqual(self.validate(reseal(self.BODY)), (0, ""))

    def test_accepts_the_committed_lockfiles(self):
        for lock in sorted((ROOT / "rpms").glob("*.lock")):
            with self.subTest(lock=lock.name):
                self.repos.write_text(lock.with_suffix(".repos").read_text())
                self.assertEqual(self.validate(lock.read_bytes())[0], 0)

    def test_rejects_a_broken_seal(self):
        self.assertRejects(reseal(self.BODY).replace(" 100\n", " 101\n"), "seal doesn't match")
        self.assertRejects(self.BODY, "seal doesn't match")

    def test_rejects_other_repositories(self):
        other = self.BODY.replace("https://example.org/epel/9/", "https://evil.example/epel/9/")
        self.assertRejects(reseal(other), "aren't")
        dropped = self.BODY.replace("repo epel https://example.org/epel/9/ 7\n", "")
        self.assertRejects(reseal(dropped), "no repo line for epel")

    def test_rejects_paths_out_of_the_repository(self):
        for path in ("../x.rpm", "Packages/../../x.rpm", "/etc/x.rpm", "./x.rpm", "Packages/x y.rpm"):
            with self.subTest(path=path):
                bad = self.BODY.replace("Packages/bash-5.1-1.x86_64.rpm", path)
                self.assertRejects(reseal(bad), "not a repo, comps or rpm line")

    def test_rejects_malformed_lines(self):
        for old, new in (
            (" 100\n", " 100 extra\n"),
            ("https://example.org/9/BaseOS/", "http://example.org/9/BaseOS/"),
            ("a" * 64, "A" * 64),
            ("rpm baseos", "rpm  baseos"),
            ("# header\n", "\n"),
        ):
            with self.subTest(new=new):
                self.assertRejects(reseal(self.BODY.replace(old, new, 1)), "not a repo, comps or rpm line")

    def test_rejects_non_ascii_and_oversize(self):
        self.assertRejects(reseal(self.BODY + "# caf\u00e9\n"), "printable ASCII")
        self.assertRejects(reseal(self.BODY + "#\tx\n"), "printable ASCII")
        self.assertRejects(reseal(self.BODY).rstrip("\n"), "printable ASCII")
        self.assertRejects(reseal(self.BODY + "#" * rpm_lock.MAX_LOCK + "\n"), "over")


if __name__ == "__main__":
    unittest.main()
