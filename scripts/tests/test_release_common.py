"""Tests for scripts/release_common.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import release_common as common  # noqa: E402

A, B = "a" * 64, "b" * 64


class ReadSumsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_sha256sum_output(self):
        path = self.dir / "SHA256SUMS"
        path.write_text(f"{A}  ./x.vhd\n\n{B}  manifest/root  with spaces\n")
        self.assertEqual(common.read_sums(path), {"./x.vhd": A, "manifest/root  with spaces": B})

    def test_bad_line_fails(self):
        for line in (f"{A[:-1]}  x", f"{A.upper()}  x", f"{A} x", f"{A}  "):
            path = self.dir / "SHA256SUMS"
            path.write_text(line + "\n")
            with self.subTest(line=line), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit):
                    common.read_sums(path)
                self.assertIn("bad line", err.getvalue())

    def test_missing(self):
        path = self.dir / "nope"
        self.assertEqual(common.read_sums(path, missing_ok=True), {})
        with self.assertRaises(FileNotFoundError):
            common.read_sums(path)


class ReadSnapshotTest(unittest.TestCase):
    def test_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp)
            self.assertIsNone(common.read_snapshot(snap))
            (snap / "digest").mkdir()
            (snap / "files.sha256").write_text(f"{A}  ./SHA256SUMS\n{B}  ./alma9.vhd\n")
            self.assertIsNone(common.read_snapshot(snap), "no DIGEST: an unfinished build")
            (snap / "digest" / "DIGEST").write_text(A + "\n")
            self.assertEqual(common.read_snapshot(snap), {"vhd_sha256": B, "content_digest": A})
            (snap / "files.sha256").write_text(f"{A}  ./SHA256SUMS\n")
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                common.read_snapshot(snap)


class ParseRunnerTest(unittest.TestCase):
    def test_parse_runner(self):
        text = "image_os: ubuntu26\nno separator\nqemu: 10.1: extra\n"
        self.assertEqual(common.parse_runner(text), {"image_os": "ubuntu26", "qemu": "10.1: extra"})


if __name__ == "__main__":
    unittest.main()
