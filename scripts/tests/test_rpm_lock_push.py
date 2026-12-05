"""Tests for RPM lock push: the workflow's guards, and scripts/build/rpm-lock-run.sh.

rpm-lock-push.yml runs from main via workflow_run, so a PR's CI can't run
it. These read the workflow as text, to check the conditions that keep a
fork's PR and the App's key apart, and run rpm-lock-run.sh against a fake
`gh` that answers from fixtures, to check the plan's decisions.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PUSH = ROOT / ".github" / "workflows" / "rpm-lock-push.yml"
RUN = ROOT / "scripts" / "build" / "rpm-lock-run.sh"

# Each must be in both jobs' if: the head_repository one keeps forks out.
CONDITIONS = [
    "github.event.workflow_run.path == '.github/workflows/rpm-lock.yml'",
    "(github.event.workflow_run.event == 'pull_request' || github.event.workflow_run.event == 'workflow_dispatch')",
    "github.event.workflow_run.head_repository.full_name == github.repository",
    "github.event.workflow_run.head_branch != github.event.repository.default_branch",
]


def jobs(text: str) -> dict[str, str]:
    """Each job's text, by id: the lines from `  <id>:` to the next job."""
    body = text[text.index("\njobs:\n") + len("\njobs:\n") :]
    parts = re.split(r"^  ([a-z][a-z0-9_-]*):\n", body, flags=re.M)
    return dict(zip(parts[1::2], parts[2::2], strict=True))


def job_if(job: str) -> str:
    """A job's if: >- block, joined into one line."""
    m = re.search(r"^    if: >-\n((?:      .*\n)+)", job, re.M)
    if not m:
        raise ValueError("no if: >- block")
    return " ".join(line.strip() for line in m.group(1).splitlines())


class WorkflowTest(unittest.TestCase):
    def setUp(self):
        self.text = PUSH.read_text()
        self.jobs = jobs(self.text)

    def test_two_jobs(self):
        self.assertEqual(sorted(self.jobs), ["check", "push"])
        self.assertIn("    needs: check\n", self.jobs["push"])

    def test_both_jobs_keep_the_conditions(self):
        for name, job in self.jobs.items():
            cond = job_if(job)
            for c in CONDITIONS:
                with self.subTest(job=name, condition=c):
                    self.assertIn(c, cond)

    def test_only_the_push_job_has_the_key(self):
        self.assertNotIn("environment:", self.jobs["check"])
        self.assertNotIn("secrets.", self.jobs["check"])
        self.assertIn("      name: rpm-lock\n", self.jobs["push"])
        self.assertEqual(self.text.count("secrets."), 1)
        self.assertIn("APP_PRIVATE_KEY: ${{ secrets.RPM_LOCK_APP_PRIVATE_KEY }}", self.jobs["push"])

    def test_checks_out_only_mains_commit(self):
        steps = re.findall(r"uses: actions/checkout@\S+\n        with:\n((?:          .*\n)+)", self.text)
        self.assertEqual(len(steps), 2)
        for step in steps:
            self.assertIn("ref: ${{ github.workflow_sha }}\n", step)
            self.assertIn("persist-credentials: false\n", step)
            self.assertIn("sparse-checkout: |\n", step)
        self.assertEqual(self.text.count("uses: actions/checkout"), 2)

    def test_push_job_runs_only_its_two_scripts(self):
        scripts = set(re.findall(r"scripts/[a-z]+/[a-z0-9_-]+\.[a-z]+", self.jobs["push"]))
        self.assertEqual(scripts, {"scripts/build/rpm-lock-run.sh", "scripts/release/app-token.sh"})
        self.assertNotIn("python", self.jobs["push"])
        self.assertNotIn("unzip", self.jobs["push"])

    def test_no_permissions_by_default(self):
        self.assertIn("\npermissions: {}\n", self.text)

    def test_detects_a_dropped_condition(self):
        broken = self.text.replace(f"      && {CONDITIONS[2]}\n", "", 1)
        self.assertNotEqual(broken, self.text)
        self.assertNotIn(CONDITIONS[2], job_if(jobs(broken)["check"]))


FAKE_GH = r"""#!/usr/bin/env python3
# A stand-in for `gh api <path> [--jq <filter>]`: answers from
# $FIXTURES/<path with / and ? as _>.json (or .bin), fails with 1 if none.
import os, subprocess, sys
args = sys.argv[1:]
assert args[0] == "api", args
path, jq = None, None
i = 1
while i < len(args):
    if args[i] == "--jq":
        jq = args[i + 1]
        i += 2
    elif args[i] in ("-X", "-f", "-F", "--input"):
        i += 2
    elif args[i].startswith("-"):
        i += 1
    else:
        path = path or args[i]
        i += 1
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(path + "\n")
name = os.path.join(os.environ["FIXTURES"], path.replace("/", "_").replace("?", "_"))
for ext in (".json", ".bin"):
    if os.path.exists(name + ext):
        data = open(name + ext, "rb").read()
        break
else:
    print(f"gh: no fixture for {path}", file=sys.stderr)
    sys.exit(1)
if jq is None:
    sys.stdout.buffer.write(data)
else:
    sys.exit(subprocess.run(["jq", "-r", jq], input=data).returncode)
"""

REPO = "o/r"
BOT = "rpm-lock-app[bot]"


def sha(n: int) -> str:
    return f"{n:040x}"


@unittest.skipUnless(shutil.which("bash") and shutil.which("jq") and shutil.which("unzip"), "needs bash, jq, unzip")
class RunScriptTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.fixtures = self.dir / "fixtures"
        self.fixtures.mkdir()
        bin_dir = self.dir / "bin"
        bin_dir.mkdir()
        gh = bin_dir / "gh"
        gh.write_text(FAKE_GH)
        gh.chmod(gh.stat().st_mode | stat.S_IXUSR)
        self.log = self.dir / "gh.log"
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "FIXTURES": str(self.fixtures),
            "FAKE_GH_LOG": str(self.log),
            "GITHUB_REPOSITORY": REPO,
            "GH_TOKEN": "x",
            "APP_SLUG": "rpm-lock-app",
        }

    def fixture(self, path: str, data) -> None:
        name = path.replace("/", "_").replace("?", "_")
        if isinstance(data, bytes):
            (self.fixtures / f"{name}.bin").write_bytes(data)
        else:
            (self.fixtures / f"{name}.json").write_text(json.dumps(data))

    def run_script(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["bash", str(RUN), *args], env=self.env, capture_output=True, text=True)

    def commits(self, start: int, commits: list[dict]) -> None:
        """A branch: start, then commits ({files, author, verified, message})."""
        head = start + len(commits)
        entries = []
        for n, c in enumerate(commits, start + 1):
            entries.append(
                {
                    "sha": sha(n),
                    "author": {"login": c.get("author", "someone")},
                    "committer": {"login": c.get("committer", "web-flow")},
                    "commit": {"message": c.get("message", "x"), "verification": {"verified": c.get("verified", True)}},
                }
            )
            files = {"files": [{"filename": f} for f in c["files"]]}
            self.fixture(f"repos/{REPO}/commits/{sha(n)}?per_page=300", files)
        self.fixture(
            f"repos/{REPO}/compare/{sha(start)}...{sha(head)}",
            {"status": "ahead", "total_commits": len(commits), "commits": entries},
        )

    def lock_commit(self, run: int, files=("rpms/img.lock",), **kw) -> dict:
        return {"files": list(files), "author": BOT, "message": f"Update\n\nRPM-Lock-Run: {run}\n", **kw}

    # inputs-changed

    def test_nothing_after_the_start(self):
        r = self.run_script("inputs-changed", sha(1), sha(1), "5")
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_other_files_are_fine(self):
        self.commits(1, [{"files": ["README.md", "scripts/release/check.py"]}])
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 0)

    def test_an_input_change_stands_down(self):
        self.commits(1, [{"files": ["README.md"]}, {"files": ["http/alma9.ks.pkrtpl"]}])
        r = self.run_script("inputs-changed", sha(1), sha(3), "5")
        self.assertEqual(r.returncode, 10, r.stderr)
        self.assertIn("http/alma9.ks.pkrtpl", r.stderr)

    def test_the_apps_own_older_commit_is_skipped(self):
        self.commits(1, [self.lock_commit(4)])
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 0)

    def test_a_newer_runs_commit_stands_down(self):
        self.commits(1, [self.lock_commit(6)])
        r = self.run_script("inputs-changed", sha(1), sha(2), "5")
        self.assertEqual(r.returncode, 10)
        self.assertIn("newer RPM lock run (6)", r.stderr)

    def test_a_lookalike_commit_counts_as_an_input(self):
        for kw in ({"verified": False}, {"committer": "someone"}, {"author": "other[bot]"}):
            with self.subTest(**kw):
                self.commits(1, [self.lock_commit(4, **kw)])
                self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 10)
        self.commits(1, [self.lock_commit(4, files=("rpms/img.lock", "README.md"))])
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 10)

    def test_without_a_run_the_apps_commits_count(self):
        # The guard's use: a lock commit between the run's and the head's.
        self.commits(1, [self.lock_commit(4)])
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2)).returncode, 10)

    def test_without_a_slug_the_apps_commits_count(self):
        del self.env["APP_SLUG"]
        self.commits(1, [self.lock_commit(4)])
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 10)

    def test_a_rewritten_branch_stands_down(self):
        self.fixture(f"repos/{REPO}/compare/{sha(1)}...{sha(9)}", {"status": "diverged", "total_commits": 1})
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(9), "5").returncode, 10)

    def test_an_api_failure_is_an_error(self):
        self.commits(1, [{"files": ["README.md"]}])
        (self.fixtures / f"repos_{REPO.replace('/', '_')}_commits_{sha(2)}_per_page=300.json").unlink()
        r = self.run_script("inputs-changed", sha(1), sha(2), "5")
        self.assertNotIn(r.returncode, (0, 10))

    def test_rejects_odd_arguments(self):
        for args in (("x", sha(2)), (sha(1), sha(2), "5; rm -rf /")):
            with self.subTest(args=args):
                self.assertEqual(self.run_script("inputs-changed", *args).returncode, 2)

    # plan

    def head(self, branch: str, n: int) -> None:
        self.fixture(f"repos/{REPO}/git/ref/heads/{branch}", {"object": {"sha": sha(n)}})

    def rpms(self, n: int, blob: str) -> None:
        self.fixture(f"repos/{REPO}/contents/rpms?ref={sha(n)}", [{"name": "img.lock", "type": "file", "sha": blob}])

    def test_plan_push(self):
        self.head("feature/x", 1)
        self.rpms(1, "a" * 40)
        r = self.run_script("plan", "feature/x", sha(1), "5", f"img={'b' * 40}")
        self.assertEqual((r.returncode, r.stdout), (0, f"push {sha(1)}\n"), r.stderr)

    def test_plan_uptodate(self):
        self.head("feature/x", 1)
        self.rpms(1, "b" * 40)
        r = self.run_script("plan", "feature/x", sha(1), "5", f"img={'b' * 40}")
        self.assertEqual(r.stdout, "uptodate\n")

    def test_plan_standdown(self):
        self.head("b", 2)
        self.commits(1, [{"files": ["rpms/img.repos"]}])
        r = self.run_script("plan", "b", sha(1), "5", f"img={'b' * 40}")
        self.assertEqual((r.returncode, r.stdout), (0, "standdown\n"))

    def test_plan_after_its_own_commit(self):
        # A re-run of the same lock run, after its own commit: nothing to do.
        self.head("b", 2)
        self.commits(1, [self.lock_commit(5)])
        self.rpms(2, "b" * 40)
        self.assertEqual(self.run_script("plan", "b", sha(1), "5", f"img={'b' * 40}").stdout, "uptodate\n")

    def test_plan_rejects_odd_branches_before_any_call(self):
        for branch in ("../main", "a/../b", "a%2fb", "a#b", "-x", "a b", ""):
            with self.subTest(branch=branch):
                r = self.run_script("plan", branch, sha(1), "5", f"img={'b' * 40}")
                self.assertEqual(r.returncode, 2)
        self.assertFalse(self.log.exists())

    def test_plan_rejects_odd_images(self):
        self.head("b", 1)
        self.rpms(1, "a" * 40)
        for pair in ("../x=" + "b" * 40, "img=xyz", "Img=" + "b" * 40):
            with self.subTest(pair=pair):
                self.assertEqual(self.run_script("plan", "b", sha(1), "5", pair).returncode, 2)

    # fetch

    def artifact(self, run: int, image: str, members: dict[str, bytes], count: int = 1) -> None:
        self.fixture(
            f"repos/{REPO}/actions/runs/{run}/artifacts?name=lock-{image}&per_page=100",
            {"artifacts": [{"id": 100 + i, "expired": False} for i in range(count)]},
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            for name, data in members.items():
                z.writestr(name, data)
        self.fixture(f"repos/{REPO}/actions/artifacts/100/zip", buf.getvalue())

    def test_fetch(self):
        self.artifact(5, "img", {"img.lock": b"lock\n"})
        out = self.dir / "img.lock"
        r = self.run_script("fetch", "5", "img", str(out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out.read_bytes(), b"lock\n")

    def test_fetch_none(self):
        self.fixture(f"repos/{REPO}/actions/runs/5/artifacts?name=lock-img&per_page=100", {"artifacts": []})
        self.assertEqual(self.run_script("fetch", "5", "img", str(self.dir / "o")).returncode, 10)

    def test_fetch_rejects_odd_artifacts(self):
        cases = {
            "two artifacts": ({"img.lock": b"x"}, 2),
            "extra member": ({"img.lock": b"x", "other": b"y"}, 1),
            "other name": ({"../img.lock": b"x"}, 1),
            "a directory": ({"d/img.lock": b"x"}, 1),
        }
        for name, (members, count) in cases.items():
            with self.subTest(name):
                self.artifact(5, "img", members, count)
                self.assertEqual(self.run_script("fetch", "5", "img", str(self.dir / "o")).returncode, 2)

    def test_fetch_rejects_odd_names(self):
        for args in (("5", "../img"), ("5x", "img")):
            with self.subTest(args=args):
                self.assertEqual(self.run_script("fetch", *args, str(self.dir / "o")).returncode, 2)


if __name__ == "__main__":
    unittest.main()
