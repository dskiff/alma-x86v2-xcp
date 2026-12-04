#!/usr/bin/env python3
"""Decide what main's images mean for a release: the release check's logic.

The Release check workflow (.github/workflows/release-check.yml) builds each
image from main's head and compares it with the latest full release. This
script does everything after the builds:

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
                          --commits FILE --snapshots DIR [--ledger FILE]
                          [--release-rebuild DIR] [--failures FILE] [--drift-open N]
                          [--approve REASON] [--shadow] [--run-url URL]
                          [--summary FILE] > outcome.json
      The verdict for each image, the run's outcome, and the alerts to raise
      and to clear.

  release-check.py alert OUTCOME_JSON
      Opens, comments on, or clears the GitHub issues the outcome calls for:
      one open issue per label (drift, release-held, build-broken).

  release-check.py ledger-entries --snapshots DIR --commit SHA --run-url URL > entries.jsonl
      The image-digests ledger entries for this run's finished builds.

An image's change is attributed commit by commit, from the image-digests
ledger: every push to main builds the images and records them there. The
image's path from the release to main's head runs through each commit's first
build (the one made when it landed), so each step between two builds is one
commit, or a few where a push run was replaced and left a gap. A step whose
.vhd didn't change needs nothing: whatever its commits did, Build tooling
included, left the image as it was. A step that changed it is explained by
its commits' classes (release/inputs.toml):

  release  Packages, Installer ISO or Image definition changed there, or Build
           tooling labelled image-change-expected, and any Build tooling there
           is labelled.
  held     Build tooling changed there without the label; only the disk layout
           changed (the content digest didn't) and no labelled Build tooling
           explains it; or the two builds' runners had different disk tools
           of their own (not the ones devbox pins, which are Build tooling).
  drift    nothing that can change the image changed there.

Nothing is rebuilt on a push: two builds of one commit are kept identical by
the Reproducibility workflow, so a build from minutes before stands. Drift is
the daily run's to catch: it rebuilds the release's tag (--release-rebuild),
and main's head, built again, has to match its first build.

The verdict for one image, in order:

  broken   main's build of it failed: nothing to compare.
  drift    today's rebuild of the release (daily) doesn't give its published
           bytes or didn't finish; main's head built again isn't its first
           build (or main's head is the release's commit and isn't its
           bytes); or a step changed it with nothing that can change it.
  same     its .vhd is byte for byte the release's: nothing to release.
  held     a step is held (above).
  release  it differs, and every step that changed it releases.

The run's outcome is the strictest of its images': a broken build releases
nothing; drift holds everything (every release carries every image); held
images wait for a manual approval; and while a drift issue is open, an
explained change waits too ("waiting"). A manual run with --approve releases
whatever differs (accept-drift), unless a build broke.

Each image also says which alerts it checked: a broken build checks nothing,
and a drift found before the label rule doesn't check for a hold. An open
issue is told it cleared only when every image checked its label and none
raised it. Only the daily run checks drift: a push run doesn't rebuild the
release, so it can't say a drift issue cleared.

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
# The tools devbox.lock pins (setup-build installs them from /nix/store): the
# runner-info.sh keys of each, the *_path keys that say where it came from,
# and Ubuntu's packages of it.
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
PINNED_DEBS = {
    "qemu": ("deb_qemu_system_x86", "deb_qemu_utils"),
    "xfsprogs": ("deb_xfsprogs",),
    "lvm2": ("deb_lvm2",),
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
# How many differing paths a drift report lists per filesystem; the rebuild's
# artifact has compare.py's full report.
MAX_PATHS = 15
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


def read_release_rebuild(directory: Path, image: str, base: dict) -> dict:
    """The daily run's rebuild of the release's tag (rebuild.yml's snapshot), against what the release published.

    snapshot.sh only completes for a finished build, so a missing snapshot is
    a rebuild that didn't finish.
    """
    rebuild = read_snapshot(directory / f"rebuild-{image}" / "rebuild")
    if rebuild is None:
        return {"verdict": "failed", "rebuild": None}
    if rebuild["vhd_sha256"] == base["vhd_sha256"]:
        return {"verdict": "match", "rebuild": rebuild}
    return {
        "verdict": "differ",
        "rebuild": rebuild,
        "differences": content_differences(
            directory / f"rebuild-{image}" / "release", directory / f"rebuild-{image}" / "rebuild"
        ),
    }


def digest_sums(snapshot: Path) -> dict[str, str]:
    """A snapshot's content digest parts (digest/SHA256SUMS) as {name: sha256}."""
    path = snapshot / "digest" / "SHA256SUMS"
    if not path.is_file():
        return {}
    return {name: h for h, name in (line.split(maxsplit=1) for line in path.read_text().splitlines() if line.strip())}


def manifest(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    return {e["path"]: e for e in (json.loads(line) for line in path.read_text().splitlines() if line.strip())}


def content_differences(a: Path, b: Path) -> dict:
    """Where two snapshots' contents differ, as scripts/repro/compare.py reports it, in brief.

    parts: the content digest's parts (layout files and filesystem
    manifests) that differ, which say where the drift is and stay the same
    from one day's rebuild to the next. paths: per filesystem, the paths
    only on one side or whose content or metadata differ, mtime aside, and
    how many differ in mtime only. Empty when either side has no digest.
    """
    sa, sb = digest_sums(a), digest_sums(b)
    if not sa or not sb:
        return {"parts": [], "paths": []}
    parts = sorted(n for n in set(sa) | set(sb) if sa.get(n) != sb.get(n))
    paths = []
    for part in parts:
        if not part.startswith("manifest/"):
            continue
        ma, mb = manifest(a / "digest" / part), manifest(b / "digest" / part)
        fs = part.removeprefix("manifest/")
        changed = [f"`{p}` only in the release" for p in sorted(set(ma) - set(mb))]
        changed += [f"`{p}` only in the rebuild" for p in sorted(set(mb) - set(ma))]
        mtime_only = 0
        for p in sorted(set(ma) & set(mb)):
            fields = sorted(k for k in set(ma[p]) | set(mb[p]) if ma[p].get(k) != mb[p].get(k))
            if fields == ["mtime"]:
                mtime_only += 1
            elif fields:
                changed.append(f"`{p}` ({', '.join(k for k in fields if k != 'mtime')})")
        line = f"{fs}: {len(changed)} path(s) differ"
        if changed:
            shown = changed[:MAX_PATHS]
            line += (
                ": "
                + "; ".join(shown)
                + (f"; and {len(changed) - len(shown)} more" if len(changed) > len(shown) else "")
            )
        if mtime_only:
            line += f"; {mtime_only} in mtime only"
        paths.append(line)
    return {"parts": parts, "paths": paths}


def runner_diff(a: dict | None, b: dict | None) -> dict | None:
    """The runner details that differ between two builds, split into tools and host; None if either wasn't recorded."""
    if a is None or b is None:
        return None
    diff = [(k, a.get(k, "missing"), b.get(k, "missing")) for k in dict.fromkeys([*a, *b]) if a.get(k) != b.get(k)]
    return {"tools": [d for d in diff if TOOL_KEYS.match(d[0])], "host": [d for d in diff if not TOOL_KEYS.match(d[0])]}


def disk_tools_moved(a: dict | None, b: dict | None) -> list[tuple[str, str, str]] | None:
    """The runner's own tools that write the disk and differ between two builds; None if either wasn't recorded.

    Packer comes from devbox.json, and a tool whose path is in /nix/store on
    both sides from devbox.lock: when those differ, a commit changed the pin,
    which is Build tooling, judged by its class. Ubuntu's package versions
    and the runner image matter only for a tool that still comes from Ubuntu.
    """
    diff = runner_diff(a, b)
    if diff is None:
        return None
    assert a is not None and b is not None
    nix = {
        tool
        for tool, paths in PINNED_PATHS.items()
        if all(r.get(p, "").startswith("/nix/store/") for r in (a, b) for p in paths)
    }

    def ignored(key: str) -> bool:
        if key == "packer":
            return True
        if key in ("image_os", "image_version"):
            return nix == set(PINNED_PATHS)
        tool = PINNED_TOOLS.get(key) or next((t for t, debs in PINNED_DEBS.items() if key in debs), None)
        return tool in nix

    return [d for d in diff["tools"] if not ignored(d[0])]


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


def first_builds(ledger: list[dict], image: str) -> dict[str, dict]:
    """Each commit's earliest build of image in the ledger: the one made when it landed.

    A later build of the same commit (the daily run) may have drifted, so it
    doesn't stand for the commit.
    """
    first: dict[str, dict] = {}
    for e in ledger:
        if e.get("kind") == "build" and e["image"] == image:
            prev = first.get(e["commit"])
            if prev is None or e["recorded_at"] < prev["recorded_at"]:
                first[e["commit"]] = e
    return first


def steps(tag: str, base: dict, build: dict, commits: list[dict], first: dict[str, dict]) -> list[dict]:
    """The image's path from the release to main's head, through the builds the ledger has.

    Each step runs from one known build to the next: the release's, each
    commit's first build in the ledger, and main's build in this run. Its
    commits are those after the first build's commit, up to and including the
    second's: one, when every commit was built, or several where the ledger
    has a gap (a push run that was replaced).
    """
    points = [{"name": tag, "index": -1, **base}]
    for n, c in enumerate(commits[:-1]):
        e = first.get(c["sha"])
        if e is not None:
            points.append(
                {
                    "name": c["sha"][:12],
                    "index": n,
                    "vhd_sha256": e["vhd_sha256"],
                    "content_digest": e["content_digest"],
                    "runner": e.get("runner"),
                }
            )
    points.append({"name": f"main's head ({commits[-1]['sha'][:12]})", "index": len(commits) - 1, **build})
    return [
        {"from": a, "to": b, "commits": commits[a["index"] + 1 : b["index"] + 1]} for a, b in zip(points, points[1:])
    ]


def judge_step(image: str, step: dict, *, rules: dict[str, str], titles: dict[str, str]) -> dict:
    """What one step that changed image's .vhd means: release, held or drift, and why."""
    a, b, commits = step["from"], step["to"], step["commits"]
    which = commits[0]["sha"][:12] if len(commits) == 1 else f"{len(commits)} commits after {a['name']}"
    content = b["content_digest"] != a["content_digest"]
    what = "content changed" if content else "disk layout only"
    head = f"{image} changed at {which} ({what})"
    out = {
        "from": a["name"],
        "to": b["name"],
        "commits": [c["sha"] for c in commits],
        "content": content,
        "classes": [],
        "details": [],
        "unlabelled": [],
        "explains": [],
    }

    def result(verdict: str, message: str) -> dict:
        out["verdict"] = verdict
        out["message"] = message
        return out

    classes: dict[str, list[str]] = {}
    for c in commits:
        for cls, paths in (c.get("classes") or {}).get(image, {}).items():
            classes.setdefault(cls, []).extend(p for p in paths if p not in classes.get(cls, []))
    out["classes"] = [titles.get(c, c) for c in classes]
    tooling = [c for c in commits if "tooling" in (c.get("classes") or {}).get(image, {})]
    inputs = [c for c in classes if rules.get(c) == "release"]

    moved = disk_tools_moved(a["runner"], b["runner"])
    if moved:
        out["details"] += [f"Runner tool: {k} was {x} on {a['name']}, {y} on {b['name']}" for k, x, y in moved]
        return result(
            "held",
            f"{head}, but its build and {a['name']}'s ran with different runner tools, so it can't be attributed",
        )
    if not inputs and not tooling:
        out["details"] += [f"Suspect: `{p}` ({titles.get(c, c)})" for c, paths in classes.items() for p in paths] or [
            "No path that goes into it changed: check the workflows' build settings"
        ]
        return result("drift", f"{head}, but nothing that can change {image} changed there")
    unlabelled = [c for c in tooling if not labelled(c)]
    if unlabelled:
        out["unlabelled"] = [describe_commit(c) for c in unlabelled]
        out["details"] += [f"{describe_commit(c)} changed Build tooling without the {LABEL} label" for c in unlabelled]
        return result("held", f"{head}, and Build tooling changed there without the {LABEL} label")
    if not content and not tooling:
        return result("held", f"{head}: the same content isn't a release on its own")
    out["explains"] = [titles.get(c, c) for c in inputs] + ([f"Build tooling labelled {LABEL}"] if tooling else [])
    return result("release", f"{head}: {', '.join(out['explains'])}")


def judge(
    image: str,
    *,
    tag: str,
    base: dict,
    build: dict | None,
    same_commit: bool,
    commits: list[dict],
    ledger: list[dict],
    release_rebuild: dict | None,
    failures: list[dict],
    rules: dict[str, str],
    titles: dict[str, str],
) -> dict:
    """One image's verdict, with what it rests on.

    commits are main's since the release, oldest first, each with its classes
    per image (commits_since); ledger the image-digests ledger's entries.
    release_rebuild is read_release_rebuild's on the daily run, else None.
    """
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
        "release_rebuild": None if release_rebuild is None else release_rebuild["verdict"],
        "steps": [],
        "drift_kind": None,
    }

    def verdict(v: str, alert: str | None, checked: frozenset | set, message: str) -> dict:
        out["verdict"] = v
        out["alert"] = alert
        # Without today's rebuild of the release (a push run), drift isn't
        # ruled out: an open drift issue may be the rebuild's, and only a
        # daily run can say it cleared.
        if release_rebuild is None and alert != "drift":
            checked = set(checked) - {"drift"}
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
    what_differs = "content changed" if content_differs else "disk layout only: the content digest is the release's"

    # Drift: the release no longer rebuilds to its bytes (the daily run), or
    # a commit built again gave another image.
    if release_rebuild is not None and release_rebuild["verdict"] != "match":
        rebuild = release_rebuild["rebuild"]
        if rebuild is None:
            why = causes("rebuild")
            out["drift_kind"] = "the release no longer rebuilds"
            out["details"] += why
            message = f"today's rebuild of {tag} didn't finish" + (f": {why[0]}" if why else "")
        else:
            diff = runner_diff(base["runner"], rebuild["runner"])
            out["drift_kind"] = drift_kind(rebuild["content_digest"] != base["content_digest"], diff)
            # What differs: the digest's parts are the fingerprint's (they say
            # where, and stay put from day to day); the paths and digests are
            # context, which can move between two rebuilds of one drift.
            found = release_rebuild.get("differences") or {"parts": [], "paths": []}
            if found["parts"]:
                out["details"].append(f"Content digest parts that differ: {', '.join(found['parts'])}")
            elif rebuild["content_digest"] == base["content_digest"]:
                out["details"].append("Same content digest: only the disk's layout (the .vhd's bytes) differs")
            out["context"] += [f"Differing in {p}" for p in found["paths"]]
            out["context"].append(
                f".vhd SHA-256: published {base['vhd_sha256']}, rebuilt {rebuild['vhd_sha256']}; content digest: "
                f"published {base['content_digest']}, rebuilt {rebuild['content_digest']}"
            )
            runner_lines(diff, "the release's build", "today's rebuild")
            message = f"today's rebuild of {tag} doesn't give its published bytes: the runner or upstream moved"
        return verdict("drift", "drift", {"build-broken", "drift"}, f"{image}: {message} ({out['drift_kind']})")
    head = commits[-1]["sha"] if commits else None
    earlier = first_builds(ledger, image).get(head) if head else None
    if same_commit or (earlier is not None and earlier["vhd_sha256"] != build["vhd_sha256"]):
        ref = base if same_commit else earlier
        name = f"{tag}'s build" if same_commit else "its first build"
        diff = runner_diff(ref["runner"] if same_commit else earlier.get("runner"), build["runner"])
        out["drift_kind"] = drift_kind(ref["content_digest"] != build["content_digest"], diff)
        runner_lines(diff, name, "this build")
        return verdict(
            "drift",
            "drift",
            ALL_CHECKED,
            f"{image} built from main's head again differs from {name}: "
            f"the same commit built twice gave two images ({out['drift_kind']})",
        )
    if release_rebuild is not None:
        out["context"].append(f"Today's rebuild of {tag} still gives its published bytes")
    if not vhd_differs:
        message = f"{image} is byte for byte the same as {tag}"
        if content_differs:
            message += " (its content digest isn't: the digest itself changed)"
        return verdict("same", None, ALL_CHECKED, message)

    # Each step where the image changed, between the builds the ledger has.
    judged = [
        judge_step(image, s, rules=rules, titles=titles)
        for s in steps(tag, base, build, commits, first_builds(ledger, image))
        if s["to"]["vhd_sha256"] != s["from"]["vhd_sha256"]
    ]
    out["steps"] = judged
    out["unlabelled"] = [u for s in judged for u in s["unlabelled"]]
    for s in judged:
        out["details"] += [f"{s['message']}"] + [f"{d}" for d in s["details"]]
    for v, alert in (("drift", "drift"), ("held", "release-held")):
        bad = [s for s in judged if s["verdict"] == v]
        if bad:
            if v == "drift":
                out["drift_kind"] = "unexplained by release/inputs.toml"
            return verdict(v, alert, ALL_CHECKED, f"{image} differs from {tag} ({what_differs}): {bad[0]['message']}")
    if not judged:
        # Main's head is the release's bytes after all through every step, so
        # some step must have changed it: unreachable unless the ledger lies.
        return verdict("held", "release-held", ALL_CHECKED, f"{image} differs from {tag}, but no step changed it")
    explained = ", ".join(dict.fromkeys(c for s in judged for c in s["explains"]))
    return verdict("release", None, ALL_CHECKED, f"{image} changed ({what_differs}): {explained}")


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
        "| Image | Verdict | `.vhd` | Content | Rebuild of the tag | Changed at |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for i in result["images"]:
        ch = i["changed"]
        vhd = "?" if ch is None else ("differs" if ch["vhd"] else "same")
        content = "?" if ch is None else ("differs" if ch["content"] else "same")
        cf = i["release_rebuild"] or "not today"
        at = ", ".join(f"`{s['to']}` ({s['verdict']})" for s in i["steps"]) or "-"
        lines.append(f"| {i['image']} | **{i['verdict']}** | {vhd} | {content} | {cf} | {at} |")
    lines.append("")
    for i in result["images"]:
        lines.append(f"- {i['message']}.")
        lines += [f"  - {d}" for d in i["details"] + i["context"]]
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
            tooling = f" (Build tooling: {', '.join(c['tooling_images'])})" if c.get("tooling_images") else ""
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
                text = (
                    f"Cleared: run {run} rebuilt {result['base']['tag']} to its published bytes and found no "
                    "other drift. Close this issue to let releases resume.\n"
                )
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
        classes = {i: r["classes"] for i, r in images.items() if r["classes"]}
        prs = None
        if github:
            pulls = gh("GET", f"repos/{github}/commits/{sha}/pulls?per_page=100")
            prs = [
                {"number": p["number"], "labels": [lb["name"] for lb in p["labels"]]}
                for p in pulls
                if p.get("merged_at")
            ]
        commits.append({"sha": sha, "subject": subject, "tooling_images": tooling, "classes": classes, "prs": prs})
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
# ("Rebuild <image>", called as "Rebuild the release / Rebuild <image>").
BUILD_JOB = re.compile(r"^Build (alma[0-9]+)$")
REBUILD_JOB = re.compile(r"\bRebuild (alma[0-9]+)$")


def job_kind(name: str) -> tuple[str, str | None]:
    if m := REBUILD_JOB.search(name):
        return "rebuild", m.group(1)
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
    commits = json.loads(args.commits.read_text())
    failures = json.loads(args.failures.read_text()) if args.failures and args.failures.is_file() else []
    ledger: list[dict] = []
    if args.ledger:
        try:
            ledger = release_ledger.parse_ledger(args.ledger.read_text(), str(args.ledger))
        except SystemExit:
            print(
                "::warning::The image-digests ledger doesn't parse; every change since the release is judged as one",
                file=sys.stderr,
            )
    table = release_inputs.Table.load(args.repo / "release" / "inputs.toml")
    titles = {c: v["title"] for c, v in table.classes.items()}
    rules = {c: v["rule"] for c, v in table.classes.items()}
    same_commit = args.head == args.base_commit
    if not same_commit and (not commits or commits[-1]["sha"] != args.head):
        fail(f"the commits since {args.base_tag} don't end at {args.head}")
    approve = one_line(args.approve) or None

    images = []
    for image in table.images:
        if image not in base:
            fail(f"{args.base_tag} has no {image}: a new image needs a release first")
        build = read_snapshot(args.snapshots / f"check-{image}")
        if build is None and not any(f["kind"] == "build" and f.get("image") == image for f in failures):
            # The job didn't fail, so the snapshot is missing on the check's side.
            fail(f"no snapshot of {image}, though its build didn't fail: a download failed?")
        rebuild = None
        if args.release_rebuild:
            rebuild = read_release_rebuild(args.release_rebuild, image, base[image])
        images.append(
            judge(
                image,
                tag=args.base_tag,
                base=base[image],
                build=build,
                same_commit=same_commit,
                commits=commits,
                ledger=ledger,
                release_rebuild=rebuild,
                failures=failures,
                rules=rules,
                titles=titles,
            )
        )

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
    x.add_argument("--commits", type=Path, required=True, help="release-check.py commits BASE HEAD")
    x.add_argument("--snapshots", type=Path, required=True, help="directory with check-<image> snapshots")
    x.add_argument("--release-rebuild", type=Path, help="directory with the daily rebuild-<image> snapshots")
    x.add_argument("--failures", type=Path, help="release-check.py failures")
    x.add_argument("--ledger", type=Path, help="ledger.jsonl: the builds of main's commits since the release")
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
    if args.cmd in ("commits", "decide"):
        args.repo = Path(release_inputs.git(args.repo, "rev-parse", "--show-toplevel").strip())

    if args.cmd == "commits":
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
