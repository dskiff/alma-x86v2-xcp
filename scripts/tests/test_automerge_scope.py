"""Tests for the Automerge scope check (.github/workflows/automerge-scope.yml).

The check is inline in the workflow on purpose (the RPM lock App can't
change a workflow file), so this cuts its step out of the YAML and runs it
against a fake `gh` (fakegh.py), as GitHub's `shell: bash` would.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from fakegh import Fake, run_step

ROOT = Path(__file__).resolve().parents[2]
SCOPE = ROOT / ".github" / "workflows" / "automerge-scope.yml"
STEP = "Only lockfiles, if it can merge itself"
REPO = "o/r"
HEAD = "c" * 40


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq"), "needs bash and jq")
class AutomergeScopeTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.gh = Fake(self.dir / "gh", REPO)

    def pr(self, files: list[dict], automerge: bool = True, count: object = None, head: str = HEAD) -> None:
        """PR 7 with these files (dicts as the API lists them), 100 a page."""
        pr = {"auto_merge": {"merge_method": "squash"} if automerge else None, "head": {"sha": head}}
        if count != "missing":
            pr["changed_files"] = len(files) if count is None else count
        self.gh.fixture(f"repos/{REPO}/pulls/7", pr)
        for page in range(0, max(len(files), 1), 100):
            self.gh.fixture(f"repos/{REPO}/pulls/7/files?per_page=100&page={page // 100 + 1}", files[page : page + 100])

    def run_check(self, ref: str = "renovate/rpm-repositories"):
        env = {"PR": "7", "HEAD_REF": ref, "HEAD_SHA": HEAD}
        return run_step(self.gh, SCOPE, STEP, env)

    def assertPasses(self, ref: str = "renovate/rpm-repositories"):
        r = self.run_check(ref)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r

    def assertFails(self, ref: str = "renovate/rpm-repositories", message: str = ""):
        r = self.run_check(ref)
        self.assertNotEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertIn(message, r.stdout + r.stderr)
        return r

    @staticmethod
    def files(*names: str, patch: str = "@@ -1 +1 @@") -> list[dict]:
        return [{"filename": n, "patch": patch} for n in names]

    def test_not_renovate(self):
        r = self.assertPasses("feature/x")
        self.assertIn("Not a Renovate branch", r.stdout)
        self.assertEqual(self.gh.log(), [])

    def test_lockfiles_only(self):
        self.pr(self.files("rpms/alma9.lock", "rpms/alma10.lock"))
        self.assertIn("Only lockfiles.", self.assertPasses().stdout)

    def test_a_script_beside_a_lockfile(self):
        self.pr(self.files("rpms/alma9.lock", "scripts/release/app-token.sh"))
        self.assertFails(message="scripts/release/app-token.sh")

    def test_a_rename_out_of_scripts(self):
        self.pr([{"filename": "rpms/alma9.lock", "previous_filename": "scripts/release/draft.sh"}])
        self.assertFails(message="scripts/release/draft.sh")

    def test_other_lockfile_names(self):
        for name in ("rpms/x.lock", "rpms/alma9.lock\nrpms/alma10.lock", "rpms/alma9.lock\n", "rpms/alma9.repos"):
            with self.subTest(name=name):
                self.pr(self.files("rpms/alma9.lock", name))
                self.assertFails()

    def test_a_page_too_long_for_one_argument(self):
        self.pr(self.files("rpms/alma9.lock", "rpms/alma10.lock", patch="+" * 1_500_000))
        self.assertPasses()

    def test_files_over_several_pages(self):
        names = [f"rpms/alma{n}.lock" for n in range(250)]
        self.pr(self.files(*names))
        self.assertPasses()
        self.pr(self.files(*names[:-1], "README.md"))
        self.assertFails(message="README.md")

    def test_a_tool_bump(self):
        self.pr(self.files("devbox.json", "devbox.lock"), automerge=False)
        self.assertIn("a person reviews it", self.assertPasses("renovate/packer-1.x").stdout)
        self.pr(self.files("devbox.json", "devbox.lock"), automerge=True)
        self.assertFails("renovate/packer-1.x", "devbox.json")

    def test_a_lockfile_on_another_renovate_branch(self):
        self.pr(self.files("devbox.json", "rpms/alma9.lock"), automerge=False)
        self.assertFails("renovate/packer-1.x", "devbox.json")

    def test_the_rpm_branch_without_auto_merge(self):
        self.pr(self.files("rpms/alma9.lock", "README.md"), automerge=False)
        self.assertFails(message="README.md")

    def test_a_short_listing(self):
        self.pr(self.files("rpms/alma9.lock"), count=2)
        self.assertFails(message="GitHub listed 1 of 2 files")

    def test_a_missing_count(self):
        self.pr(self.files("scripts/release/draft.sh"), count="missing")
        self.assertFails(message="didn't say how many files")
        self.pr(self.files("scripts/release/draft.sh"), count="2")
        self.assertFails(message="didn't say how many files")

    def test_too_many_files(self):
        self.pr(self.files("rpms/alma9.lock"), count=3000)
        self.assertFails(message="too many to check")

    def test_a_failed_page(self):
        self.pr(self.files(*[f"rpms/alma{n}.lock" for n in range(150)]))
        self.gh.remove(f"repos/{REPO}/pulls/7/files?per_page=100&page=2")
        self.assertFails()

    def test_a_head_that_moved_on(self):
        self.pr(self.files("rpms/alma9.lock"), head="d" * 40)
        self.assertFails(message="moved on")


if __name__ == "__main__":
    unittest.main()
