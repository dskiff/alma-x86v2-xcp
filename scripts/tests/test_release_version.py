"""Tests for scripts/release-version.sh.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release-version.sh"

sys.path.insert(0, str(ROOT / "scripts"))  # release-ledger.py imports release_common
spec = importlib.util.spec_from_file_location("release_ledger", ROOT / "scripts" / "release-ledger.py")
rl = importlib.util.module_from_spec(spec)
sys.modules["release_ledger"] = rl
spec.loader.exec_module(rl)

# Tags that are, or nearly are, release tags.
TAGS = [
    "v0.20261204.0",
    "v0.20261204.1",
    "v0.20261204.12",
    "v0.20261204.01",
    "v0.02261204.1",
    "v0.2026120.1",
    "v0.202612041.1",
    "v1.20261204.1",
    "v0.20261204",
    "v0.20261204.1-pre.0",
    "pre/v0.20261204.1-pre.0",
    "pre/v0.20261204.1-pre.10",
    "pre/v0.20261204.1-pre.01",
    "pre/v0.20261204.1",
    "pre/v0.20261204.01-pre.0",
    "refs/tags/v0.20261204.1",
    " v0.20261204.1",
    "v0.20261204.1 ",
    "v0.20261204.1\nv0.20261204.2",
    "v0.20261204.1\n",
    "",
]


def run(*args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *args], input=stdin, capture_output=True, text=True)


def check(tag: str) -> str | None:
    p = run("check", tag)
    return p.stdout.strip() if p.returncode == 0 else None


class Check(unittest.TestCase):
    def test_full_and_pre(self):
        self.assertEqual(check("v0.20261204.12"), "full 20261204 12")
        self.assertEqual(check("pre/v0.20261204.1-pre.10"), "pre 20261204 1 10")

    def test_not_release_tags(self):
        for tag in TAGS:
            with self.subTest(tag=tag):
                if check(tag) is None:
                    self.assertNotEqual(run("check", tag).stderr, "")

    def test_ledger_pattern_agrees(self):
        """release-ledger.py's RELEASE_TAG accepts exactly the full release tags."""
        for tag in TAGS:
            with self.subTest(tag=tag):
                kind = (check(tag) or "").split(" ")[0]
                self.assertEqual(bool(rl.RELEASE_TAG.fullmatch(tag)), kind == "full")


class Next(unittest.TestCase):
    def test_next_version(self):
        taken = "v0.20261204.0\nv0.20261204.2\nv0.20261204.3-pre.0\nv0.20261203.9\n"
        self.assertEqual(run("20261204", "false", stdin=taken).stdout.strip(), "v0.20261204.3")
        self.assertEqual(run("20261204", "true", stdin=taken).stdout.strip(), "v0.20261204.3-pre.1")
        self.assertEqual(run("20261205", "false", stdin=taken).stdout.strip(), "v0.20261205.0")

    def test_usage(self):
        self.assertEqual(run("2026120", "false").returncode, 2)
        self.assertEqual(run("check").returncode, 2)


if __name__ == "__main__":
    unittest.main()
