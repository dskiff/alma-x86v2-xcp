#!/usr/bin/env python3
"""Keep the image-digests ledger: every build of main's images, by commit.

The ledger is ledger.jsonl on the orphan branch image-digests, one JSON object
per line, only ever appended to. Each entry records one image built from one
commit: its .vhd's SHA-256 and content digest, what built it (a release, or a
check build) and on what runner. The release check attributes an image's
change since a release commit by commit from it (scripts/release-check.py):
a commit whose first build left the image as it was needs nothing. So the
ledger bears on what releases, and only the release App may append to it
(rulesets), never rewrite it.

Usage:
  release-ledger.py from-release --tag TAG --commit SHA RELEASE_JSON > entries.jsonl
      One entry per image of a published release (scripts/release-json.py).
      Fails unless the release is that tag, of that commit.
  release-ledger.py fetch OUT
      Writes the ledger as it is on GitHub to OUT. Before the first release
      creates the branch, the ledger is empty: OUT is an empty file. Any other
      failure to read it fails. Needs GH_TOKEN (contents: read) and GH_REPO.
  release-ledger.py append ENTRIES
      Appends the entries to the ledger on GitHub, creating the branch the
      first time. Needs GH_TOKEN (contents: write) and GH_REPO (owner/name).

Both talk to GitHub through gh api (release_common's client).

An entry, one line in the file:
  {"schema": 1, "kind": "build", "commit": "<sha>", "image": "alma9",
   "vhd_sha256": "...", "content_digest": "...", "almalinux": "9.7",
   "source": "release" or "check", "tag": "v0.20261207.0" or null,
   "run_url": "...", "recorded_at": "2026-12-07T09:51:02Z",
   "runner": {"image_os": ..., ...}}

"kind" is always "build"; the ledger has no other kind of entry.

append writes through GitHub's Git database API: it reads the branch's head,
adds the lines to the file, and moves the branch to a new commit whose parent
is that head, without force. If another run moved the branch in between, the
update is refused and it starts again from the new head, so concurrent runs
can't drop each other's lines; any other refusal, such as a ruleset's, fails
with GitHub's message. An entry the ledger already has (same build record;
see KEY) isn't appended again, so re-running a job is safe. It also refuses
to write when the file on the branch no longer parses.

The workflows append with the release App's token, the one token rulesets
let write the branch. Unlike GITHUB_TOKEN's, an App's pushes start
workflows: none starts on a push to image-digests, and none should.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

from release_common import RAW, fail, gh_call

BRANCH = "image-digests"
FILE = "ledger.jsonl"
README = """\
# image-digests

The ledger of every build of this repository's images on main, by commit:
`ledger.jsonl`, one JSON object per line, append-only. The release workflow
appends to it; see `scripts/release-ledger.py` on main for the format.

This branch shares no history with main. Don't merge it, rebase it or push to
it by hand.
"""

SHA1 = re.compile(r"^[0-9a-f]{40}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")
SOURCES = ("release", "check")
# Only full releases are recorded; a check build has no tag. The same pattern
# as scripts/release-version.sh's, which owns the tag scheme;
# tests/test_release_version.py checks the two agree.
RELEASE_TAG = re.compile(r"^v0\.[1-9][0-9]{7}\.(0|[1-9][0-9]*)$")
RUN_URL = re.compile(r"^https://[A-Za-z0-9.-]+/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/actions/runs/[0-9]+$")
ALMALINUX = re.compile(r"^[0-9]+\.[0-9]+$")
RUNNER_KEY = re.compile(r"^[a-z0-9_]{1,64}$")
RUNNER_VALUE = re.compile(r"^[\x20-\x7e]{0,500}$")


def now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def make_entry(
    *,
    commit: str,
    image: str,
    vhd_sha256: str,
    content_digest: str,
    source: str,
    almalinux: str,
    run_url: str,
    runner: dict[str, str],
    tag: str | None = None,
) -> dict[str, object]:
    entry = {
        "schema": 1,
        "kind": "build",
        "commit": commit,
        "image": image,
        "vhd_sha256": vhd_sha256,
        "content_digest": content_digest,
        "almalinux": almalinux,
        "source": source,
        "tag": tag,
        "run_url": run_url,
        "recorded_at": now(),
        "runner": runner,
    }
    problem = validate(entry)
    if problem:
        fail(problem)
    return entry


def validate(entry: object) -> str | None:
    """Why an entry is invalid, or None."""
    if not isinstance(entry, dict):
        return "an entry isn't a JSON object"
    if entry.get("schema") != 1:
        return f"unknown schema {entry.get('schema')!r}"
    if entry.get("kind") != "build":
        return f"unknown kind {entry.get('kind')!r}"
    if not SHA1.match(str(entry.get("commit"))):
        return f"commit {entry.get('commit')!r} isn't a full SHA"
    if not re.fullmatch(r"alma[0-9]+", str(entry.get("image"))):
        return f"image {entry.get('image')!r} isn't alma<N>"
    for key in ("vhd_sha256", "content_digest"):
        if not SHA256.match(str(entry.get(key))):
            return f"{key} {entry.get(key)!r} isn't a SHA-256 digest"
    if entry.get("source") not in SOURCES:
        return f"source {entry.get('source')!r} isn't one of {', '.join(SOURCES)}"
    tag = entry.get("tag")
    if entry["source"] == "release" and not (isinstance(tag, str) and RELEASE_TAG.fullmatch(tag)):
        return f"tag {tag!r} isn't a full release's v0.YYYYMMDD.N"
    if entry["source"] == "check" and tag is not None:
        return f"a check build has a tag, {tag!r}"
    run_url = entry.get("run_url")
    if not (isinstance(run_url, str) and RUN_URL.match(run_url)):
        return f"run_url {run_url!r} isn't a workflow run's URL"
    almalinux = entry.get("almalinux")
    if not (isinstance(almalinux, str) and ALMALINUX.match(almalinux)):
        return f"almalinux {almalinux!r} isn't X.Y"
    runner = entry.get("runner")
    if not isinstance(runner, dict):
        return "runner isn't a JSON object"
    for k, v in runner.items():
        if not RUNNER_KEY.match(k) or not (isinstance(v, str) and RUNNER_VALUE.match(v)):
            return f"runner {k!r}: {v!r} isn't a short line of printable ASCII"
    if not isinstance(entry.get("recorded_at"), str):
        return "an entry has no recorded_at"
    return None


def parse_ledger(text: str, where: str) -> list[dict[str, object]]:
    entries = []
    for n, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            fail(f"{where}:{n}: blank line")
        try:
            entry = json.loads(line)
        except json.JSONDecodeError as e:
            fail(f"{where}:{n}: {e}")
        problem = validate(entry)
        if problem:
            fail(f"{where}:{n}: {problem}")
        entries.append(entry)
    if text and not text.endswith("\n"):
        fail(f"{where}: the last line has no newline")
    return entries


def from_release(path: str, tag: str, commit: str) -> list[dict[str, object]]:
    with open(path, encoding="utf-8") as f:
        release = json.load(f)
    if release.get("schema") != 1:
        fail(f"{path}: unknown schema {release.get('schema')!r}")
    if release.get("tag") != tag:
        fail(f"{path} is for {release.get('tag')!r}, not {tag}")
    if release.get("commit") != commit:
        fail(f"{path} is for commit {release.get('commit')!r}, not {commit}")
    return [
        make_entry(
            commit=release["commit"],
            image=image,
            vhd_sha256=rec["vhd"]["sha256"],
            content_digest=rec["content_digest"],
            source="release",
            tag=release["tag"],
            almalinux=rec["almalinux"],
            run_url=release["run_url"],
            runner=rec["runner"],
        )
        for image, rec in release["images"].items()
    ]


def dump(entries: list[dict[str, object]]) -> str:
    return "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries)


class GitHub:
    """GitHub's REST API for one repository, through gh api."""

    def __init__(self, repo: str) -> None:
        self.base = f"repos/{repo}"

    def call(self, method: str, path: str, body: object = None) -> tuple[int, object]:
        try:
            return gh_call(method, self.base + path, body)
        except RuntimeError as e:
            fail(str(e))

    def ok(self, method: str, path: str, body: object = None) -> object:
        status, data = self.call(method, path, body)
        if status >= 300:
            fail(f"{method} {path}: HTTP {status}: {data}")
        return data

    def text(self, path: str) -> tuple[int, object]:
        """A file's contents (RAW), as (status, text or the error's body)."""
        try:
            return gh_call("GET", self.base + path, text=True, accept=RAW)
        except RuntimeError as e:
            fail(str(e))


def repo() -> GitHub:
    if not os.environ.get("GH_TOKEN"):
        fail("set GH_TOKEN")
    return GitHub(os.environ.get("GH_REPO") or fail("set GH_REPO"))


def fetch(out: str) -> None:
    status, data = repo().text(f"/contents/{FILE}?ref={BRANCH}")
    if status == 404:
        # No branch yet (no release has written it), or no file on it.
        text = ""
        print(f"There's no {BRANCH}:{FILE} yet; the ledger is empty", file=sys.stderr)
    elif status >= 300:
        fail(f"GET {BRANCH}:{FILE}: HTTP {status}: {data}")
    else:
        text = str(data)
        # Not parsed here: the reader judges a ledger that doesn't parse.
        lines = text.count("\n")
        print(f"The ledger has {lines} entries", file=sys.stderr)
    Path(out).write_text(text, encoding="utf-8")


# What makes two entries the same build record: a re-run of the same job
# appends nothing twice, while two runs that built the same commit both count.
KEY = ("commit", "image", "source", "tag", "run_url", "vhd_sha256", "content_digest")


def key(entry: dict[str, object]) -> tuple[object, ...]:
    return tuple(entry.get(k) for k in KEY)


def append_once(gh: GitHub, entries: list[dict[str, object]]) -> bool:
    """Appends once; False when the branch moved in between and it should start again."""
    status, ref = gh.call("GET", f"/git/ref/heads/{BRANCH}")
    if status == 404:
        head = None
        old = ""
        files = {"README.md": README}
    elif status == 200:
        head = ref["object"]["sha"]
        commit = gh.ok("GET", f"/git/commits/{head}")
        tree = gh.ok("GET", f"/git/trees/{commit['tree']['sha']}")
        blobs = [t for t in tree["tree"] if t["path"] == FILE and t["type"] == "blob"]
        if blobs:
            blob = gh.ok("GET", f"/git/blobs/{blobs[0]['sha']}")
            old = base64.b64decode(blob["content"]).decode()
        else:
            old = ""
        files = {}
    else:
        fail(f"GET the {BRANCH} branch: HTTP {status}: {ref}")

    seen = {key(e) for e in parse_ledger(old, f"{BRANCH}:{FILE}")}
    entries = [e for e in entries if key(e) not in seen]
    if not entries:
        print(f"{BRANCH}:{FILE} already has every entry; nothing to append")
        return True
    new = dump(entries)
    files[FILE] = old + new
    tree = gh.ok(
        "POST",
        "/git/trees",
        {
            **({"base_tree": commit["tree"]["sha"]} if head else {}),
            "tree": [{"path": p, "mode": "100644", "type": "blob", "content": c} for p, c in files.items()],
        },
    )
    count = len(entries)
    message = f"Record {count} build{'s' if count != 1 else ''}\n\n" + "".join(
        f"{e['image']} {str(e['commit'])[:12]} {e['source']} {e.get('tag') or ''}".rstrip() + "\n" for e in entries
    )
    parents = [head] if head else []
    created = gh.ok("POST", "/git/commits", {"message": message, "tree": tree["sha"], "parents": parents})

    if head is None:
        status, data = gh.call("POST", "/git/refs", {"ref": f"refs/heads/{BRANCH}", "sha": created["sha"]})
    else:
        status, data = gh.call("PATCH", f"/git/refs/heads/{BRANCH}", {"sha": created["sha"], "force": False})
    if status < 300:
        print(f"Appended {count} entries to {BRANCH}:{FILE} in {created['sha']}")
        return True
    if moved(status, data):
        print(f"{BRANCH} moved while appending (HTTP {status}); trying again", file=sys.stderr)
        return False
    fail(f"update {BRANCH}: HTTP {status}: {data}")
    return False


def moved(status: int, data: object) -> bool:
    """Whether a refused ref update means the branch moved, rather than, say,
    a ruleset or the token's permissions refusing it, which GitHub also
    reports as 422."""
    message = str(data.get("message", "")) if isinstance(data, dict) else ""
    if status == 409:
        return True
    return status == 422 and ("fast forward" in message.lower() or "already exists" in message.lower())


def append(path: str) -> None:
    with open(path, encoding="utf-8") as f:
        new = f.read()
    if not new.strip():
        fail(f"{path} has no entries")
    entries = parse_ledger(new, path)
    gh = repo()
    for attempt in range(5):
        if append_once(gh, entries):
            return
        time.sleep(2 + 3 * attempt)
    fail(f"gave up appending after 5 attempts: {BRANCH} kept moving")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("from-release")
    r.add_argument("--tag", required=True, help="fail unless release.json is for this tag")
    r.add_argument("--commit", required=True, help="fail unless release.json is for this commit")
    r.add_argument("release_json")
    f = sub.add_parser("fetch")
    f.add_argument("out", help="where to write ledger.jsonl (empty when there's no ledger yet)")
    a = sub.add_parser("append")
    a.add_argument("entries")
    args = p.parse_args()

    if args.cmd == "from-release":
        sys.stdout.write(dump(from_release(args.release_json, args.tag, args.commit)))
    elif args.cmd == "fetch":
        fetch(args.out)
    else:
        append(args.entries)


if __name__ == "__main__":
    main()
