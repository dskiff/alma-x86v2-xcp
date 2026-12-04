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
        self.dir = Path(tempfile.mkdtemp())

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

    def test_summary_is_cut_to_fit(self):
        summary = self.dir / "summary.md"
        summary.write_text("x" * 100)
        lines = ["# Report", "```diff"] + [f"-line {n}" for n in range(500)] + ["```", "end"]
        report = "\n".join(lines) + "\n"
        old = compare.SUMMARY_LIMIT
        compare.SUMMARY_LIMIT = 100 + 1000
        try:
            compare.append_summary(str(summary), report)
        finally:
            compare.SUMMARY_LIMIT = old
        text = summary.read_text()
        added = text[100:]
        self.assertTrue(report.startswith(added.split("```\n\n_The report")[0]))
        self.assertLessEqual(len(added.encode()) - len(compare.CUT_NOTE) - 4, 1000)
        self.assertTrue(added.endswith("```\n" + compare.CUT_NOTE), "closes the open code block")
        self.assertNotIn("end\n", added)


if __name__ == "__main__":
    unittest.main()
