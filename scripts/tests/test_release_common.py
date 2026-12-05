"""Tests for scripts/release/release_common.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "release"))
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


class AlmalinuxVersionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "os-release"

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_version_id(self):
        for line in ('VERSION_ID="9.9"', "VERSION_ID=10.1"):
            self.path.write_text(f'NAME="AlmaLinux"\n{line}\nID="almalinux"\n')
            with self.subTest(line=line):
                self.assertEqual(common.almalinux_version(self.path), line.split("=")[1].strip('"'))

    def test_missing_fails(self):
        for text in (None, 'VERSION_ID="9"\n', 'VERSION="9.9"\n'):
            if text is None:
                self.path.unlink(missing_ok=True)
            else:
                self.path.write_text(text)
            with self.subTest(text=text), contextlib.redirect_stderr(io.StringIO()) as err:
                with self.assertRaises(SystemExit):
                    common.almalinux_version(self.path)
                self.assertIn("has no VERSION_ID", err.getvalue())

    def test_cli(self):
        script = Path(common.__file__)
        self.path.write_text('VERSION_ID="10.1"\n')
        p = subprocess.run(
            [sys.executable, str(script), "almalinux-version", str(self.path)], capture_output=True, text=True
        )
        self.assertEqual((p.returncode, p.stdout), (0, "10.1\n"))
        self.path.write_text("")
        p = subprocess.run(
            [sys.executable, str(script), "almalinux-version", str(self.path)], capture_output=True, text=True
        )
        self.assertEqual(p.returncode, 1)
        self.assertEqual(subprocess.run([sys.executable, str(script)], capture_output=True).returncode, 2)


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


def response(status: int, body: bytes = b"", reason: str = "X") -> bytes:
    """gh api --include's stdout (gh 2.89.0): an LF status line, CRLF headers."""
    return f"HTTP/1.1 {status} {reason}\nContent-Type: application/json\r\n\r\n".encode() + body


class GhTest(unittest.TestCase):
    """gh_call and its wrappers, with subprocess.run mocked: gh_call is a
    function of what gh prints."""

    def gh(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0, raises: Exception | None = None):
        def run(cmd, **kwargs):
            self.cmd, self.kwargs = cmd, kwargs
            if raises:
                raise raises
            return subprocess.CompletedProcess(cmd, returncode, stdout, stderr)

        return mock.patch("release_common.subprocess.run", side_effect=run)

    def test_success_with_its_real_status(self):
        with self.gh(response(201, b'{"sha":"x"}')):
            self.assertEqual(common.gh_call("POST", "repos/o/r/git/trees", {"b": 2}), (201, {"sha": "x"}))
        self.assertEqual(
            self.cmd, ["gh", "api", "--include", "--method", "POST", "repos/o/r/git/trees", "--input", "-"]
        )
        self.assertEqual(self.kwargs["input"], b'{"b": 2}')
        self.assertEqual(self.kwargs["timeout"], common.GH_TIMEOUT)

    def test_no_body_and_no_stdin(self):
        with self.gh(response(204)):
            self.assertEqual(common.gh_call("DELETE", "x"), (204, None))
        self.assertIs(self.kwargs["stdin"], subprocess.DEVNULL)
        self.assertNotIn("input", self.kwargs)

    def test_error_with_a_message(self):
        out = response(404, b'{"message":"Not Found","status":"404"}', "Not Found")
        with self.gh(out, b"gh: Not Found (HTTP 404)\n", 1):
            self.assertEqual(common.gh_call("GET", "x"), (404, {"message": "Not Found", "status": "404"}))
            self.assertFalse(common.gh_exists("x"))
            self.assertEqual(common.gh_text("x"), "")
            with self.assertRaisesRegex(RuntimeError, "HTTP 404"):
                common.gh("GET", "x")

    def test_error_without_a_message(self):
        """gh prints a bare "gh: HTTP 502" for a body that isn't JSON with a message."""
        with self.gh(response(502, b"<html>Bad gateway</html>\n"), b"gh: HTTP 502\n", 1):
            self.assertEqual(common.gh_call("GET", "x"), (502, "<html>Bad gateway</html>"))
            with self.assertRaisesRegex(RuntimeError, "HTTP 502"):
                common.gh_exists("x")
        with self.gh(response(404, b'{"documentation_url":"u"}'), b"gh: HTTP 404\n", 1):
            self.assertFalse(common.gh_exists("x"))

    def test_a_message_that_looks_like_a_status_is_not_one(self):
        msg = b"gh: proxy said (HTTP 404)\n"
        with self.gh(b"", msg, 1), self.assertRaisesRegex(RuntimeError, "proxy said"):
            common.gh_call("GET", "x")

    def test_no_response(self):
        with self.gh(b"", b"error connecting to api.github.com\n", 1):
            with self.assertRaisesRegex(RuntimeError, "error connecting"):
                common.gh_call("GET", "x")
            with self.assertRaises(RuntimeError):
                common.gh_exists("x")
            self.assertEqual(common.gh_text("x"), "")
        timeout = subprocess.TimeoutExpired("gh", 60)
        with self.gh(raises=timeout), self.assertRaisesRegex(RuntimeError, "no answer in"):
            common.gh_call("GET", "x")
        with self.gh(raises=FileNotFoundError("gh")), self.assertRaises(RuntimeError):
            common.gh_call("GET", "x")

    def test_a_successful_body_that_is_not_json(self):
        with self.gh(response(200, b"<html>")), self.assertRaisesRegex(RuntimeError, "isn't JSON"):
            common.gh_call("GET", "x")

    def test_text_is_byte_faithful(self):
        with self.gh(response(200, b"a\r\nb\rc\n\n")):
            self.assertEqual(common.gh_call("GET", "x", text=True, accept=common.RAW), (200, "a\r\nb\rc\n\n"))
        self.assertEqual(self.cmd[-2:], ["-H", f"Accept: {common.RAW}"])

    def test_text_that_is_not_utf8(self):
        with self.gh(response(200, b"ok \xff\n")):
            with self.assertRaisesRegex(RuntimeError, "isn't UTF-8"):
                common.gh_call("GET", "x", text=True)
            # gh_text is best-effort: a job's log with a stray byte still reads.
            self.assertEqual(common.gh_text("x"), "ok \ufffd\n")


if __name__ == "__main__":
    unittest.main()
