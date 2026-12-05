"""Tests for scripts/release/ledger.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release" / "ledger.py"

sys.path.insert(0, str(ROOT / "scripts" / "release"))  # the scripts import release_common
spec = importlib.util.spec_from_file_location("release_ledger", SCRIPT)
rl = importlib.util.module_from_spec(spec)
sys.modules["release_ledger"] = rl
spec.loader.exec_module(rl)

SHA = "1" * 40
A, B = "a" * 64, "b" * 64
RUN_URL = "https://github.com/owner/repo/actions/runs/123"


def entry(**changes: object) -> dict[str, object]:
    e: dict[str, object] = {
        "schema": 1,
        "kind": "build",
        "commit": SHA,
        "image": "alma9",
        "vhd_sha256": A,
        "content_digest": B,
        "almalinux": "9.7",
        "source": "release",
        "tag": "v0.20261203.0",
        "run_url": RUN_URL,
        "recorded_at": "2026-12-03T09:51:02Z",
        "runner": {"image_os": "ubuntu26", "kernel": "7.0.0-1020-azure"},
    }
    e.update(changes)
    return e


class Validate(unittest.TestCase):
    def test_valid(self):
        self.assertIsNone(rl.validate(entry()))
        self.assertIsNone(rl.validate(entry(source="check", tag=None)))

    def test_required(self):
        for key in ("run_url", "almalinux", "runner"):
            with self.subTest(key=key):
                self.assertIsNotNone(rl.validate(entry(**{key: None})))

    def test_release_needs_a_full_release_tag(self):
        for tag in (None, "pre/v0.20261203.0-pre.1", "v0.20261203.0-pre.1", "v0.20261203.01", "v1.0.0"):
            with self.subTest(tag=tag):
                self.assertIsNotNone(rl.validate(entry(tag=tag)))

    def test_check_has_no_tag(self):
        self.assertIsNotNone(rl.validate(entry(source="check")))

    def test_run_url(self):
        for url in ("https://github.com/owner/repo/actions/runs/1 x", "javascript:x", 5):
            with self.subTest(url=url):
                self.assertIsNotNone(rl.validate(entry(run_url=url)))

    def test_runner(self):
        for runner in ([], {"Image OS": "x"}, {"image_os": "a\nb"}, {"image_os": 1}, {"image_os": "x" * 501}):
            with self.subTest(runner=runner):
                self.assertIsNotNone(rl.validate(entry(runner=runner)))

    def test_almalinux(self):
        self.assertIsNotNone(rl.validate(entry(almalinux="9")))

    def test_kind_is_build(self):
        for kind in (None, "baseline"):
            with self.subTest(kind=kind):
                self.assertIsNotNone(rl.validate(entry(kind=kind)))


class FromRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "release.json"
        self.path.write_text(
            json.dumps(
                {
                    "schema": 1,
                    "tag": "v0.20261203.0",
                    "commit": SHA,
                    "run_url": RUN_URL,
                    "images": {
                        "alma9": {
                            "vhd": {"sha256": A},
                            "content_digest": B,
                            "almalinux": "9.7",
                            "runner": {"image_os": "ubuntu26"},
                        }
                    },
                }
            )
        )

    def run_script(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "from-release", *args, str(self.path)], capture_output=True, text=True
        )

    def test_entries(self):
        p = self.run_script("--tag", "v0.20261203.0", "--commit", SHA)
        self.assertEqual(p.returncode, 0, p.stderr)
        (e,) = [json.loads(line) for line in p.stdout.splitlines()]
        self.assertEqual((e["tag"], e["commit"], e["source"]), ("v0.20261203.0", SHA, "release"))

    def test_other_tag_or_commit_fails(self):
        self.assertNotEqual(self.run_script("--tag", "v0.20261203.1", "--commit", SHA).returncode, 0)
        self.assertNotEqual(self.run_script("--tag", "v0.20261203.0", "--commit", "2" * 40).returncode, 0)

    def test_tag_and_commit_are_required(self):
        self.assertNotEqual(self.run_script("--tag", "v0.20261203.0").returncode, 0)
        self.assertNotEqual(self.run_script("--commit", SHA).returncode, 0)


class Moved(unittest.TestCase):
    def test_moved(self):
        self.assertTrue(rl.moved(422, {"message": "Update is not a fast forward"}))
        self.assertTrue(rl.moved(422, {"message": "Reference already exists"}))
        self.assertTrue(rl.moved(409, None))

    def test_refused(self):
        ruleset = "Repository rule violations found\n\nCannot update this protected ref."
        self.assertFalse(rl.moved(422, {"message": ruleset}))
        self.assertFalse(rl.moved(422, None))
        self.assertFalse(rl.moved(403, {"message": "Resource not accessible by integration"}))


# A stand-in for gh on PATH: answers gh api calls from GitHub's Git database
# and contents APIs, for one repository, out of a JSON state file. It answers
# the way gh 2.89.0 does with --include, checked against GitHub: the status
# line, headers and body on stdout, errors too, and for an error also
# "gh: <message> (HTTP <status>)" on stderr and exit 1. So append and fetch
# run end to end, through release_common's client, as they do against GitHub.
FAKE_GH = r"""
import base64, hashlib, json, os, sys

state_path = os.environ["FAKE_GH_STATE"]
with open(state_path) as f:
    st = json.load(f)
args = sys.argv[1:]
assert args[0] == "api", args
args = args[1:]
method, path, accept, body = "GET", None, None, None
i = 0
while i < len(args):
    a = args[i]
    if a == "--include":
        i += 1
    elif a == "--method":
        method = args[i + 1]; i += 2
    elif a == "-H":
        accept = args[i + 1]; i += 2
    elif a == "--input":
        body = json.load(sys.stdin); i += 2
    else:
        path = a; i += 1
st["calls"].append([method, path])


def save():
    with open(state_path, "w") as f:
        json.dump(st, f)


def answer(data, status=200, message="", raw=None):
    save()
    body = raw if raw is not None else json.dumps(data)
    sys.stdout.write(f"HTTP/1.1 {status} X\nContent-Type: application/json\r\n\r\n{body}")
    if status >= 300:
        print(f"gh: {message} (HTTP {status})" if message else f"gh: HTTP {status}", file=sys.stderr)
        sys.exit(1)
    sys.exit(0)


def sha(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def tree_file(tree_sha, name):
    for t in st["trees"][tree_sha]:
        if t["path"] == name:
            return st["blobs"][t["sha"]]
    return None


def commit(parent, files):
    entries = {}
    if parent:
        for t in st["trees"][st["commits"][parent]["tree"]]:
            entries[t["path"]] = t
    for name, content in files.items():
        b = sha(content); st["blobs"][b] = content
        entries[name] = {"path": name, "mode": "100644", "type": "blob", "sha": b}
    tree = sorted(entries.values(), key=lambda t: t["path"])
    t = sha(tree); st["trees"][t] = tree
    c = {"tree": t, "parents": [parent] if parent else [], "message": "x"}
    s = sha([c, len(st["commits"])]); st["commits"][s] = c
    return s


if st["hidden"] or not path.startswith("repos/owner/repo"):
    # A private repository the token can't see is a 404, like a missing one.
    answer({"message": "Not Found"}, 404, "Not Found")
if st["bad_gateway"]:
    answer(None, 502, raw="<html>502 Bad Gateway</html>\n")
if path == "repos/owner/repo":
    answer({"full_name": "owner/repo"})
path = path[len("repos/owner/repo/"):]

ref = "heads/image-digests"
head = st["refs"].get(ref)
not_found = {"message": "Not Found", "status": "404"}

if path == "contents/ledger.jsonl?ref=image-digests":
    assert accept == "Accept: application/vnd.github.raw+json", accept
    text = tree_file(st["commits"][head]["tree"], "ledger.jsonl") if head else None
    if text is None:
        answer(not_found, 404, "Not Found")
    answer(None, raw=text)
if path == "git/ref/" + ref:
    if not head:
        answer(not_found, 404, "Not Found")
    answer({"ref": "refs/" + ref, "object": {"sha": head}})
if path.startswith("git/commits/"):
    c = st["commits"][path.rsplit("/", 1)[1]]
    answer({"tree": {"sha": c["tree"]}, "parents": [{"sha": p} for p in c["parents"]]})
if path.startswith("git/trees/") and method == "GET":
    answer({"tree": st["trees"][path.rsplit("/", 1)[1]]})
if path.startswith("git/blobs/"):
    content = st["blobs"][path.rsplit("/", 1)[1]]
    answer({"content": base64.b64encode(content.encode()).decode(), "encoding": "base64"})
if path == "git/trees" and method == "POST":
    entries = {}
    if "base_tree" in body:
        for t in st["trees"][body["base_tree"]]:
            entries[t["path"]] = t
    for t in body["tree"]:
        b = sha(t["content"]); st["blobs"][b] = t["content"]
        entries[t["path"]] = {"path": t["path"], "mode": t["mode"], "type": "blob", "sha": b}
    tree = sorted(entries.values(), key=lambda t: t["path"])
    t = sha(tree); st["trees"][t] = tree
    answer({"sha": t}, 201)
if path == "git/commits" and method == "POST":
    c = {"tree": body["tree"], "parents": body["parents"], "message": body["message"]}
    s = sha([c, len(st["commits"])]); st["commits"][s] = c
    answer({"sha": s}, 201)
if method in ("POST", "PATCH") and (path == "git/refs" or path == "git/refs/" + ref):
    if st["race"]:
        # Another run appends between this one's read and its update.
        st["race"] -= 1
        line = st["race_line"]
        old = tree_file(st["commits"][head]["tree"], "ledger.jsonl") if head else None
        head = st["refs"][ref] = commit(head, {"ledger.jsonl": (old or "") + line})
    if st["ruleset"]:
        answer({"message": "Repository rule violations found\n\nCannot update this protected ref."}, 422, "Rule")
    if method == "POST":
        if head:
            answer({"message": "Reference already exists"}, 422, "Reference already exists")
        st["refs"][ref] = body["sha"]
        answer({"ref": "refs/" + ref, "object": {"sha": body["sha"]}})
    assert body["force"] is False
    if st["commits"][body["sha"]]["parents"] != [head]:
        answer({"message": "Update is not a fast forward"}, 422, "Update is not a fast forward")
    st["refs"][ref] = body["sha"]
    answer({"ref": "refs/" + ref, "object": {"sha": body["sha"]}})
answer({"message": "unexpected " + method + " " + path}, 500, "unexpected")
"""


class FakeGitHub(unittest.TestCase):
    """append and fetch, end to end against FAKE_GH."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.entries_made = 0
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(f"#!{sys.executable}\n{FAKE_GH}")
        gh.chmod(0o755)
        self.state = self.dir / "state.json"
        self.write_state(
            {
                "refs": {},
                "commits": {},
                "trees": {},
                "blobs": {},
                "calls": [],
                "ruleset": False,
                "race": 0,
                "hidden": False,
                "bad_gateway": False,
            }
        )
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_GH_STATE": str(self.state),
            "GH_TOKEN": "token",
            "GH_REPO": "owner/repo",
        }

    def write_state(self, st: dict) -> None:
        self.state.write_text(json.dumps(st))

    def read_state(self) -> dict:
        return json.loads(self.state.read_text())

    def run_script(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, str(SCRIPT), *args], capture_output=True, text=True, env=self.env)

    def entries_file(self, *entries: dict[str, object]) -> str:
        self.entries_made += 1
        path = self.dir / f"entries-{self.entries_made}.jsonl"
        path.write_text(rl.dump(list(entries)))
        return str(path)

    def ledger(self) -> str:
        out = self.dir / "ledger.jsonl"
        p = self.run_script("fetch", str(out))
        self.assertEqual(p.returncode, 0, p.stderr)
        return out.read_bytes().decode()  # read_text would turn \r\n into \n

    def files_on_branch(self) -> list[str]:
        st = self.read_state()
        head = st["refs"]["heads/image-digests"]
        return [t["path"] for t in st["trees"][st["commits"][head]["tree"]]]

    def test_fetch_before_the_first_release_is_empty(self):
        self.assertEqual(self.ledger(), "")

    def test_append_creates_the_branch_then_appends(self):
        p = self.run_script("append", self.entries_file(entry()))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.files_on_branch(), ["README.md", "ledger.jsonl"])
        self.assertEqual(self.ledger(), rl.dump([entry()]))

        second = entry(source="check", tag=None, run_url=RUN_URL + "4")
        p = self.run_script("append", self.entries_file(second))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(self.ledger(), rl.dump([entry(), second]))
        st = self.read_state()
        head = st["commits"][st["refs"]["heads/image-digests"]]
        self.assertEqual(len(head["parents"]), 1, "appends on top of the branch, never replacing it")

    def test_an_entry_the_ledger_has_is_not_appended_again(self):
        path = self.entries_file(entry())
        self.assertEqual(self.run_script("append", path).returncode, 0)
        p = self.run_script("append", path)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("nothing to append", p.stdout)
        self.assertEqual(self.ledger(), rl.dump([entry()]))

    def test_starts_again_when_the_branch_moves(self):
        self.assertEqual(self.run_script("append", self.entries_file(entry())).returncode, 0)
        theirs = entry(source="check", tag=None, run_url=RUN_URL + "5")
        st = self.read_state()
        st["race"], st["race_line"] = 1, rl.dump([theirs])
        self.write_state(st)

        ours = entry(source="check", tag=None, run_url=RUN_URL + "6")
        p = self.run_script("append", self.entries_file(ours))
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("moved while appending", p.stderr)
        self.assertEqual(self.ledger(), rl.dump([entry(), theirs, ours]))

    def test_a_refused_update_fails_with_githubs_message(self):
        st = self.read_state()
        st["ruleset"] = True
        self.write_state(st)
        p = self.run_script("append", self.entries_file(entry()))
        self.assertEqual(p.returncode, 1)
        self.assertIn("HTTP 422", p.stderr)
        self.assertIn("Repository rule violations", p.stderr)
        self.assertNotIn("heads/image-digests", self.read_state()["refs"])

    def test_refuses_to_append_to_a_ledger_that_does_not_parse(self):
        self.assertEqual(self.run_script("append", self.entries_file(entry())).returncode, 0)
        st = self.read_state()
        st["race"], st["race_line"] = 1, "not json\n"
        self.write_state(st)
        p = self.run_script("append", self.entries_file(entry(source="check", tag=None)))
        self.assertEqual(p.returncode, 1)
        self.assertIn("image-digests:ledger.jsonl:2", p.stderr)

    def set_state(self, **changes: object) -> None:
        st = self.read_state()
        st.update(changes)
        self.write_state(st)

    def test_a_bad_gateway_fails_fetch_and_append(self):
        """A real 502 has an HTML body, so gh prints a bare "gh: HTTP 502"."""
        self.set_state(bad_gateway=True)
        out = self.dir / "ledger.jsonl"
        p = self.run_script("fetch", str(out))
        self.assertEqual(p.returncode, 1)
        self.assertIn("HTTP 502", p.stderr)
        self.assertFalse(out.exists())
        p = self.run_script("append", self.entries_file(entry()))
        self.assertEqual(p.returncode, 1)
        self.assertIn("HTTP 502", p.stderr)

    def test_a_repository_the_token_cannot_see_is_not_an_empty_ledger(self):
        self.set_state(hidden=True)
        out = self.dir / "ledger.jsonl"
        p = self.run_script("fetch", str(out))
        self.assertEqual(p.returncode, 1)
        self.assertIn("check GH_REPO", p.stderr)
        self.assertFalse(out.exists())

    def test_fetch_is_byte_for_byte(self):
        self.assertEqual(self.run_script("append", self.entries_file(entry())).returncode, 0)
        # Another writer's line, with a CRLF, lands as this append is refused.
        self.set_state(race=1, race_line="crlf\r\n", ruleset=True)
        self.run_script("append", self.entries_file(entry(source="check", tag=None)))
        self.assertEqual(self.ledger(), rl.dump([entry()]) + "crlf\r\n")

    def test_needs_a_repository(self):
        self.env.pop("GH_REPO")
        p = self.run_script("fetch", str(self.dir / "out"))
        self.assertEqual(p.returncode, 1)
        self.assertIn("GH_REPO", p.stderr)


if __name__ == "__main__":
    unittest.main()
