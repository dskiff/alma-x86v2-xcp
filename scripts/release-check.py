#!/usr/bin/env python3
"""Decide what main's images mean for a release: the release check's logic.

The Release check workflow (.github/workflows/release-check.yml) builds each
image from main's head and compares it with the latest full release. This
script does everything after the builds:

  release-check.py differs --base-dir DIR --base-tag TAG --snapshots DIR [--same-commit]
      Which images' .vhd differs from the release's: the images the
      counterfactual has to rebuild. Prints JSON {"images": [...]}.

  release-check.py commits [--repo DIR] [--no-github] BASE HEAD > commits.json
      Main's commits since the release (first parent, oldest first), each
      with the images whose Build tooling it changed and its pull requests'
      labels (GitHub's API, through gh). The label rule reads it.

  release-check.py failures --run-id ID > failures.json
      This run's failed jobs and steps, and the known causes their logs show
      (a locked RPM gone upstream, the ISO gone, no /dev/kvm). Through gh.

  release-check.py decide --base-dir DIR --base-tag TAG --base-commit SHA --head SHA
                          --classification FILE --snapshots DIR [--counterfactual DIR]
                          [--commits FILE] [--failures FILE] [--ledger FILE]
                          [--drift-open N] [--approve REASON] [--shadow]
                          [--run-url URL] [--summary FILE] > outcome.json
      The verdict for each image, the run's outcome, and the alerts to raise.

  release-check.py alert OUTCOME_JSON
      Opens, comments on, or clears the GitHub issues the outcome calls for:
      one open issue per label (drift, release-held, build-broken).

The verdict for one image, in order:

  broken   main's build of it failed: nothing to compare.
  same     its .vhd is byte for byte the release's: nothing to release.
  drift    it differs, and the difference isn't the repo's: the release's own
           commit built again differs from what was published (the
           counterfactual rebuild of the tag, or main's head is the release's
           commit), or nothing that can change this image changed since the
           release (release/inputs.toml: no input, another image's input, or
           only a lockfile's repository revisions).
  held     it differs because of the repo, but not in a way that releases on
           its own: a Build tooling change whose pull request isn't labelled
           image-change-expected, a change of the disk layout only (the
           content digest is the release's), or a counterfactual that
           couldn't build, so the difference can't be attributed.
  release  it differs because of a reviewed change that releases: Packages,
           Installer ISO, Image definition, or labelled Build tooling.

The run's outcome is the strictest of its images', with the release check's
rules: a broken build releases nothing; drift holds everything (every release
carries both images); held images wait for a manual approval; and while a
drift issue is open, an explained change waits too ("waiting"). A manual run
with --approve releases whatever differs (accept-drift), unless a build broke.

decide always exits 0 once it has a verdict; the workflow decides what is
red. In shadow mode the outcome says what the check would do, and nothing is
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
FINGERPRINT = re.compile(r"<!-- release-check:fingerprint=([0-9a-z]+) -->")

# Causes a failed job's log can name, instead of a bare red X.
SIGNATURES = [
    (
        "rpm-gone",
        re.compile(r"GET \S+\.rpm: HTTP Error 404"),
        "A locked RPM is gone upstream (HTTP 404): EPEL deleted it, or a point release moved it to vault, and the "
        "Actions cache doesn't have it. Merge Renovate's lock PR, or run the RPM lock workflow",
    ),
    (
        "iso-gone",
        re.compile(r"(?i)bad response code: 404|Error downloading.*\.iso"),
        "The installer ISO is gone (a point release moved it to vault): bump iso_url in the template",
    ),
    (
        "no-kvm",
        re.compile(r"/dev/kvm isn't available"),
        "The runner had no /dev/kvm: a runner problem; the next run will likely pass",
    ),
    (
        "no-space",
        re.compile(r"No space left on device"),
        "The runner ran out of disk",
    ),
]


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


# Reading builds and releases


def parse_runner(text: str) -> dict[str, str]:
    info = {}
    for line in text.splitlines():
        key, sep, value = line.partition(": ")
        if sep:
            info[key] = value
    return info


def read_snapshot(snapshot: Path) -> dict | None:
    """A build's .vhd SHA-256, content digest and runner, from scripts/repro/snapshot.sh's output.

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
    almalinux = None
    os_release = snapshot / "evidence" / "os-release"
    if os_release.is_file():
        m = re.search(r'^VERSION_ID="?([0-9]+\.[0-9]+)"?$', os_release.read_text(), re.M)
        almalinux = m.group(1) if m else None
    return {
        "vhd_sha256": vhd[0],
        "content_digest": digest.read_text().strip(),
        "runner": parse_runner(runner.read_text()) if runner.is_file() else None,
        "almalinux": almalinux,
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
            "almalinux": files["version"],
        }
    if not out:
        fail(f"no assets for {tag} in {directory}")
    return out


def read_counterfactual(directory: Path | None, image: str) -> dict | None:
    """The rebuild of the release's tag (rebuild.yml's snapshots), or None when it wasn't run for this image."""
    if directory is None:
        return None
    d = directory / f"rebuild-{image}"
    release = read_snapshot(d / "release")
    rebuild = read_snapshot(d / "rebuild")
    # rebuild.yml writes verdict once its comparison ran; without it, the
    # rebuild didn't finish. The .vhd digests decide, not the file's word: a
    # content digest that differs over the same bytes is a change to the
    # digest's tooling, not to the image.
    if not (d / "verdict").is_file() or release is None or rebuild is None:
        verdict = "failed"
    elif release["vhd_sha256"] == rebuild["vhd_sha256"]:
        verdict = "match"
    else:
        verdict = "differ"
    return {"verdict": verdict, "release": release, "rebuild": rebuild}


def runner_diff(a: dict | None, b: dict | None) -> list[tuple[str, str, str]] | None:
    """The runner details that differ between two builds, or None when either didn't record its runner."""
    if a is None or b is None:
        return None
    return [(k, a.get(k, "missing"), b.get(k, "missing")) for k in dict.fromkeys([*a, *b]) if a.get(k) != b.get(k)]


def drift_kind(content_same: bool, diff: list | None) -> str:
    """The drift report's sub-class."""
    if diff is None:
        return "runner not recorded" + (", layout only" if content_same else ", content differs")
    if diff:
        return "runner tools changed, " + ("layout only" if content_same else "content differs")
    return "nothing recorded changed: nondeterminism or a date dependency"


# Judging


def judge(
    image: str,
    *,
    tag: str,
    base: dict,
    build: dict | None,
    same_commit: bool,
    counterfactual: dict | None,
    classification: dict,
    tooling_commits: list[dict],
    failures: list[dict],
    titles: dict[str, str],
) -> dict:
    """One image's verdict, with what it rests on."""
    classes = classification.get("classes", {})
    out = {
        "image": image,
        "verdict": None,
        "alert": None,
        "message": "",
        "details": [],
        "base": {"vhd_sha256": base["vhd_sha256"], "content_digest": base["content_digest"]},
        "head": None
        if build is None
        else {"vhd_sha256": build["vhd_sha256"], "content_digest": build["content_digest"]},
        "changed": None,
        "counterfactual": None if counterfactual is None else counterfactual["verdict"],
        "rule": classification.get("rule"),
        "classes": {c: paths for c, paths in classes.items()},
        "class_titles": ", ".join(titles.get(c, c) for c in classes) or "none",
        "drift_kind": None,
    }

    def verdict(v: str, alert: str | None, message: str) -> dict:
        out["verdict"] = v
        out["alert"] = alert
        out["message"] = message
        return out

    if build is None:
        why = [
            f["cause"] or f"step '{f['step']}' failed"
            for f in failures
            if f.get("image") == image and f["kind"] == "build"
        ]
        out["details"] += why
        return verdict("broken", "build-broken", f"main's build of {image} failed" + (f": {why[0]}" if why else ""))

    vhd = build["vhd_sha256"] != base["vhd_sha256"]
    content = build["content_digest"] != base["content_digest"]
    out["changed"] = {"vhd": vhd, "content": content}
    if not vhd:
        message = f"{image} is byte for byte the same as {tag}"
        if content:
            message += " (its content digest isn't: the digest itself changed)"
        return verdict("same", None, message)
    depth = "content changed" if content else "disk layout only: the content digest is the release's"

    if same_commit:
        diff = runner_diff(base["runner"], build["runner"])
        out["drift_kind"] = drift_kind(not content, diff)
        out["details"] += describe_runner(diff, "the release's runner", "this build's")
        return verdict(
            "drift",
            "drift",
            f"{image} differs from {tag} ({depth}), and main's head is {tag}'s own commit: "
            f"the same commit built twice gave two images ({out['drift_kind']})",
        )

    if counterfactual is None:
        fail(f"{image} differs from {tag}, but there's no counterfactual rebuild of it")
    if counterfactual["verdict"] != "match":
        rebuild = counterfactual["rebuild"]
        release = counterfactual["release"]
        if counterfactual["verdict"] == "failed" or rebuild is None or release is None:
            why = [
                f["cause"] or f"step '{f['step']}' failed"
                for f in failures
                if f.get("image") == image and f["kind"] == "counterfactual"
            ]
            out["details"] += why
            return verdict(
                "held",
                "release-held",
                f"{image} differs from {tag} ({depth}), but today's rebuild of {tag} didn't finish, "
                "so the difference can't be attributed" + (f": {why[0]}" if why else ""),
            )
        cf_content_same = rebuild["content_digest"] == release["content_digest"]
        diff = runner_diff(release["runner"], rebuild["runner"])
        out["drift_kind"] = drift_kind(cf_content_same, diff)
        out["details"] += describe_runner(diff, "the release's runner", "today's rebuild's")
        if any(p.startswith(".github/actions/setup-build/") for paths in classes.values() for p in paths):
            out["details"].append(
                "setup-build changed since the release, and the rebuild of the tag used today's: "
                "if that change altered the image, it shows here as drift"
            )
        return verdict(
            "drift",
            "drift",
            f"{image} differs from {tag} ({depth}), and so does today's rebuild of {tag} itself: "
            f"the cause is outside the repo ({out['drift_kind']})",
        )

    # The release still rebuilds to its bytes: the difference is the repo's.
    rule = classification.get("rule", "drift")
    if rule == "drift":
        diff = runner_diff(base["runner"], build["runner"])
        out["drift_kind"] = drift_kind(not content, diff)
        out["details"] += describe_runner(diff, "the release's runner", "this build's")
        if classification.get("revision_only_lock_bump"):
            why = f"only repository revisions changed in {image}'s lockfile since {tag}, which mustn't change it"
        else:
            why = f"nothing that can change {image} changed since {tag}"
        return verdict("drift", "drift", f"{image} differs from {tag} ({depth}), but {why}")

    unlabelled = [c for c in tooling_commits if not c.get("labelled")]
    if rule == "hold" and unlabelled:
        for c in unlabelled:
            out["details"].append(f"{describe_commit(c)} changed Build tooling without the {LABEL} label")
        return verdict(
            "held",
            "release-held",
            f"{image} differs from {tag} ({depth}), and Build tooling changed without the {LABEL} label",
        )
    # The disk layout alone moved: a release only when a labelled tooling
    # change meant it to, not as a side effect of other changes.
    if not content and rule != "hold":
        return verdict(
            "held",
            "release-held",
            f"{image} differs from {tag} in its disk layout only ({out['class_titles']} changed): "
            "the same content isn't a release on its own",
        )
    message = f"{image} changed ({depth}): {out['class_titles']}"
    if rule == "hold":
        message += f", Build tooling labelled {LABEL}"
    return verdict("release", None, message)


def describe_commit(c: dict) -> str:
    prs = c.get("prs")
    if prs:
        return ", ".join(f"#{p['number']}" for p in prs) + f" ({c['sha'][:12]})"
    return f"{c['sha'][:12]} ({c.get('subject', '')})"


def describe_runner(diff: list | None, a: str, b: str) -> list[str]:
    if diff is None:
        return [f"Can't compare runners: {a} or {b} wasn't recorded"]
    if not diff:
        return [f"{a[0].upper() + a[1:]} and {b} are the same"]
    return [f"Runner: {k} was {x}, now {y}" for k, x, y in diff]


def first_changed(image: str, base_vhd: str, commits: list[dict], ledger: list[dict]) -> dict | None:
    """The first commit since the release whose build of image in the ledger isn't the release's."""
    builds: dict[str, dict] = {}
    for e in ledger:
        if e.get("kind") == "build" and e["image"] == image:
            prev = builds.get(e["commit"])
            if prev is None or e["recorded_at"] >= prev["recorded_at"]:
                builds[e["commit"]] = e
    for c in commits:
        e = builds.get(c["sha"])
        if e is not None and e["vhd_sha256"] != base_vhd:
            return c
    return None


def decide(images: list[dict], *, drift_open: int | None, approve: str | None) -> dict:
    """The run's outcome from its images' verdicts."""
    alerts = {i["alert"] for i in images if i["alert"]}
    changed = [i["image"] for i in images if i["verdict"] != "same"]
    released = [i["image"] for i in images if i["verdict"] == "release"]
    if "build-broken" in alerts:
        outcome, release = "broken", False
        message = "A build failed, so nothing can be released"
    elif approve and changed:
        outcome, release = "approved", True
        message = f"Approved by hand ({approve}): releasing {', '.join(changed)} as built"
        alerts = set()
    elif "drift" in alerts:
        outcome, release = "drift", False
        message = "Drift: an image changed and the repo can't explain it. Nothing is released"
    elif "release-held" in alerts:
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
        message = "Both images are the release's: nothing to release"
    return {"outcome": outcome, "release": release, "message": message, "alerts": sorted(alerts)}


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
        lines.append(f"| {i['image']} | **{i['verdict']}** | {vhd} | {content} | {cf} | {i['class_titles']} |")
    lines.append("")
    for i in result["images"]:
        lines.append(f"- {i['message']}.")
        for d in i["details"]:
            lines.append(f"  - {d}")
        if i.get("first_changed"):
            lines.append(f"  - First changed in the ledger at {describe_commit(i['first_changed'])}")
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
    """The issue text for one alert, and its fingerprint: what makes two runs' reports the same."""
    images = [i for i in result["images"] if i["alert"] == label]
    key = json.dumps(
        [
            result["head"],
            result["base"]["tag"],
            [(i["image"], i["verdict"], i["head"], i["drift_kind"]) for i in images],
        ]
    )
    fingerprint = hashlib.sha256(key.encode()).hexdigest()[:16]
    lines = [
        f"Run: {result['run_url'] or 'unknown'}",
        f"Main's head `{result['head']}` against {result['base']['tag']}.",
        "",
    ]
    for i in images:
        lines.append(f"- {i['message']}.")
        lines += [f"  - {d}" for d in i["details"]]
    lines.append("")
    if label == "drift":
        lines.append(
            "Releases wait until this is closed. Fix the cause in a normal PR, or accept it: run the Release check "
            "by hand with an approve reason (accept-drift), which releases the current state with that reason."
        )
    elif label == "release-held":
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


def gh_text(path: str) -> str:
    p = subprocess.run(["gh", "api", path], capture_output=True, text=True)
    return p.stdout if p.returncode == 0 else ""


def alert(result: dict, repo: str) -> None:
    prefix = "[shadow] " if result["shadow"] else ""
    for label, meta in ALERTS.items():
        try:
            gh(
                "POST",
                f"repos/{repo}/labels",
                {"name": label, "color": meta["color"], "description": meta["description"]},
            )
        except RuntimeError as e:
            if "already_exists" not in str(e) and "422" not in str(e):
                raise
        open_issues = gh(
            "GET", f"repos/{repo}/issues?state=open&labels={label}&per_page=100&sort=created&direction=asc"
        )
        open_issues = [i for i in open_issues if "pull_request" not in i]
        issue = open_issues[0] if open_issues else None
        if label in result["alerts"]:
            body, fingerprint = alert_body(result, label)
            if issue is None:
                created = gh(
                    "POST", f"repos/{repo}/issues", {"title": prefix + meta["title"], "body": body, "labels": [label]}
                )
                print(f"{label}: opened #{created['number']}")
                continue
            m = FINGERPRINT.findall(issue.get("body") or "")
            if m and m[-1] == fingerprint:
                print(f"{label}: #{issue['number']} already reports this")
                continue
            gh("POST", f"repos/{repo}/issues/{issue['number']}/comments", {"body": body})
            gh(
                "PATCH",
                f"repos/{repo}/issues/{issue['number']}",
                {"body": set_fingerprint(issue.get("body"), fingerprint)},
            )
            print(f"{label}: commented on #{issue['number']}")
        elif issue is not None:
            m = FINGERPRINT.findall(issue.get("body") or "")
            if m and m[-1] == "cleared":
                print(f"{label}: #{issue['number']} already says it's cleared")
                continue
            run = result["run_url"] or "unknown"
            if result["outcome"] == "approved":
                text = f"Approved by hand in run {run}: {result['message']}. This issue can be closed.\n"
            elif label == "drift":
                text = f"Cleared: run {run} found no drift. Close this issue to let releases resume.\n"
            else:
                text = f"Cleared: run {run} found none of this. This issue can be closed.\n"
            gh("POST", f"repos/{repo}/issues/{issue['number']}/comments", {"body": text})
            gh(
                "PATCH",
                f"repos/{repo}/issues/{issue['number']}",
                {"body": set_fingerprint(issue.get("body"), "cleared")},
            )
            print(f"{label}: cleared on #{issue['number']}")


def set_fingerprint(body: str | None, fingerprint: str) -> str:
    body = FINGERPRINT.sub("", body or "").rstrip()
    return f"{body}\n\n<!-- release-check:fingerprint={fingerprint} -->\n"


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
        prs = None
        if github:
            pulls = gh("GET", f"repos/{github}/commits/{sha}/pulls?per_page=100")
            prs = [
                {"number": p["number"], "labels": [lb["name"] for lb in p["labels"]]}
                for p in pulls
                if p.get("merged_at")
            ]
        commits.append({"sha": sha, "subject": subject, "tooling_images": tooling, "prs": prs})
    return commits


def labelled(commit: dict) -> bool:
    return any(LABEL in p["labels"] for p in commit.get("prs") or [])


def match_cause(log: str) -> str | None:
    for _, regex, cause in SIGNATURES:
        if regex.search(log):
            return cause
    return None


def run_failures(repo: str, run_id: str) -> list[dict]:
    jobs = gh("GET", f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100")["jobs"]
    out = []
    for job in jobs:
        if job.get("conclusion") not in ("failure", "timed_out"):
            continue
        name = job["name"]
        m = re.search(r"\bRebuild (alma[0-9]+)", name)
        kind = "counterfactual" if m else "build" if re.search(r"\bBuild (alma[0-9]+)", name) else "other"
        m = m or re.search(r"\bBuild (alma[0-9]+)", name)
        steps = [s["name"] for s in job.get("steps", []) if s.get("conclusion") == "failure"]
        out.append(
            {
                "job": name,
                "kind": kind,
                "image": m.group(1) if m else None,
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
    commits = json.loads(args.commits.read_text()) if args.commits else []
    failures = json.loads(args.failures.read_text()) if args.failures and args.failures.is_file() else []
    ledger = release_ledger.parse_ledger(args.ledger.read_text(), str(args.ledger)) if args.ledger else []
    table = release_inputs.Table.load(args.repo / "release" / "inputs.toml")
    titles = {c: v["title"] for c, v in table.classes.items()}
    same_commit = args.head == args.base_commit

    images = []
    for image in table.images:
        if image not in base:
            fail(f"{args.base_tag} has no {image}: a new image needs a release first")
        build = read_snapshot(args.snapshots / f"check-{image}")
        cf = None
        if build is not None and build["vhd_sha256"] != base[image]["vhd_sha256"] and not same_commit:
            cf = read_counterfactual(args.counterfactual, image) or {
                "verdict": "failed",
                "release": None,
                "rebuild": None,
            }
        tooling = [{**c, "labelled": labelled(c)} for c in commits if image in c["tooling_images"]]
        result = judge(
            image,
            tag=args.base_tag,
            base=base[image],
            build=build,
            same_commit=same_commit,
            counterfactual=cf,
            classification=classification.get(image, {}),
            tooling_commits=tooling,
            failures=failures,
            titles=titles,
        )
        if result["verdict"] not in ("same", "broken"):
            result["first_changed"] = first_changed(image, base[image]["vhd_sha256"], commits, ledger)
        images.append(result)

    run = decide(images, drift_open=args.drift_open, approve=args.approve)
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


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--repo", type=Path, default=Path.cwd(), help="a path in the repository (default: .)")
    sub = p.add_subparsers(dest="cmd", required=True)

    d = sub.add_parser("differs")
    d.add_argument("--base-dir", type=Path, required=True)
    d.add_argument("--base-tag", required=True)
    d.add_argument("--snapshots", type=Path, required=True)
    d.add_argument("--same-commit", action="store_true")

    c = sub.add_parser("commits")
    c.add_argument("--no-github", action="store_true", help="don't look up pull requests")
    c.add_argument("base")
    c.add_argument("head")

    f = sub.add_parser("failures")
    f.add_argument("--run-id", required=True)

    x = sub.add_parser("decide")
    x.add_argument("--base-dir", type=Path, required=True, help="the release's .SHA256SUMS, .content-digest, evidence")
    x.add_argument("--base-tag", required=True)
    x.add_argument("--base-commit", required=True)
    x.add_argument("--head", required=True)
    x.add_argument("--classification", type=Path, required=True, help="release-inputs.py classify BASE HEAD")
    x.add_argument("--snapshots", type=Path, required=True, help="directory with check-<image> snapshots")
    x.add_argument("--counterfactual", type=Path, help="directory with rebuild-<image> snapshots and verdicts")
    x.add_argument("--commits", type=Path, help="release-check.py commits BASE HEAD")
    x.add_argument("--failures", type=Path, help="release-check.py failures")
    x.add_argument("--ledger", type=Path, help="ledger.jsonl, to say where an image first changed")
    x.add_argument("--drift-open", type=int, help="the number of an open drift issue")
    x.add_argument("--approve", help="release whatever differs, with this reason (accept-drift)")
    x.add_argument("--shadow", action="store_true")
    x.add_argument("--run-url")
    x.add_argument("--summary", type=Path, help="append the Markdown summary to this file")

    a = sub.add_parser("alert")
    a.add_argument("outcome", type=Path)

    args = p.parse_args()
    repo = os.environ.get("GH_REPO", "")
    if args.cmd in ("commits", "decide"):
        args.repo = Path(release_inputs.git(args.repo, "rev-parse", "--show-toplevel").strip())

    if args.cmd == "differs":
        base = read_base(args.base_dir, args.base_tag)
        out = []
        for image in base:
            build = read_snapshot(args.snapshots / f"check-{image}")
            if build is not None and build["vhd_sha256"] != base[image]["vhd_sha256"] and not args.same_commit:
                out.append(image)
        json.dump({"images": out}, sys.stdout)
        print()
    elif args.cmd == "commits":
        github = None if args.no_github else (repo or fail("set GH_REPO, or pass --no-github"))
        json.dump(commits_since(args.repo, args.base, args.head, github), sys.stdout, indent=2)
        print()
    elif args.cmd == "failures":
        json.dump(run_failures(repo or fail("set GH_REPO"), args.run_id), sys.stdout, indent=2)
        print()
    elif args.cmd == "decide":
        return cmd_decide(args)
    else:
        alert(json.loads(args.outcome.read_text()), repo or fail("set GH_REPO"))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.CalledProcessError) as e:
        fail(str(e) if isinstance(e, RuntimeError) else f"{' '.join(e.cmd)} failed: {e.stderr.strip()}")
