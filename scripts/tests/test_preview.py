"""Tests for scripts/repro/preview.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_release_inputs import Repo  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "repro" / "preview.py"

A, B, C, D = ("a" * 64, "b" * 64, "c" * 64, "d" * 64)


class PreviewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        (tmp / "repo").mkdir()
        self.repo = Repo(tmp / "repo")
        self.main = self.repo.git("rev-parse", "HEAD")
        self.snapshots = tmp / "snapshots"
        self.ledger = tmp / "ledger.jsonl"
        self.ledger.write_text("")  # scripts/release/ledger.py fetch's empty ledger
        self.summary = tmp / "summary.md"
        self.build("alma9", A, B)
        self.build("alma10", C, D)

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, image: str, vhd: str, content: str) -> None:
        snap = self.snapshots / f"repro-{image}-a"
        (snap / "digest").mkdir(parents=True, exist_ok=True)
        (snap / "files.sha256").write_text(f"{'e' * 64}  ./SHA256SUMS\n{vhd}  ./{image}.vhd\n")
        (snap / "digest" / "DIGEST").write_text(content + "\n")

    def record(self, commit: str, image: str, vhd: str, content: str, at: str = "2026-12-01T00:00:00Z") -> None:
        entry = {
            "schema": 1,
            "kind": "build",
            "commit": commit,
            "image": image,
            "vhd_sha256": vhd,
            "content_digest": content,
            "almalinux": "9.7",
            "source": "release",
            "tag": "v0.20261201.0",
            "run_url": "https://github.com/owner/repo/actions/runs/1",
            "recorded_at": at,
            "runner": {"image_os": "ubuntu26"},
        }
        with self.ledger.open("a") as f:
            f.write(json.dumps(entry) + "\n")

    def record_main(self, commit: str | None = None) -> None:
        commit = commit or self.main
        self.record(commit, "alma9", A, B)
        self.record(commit, "alma10", C, D)

    def branch(self, files: dict[str, str]) -> str:
        self.repo.git("checkout", "-q", "-b", "pr", self.main)
        head = self.repo.commit(files)
        self.repo.git("checkout", "-q", "main")
        return head

    def run_preview(self, head: str, *extra: str, base: str = "main") -> tuple[int, dict]:
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--repo",
                str(self.repo.root),
                "--snapshots",
                str(self.snapshots),
                "--ledger",
                str(self.ledger),
                "--summary",
                str(self.summary),
                *extra,
                base,
                head,
            ],
            capture_output=True,
            text=True,
        )
        if result.returncode not in (0, 1):
            raise AssertionError(result.stderr)
        out = json.loads(result.stdout)
        return result.returncode, {i["image"]: i for i in out["images"]}

    def test_unchanged(self):
        self.record_main()
        head = self.branch({"README.md": "new\n"})
        code, r = self.run_preview(head)
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["outcome"], "unchanged")
        self.assertEqual(r["alma10"]["outcome"], "unchanged")
        self.assertIn("nothing to release", self.summary.read_text())

    def test_package_change_releases(self):
        self.record_main()
        text = (self.repo.root / "rpms/alma9.lock").read_text().replace("bbbb", "ffff")
        head = self.branch({"rpms/alma9.lock": text})
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(head)
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["outcome"], "release")
        self.assertIn("Packages", r["alma9"]["message"])
        self.assertEqual(r["alma10"]["outcome"], "unchanged")

    def test_tooling_change_fails_without_label(self):
        self.record_main()
        head = self.branch({"build.sh": "#!/bin/bash\necho\n"})
        self.build("alma10", "1" * 64, D)  # layout only
        code, r = self.run_preview(head)
        self.assertEqual(code, 1)
        self.assertEqual(r["alma10"]["outcome"], "held")
        self.assertTrue(r["alma10"]["fail"])
        self.assertIn("disk layout only", r["alma10"]["message"])
        self.assertEqual(r["alma9"]["outcome"], "unchanged")

    def test_tooling_change_with_label_releases(self):
        self.record_main()
        head = self.branch({"build.sh": "#!/bin/bash\necho\n"})
        self.build("alma10", "1" * 64, "2" * 64)
        code, r = self.run_preview(head, "--labelled")
        self.assertEqual(code, 0)
        self.assertEqual(r["alma10"]["outcome"], "release")

    def test_no_enforce(self):
        self.record_main()
        head = self.branch({"build.sh": "#!/bin/bash\necho\n"})
        self.build("alma10", "1" * 64, "2" * 64)
        code, r = self.run_preview(head, "--no-enforce")
        self.assertEqual(code, 0)
        self.assertEqual(r["alma10"]["outcome"], "held")
        self.assertFalse(r["alma10"]["fail"])
        self.assertTrue(r["alma10"]["warn"])
        self.assertNotIn("label", r["alma10"]["message"])
        self.assertNotIn("❌", self.summary.read_text())

    def test_pr_behind_main_is_judged_on_the_test_merge(self):
        # The PR branches from M0 and only touches build.sh; main has since
        # bumped alma9's lockfile (M1), and both are in the ledger. The build
        # is of the test merge, which has M1's alma9.
        self.record_main()
        head = self.branch({"build.sh": "#!/bin/bash\n# comment\n"})
        text = (self.repo.root / "rpms/alma9.lock").read_text().replace("bbbb", "ffff")
        m1 = self.repo.commit({"rpms/alma9.lock": text})
        self.record(m1, "alma9", "1" * 64, "2" * 64, at="2026-12-02T00:00:00Z")
        self.record(m1, "alma10", C, D, at="2026-12-02T00:00:00Z")
        self.repo.git("checkout", "-q", "--detach", m1)
        self.repo.git("merge", "-q", "--no-ff", "-m", "merge", head)
        merge = self.repo.git("rev-parse", "HEAD")
        self.repo.git("checkout", "-q", "main")
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(merge, base=f"{merge}^1")
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["outcome"], "unchanged")
        self.assertEqual(r["alma9"]["baseline"]["commit"], m1)
        self.assertEqual(r["alma10"]["outcome"], "unchanged")

    def test_errors_exit_2(self):
        head = self.branch({"README.md": "new\n"})
        self.ledger.write_text("not json\n")
        result = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--repo",
                str(self.repo.root),
                "--snapshots",
                str(self.snapshots),
                "--ledger",
                str(self.ledger),
                "main",
                head,
            ],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 2, result.stderr)

    def full_lock_refresh(self) -> dict[str, str]:
        """A PR like a package trim: new packages and revisions, tooling, docs."""
        lock = (self.repo.root / "rpms/alma9.lock").read_text()
        lock = lock.replace("bbbb", "ffff").replace(" 100\n", " 101\n")
        return {"rpms/alma9.lock": lock, "build.sh": "#!/bin/bash\necho\n", "README.md": "new\n"}

    def test_package_and_tooling_change_holds_with_a_clear_message(self):
        self.record_main()
        head = self.branch(self.full_lock_refresh())
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(head)
        self.assertEqual(code, 1)
        alma9 = r["alma9"]
        self.assertEqual(alma9["outcome"], "held")
        message = alma9["message"]
        # The package change is named as one that can change the image, and
        # only the tooling as one that shouldn't.
        self.assertIn("This PR changes Packages, which can change the image", message)
        self.assertIn("and also Build tooling, which should leave it as it is", message)
        self.assertIn("can't tell whether the Build tooling change changed alma9 too", message)
        # Drift classes explain nothing, so the verdict leaves them out.
        self.assertNotIn("Not an input", message)
        self.assertNotIn("Repository revision", message)
        self.assertNotIn("Packages, Build tooling", message)
        # The table still lists every class the PR changes.
        self.assertIn("Packages, Build tooling, Repository revision, Not an input", self.summary.read_text())

    def test_package_and_tooling_change_with_label_releases(self):
        self.record_main()
        head = self.branch(self.full_lock_refresh())
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(head, "--labelled")
        self.assertEqual(code, 0)
        message = r["alma9"]["message"]
        self.assertEqual(r["alma9"]["outcome"], "release")
        self.assertIn("through Packages; will release when merged (Build tooling changed too", message)
        self.assertNotIn("Not an input", message)

    def test_package_change_message_leaves_out_drift_classes(self):
        self.record_main()
        lock = (self.repo.root / "rpms/alma9.lock").read_text().replace("bbbb", "ffff").replace(" 100\n", " 101\n")
        head = self.branch({"rpms/alma9.lock": lock, "README.md": "new\n"})
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(head)
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["outcome"], "release")
        self.assertIn("through Packages; will release", r["alma9"]["message"])
        self.assertNotIn("Not an input", r["alma9"]["message"])

    def test_tooling_only_change_message(self):
        self.record_main()
        head = self.branch({"build.sh": "#!/bin/bash\necho\n", "README.md": "new\n"})
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(head, "--no-enforce")
        self.assertEqual(code, 0)
        self.assertIn("this PR changes Build tooling, which should leave the image as it is", r["alma9"]["message"])

    def test_tooling_change_unchanged_image_passes(self):
        self.record_main()
        head = self.branch({"build.sh": "#!/bin/bash\necho\n"})
        code, r = self.run_preview(head)
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["outcome"], "unchanged")

    def test_drift_warns(self):
        self.record_main()
        head = self.branch({"README.md": "new\n"})
        self.build("alma9", "1" * 64, B)
        code, r = self.run_preview(head)
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["outcome"], "drift")
        self.assertTrue(r["alma9"]["warn"])

    def test_revision_only_lock_bump_is_drift(self):
        self.record_main()
        text = (self.repo.root / "rpms/alma9.lock").read_text().replace(" 100\n", " 101\n")
        head = self.branch({"rpms/alma9.lock": text})
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(head)
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["outcome"], "drift")
        self.assertIn("repository revisions", r["alma9"]["message"])

    def test_no_ledger(self):
        head = self.branch({"build.sh": "#!/bin/bash\necho\n"})
        code, r = self.run_preview(head)
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["outcome"], "unknown")
        self.assertTrue(r["alma9"]["warn"])

    def test_older_baseline_with_input_changes_is_unattributed(self):
        self.record_main()
        text = (self.repo.root / "rpms/alma9.lock").read_text().replace("bbbb", "ffff")
        self.main = self.repo.commit({"rpms/alma9.lock": text})
        head = self.branch({"build.sh": "#!/bin/bash\necho\n"})
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(head)
        # A Build tooling change is held even when main's build is behind:
        # otherwise a stale ledger would let it through without the label.
        self.assertEqual(code, 1)
        self.assertEqual(r["alma9"]["outcome"], "unattributed")
        self.assertEqual(r["alma9"]["baseline"]["behind"], 1)
        self.assertTrue(r["alma9"]["fail"])
        self.assertIn("This PR changes Build tooling, so it's held", r["alma9"]["message"])
        self.assertIn("label the PR image-change-expected", r["alma9"]["message"])
        code, r = self.run_preview(head, "--labelled")
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["outcome"], "unattributed")
        self.assertFalse(r["alma9"]["fail"])
        # alma10's inputs didn't change in between, so its change is this PR's.
        self.build("alma10", "1" * 64, "2" * 64)
        code, r = self.run_preview(head)
        self.assertEqual(code, 1)
        self.assertEqual(r["alma10"]["outcome"], "held")

    def test_older_baseline_with_input_changes_and_no_tooling_passes(self):
        self.record_main()
        text = (self.repo.root / "rpms/alma9.lock").read_text().replace("bbbb", "ffff")
        self.main = self.repo.commit({"rpms/alma9.lock": text})
        head = self.branch({"http/alma9.ks.pkrtpl": "changed\n"})
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(head)
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["outcome"], "unattributed")
        self.assertFalse(r["alma9"]["fail"])

    def test_older_baseline_unattributed_tooling_no_enforce_warns(self):
        self.record_main()
        text = (self.repo.root / "rpms/alma9.lock").read_text().replace("bbbb", "ffff")
        self.main = self.repo.commit({"rpms/alma9.lock": text})
        head = self.branch({"build.sh": "#!/bin/bash\necho\n"})
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(head, "--no-enforce")
        self.assertEqual(code, 0)
        self.assertTrue(r["alma9"]["warn"])
        self.assertNotIn("label", r["alma9"]["message"])

    def test_older_baseline_with_only_docs_in_between_is_attributed(self):
        self.record_main()
        self.main = self.repo.commit({"README.md": "docs\n"})
        head = self.branch({"build.sh": "#!/bin/bash\necho\n"})
        self.build("alma9", "1" * 64, "2" * 64)
        code, r = self.run_preview(head)
        self.assertEqual(code, 1)
        self.assertEqual(r["alma9"]["outcome"], "held")

    def test_closest_baseline_wins(self):
        self.record("0" * 40, "alma9", "9" * 64, "9" * 64)  # not in this repository
        self.record(self.main, "alma9", "8" * 64, "8" * 64, at="2026-11-01T00:00:00Z")
        newer = self.repo.commit({"README.md": "docs\n"})
        self.record(newer, "alma9", A, B, at="2026-11-02T00:00:00Z")
        self.record(newer, "alma10", C, D)
        self.main = newer
        head = self.branch({"README.md": "more\n"})
        code, r = self.run_preview(head)
        self.assertEqual(code, 0)
        self.assertEqual(r["alma9"]["baseline"]["commit"], newer)
        self.assertEqual(r["alma9"]["outcome"], "unchanged")

    def test_newest_record_of_a_commit_wins(self):
        self.record(self.main, "alma9", "8" * 64, "8" * 64, at="2026-11-01T00:00:00Z")
        self.record_main()
        head = self.branch({"README.md": "more\n"})
        _, r = self.run_preview(head)
        self.assertEqual(r["alma9"]["outcome"], "unchanged")


if __name__ == "__main__":
    unittest.main()
