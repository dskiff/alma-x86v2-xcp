"""Helpers shared by the release and reproducibility scripts.

Used by release-check.py, release-inputs.py, release-json.py,
release-ledger.py, repro/preview.py and repro/compare.py; none of them is
build tooling, so this file is "not an input" in release/inputs.toml (and
part of the Reproducibility check's machinery). Keep build tooling's helpers
out of it: a change here would then hold releases.

The name has an underscore so the scripts can `import release_common`; the
repro/ scripts put scripts/ on sys.path first. Python 3.9 or later.
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import NoReturn

SHA256 = re.compile(r"^[0-9a-f]{64}$")

# fail()'s exit status. release-check.py sets 2, which its tests and docs call
# "the check's error"; everything else exits 1.
FAIL_STATUS = 1


def fail(msg: str) -> NoReturn:
    """Print "<script>: msg" to stderr and exit with FAIL_STATUS."""
    print(f"{Path(sys.argv[0]).stem}: {msg}", file=sys.stderr)
    sys.exit(FAIL_STATUS)


def load(name: str, path: Path):
    """Import a sibling script whose file name has a hyphen (release-ledger.py) as a module."""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses look their module up
    spec.loader.exec_module(module)
    return module


def git(repo: Path, *args: str) -> str:
    """git's stdout; raises CalledProcessError (with stderr) when it fails."""
    return subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout


def rev(repo: Path, ref: str) -> str:
    """The full SHA of the commit ref names."""
    return git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def is_ancestor(repo: Path, commit: str, of: str) -> bool:
    """Whether commit is in of's history. False for a commit the repo doesn't have, too."""
    p = subprocess.run(["git", "-C", str(repo), "merge-base", "--is-ancestor", commit, of], capture_output=True)
    return p.returncode == 0


def read_sums(path: Path | str, *, missing_ok: bool = False) -> dict[str, str]:
    """A sha256sum output file (SHA256SUMS, files.sha256) as {file name: digest}.

    Fails on a line that isn't "<sha256>  <name>". With missing_ok, a missing
    file is an empty dict.
    """
    try:
        text = Path(path).read_text(encoding="utf-8")
    except FileNotFoundError:
        if missing_ok:
            return {}
        raise
    sums = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        digest, _, name = line.partition("  ")
        if not SHA256.match(digest) or not name:
            fail(f"{path}: bad line {line!r}")
        sums[name] = digest
    return sums


def parse_runner(text: str) -> dict[str, str]:
    """scripts/repro/runner-info.sh's "key: value" lines as a dict, in order."""
    info = {}
    for line in text.splitlines():
        key, sep, value = line.partition(": ")
        if sep:
            info[key] = value
    return info


def read_snapshot(snapshot: Path) -> dict[str, str] | None:
    """The .vhd's SHA-256 and the content digest of scripts/repro/snapshot.sh's output.

    None when files.sha256 or digest/DIGEST is missing: snapshot.sh writes
    them only for a finished build.
    """
    sums = snapshot / "files.sha256"
    digest = snapshot / "digest" / "DIGEST"
    if not sums.is_file() or not digest.is_file():
        return None
    vhd = [d for name, d in read_sums(sums).items() if name.endswith(".vhd")]
    if len(vhd) != 1:
        fail(f"{sums} doesn't list exactly one .vhd")
    return {"vhd_sha256": vhd[0], "content_digest": digest.read_text().strip()}


# GitHub, through gh api: the one GitHub client the scripts use. gh reads the
# token from GH_TOKEN (the workflow's, or the release App's where a step
# writes what only the App may) and adds the API version and auth headers.

# The contents API's media type for a file's bytes, not its JSON description.
RAW = "application/vnd.github.raw+json"
HTTP_STATUS = re.compile(r"\(HTTP ([0-9]{3})\)")


def gh_call(
    method: str, path: str, body: object = None, *, text: bool = False, accept: str | None = None
) -> tuple[int, object]:
    """GitHub's answer to one API call, as (HTTP status, decoded body).

    A call that succeeds reports 200 (gh doesn't say which 2xx it was). One
    that GitHub refused reports its status, with the error's body, so the
    caller can tell a 404 or a 422 apart. With text, a successful call's body
    is returned as text rather than decoded as JSON (a job's log, or a file
    asked for with accept=RAW). Raises
    RuntimeError when gh fails without an HTTP status: no token, no network.
    """
    cmd = ["gh", "api", "--method", method, path]
    if accept:
        cmd += ["-H", f"Accept: {accept}"]
    if body is not None:
        cmd += ["--input", "-"]
    # Without a body, gh gets no stdin rather than the caller's.
    stdin = {"stdin": subprocess.DEVNULL} if body is None else {"input": json.dumps(body)}
    p = subprocess.run(cmd, **stdin, capture_output=True, text=True, encoding="utf-8")
    if p.returncode == 0:
        if text:
            return 200, p.stdout
        return 200, json.loads(p.stdout) if p.stdout.strip() else None
    # On an HTTP error gh prints the response's body to stdout and
    # "gh: <message> (HTTP <status>)" to stderr.
    m = HTTP_STATUS.search(p.stderr)
    if not m:
        raise RuntimeError(f"gh api {method} {path}: {p.stderr.strip() or p.stdout.strip() or 'failed'}")
    try:
        data = json.loads(p.stdout) if p.stdout.strip() else None
    except json.JSONDecodeError:
        data = p.stdout.strip()
    return int(m.group(1)), data


def gh(method: str, path: str, body: object = None) -> object:
    """The decoded body of a call that must succeed; RuntimeError otherwise."""
    status, data = gh_call(method, path, body)
    if status >= 300:
        raise RuntimeError(f"gh api {method} {path}: HTTP {status}: {data}")
    return data


def gh_exists(path: str) -> bool:
    """Whether a GET finds the resource: False on a 404, RuntimeError on any other failure."""
    status, data = gh_call("GET", path)
    if status == 404:
        return False
    if status >= 300:
        raise RuntimeError(f"gh api GET {path}: HTTP {status}: {data}")
    return True


def gh_text(path: str) -> str:
    """A GET's raw text, or "" when it fails for any reason (a best-effort read)."""
    try:
        status, data = gh_call("GET", path, text=True)
    except RuntimeError:
        return ""
    return data if status < 300 and isinstance(data, str) else ""
