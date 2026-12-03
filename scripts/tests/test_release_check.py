"""Tests for scripts/release-check.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import importlib.util
import json
import re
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


def cf(verdict: str, rebuild: dict | None = None) -> dict:
    if verdict == "failed":
        return {"verdict": "failed", "rebuild": None}
    return {"verdict": verdict, "rebuild": rebuild or build(A if verdict == "match" else E, B)}


def cls(rule: str, classes: dict | None = None, revision_only: bool = False) -> dict:
    return {"rule": rule, "classes": classes or {}, "revision_only_lock_bump": revision_only}


NOTHING = cls("drift")
PACKAGES = cls("release", {"packages": ["rpms/alma9.lock"]})
TOOLING = cls("hold", {"tooling": ["build.sh"]})


def commit(sha: str = SHA1, labels: list[str] | None = None, number: int = 7) -> dict:
    return {
        "sha": sha,
        "subject": "x",
        "tooling_images": ["alma9"],
        "prs": [{"number": number, "labels": labels or []}],
    }


def judge(**kw) -> dict:
    args = {
        "tag": TAG,
        "base": build(A, B),
        "build": build(A, B),
        "same_commit": False,
        "counterfactual": None,
        "classification": NOTHING,
        "all_classes": None,
        "tooling_commits": [],
        "failures": [],
        "titles": TITLES,
    }
    args.update(kw)
    if args["all_classes"] is None:
        args["all_classes"] = {"alma9": args["classification"], "alma10": NOTHING}
    return rc.judge("alma9", **args)


SHA3, SHA4 = "3" * 40, "4" * 40


def tool(sha: str, labels: list[str] | None = None, number: int = 7) -> dict:
    """A commit that changed alma9's Build tooling only."""
    return dict(commit(sha, labels, number), input_images=[])


def pkg(sha: str, images: tuple[str, ...] = ("alma9",)) -> dict:
    """A commit that changed packages only."""
    return {"sha": sha, "subject": "pkg", "tooling_images": [], "input_images": list(images), "prs": []}


def nix(qemu: str) -> dict:
    """Runner details with QEMU from devbox.lock."""
    return {
        "qemu": f"QEMU emulator version {qemu}",
        "qemu_path": f"/nix/store/{qemu}-qemu/bin/qemu-system-x86_64",
        "qemu_img_path": f"/nix/store/{qemu}-qemu/bin/qemu-img",
    }


PACKAGES_AND_TOOLING = cls("hold", {"packages": ["rpms/alma9.lock"], "tooling": ["devbox.lock"]})


class JudgeTest(unittest.TestCase):
    def assertVerdict(self, r: dict, verdict: str, alert: str | None) -> None:
        self.assertEqual((r["verdict"], r["alert"]), (verdict, alert), r["message"])

    def test_same(self):
        r = judge()
        self.assertVerdict(r, "same", None)
        self.assertEqual(set(r["checked"]), set(rc.ALERTS))

    def test_same_vhd_new_digest_is_same(self):
        self.assertVerdict(judge(build=build(A, C)), "same", None)

    def test_build_failed_checks_nothing(self):
        failures = [{"image": "alma9", "kind": "build", "step": "Build", "cause": "A locked RPM is gone"}]
        r = judge(build=None, failures=failures)
        self.assertVerdict(r, "broken", "build-broken")
        self.assertIn("A locked RPM is gone", r["message"])
        self.assertEqual(r["checked"], [])

    def test_same_commit_differs_is_drift(self):
        r = judge(build=build(C, B), same_commit=True)
        self.assertVerdict(r, "drift", "drift")
        self.assertTrue(r["drift_kind"].startswith("no runner tool changed"))

    def test_host_details_are_context_not_tools(self):
        r = judge(build=build(C, B, cpu="Intel Xeon", kernel="7.0.0-1018-aws"), same_commit=True)
        self.assertTrue(r["drift_kind"].startswith("no runner tool changed"), r["drift_kind"])
        self.assertTrue(any("cpu" in c for c in r["context"]))
        self.assertFalse(any("cpu" in d for d in r["details"]))

    def test_tag_no_longer_rebuilds_is_drift(self):
        r = judge(build=build(C, D), classification=PACKAGES, counterfactual=cf("differ", build(E, B, mkfs_xfs="6.19")))
        self.assertVerdict(r, "drift", "drift")
        self.assertEqual(r["drift_kind"], "runner tools changed, layout only")
        self.assertTrue(any("mkfs_xfs" in d for d in r["details"]))
        self.assertNotIn("release-held", r["checked"])

    def test_counterfactual_failed_holds(self):
        failures = [{"image": "alma9", "kind": "counterfactual", "step": "Build", "cause": None}]
        r = judge(build=build(C, D), classification=PACKAGES, counterfactual=cf("failed"), failures=failures)
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("step 'Build' failed", r["message"])
        self.assertNotIn("drift", r["checked"])

    def test_rule_drift_is_drift_whatever_the_counterfactual(self):
        for verdict in ("match", "differ", "failed"):
            with self.subTest(verdict):
                r = judge(build=build(C, D), counterfactual=cf(verdict))
                self.assertVerdict(r, "drift", "drift")
                self.assertIn("nothing that can change alma9 changed", r["message"])
                self.assertEqual(set(r["checked"]), set(rc.ALERTS))

    def test_unexplained_drift_names_suspects_not_the_runner(self):
        classification = cls("drift", {"not-input": ["README.md"]})
        others = {"alma9": classification, "alma10": cls("release", {"packages": ["rpms/alma10.lock"]})}
        r = judge(
            build=build(C, D, mkfs_xfs="6.19"),
            base=build(A, B, image_version="20261116.1"),
            counterfactual=cf("match"),
            classification=classification,
            all_classes=others,
        )
        self.assertVerdict(r, "drift", "drift")
        self.assertEqual(r["drift_kind"], "unexplained by release/inputs.toml")
        self.assertIn("Suspect: `README.md` (Not an input)", r["details"])
        self.assertIn("Suspect: `rpms/alma10.lock` (Packages, scoped to alma10)", r["details"])
        self.assertFalse(any("Runner tool" in d for d in r["details"]))

    def test_revision_only_lock_bump_is_drift(self):
        classification = cls("drift", {"repo-revision": ["rpms/alma9.lock"]}, revision_only=True)
        r = judge(build=build(C, D), counterfactual=cf("match"), classification=classification)
        self.assertVerdict(r, "drift", "drift")
        self.assertIn("repository revisions", r["message"])

    def test_explained_packages_release(self):
        r = judge(build=build(C, D), classification=PACKAGES, counterfactual=cf("match"))
        self.assertVerdict(r, "release", None)
        self.assertIn("Packages", r["message"])

    def test_runner_tools_differ_between_build_and_rebuild_holds(self):
        r = judge(build=build(C, D, mkfs_xfs="6.19"), classification=PACKAGES, counterfactual=cf("match"))
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("same runner tools", r["message"])

    def test_host_alone_differing_still_releases(self):
        r = judge(build=build(C, D, cpu="Intel Xeon"), classification=PACKAGES, counterfactual=cf("match"))
        self.assertVerdict(r, "release", None)

    def test_unlabelled_tooling_holds(self):
        r = judge(build=build(C, D), counterfactual=cf("match"), classification=TOOLING, tooling_commits=[commit()])
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("#7", r["details"][0])
        self.assertEqual(r["unlabelled"], [f"#7 ({SHA1[:12]})"])

    def test_tooling_without_commits_fails_closed(self):
        r = judge(build=build(C, D), counterfactual=cf("match"), classification=TOOLING, tooling_commits=[])
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("can't be checked", r["message"])

    def test_labelled_tooling_releases(self):
        commits = [commit(labels=[rc.LABEL])]
        r = judge(build=build(C, D), counterfactual=cf("match"), classification=TOOLING, tooling_commits=commits)
        self.assertVerdict(r, "release", None)

    def test_labelled_tooling_layout_only_releases(self):
        commits = [commit(labels=[rc.LABEL])]
        r = judge(build=build(C, B), counterfactual=cf("match"), classification=TOOLING, tooling_commits=commits)
        self.assertVerdict(r, "release", None)

    def test_one_unlabelled_of_two_holds(self):
        commits = [commit(SHA1, [rc.LABEL]), commit(SHA2, [], 8)]
        r = judge(build=build(C, D), counterfactual=cf("match"), classification=TOOLING, tooling_commits=commits)
        self.assertVerdict(r, "held", "release-held")

    def test_layout_only_otherwise_holds(self):
        r = judge(build=build(C, B), counterfactual=cf("match"), classification=PACKAGES)
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("layout only", r["message"])

    def test_setup_build_change_with_differing_rebuild_holds(self):
        classification = cls("hold", {"tooling": [".github/actions/setup-build/action.yml"]})
        r = judge(build=build(C, D), counterfactual=cf("differ", build(E, F)), classification=classification)
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("setup-build", r["message"])

    def test_missing_counterfactual_raises(self):
        with self.assertRaises(ValueError):
            judge(build=build(C, D), classification=PACKAGES)

    def test_missing_classification_raises(self):
        with self.assertRaises(KeyError):
            judge(classification={})

    # Renovate's staggered bumps: Build tooling that leaves the image as it
    # is, merged beside a package bump, in either order.

    def test_tooling_before_the_package_bump_is_cleared_by_the_lead_rebuild(self):
        commits = [tool(SHA1), pkg(SHA2)]
        seg = rc.segment("alma9", commits)
        self.assertEqual((seg["lead"], seg["trail"]), (SHA1, None))
        # main's build has the new QEMU, the rebuild of SHA1 too.
        r = judge(
            build=build(C, D, **nix("11.0")),
            counterfactual=cf("match", build(A, B, **nix("11.0"))),
            classification=PACKAGES_AND_TOOLING,
            tooling_commits=[commits[0]],
            segment=seg,
        )
        self.assertVerdict(r, "release", None)
        self.assertEqual(r["message"], "alma9 changed (content changed): Packages")
        self.assertEqual(r["lead"], SHA1)
        self.assertTrue(any("is cleared" in d for d in r["details"]))

    def test_tooling_before_the_package_bump_without_the_lead_rebuild_holds(self):
        # What the check did before: the tag rebuilt, the tooling unlabelled.
        r = judge(
            build=build(C, D, **nix("11.0")),
            counterfactual=cf("match", build(A, B, **nix("10.2"))),
            classification=PACKAGES_AND_TOOLING,
            tooling_commits=[tool(SHA1)],
        )
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("without the", r["message"])

    def test_lead_rebuild_that_differs_holds(self):
        commits = [tool(SHA1), pkg(SHA2)]
        r = judge(
            build=build(C, D),
            counterfactual=cf("differ", build(E, F)),
            classification=PACKAGES_AND_TOOLING,
            tooling_commits=[commits[0]],
            segment=rc.segment("alma9", commits),
        )
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("either the Build tooling", r["message"])

    def test_tooling_after_the_package_bump_is_cleared_by_the_trail_rebuild(self):
        commits = [pkg(SHA1), tool(SHA2)]
        seg = rc.segment("alma9", commits)
        self.assertEqual((seg["lead"], seg["trail"]), (None, SHA1))
        r = judge(
            build=build(C, D, **nix("11.0")),
            counterfactual=cf("match", build(A, B, **nix("10.2"))),
            classification=PACKAGES_AND_TOOLING,
            tooling_commits=[commits[1]],
            segment=seg,
            trail={"verdict": "match", "rebuild": build(C, D, **nix("10.2"))},
        )
        self.assertVerdict(r, "release", None)
        self.assertEqual(r["trail"], {"commit": SHA1, "verdict": "match"})

    def test_tooling_after_the_package_bump_that_changed_the_image_holds(self):
        commits = [pkg(SHA1), tool(SHA2)]
        r = judge(
            build=build(C, D),
            counterfactual=cf("match"),
            classification=PACKAGES_AND_TOOLING,
            tooling_commits=[commits[1]],
            segment=rc.segment("alma9", commits),
            trail={"verdict": "differ", "rebuild": build(E, F)},
        )
        self.assertVerdict(r, "held", "release-held")
        self.assertEqual(r["unlabelled"], [f"#7 ({SHA2[:12]})"])
        self.assertTrue(any("changed alma9" in d for d in r["details"]))

    def test_trail_rebuild_that_didnt_finish_holds(self):
        commits = [pkg(SHA1), tool(SHA2)]
        r = judge(
            build=build(C, D),
            counterfactual=cf("match"),
            classification=PACKAGES_AND_TOOLING,
            tooling_commits=[commits[1]],
            segment=rc.segment("alma9", commits),
            trail=cf("failed"),
        )
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("didn't finish", r["message"])

    def test_trail_rebuild_on_other_runner_tools_holds(self):
        commits = [pkg(SHA1), tool(SHA2)]
        r = judge(
            build=build(C, D),
            counterfactual=cf("match"),
            classification=PACKAGES_AND_TOOLING,
            tooling_commits=[commits[1]],
            segment=rc.segment("alma9", commits),
            trail={"verdict": "match", "rebuild": build(C, D, image_version="20261201.1")},
        )
        self.assertVerdict(r, "held", "release-held")
        self.assertIn("same runner tools", r["message"])

    def test_tooling_both_sides_of_the_bump_releases(self):
        commits = [tool(SHA1), pkg(SHA2), tool(SHA3, number=8)]
        seg = rc.segment("alma9", commits)
        self.assertEqual((seg["lead"], seg["trail"]), (SHA1, SHA2))
        r = judge(
            build=build(C, D),
            counterfactual=cf("match"),
            classification=PACKAGES_AND_TOOLING,
            tooling_commits=[commits[0], commits[2]],
            segment=seg,
            trail={"verdict": "match", "rebuild": build(C, D)},
        )
        self.assertVerdict(r, "release", None)

    def test_tooling_between_two_bumps_needs_the_label(self):
        commits = [pkg(SHA1), tool(SHA2), pkg(SHA3)]
        seg = rc.segment("alma9", commits)
        self.assertEqual((seg["lead"], seg["trail"]), (None, None))
        r = judge(
            build=build(C, D),
            counterfactual=cf("match"),
            classification=PACKAGES_AND_TOOLING,
            tooling_commits=[commits[1]],
            segment=seg,
        )
        self.assertVerdict(r, "held", "release-held")

    def test_labelled_pinned_tool_bump_isnt_held_by_parity(self):
        # A QEMU bump labelled image-change-expected: main's build and the
        # rebuild of the tag ran different QEMUs, from their own devbox.lock.
        r = judge(
            build=build(C, D, **nix("11.0")),
            counterfactual=cf("match", build(A, B, **nix("10.2"))),
            classification=TOOLING,
            tooling_commits=[tool(SHA1, [rc.LABEL])],
        )
        self.assertVerdict(r, "release", None)

    def test_ubuntu_tool_differing_still_holds(self):
        ubuntu = {"qemu": "QEMU 8.2", "qemu_path": "/usr/bin/qemu-system-x86_64"}
        r = judge(
            build=build(C, D, **nix("11.0")), counterfactual=cf("match", build(A, B, **ubuntu)), classification=PACKAGES
        )
        self.assertVerdict(r, "held", "release-held")


class SegmentTest(unittest.TestCase):
    def test_no_change_rebuilds_the_tag(self):
        self.assertEqual(rc.segment("alma9", [tool(SHA1)])["lead"], None)
        self.assertEqual(rc.segment("alma9", [])["trail"], None)

    def test_labelled_tooling_is_a_change(self):
        seg = rc.segment("alma9", [tool(SHA1, [rc.LABEL]), pkg(SHA2)])
        self.assertEqual((seg["lead"], seg["trail"]), (None, None))
        seg = rc.segment("alma9", [tool(SHA1), tool(SHA2, [rc.LABEL])])
        self.assertEqual(seg["lead"], SHA1)

    def test_a_commit_with_both_is_a_change(self):
        both = dict(tool(SHA2), input_images=["alma9"])
        seg = rc.segment("alma9", [tool(SHA1), both, tool(SHA3)])
        self.assertEqual((seg["lead"], seg["trail"]), (SHA1, SHA2))

    def test_lead_is_the_commit_just_before_the_first_change(self):
        neutral = {"sha": SHA2, "subject": "docs", "tooling_images": [], "input_images": [], "prs": []}
        seg = rc.segment("alma9", [tool(SHA1), neutral, pkg(SHA3)])
        self.assertEqual(seg["lead"], SHA2)
        self.assertEqual([c["sha"] for c in seg["lead_tooling"]], [SHA1])

    def test_another_images_change_isnt_this_ones(self):
        seg = rc.segment("alma9", [tool(SHA1), pkg(SHA2, ("alma10",))])
        self.assertEqual(seg["lead"], None)

    def test_rebuild_targets(self):
        commits = [tool(SHA1), pkg(SHA2), tool(SHA3)]
        self.assertEqual(
            rc.rebuild_targets(["alma9", "alma10"], commits, TAG),
            [
                {"image": "alma9", "ref": SHA1, "role": "lead"},
                {"image": "alma9", "ref": SHA2, "role": "trail"},
                {"image": "alma10", "ref": TAG, "role": "lead"},
            ],
        )

    def test_parity_drops_only_what_devbox_pins(self):
        a = dict(RUNNER, packer="1.14", **nix("10.2"))
        b = dict(RUNNER, packer="1.15", deb_xfsprogs="6.9", **nix("11.0"))
        self.assertEqual(rc.parity(a, b)["tools"], [("deb_xfsprogs", "missing", "6.9")])
        self.assertIsNone(rc.parity(None, b))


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
        self.assertEqual(rc.job_kind("Counterfactual / Rebuild alma10"), ("counterfactual", "alma10"))
        self.assertEqual(rc.job_kind("Counterfactual / Rebuild alma9 trail"), ("trail", "alma9"))
        self.assertEqual(rc.job_kind("Counterfactual / Find the release"), ("other", None))
        self.assertEqual(rc.job_kind("Triage"), ("other", None))

    def test_job_names_match_the_workflows(self):
        check = (ROOT / ".github" / "workflows" / "release-check.yml").read_text()
        rebuild = (ROOT / ".github" / "workflows" / "rebuild.yml").read_text()
        self.assertIn("name: Build ${{ matrix.image }}\n", check)
        self.assertIn("name: Rebuild ${{ matrix.job }}\n", rebuild)
        self.assertIn('job: (if .role == "lead" then .image else "\\(.image) trail" end)', rebuild)

    def test_runner_diff(self):
        self.assertIsNone(rc.runner_diff(None, RUNNER))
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

    def test_ledger_bracket_uses_each_commits_first_build(self):
        commits = [{"sha": SHA1}, {"sha": SHA2}, {"sha": "3" * 40}]

        def entry(sha: str, vhd: str, at: str) -> dict:
            return {"kind": "build", "image": "alma9", "commit": sha, "vhd_sha256": vhd, "recorded_at": at}

        # SHA1 matched when it landed and drifted on a later daily run.
        ledger = [entry(SHA1, A, "1"), entry(SHA1, C, "3"), entry("3" * 40, C, "4")]
        b = rc.ledger_bracket("alma9", A, commits, ledger)
        self.assertEqual((b["same_at"]["sha"], b["differs_at"]["sha"]), (SHA1, "3" * 40))
        self.assertIsNone(rc.ledger_bracket("alma9", A, commits, ledger[:1]))

    def test_read_counterfactual(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            self.assertEqual(rc.read_counterfactual(d, "alma9", build(A, B))["verdict"], "failed")
            snap = d / "rebuild-alma9" / "rebuild"
            (snap / "digest").mkdir(parents=True)
            (snap / "files.sha256").write_text(f"{A}  ./x.vhd\n")
            (snap / "digest" / "DIGEST").write_text(C + "\n")
            # The same bytes with another content digest is a match: the digest changed, not the image.
            self.assertEqual(rc.read_counterfactual(d, "alma9", build(A, B))["verdict"], "match")
            self.assertEqual(rc.read_counterfactual(d, "alma9", build(E, B))["verdict"], "differ")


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
        "shadow": True,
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
    """Issues and labels in memory, behind release-check.py's gh helpers."""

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
        self.assertTrue(issue["title"].startswith("[shadow] "))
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
        self.assertIn("found no drift", issue["comments"][0])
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

    def test_approval_in_shadow_mode_leaves_the_alert(self):
        gh = FakeGitHub()
        gh.run(result())
        gh.run(result(head=SHA2, message="other", outcome="approved", overridden=["drift"]))
        self.assertNotIn("Released past", "".join(gh.issues["drift"]["comments"]))

    def test_approval_when_live(self):
        gh = FakeGitHub()
        gh.run(result(shadow=False))
        approved = result(shadow=False, outcome="approved", message="Approved by hand (x)", overridden=["drift"])
        gh.run(approved)
        gh.run(approved)
        comments = gh.issues["drift"]["comments"]
        self.assertEqual(len(comments), 1)
        self.assertIn("Released past this by hand", comments[0])


class CliTest(unittest.TestCase):
    """differs, commits, decide and ledger-entries, end to end, on a scratch repository."""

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
        self.snapshots = self.dir / "snapshots"
        self.counterfactual = self.dir / "counterfactual"
        self.counterfactual.mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def snapshot(self, root: Path, vhd: str, content: str) -> None:
        (root / "digest").mkdir(parents=True, exist_ok=True)
        (root / "evidence").mkdir(exist_ok=True)
        (root / "files.sha256").write_text(f"{F}  ./SHA256SUMS\n{vhd}  ./x.vhd\n")
        (root / "digest" / "DIGEST").write_text(content + "\n")
        (root / "runner.txt").write_text("image_os: ubuntu26\nmkfs_xfs: 6.18\n")
        (root / "evidence" / "os-release").write_text('VERSION_ID="9.9"\n')

    def run_script(self, *args: str, ok: bool = True):
        p = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.repo.root), *args], capture_output=True, text=True
        )
        if not ok:
            return p
        if p.returncode != 0:
            raise AssertionError(p.stderr)
        return json.loads(p.stdout)

    def decide(self, head: str, rebuilt: list[str], *extra: str, ok: bool = True):
        classification = self.dir / "classification.json"
        classification.write_text(json.dumps(self.repo.classify(self.base_commit, head)))
        commits = self.dir / "commits.json"
        commits.write_text(json.dumps(self.run_script("commits", "--no-github", self.base_commit, head)))
        return self.run_script(
            "decide",
            *("--base-dir", str(self.base), "--base-tag", TAG, "--base-commit", self.base_commit),
            *("--head", head, "--classification", str(classification), "--commits", str(commits)),
            *("--snapshots", str(self.snapshots), "--counterfactual", str(self.counterfactual)),
            *("--counterfactual-images", json.dumps(rebuilt)),
            *extra,
            ok=ok,
        )

    def differs(self, head: str) -> list[str]:
        return self.run_script(
            "differs",
            *("--base-dir", str(self.base), "--base-tag", TAG, "--base-commit", self.base_commit, "--head", head),
            *("--snapshots", str(self.snapshots)),
        )["images"]

    def test_package_change_releases_alma9_only(self):
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        self.assertEqual(self.differs(head), ["alma9"])
        self.assertEqual(self.differs(self.base_commit), [])
        self.snapshot(self.counterfactual / "rebuild-alma9" / "rebuild", A, B)
        out = self.decide(head, ["alma9"], "--shadow", "--approve", "")
        self.assertEqual((out["outcome"], out["release"]), ("release", True))
        self.assertEqual([i["verdict"] for i in out["images"]], ["release", "same"])

    def test_tooling_then_package_releases_through_the_lead_rebuild(self):
        tooling = self.repo.commit({"build.sh": "#!/bin/bash\n# new\n"})
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        commits = self.dir / "commits.json"
        commits.write_text(json.dumps(self.run_script("commits", "--no-github", self.base_commit, head)))
        out = self.run_script(
            "differs",
            *("--base-dir", str(self.base), "--base-tag", TAG, "--base-commit", self.base_commit, "--head", head),
            *("--snapshots", str(self.snapshots), "--commits", str(commits)),
        )
        # alma10 is the release's: nothing to rebuild for it.
        self.assertEqual(out["targets"], [{"image": "alma9", "ref": tooling, "role": "lead"}])
        self.snapshot(self.counterfactual / "rebuild-alma9" / "rebuild", A, B)
        result = self.decide(head, ["alma9"])
        self.assertEqual([i["verdict"] for i in result["images"]], ["release", "same"])
        self.assertEqual(result["images"][0]["lead"], tooling)

    def test_readme_change_that_changes_an_image_is_drift(self):
        head = self.repo.commit({"README.md": "new\n"})
        self.snapshot(self.snapshots / "check-alma9", F, B)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        self.snapshot(self.counterfactual / "rebuild-alma9" / "rebuild", A, B)
        out = self.decide(head, ["alma9"])
        self.assertEqual((out["outcome"], out["alerts"]), ("drift", ["drift"]))
        self.assertIn("Suspect: `README.md` (Not an input)", out["images"][0]["details"])

    def test_broken_build_and_unfinished_rebuild(self):
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        failures = self.dir / "failures.json"
        broken = {"job": "Build alma10", "kind": "build", "image": "alma10", "step": "Build", "cause": None, "url": "u"}
        failures.write_text(json.dumps([broken]))
        out = self.decide(head, ["alma9"], "--failures", str(failures))
        self.assertEqual([i["verdict"] for i in out["images"]], ["held", "broken"])
        self.assertEqual((out["outcome"], out["clear"]), ("broken", []))

    def test_missing_snapshot_of_a_build_that_didnt_fail_is_the_checks_error(self):
        head = self.repo.commit({"README.md": "new\n"})
        self.snapshot(self.snapshots / "check-alma9", A, B)
        p = self.decide(head, [], ok=False)
        self.assertEqual(p.returncode, 2)
        self.assertIn("no snapshot of alma10", p.stderr)

    def test_rebuild_triage_didnt_ask_for_is_the_checks_error(self):
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        p = self.decide(head, [], ok=False)
        self.assertEqual(p.returncode, 2)
        self.assertIn("triage didn't ask", p.stderr)

    def test_bad_ledger_is_a_warning(self):
        head = self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm", "bash-5.2.rpm")
        self.snapshot(self.snapshots / "check-alma9", F, F)
        self.snapshot(self.snapshots / "check-alma10", C, D)
        self.snapshot(self.counterfactual / "rebuild-alma9" / "rebuild", A, B)
        ledger = self.dir / "ledger.jsonl"
        ledger.write_text("not json\n")
        out = self.decide(head, ["alma9"], "--ledger", str(ledger))
        self.assertEqual(out["outcome"], "release")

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


if __name__ == "__main__":
    unittest.main()
