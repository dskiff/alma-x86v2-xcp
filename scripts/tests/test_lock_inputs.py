"""The RPM lock inputs are listed twice; this checks the lists agree.

- rpm-lock.yml's on.pull_request.paths (GitHub's path filter syntax), which
  must stay literal YAML,
- the is_input() shell function in scripts/build/rpm-lock-run.sh, which
  rpm-lock.yml's guard job and rpm-lock-push.yml use.

It also checks that neither workflow keeps a copy of its own.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LOCK = ROOT / ".github" / "workflows" / "rpm-lock.yml"
PUSH = ROOT / ".github" / "workflows" / "rpm-lock-push.yml"
RUN = ROOT / "scripts" / "build" / "rpm-lock-run.sh"

GLOB_CHARS = set("*?[]{}!")


def paths_filter(text: str) -> list[str]:
    """The on.pull_request.paths list of a workflow, read as text."""
    m = re.search(r"^on:\n(?:[ #].*\n|\n)*?  pull_request:\n((?:    .*\n|\n)*)", text, re.M)
    if not m:
        raise ValueError("no on.pull_request block")
    block = m.group(1)
    m = re.search(r"^    paths:\n((?:      - .*\n)+)", block, re.M)
    if not m:
        raise ValueError("no on.pull_request.paths list")
    out = []
    for line in m.group(1).splitlines():
        item = re.fullmatch(r'      - "([^"]+)"', line)
        if not item:
            raise ValueError(f"unexpected paths entry: {line!r}")
        out.append(item.group(1))
    return out


def is_input_source(text: str) -> str:
    """The text of the one is_input() function in a file."""
    found = re.findall(r"^( *)is_input\(\) \{\n(.*?)^\1\}\n", text, re.M | re.S)
    if len(found) != 1:
        raise ValueError(f"expected one is_input(), found {len(found)}")
    indent, body = found[0]
    return f"is_input() {{\n{body}}}\n"


def is_input_filter(source: str) -> list[str]:
    """is_input()'s case arms, as GitHub path filters.

    Only the shape the function has is understood, so that a reworded copy
    fails here instead of comparing wrongly: arms returning 0 for literal
    paths or `dir/*` (any depth, as a bash case glob), then a `*/*) return
    1` arm, then arms returning 0 for root-level globs, then `return 1`.
    """
    body = [line.strip() for line in source.splitlines()[1:-1] if line.strip()]
    if body[:1] != ['case "$1" in'] or body[-2:] != ["esac", "return 1"]:
        raise ValueError(f"unexpected is_input() shape:\n{source}")
    out: list[str] = []
    seen_guard = False
    for arm in body[1:-2]:
        m = re.fullmatch(r"(.+?)\) return ([01]) ;;", arm)
        if not m:
            raise ValueError(f"unexpected case arm: {arm!r}")
        patterns = [p.strip() for p in m.group(1).split("|")]
        if patterns == ["*/*"] and m.group(2) == "1" and not seen_guard:
            seen_guard = True
            continue
        if m.group(2) != "0":
            raise ValueError(f"unexpected case arm: {arm!r}")
        for p in patterns:
            if not seen_guard and p.endswith("/*") and not GLOB_CHARS & set(p[:-2]):
                out.append(p + "*")  # bash's * crosses /, like GitHub's **
            elif not seen_guard and not GLOB_CHARS & set(p):
                out.append(p)
            elif seen_guard and "/" not in p:
                out.append(p)  # only root-level paths get here
            else:
                raise ValueError(f"unexpected case pattern: {p!r} in {arm!r}")
    if not seen_guard:
        raise ValueError("is_input() has no `*/*) return 1 ;;` arm")
    return out


def github_glob(pattern: str) -> re.Pattern[str]:
    """GitHub's path filter glob, for the forms the lists use."""
    rx = ""
    for part in re.split(r"(\*\*|\*)", pattern):
        rx += {"**": ".*", "*": "[^/]*"}.get(part, re.escape(part))
    return re.compile(rx)


def sample_paths(filters: list[str]) -> list[str]:
    """Paths on both sides of each filter's edges."""
    paths = {"README.md", "x.pkr.hcl.bak", "scripts/other.sh", "a/b.pkr.hcl"}
    for f in filters:
        stem = f.replace("**", "").replace("*", "")
        paths.update({stem, f"{stem}x", f"{stem}a/b", f"x/{stem}", f"x{stem}"})
        if "*" in f:
            paths.update({f.replace("**", "a/b").replace("*", "a"), f.replace("*", "")})
    return sorted(p for p in paths if p and not p.endswith("/"))


class LockInputsTest(unittest.TestCase):
    def setUp(self):
        self.lock_text = LOCK.read_text()
        self.run_text = RUN.read_text()

    def test_lists_agree(self):
        paths = paths_filter(self.lock_text)
        run = is_input_filter(is_input_source(self.run_text))
        self.assertEqual(len(paths), len(set(paths)), "duplicate paths entry")
        self.assertEqual(sorted(run), sorted(paths), "rpm-lock-run.sh is_input() differs from rpm-lock.yml's paths")

    def test_no_copy_in_the_workflows(self):
        for path in (LOCK, PUSH):
            with self.subTest(path=path.name):
                self.assertNotIn("is_input()", path.read_text(), "use scripts/build/rpm-lock-run.sh is-input")

    @unittest.skipUnless(shutil.which("bash"), "needs bash")
    def test_is_input_matches_paths_filter(self):
        """Runs rpm-lock-run.sh is-input on sample paths, to check the translation above."""
        paths = paths_filter(self.lock_text)
        matchers = [github_glob(p) for p in paths]
        samples = sample_paths(paths)
        want = [any(m.fullmatch(s) for m in matchers) for s in samples]
        self.assertIn(True, want)
        self.assertIn(False, want)
        got = []
        for s in samples:
            rc = subprocess.run(
                ["bash", str(RUN), "is-input", s], env={"GITHUB_REPOSITORY": "o/r", "PATH": "/usr/bin:/bin"}
            ).returncode
            self.assertIn(rc, (0, 1), f"is-input {s!r} failed")
            got.append(rc == 0)
        diff = [s for s, w, g in zip(samples, want, got, strict=True) if w != g]
        self.assertEqual(diff, [], "rpm-lock-run.sh is-input and the paths filter disagree on these paths")

    def test_detects_drift(self):
        """Each list, changed alone, fails the comparison."""
        paths = paths_filter(self.lock_text.replace('      - "scripts/guest/cis-scan.sh"\n', "", 1))
        self.assertNotEqual(sorted(paths), sorted(is_input_filter(is_input_source(self.run_text))))
        run = self.run_text.replace("| http/* |", "| http/* | kickstart/* |", 1)
        self.assertNotEqual(run, self.run_text)
        self.assertNotEqual(sorted(is_input_filter(is_input_source(run))), sorted(paths_filter(self.lock_text)))

    def test_rejects_unknown_shape(self):
        for arm in ("*.ks) return 0 ;;", "http/*/x) return 0 ;;", "foo) return 1 ;;"):
            source = f'is_input() {{\n  case "$1" in\n    {arm}\n    */*) return 1 ;;\n  esac\n  return 1\n}}\n'
            with self.subTest(arm=arm), self.assertRaises(ValueError):
                is_input_filter(source)


if __name__ == "__main__":
    unittest.main()
