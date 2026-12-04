"""Tests for scripts/release-ledger.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release-ledger.py"

sys.path.insert(0, str(ROOT / "scripts"))  # the scripts import release_common
spec = importlib.util.spec_from_file_location("release_ledger", SCRIPT)
rl = importlib.util.module_from_spec(spec)
sys.modules["release_ledger"] = rl
spec.loader.exec_module(rl)

SHA = "1" * 40
A, B = "a" * 64, "b" * 64
RUN_URL = "https://github.com/owner/repo/actions/runs/123"


def entry(**changes: object) -> dict[str, object]:
    e: dict[str, object] = {
        "schema": 1,
        "kind": "build",
        "commit": SHA,
        "image": "alma9",
        "vhd_sha256": A,
        "content_digest": B,
        "almalinux": "9.7",
        "source": "release",
        "tag": "v0.20261203.0",
        "run_url": RUN_URL,
        "recorded_at": "2026-12-03T09:51:02Z",
        "runner": {"image_os": "ubuntu26", "kernel": "7.0.0-1020-azure"},
    }
    e.update(changes)
    return e


class Validate(unittest.TestCase):
    def test_valid(self):
        self.assertIsNone(rl.validate(entry()))
        self.assertIsNone(rl.validate(entry(source="check", tag=None)))

    def test_required(self):
        for key in ("run_url", "almalinux", "runner"):
            with self.subTest(key=key):
                self.assertIsNotNone(rl.validate(entry(**{key: None})))

    def test_release_needs_a_full_release_tag(self):
        for tag in (None, "pre/v0.20261203.0-pre.1", "v0.20261203.0-pre.1", "v0.20261203.01", "v1.0.0"):
            with self.subTest(tag=tag):
                self.assertIsNotNone(rl.validate(entry(tag=tag)))

    def test_check_has_no_tag(self):
        self.assertIsNotNone(rl.validate(entry(source="check")))

    def test_run_url(self):
        for url in ("https://github.com/owner/repo/actions/runs/1 x", "javascript:x", 5):
            with self.subTest(url=url):
                self.assertIsNotNone(rl.validate(entry(run_url=url)))

    def test_runner(self):
        for runner in ([], {"Image OS": "x"}, {"image_os": "a\nb"}, {"image_os": 1}, {"image_os": "x" * 501}):
            with self.subTest(runner=runner):
                self.assertIsNotNone(rl.validate(entry(runner=runner)))

    def test_almalinux(self):
        self.assertIsNotNone(rl.validate(entry(almalinux="9")))

    def test_kind_is_build(self):
        for kind in (None, "baseline"):
            with self.subTest(kind=kind):
                self.assertIsNotNone(rl.validate(entry(kind=kind)))


class FromRelease(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.path = self.dir / "release.json"
        self.path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "tag": "v0.20261203.0",
                    "commit": SHA,
                    "run_url": RUN_URL,
                    "images": {
                        "alma9": {
                            "vhd": {"sha256": A},
                            "content_digest": B,
                            "almalinux": "9.7",
                            "runner": {"image_os": "ubuntu26"},
                        }
                    },
                }
            )
        )

    def run_script(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "from-release", *args, str(self.path)], capture_output=True, text=True
        )

    def test_entries(self):
        p = self.run_script("--tag", "v0.20261203.0", "--commit", SHA)
        self.assertEqual(p.returncode, 0, p.stderr)
        (e,) = [json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual((e["tag"], e["commit"], e["source"]), ("v0.20261203.0", SHA, "release"))

    def test_other_tag_or_commit_fails(self):
        self.assertNotEqual(self.run_script("--tag", "v0.20261203.1", "--commit", SHA).returncode, 0)
        self.assertNotEqual(self.run_script("--tag", "v0.20261203.0", "--commit", "2" * 40).returncode, 0)

    def test_tag_and_commit_are_required(self):
        self.assertNotEqual(self.run_script("--tag", "v0.20261203.0").returncode, 0)
        self.assertNotEqual(self.run_script("--commit", SHA).returncode, 0)


class Moved(unittest.TestCase):
    def test_moved(self):
        self.assertTrue(rl.moved(422, {"message": "Update is not a fast forward"}))
        self.assertTrue(rl.moved(422, {"message": "Reference already exists"}))
        self.assertTrue(rl.moved(409, None))

    def test_refused(self):
        ruleset = "Repository rule violations found\n\nCannot update this protected ref."
        self.assertFalse(rl.moved(422, {"message": ruleset}))
        self.assertFalse(rl.moved(422, None))
        self.assertFalse(rl.moved(403, {"message": "Resource not accessible by integration"}))


if __name__ == "__main__":
    unittest.main()
