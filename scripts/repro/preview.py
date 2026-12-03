#!/usr/bin/env python3
"""Preview what a pull request does to each image, against main's ledger.

Usage: preview.py --snapshots DIR --ledger FILE [--labelled] [--no-enforce]
                  [--summary FILE] [--repo DIR] <base> <head>

The Reproducibility workflow runs this after its builds. For each image it
compares the PR head's build (the snapshot repro-<image>-a in DIR, written by
scripts/repro/snapshot.sh) with main's newest build of that image in the
image-digests ledger (FILE, ledger.jsonl; see scripts/release-ledger.py), and
says what a merge would do: change the image or not, through which input
classes (scripts/release-inputs.py over release/inputs.toml), and whether it
will release. A Markdown table goes to --summary, and the same as JSON to
stdout.

The baseline for an image is the ledger's build of the commit closest to the
PR's merge base among those the merge base contains (the newest entry, when
one commit has several). When that commit isn't the merge base itself, the
commits in between may have changed the image too: then a difference is put
down to this PR only when none of those commits can change the image.

It exits 1 when a Build tooling change (rule hold) changes an image and the PR
isn't labelled image-change-expected (--labelled), unless --no-enforce. Every
other outcome only informs, including drift (the image differs, but nothing
that can change it did: the runner or upstream moved, not this PR; main's
release check deals with that) and a missing baseline (an empty ledger).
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


def baseline(repo: Path, entries: list[dict], image: str, merge_base: str) -> tuple[dict, int] | None:
    """The ledger entry to compare with, and how many commits it is behind the merge base."""
    best: tuple[int, dict] | None = None
    distance: dict[str, int | None] = {}
    for e in entries:
        if e.get("kind") != "build" or e["image"] != image:
            continue
        commit = e["commit"]
        if commit not in distance:
            # A commit this checkout doesn't have, or one off main's history
            # (git merge-base --is-ancestor fails for both), isn't a baseline.
            if git(repo, "merge-base", "--is-ancestor", commit, merge_base, check=False).returncode != 0:
                distance[commit] = None
            else:
                distance[commit] = int(git(repo, "rev-list", "--count", f"{commit}..{merge_base}").stdout)
        d = distance[commit]
        if d is None:
            continue
        # Closest commit first; for one commit, the newest record.
        if best is None or d < best[0] or (d == best[0] and e["recorded_at"] >= best[1]["recorded_at"]):
            best = (d, e)
    return (best[1], best[0]) if best else None


def titles(table, classes: dict) -> str:
    return ", ".join(table.classes[c]["title"] for c in classes) or "none"


def judge(
    table,
    image: str,
    build: dict[str, str],
    base: tuple[dict, int] | None,
    pr: dict,
    between: dict | None,
    labelled: bool,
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
        out["warn"] = unlabelled_tooling
        out["message"] = (
            f"{image} differs from main's build ({depth}), but that build is {behind} commits behind this PR's base, "
            f"and those commits changed {titles(table, between['classes'])}, so this can't tell what this PR alone does"
        )
        if unlabelled_tooling:
            out["message"] += f"; Build tooling changed here: if that changes {image}, label the PR {LABEL}"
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
    if rule == "hold" and not labelled:
        out["outcome"] = "held"
        out["fail"] = True
        out["message"] = (
            f"this PR changes {image} ({depth}) through {classes}, and Build tooling should leave the image as it is. "
            f"If the change is expected, label the PR {LABEL} and re-run the failed jobs"
        )
        return out
    out["outcome"] = "release"
    out["message"] = f"this PR changes {image} ({depth}); class {classes}; will release when merged"
    if rule == "hold":
        out["message"] += f" (labelled {LABEL})"
    return out


def summary(results: list[dict], merge_base: str) -> str:
    lines = [
        f"### What this PR does to each image (against main's ledger, merge base `{merge_base[:12]}`)",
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
        lines.append(f"- {mark} {r['message'][0].upper()}{r['message'][1:]}.")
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
    merge_base = git(repo, "merge-base", rev(repo, args.base), head).stdout.strip()
    pr = release_inputs.classify(table, repo, merge_base, head)["images"]
    entries = read_ledger(args.ledger)

    results = []
    spans: dict[str, dict] = {}
    for image in table.images:
        snapshot = args.snapshots / f"repro-{image}-a"
        if not snapshot.is_dir():
            sys.exit(f"ERROR: no snapshot {snapshot}")
        base = baseline(repo, entries, image, merge_base)
        between = None
        if base is not None and base[1] > 0:
            commit = base[0]["commit"]
            if commit not in spans:
                spans[commit] = release_inputs.classify(table, repo, commit, merge_base)["images"]
            between = spans[commit][image]
        results.append(judge(table, image, read_build(snapshot), base, pr[image], between, args.labelled))

    for r in results:
        level = "error" if r["fail"] and not args.no_enforce else ("warning" if r["warn"] or r["fail"] else "notice")
        print(f"::{level}::{r['image']}: {r['message']}", file=sys.stderr)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(summary(results, merge_base))
    json.dump({"merge_base": merge_base, "head": head, "images": results}, sys.stdout, indent=2)
    print()
    return 1 if any(r["fail"] for r in results) and not args.no_enforce else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as e:
        sys.exit(f"ERROR: {' '.join(e.cmd)} failed: {e.stderr.strip()}")
