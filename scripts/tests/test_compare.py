"""Tests for scripts/repro/compare.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "repro" / "compare.py"

sys.path.insert(0, str(ROOT / "scripts"))
spec = importlib.util.spec_from_file_location("compare", SCRIPT)
compare = importlib.util.module_from_spec(spec)
spec.loader.exec_module(compare)

A, B = "a" * 64, "b" * 64


def snapshot(root: Path, vhd: str, digest: str) -> Path:
    """The parts of a scripts/repro/snapshot.sh snapshot the verdict reads."""
    root.mkdir(parents=True)
    (root / "files.sha256").write_text(f"{vhd}  ./alma_9_x.vhd\n")
    (root / "digest").mkdir()
    (root / "digest" / "DIGEST").write_text(digest + "\n")
    return root


class Compare(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)

    def run_script(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True)

    def test_identical(self):
        a = snapshot(self.dir / "a", A, B)
        b = snapshot(self.dir / "b", A, B)
        summary = self.dir / "summary.md"
        summary.write_text("## alma9\n")
        p = self.run_script("--check", "--summary", str(summary), str(a), str(b))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("byte for byte identical", p.stdout)
        self.assertEqual(summary.read_text(), "## alma9\n" + p.stdout, "appends the whole report")
        self.assertEqual(p.stderr, "")

    def test_differs(self):
        a = snapshot(self.dir / "a", A, A)
        b = snapshot(self.dir / "b", B, B)
        p = self.run_script("--check", str(a), str(b))
        self.assertEqual(p.returncode, 1)
        self.assertEqual(
            p.stderr.strip(),
            "compare.py: the VHDs aren't byte for byte identical and the content digests differ",
        )
        # Without --check it only reports.
        self.assertEqual(self.run_script(str(a), str(b)).returncode, 0)

    def test_only_the_vhd_differs(self):
        a = snapshot(self.dir / "a", A, B)
        b = snapshot(self.dir / "b", B, B)
        p = self.run_script("--check", str(a), str(b))
        self.assertEqual(p.returncode, 1)
        self.assertEqual(p.stderr.strip(), "compare.py: the VHDs aren't byte for byte identical")

    def test_a_damaged_snapshot_is_an_error_and_keeps_the_partial_report(self):
        a = snapshot(self.dir / "a", A, B)
        b = snapshot(self.dir / "b", A, B)
        (b / "files.sha256").write_text("garbage\n")
        summary = self.dir / "summary.md"
        p = self.run_script("--check", "--summary", str(summary), str(a), str(b))
        self.assertEqual(p.returncode, 2, "couldn't compare, which isn't 'differs' (1)")
        self.assertIn("bad line 'garbage'", p.stderr)
        self.assertIn("## Content digest", p.stdout)
        self.assertIn("## Build output files", p.stdout)
        self.assertEqual(summary.read_text(), p.stdout)

    def test_bad_arguments_are_an_error(self):
        self.assertEqual(self.run_script("--check", "only-one").returncode, 2)

    def append(self, used: int, markdown: str, limit: int) -> str:
        """What append_summary adds to a summary already `used` bytes long."""
        summary = self.dir / "summary.md"
        summary.write_text("x" * used)
        old = compare.SUMMARY_LIMIT
        compare.SUMMARY_LIMIT = limit
        try:
            compare.append_summary(str(summary), markdown)
        finally:
            compare.SUMMARY_LIMIT = old
        return summary.read_text()[used:]

    def test_summary_that_fits(self):
        report = "# Report\nline\n"
        self.assertEqual(self.append(10, report, 10 + len(report)), report, "exactly fits: not cut")

    def test_summary_cut_inside_a_code_block(self):
        lines = ["# Report", "```diff"] + [f"-line {n}" for n in range(500)] + ["```", "end"]
        report = "\n".join(lines) + "\n"
        added = self.append(100, report, 1100)
        kept = added.removesuffix("```\n" + compare.CUT_NOTE)
        self.assertNotEqual(kept, added, "closes the open code block, then the note")
        self.assertTrue(report.startswith(kept) and kept.endswith("\n"), "cut at a line boundary")
        self.assertLessEqual(len(kept.encode()), 1000)
        self.assertGreater(len(kept.encode()), 1000 - len("-line 499\n"))

    def test_summary_cut_outside_a_code_block(self):
        report = "".join(f"- `path/{n}` \u00e9\n" for n in range(200))
        added = self.append(0, report, 500)
        kept = added.removesuffix(compare.CUT_NOTE)
        self.assertNotEqual(kept, added)
        self.assertNotIn("```", added, "no fence when none is open")
        self.assertTrue(report.startswith(kept))

    def test_summary_already_full(self):
        self.assertEqual(self.append(600, "# Report\n", 500), compare.CUT_NOTE)


if __name__ == "__main__":
    unittest.main()
