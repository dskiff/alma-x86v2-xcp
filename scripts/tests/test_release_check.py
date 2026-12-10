"""Tests for scripts/release/check.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import re
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_release_inputs import Repo  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release" / "check.py"

sys.path.insert(0, str(ROOT / "scripts" / "release"))  # the scripts import release_common
spec = importlib.util.spec_from_file_location("release_check", SCRIPT)
rc = importlib.util.module_from_spec(spec)
sys.modules["release_check"] = rc
spec.loader.exec_module(rc)

TAG = "v0.20261203.0"
A, B, C, D, E, F = ("a" * 64, "b" * 64, "c" * 64, "d" * 64, "e" * 64, "f" * 64)
RUNNER = {
    "image_os": "ubuntu26",
    "image_version": "20261130.1",
    "kernel": "7.0.0-1020-azure",
    "cpu": "AMD EPYC 9V74",
    "mkfs_xfs": "mkfs.xfs version 6.18.0",
}
TITLES = {
    "packages": "Packages",
    "tooling": "Build tooling",
    "definition": "Image definition",
    "not-input": "Not an input",
    "repo-revision": "Repository revision",
}
SHA1, SHA2 = "1" * 40, "2" * 40


def build(vhd: str, content: str, **runner: str) -> dict:
    return {"vhd_sha256": vhd, "content_digest": content, "runner": dict(RUNNER, **runner), "almalinux": "9.9"}


def rebuilt(verdict: str, rebuild: dict | None = None) -> dict:
    """read_release_rebuild's result."""
    if verdict == "failed":
        return {"verdict": "failed", "rebuild": None}
    return {"verdict": verdict, "rebuild": rebuild or build(A if verdict == "match" else E, B)}


RULES = {
    "packages": "release",
    "definition": "release",
    "tooling": "hold",
    "not-input": "drift",
    "repo-revision": "drift",
}
HEAD, SHA3 = "9" * 40, "3" * 40
PACKAGES = {"packages": ["rpms/alma9.lock"]}
TOOLING = {"tooling": ["devbox.lock"]}
README = {"not-input": ["README.md"]}


def commit(sha: str, classes: dict | None = None, labels: list[str] | None = None, number: int = 7) -> dict:
    """A commit on main, with its classes for alma9."""
    classes = classes or {}
    return {
        "sha": sha,
        "subject": "x",
        "tooling_images": ["alma9"] if "tooling" in classes else [],
        "classes": {"alma9": classes} if classes else {},
        "prs": [{"number": number, "labels": labels or []}],
    }


def entry(sha: str, vhd: str, content: str = B, at: str = "2026-12-03T10:00:00Z", **runner: str) -> dict:
    """A ledger entry: alma9 built from sha."""
    return {
        "kind": "build",
        "image": "alma9",
        "commit": sha,
        "vhd_sha256": vhd,
        "content_digest": content,
        "recorded_at": at,
        "runner": dict(RUNNER, **runner),
    }


def nix(qemu: str = "11.0", **extra: str) -> dict:
    """Runner details with QEMU, xfsprogs, LVM, Python and tar from devbox.lock."""
    return {
        "qemu": f"QEMU emulator version {qemu}",
        "qemu_path": f"/nix/store/{qemu}-qemu/bin/qemu-system-x86_64",
        "qemu_img_path": f"/nix/store/{qemu}-qemu/bin/qemu-img",
        "mkfs_xfs_path": "/nix/store/x-xfsprogs/bin/mkfs.xfs",
        "lvm_path": "/nix/store/l-lvm2/bin/lvm",
        "python3_path": "/nix/store/p-python3/bin/python3",
        "tar_path": "/nix/store/t-gnutar/bin/tar",
        **extra,
    }


def judge(**kw) -> dict:
    args = {
        "tag": TAG,
        "base": build(A, B),
        "build": build(A, B),
        "same_commit": False,
        "commits": [commit(HEAD)],
        "ledger": [],
        "release_rebuild": None,
        "failures": [],
        "rules": RULES,
        "titles": TITLES,
    }
    args.update(kw)
    return rc.judge("alma9", **args)


class JudgeTest(unittest.TestCase):
    def assertVerdict(self, r: dict, verdict: str, alert: str | None) -> None:
        self.assertEqual((r["verdict"], r["alert"]), (verdict, alert), r["message"])

    def test_same(self):
        r = judge(release_rebuild=rebuilt("match"))
        self.assertVerdict(r, "same", None)
        self.assertEqual(set(r["checked"]), set(rc.ALERTS))

    def test_push_run_doesnt_check_drift(self):
        # No rebuild of the release: it can't say a drift issue cleared.
        r = judge()
        self.assertVerdict(r, "same", None)
        self.assertEqual(set(r["checked"]), set(rc.ALERTS) - {"drift"})
        # It still raises the drift it finds.
        r = judge(build=build(C, B), same_commit=True, commits=[])
        self.assertIn("drift", r["checked"])

    def test_same_vhd_new_digest_is_same(self):
        self.assertVerdict(judge(build=build(A, C)), "same", None)

    def test_new_image_releases(self):
        # In release/inputs.toml, but not in the release: nothing to compare with.
        r = judge(base=None, build=build(C, D))
        self.assertVerdict(r, "release", None)
        self.assertTrue(r["new"])
        self.assertIsNone(r["base"])
        self.assertEqual(r["message"], f"alma9 is new: {TAG} doesn't have it")
        self.assertEqual(r["build"], {"vhd_sha256": C, "content_digest": D})

    def test_new_image_checks_drift_daily(self):
        # The daily run has no rebuild of a new image, but still checks it.
        self.assertIn("drift", judge(base=None, daily=True)["checked"])
        self.assertNotIn("drift", judge(base=None)["checked"])

    def test_new_image_built_again_differently_is_drift(self):
        r = judge(base=None, build=build(C, D), ledger=[entry(HEAD, A, B)])
        self.assertVerdict(r, "drift", "drift")
        self.assertVerdict(judge(base=None, build=build(A, B), ledger=[entry(HEAD, A, B)]), "release", None)

    def test_new_image_build_failed_is_broken(self):
        self.assertVerdict(judge(base=None, build=None), "broken", "build-broken")

    def test_build_failed_checks_nothing(self):
        failures = [{"image": "alma9", "kind": "build", "step": "Build", "cause": "A locked RPM is gone"}]
        r = judge(build=None, failures=failures)
        self.assertVerdict(r, "broken", "build-broken")
        self.assertIn("A locked RPM is gone", r["message"])
        self.assertEqual(r["checked"], [])

    def test_same_commit_differs_is_drift(self):
        r = judge(build=build(C, B), same_commit=True, commits=[])
        self.assertVerdict(r, "drift", "drift")
        self.assertTrue(r["drift_kind"].startswith("no runner tool changed"))

    def test_same_commit_same_bytes_is_same(self):
        # Issue #82: a daily run with main still at the release's commit,
        # which built to the release's bytes, was reported as drift.
        r = judge(same_commit=True, commits=[], release_rebuild=rebuilt("match"))
        self.assertVerdict(r, "same", None)
        self.assertEqual(set(r["checked"]), set(rc.ALERTS))
        self.assertIsNone(r["drift_kind"])
        # Even when today's build ran on another host.
        r = judge(build=build(A, B, cpu="Intel Xeon", kernel="7.0.0-1018-aws"), same_commit=True, commits=[])
        self.assertVerdict(r, "same", None)

    def test_host_details_are_context_not_tools(self):
        r = judge(build=build(C, B, cpu="Intel Xeon", kernel="7.0.0-1018-aws"), same_commit=True, commits=[])
        self.assertTrue(r["drift_kind"].startswith("no runner tool changed"), r["drift_kind"])
        self.assertTrue(any("cpu" in c for c in r["context"]))
        self.assertFalse(any("cpu" in d for d in r["details"]))

    # The daily drift check.

    def test_release_no_longer_rebuilds_is_drift(self):
        r = judge(release_rebuild=rebuilt("differ", build(E, B, mkfs_xfs="6.19")))
        self.assertVerdict(r, "drift", "drift")
        self.assertEqual(r["drift_kind"], "runner tools changed, layout only")
        self.assertTrue(any("mkfs_xfs" in d for d in r["details"]))
        self.assertNotIn("release-held", r["checked"])

    def test_release_drift_names_what_differed(self):
        differences = {"parts": ["manifest/root"], "paths": ["root: 1 path(s) differ: `/etc/x` (sha256, size)"]}
        r = judge(release_rebuild=dict(rebuilt("differ", build(E, C)), differences=differences))
        self.assertVerdict(r, "drift", "drift")
        self.assertTrue(r["message"].startswith("alma9: "), r["message"])
        self.assertIn("Content digest parts that differ: manifest/root", r["details"])
        self.assertIn("Differing in root: 1 path(s) differ: `/etc/x` (sha256, size)", r["context"])
        self.assertTrue(any(E in c and A in c for c in r["context"]))
        # The paths and digests are context: a rebuild that differs in other
        # files of the same filesystem tomorrow is the same drift.
        self.assertFalse(any("/etc/x" in d or E in d for d in r["details"]))

    def test_release_drift_in_layout_only(self):
        r = judge(release_rebuild=rebuilt("differ", build(E, B)))
        self.assertIn("Same content digest: only the disk's layout (the .vhd's bytes) differs", r["details"])

    def test_release_rebuild_that_didnt_finish_is_drift(self):
        failures = [{"image": "alma9", "kind": "rebuild", "step": "Build", "cause": "A locked RPM is gone"}]
        r = judge(release_rebuild=rebuilt("failed"), failures=failures)
        self.assertVerdict(r, "drift", "drift")
        self.assertIn("A locked RPM is gone", r["message"])

    def test_release_still_rebuilds(self):
        r = judge(release_rebuild=rebuilt("match"))
        self.assertVerdict(r, "same", None)
        self.assertIn(f"Today's rebuild of {TAG} still gives its published bytes", r["context"])

    def test_head_built_again_differs_from_its_first_build(self):
        r = judge(build=build(C, D), commits=[commit(HEAD, PACKAGES)], ledger=[entry(HEAD, F, D)])
        self.assertVerdict(r, "drift", "drift")
        self.assertIn("the same commit built twice", r["message"])

    def test_head_built_again_matches_its_first_build(self):
        r = judge(build=build(C, D), commits=[commit(HEAD, PACKAGES)], ledger=[entry(HEAD, C, D)])
        self.assertVerdict(r, "release", None)

    # Attribution, step by step.

    def test_packages_release(self):
        r = judge(build=build(C, D), commits=[commit(HEAD, PACKAGES)])
        self.assertVerdict(r, "release", None)
        self.assertEqual(r["message"], "alma9 changed (content changed): Packages")
        self.assertEqual([s["to"] for s in r["steps"]], [f"main's head ({HEAD[:12]})"])

    def test_tool_bump_then_package_bump_releases(self):
        # A QEMU bump left the image as it was; a package bump changed it.
        commits = [commit(SHA1, TOOLING), commit(HEAD, PACKAGES)]
        ledger = [entry(SHA1, A, **nix("11.0"))]
        r = judge(base=build(A, B, **nix("10.2")), build=build(C, D, **nix("11.0")), commits=commits, ledger=ledger)
        self.assertVerdict(r, "release", None)
        self.assertEqual(r["message"], "alma9 changed (content changed): Packages")

    def test_package_bump_then_tool_bump_releases(self):
        commits = [commit(SHA1, PACKAGES), commit(HEAD, TOOLING)]
        r = judge(
            base=build(A, B, **nix("10.2")),
            build=build(C, D, **nix("11.0")),
            commits=commits,
            ledger=[entry(SHA1, C, D, **nix("10.2"))],
        )
        self.assertVerdict(r, "release", None)
        self.assertEqual(len(r["steps"]), 1)

    def test_tool_bump_between_package_bumps_releases(self):
        commits = [commit(SHA1, PACKAGES), commit(SHA2, TOOLING), commit(HEAD, PACKAGES)]
        ledger = [entry(SHA1, C, D), entry(SHA2, C, D)]
        r = judge(build=build(E, F), commits=commits, ledger=ledger)
        self.assertVerdict(r, "release", None)
        self.assertEqual(len(r["steps"]), 2)

    def test_a_gap_judges_its_commits_together(self):
        # The tool bump's push run was replaced: no entry for it.
        commits = [commit(SHA1, TOOLING), commit(HEAD, PACKAGES)]
        r = judge(build=build(C, D), commits=commits)
        self.assertVerdict(r, "held", "release-held")
        self.assertEqual(r["unlabelled"], [f"#7 ({SHA1[:12]})"])
        self.assertIn("2 commits after", r["message"])

    def test_each_commit_counts_by_its_first_build(self):
        # SHA1 matched when it landed, and drifted on a later daily run.
        commits = [commit(SHA1, TOOLING), commit(HEAD, PACKAGES)]
        ledger = [entry(SHA1, E, at="2026-12-04T11:00:00Z"), entry(SHA1, A, at="2026-12-03T10:00:00Z")]
        self.assertVerdict(judge(build=build(C, D), commits=commits, ledger=ledger), "release", None)

    def test_unlabelled_tooling_that_changed_the_image_holds(self):
        r = judge(build=build(C, D), commits=[commit(HEAD, TOOLING)])
        self.assertVerdict(r, "held", "release-held")
        self.assertEqual(r["unlabelled"], [f"#7 ({HEAD[:12]})"])
        self.assertIn("without the image-change-expected label", r["message"])

    def test_labelled_tooling_releases(self):
        r = judge(build=build(C, D), commits=[commit(HEAD, TOOLING, [rc.LABEL])])
        self.assertVerdict(r, "release", None)
        self.assertIn(f"Build tooling labelled {rc.LABEL}", r["message"])

    def test_labelled_tooling_layout_only_releases(self):
        self.assertVerdict(judge(build=build(C, B), commits=[commit(HEAD, TOOLING, [rc.LABEL])]), "release", None)

    def test_packages_with_unlabelled_tooling_in_one_commit_holds(self):
        r = judge(build=build(C, D), commits=[commit(HEAD, {**PACKAGES, **TOOLING})])
        self.assertVerdict(r, "held", "release-held")

    def test_layout_only_otherwise_holds(self):
        r = judge(build=build(C, B), commits=[commit(HEAD, PACKAGES)])
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("disk layout only", r["message"])

    def test_change_with_nothing_that_can_change_it_is_drift(self):
        r = judge(build=build(C, D), commits=[commit(HEAD, README)])
        self.assertVerdict(r, "drift", "drift")
        self.assertEqual(r["drift_kind"], "unexplained by release/inputs.toml")
        self.assertIn("Suspect: `README.md` (Not an input)", r["details"])

    def test_revision_only_lock_bump_is_drift(self):
        r = judge(build=build(C, D), commits=[commit(HEAD, {"repo-revision": ["rpms/alma9.lock"]})])
        self.assertVerdict(r, "drift", "drift")

    def test_no_path_at_all_is_drift(self):
        r = judge(build=build(C, D), commits=[commit(HEAD)])
        self.assertVerdict(r, "drift", "drift")
        self.assertIn("No path that goes into it changed: check the workflows' build settings", r["details"])

    def test_drift_beats_held(self):
        commits = [commit(SHA1, TOOLING), commit(HEAD, README)]
        r = judge(build=build(E, F), commits=commits, ledger=[entry(SHA1, C, D)])
        self.assertVerdict(r, "drift", "drift")

    # The runner between two builds.

    def test_runner_tool_from_ubuntu_differing_holds(self):
        r = judge(build=build(C, D, mkfs_xfs="6.19"), commits=[commit(HEAD, PACKAGES)])
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("different runner tools", r["message"])

    def test_pinned_tools_and_the_runner_image_dont_hold(self):
        base = build(A, B, **nix("10.2", image_version="20261116.1", deb_xfsprogs="6.6", packer="1.14"))
        head = build(C, D, **nix("11.0", image_version="20261130.1", deb_xfsprogs="6.9", packer="1.15"))
        self.assertVerdict(judge(base=base, build=head, commits=[commit(HEAD, PACKAGES)]), "release", None)

    def test_runner_image_counts_while_a_tool_comes_from_ubuntu(self):
        r = judge(build=build(C, D, image_version="20261201.1"), commits=[commit(HEAD, PACKAGES)])
        self.assertVerdict(r, "held", "release-held")

    def test_first_build_with_python_and_tar_pinned_releases(self):
        # The base's runner record predates the Python and tar keys; the
        # labelled commit that pins them changed the image.
        base_runner = {k: v for k, v in nix().items() if not k.startswith(("python3", "tar"))}
        base = build(A, B, **base_runner, deb_qemu_system_x86="unknown", deb_qemu_utils="unknown")
        head = build(C, D, **nix(), python3="Python 3.14.10", python3_sqlite="3.54.0", tar="tar (GNU tar) 1.35")
        r = judge(base=base, build=head, commits=[commit(HEAD, TOOLING, labels=[rc.LABEL])])
        self.assertVerdict(r, "release", None)
        # Unpinned again on the later side: held.
        r = judge(base=head, build=dict(base, vhd_sha256=E), commits=[commit(HEAD, TOOLING, labels=[rc.LABEL])])
        self.assertVerdict(r, "held", "release-held")

    def test_host_alone_differing_still_releases(self):
        r = judge(build=build(C, D, cpu="Intel Xeon"), commits=[commit(HEAD, PACKAGES)])
        self.assertVerdict(r, "release", None)


def verdicts(*vs: str) -> list[dict]:
    alerts = {"broken": "build-broken", "drift": "drift", "held": "release-held"}
    checked = {
        "broken": [],
        "drift": ["build-broken", "drift"],
        "held": ["build-broken", "release-held"],
        "same": sorted(rc.ALERTS),
        "release": sorted(rc.ALERTS),
    }
    return [
        {"image": f"alma{9 + n}", "verdict": v, "alert": alerts.get(v), "checked": checked[v]} for n, v in enumerate(vs)
    ]


class DecideTest(unittest.TestCase):
    def outcome(self, *vs: str, drift_open: int | None = None, approve: str | None = None) -> dict:
        return rc.decide(verdicts(*vs), drift_open=drift_open, approve=approve)

    def test_same_clears_everything(self):
        r = self.outcome("same", "same")
        self.assertEqual((r["outcome"], r["release"], r["alerts"]), ("same", False, []))
        self.assertEqual(sorted(r["clear"]), sorted(rc.ALERTS))

    def test_release_carries_both(self):
        r = self.outcome("release", "same")
        self.assertEqual((r["outcome"], r["release"]), ("release", True))

    def test_drift_beats_release(self):
        r = self.outcome("release", "drift")
        self.assertEqual((r["outcome"], r["release"], r["alerts"]), ("drift", False, ["drift"]))

    def test_broken_beats_everything_and_clears_nothing(self):
        r = self.outcome("broken", "same", approve="ok")
        self.assertEqual((r["outcome"], r["release"]), ("broken", False))
        self.assertEqual(r["clear"], [])

    def test_drift_doesnt_clear_held(self):
        r = self.outcome("drift", "same")
        self.assertEqual(r["clear"], ["build-broken"])

    def test_held_doesnt_clear_drift(self):
        r = self.outcome("held", "release")
        self.assertEqual((r["outcome"], r["alerts"]), ("held", ["release-held"]))
        self.assertEqual(r["clear"], ["build-broken"])

    def test_waits_while_drift_is_open(self):
        r = self.outcome("release", "same", drift_open=12)
        self.assertEqual((r["outcome"], r["release"]), ("waiting", False))
        self.assertIn("#12", r["message"])

    def test_approve_beats_waiting(self):
        r = self.outcome("release", "same", drift_open=12, approve="go")
        self.assertEqual((r["outcome"], r["release"]), ("approved", True))

    def test_approve_accepts_drift(self):
        r = self.outcome("drift", "held", approve="new xfsprogs")
        self.assertEqual((r["outcome"], r["release"]), ("approved", True))
        self.assertEqual(r["overridden"], ["drift", "release-held"])

    def test_approve_with_nothing_changed(self):
        self.assertEqual(self.outcome("same", "same", approve="x")["outcome"], "same")


# A realistic excerpt of a failed build's log: GitHub echoes each script
# (in cyan) before its output, and the guest console is prefixed serial|.
LOG = """\
2026-12-03T08:05:14.7270672Z ##[group]Run echo 'KERNEL=="kvm"' | sudo tee /etc/udev/rules.d/99-kvm4all.rules
2026-12-03T08:05:14.7270672Z \x1b[36;1m  echo "::error::/dev/kvm isn't available on this runner"\x1b[0m
2026-12-03T08:12:01.0000000Z serial| dracut: No space left on device
2026-12-03T08:12:02.0000000Z ERROR: rpm rejected installed packages
2026-12-03T08:12:02.0000000Z ##[error]Process completed with exit code 1.
"""


class HelpersTest(unittest.TestCase):
    def test_match_cause_ignores_scripts_and_the_guest(self):
        self.assertIsNone(rc.match_cause(LOG))

    def test_match_cause(self):
        log = "2026-12-03T08:00:00Z rpm-lock: GET https://dl.fedoraproject.org/x/foo-1.rpm: HTTP Error 404: Not Found"
        self.assertIn("RPM", rc.match_cause(LOG + log))
        self.assertIn("ISO", rc.match_cause("Z Error downloading: bad response code: 404"))
        self.assertIn("kvm", rc.match_cause("2026Z ##[error]/dev/kvm isn't available on this runner"))
        self.assertIn("disk", rc.match_cause("2026Z write: No space left on device"))

    def test_job_kind(self):
        self.assertEqual(rc.job_kind("Build alma9"), ("build", "alma9"))
        self.assertEqual(rc.job_kind("Rebuild the release / Rebuild alma10"), ("rebuild", "alma10"))
        self.assertEqual(rc.job_kind("Rebuild the release / Find the release"), ("other", None))
        self.assertEqual(rc.job_kind("Triage"), ("other", None))

    def test_job_names_match_the_workflows(self):
        check = (ROOT / ".github" / "workflows" / "release-check.yml").read_text()
        rebuild = (ROOT / ".github" / "workflows" / "rebuild.yml").read_text()
        self.assertIn("name: Build ${{ matrix.image }}\n", check)
        self.assertIn("name: Rebuild ${{ matrix.image }}\n", rebuild)

    def test_runner_diff(self):
        self.assertEqual(rc.runner_diff(RUNNER, dict(RUNNER)), {"tools": [], "host": []})
        d = rc.runner_diff(RUNNER, dict(RUNNER, kernel="7", qemu="11"))
        self.assertEqual(d["tools"], [("qemu", "missing", "11")])
        self.assertEqual(d["host"], [("kernel", "7.0.0-1020-azure", "7")])
        # Where devbox.lock's tools came from is a tool, not the host.
        d = rc.runner_diff(
            dict(RUNNER, mkfs_xfs_path="/nix/store/a-xfsprogs/bin/mkfs.xfs"),
            dict(RUNNER, mkfs_xfs_path="/nix/store/b-xfsprogs/bin/mkfs.xfs", lvm_path="/usr/sbin/lvm"),
        )
        self.assertEqual([k for k, _, _ in d["tools"]], ["mkfs_xfs_path", "lvm_path"])
        self.assertEqual(d["host"], [])

    def test_first_builds(self):
        ledger = [entry(SHA1, C, at="3"), entry(SHA1, A, at="1"), dict(entry(SHA2, A), image="alma10")]
        self.assertEqual({k: e["vhd_sha256"] for k, e in rc.first_builds(ledger, "alma9").items()}, {SHA1: A})

    def test_disk_tools_moved(self):
        a = dict(RUNNER, **nix("10.2"), packer="1.14", deb_qemu_utils="1")
        b = dict(RUNNER, **nix("11.0"), packer="1.15", deb_qemu_utils="2", image_version="x")
        self.assertEqual(rc.disk_tools_moved(a, b), [])
        # xfsprogs from Ubuntu on one side: its version and the runner image count.
        b = dict(b, mkfs_xfs_path="/usr/sbin/mkfs.xfs", mkfs_xfs="6.19")
        moved = [k for k, _, _ in rc.disk_tools_moved(a, b)]
        self.assertEqual(sorted(moved), ["image_version", "mkfs_xfs", "mkfs_xfs_path"])

    def test_python_sqlite_and_tar(self):
        # Pinned: a new pin's versions are a commit's change, not the runner's.
        a = dict(RUNNER, **nix(), python3="Python 3.14.10", python3_sqlite="3.54.0", tar="tar (GNU tar) 1.35")
        b = dict(a, python3="Python 3.14.11", python3_sqlite="3.54.1", python3_path="/nix/store/q-python3/bin/python3")
        self.assertEqual(rc.disk_tools_moved(a, b), [])
        # The later build took the runner's Python (only if a pin was
        # removed, or the action's unpinned-tools fallback ran on main):
        # its SQLite and the runner image count.
        b = dict(a, python3_sqlite="3.53.1", python3_path="/usr/bin/python3", image_version="x")
        moved = [k for k, _, _ in rc.disk_tools_moved(a, b)]
        self.assertEqual(sorted(moved), ["image_version", "python3_path", "python3_sqlite"])
        # Likewise tar.
        b = dict(a, tar="tar (GNU tar) 1.34", tar_path="/usr/bin/tar")
        self.assertEqual(sorted(k for k, _, _ in rc.disk_tools_moved(a, b)), ["tar", "tar_path"])
        # The first build to record them, after one from before runner-info.sh
        # did: the later build's are pinned, so a commit pinned them.
        old = {k: v for k, v in a.items() if not k.startswith(("python3", "tar"))}
        self.assertEqual(rc.disk_tools_moved(old, a), [])
        # The reverse (back to a build that doesn't record them) still counts.
        moved = {k for k, _, _ in rc.disk_tools_moved(a, old)}
        self.assertEqual(moved, {"python3", "python3_path", "python3_sqlite", "tar", "tar_path"})

    def test_old_deb_qemu_keys(self):
        # Ledger entries from before runner-info.sh dropped them read "unknown".
        old = dict(RUNNER, **nix(), deb_qemu_system_x86="unknown", deb_qemu_utils="unknown")
        self.assertEqual(rc.disk_tools_moved(old, dict(RUNNER, **nix())), [])

    def test_read_release_rebuild(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            self.assertEqual(rc.read_release_rebuild(d, "alma9", build(A, B))["verdict"], "failed")
            snap = d / "rebuild-alma9" / "rebuild"
            (snap / "digest").mkdir(parents=True)
            (snap / "evidence").mkdir()
            (snap / "files.sha256").write_text(f"{A}  ./x.vhd\n")
            (snap / "digest" / "DIGEST").write_text(C + "\n")
            (snap / "runner.txt").write_text("image_os: ubuntu26\n")
            (snap / "evidence" / "os-release").write_text('VERSION_ID="9.9"\n')
            # The same bytes with another content digest is a match: the digest changed, not the image.
            self.assertEqual(rc.read_release_rebuild(d, "alma9", build(A, B))["verdict"], "match")
            self.assertEqual(rc.read_release_rebuild(d, "alma9", build(E, B))["verdict"], "differ")

    def test_read_release_rebuild_reports_differences(self):
        def snapshot(path: Path, vhd: str, entries: list[dict], layout: str) -> None:
            (path / "digest" / "manifest").mkdir(parents=True)
            (path / "evidence").mkdir()
            (path / "files.sha256").write_text(f"{vhd}  ./x.vhd\n")
            (path / "runner.txt").write_text("image_os: ubuntu26\n")
            (path / "evidence" / "os-release").write_text('VERSION_ID="9.9"\n')
            (path / "digest" / "DIGEST").write_text(f"{vhd[:8]}\n")
            manifest = "".join(json.dumps(e) + "\n" for e in entries)
            (path / "digest" / "manifest" / "root").write_text(manifest)
            (path / "digest" / "manifest" / "boot").write_text("")
            sums = {
                "layout/lvm": hashlib.sha256(layout.encode()).hexdigest(),
                "manifest/boot": hashlib.sha256(b"").hexdigest(),
                "manifest/root": hashlib.sha256(manifest.encode()).hexdigest(),
            }
            (path / "digest" / "SHA256SUMS").write_text("".join(f"{h}  {n}\n" for n, h in sums.items()))

        same = {"path": "/etc/a", "sha256": "1", "size": 1, "mtime": 1}
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            many = [{"path": f"/usr/f{i}", "sha256": "1", "size": 1, "mtime": 1} for i in range(rc.MAX_PATHS + 2)]
            snapshot(d / "rebuild-alma9" / "release", A, [same, {"path": "/etc/old", "mtime": 1}, *many], "l1")
            snapshot(
                d / "rebuild-alma9" / "rebuild",
                E,
                [dict(same, mtime=2), {"path": "/etc/new", "mtime": 1}, *[dict(m, sha256="2") for m in many]],
                "l1",
            )
            r = rc.read_release_rebuild(d, "alma9", build(A, B))
        self.assertEqual(r["verdict"], "differ")
        self.assertEqual(r["differences"]["parts"], ["manifest/root"])
        [line] = r["differences"]["paths"]
        self.assertTrue(line.startswith(f"root: {rc.MAX_PATHS + 4} path(s) differ: `/etc/old` only in the release"))
        self.assertIn("`/etc/new` only in the rebuild", line)
        self.assertIn("`/usr/f0` (sha256)", line)
        self.assertIn("; and 4 more; 1 in mtime only", line)


def result(head: str = SHA1, message: str = "alma9 drifted", details: list | None = None, **kw) -> dict:
    image = {
        "image": "alma9",
        "verdict": "drift",
        "alert": "drift",
        "message": message,
        "details": details or ["Runner tool: mkfs_xfs was 6.18 on a, 6.19 on b"],
        "context": [f"Host: cpu was x on a, {head} on b"],
    }
    out = {
        "head": head,
        "base": {"tag": TAG, "commit": "0" * 40},
        "run_url": f"https://example.org/runs/{head[:4]}",
        "outcome": "drift",
        "message": "Drift",
        "images": [image],
        "alerts": ["drift"],
        "clear": ["build-broken"],
        "overridden": [],
    }
    out.update(kw)
    return out


class FakeGitHub:
    """Issues and labels in memory, behind scripts/release/check.py's gh helpers."""

    def __init__(self):
        self.issues: dict[str, dict] = {}
        self.labels: set[str] = set()

    def gh(self, method: str, path: str, body: object = None) -> object:
        if method == "POST" and path.endswith("/labels"):
            self.labels.add(body["name"])
            return {}
        if method == "GET" and "/issues?" in path:
            label = re.search(r"labels=([^&]+)", path).group(1)
            issue = self.issues.get(label)
            return [issue] if issue else []
        if method == "POST" and path.endswith("/issues"):
            issue = {"number": 100 + len(self.issues), "body": body["body"], "title": body["title"], "comments": []}
            self.issues[body["labels"][0]] = issue
            return issue
        number = int(re.search(r"/issues/(\d+)", path).group(1))
        issue = next(i for i in self.issues.values() if i["number"] == number)
        if path.endswith("/comments"):
            issue["comments"].append(body["body"])
        else:
            issue["body"] = body["body"]
        return {}

    def run(self, outcome: dict) -> None:
        old = rc.gh, rc.gh_exists
        rc.gh, rc.gh_exists = self.gh, lambda path: path.rsplit("/", 1)[1] in self.labels
        try:
            rc.alert(outcome, "o/r")
        finally:
            rc.gh, rc.gh_exists = old


class AlertTest(unittest.TestCase):
    def test_opens_then_stays_quiet_across_heads(self):
        gh = FakeGitHub()
        gh.run(result())
        self.assertEqual(gh.labels, set(rc.ALERTS))
        issue = gh.issues["drift"]
        self.assertEqual(issue["title"], rc.ALERTS["drift"]["title"])
        # The same condition at a new head, on another host: no new comment.
        gh.run(result(head=SHA2))
        self.assertEqual(issue["comments"], [])
        # A new condition: one comment.
        gh.run(result(head=SHA2, message="alma9 drifted again"))
        self.assertEqual(len(issue["comments"]), 1)

    def test_clears_once_and_raises_again(self):
        gh = FakeGitHub()
        gh.run(result())
        issue = gh.issues["drift"]
        cleared = result(outcome="same", alerts=[], clear=sorted(rc.ALERTS))
        gh.run(cleared)
        gh.run(cleared)
        self.assertEqual(len(issue["comments"]), 1)
        self.assertIn(f"rebuilt {TAG} to its published bytes and found no other drift", issue["comments"][0])
        gh.run(result())
        self.assertEqual(len(issue["comments"]), 2)

    def test_doesnt_clear_what_it_didnt_check(self):
        gh = FakeGitHub()
        gh.run(result())
        gh.run(result(outcome="broken", alerts=["build-broken"], clear=[]))
        self.assertEqual(gh.issues["drift"]["comments"], [])

    def test_held_issue_names_the_label_fix(self):
        gh = FakeGitHub()
        held = result(alerts=["release-held"], clear=[])
        held["images"][0].update(alert="release-held", unlabelled=["#7 (111111111111)"])
        gh.run(held)
        body = gh.issues["release-held"]["body"]
        self.assertIn(f"label it {rc.LABEL}", body)
        self.assertLess(body.index(rc.LABEL), body.index("To release anyway"))

    def test_approval(self):
        gh = FakeGitHub()
        gh.run(result())
        approved = result(outcome="approved", message="Approved by hand (x)", overridden=["drift"])
        gh.run(approved)
        gh.run(approved)
        comments = gh.issues["drift"]["comments"]
        self.assertEqual(len(comments), 1)
        self.assertIn("Released past this by hand", comments[0])


class CliTest(unittest.TestCase):
    """commits, decide and ledger-entries, end to end, on a scratch repository."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "repo").mkdir()
        self.repo = Repo(self.dir / "repo")
        self.base_commit = self.repo.git("rev-parse", "HEAD")
        self.base = self.dir / "base"
        self.base.mkdir()
        for image, vhd, content in (("alma9", A, B), ("alma10", C, D)):
            stem = f"{image}-9.9-{TAG}"
            (self.base / f"{stem}.SHA256SUMS").write_text(f"{vhd}  {stem}.vhd\n{E}  {stem}.vhd.zst\n")
            (self.base / f"{stem}.content-digest").write_text(content + "\n")
            runner = b"image_os: ubuntu26\nmkfs_xfs: 6.18\n"
            with tarfile.open(self.base / f"{stem}.evidence.tar.gz", "w:gz") as tar:
                info = tarfile.TarInfo("./runner.txt")
                info.size = len(runner)
                tar.addfile(info, io.BytesIO(runner))
        self.snapshots = self.dir / "snapshots"
        self.ledger = self.dir / "ledger.jsonl"
        self.ledger.write_text("")
        self.failures = self.dir / "failures.json"
        self.failures.write_text("[]")
        self.summary = self.dir / "summary.md"

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self, root: Path, vhd: str, content: str) -> None:
        (root / "digest").mkdir(parents=True, exist_ok=True)
        (root / "evidence").mkdir(exist_ok=True)
        (root / "files.sha256").write_text(f"{F}  ./SHA256SUMS\n{vhd}  ./x.vhd\n")
        (root / "digest" / "DIGEST").write_text(content + "\n")
        (root / "runner.txt").write_text("image_os: ubuntu26\nmkfs_xfs: 6.18\n")
        (root / "evidence" / "os-release").write_text('VERSION_ID="9.9"\n')

    def record(self, commit: str, image: str, vhd: str, content: str) -> None:
        """A ledger entry, as the push run for commit would have appended it."""
        e = rc.release_ledger.make_entry(
            commit=commit,
            image=image,
            vhd_sha256=vhd,
            content_digest=content,
            source="check",
            almalinux="9.9",
            run_url="https://github.com/owner/repo/actions/runs/1",
            runner={"image_os": "ubuntu26", "mkfs_xfs": "6.18"},
        )
        with self.ledger.open("a") as f:
            f.write(json.dumps(e) + "\n")

    def run_script(self, *args: str, ok: bool = True):
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo.root), *args], capture_output=True, text=True
        )
        if not ok:
            return p
        if p.returncode != 0:
            raise AssertionError(p.stderr)
        return json.loads(p.stdout)

    def decide(self, head: str, *extra: str, ok: bool = True, commits: list | None = None):
        path = self.dir / "commits.json"
        if commits is None:
            commits = self.run_script("commits", "--no-github", self.base_commit, head)
        path.write_text(json.dumps(commits))
        return self.run_script(
            "decide",
            *("--base-dir", str(self.base), "--base-tag", TAG, "--base-commit", self.base_commit),
            *("--head", head, "--commits", str(path), "--snapshots", str(self.snapshots)),
            *("--ledger", str(self.ledger), "--failures", str(self.failures)),
            *("--run-url", "https://github.com/owner/repo/actions/runs/2", "--summary", str(self.summary)),
            *extra,
            ok=ok,
        )

    def test_package_change_releases_alma9_only(self):
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        out = self.decide(head, "--approve", "")
        self.assertEqual((out["outcome"], out["release"]), ("release", True))
        self.assertEqual([i["verdict"] for i in out["images"]], ["release", "same"])
        self.assertEqual(
            out["reasons"],
            [
                "Release: alma9 changed, through reviewed changes",
                "alma9 changed (content changed): Packages",
                f"alma10 is byte for byte the same as {TAG}",
            ],
        )

    def test_new_image_releases(self):
        # alma11 joins the list after the release: the release has only
        # alma9 and alma10, and no rebuild of alma11 on the daily run.
        table = (self.repo.root / "release" / "inputs.toml").read_text()
        listed = table.replace('images = ["alma9", "alma10"]', 'images = ["alma9", "alma10", "alma11"]')
        files = {"release/inputs.toml": listed}
        files["rpms/alma11.lock"] = (self.repo.root / "rpms" / "alma10.lock").read_text()
        files["alma11.pkr.hcl"] = (self.repo.root / "alma10.pkr.hcl").read_text()
        self.assertNotEqual(files["release/inputs.toml"], table)
        head = self.repo.commit(files)
        self.snapshot(self.snapshots / "check-alma9", A, B)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        self.snapshot(self.snapshots / "check-alma11", F, F)
        rebuild = self.dir / "rebuild"
        for image, vhd, content in (("alma9", A, B), ("alma10", C, D)):
            self.snapshot(rebuild / f"rebuild-{image}" / "rebuild", vhd, content)
        out = self.decide(head, "--release-rebuild", str(rebuild))
        self.assertEqual((out["outcome"], out["release"]), ("release", True))
        self.assertEqual([i["verdict"] for i in out["images"]], ["same", "same", "release"])
        self.assertEqual(out["images"][2]["release_rebuild"], None)
        self.assertIn(f"alma11 is new: {TAG} doesn't have it", out["reasons"])
        # Every image checked drift, so a drift issue could clear.
        self.assertIn("drift", out["clear"])
        self.assertIn("| alma11 | **release** | new | new | none: new |", self.summary.read_text())

    def test_tool_bump_then_package_bump_releases(self):
        tooling = self.repo.commit({"build.sh": "#!/bin/bash\n# new\n"})
        self.record(tooling, "alma9", A, B)
        self.record(tooling, "alma10", C, D)
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        out = self.decide(head)
        self.assertEqual(out["outcome"], "release", out["images"][0]["message"])
        self.assertEqual(out["images"][0]["message"], "alma9 changed (content changed): Packages")

    def test_tool_bump_without_its_build_holds(self):
        self.repo.commit({"build.sh": "#!/bin/bash\n# new\n"})
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        out = self.decide(head)
        self.assertEqual((out["outcome"], out["alerts"]), ("held", ["release-held"]))

    def test_readme_change_that_changes_an_image_is_drift(self):
        head = self.repo.commit({"README.md": "new\n"})
        self.snapshot(self.snapshots / "check-alma9", F, B)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        out = self.decide(head)
        self.assertEqual((out["outcome"], out["alerts"]), ("drift", ["drift"]))
        self.assertIn("Suspect: `README.md` (Not an input)", out["images"][0]["details"])

    def test_daily_rebuild_of_the_release_that_differs_is_drift(self):
        head = self.repo.commit({"README.md": "new\n"})
        self.snapshot(self.snapshots / "check-alma9", A, B)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        rebuild = self.dir / "rebuild"
        self.snapshot(rebuild / "rebuild-alma9" / "rebuild", E, B)
        self.snapshot(rebuild / "rebuild-alma10" / "rebuild", C, D)
        out = self.decide(head, "--release-rebuild", str(rebuild))
        self.assertEqual([i["verdict"] for i in out["images"]], ["drift", "same"])
        self.assertEqual([i["release_rebuild"] for i in out["images"]], ["differ", "match"])

    def test_broken_build(self):
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        broken = {"job": "Build alma10", "kind": "build", "image": "alma10", "step": "Build", "cause": None, "url": "u"}
        self.failures.write_text(json.dumps([broken]))
        out = self.decide(head)
        self.assertEqual([i["verdict"] for i in out["images"]], ["release", "broken"])
        self.assertEqual((out["outcome"], out["clear"]), ("broken", []))

    def test_missing_snapshot_of_a_build_that_didnt_fail_is_the_checks_error(self):
        head = self.repo.commit({"README.md": "new\n"})
        self.snapshot(self.snapshots / "check-alma9", A, B)
        p = self.decide(head, ok=False)
        self.assertEqual(p.returncode, 2)
        self.assertIn("no snapshot of alma10", p.stderr)

    def test_commits_that_dont_end_at_the_head_are_the_checks_error(self):
        head = self.repo.commit({"README.md": "new\n"})
        self.snapshot(self.snapshots / "check-alma9", A, B)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        p = self.decide(head, commits=[], ok=False)
        self.assertEqual(p.returncode, 2)
        self.assertIn("don't end at", p.stderr)

    def test_release_without_evidence_is_the_checks_error(self):
        head = self.repo.commit({"README.md": "new\n"})
        self.snapshot(self.snapshots / "check-alma9", A, B)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        (self.base / f"alma10-9.9-{TAG}.evidence.tar.gz").unlink()
        p = self.decide(head, ok=False)
        self.assertEqual(p.returncode, 2)
        self.assertIn("has no evidence asset for alma10", p.stderr)

    def test_snapshot_without_runner_is_the_checks_error(self):
        head = self.repo.commit({"README.md": "new\n"})
        self.snapshot(self.snapshots / "check-alma9", A, B)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        (self.snapshots / "check-alma10" / "runner.txt").unlink()
        p = self.decide(head, ok=False)
        self.assertEqual(p.returncode, 2)
        self.assertIn("has no runner.txt", p.stderr)

    def test_bad_ledger_is_a_warning(self):
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        self.ledger.write_text("not json\n")
        p = self.decide(head, ok=False)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout)["outcome"], "release")
        self.assertIn("judged as one", p.stderr)

    def test_ledger_entries(self):
        self.snapshot(self.snapshots / "check-alma9", A, B)
        (self.snapshots / "check-alma10").mkdir(parents=True)  # a build that didn't finish
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "ledger-entries", "--snapshots", str(self.snapshots)]
            + ["--commit", SHA1, "--run-url", "https://github.com/owner/repo/actions/runs/1"],
            capture_output=True,
            text=True,
            check=True,
        )
        entries = [json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual(len(entries), 1)
        e = entries[0]
        self.assertEqual((e["image"], e["vhd_sha256"], e["source"], e["almalinux"]), ("alma9", A, "check", "9.9"))
        self.assertEqual(e["runner"]["mkfs_xfs"], "6.18")


class PinnedToolsTest(unittest.TestCase):
    """check.py's pinned tools, setup-build's Nix package list and runner-info.sh's keys agree."""

    def test_in_step(self):
        action = (ROOT / ".github" / "actions" / "setup-build" / "action.yml").read_text()
        m = re.search(r'^\s*nix="([^"]+)"$', action, re.M)
        self.assertIsNotNone(m, 'setup-build has no nix="..." package list')
        self.assertEqual(set(m.group(1).split()), set(rc.PINNED_PATHS))
        info = (ROOT / "scripts" / "repro" / "runner-info.sh").read_text()
        keys = set(re.findall(r'^\s*echo "([a-z0-9_]+): ', info, re.M))
        self.assertTrue(set(rc.PINNED_TOOLS) <= keys, set(rc.PINNED_TOOLS) - keys)
        paths = {k for k in keys if k.endswith("_path")}
        self.assertEqual(paths, {p for ps in rc.PINNED_PATHS.values() for p in ps})
        # Every tool key runner-info.sh writes, other than Packer, the runner
        # image and Ubuntu's packages, belongs to a pinned tool.
        tools = {k for k in keys if rc.TOOL_KEYS.match(k)} - {"packer", "image_os", "image_version"}
        tools = {k for k in tools if not k.startswith("deb_")}
        self.assertEqual(tools, set(rc.PINNED_TOOLS))
        self.assertTrue(set(rc.PINNED_TOOLS.values()) <= set(rc.PINNED_PATHS))


if __name__ == "__main__":
    unittest.main()
