#!/usr/bin/env python3
"""Report every difference between two snapshots of the same image's build.

Usage: compare.py [--check] [--summary FILE] <snapshot A> <snapshot B>

The snapshots are scripts/repro/snapshot.sh's output directories. The
report (Markdown) goes to stdout. With --check, it exits 1 when the two
builds' VHDs differ, byte for byte or in their content digests
(scripts/image-digest.sh), and 0 when both match, and says what differs in
one line on stderr; without, it exits 0 when it could compare them. The
content digest says which part of the image differs; the VHD's bytes are what
a release publishes.

Exit status 2 means the comparison couldn't be made (a damaged snapshot, a
bug, bad arguments), which is never a verdict: callers tell it from 1. The
report printed up to the failure still goes to stdout and the summary.

With --summary, the report is also appended to FILE (a workflow step's
$GITHUB_STEP_SUMMARY), cut to fit what's left of GitHub's 1 MiB limit for it;
stdout (the job's log) still gets all of it.
"""

import argparse
import contextlib
import difflib
import io
import json
import os
import sys
import traceback
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import release_common  # noqa: E402
from release_common import read_sums  # noqa: E402

# Exit statuses: DIFFERS is --check's verdict; ERROR (also release_common's
# fail() here, and argparse's usage error) is a comparison that wasn't made.
DIFFERS = 1
ERROR = 2
release_common.FAIL_STATUS = ERROR

# Build output that differs between any two builds, and isn't image content.
EXPECTED = {
    "build_info.yaml": "the build's time",
    "anaconda-post.log": "the build's throwaway SSH key",
    "oscap_arf.xml": "the scan's times",
    "oscap_report.html": "the scan's times",
    "SHA256SUMS": "it names the .vhd, which is named after the build",
}
DIFF_LINES = 60
MTIME_EXAMPLES = 40
# GitHub's limit on one step's summary, less a margin (the cut note and a
# closing fence need under 100 bytes of it).
SUMMARY_LIMIT = 1024 * 1024 - 1024
CUT_NOTE = "\n_The report is cut here to fit the step summary; the job's log has all of it._\n"


def read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def section(title: str) -> None:
    print(f"\n## {title}\n")


def text_diff(a: str, b: str, name: str, limit: int = DIFF_LINES) -> None:
    lines = list(difflib.unified_diff(a.splitlines(), b.splitlines(), f"A/{name}", f"B/{name}", lineterm="", n=1))
    if not lines:
        return
    print("```diff")
    for line in lines[:limit]:
        print(line[:300])
    if len(lines) > limit:
        print(f"... {len(lines) - limit} more diff lines")
    print("```")


def expected(name: str) -> str:
    if "content-digest/" in name:
        return ""
    why = EXPECTED.get(os.path.basename(name))
    return f" (expected: {why})" if why else ""


def small_files(a_dir: str, b_dir: str, names: list[str]) -> None:
    for name in names:
        a, b = read(os.path.join(a_dir, name)), read(os.path.join(b_dir, name))
        if a == b:
            print(f"- `{name}`: identical")
        else:
            print(f"- `{name}`: **differs**{expected(name)}")
            text_diff(a, b, name)


def load_manifest(path: str) -> dict:
    result = {}
    try:
        with open(path) as f:
            for line in f:
                e = json.loads(line)
                result[e["path"]] = e
    except FileNotFoundError:
        pass
    return result


def top(path: str, depth: int = 2) -> str:
    parts = path.split("/")
    return "/".join(parts[:depth]) if len(parts) > depth else os.path.dirname(path) or "."


def filesystem(a_dir: str, b_dir: str, fs: str) -> None:
    a = load_manifest(os.path.join(a_dir, "digest", "manifest", fs))
    b = load_manifest(os.path.join(b_dir, "digest", "manifest", fs))
    only_a = sorted(set(a) - set(b))
    only_b = sorted(set(b) - set(a))
    changed = []
    mtime_only = []
    for path in sorted(set(a) & set(b)):
        ea = {k: v for k, v in a[path].items() if k != "mtime"}
        eb = {k: v for k, v in b[path].items() if k != "mtime"}
        if ea != eb:
            changed.append(path)
        elif a[path]["mtime"] != b[path]["mtime"]:
            mtime_only.append(path)

    print(f"\n### {fs}\n")
    print(
        f"{len(a)} paths in A, {len(b)} in B. Only in A: {len(only_a)}. Only in B: {len(only_b)}. "
        f"Content or metadata differs: {len(changed)}. Only mtime differs: {len(mtime_only)}."
    )
    for label, paths in (("Only in A", only_a), ("Only in B", only_b)):
        if paths:
            print(f"\n{label}:\n")
            for p in paths[:100]:
                print(f"- `{p}`")
            if len(paths) > 100:
                print(f"- ... {len(paths) - 100} more")

    if changed:
        print("\nDiffering paths (excluding mtime):\n")
    for path in changed:
        ea, eb = a[path], b[path]
        fields = sorted(k for k in set(ea) | set(eb) if k != "mtime" and ea.get(k) != eb.get(k))
        detail = []
        for k in fields:
            if k == "sha256":
                detail.append(f"content (size {ea.get('size')} vs {eb.get('size')})")
            elif k == "xattrs":
                xa, xb = ea.get("xattrs", {}), eb.get("xattrs", {})
                keys = sorted(x for x in set(xa) | set(xb) if xa.get(x) != xb.get(x))
                detail.append("xattrs " + ", ".join(f"{x}: {xa.get(x)!r} vs {xb.get(x)!r}" for x in keys))
            elif k != "size":
                detail.append(f"{k}: {ea.get(k)!r} vs {eb.get(k)!r}")
        print(f"- `{path}`: {'; '.join(detail)}")

    if mtime_only:
        groups = Counter(top(p) for p in mtime_only)
        print("\nOnly mtime differs, by directory:\n")
        for d, n in groups.most_common(30):
            print(f"- `{d}`: {n}")
        print("\nExamples (A mtime, B mtime, in seconds):\n")
        for p in mtime_only[:MTIME_EXAMPLES]:
            print(f"- `{p}`: {a[p]['mtime'] / 1e9:.3f} vs {b[p]['mtime'] / 1e9:.3f}")


def digests(a_dir: str, b_dir: str) -> bool:
    """Report the content digests; return whether they match."""
    a = read(os.path.join(a_dir, "digest", "DIGEST")).strip()
    b = read(os.path.join(b_dir, "digest", "DIGEST")).strip()
    same = bool(a) and a == b
    print(f"- A: `{a or 'missing'}`")
    print(f"- B: `{b or 'missing'}`")
    if same:
        print("\n**Identical.** Both builds produced the same image content.")
        return True
    print("\n**The content digests differ.** Differing parts:\n")

    def sums(d: str) -> dict:
        return read_sums(os.path.join(d, "digest", "SHA256SUMS"), missing_ok=True)

    sa, sb = sums(a_dir), sums(b_dir)
    for name in sorted(set(sa) | set(sb)):
        if sa.get(name) != sb.get(name):
            print(f"- `{name}`")
    return False


def file_sums(snapshot: str) -> dict:
    """files.sha256 as {name: digest}."""
    return read_sums(os.path.join(snapshot, "files.sha256"), missing_ok=True)


def report(a_dir: str, b_dir: str) -> tuple[bool, bool]:
    """Print the report; return whether the content digests and the VHDs match."""
    print("# Reproducibility report")

    section("Content digest")
    same = digests(a_dir, b_dir)

    section("Build output files")
    fa = file_sums(a_dir)
    fb = file_sums(b_dir)

    # Build directories are named after the build, so compare by suffix.
    def norm(d: dict) -> dict:
        out = {}
        for name, h in d.items():
            base = os.path.basename(name)
            if base.endswith(".vhd"):
                base = "<build>.vhd"
            out[os.path.join(os.path.dirname(name), base)] = h
        return out

    fa, fb = norm(fa), norm(fb)
    same_vhd = fa.get("./<build>.vhd") is not None and fa.get("./<build>.vhd") == fb.get("./<build>.vhd")
    print(f"The VHDs are {'byte for byte identical' if same_vhd else '**not identical**'}.\n")
    print("| file | identical |")
    print("|---|---|")
    for name in sorted(set(fa) | set(fb)):
        same_file = fa.get(name) == fb.get(name)
        print(f"| `{name}` | {'yes' if same_file else '**no**' + expected(name)} |")

    section("Disk layout")
    layout = os.path.join("digest", "layout")
    small_files(
        os.path.join(a_dir, layout),
        os.path.join(b_dir, layout),
        ["partitions.txt", "blkid.txt", "lvm.txt", "raw.sha256"],
    )

    section("Build evidence")
    ev_a = os.path.join(a_dir, "evidence")
    names = sorted(os.listdir(ev_a)) if os.path.isdir(ev_a) else []
    small_files(ev_a, os.path.join(b_dir, "evidence"), names)

    section("Filesystems")

    def listdir(d: str) -> set:
        return set(os.listdir(d)) if os.path.isdir(d) else set()

    manifests = os.path.join("digest", "manifest")
    for fs in sorted(listdir(os.path.join(a_dir, manifests)) | listdir(os.path.join(b_dir, manifests))):
        filesystem(a_dir, b_dir, fs)

    return same, same_vhd


def append_summary(path: str, markdown: str) -> None:
    """Append as much of the report as fits in the step summary's limit.

    The cut is at a line boundary, so it never splits a UTF-8 character. A
    code block the cut leaves open is closed: an odd number of lines starting
    with ``` means one is open. That holds because no line inside a block
    starts with ```: the only blocks are text_diff's unified diffs, whose
    lines start with +, -, a space or @.
    """
    used = os.path.getsize(path) if os.path.exists(path) else 0
    data = markdown.encode("utf-8")
    room = SUMMARY_LIMIT - used
    if len(data) > room:
        cut = data[: max(room, 0)]
        text = cut[: cut.rfind(b"\n") + 1].decode("utf-8")
        if sum(1 for line in text.splitlines() if line.startswith("```")) % 2:
            text += "```\n"
        markdown = text + CUT_NOTE
    with open(path, "a", encoding="utf-8") as f:
        f.write(markdown)


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    p.add_argument("--check", action="store_true", help="exit 1 when the VHDs or their content digests differ")
    p.add_argument("--summary", metavar="FILE", help="also append the report, cut to fit, to this step summary")
    p.add_argument("a_dir", metavar="A")
    p.add_argument("b_dir", metavar="B")
    args = p.parse_args()

    # Buffered so the summary can be cut to fit; written out even when the
    # report fails part-way, since that's when the partial report helps most.
    out = io.StringIO()
    try:
        with contextlib.redirect_stdout(out):
            same, same_vhd = report(args.a_dir, args.b_dir)
    except Exception:
        traceback.print_exc()
        sys.exit(ERROR)
    finally:
        sys.stdout.write(out.getvalue())
        sys.stdout.flush()
        if args.summary:
            append_summary(args.summary, out.getvalue())

    if args.check and not (same and same_vhd):
        what = []
        if not same_vhd:
            what.append("the VHDs aren't byte for byte identical")
        if not same:
            what.append("the content digests differ")
        print(f"compare.py: {' and '.join(what)}", file=sys.stderr)
        sys.exit(DIFFERS)


if __name__ == "__main__":
    main()
