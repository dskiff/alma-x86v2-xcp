"""A fake `gh api` for testing the RPM lock scripts and workflow steps.

Fake(dir) puts a `gh` on a PATH that answers `gh api <path> [--jq <filter>]`
from fixtures, so tests can run scripts/release/rpm-lock-run.sh and the
workflows' inline `run:` blocks (cut out with run_block) without GitHub.

- GET <path>: the fixture set with fixture(path, data); a missing one fails
  with exit 1, as gh does on an HTTP error.
- POST git/blobs: answers the git blob sha of the posted content, as GitHub
  does. POST git/trees and git/commits: a new sha each.
- PATCH git/refs/heads/<branch>: the next of patch_outcomes(): "ok" moves the
  branch's ref fixture to the posted sha; "nff <sha>" refuses it as not a
  fast forward and moves the branch to <sha> instead, as a push by someone
  else would; anything else is refused with that text.

Every call is logged ("<METHOD> <path>"), and every posted body kept, in
order, for the test to read.
"""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
from pathlib import Path

GH = r"""#!/usr/bin/env python3
import hashlib, json, os, subprocess, sys

state = os.environ["FAKE_GH_STATE"]
args = sys.argv[1:]
assert args[0] == "api", args
path, jq, method, fields, stdin_body, silent = None, None, "GET", {}, None, False
i = 1
while i < len(args):
    a = args[i]
    if a == "--jq":
        jq = args[i + 1]
        i += 2
    elif a == "-X":
        method = args[i + 1]
        i += 2
    elif a in ("-f", "-F"):
        k, _, v = args[i + 1].partition("=")
        fields[k] = v
        i += 2
    elif a == "--input":
        stdin_body = sys.stdin.read() if args[i + 1] == "-" else open(args[i + 1]).read()
        i += 2
    elif a == "--silent":
        silent = True
        i += 1
    elif a.startswith("-"):
        i += 1
    else:
        path = path or a
        i += 1
if method == "GET" and (fields or stdin_body):
    method = "POST"


def name(p):
    return os.path.join(state, "fixtures", p.replace("/", "_").replace("?", "_"))


def counter():
    f = os.path.join(state, "counter")
    n = int(open(f).read()) + 1 if os.path.exists(f) else 1
    open(f, "w").write(str(n))
    return "%040x" % (0xF000 + n)


with open(os.path.join(state, "log"), "a") as log:
    log.write(f"{method} {path}\n")
if stdin_body is not None or fields:
    with open(os.path.join(state, "bodies"), "a") as f:
        f.write(json.dumps({"path": path, "body": json.loads(stdin_body) if stdin_body else fields}) + "\n")


def answer(data):
    if silent:
        sys.exit(0)
    if jq is None:
        sys.stdout.buffer.write(data)
        sys.exit(0)
    sys.exit(subprocess.run(["jq", "-r", "-c", jq], input=data).returncode)


if method == "POST" and path.endswith("/git/blobs"):
    content = json.loads(stdin_body)["content"].encode()
    sha = hashlib.sha1(b"blob %d\0" % len(content) + content).hexdigest()
    answer(json.dumps({"sha": sha}).encode())
if method == "POST" and (path.endswith("/git/trees") or path.endswith("/git/commits")):
    answer(json.dumps({"sha": counter()}).encode())
if method == "POST" and path == "graphql":
    answer(json.dumps({"data": {}}).encode())
if method == "PATCH":
    f = os.path.join(state, "patch_outcomes")
    outcomes = open(f).read().splitlines()
    outcome, rest = outcomes[0], outcomes[1:]
    open(f, "w").write("".join(o + "\n" for o in rest))
    branch = path.split("/git/refs/heads/", 1)[1]
    ref = name(path.split("/git/refs/heads/", 1)[0] + "/git/ref/heads/" + branch) + ".json"
    if outcome == "ok":
        open(ref, "w").write(json.dumps({"object": {"sha": fields["sha"]}}))
        sys.exit(0)
    if outcome.startswith("nff "):
        open(ref, "w").write(json.dumps({"object": {"sha": outcome[4:]}}))
        print("gh: Update is not a fast forward (HTTP 422)", file=sys.stderr)
        sys.exit(1)
    print(f"gh: {outcome}", file=sys.stderr)
    sys.exit(1)
for ext in (".json", ".bin"):
    if os.path.exists(name(path) + ext):
        answer(open(name(path) + ext, "rb").read())
print(f"gh: no fixture for {path} (HTTP 404)", file=sys.stderr)
sys.exit(1)
"""


class Fake:
    def __init__(self, root: Path, repo: str = "o/r"):
        self.root = root
        self.repo = repo
        (root / "fixtures").mkdir(parents=True)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(GH)
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FAKE_GH_STATE": str(root),
            "GITHUB_REPOSITORY": repo,
            "GH_TOKEN": "x",
        }

    def fixture(self, path: str, data) -> None:
        """What GET <path> answers: JSON for data, or bytes as they are."""
        name = self.root / "fixtures" / path.replace("/", "_").replace("?", "_")
        if isinstance(data, bytes):
            name.with_name(name.name + ".bin").write_bytes(data)
        else:
            name.with_name(name.name + ".json").write_text(json.dumps(data))

    def remove(self, path: str) -> None:
        name = self.root / "fixtures" / path.replace("/", "_").replace("?", "_")
        name.with_name(name.name + ".json").unlink()

    def patch_outcomes(self, *outcomes: str) -> None:
        (self.root / "patch_outcomes").write_text("".join(o + "\n" for o in outcomes))

    def log(self) -> list[str]:
        f = self.root / "log"
        return f.read_text().splitlines() if f.exists() else []

    def bodies(self) -> list[dict]:
        f = self.root / "bodies"
        return [json.loads(line) for line in f.read_text().splitlines()] if f.exists() else []

    def run(self, args: list[str], env: dict | None = None, cwd=None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(args, env={**self.env, **(env or {})}, capture_output=True, text=True, cwd=cwd)


def run_block(path: Path, step: str) -> str:
    """The `run: |` script of the step named step in a workflow file, as
    GitHub hands it to the shell (indentation removed)."""
    lines = path.read_text().splitlines()
    starts = [n for n, line in enumerate(lines) if re.fullmatch(rf"\s*- name: {re.escape(step)}", line)]
    if len(starts) != 1:
        raise ValueError(f"expected one step named {step!r}, found {len(starts)}")
    n = starts[0] + 1
    step_indent = len(lines[starts[0]]) - len(lines[starts[0]].lstrip()) + 2
    while not re.fullmatch(r"\s*run: \|", lines[n]):
        if lines[n].strip() and len(lines[n]) - len(lines[n].lstrip()) < step_indent:
            raise ValueError(f"step {step!r} has no run: | block")
        n += 1
    run_indent = len(lines[n]) - len(lines[n].lstrip())
    body = []
    for line in lines[n + 1 :]:
        if line.strip() and len(line) - len(line.lstrip()) <= run_indent:
            break
        body.append(line)
    while body and not body[-1].strip():
        body.pop()
    indent = min(len(line) - len(line.lstrip()) for line in body if line.strip())
    return "\n".join(line[indent:] for line in body) + "\n"


def run_step(fake: Fake, path: Path, step: str, env: dict, cwd=None) -> subprocess.CompletedProcess[str]:
    """Runs a workflow step's script as GitHub's `shell: bash` does."""
    script = run_block(path, step)
    return fake.run(["bash", "--noprofile", "--norc", "-eo", "pipefail", "-c", script], env=env, cwd=cwd)
