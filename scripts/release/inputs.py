#!/usr/bin/env python3
"""Classify the repository's files, and changes to them, by what they do to an image.

Usage:
  inputs.py classify [--merge-base] [--summary FILE] <base> [<head>]
  inputs.py check
  inputs.py list
  inputs.py images [--json]

The class table is release/inputs.toml (see there). Run from anywhere in the
repository; --repo points elsewhere.

classify compares two commits (<head> defaults to HEAD; with --merge-base,
<base> is replaced by the merge base of the two, as a PR's diff is) and
prints JSON:

  {
    "base": "<commit>", "head": "<commit>",
    "images": {
      "<image>": {
        "rule": "release" | "hold" | "drift",
        "reason": "<one line>",
        "classes": {"<class>": ["<path>", ...], ...},
        "revision_only_lock_bump": true | false
      }, ...
    },
    "paths": [
      {"path": "<path>", "classes": ["<class>", ...], "images": ["<image>", ...],
       "unclassified": true | false}, ...
    ],
    "reproducibility_check": true | false
  }

reproducibility_check says whether the Reproducibility workflow should build:
when any image's rule isn't drift, or a lockfile's repository revisions or one
of the table's reproducibility_check paths (the check's own machinery)
changed.

An image's rule says what a change of its .vhd since <base> would mean:
release (an explained, reviewed change), hold (Build tooling changed: release
only if the change was expected), or drift (nothing that can change this
image changed). Its classes list only the classes of paths that can affect
that image, so a change to one image's lockfile leaves the other's rule at
drift. revision_only_lock_bump is true when the image's lockfile changed only
its repository revisions; the image must not change then.

check exits 1 when a tracked file matches no entry or more than one, when an
entry matches no tracked file, or when the table names an unknown class. It
also checks the image list against the files: each image is named almaN and
has its template, kickstart and repositories (IMAGE_FILES; not a lockfile,
which RPM lock writes for a new image), and every template but
common.pkr.hcl is a listed image's, since build.sh and common.pkr.hcl find
the images by their files.

images prints the table's images, the one list of them: space-separated, or
with --json as a JSON array, which the workflows' matrices read with
fromJSON(). (RPM lock push takes its images from the lock run's
artifacts instead: an image the lock run's matrix built.)
scripts/tests/test_image_list.py fails if anything else
names an image.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

from release_common import git, rev

try:
    import tomllib
except ModuleNotFoundError:  # Python < 3.11
    sys.exit("ERROR: inputs.py needs Python 3.11 or later (tomllib)")

RULES = ("drift", "release", "hold")  # weakest to strictest
UNCLASSIFIED = "tooling"
# The files every image has, by name. Its lockfile isn't one: RPM lock
# writes a new image's first one.
IMAGE_FILES = ("{image}.pkr.hcl", "http/{image}.ks.pkrtpl", "rpms/{image}.repos")
# Image names: AlmaLinux's major version follows "alma", which the build
# directory (output/alma_<major>_...), the release assets and the ledger
# rely on.
IMAGE_NAME = re.compile(r"alma[0-9]+")


def glob_regex(glob: str) -> str:
    """A regex for a glob: * within a path segment, ** across them, ? one character."""
    out = []
    i = 0
    while i < len(glob):
        c = glob[i]
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif c == "*":
            out.append("[^/]*")
            i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return "".join(out)


@dataclass
class Entry:
    index: int
    globs: list[str]
    cls: str
    images: list[str]
    lines: list[tuple[re.Pattern[str], str]]
    # (compiled regex, the images a match scopes to)
    patterns: list[tuple[re.Pattern[str], list[str]]] = field(default_factory=list)

    def label(self) -> str:
        return f"[[paths]] #{self.index + 1} ({', '.join(self.globs)})"

    def match(self, path: str) -> list[str] | None:
        """The images this entry scopes path to, or None if it doesn't match."""
        images: list[str] = []
        for regex, scope in self.patterns:
            if regex.fullmatch(path):
                images += [i for i in scope if i not in images]
        return images or None


@dataclass
class Table:
    images: list[str]
    classes: dict[str, dict]
    entries: list[Entry]
    check_paths: list[re.Pattern[str]]
    errors: list[str]

    @classmethod
    def load(cls, path: Path) -> Table:
        with path.open("rb") as f:
            data = tomllib.load(f)
        images = list(data["images"])
        classes = dict(data["classes"])
        errors = []
        for name, c in classes.items():
            if c.get("rule") not in RULES:
                errors.append(f"class {name}: rule must be one of {', '.join(RULES)}")
        entries = []
        for n, raw in enumerate(data.get("paths", [])):
            e = Entry(
                index=n,
                globs=list(raw["globs"]),
                cls=raw["default-class"],
                images=list(raw.get("images", images)),
                lines=[(re.compile(r["match"]), r["class"]) for r in raw.get("lines", [])],
            )
            for c in [e.cls] + [c for _, c in e.lines]:
                if c not in classes:
                    errors.append(f"{e.label()}: unknown class {c}")
            for i in e.images:
                if i not in images:
                    errors.append(f"{e.label()}: unknown image {i}")
            for g in e.globs:
                if "{image}" in g:
                    for i in images:
                        e.patterns.append((re.compile(glob_regex(g.replace("{image}", i))), [i]))
                else:
                    e.patterns.append((re.compile(glob_regex(g)), e.images))
            entries.append(e)
        check_paths = [re.compile(glob_regex(g)) for g in data.get("reproducibility_check", [])]
        return cls(images, classes, entries, check_paths, errors)

    def lookup(self, path: str) -> list[tuple[Entry, list[str]]]:
        found = []
        for e in self.entries:
            scope = e.match(path)
            if scope is not None:
                found.append((e, scope))
        return found


def changed_lines(repo: Path, base: str, head: str, path: str) -> list[str]:
    """The added and removed lines of path between base and head."""
    diff = git(
        repo,
        "--literal-pathspecs",
        "diff",
        "-U0",
        "--no-renames",
        "--no-color",
        "--no-ext-diff",
        base,
        head,
        "--",
        path,
    )
    lines = []
    in_hunk = False
    for line in diff.splitlines():
        if line.startswith("@@"):
            in_hunk = True
        elif not in_hunk or line.startswith("\\"):
            continue
        elif line[:1] in "+-":
            lines.append(line[1:])
    return lines


def path_classes(table: Table, repo: Path, base: str, head: str, path: str) -> dict:
    found = table.lookup(path)
    if not found:
        return {"path": path, "classes": [UNCLASSIFIED], "images": table.images, "unclassified": True}
    classes: list[str] = []
    images: list[str] = []
    for e, scope in found:
        images += [i for i in scope if i not in images]
        if not e.lines:
            new = [e.cls]
        else:
            lines = changed_lines(repo, base, head, path)
            # No line changed (a mode change, or a binary file): the default class.
            new = [next((c for r, c in e.lines if r.search(line)), e.cls) for line in lines] or [e.cls]
        classes += [c for c in dict.fromkeys(new) if c not in classes]
    return {"path": path, "classes": classes, "images": images, "unclassified": False}


def classify(table: Table, repo: Path, base: str, head: str) -> dict:
    names = git(repo, "diff", "--name-only", "-z", "--no-renames", base, head).split("\0")
    paths = [path_classes(table, repo, base, head, p) for p in sorted(n for n in names if n)]

    images = {}
    for image in table.images:
        by_class: dict[str, list[str]] = {}
        for p in paths:
            if image in p["images"]:
                for c in p["classes"]:
                    by_class.setdefault(c, []).append(p["path"])
        by_class = {c: by_class[c] for c in table.classes if c in by_class}
        rule = max((table.classes[c]["rule"] for c in by_class), key=RULES.index, default="drift")
        lock_only = rule == "drift" and "repo-revision" in by_class
        if rule == "drift":
            if lock_only:
                reason = f"Only repository revisions changed in {image}'s lockfile: the image must not change"
            else:
                reason = f"Nothing that can change {image} changed"
        else:
            why = [table.classes[c]["title"] for c in by_class if table.classes[c]["rule"] == rule]
            reason = f"{', '.join(why)} changed"
        images[image] = {
            "rule": rule,
            "reason": reason,
            "classes": by_class,
            "revision_only_lock_bump": lock_only,
        }

    inputs = any(i["rule"] != "drift" for i in images.values())
    # The Reproducibility workflow also builds for its own machinery, and for
    # a revision-only lock bump, to show the image indeed didn't change.
    machinery = any(r.fullmatch(p["path"]) for p in paths for r in table.check_paths)
    revisions = any("repo-revision" in p["classes"] for p in paths)
    return {
        "base": base,
        "head": head,
        "images": images,
        "paths": paths,
        "reproducibility_check": inputs or machinery or revisions,
    }


def summary(table: Table, result: dict) -> str:
    """Markdown, for a workflow's step summary."""
    out = [
        f"### Changes since `{result['base'][:12]}`",
        "",
        "| Image | If its `.vhd` changed | Why | Classes |",
        "| --- | --- | --- | --- |",
    ]
    for image, r in result["images"].items():
        classes = ", ".join(table.classes[c]["title"] for c in r["classes"]) or "none"
        out.append(f"| {image} | {r['rule']} | {r['reason']} | {classes} |")
    if result["paths"]:
        out += ["", "| Path | Classes | Images |", "| --- | --- | --- |"]
        for p in result["paths"]:
            classes = ", ".join(table.classes[c]["title"] for c in p["classes"])
            if p["unclassified"]:
                classes += " (not in release/inputs.toml)"
            out.append(f"| `{p['path']}` | {classes} | {', '.join(p['images'])} |")
    return "\n".join(out) + "\n"


def image_errors(images: list[str], tracked: set[str]) -> list[str]:
    """Where the image list and the image files disagree."""
    errors = []
    if len(set(images)) != len(images):
        errors.append(f"images lists an image twice: {images}")
    for image in images:
        if not IMAGE_NAME.fullmatch(image):
            errors.append(f"image {image!r}: names are alma<major version>, such as alma10")
        for name in (pattern.format(image=image) for pattern in IMAGE_FILES):
            if name not in tracked:
                errors.append(f"image {image}: no {name} (each image has {', '.join(IMAGE_FILES)})")
    for path in sorted(tracked):
        template = "/" not in path and path.endswith(".pkr.hcl") and path != "common.pkr.hcl"
        if template and path.removesuffix(".pkr.hcl") not in images:
            errors.append(f"{path}: a template for an image release/inputs.toml's images doesn't list")
    return errors


def check(table: Table, repo: Path) -> int:
    errors = list(table.errors)
    used = set()
    tracked = {p for p in git(repo, "ls-files", "-z").split("\0") if p}
    errors += image_errors(table.images, tracked)
    for path in sorted(tracked):
        found = table.lookup(path)
        used.update(e.index for e, _ in found)
        if not found:
            errors.append(f"{path}: not in release/inputs.toml; add it to the entry for its class")
        elif len(found) > 1:
            errors.append(f"{path}: in more than one entry: {'; '.join(e.label() for e, _ in found)}")
    for e in table.entries:
        if e.index not in used:
            errors.append(f"{e.label()}: matches no tracked file")
    for message in errors:
        print(f"ERROR: {message}", file=sys.stderr)
    if not errors:
        print(f"Every tracked file is in exactly one of {len(table.entries)} entries.")
    return 1 if errors else 0


def list_files(table: Table, repo: Path) -> int:
    for path in git(repo, "ls-files", "-z").split("\0"):
        if not path:
            continue
        found = table.lookup(path)
        if not found:
            print(f"{path}\t{UNCLASSIFIED} (unclassified)\t{','.join(table.images)}")
        for e, scope in found:
            classes = [e.cls] + [c for _, c in e.lines if c != e.cls]
            print(f"{path}\t{','.join(dict.fromkeys(classes))}\t{','.join(scope)}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", type=Path, default=Path.cwd(), help="a path in the repository (default: .)")
    sub = parser.add_subparsers(dest="command", required=True)
    c = sub.add_parser("classify", help="classify the changes between two commits (JSON)")
    c.add_argument("--merge-base", action="store_true", help="compare from the merge base of base and head")
    c.add_argument("--summary", type=Path, help="also append a Markdown summary to this file")
    c.add_argument("base")
    c.add_argument("head", nargs="?", default="HEAD")
    sub.add_parser("check", help="check that every tracked file is in exactly one entry")
    sub.add_parser("list", help="print each tracked file's classes and images")
    i = sub.add_parser("images", help="print the images, the one list of them")
    i.add_argument("--json", action="store_true", help="as a JSON array, for a workflow's fromJSON()")
    args = parser.parse_args()

    repo = Path(git(args.repo, "rev-parse", "--show-toplevel").strip())
    table = Table.load(repo / "release" / "inputs.toml")

    if args.command == "check":
        return check(table, repo)
    if table.errors:
        for message in table.errors:
            print(f"ERROR: {message}", file=sys.stderr)
        return 1
    if args.command == "list":
        return list_files(table, repo)
    if args.command == "images":
        print(json.dumps(table.images) if args.json else " ".join(table.images))
        return 0

    head = rev(repo, args.head)
    base = rev(repo, args.base)
    if args.merge_base:
        base = git(repo, "merge-base", base, head).strip()
    result = classify(table, repo, base, head)
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as f:
            f.write(summary(table, result))
    json.dump(result, sys.stdout, indent=2)
    print()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except subprocess.CalledProcessError as e:
        sys.exit(f"ERROR: {' '.join(e.cmd)} failed: {e.stderr.strip()}")
