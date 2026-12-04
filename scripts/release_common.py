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
# "the check's error", and repro/compare.py 2, to keep "couldn't compare" apart
# from its "differs" (1); everything else exits 1.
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


OS_RELEASE_VERSION = re.compile(r'^VERSION_ID="?([0-9]+\.[0-9]+)"?$', re.M)


def almalinux_version(os_release: Path) -> str:
    """The AlmaLinux version (X.Y) an image installed: VERSION_ID in its
    os-release, as the build evidence keeps it. fail() when the file or the
    line isn't there.

    The one parser: release.yml's Package step names the assets after it
    (through this file's almalinux-version verb), and release-check.py
    records it in ledger entries.
    """
    m = OS_RELEASE_VERSION.search(os_release.read_text()) if os_release.is_file() else None
    if m is None:
        fail(f"{os_release} has no VERSION_ID")
    return m.group(1)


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


# GitHub, through gh api: the one GitHub client the scripts use. gh finds the
# token (GH_TOKEN in the workflows: the job's, or the release App's where a
# step writes what only the App may) and adds the API version and auth
# headers. gh comes with the runner image, unpinned, so this reads only the
# parts of its output that are HTTP: with --include, stdout is the response's
# status line, headers, a blank line and the body, for errors too. gh's
# human-readable stderr is used only as the message when there's no response.
# Checked against gh 2.89.0.

# The contents API's media type for a file's bytes, not its JSON description.
RAW = "application/vnd.github.raw+json"
# Seconds to wait for gh, per call. A stalled connection otherwise holds the
# job, with whatever token it has, until the job's timeout.
GH_TIMEOUT = 60
STATUS_LINE = re.compile(rb"^HTTP/[0-9.]+ ([0-9]{3})(?: |\r?$)")


def split_response(out: bytes) -> tuple[int | None, bytes]:
    """gh api --include's stdout as (status, body); (None, b"") when it has no response."""
    lines = out.split(b"\n")
    m = STATUS_LINE.match(lines[0])
    if not m:
        return None, b""
    for n, line in enumerate(lines[1:], 1):
        if line in (b"", b"\r"):
            return int(m.group(1)), b"\n".join(lines[n + 1 :])
    return int(m.group(1)), b""


def gh_call(
    method: str,
    path: str,
    body: object = None,
    *,
    text: bool = False,
    accept: str | None = None,
    errors: str = "strict",
    timeout: float = GH_TIMEOUT,
) -> tuple[int, object]:
    """GitHub's answer to one API call: (HTTP status, body).

    The status is the response's own, success or not, so callers can tell a
    201 from a 200 and a 404 from a 422. A successful call's body is decoded
    JSON (None when empty), or with text, its text exactly as sent (no
    newline translation), decoded as UTF-8 with the given errors handling
    (a job's log, or a file asked for with accept=RAW). An error's body is
    its JSON when it is JSON, else its text.

    Raises RuntimeError when there is no HTTP response to report (no token,
    no network, gh missing or past the timeout), or when a successful body
    can't be decoded as asked.
    """
    cmd = ["gh", "api", "--include", "--method", method, path]
    if accept:
        cmd += ["-H", f"Accept: {accept}"]
    if body is not None:
        cmd += ["--input", "-"]
    # Without a body, gh gets no stdin rather than the caller's.
    stdin = {"stdin": subprocess.DEVNULL} if body is None else {"input": json.dumps(body).encode()}
    where = f"gh api {method} {path}"
    try:
        p = subprocess.run(cmd, **stdin, capture_output=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{where}: no answer in {timeout} s") from None
    except OSError as e:
        raise RuntimeError(f"{where}: {e}") from None
    status, raw = split_response(p.stdout)
    if status is None:
        stderr = p.stderr.decode("utf-8", "replace").strip()
        raise RuntimeError(f"{where}: {stderr or f'exit status {p.returncode}, and no response'}")
    if status < 300:
        try:
            if text:
                return status, raw.decode("utf-8", errors)
            return status, json.loads(raw) if raw.strip() else None
        except ValueError as e:  # UnicodeDecodeError and JSONDecodeError both are
            raise RuntimeError(
                f"{where}: HTTP {status}, but the body isn't {'UTF-8' if text else 'JSON'}: {e}"
            ) from None
    try:
        return status, json.loads(raw) if raw.strip() else None
    except ValueError:
        return status, raw.decode("utf-8", "replace").strip()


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


def gh_text(path: str, timeout: float = 300) -> str:
    """A GET's text, or "" when it fails for any reason: a best-effort read,
    such as a job's log. Bytes that aren't UTF-8 are replaced, not fatal."""
    try:
        status, data = gh_call("GET", path, text=True, errors="replace", timeout=timeout)
    except RuntimeError:
        return ""
    return data if status < 300 else ""


# For the workflows' shell steps: python3 scripts/release_common.py almalinux-version FILE
if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] != "almalinux-version":
        print("Usage: release_common.py almalinux-version <os-release>", file=sys.stderr)
        sys.exit(2)
    print(almalinux_version(Path(sys.argv[2])))
