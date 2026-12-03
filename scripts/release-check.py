#!/usr/bin/env python3
"""Decide what main's images mean for a release: the release check's logic.

The Release check workflow (.github/workflows/release-check.yml) builds each
image from main's head and compares it with the latest full release. This
script does everything after the builds:

  release-check.py differs --base-dir DIR --base-tag TAG --base-commit SHA --head SHA --snapshots DIR
                           [--commits FILE]
      The images the counterfactual has to rebuild: those whose build
      finished with a .vhd other than the release's, unless main's head is
      the release's own commit. Prints JSON {"images": [...], "targets":
      [...]}: targets are rebuild.yml's, each image's lead rebuild (the tag,
      or the commit before its first change) and its trail rebuild, if any
      (see segment).

  release-check.py commits [--no-github] BASE HEAD > commits.json
      Main's commits since the release (first parent, oldest first), each
      with the images whose Build tooling it changed and its pull requests'
      labels (GitHub's API, through gh). The label rule reads it.

  release-check.py failures --run-id ID > failures.json
      This run's failed jobs and steps, and the known causes their logs show
      (a locked RPM gone upstream, the ISO gone, no /dev/kvm). Through gh.

  release-check.py open-issue LABEL
      The number of the oldest open issue with the label, or nothing.

  release-check.py decide --base-dir DIR --base-tag TAG --base-commit SHA --head SHA
                          --classification FILE --commits FILE --snapshots DIR
                          --counterfactual DIR --counterfactual-images JSON
                          [--failures FILE] [--ledger FILE] [--drift-open N]
                          [--approve REASON] [--shadow] [--run-url URL]
                          [--summary FILE] > outcome.json
      The verdict for each image, the run's outcome, and the alerts to raise
      and to clear.

  release-check.py alert OUTCOME_JSON
      Opens, comments on, or clears the GitHub issues the outcome calls for:
      one open issue per label (drift, release-held, build-broken).

  release-check.py ledger-entries --snapshots DIR --commit SHA --run-url URL > entries.jsonl
      The image-digests ledger entries for this run's finished builds.

The verdict for one image, in order:

  broken   main's build of it failed: nothing to compare.
  same     its .vhd is byte for byte the release's: nothing to release.
  drift    it differs, and release/inputs.toml has no reviewed change to put
           it down to. Either main's head is the release's own commit (the
           same commit built twice gave two images), or nothing that can
           change this image changed since the tag (no input, another image's
           input, or only a lockfile's repository revisions). The rebuild of
           the tag then only narrows the cause: if it differs from what was
           published, the runner or upstream moved; if it matches, they
           didn't, and the suspect is a path the table misclassifies. Or the
           tag itself no longer rebuilds to its published bytes, while
           inputs did change: the environment moved under them.
  held     it differs, and a change in the repo may explain it, but not well
           enough to release on its own: the rebuild of the tag didn't
           finish, or used main's setup-build (changed since the tag) and
           differs, so nothing can be attributed; main's build and the
           rebuild ran with different runner tools (other than the ones the
           repo pins); Build tooling that no rebuild cleared changed without
           image-change-expected on its pull request (or no commit since the
           tag changed it, so the label can't be checked); or only the disk
           layout changed (the content digest is the release's), which
           releases only through labelled Build tooling.
  release  it differs because of a reviewed change that releases: Packages,
           Installer ISO, Image definition, or labelled Build tooling.

Build tooling is meant to leave the image as it is, and needs the label only
when it doesn't. Unlabelled Build tooling merged before an image's first
change since the release, or after its last, is checked by a rebuild rather
than the label (segment): the counterfactual then rebuilds the commit before
the first change instead of the tag, and the last change is rebuilt too, to
compare with main's build. A rebuild that gives the expected bytes clears
that tooling, on today's runner. If the lead rebuild differs, the tooling and
the runner can't be told apart: held.

The run's outcome is the strictest of its images': a broken build releases
nothing; drift holds everything (every release carries every image); held
images wait for a manual approval; and while a drift issue is open, an
explained change waits too ("waiting"). A manual run with --approve releases
whatever differs (accept-drift), unless a build broke.

Each image also says which alerts it checked: a broken build checks nothing,
and a drift found before the label rule doesn't check for a hold. An open
issue is told it cleared only when every image checked its label and none
raised it.

decide exits 0 once it has a verdict; the workflow decides what is red. In
shadow mode the outcome says what the check would do, and nothing is
released.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
LABEL = "image-change-expected"
SETUP_BUILD = ".github/actions/setup-build/"
ALERTS = {
    "drift": {
        "title": "Release check: drift",
        "color": "d93f0b",
        "description": "An image changed and the repo can't explain it",
    },
    "release-held": {
        "title": "Release check: release held",
        "color": "fbca04",
        "description": "An image changed, but it needs approval to release",
    },
    "build-broken": {
        "title": "Release check: build broken",
        "color": "b60205",
        "description": "The release check couldn't build main's images",
    },
}
ALL_CHECKED = frozenset(ALERTS)
FINGERPRINT = re.compile(r"<!-- release-check:fingerprint=([0-9a-z]+) -->")

# runner-info.sh's keys for the tools that write the disk (versions, and the
# *_path ones, whose /nix/store paths name the builds devbox.lock pins), and
# the runner image that ships them. The rest (cpu, cpus, kvm, kernel) vary
# from host to host within one runner image, even within one run, so they're
# context.
TOOL_KEYS = re.compile(r"^(image_os|image_version|qemu.*|mkfs_xfs.*|lvm.*|packer|deb_.*)$")
# The tools devbox.lock pins (setup-build installs them from /nix/store), by
# runner-info.sh key, and the *_path keys that say where each came from.
PINNED_PATHS = {
    "qemu": ("qemu_path", "qemu_img_path"),
    "xfsprogs": ("mkfs_xfs_path",),
    "lvm2": ("lvm_path",),
}
PINNED_TOOLS = {
    **{k: "qemu" for k in ("qemu", "qemu_img", "qemu_path", "qemu_img_path")},
    **{k: "xfsprogs" for k in ("mkfs_xfs", "mkfs_xfs_path")},
    **{k: "lvm2" for k in ("lvm", "lvm_path")},
}

# Causes a failed job's log can name, instead of a bare red X. Matched after
# dropping the lines that aren't the job's own output (see log_lines): the
# echoed scripts, which contain these strings as code, and the guest's
# serial console, whose disk isn't the runner's.
SIGNATURES = [
    (
        re.compile(r"GET \S+\.rpm: HTTP Error 404"),
        "A locked RPM is gone upstream (HTTP 404): EPEL deleted it, or a point release moved it to vault, and the "
        "Actions cache doesn't have it. Merge Renovate's lock PR, or run the RPM lock workflow",
    ),
    (
        re.compile(r"(?i)bad response code: 404|Error downloading.*\.iso"),
        "The installer ISO is gone (a point release moved it to vault): bump iso_url in the template",
    ),
    (
        re.compile(r"##\[error\]/dev/kvm isn't available"),
        "The runner had no /dev/kvm: a runner problem; the next run will likely pass",
    ),
    (
        re.compile(r"No space left on device"),
        "The runner ran out of disk",
    ),
]
SCRIPT_ECHO = "\x1b[36;1m"  # GitHub prints each run: script in this colour before running it
SERIAL = re.compile(r"^\S+ serial\| ")  # scripts/repro/watch-install.sh's copy of the guest console


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


release_inputs = load("release_inputs", HERE / "release-inputs.py")
release_json = load("release_json", HERE / "release-json.py")
release_ledger = load("release_ledger", HERE / "release-ledger.py")


def fail(msg: str) -> None:
    print(f"release-check: {msg}", file=sys.stderr)
    sys.exit(2)


def one_line(text: str | None) -> str:
    """Typed text as one line: it goes into annotations, issues and the summary."""
    return re.sub(r"\s+", " ", text or "").strip()


# Reading builds and releases


def read_snapshot(snapshot: Path) -> dict | None:
    """A build's .vhd SHA-256, content digest, runner and AlmaLinux version (scripts/repro/snapshot.sh).

    None when the snapshot isn't there or is incomplete: the build didn't finish.
    """
    sums = snapshot / "files.sha256"
    digest = snapshot / "digest" / "DIGEST"
    if not sums.is_file() or not digest.is_file():
        return None
    vhd = [line.split()[0] for line in sums.read_text().splitlines() if line.endswith(".vhd")]
    if len(vhd) != 1:
        fail(f"{sums} doesn't list exactly one .vhd")
    runner = snapshot / "runner.txt"
    os_release = snapshot / "evidence" / "os-release"
    m = re.search(r'^VERSION_ID="?([0-9]+\.[0-9]+)"?$', os_release.read_text(), re.M) if os_release.is_file() else None
    return {
        "vhd_sha256": vhd[0],
        "content_digest": digest.read_text().strip(),
        "runner": release_json.parse_runner(runner.read_text()) if runner.is_file() else None,
        # For the ledger entry.
        "almalinux": m.group(1) if m else None,
    }


def read_base(directory: Path, tag: str) -> dict[str, dict]:
    """The release's .vhd SHA-256, content digest and runner per image, from its assets."""
    out = {}
    for image, files in release_json.assets_by_image(str(directory), tag).items():
        if "sums" not in files or "digest" not in files:
            fail(f"{tag} has no .SHA256SUMS or .content-digest for {image}: it predates the content digest")
        sums = release_json.read_sums(files["sums"])
        vhd = [d for n, d in sums.items() if n.endswith(".vhd")]
        if len(vhd) != 1:
            fail(f"{files['sums']} doesn't have exactly one .vhd digest")
        runner = None
        if "evidence" in files:
            runner, _ = release_json.from_evidence(files["evidence"])
        out[image] = {
            "vhd_sha256": vhd[0],
            "content_digest": release_json.read_digest(files["digest"]),
            "runner": runner,
        }
    if not out:
        fail(f"no assets for {tag} in {directory}")
    return out


def needs_counterfactual(build: dict | None, base: dict, same_commit: bool) -> bool:
    """Whether the release's tag has to be rebuilt for this image. Triage and decide both ask this."""
    return build is not None and build["vhd_sha256"] != base["vhd_sha256"] and not same_commit


def read_counterfactual(directory: Path, image: str, base: dict) -> dict:
    """Today's rebuild of the release's tag, or of the lead commit (rebuild.yml's snapshot), against what the
    release published.

    snapshot.sh only completes for a finished build, so a missing snapshot is
    a rebuild that didn't finish.
    """
    return read_rebuild(directory / f"rebuild-{image}", base["vhd_sha256"])


def read_trail(directory: Path, image: str, build: dict) -> dict:
    """Today's rebuild of image's last change (the trail commit), against main's build of it."""
    return read_rebuild(directory / f"rebuild-{image}-trail", build["vhd_sha256"])


def read_rebuild(artifact: Path, vhd_sha256: str) -> dict:
    rebuild = read_snapshot(artifact / "rebuild")
    if rebuild is None:
        return {"verdict": "failed", "rebuild": None}
    return {"verdict": "match" if rebuild["vhd_sha256"] == vhd_sha256 else "differ", "rebuild": rebuild}


def runner_diff(a: dict | None, b: dict | None) -> dict | None:
    """The runner details that differ between two builds, split into tools and host; None if either wasn't recorded."""
    if a is None or b is None:
        return None
    diff = [(k, a.get(k, "missing"), b.get(k, "missing")) for k in dict.fromkeys([*a, *b]) if a.get(k) != b.get(k)]
    return {"tools": [d for d in diff if TOOL_KEYS.match(d[0])], "host": [d for d in diff if not TOOL_KEYS.match(d[0])]}


def parity(a: dict | None, b: dict | None) -> dict | None:
    """runner_diff for two builds of different commits in one run: less the tools the repo itself pins.

    Packer always comes from devbox.json, and a tool whose path is in
    /nix/store on both sides from devbox.lock. When those differ, a commit
    between the two changed the pin: Build tooling, which the label rule and
    the lead and trail rebuilds account for. What's left is the runner's.
    """
    diff = runner_diff(a, b)
    if diff is None:
        return None
    assert a is not None and b is not None

    def pinned(key: str) -> bool:
        if key == "packer":
            return True
        tool = PINNED_TOOLS.get(key)
        return tool is not None and all(
            r.get(p, "").startswith("/nix/store/") for r in (a, b) for p in PINNED_PATHS[tool]
        )

    return {"tools": [d for d in diff["tools"] if not pinned(d[0])], "host": diff["host"]}


def drift_kind(content_differs: bool, diff: dict | None) -> str:
    """The drift report's sub-class, from the runner tools only."""
    layout = "content differs" if content_differs else "layout only"
    if diff is None:
        return f"runner not recorded, {layout}"
    if diff["tools"]:
        return f"runner tools changed, {layout}"
    return f"no runner tool changed, {layout}: nondeterminism, a date dependency, or the host"


def describe_runner(diff: dict | None, a: str, b: str) -> tuple[list[str], list[str]]:
    """Report lines for a runner diff: (tool lines, host lines). Host lines are context, left out of fingerprints."""
    if diff is None:
        return [f"Can't compare runners: {a} or {b} wasn't recorded"], []
    tools = [f"Runner tool: {k} was {x} on {a}, {y} on {b}" for k, x, y in diff["tools"]]
    host = [f"Host: {k} was {x} on {a}, {y} on {b}" for k, x, y in diff["host"]]
    if not tools:
        tools = [f"No runner tool differs between {a} and {b}"]
    return tools, host


# Judging


def labelled(commit: dict) -> bool:
    return any(LABEL in p["labels"] for p in commit.get("prs") or [])


def describe_commit(c: dict) -> str:
    prs = c.get("prs")
    if prs:
        return ", ".join(f"#{p['number']}" for p in prs) + f" ({c['sha'][:12]})"
    return f"{c['sha'][:12]} ({c.get('subject', '')})"


def segment(image: str, commits: list[dict]) -> dict:
    """Where the counterfactual rebuilds image, from the commits since the release (oldest first).

    The commits that can explain a change ("changes") are those that touched
    one of image's release classes, and Build tooling labelled
    image-change-expected. Unlabelled Build tooling is meant to leave the
    image as it is, and Renovate lands it beside package bumps in any order,
    so a rebuild proves that where it can:

      lead   Unlabelled Build tooling before the first change: rebuild the
             commit just before that change, not the tag. If it still gives
             the release's bytes, that tooling is cleared, on today's runner.
      trail  Unlabelled Build tooling after the last change: also rebuild the
             last change. If it gives main's bytes, that tooling is cleared.

    Unlabelled Build tooling between two changes, or in a change's own
    commit, isn't split off: it needs the label. With no change at all, or no
    tooling around the changes, the tag alone is rebuilt.
    """

    def tooling(c: dict) -> bool:
        return image in c["tooling_images"] and image not in c.get("input_images", []) and not labelled(c)

    changes = [
        n
        for n, c in enumerate(commits)
        if image in c.get("input_images", []) or (image in c["tooling_images"] and labelled(c))
    ]
    out = {"lead": None, "lead_tooling": [], "trail": None, "trail_tooling": []}
    if not changes:
        return out
    first, last = changes[0], changes[-1]
    lead = [c for c in commits[:first] if tooling(c)]
    if lead:
        out["lead"], out["lead_tooling"] = commits[first - 1]["sha"], lead
    trail = [c for c in commits[last + 1 :] if tooling(c)]
    if trail:
        out["trail"], out["trail_tooling"] = commits[last]["sha"], trail
    return out


def rebuild_targets(images: list[str], commits: list[dict], tag: str) -> list[dict]:
    """rebuild.yml's targets for the images that differ: the lead rebuild of each, and its trail rebuild if any."""
    out = []
    for image in images:
        seg = segment(image, commits)
        out.append({"image": image, "ref": seg["lead"] or tag, "role": "lead"})
        if seg["trail"]:
            out.append({"image": image, "ref": seg["trail"], "role": "trail"})
    return out


def judge(
    image: str,
    *,
    tag: str,
    base: dict,
    build: dict | None,
    same_commit: bool,
    counterfactual: dict | None,
    classification: dict,
    all_classes: dict[str, dict],
    tooling_commits: list[dict],
    failures: list[dict],
    titles: dict[str, str],
    segment: dict | None = None,
    trail: dict | None = None,
) -> dict:
    """One image's verdict, with what it rests on.

    classification is this image's entry of release-inputs.py classify;
    all_classes every image's, for the suspects of an unexplained drift.
    counterfactual is read_counterfactual's, or None when it wasn't needed:
    the rebuild of segment's lead commit when it has one, else of the tag.
    trail is read_trail's, when segment has a trail commit.
    """
    segment = segment or {"lead": None, "lead_tooling": [], "trail": None, "trail_tooling": []}
    classes = classification["classes"]
    rule = classification["rule"]
    out = {
        "image": image,
        "verdict": None,
        "alert": None,
        "checked": [],
        "message": "",
        "details": [],
        "context": [],
        "base": {"vhd_sha256": base["vhd_sha256"], "content_digest": base["content_digest"]},
        "build": None if build is None else {k: build[k] for k in ("vhd_sha256", "content_digest")},
        "changed": None,
        "counterfactual": None if counterfactual is None else counterfactual["verdict"],
        "rebuild": None,
        "rule": rule,
        "classes": classes,
        "class_titles": ", ".join(titles.get(c, c) for c in classes) or "none",
        "drift_kind": None,
    }

    def verdict(v: str, alert: str | None, checked: frozenset | set, message: str) -> dict:
        out["verdict"] = v
        out["alert"] = alert
        out["checked"] = sorted(checked)
        out["message"] = message
        return out

    def runner_lines(diff: dict | None, a: str, b: str) -> None:
        tools, host = describe_runner(diff, a, b)
        out["details"] += tools
        out["context"] += host

    def causes(kind: str) -> list[str]:
        return [
            f["cause"] or f"step '{f['step']}' failed"
            for f in failures
            if f.get("image") == image and f["kind"] == kind
        ]

    if build is None:
        why = causes("build")
        out["details"] += why
        return verdict(
            "broken", "build-broken", set(), f"main's build of {image} failed" + (f": {why[0]}" if why else "")
        )

    vhd_differs = build["vhd_sha256"] != base["vhd_sha256"]
    content_differs = build["content_digest"] != base["content_digest"]
    out["changed"] = {"vhd": vhd_differs, "content": content_differs}
    if not vhd_differs:
        message = f"{image} is byte for byte the same as {tag}"
        if content_differs:
            message += " (its content digest isn't: the digest itself changed)"
        return verdict("same", None, ALL_CHECKED, message)
    what_differs = "content changed" if content_differs else "disk layout only: the content digest is the release's"

    if same_commit:
        diff = runner_diff(base["runner"], build["runner"])
        out["drift_kind"] = drift_kind(content_differs, diff)
        runner_lines(diff, "the release's build", "this build")
        return verdict(
            "drift",
            "drift",
            ALL_CHECKED,
            f"{image} differs from {tag} ({what_differs}), and main's head is {tag}'s own commit: "
            f"the same commit built twice gave two images ({out['drift_kind']})",
        )

    if counterfactual is None:
        raise ValueError(f"{image} differs from {tag}, but there's no counterfactual rebuild of it")
    rebuild = counterfactual["rebuild"]
    if rebuild is not None:
        out["rebuild"] = {k: rebuild[k] for k in ("vhd_sha256", "content_digest")}

    # Nothing that can change this image changed: drift, whatever the
    # rebuild of the tag says. The rebuild only narrows the cause.
    if rule == "drift":
        if classification.get("revision_only_lock_bump"):
            why = f"only repository revisions changed in {image}'s lockfile since {tag}, which mustn't change it"
        else:
            why = f"nothing that can change {image} changed since {tag}"
        if counterfactual["verdict"] == "match":
            out["drift_kind"] = "unexplained by release/inputs.toml"
            out["details"].append(
                f"Today's rebuild of {tag} still gives its published bytes, so the runner and upstream are cleared: "
                f"a change since {tag} that release/inputs.toml says can't change {image} did"
            )
            suspects = [
                f"`{p}` ({titles.get(c, c)})"
                for c, paths in classes.items()
                if c in ("not-input", "repo-revision")
                for p in paths
            ]
            suspects += [
                f"`{p}` ({titles.get(c, c)}, scoped to {other})"
                for other, oc in all_classes.items()
                if other != image
                for c, paths in oc["classes"].items()
                if c not in ("not-input", "repo-revision")
                for p in paths
            ]
            out["details"] += [f"Suspect: {s}" for s in dict.fromkeys(suspects)] or [
                "No path changed for any image: check the workflows' build settings"
            ]
        elif counterfactual["verdict"] == "differ":
            diff = runner_diff(base["runner"], rebuild["runner"])
            out["drift_kind"] = drift_kind(rebuild["content_digest"] != base["content_digest"], diff)
            runner_lines(diff, "the release's build", "today's rebuild")
        else:
            out["drift_kind"] = "cause not narrowed down"
            why_cf = causes("counterfactual")
            out["details"].append(
                f"Today's rebuild of {tag} didn't finish, so the cause can't be narrowed down"
                + (f": {why_cf[0]}" if why_cf else "")
            )
        return verdict("drift", "drift", ALL_CHECKED, f"{image} differs from {tag} ({what_differs}), but {why}")

    # From here a reviewed change may explain it, if the rebuild still gives
    # the release's bytes. That rebuild is the tag's, or with Build tooling
    # before the first change, the commit just before that change (segment).
    lead = segment["lead"]
    rebuilt = tag if lead is None else f"{lead[:12]}"
    if lead is not None:
        out["lead"] = lead
        out["details"].append(
            f"Rebuilt {lead[:12]}, the commit before {image}'s first change since {tag}, rather than {tag}: "
            f"it has the Build tooling of {', '.join(describe_commit(c) for c in segment['lead_tooling'])}"
        )
    setup_build = [p for paths in classes.values() for p in paths if p.startswith(SETUP_BUILD)]
    if counterfactual["verdict"] == "failed":
        why_cf = causes("counterfactual")
        out["details"] += why_cf
        return verdict(
            "held",
            "release-held",
            {"build-broken", "release-held"},
            f"{image} differs from {tag} ({what_differs}), but today's rebuild of {rebuilt} didn't finish, "
            "so the difference can't be attributed" + (f": {why_cf[0]}" if why_cf else ""),
        )
    if counterfactual["verdict"] == "differ":
        diff = runner_diff(base["runner"], rebuild["runner"])
        runner_lines(diff, "the release's build", "today's rebuild")
        if lead is not None:
            # Its tooling, or the runner and upstream: one rebuild can't say which.
            return verdict(
                "held",
                "release-held",
                {"build-broken", "release-held"},
                f"{image} differs from {tag} ({what_differs}), and so does today's rebuild of {rebuilt}, the "
                f"commit before its first change: either the Build tooling before it changed {image}, or the "
                "runner or upstream moved, so the difference can't be attributed",
            )
        if setup_build:
            out["details"].append(f"setup-build changed since {tag}: {', '.join(setup_build)}")
            return verdict(
                "held",
                "release-held",
                {"build-broken", "release-held"},
                f"{image} differs from {tag} ({what_differs}), and so does today's rebuild of {tag}, but that "
                f"rebuild used main's setup-build, which changed since {tag}, so the difference can't be attributed",
            )
        out["drift_kind"] = drift_kind(rebuild["content_digest"] != base["content_digest"], diff)
        return verdict(
            "drift",
            "drift",
            {"build-broken", "drift"},
            f"{image} differs from {tag} ({what_differs}), and so does today's rebuild of {tag} itself: "
            f"the runner or upstream moved ({out['drift_kind']})",
        )

    # The rebuild still gives the release's bytes on its runner. That clears
    # the runner main's build ran on only if the runner's own tools were the
    # same (the ones the repo pins are its Build tooling, judged below).
    proven = {c["sha"] for c in segment["lead_tooling"]}
    if lead is not None:
        out["details"].append(f"Today's rebuild of {rebuilt} still gives {tag}'s bytes: that Build tooling is cleared")
    diff = parity(build["runner"], rebuild["runner"])
    if diff is None or diff["tools"]:
        runner_lines(diff, "main's build", f"today's rebuild of {rebuilt}")
        return verdict(
            "held",
            "release-held",
            {"build-broken", "release-held"},
            f"{image} differs from {tag} ({what_differs}), but main's build and today's rebuild of {rebuilt} "
            "didn't run with the same runner tools, so the rebuild doesn't clear the runner",
        )

    # Build tooling after the last change: cleared if the last change, rebuilt
    # today, gives main's bytes.
    if segment["trail"] is not None:
        last = segment["trail"][:12]
        after = ", ".join(describe_commit(c) for c in segment["trail_tooling"])
        if trail is None or trail["verdict"] == "failed":
            why_cf = causes("trail")
            out["details"] += why_cf
            return verdict(
                "held",
                "release-held",
                {"build-broken", "release-held"},
                f"{image} differs from {tag} ({what_differs}), but today's rebuild of {last}, its last change, "
                f"didn't finish, so the Build tooling after it ({after}) can't be cleared"
                + (f": {why_cf[0]}" if why_cf else ""),
            )
        out["trail"] = {"commit": segment["trail"], "verdict": trail["verdict"]}
        diff = parity(build["runner"], trail["rebuild"]["runner"])
        if diff is None or diff["tools"]:
            runner_lines(diff, "main's build", f"today's rebuild of {last}")
            return verdict(
                "held",
                "release-held",
                {"build-broken", "release-held"},
                f"{image} differs from {tag} ({what_differs}), but main's build and today's rebuild of {last}, "
                "its last change, didn't run with the same runner tools, so the Build tooling after it can't be "
                "cleared",
            )
        if trail["verdict"] == "match":
            proven |= {c["sha"] for c in segment["trail_tooling"]}
            out["details"].append(
                f"Today's rebuild of {last}, {image}'s last change, gives main's bytes: the Build tooling after it "
                f"({after}) is cleared"
            )
        else:
            out["details"].append(
                f"Today's rebuild of {last}, {image}'s last change, doesn't give main's bytes: the Build tooling "
                f"after it ({after}) changed {image}"
            )

    remaining = [c for c in tooling_commits if c["sha"] not in proven]
    tooling_labelled = False
    if rule == "hold":
        if not tooling_commits:
            return verdict(
                "held",
                "release-held",
                ALL_CHECKED,
                f"{image} differs from {tag} ({what_differs}), and Build tooling changed since {tag}, but no commit "
                f"changed it for {image} on its own, so the {LABEL} label can't be checked",
            )
        unlabelled = [c for c in remaining if not labelled(c)]
        if unlabelled:
            out["unlabelled"] = [describe_commit(c) for c in unlabelled]
            for c in unlabelled:
                out["details"].append(f"{describe_commit(c)} changed Build tooling without the {LABEL} label")
            return verdict(
                "held",
                "release-held",
                ALL_CHECKED,
                f"{image} differs from {tag} ({what_differs}), and Build tooling changed without the {LABEL} label",
            )
        tooling_labelled = bool(remaining)
    # Cleared Build tooling isn't what explains the change.
    explained = ", ".join(titles.get(c, c) for c in classes if c != "tooling" or remaining) or out["class_titles"]
    if not content_differs and not tooling_labelled:
        # The layout alone moved, as a side effect. Only a labelled Build
        # tooling change releases a layout-only change.
        return verdict(
            "held",
            "release-held",
            ALL_CHECKED,
            f"{image} differs from {tag} in its disk layout only ({explained} changed): "
            "the same content isn't a release on its own",
        )
    message = f"{image} changed ({what_differs}): {explained}"
    if tooling_labelled:
        message += f", Build tooling labelled {LABEL}"
    return verdict("release", None, ALL_CHECKED, message)


def ledger_bracket(image: str, base_vhd: str, commits: list[dict], ledger: list[dict]) -> dict | None:
    """Where in main's commits since the release the ledger saw image leave the release's bytes.

    Each commit counts by its earliest build, made when it landed: a later
    rebuild of it (the daily run) may have drifted. Commits that were never
    built have no entry, so the change lies somewhere after "same_at" and up
    to "differs_at".
    """
    first: dict[str, dict] = {}
    for e in ledger:
        if e.get("kind") == "build" and e["image"] == image:
            prev = first.get(e["commit"])
            if prev is None or e["recorded_at"] < prev["recorded_at"]:
                first[e["commit"]] = e
    same_at = None
    for c in commits:
        e = first.get(c["sha"])
        if e is None:
            continue
        if e["vhd_sha256"] == base_vhd:
            same_at = c
        else:
            return {"same_at": same_at, "differs_at": c, "run_url": e.get("run_url")}
    return None


def decide(images: list[dict], *, drift_open: int | None, approve: str | None) -> dict:
    """The run's outcome from its images' verdicts."""
    raised = {i["alert"] for i in images if i["alert"]}
    changed = [i["image"] for i in images if i["verdict"] != "same"]
    released = [i["image"] for i in images if i["verdict"] == "release"]
    overridden: list[str] = []
    if "build-broken" in raised:
        outcome, release = "broken", False
        message = "A build failed, so nothing can be released"
    elif approve and changed:
        outcome, release = "approved", True
        message = f"Approved by hand ({approve}): releasing {', '.join(changed)} as built"
        overridden = sorted(raised)
    elif "drift" in raised:
        outcome, release = "drift", False
        message = "Drift: an image changed and the repo can't explain it. Nothing is released"
    elif "release-held" in raised:
        outcome, release = "held", False
        message = "Held: an image changed, but it needs approval to release"
    elif released and drift_open:
        outcome, release = "waiting", False
        message = f"Explained changes ({', '.join(released)}) wait while drift issue #{drift_open} is open"
    elif released:
        outcome, release = "release", True
        message = f"Release: {', '.join(released)} changed, through reviewed changes"
    else:
        outcome, release = "same", False
        message = "Every image is the release's: nothing to release"
    clear = [a for a in ALERTS if a not in raised and all(a in i["checked"] for i in images)]
    return {
        "outcome": outcome,
        "release": release,
        "message": message,
        "alerts": sorted(raised),
        "clear": clear,
        "overridden": overridden,
    }


# Reporting


def summary(result: dict) -> str:
    tag = result["base"]["tag"]
    mode = " (shadow mode: reports only, releases nothing)" if result["shadow"] else ""
    action = "would release" if result["shadow"] else "releases"
    lines = [
        f"## Release check{mode}",
        "",
        f"**{result['message']}.**" + (f" The release check {action}." if result["release"] else ""),
        "",
        f"Main's head `{result['head'][:12]}` against {tag} (`{result['base']['commit'][:12]}`).",
        "",
        "| Image | Verdict | `.vhd` | Content | Rebuild of the tag | Changed since the release |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for i in result["images"]:
        ch = i["changed"]
        vhd = "?" if ch is None else ("differs" if ch["vhd"] else "same")
        content = "?" if ch is None else ("differs" if ch["content"] else "same")
        cf = i["counterfactual"] or "not needed"
        if i.get("lead"):
            cf += f" (rebuilt `{i['lead'][:12]}`)"
        if i.get("trail"):
            cf += f"; last change `{i['trail']['commit'][:12]}`: {i['trail']['verdict']}"
        lines.append(f"| {i['image']} | **{i['verdict']}** | {vhd} | {content} | {cf} | {i['class_titles']} |")
    lines.append("")
    for i in result["images"]:
        lines.append(f"- {i['message']}.")
        lines += [f"  - {d}" for d in i["details"] + i["context"]]
        b = i.get("ledger")
        if b:
            where = f"First differed in the ledger at {describe_commit(b['differs_at'])}"
            if b["same_at"]:
                where += f", after {describe_commit(b['same_at'])} still matched {tag}"
            lines.append(f"  - {where}")
    if result["failures"]:
        lines += ["", "Other failed jobs:", ""]
        lines += [f"- {f['job']}: {f['cause'] or f['step']} ({f['url']})" for f in result["failures"]]
    if result["commits"]:
        lines += ["", f"Commits since {tag}:", ""]
        for c in result["commits"]:
            prs = c.get("prs")
            labels = ""
            if prs:
                names = sorted({n for p in prs for n in p["labels"]})
                labels = f" [{', '.join(names)}]" if names else ""
            tooling = f" (Build tooling: {', '.join(c['tooling_images'])})" if c["tooling_images"] else ""
            lines.append(f"- `{c['sha'][:12]}` {c['subject']}{labels}{tooling}")
    return "\n".join(lines) + "\n"


def alert_body(result: dict, label: str) -> tuple[str, str]:
    """The issue text for one alert, and its fingerprint.

    The fingerprint covers what a reader sees about the condition (each
    image's message and details), not what changes every run: the head, the
    run, the digests of main's build, or the host it ran on.
    """
    images = [i for i in result["images"] if i["alert"] == label]
    key = json.dumps([result["base"]["tag"], [(i["image"], i["message"], i["details"]) for i in images]])
    fingerprint = hashlib.sha256(key.encode()).hexdigest()[:16]
    lines = [
        f"Run: {result['run_url'] or 'unknown'}",
        f"Main's head `{result['head']}` against {result['base']['tag']}.",
        "",
    ]
    for i in images:
        lines.append(f"- {i['message']}.")
        lines += [f"  - {d}" for d in i["details"] + i["context"]]
    lines.append("")
    if label == "drift":
        lines.append(
            "Releases wait until this is closed. Fix the cause in a normal PR (for an unexplained drift, "
            "release/inputs.toml), or accept it: run the Release check by hand with an approve reason "
            "(accept-drift), which releases the current state with that reason."
        )
    elif label == "release-held":
        unlabelled = sorted({c for i in images for c in i.get("unlabelled", [])})
        if unlabelled:
            lines.append(
                f"If {', '.join(unlabelled)} was meant to change the image, label it {LABEL}: the next run "
                "reads the labels again."
            )
        lines.append("To release anyway, run the Release check by hand with an approve reason.")
    else:
        lines.append("Nothing is released until main's images build again.")
    if result["shadow"]:
        lines += ["", "_Shadow mode: the release check only reports; the existing release schedule still releases._"]
    lines += ["", f"<!-- release-check:fingerprint={fingerprint} -->"]
    return "\n".join(lines) + "\n", fingerprint


# GitHub, through gh


def gh(method: str, path: str, body: object = None) -> object:
    cmd = ["gh", "api", "--method", method, path]
    if body is not None:
        cmd += ["--input", "-"]
    p = subprocess.run(cmd, input=None if body is None else json.dumps(body), capture_output=True, text=True)
    if p.returncode != 0:
        raise RuntimeError(f"gh api {method} {path}: {p.stderr.strip() or p.stdout.strip()}")
    return json.loads(p.stdout) if p.stdout.strip() else None


def gh_exists(path: str) -> bool:
    """Whether a GET finds the resource: False on a 404, an error on anything else that fails."""
    p = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    if p.returncode == 0:
        return True
    if "HTTP 404" in p.stderr:
        return False
    raise RuntimeError(f"gh api {path}: {p.stderr.strip()}")


def gh_text(path: str) -> str:
    p = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else ""


def open_issue(repo: str, label: str) -> dict | None:
    """The oldest open issue with the label (pull requests excluded), or None."""
    found = gh("GET", f"repos/{repo}/issues?state=open&labels={label}&per_page=100&sort=created&direction=asc")
    issues = [i for i in found if "pull_request" not in i]
    return issues[0] if issues else None


def set_fingerprint(body: str | None, fingerprint: str) -> str:
    body = FINGERPRINT.sub("", body or "").rstrip()
    return f"{body}\n\n<!-- release-check:fingerprint={fingerprint} -->\n"


def comment(repo: str, issue: dict, text: str, fingerprint: str) -> None:
    gh("POST", f"repos/{repo}/issues/{issue['number']}/comments", {"body": text})
    gh("PATCH", f"repos/{repo}/issues/{issue['number']}", {"body": set_fingerprint(issue.get("body"), fingerprint)})


def alert(result: dict, repo: str) -> None:
    prefix = "[shadow] " if result["shadow"] else ""
    run = result["run_url"] or "unknown"
    for label, meta in ALERTS.items():
        if not gh_exists(f"repos/{repo}/labels/{label}"):
            gh(
                "POST",
                f"repos/{repo}/labels",
                {"name": label, "color": meta["color"], "description": meta["description"]},
            )
        issue = open_issue(repo, label)
        last = (FINGERPRINT.findall(issue.get("body") or "") or [None])[-1] if issue else None
        if label in result["overridden"] and not result["shadow"]:
            # An approval released past it. In shadow mode nothing was
            # released, so the alert stands and the next run raises it again.
            if issue is not None and last != "approved":
                comment(repo, issue, f"Released past this by hand in run {run}: {result['message']}.\n", "approved")
                print(f"{label}: approved on #{issue['number']}")
        elif label in result["alerts"]:
            body, fingerprint = alert_body(result, label)
            if issue is None:
                created = gh(
                    "POST", f"repos/{repo}/issues", {"title": prefix + meta["title"], "body": body, "labels": [label]}
                )
                print(f"{label}: opened #{created['number']}")
            elif last == fingerprint:
                print(f"{label}: #{issue['number']} already reports this")
            else:
                comment(repo, issue, body, fingerprint)
                print(f"{label}: commented on #{issue['number']}")
        elif label in result["clear"] and issue is not None and last not in ("cleared", "approved"):
            if label == "drift":
                text = f"Cleared: run {run} found no drift. Close this issue to let releases resume.\n"
            else:
                text = f"Cleared: run {run} found none of this. This issue can be closed.\n"
            comment(repo, issue, text, "cleared")
            print(f"{label}: cleared on #{issue['number']}")


def commits_since(repo: Path, base: str, head: str, github: str | None) -> list[dict]:
    table = release_inputs.Table.load(repo / "release" / "inputs.toml")
    out = release_inputs.git(
        repo, "rev-list", "--first-parent", "--reverse", "--format=%H%x00%P%x00%s", f"{base}..{head}"
    )
    commits = []
    for line in out.splitlines():
        if line.startswith("commit "):
            continue
        sha, parents, subject = line.split("\0", 2)
        parent = parents.split()[0]
        images = release_inputs.classify(table, repo, parent, sha)["images"]
        tooling = [i for i, r in images.items() if "tooling" in r["classes"]]
        # The images whose release classes (Packages, Installer ISO, Image
        # definition) it changed: what segment() splits the range at.
        inputs = [i for i, r in images.items() if any(table.classes[c]["rule"] == "release" for c in r["classes"])]
        prs = None
        if github:
            pulls = gh("GET", f"repos/{github}/commits/{sha}/pulls?per_page=100")
            prs = [
                {"number": p["number"], "labels": [lb["name"] for lb in p["labels"]]}
                for p in pulls
                if p.get("merged_at")
            ]
        commits.append({"sha": sha, "subject": subject, "tooling_images": tooling, "input_images": inputs, "prs": prs})
    return commits


def log_lines(log: str) -> str:
    """A job log without the echoed scripts and the guest's serial console."""
    return "\n".join(line for line in log.splitlines() if SCRIPT_ECHO not in line and not SERIAL.match(line))


def match_cause(log: str) -> str | None:
    text = log_lines(log)
    for regex, cause in SIGNATURES:
        if regex.search(text):
            return cause
    return None


# The job names in release-check.yml ("Build <image>") and rebuild.yml
# ("Rebuild <image>", called as "Counterfactual / Rebuild <image>").
BUILD_JOB = re.compile(r"^Build (alma[0-9]+)$")
REBUILD_JOB = re.compile(r"\bRebuild (alma[0-9]+)( trail)?$")


def job_kind(name: str) -> tuple[str, str | None]:
    if m := REBUILD_JOB.search(name):
        return "trail" if m.group(2) else "counterfactual", m.group(1)
    if m := BUILD_JOB.match(name):
        return "build", m.group(1)
    return "other", None


def run_failures(repo: str, run_id: str) -> list[dict]:
    jobs = gh("GET", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")["jobs"]
    out = []
    for job in jobs:
        if job.get("conclusion") not in ("failure", "timed_out"):
            continue
        kind, image = job_kind(job["name"])
        steps = [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"]
        out.append(
            {
                "job": job["name"],
                "kind": kind,
                "image": image,
                "step": steps[0] if steps else job.get("conclusion"),
                "cause": match_cause(gh_text(f"repos/{repo}/actions/jobs/{job['id']}/logs")),
                "url": job.get("html_url"),
            }
        )
    return out


# Main


def cmd_decide(args: argparse.Namespace) -> int:
    base = read_base(args.base_dir, args.base_tag)
    classification = json.loads(args.classification.read_text())["images"]
    commits = json.loads(args.commits.read_text())
    failures = json.loads(args.failures.read_text()) if args.failures and args.failures.is_file() else []
    rebuilt = json.loads(args.counterfactual_images)
    ledger: list[dict] = []
    if args.ledger:
        try:
            ledger = release_ledger.parse_ledger(args.ledger.read_text(), str(args.ledger))
        except SystemExit:
            print("::warning::The image-digests ledger doesn't parse; the report won't use it", file=sys.stderr)
    table = release_inputs.Table.load(args.repo / "release" / "inputs.toml")
    titles = {c: v["title"] for c, v in table.classes.items()}
    same_commit = args.head == args.base_commit
    approve = one_line(args.approve) or None

    images = []
    for image in table.images:
        if image not in base:
            fail(f"{args.base_tag} has no {image}: a new image needs a release first")
        build = read_snapshot(args.snapshots / f"check-{image}")
        if build is None and not any(f["kind"] == "build" and f.get("image") == image for f in failures):
            # The job didn't fail, so the snapshot is missing on the check's side.
            fail(f"no snapshot of {image}, though its build didn't fail: a download failed?")
        cf = trail = None
        seg = segment(image, commits)
        if needs_counterfactual(build, base[image], same_commit):
            if image not in rebuilt:
                fail(f"{image} needs a rebuild of {args.base_tag}, but triage didn't ask for one")
            cf = read_counterfactual(args.counterfactual, image, base[image])
            if seg["trail"]:
                trail = read_trail(args.counterfactual, image, build)
        result = judge(
            image,
            tag=args.base_tag,
            base=base[image],
            build=build,
            same_commit=same_commit,
            counterfactual=cf,
            classification=classification[image],
            all_classes=classification,
            tooling_commits=[c for c in commits if image in c["tooling_images"]],
            failures=failures,
            titles=titles,
            segment=seg,
            trail=trail,
        )
        if result["verdict"] not in ("same", "broken"):
            result["ledger"] = ledger_bracket(image, base[image]["vhd_sha256"], commits, ledger)
        images.append(result)

    run = decide(images, drift_open=args.drift_open, approve=approve)
    result = {
        "schema": 1,
        "shadow": args.shadow,
        "base": {"tag": args.base_tag, "commit": args.base_commit},
        "head": args.head,
        "run_url": args.run_url,
        **run,
        "images": images,
        "commits": commits,
        "failures": [f for f in failures if f["kind"] == "other"],
    }
    text = summary(result)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(text)
    print(text, file=sys.stderr)
    json.dump(result, sys.stdout, indent=2)
    print()
    return 0


def ledger_entries(snapshots: Path, commit: str, run_url: str) -> list[dict]:
    entries = []
    for snapshot in sorted(snapshots.glob("check-*")):
        build = read_snapshot(snapshot)
        if build is None:
            continue
        entries.append(
            release_ledger.make_entry(
                commit=commit,
                image=snapshot.name.removeprefix("check-"),
                vhd_sha256=build["vhd_sha256"],
                content_digest=build["content_digest"],
                source="check",
                almalinux=build["almalinux"],
                run_url=run_url,
                runner=build["runner"],
            )
        )
    return entries


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", type=Path, default=Path.cwd(), help="a path in the repository (default: .)")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("differs")
    d.add_argument("--base-dir", type=Path, required=True)
    d.add_argument("--base-tag", required=True)
    d.add_argument("--base-commit", required=True)
    d.add_argument("--head", required=True)
    d.add_argument("--snapshots", type=Path, required=True)
    d.add_argument("--commits", type=Path, help="release-check.py commits BASE HEAD, for the lead and trail rebuilds")

    c = sub.add_parser("commits")
    c.add_argument("--no-github", action="store_true", help="don't look up pull requests")
    c.add_argument("base")
    c.add_argument("head")

    f = sub.add_parser("failures")
    f.add_argument("--run-id", required=True)

    o = sub.add_parser("open-issue")
    o.add_argument("label", choices=list(ALERTS))

    x = sub.add_parser("decide")
    x.add_argument("--base-dir", type=Path, required=True, help="the release's .SHA256SUMS, .content-digest, evidence")
    x.add_argument("--base-tag", required=True)
    x.add_argument("--base-commit", required=True)
    x.add_argument("--head", required=True)
    x.add_argument("--classification", type=Path, required=True, help="release-inputs.py classify BASE HEAD")
    x.add_argument("--commits", type=Path, required=True, help="release-check.py commits BASE HEAD")
    x.add_argument("--snapshots", type=Path, required=True, help="directory with check-<image> snapshots")
    x.add_argument("--counterfactual", type=Path, required=True, help="directory with rebuild-<image> snapshots")
    x.add_argument("--counterfactual-images", required=True, help="JSON list: the images triage had rebuilt")
    x.add_argument("--failures", type=Path, help="release-check.py failures")
    x.add_argument("--ledger", type=Path, help="ledger.jsonl, to say where an image first differed")
    x.add_argument("--drift-open", type=int, help="the number of an open drift issue")
    x.add_argument("--approve", help="release whatever differs, with this reason (accept-drift)")
    x.add_argument("--shadow", action="store_true")
    x.add_argument("--run-url")
    x.add_argument("--summary", type=Path, help="append the Markdown summary to this file")

    a = sub.add_parser("alert")
    a.add_argument("outcome", type=Path)

    e = sub.add_parser("ledger-entries")
    e.add_argument("--snapshots", type=Path, required=True)
    e.add_argument("--commit", required=True)
    e.add_argument("--run-url", required=True)

    args = p.parse_args()
    repo = os.environ.get("GH_REPO", "")
    if args.cmd in ("differs", "commits", "decide"):
        args.repo = Path(release_inputs.git(args.repo, "rev-parse", "--show-toplevel").strip())

    if args.cmd == "differs":
        base = read_base(args.base_dir, args.base_tag)
        table = release_inputs.Table.load(args.repo / "release" / "inputs.toml")
        same_commit = args.head == args.base_commit
        out = [
            i
            for i in table.images
            if i in base and needs_counterfactual(read_snapshot(args.snapshots / f"check-{i}"), base[i], same_commit)
        ]
        commits = json.loads(args.commits.read_text()) if args.commits else []
        targets = rebuild_targets(out, commits, args.base_tag)
        json.dump({"images": out, "targets": targets}, sys.stdout)
        print()
    elif args.cmd == "commits":
        github = None if args.no_github else (repo or fail("set GH_REPO, or pass --no-github"))
        json.dump(commits_since(args.repo, args.base, args.head, github), sys.stdout, indent=2)
        print()
    elif args.cmd == "failures":
        json.dump(run_failures(repo or fail("set GH_REPO"), args.run_id), sys.stdout, indent=2)
        print()
    elif args.cmd == "open-issue":
        issue = open_issue(repo or fail("set GH_REPO"), args.label)
        if issue:
            print(issue["number"])
    elif args.cmd == "decide":
        return cmd_decide(args)
    elif args.cmd == "ledger-entries":
        sys.stdout.write(release_ledger.dump(ledger_entries(args.snapshots, args.commit, args.run_url)))
    else:
        alert(json.loads(args.outcome.read_text()), repo or fail("set GH_REPO"))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, ValueError, subprocess.CalledProcessError) as e:
        fail(
            str(e)
            if not isinstance(e, subprocess.CalledProcessError)
            else f"{' '.join(e.cmd)} failed: {e.stderr.strip()}"
        )
