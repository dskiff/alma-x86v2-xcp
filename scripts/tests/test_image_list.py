"""release/inputs.toml's images is the one list of images; this checks nothing else keeps one.

The workflows' matrices read it (scripts/release/inputs.py images --json),
build.sh and common.pkr.hcl find the images by their files, and
`inputs.py check` checks those files against the list. What has to stay
literal is checked here:

- rpm-lock-push.yml's IMAGES. It runs from main with an App token and
  checks nothing out, so it can't read the list (and is left to its own
  security review). It must name every image: it only pushes the lockfiles
  of the images it names. It may name more, since workflow_run runs it as
  it is on main: a new image is added to it in a PR of its own, merged
  before the one that adds the image, whose RPM lock run it then pushes.
- Any other image name in the workflows, the setup-build action, build.sh,
  common.pkr.hcl or ci-build.sh, outside comments: a list that would need
  an edit for a new image.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import re
import sys
import unittest
from pathlib import Path

import tomllib

ROOT = Path(__file__).resolve().parents[2]
PUSH = ROOT / ".github" / "workflows" / "rpm-lock-push.yml"
IMAGE = re.compile(r"\balma[0-9]+\b")


def images() -> list[str]:
    with (ROOT / "release" / "inputs.toml").open("rb") as f:
        return list(tomllib.load(f)["images"])


def push_images(text: str) -> list[str]:
    """rpm-lock-push.yml's job-level IMAGES: a plain space-separated list."""
    found = re.findall(r"^      IMAGES: (.*)$", text, re.M)
    if len(found) != 1:
        raise ValueError(f"expected one IMAGES: line, found {len(found)}")
    names = found[0].split()
    if not names or not all(IMAGE.fullmatch(n) for n in names):
        raise ValueError(f"unexpected IMAGES: {found[0]!r}")
    return names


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
    return [f for f in files if f != PUSH and f.is_file()]


class ImageListTest(unittest.TestCase):
    def test_push_names_every_image(self):
        missing = sorted(set(images()) - set(push_images(PUSH.read_text())))
        self.assertEqual(
            missing,
            [],
            "rpm-lock-push.yml's IMAGES must name every image in release/inputs.toml (add it in a PR of "
            "its own first: README.md, Adding an image)",
        )

    def test_no_other_literal_list(self):
        for path in checked_files():
            with self.subTest(path=str(path.relative_to(ROOT))):
                self.assertEqual(
                    literal_names(path.read_text()),
                    [],
                    "names an image: read release/inputs.toml's list instead (scripts/release/inputs.py images)",
                )

    def test_detects_a_missing_push_image(self):
        text = PUSH.read_text()
        first = push_images(text)[0]
        broken = re.sub(rf"^(      IMAGES: .*)\b{first}\b ?", r"\1", text, count=1, flags=re.M)
        self.assertNotIn(first, push_images(broken))

    def test_detects_a_literal_list(self):
        self.assertEqual(literal_names("        image: [alma9, alma10]\n"), [(1, "image: [alma9, alma10]")])
        self.assertEqual(literal_names("  # alma9 before alma10\nx: 1  # alma9\n"), [])
        self.assertEqual(literal_names('old=(output/"alma_${image#alma}"_*/)\n'), [])


if __name__ == "__main__":
    sys.exit(unittest.main())
