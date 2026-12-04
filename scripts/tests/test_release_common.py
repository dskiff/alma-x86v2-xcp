"""Tests for scripts/release_common.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import contextlib
import io
import os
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


class GhTest(unittest.TestCase):
    """The gh api client, against a stand-in gh that answers what GH_FAKE says."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        gh = self.dir / "gh"
        # $GH_FAKE is "<exit> <stdout> <stderr>"; it saves its arguments and stdin.
        gh.write_text(
            "#!/bin/sh\n"
            'printf "%s\\n" "$@" >"$(dirname "$0")/args"\n'
            'case "$*" in *--input*) cat >"$(dirname "$0")/stdin" ;; esac\n'
            "set -- $GH_FAKE\n"
            'printf "%s" "$2"\n'
            'printf "%s" "$3" | tr _ " " >&2\n'
            'exit "$1"\n'
        )
        gh.chmod(0o755)
        self.old_path = os.environ["PATH"]
        os.environ["PATH"] = f"{self.dir}{os.pathsep}{self.old_path}"

    def tearDown(self):
        os.environ["PATH"] = self.old_path
        os.environ.pop("GH_FAKE", None)

    def fake(self, status: int, stdout: str, stderr: str = "") -> None:
        os.environ["GH_FAKE"] = f"{status} {stdout or '-'} {stderr or '-'}"

    def test_success(self):
        self.fake(0, '{"a":1}')
        self.assertEqual(common.gh_call("POST", "repos/o/r/x", {"b": 2}), (200, {"a": 1}))
        args = (self.dir / "args").read_text().split("\n")
        self.assertEqual(args[:6], ["api", "--method", "POST", "repos/o/r/x", "--input", "-"])
        self.assertEqual((self.dir / "stdin").read_text(), '{"b": 2}')

    def test_http_error(self):
        self.fake(1, '{"message":"Not_Found"}', "gh:_Not_Found_(HTTP_404)")
        self.assertEqual(common.gh_call("GET", "x"), (404, {"message": "Not_Found"}))
        self.assertFalse(common.gh_exists("x"))
        self.assertEqual(common.gh_text("x"), "")
        with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
            common.gh("GET", "x")

    def test_failure_without_a_status(self):
        self.fake(1, "", "error_connecting_to_api.github.com")
        with self.assertRaisesRegex(RuntimeError, "error connecting"):
            common.gh_call("GET", "x")
        with self.assertRaises(RuntimeError):
            common.gh_exists("x")
        self.assertEqual(common.gh_text("x"), "")

    def test_text(self):
        self.fake(0, "line")
        self.assertEqual(common.gh_call("GET", "x", text=True, accept=common.RAW), (200, "line"))
        self.assertIn(f"Accept: {common.RAW}", (self.dir / "args").read_text())
        self.assertEqual(common.gh_text("x"), "line")


if __name__ == "__main__":
    unittest.main()
