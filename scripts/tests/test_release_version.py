"""Tests for scripts/release/version.sh.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release" / "version.sh"

sys.path.insert(0, str(ROOT / "scripts" / "release"))  # scripts/release/ledger.py imports release_common
spec = importlib.util.spec_from_file_location("release_ledger", ROOT / "scripts" / "release" / "ledger.py")
rl = importlib.util.module_from_spec(spec)
sys.modules["release_ledger"] = rl
spec.loader.exec_module(rl)

# Tags that are, or nearly are, release tags, and what check says of each
# (None: not a release tag).
TAGS: dict[str, str | None] = {
    "v0.20261204.0": "full 20261204 0",
    "v0.20261204.1": "full 20261204 1",
    "v0.20261204.12": "full 20261204 12",
    "v0.20261204.01": None,
    "v0.02261204.1": None,
    "v0.2026120.1": None,
    "v0.202612041.1": None,
    "v1.20261204.1": None,
    "v0.20261204": None,
    "v0.20261204.1-pre.0": None,
    "pre/v0.20261204.1-pre.0": "pre 20261204 1 0",
    "pre/v0.20261204.1-pre.10": "pre 20261204 1 10",
    "pre/v0.20261204.1-pre.01": None,
    "pre/v0.20261204.1": None,
    "pre/v0.20261204.01-pre.0": None,
    "pre/v1.20261204.1-pre.0": None,
    "refs/tags/v0.20261204.1": None,
    " v0.20261204.1": None,
    "v0.20261204.1 ": None,
    "v0.20261204.1\nv0.20261204.2": None,
    "v0.20261204.1\n": None,
    "": None,
}


def run(*args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.run(["bash", str(SCRIPT), *args], input=stdin, capture_output=True, text=True)


def check(tag: str) -> str | None:
    p = run("check", tag)
    return p.stdout.strip() if p.returncode == 0 else None


def hcl_release_pattern() -> re.Pattern[str]:
    """common.pkr.hcl's validation of the release variable, as a Python regex."""
    text = (ROOT / "common.pkr.hcl").read_text()
    m = re.search(r'can\(regex\("(.+?)", var\.release\)\)', text)
    assert m, "common.pkr.hcl's release validation moved: update this test"
    return re.compile(m.group(1).replace("\\\\", "\\"))


class Check(unittest.TestCase):
    def test_check(self):
        for tag, expected in TAGS.items():
            with self.subTest(tag=tag):
                p = run("check", tag)
                if expected is None:
                    self.assertEqual(p.returncode, 1)
                    self.assertEqual(p.stdout, "")
                    self.assertIn("isn't a release tag", p.stderr)
                else:
                    self.assertEqual(p.returncode, 0, p.stderr)
                    self.assertEqual(p.stdout, expected + "\n")

    def test_ledger_pattern_agrees(self):
        """scripts/release/ledger.py's RELEASE_TAG accepts exactly the full release tags."""
        for tag, expected in TAGS.items():
            with self.subTest(tag=tag):
                is_full = expected is not None and expected.startswith("full ")
                self.assertEqual(bool(rl.RELEASE_TAG.fullmatch(tag)), is_full)

    def test_packer_pattern_agrees(self):
        """common.pkr.hcl accepts dev and exactly the versions of release tags (less pre/)."""
        pattern = hcl_release_pattern()
        self.assertTrue(pattern.fullmatch("dev"))
        versions = {tag.removeprefix("pre/") for tag in TAGS}
        for version in versions:
            with self.subTest(version=version):
                expected = TAGS.get(version) is not None or TAGS.get("pre/" + version) is not None
                self.assertEqual(bool(pattern.fullmatch(version)), expected)

    def test_arguments(self):
        self.assertEqual(run("check").returncode, 2)
        self.assertEqual(run("check", "v0.20261204.1", "extra").returncode, 2)
        self.assertEqual(run("latest", "extra").returncode, 2)


class Latest(unittest.TestCase):
    def test_latest(self):
        lines = (
            "v0.20261204.9 2026-12-04T09:00:00Z\n"
            "v0.20261204.10 2026-12-04T10:00:00Z\n"
            "v0.20261130.12\n"
            "pre/v0.20261205.0-pre.0\n"
            "v0.20261205.01\n"
            "v1.20300101.0\n"
            "\n"
        )
        p = run("latest", stdin=lines)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stdout, "v0.20261204.10\n", "by date, then patch as a number")

    def test_none(self):
        self.assertEqual(run("latest", stdin="").stdout, "\n")
        self.assertEqual(run("latest", stdin="junk\npre/v0.20261205.0-pre.0\n").stdout, "\n")


class Next(unittest.TestCase):
    def test_next_version(self):
        taken = "v0.20261204.0\nv0.20261204.2\nv0.20261204.3-pre.0\nv0.20261203.9\n"
        self.assertEqual(run("20261204", "false", stdin=taken).stdout, "v0.20261204.3\n")
        self.assertEqual(run("20261204", "true", stdin=taken).stdout, "v0.20261204.3-pre.1\n")
        self.assertEqual(run("20261205", "false", stdin=taken).stdout, "v0.20261205.0\n")

    def test_usage(self):
        self.assertEqual(run("2026120", "false").returncode, 2)
        self.assertEqual(run("20261204", "maybe").returncode, 2)


if __name__ == "__main__":
    unittest.main()
