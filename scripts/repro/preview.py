#!/usr/bin/env python3
"""Preview what a pull request does to each image, against main's ledger.

Usage: preview.py --snapshots DIR --ledger FILE [--labelled] [--no-enforce]
                  [--summary FILE] [--repo DIR] <base> <head>

<head> is the commit that was built. For a pull request that is the test
merge (refs/pull/N/merge), and <base> its first parent: the main the build
used, so the classes are exactly what merging adds. (The base used is the
merge base of the two, which for a merge commit's parent is the parent.)

The Reproducibility workflow runs this after its builds. For each image it
compares the PR head's build (the snapshot repro-<image>-a in DIR, written by
scripts/repro/snapshot.sh) with main's newest build of that image in the
image-digests ledger (FILE, ledger.jsonl; see scripts/release-ledger.py), and
says what a merge would do: change the image or not, through which input
classes (scripts/release-inputs.py over release/inputs.toml), and whether it
will release. A Markdown table goes to --summary, and the same as JSON to
stdout.

The baseline for an image is the ledger's build of the commit closest to the
base among those the base contains (the newest entry, when one commit has
several). When that commit isn't the base itself, the commits in between may
have changed the image too: then a difference is put down to this PR only
when none of those commits can change the image. Even then, the runner or
upstream may have moved since the baseline was built, so a hold says what
differs and what the PR changes, not that the PR caused it.

It exits 1 when a Build tooling change (rule hold) changes an image and the PR
isn't labelled image-change-expected (--labelled), unless --no-enforce.
That includes an unattributed change (main's build is behind the base, and
the commits in between changed inputs too): the label is still needed. Every
other outcome only informs, including drift (the image differs, but nothing
that can change it did: the runner or upstream moved, not this PR; main's
release check deals with that) and a missing baseline (an empty ledger).
It exits 2 on any error, so a hold is told apart from a broken preview.

A PR that changes Build tooling along with a class that can change the image
(Packages, say) is held too: the image was going to change, so its change
can't show whether the tooling did its part. The messages name only the
classes that can change the image; the table lists every class.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

LABEL = "image-change-expected"
HERE = Path(__file__).resolve().parent


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


release_inputs = load("release_inputs", HERE.parent / "release-inputs.py")
release_ledger = load("release_ledger", HERE.parent / "release-ledger.py")


def git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", "-C", str(repo), *args], check=check, capture_output=True, text=True)


def rev(repo: Path, ref: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").stdout.strip()


def read_build(snapshot: Path) -> dict[str, str]:
    """The .vhd's SHA-256 and the content digest of one build's snapshot."""
    vhd = [line.split()[0] for line in (snapshot / "files.sha256").read_text().splitlines() if line.endswith(".vhd")]
    if len(vhd) != 1:
        sys.exit(f"ERROR: {snapshot}/files.sha256 doesn't list exactly one .vhd")
    digest = (snapshot / "digest" / "DIGEST").read_text().strip()
    return {"vhd_sha256": vhd[0], "content_digest": digest}


def read_ledger(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return release_ledger.parse_ledger(path.read_text(encoding="utf-8"), str(path))


def baseline(repo: Path, entries: list[dict], image: str, base_commit: str) -> tuple[dict, int] | None:
    """The ledger entry to compare with, and how many commits it is behind the base."""
    best: tuple[int, dict] | None = None
    distance: dict[str, int | None] = {}
    for e in entries:
        if e.get("kind") != "build" or e["image"] != image:
            continue
        commit = e["commit"]
        if commit not in distance:
            # A commit this checkout doesn't have, or one off main's history
            # (git merge-base --is-ancestor fails for both), isn't a baseline.
            if git(repo, "merge-base", "--is-ancestor", commit, base_commit, check=False).returncode != 0:
                distance[commit] = None
            else:
                distance[commit] = int(git(repo, "rev-list", "--count", f"{commit}..{base_commit}").stdout)
        d = distance[commit]
        if d is None:
            continue
        # Closest commit first; for one commit, the newest record.
        if best is None or d < best[0] or (d == best[0] and e["recorded_at"] >= best[1]["recorded_at"]):
            best = (d, e)
    return (best[1], best[0]) if best else None


def titles(table, classes: dict) -> str:
    return ", ".join(table.classes[c]["title"] for c in classes) or "none"


def phrase(table, classes, rule: str) -> str:
    """The titles of the classes with this rule, as prose ("A, B and C"), or ""."""
    names = [table.classes[c]["title"] for c in classes if table.classes[c]["rule"] == rule]
    return ", ".join(names[:-1]) + " and " + names[-1] if len(names) > 1 else "".join(names)


def judge(
    table,
    image: str,
    build: dict[str, str],
    base: tuple[dict, int] | None,
    pr: dict,
    between: dict | None,
    labelled: bool,
    enforce: bool = True,
) -> dict:
    """One image's verdict: outcome, message, whether it fails the check."""
    rule = pr["rule"]
    classes = titles(table, pr["classes"])
    out = {
        "image": image,
        "vhd_sha256": build["vhd_sha256"],
        "content_digest": build["content_digest"],
        "baseline": None,
        "changed": None,
        "pr_rule": rule,
        "pr_classes": list(pr["classes"]),
        "pr_class_titles": classes,
        "fail": False,
        "warn": False,
    }
    unlabelled_tooling = rule == "hold" and not labelled

    if base is None:
        out["outcome"] = "unknown"
        out["message"] = f"main's ledger has no build of {image} to compare with, so this can't tell whether it changes"
        if unlabelled_tooling:
            out["warn"] = True
            out["message"] += f"; Build tooling changed: if that changes {image}, label the PR {LABEL}"
        return out

    entry, behind = base
    out["baseline"] = {
        "commit": entry["commit"],
        "behind": behind,
        "source": entry["source"],
        "tag": entry.get("tag"),
        "vhd_sha256": entry["vhd_sha256"],
        "content_digest": entry["content_digest"],
    }
    vhd = build["vhd_sha256"] != entry["vhd_sha256"]
    content = build["content_digest"] != entry["content_digest"]
    out["changed"] = {"vhd": vhd, "content": content}
    depth = "content changes" if content else "disk layout only; the content digest is the same"

    if not vhd and not content:
        out["outcome"] = "unchanged"
        out["message"] = f"{image} is byte for byte the same as main's build: nothing to release"
        if rule != "drift":
            out["message"] += f" ({classes} changed, without changing the image)"
        return out
    if not vhd:
        # Same bytes but a different content digest: the digest itself changed
        # (scripts/image-digest.sh), not the image.
        out["outcome"] = "unchanged"
        out["message"] = f"{image}'s .vhd is the same as main's build, but its content digest isn't: the digest changed"
        return out

    # The image changed. Is it this PR's doing?
    if between is not None and between["rule"] != "drift":
        out["outcome"] = "unattributed"
        out["message"] = (
            f"{image} differs from main's build ({depth}), but that build is {behind} commits behind "
            "the base this PR was built on, "
            f"and those commits changed {titles(table, between['classes'])}, so this can't tell what this PR alone does"
        )
        if unlabelled_tooling:
            # Held all the same: the image differs and this PR changes Build
            # tooling, and nothing shows the tooling change isn't part of it.
            # Otherwise any PR opened while main's newest build is missing
            # from the ledger (main's commits since then changed an input)
            # would skip the hold.
            out["fail"] = enforce
            out["warn"] = not enforce
            out["message"] += f". This PR changes {phrase(table, pr['classes'], 'hold')}, so it's held"
            if enforce:
                out["message"] += (
                    f": if that's expected to change {image}, label the PR {LABEL} and re-run the failed jobs. "
                    "Re-running them once main's build of the base is in the ledger also tells what this PR alone does"
                )
        return out

    if rule == "drift":
        out["outcome"] = "drift"
        out["warn"] = True
        if pr["revision_only_lock_bump"]:
            why = f"only repository revisions changed in {image}'s lockfile, which must not change the image"
        else:
            why = f"nothing in this PR can change {image}"
        out["message"] = (
            f"{image} differs from main's build ({depth}), but {why}: the runner or upstream moved, not this PR. "
            "Main's release check reports it as drift"
        )
        return out
    # Only the classes that can change the image explain a change: drift
    # classes (docs, repository revisions) say nothing about it, so the
    # messages below leave them out.
    expected = phrase(table, pr["classes"], "release")
    tooling = phrase(table, pr["classes"], "hold")
    if rule == "hold" and not labelled:
        out["outcome"] = "held"
        out["fail"] = enforce
        out["warn"] = not enforce
        if expected:
            # The image was going to change anyway, so its change can't show
            # whether the tooling change did its part too.
            out["message"] = (
                f"{image} differs from main's build ({depth}). This PR changes {expected}, which can change "
                f"the image, and also {tooling}, which should leave it as it is, so this can't tell whether "
                f"the {tooling} change changed {image} too"
            )
        else:
            out["message"] = (
                f"{image} differs from main's build ({depth}), and this PR changes {tooling}, "
                "which should leave the image as it is"
            )
        if enforce:
            out["message"] += f". If that's expected, label the PR {LABEL} and re-run the failed jobs"
        return out
    out["outcome"] = "release"
    out["message"] = f"this PR changes {image} ({depth}) through {expected or tooling}; will release when merged"
    if rule == "hold":
        out["message"] += f" ({tooling} changed{' too' if expected else ''}; labelled {LABEL})"
    return out


def summary(results: list[dict], base_commit: str) -> str:
    lines = [
        f"### What this PR does to each image (against main's ledger, base `{base_commit[:12]}`)",
        "",
        "| Image | Compared with | `.vhd` | Content | This PR's classes | Outcome |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        b = r["baseline"]
        if b is None:
            against = "no build in the ledger"
        else:
            against = f"`{b['commit'][:12]}` ({b.get('tag') or b['source']})"
            if b["behind"]:
                against += f", {b['behind']} commits behind"
        changed = r["changed"]
        vhd = "?" if changed is None else ("differs" if changed["vhd"] else "same")
        content = "?" if changed is None else ("differs" if changed["content"] else "same")
        lines.append(f"| {r['image']} | {against} | {vhd} | {content} | {r['pr_class_titles']} | **{r['outcome']}** |")
    lines.append("")
    for r in results:
        mark = "❌" if r["fail"] else ("⚠️" if r["warn"] else "•")
        message = r["message"]
        if not message.startswith(r["image"]):
            message = message[0].upper() + message[1:]
        lines.append(f"- {mark} {message}.")
    return "\n".join(lines) + "\n"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("--repo", type=Path, default=Path.cwd())
    p.add_argument("--snapshots", type=Path, required=True, help="directory with repro-<image>-a snapshots")
    p.add_argument("--ledger", type=Path, required=True, help="ledger.jsonl (a missing file is an empty ledger)")
    p.add_argument("--labelled", action="store_true", help=f"the PR has the {LABEL} label")
    p.add_argument("--no-enforce", action="store_true", help="never exit 1 (no PR to label)")
    p.add_argument("--summary", type=Path, help="append a Markdown summary to this file")
    p.add_argument("base")
    p.add_argument("head")
    args = p.parse_args()

    repo = Path(git(args.repo, "rev-parse", "--show-toplevel").stdout.strip())
    table = release_inputs.Table.load(repo / "release" / "inputs.toml")
    head = rev(repo, args.head)
    base_commit = git(repo, "merge-base", rev(repo, args.base), head).stdout.strip()
    pr = release_inputs.classify(table, repo, base_commit, head)["images"]
    entries = read_ledger(args.ledger)

    results = []
    spans: dict[str, dict] = {}
    for image in table.images:
        snapshot = args.snapshots / f"repro-{image}-a"
        if not snapshot.is_dir():
            sys.exit(f"ERROR: no snapshot {snapshot}")
        base = baseline(repo, entries, image, base_commit)
        between = None
        if base is not None and base[1] > 0:
            commit = base[0]["commit"]
            if commit not in spans:
                spans[commit] = release_inputs.classify(table, repo, commit, base_commit)["images"]
            between = spans[commit][image]
        results.append(
            judge(table, image, read_build(snapshot), base, pr[image], between, args.labelled, not args.no_enforce)
        )

    for r in results:
        level = "error" if r["fail"] else ("warning" if r["warn"] else "notice")
        print(f"::{level}::{r['image']}: {r['message']}", file=sys.stderr)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(summary(results, base_commit))
    json.dump({"base": base_commit, "head": head, "images": results}, sys.stdout, indent=2)
    print()
    return 1 if any(r["fail"] for r in results) else 0


def run() -> int:
    """main(), with every error as exit 2: exit 1 is a hold."""
    try:
        return main()
    except subprocess.CalledProcessError as e:
        print(f"ERROR: {' '.join(e.cmd)} failed: {e.stderr.strip()}", file=sys.stderr)
    except SystemExit as e:
        if e.code in (0, None):
            return 0
        if isinstance(e.code, str):
            print(e.code, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(run())
