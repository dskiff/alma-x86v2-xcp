"""Tests for scripts/release-check.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_release_inputs import Repo  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release-check.py"

spec = importlib.util.spec_from_file_location("release_check", SCRIPT)
rc = importlib.util.module_from_spec(spec)
sys.modules["release_check"] = rc
spec.loader.exec_module(rc)

TAG = "v0.20261203.0"
A, B, C, D, E, F = ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64, "f" * 64)
RUNNER = {"image_os": "ubuntu26", "image_version": "20261130.1", "mkfs_xfs": "mkfs.xfs version 6.18.0"}
TITLES = {"packages": "Packages", "tooling": "Build tooling", "definition": "Image definition"}


def build(vhd: str, content: str, runner: dict | None = None) -> dict:
    return {"vhd_sha256": vhd, "content_digest": content, "runner": dict(runner or RUNNER), "almalinux": "9.9"}


def cf(verdict: str, release: dict | None = None, rebuild: dict | None = None) -> dict:
    return {"verdict": verdict, "release": release or build(A, B), "rebuild": rebuild or build(A, B)}


def judge(**kw) -> dict:
    args = {
        "tag": TAG,
        "base": build(A, B),
        "build": build(A, B),
        "same_commit": False,
        "counterfactual": None,
        "classification": {"rule": "drift", "classes": {}, "revision_only_lock_bump": False},
        "tooling_commits": [],
        "failures": [],
        "titles": TITLES,
    }
    args.update(kw)
    return rc.judge("alma9", **args)


PACKAGES = {"rule": "release", "classes": {"packages": ["rpms/alma9.lock"]}, "revision_only_lock_bump": False}
TOOLING = {"rule": "hold", "classes": {"tooling": ["build.sh"]}, "revision_only_lock_bump": False}


class JudgeTest(unittest.TestCase):
    def test_same(self):
        r = judge()
        self.assertEqual(r["verdict"], "same")
        self.assertIsNone(r["alert"])

    def test_same_vhd_new_digest_is_same(self):
        self.assertEqual(judge(build=build(A, C))["verdict"], "same")

    def test_build_failed(self):
        failures = [{"image": "alma9", "kind": "build", "step": "Build", "cause": "A locked RPM is gone"}]
        r = judge(build=None, failures=failures)
        self.assertEqual((r["verdict"], r["alert"]), ("broken", "build-broken"))
        self.assertIn("A locked RPM is gone", r["message"])

    def test_same_commit_differs_is_drift(self):
        r = judge(build=build(C, B), same_commit=True)
        self.assertEqual((r["verdict"], r["alert"]), ("drift", "drift"))
        self.assertIn("nothing recorded changed", r["drift_kind"])

    def test_counterfactual_differs_is_drift(self):
        newer = dict(RUNNER, mkfs_xfs="mkfs.xfs version 6.19.0")
        r = judge(
            build=build(C, D),
            classification=PACKAGES,
            counterfactual=cf("differ", rebuild=build(E, B, newer)),
        )
        self.assertEqual(r["verdict"], "drift")
        self.assertEqual(r["drift_kind"], "runner tools changed, layout only")
        self.assertTrue(any("mkfs_xfs" in d for d in r["details"]))

    def test_counterfactual_failed_holds(self):
        failures = [{"image": "alma9", "kind": "counterfactual", "step": "Build", "cause": None}]
        r = judge(build=build(C, D), classification=PACKAGES, counterfactual=cf("failed"), failures=failures)
        self.assertEqual((r["verdict"], r["alert"]), ("held", "release-held"))
        self.assertIn("step 'Build' failed", r["message"])

    def test_explained_packages_release(self):
        r = judge(build=build(C, D), classification=PACKAGES, counterfactual=cf("match"))
        self.assertEqual((r["verdict"], r["alert"]), ("release", None))
        self.assertIn("Packages", r["message"])

    def test_no_inputs_changed_is_drift(self):
        r = judge(build=build(C, D), counterfactual=cf("match"))
        self.assertEqual(r["verdict"], "drift")
        self.assertIn("nothing that can change alma9 changed", r["message"])

    def test_revision_only_lock_bump_is_drift(self):
        cls = {"rule": "drift", "classes": {"repo-revision": ["rpms/alma9.lock"]}, "revision_only_lock_bump": True}
        r = judge(build=build(C, D), counterfactual=cf("match"), classification=cls)
        self.assertEqual(r["verdict"], "drift")
        self.assertIn("repository revisions", r["message"])

    def test_unlabelled_tooling_holds(self):
        commits = [{"sha": "1" * 40, "subject": "x", "prs": [{"number": 7, "labels": []}], "labelled": False}]
        r = judge(build=build(C, D), counterfactual=cf("match"), classification=TOOLING, tooling_commits=commits)
        self.assertEqual((r["verdict"], r["alert"]), ("held", "release-held"))
        self.assertIn("#7", r["details"][0])

    def test_labelled_tooling_releases(self):
        commits = [{"sha": "1" * 40, "subject": "x", "prs": [{"number": 7, "labels": [rc.LABEL]}], "labelled": True}]
        r = judge(build=build(C, D), counterfactual=cf("match"), classification=TOOLING, tooling_commits=commits)
        self.assertEqual(r["verdict"], "release")

    def test_labelled_tooling_layout_only_releases(self):
        commits = [{"sha": "1" * 40, "subject": "x", "prs": [], "labelled": True}]
        r = judge(build=build(C, B), counterfactual=cf("match"), classification=TOOLING, tooling_commits=commits)
        self.assertEqual(r["verdict"], "release")

    def test_layout_only_otherwise_holds(self):
        r = judge(build=build(C, B), counterfactual=cf("match"), classification=PACKAGES)
        self.assertEqual((r["verdict"], r["alert"]), ("held", "release-held"))
        self.assertIn("layout only", r["message"])

    def test_setup_build_change_noted_on_drift(self):
        cls = {"rule": "hold", "classes": {"tooling": [".github/actions/setup-build/action.yml"]}}
        r = judge(build=build(C, D), counterfactual=cf("differ", rebuild=build(E, F)), classification=cls)
        self.assertEqual(r["verdict"], "drift")
        self.assertTrue(any("setup-build" in d for d in r["details"]))


def verdicts(*vs: str) -> list[dict]:
    alerts = {"broken": "build-broken", "drift": "drift", "held": "release-held"}
    return [{"image": f"alma{9 + n}", "verdict": v, "alert": alerts.get(v)} for n, v in enumerate(vs)]


class DecideTest(unittest.TestCase):
    def outcome(self, *vs: str, drift_open: int | None = None, approve: str | None = None) -> dict:
        return rc.decide(verdicts(*vs), drift_open=drift_open, approve=approve)

    def test_same(self):
        r = self.outcome("same", "same")
        self.assertEqual((r["outcome"], r["release"], r["alerts"]), ("same", False, []))

    def test_release_carries_both(self):
        r = self.outcome("release", "same")
        self.assertEqual((r["outcome"], r["release"]), ("release", True))

    def test_drift_beats_release(self):
        r = self.outcome("release", "drift")
        self.assertEqual((r["outcome"], r["release"], r["alerts"]), ("drift", False, ["drift"]))

    def test_broken_beats_everything(self):
        r = self.outcome("broken", "drift", approve="ok")
        self.assertEqual((r["outcome"], r["release"]), ("broken", False))
        self.assertEqual(r["alerts"], ["build-broken", "drift"])

    def test_held(self):
        r = self.outcome("held", "release")
        self.assertEqual((r["outcome"], r["release"], r["alerts"]), ("held", False, ["release-held"]))

    def test_waits_while_drift_is_open(self):
        r = self.outcome("release", "same", drift_open=12)
        self.assertEqual((r["outcome"], r["release"]), ("waiting", False))
        self.assertIn("#12", r["message"])

    def test_approve_accepts_drift(self):
        r = self.outcome("drift", "held", approve="new xfsprogs")
        self.assertEqual((r["outcome"], r["release"], r["alerts"]), ("approved", True, []))

    def test_approve_with_nothing_changed(self):
        self.assertEqual(self.outcome("same", "same", approve="x")["outcome"], "same")


class HelpersTest(unittest.TestCase):
    def test_match_cause(self):
        log = "rpm-lock: GET https://dl.fedoraproject.org/x/foo-1.rpm: HTTP Error 404: Not Found"
        self.assertIn("RPM", rc.match_cause(log))
        self.assertIn("ISO", rc.match_cause("Error downloading: bad response code: 404"))
        self.assertIsNone(rc.match_cause("all good"))

    def test_runner_diff(self):
        self.assertIsNone(rc.runner_diff(None, RUNNER))
        self.assertEqual(rc.runner_diff(RUNNER, dict(RUNNER)), [])
        self.assertEqual(rc.runner_diff(RUNNER, dict(RUNNER, kernel="7")), [("kernel", "missing", "7")])

    def test_first_changed(self):
        commits = [{"sha": "1" * 40}, {"sha": "2" * 40}, {"sha": "3" * 40}]
        ledger = [
            {"kind": "build", "image": "alma9", "commit": "1" * 40, "vhd_sha256": A, "recorded_at": "1"},
            {"kind": "build", "image": "alma9", "commit": "2" * 40, "vhd_sha256": C, "recorded_at": "2"},
            {"kind": "build", "image": "alma10", "commit": "1" * 40, "vhd_sha256": C, "recorded_at": "2"},
        ]
        self.assertEqual(rc.first_changed("alma9", A, commits, ledger)["sha"], "2" * 40)
        self.assertIsNone(rc.first_changed("alma9", A, commits, ledger[:1]))

    def test_alert_fingerprint_is_stable(self):
        result = {
            "head": "1" * 40,
            "base": {"tag": TAG, "commit": "0" * 40},
            "run_url": "https://example.org/runs/1",
            "shadow": True,
            "images": [
                {
                    "image": "alma9",
                    "verdict": "drift",
                    "alert": "drift",
                    "head": {},
                    "drift_kind": "x",
                    "message": "m",
                    "details": [],
                }
            ],
        }
        body, fp = rc.alert_body(result, "drift")
        again, fp2 = rc.alert_body(dict(result, run_url="https://example.org/runs/2"), "drift")
        self.assertEqual(fp, fp2)
        self.assertIn("Shadow mode", body)
        self.assertEqual(rc.FINGERPRINT.findall(rc.set_fingerprint(body, "cleared")), ["cleared"])


class CliTest(unittest.TestCase):
    """differs, commits and decide, end to end, on a scratch repository."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        (tmp / "repo").mkdir()
        self.repo = Repo(tmp / "repo")
        self.base_commit = self.repo.git("rev-parse", "HEAD")
        self.base = tmp / "base"
        self.base.mkdir()
        for image, vhd, content in (("alma9", A, B), ("alma10", C, D)):
            stem = f"{image}-9.9-{TAG}"
            (self.base / f"{stem}.SHA256SUMS").write_text(f"{vhd}  {stem}.vhd\n{E}  {stem}.vhd.zst\n")
            (self.base / f"{stem}.content-digest").write_text(content + "\n")
        self.snapshots = tmp / "snapshots"
        self.counterfactual = tmp / "counterfactual"

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self, root: Path, vhd: str, content: str) -> None:
        (root / "digest").mkdir(parents=True, exist_ok=True)
        (root / "files.sha256").write_text(f"{F}  ./SHA256SUMS\n{vhd}  ./x.vhd\n")
        (root / "digest" / "DIGEST").write_text(content + "\n")
        (root / "runner.txt").write_text("image_os: ubuntu26\n")

    def run_script(self, *args: str) -> dict:
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo.root), *args], capture_output=True, text=True
        )
        if p.returncode != 0:
            raise AssertionError(p.stderr)
        return json.loads(p.stdout)

    def test_package_change_releases_alma9_only(self):
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        differs = self.run_script(
            "differs", "--base-dir", str(self.base), "--base-tag", TAG, "--snapshots", str(self.snapshots)
        )
        self.assertEqual(differs, {"images": ["alma9"]})
        self.snapshot(self.counterfactual / "rebuild-alma9" / "release", A, B)
        self.snapshot(self.counterfactual / "rebuild-alma9" / "rebuild", A, B)
        (self.counterfactual / "rebuild-alma9" / "verdict").write_text("match\n")

        commits = self.run_script("commits", "--no-github", self.base_commit, head)
        self.assertEqual([c["sha"] for c in commits], [head])
        cls = Path(self.tmp.name) / "classification.json"
        cls.write_text(json.dumps(self.repo.classify(self.base_commit, head)))
        cfile = Path(self.tmp.name) / "commits.json"
        cfile.write_text(json.dumps(commits))

        out = self.run_script(
            "decide",
            "--shadow",
            *("--base-dir", str(self.base), "--base-tag", TAG, "--base-commit", self.base_commit),
            *("--head", head, "--classification", str(cls), "--commits", str(cfile)),
            *("--snapshots", str(self.snapshots), "--counterfactual", str(self.counterfactual)),
        )
        self.assertEqual((out["outcome"], out["release"]), ("release", True))
        self.assertEqual([i["verdict"] for i in out["images"]], ["release", "same"])

    def test_readme_change_that_changes_an_image_is_drift(self):
        head = self.repo.commit({"README.md": "new\n"})
        self.snapshot(self.snapshots / "check-alma9", F, B)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        self.snapshot(self.counterfactual / "rebuild-alma9" / "release", A, B)
        self.snapshot(self.counterfactual / "rebuild-alma9" / "rebuild", A, B)
        (self.counterfactual / "rebuild-alma9" / "verdict").write_text("match\n")
        cls = Path(self.tmp.name) / "classification.json"
        cls.write_text(json.dumps(self.repo.classify(self.base_commit, head)))
        out = self.run_script(
            "decide",
            *("--base-dir", str(self.base), "--base-tag", TAG, "--base-commit", self.base_commit),
            *("--head", head, "--classification", str(cls)),
            *("--snapshots", str(self.snapshots), "--counterfactual", str(self.counterfactual)),
        )
        self.assertEqual((out["outcome"], out["alerts"]), ("drift", ["drift"]))

    def test_missing_rebuild_and_build(self):
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        cls = Path(self.tmp.name) / "classification.json"
        cls.write_text(json.dumps(self.repo.classify(self.base_commit, head)))
        out = self.run_script(
            "decide",
            *("--base-dir", str(self.base), "--base-tag", TAG, "--base-commit", self.base_commit),
            *("--head", head, "--classification", str(cls)),
            *("--snapshots", str(self.snapshots), "--counterfactual", str(self.counterfactual)),
        )
        self.assertEqual([i["verdict"] for i in out["images"]], ["held", "broken"])
        self.assertEqual(out["outcome"], "broken")


if __name__ == "__main__":
    unittest.main()
