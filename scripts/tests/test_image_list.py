"""release/inputs.toml's images is the one list of images; this checks nothing else keeps one.

The workflows' matrices read it (scripts/release/inputs.py images --json),
build.sh and common.pkr.hcl find the images by their files, and
and `inputs.py check` checks those files against the list. (RPM lock push
takes its images from the lock run's artifacts.) This checks that nothing else names an image:
any image name in the workflows, the setup-build action, build.sh,
common.pkr.hcl, ci-build.sh or rpm-lock-run.sh, outside comments, would be a list that needs
an edit for a new image.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
IMAGE = re.compile(r"\balma[0-9]+\b")


def literal_names(text: str) -> list[tuple[int, str]]:
    """(line number, line) for each line that names an image outside a comment."""
    out = []
    for n, line in enumerate(text.splitlines(), 1):
        code = line.split("#", 1)[0] if not line.lstrip().startswith("#") else ""
        if IMAGE.search(code):
            out.append((n, line.strip()))
    return out


def checked_files() -> list[Path]:
    files = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    files += sorted((ROOT / ".github" / "actions" / "setup-build").iterdir())
    files += [ROOT / "build.sh", ROOT / "common.pkr.hcl", ROOT / "scripts" / "repro" / "ci-build.sh"]
    files += [ROOT / "scripts" / "release" / "rpm-lock-run.sh"]
    return [f for f in files if f.is_file()]


class ImageListTest(unittest.TestCase):
    def test_no_other_literal_list(self):
        for path in checked_files():
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertEqual(
                    literal_names(path.read_text()),
                    [],
                    "names an image: read release/inputs.toml's list instead (scripts/release/inputs.py images)",
                )

    def test_detects_a_literal_list(self):
        self.assertEqual(literal_names("        image: [alma9, alma10]\n"), [(1, "image: [alma9, alma10]")])
        self.assertEqual(literal_names("  # alma9 before alma10\nx: 1  # alma9\n"), [])
        self.assertEqual(literal_names('old=(output/"alma_${image#alma}"_*/)\n'), [])


if __name__ == "__main__":
    sys.exit(unittest.main())
