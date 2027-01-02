"""Tests for RPM lock push: the workflow, and scripts/release/rpm-lock-run.sh.

rpm-lock-push.yml runs from main via workflow_run, so a PR's CI can't run
it. These read the workflow as text, to check the conditions that keep a
fork's PR and the App's key apart; run rpm-lock-run.sh against a fake `gh`
that answers from fixtures (fakegh.py), to check the plan's decisions and
the commit; and cut the workflow's own inline steps out and run them the
same way.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import base64
import hashlib
import io
import re
import shutil
import tempfile
import unittest
import zipfile
from pathlib import Path

from fakegh import Fake, run_step

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
PUSH = WORKFLOWS / "rpm-lock-push.yml"
RUN = ROOT / "scripts" / "release" / "rpm-lock-run.sh"
REPO = "o/r"
BOT = "rpm-lock-app[bot]"

# Each must be in both jobs' if: the head_repository one keeps forks out.
CONDITIONS = [
    "github.event.workflow_run.path == '.github/workflows/rpm-lock.yml'",
    "(github.event.workflow_run.event == 'pull_request' || github.event.workflow_run.event == 'workflow_dispatch')",
    "github.event.workflow_run.head_repository.full_name == github.repository",
    "github.event.workflow_run.head_branch != github.event.repository.default_branch",
]

needs_tools = unittest.skipUnless(
    shutil.which("bash") and shutil.which("jq") and shutil.which("unzip") and shutil.which("git"),
    "needs bash, jq, unzip and git",
)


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


def sha(n: int) -> str:
    return f"{n:040x}"


def blob_sha(data: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def zipped(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        for name, data in members.items():
            z.writestr(name, data)
    return buf.getvalue()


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
        # Two mints: the push's token, then auto-merge's.
        self.assertEqual(self.text.count("secrets."), 2)
        self.assertEqual(self.jobs["push"].count("APP_PRIVATE_KEY: ${{ secrets.RPM_LOCK_APP_PRIVATE_KEY }}"), 2)

    def test_only_the_auto_merge_token_writes_pull_requests(self):
        push = self.jobs["push"]
        self.assertEqual(push.count("APP_PERMISSIONS:"), 1)
        mint = push[push.index("- name: Get the App's token for auto-merge") :]
        mint = mint[: mint.index("\n      - name:")]
        self.assertIn("steps.push.outputs.pushed != '' && env.BRANCH == 'renovate/rpm-repositories'", mint)
        self.assertIn('APP_PERMISSIONS: \'{"contents":"write","pull_requests":"write"}\'', mint)
        # Minted after the push's token is revoked.
        self.assertLess(
            push.index("- name: Revoke the App's token"), push.index("- name: Get the App's token for auto-merge")
        )

    def test_checks_out_only_mains_commit(self):
        steps = re.findall(r"uses: actions/checkout@\S+\n        with:\n((?:          .*\n)+)", self.text)
        self.assertEqual(len(steps), 2)
        for step in steps:
            self.assertIn("ref: ${{ github.workflow_sha }}\n", step)
            self.assertIn("persist-credentials: false\n", step)
            self.assertIn("sparse-checkout: |\n", step)
        self.assertEqual(self.text.count("uses: actions/checkout"), 2)

    ALLOWED = frozenset(
        {"read", "for", "done", "fi", "echo", "exit", "printf", "mapfile", "sort", "ls", "git"}
        | {"scripts/release/rpm-lock-run.sh", "scripts/release/app-token.sh"}
    )

    def push_commands(self) -> list[tuple[str, str]]:
        """(command, statement) for each simple command in the push job's
        run: blocks. A rough reading of bash, made to over-report: whatever
        it can't place counts as a command."""
        push = self.jobs["push"]
        blocks = re.findall(r"^        run: (?:\|\n((?:          .*\n|\n)+)|(.+)\n)", push, re.M)
        self.assertEqual(len(blocks), 8)
        found = []
        for block, line in blocks:
            text = re.sub(r"\\\n\s*", " ", block or line)  # joined continuation lines
            text = re.sub(r"^\s*#.*$", "", text, flags=re.M)  # comments
            # A command substitution's command, then quoted text and tests,
            # which hold no command of their own here. A quote can't span
            # lines, so an unmatched one leaves the rest to be read as commands.
            text = re.sub(r"\$\(", "\n", text)
            text = re.sub(r"'[^'\n]*'|\"(?:\\.|[^\"\\\n])*\"|\[\[[^\n]*?\]\]", " Q ", text)
            for stmt in re.split(r"[;\n()]|\|\||&&|\||\bthen\b|\bdo\b|\belse\b", text):
                words = stmt.split()
                # Assignments and keywords before a command.
                while words and (
                    re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\+?=\S*", words[0])
                    or words[0] in ("if", "elif", "while", "until", "!")
                ):
                    words = words[1:]
                # Redirections and quoted text, and what's left of a test or a
                # quote that a command substitution split ([[ "$(...)" ]]):
                # the substitution's command is a statement of its own.
                if not words or words[0] in ("Q", "<", ">", "<<<", ">>", "[[", '"'):
                    continue
                found.append((words[0], stmt.strip()))
        return found

    def test_push_job_allow_list(self):
        """What runs in the key's job: two actions, main's two scripts, and
        in its own run: blocks only these commands. A new tool there (an
        unpacker, an interpreter) needs a decision, and an edit here."""
        push = self.jobs["push"]
        self.assertEqual(
            sorted(re.findall(r"uses: ([^@\s]+)@", push)),
            ["actions/checkout", "actions/download-artifact"],
        )
        scripts = set(re.findall(r"scripts/[a-z]+/[a-z0-9_-]+\.[a-z]+", push))
        self.assertEqual(scripts, {"scripts/release/rpm-lock-run.sh", "scripts/release/app-token.sh"})
        for command, stmt in self.push_commands():
            with self.subTest(stmt=stmt):
                self.assertIn(command, self.ALLOWED)

    def test_allow_list_sees_each_command(self):
        """The reading above finds the commands the job does run: drop one from
        the list and the test fails."""
        commands = {command for command, _ in self.push_commands()}
        for needed in ("git", "sort", "printf", "mapfile", "scripts/release/rpm-lock-run.sh"):
            with self.subTest(command=needed):
                self.assertIn(needed, commands)
        self.assertNotIn("Q", commands)
        self.assertFalse({"if", "then", "do"} & commands)

    def test_no_permissions_by_default(self):
        self.assertIn("\npermissions: {}\n", self.text)

    def test_detects_a_dropped_condition(self):
        broken = self.text.replace(f"      && {CONDITIONS[2]}\n", "", 1)
        self.assertNotEqual(broken, self.text)
        self.assertNotIn(CONDITIONS[2], job_if(jobs(broken)["check"]))


class NameRuleTest(unittest.TestCase):
    """The image name rule is release/inputs.toml's (inputs.py IMAGE_NAME),
    copied where nothing can import it."""

    FILES = [PUSH, WORKFLOWS / "rpm-lock.yml", WORKFLOWS / "automerge-scope.yml", RUN]

    def test_copies_match_inputs_py(self):
        source = (ROOT / "scripts" / "release" / "inputs.py").read_text()
        self.assertEqual(re.findall(r'^IMAGE_NAME = re\.compile\(r"(.*)"\)$', source, re.M), ["alma[0-9]+"])
        for path in self.FILES:
            with self.subTest(path=path.name):
                text = path.read_text()
                self.assertIn("alma[0-9]+", text)
                self.assertNotIn("[a-z0-9]+", text, "use release/inputs.toml's rule, alma[0-9]+")


@needs_tools
class RunScriptTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.gh = Fake(self.dir / "gh", REPO)
        self.gh.env["APP_SLUG"] = "rpm-lock-app"
        # push sleeps between tries; not here.
        sleep = self.dir / "sleep"
        sleep.mkdir()
        self.slept = self.dir / "slept"
        (sleep / "sleep").write_text(f'#!/bin/sh\necho "$1" >>{self.slept}\n')
        (sleep / "sleep").chmod(0o755)
        self.gh.env["PATH"] = f"{sleep}:{self.gh.env['PATH']}"

    def run_script(self, *args: str):
        return self.gh.run(["bash", str(RUN), *args])

    def commits(self, start: int, commits: list[dict]) -> None:
        """A branch: start, then commits ({files, renamed, author, verified, message})."""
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
            files = [{"filename": f} for f in c["files"]]
            files += [{"filename": new, "previous_filename": old} for old, new in c.get("renamed", [])]
            for page in range(len(files) // 100 + 1):
                chunk = {"files": files[page * 100 : page * 100 + 100]}
                self.gh.fixture(f"repos/{REPO}/commits/{sha(n)}?per_page=100&page={page + 1}", chunk)
        self.gh.fixture(
            f"repos/{REPO}/compare/{sha(start)}...{sha(head)}",
            {"status": "ahead", "total_commits": len(commits), "commits": entries},
        )

    def lock_commit(self, run: int, files=("rpms/alma9.lock",), **kw) -> dict:
        return {"files": list(files), "author": BOT, "message": f"Update\n\nRPM-Lock-Run: {run}\n", **kw}

    # is-input

    def test_is_input_needs_no_repository(self):
        for path, want in (("rpms/alma9.lock", 0), ("README.md", 1)):
            with self.subTest(path=path):
                r = self.gh.run(["env", "-u", "GITHUB_REPOSITORY", "bash", str(RUN), "is-input", path])
                self.assertEqual(r.returncode, want, r.stderr)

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

    def test_a_rename_out_of_the_inputs_stands_down(self):
        for old, new in (("http/alma9.ks.pkrtpl", "docs/old-kickstart.txt"), ("alma9.pkr.hcl", "old/alma9.pkr.hcl")):
            with self.subTest(old=old):
                self.commits(1, [{"files": [], "renamed": [(old, new)]}])
                self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 10)

    def test_every_page_of_files_is_read(self):
        files = [f"docs/{n}.md" for n in range(250)]
        self.commits(1, [{"files": [*files, "http/alma9.ks.pkrtpl"]}])
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 10)
        self.commits(1, [{"files": files}])
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 0)
        self.commits(1, [{"files": files[:200]}])  # exactly two full pages, then an empty one
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 0)

    def test_a_short_commit_list_is_an_error(self):
        self.commits(1, [{"files": ["README.md"]}, {"files": ["README.md"]}, {"files": ["http/alma9.ks.pkrtpl"]}])
        listed = [
            {"sha": sha(n), "author": {}, "committer": {}, "commit": {"message": "", "verification": {}}}
            for n in (2, 3)
        ]
        compare = {"status": "ahead", "total_commits": 3, "commits": listed}
        self.gh.fixture(f"repos/{REPO}/compare/{sha(1)}...{sha(4)}", compare)
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(4), "5").returncode, 2)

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
        for files in (("rpms/alma9.lock", "README.md"), ("rpms/x.lock",), ("rpms/alma9.lock\n",)):
            with self.subTest(files=files):
                self.commits(1, [self.lock_commit(4, files=files)])
                self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 10)
        renamed = {**self.lock_commit(4, files=()), "renamed": [("scripts/x.sh", "rpms/alma9.lock")]}
        self.commits(1, [renamed])
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 10)

    def test_without_a_run_the_apps_commits_count(self):
        # The guard's use: a lock commit between the run's and the head's.
        self.commits(1, [self.lock_commit(4)])
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2)).returncode, 10)

    def test_without_a_slug_the_apps_commits_count(self):
        del self.gh.env["APP_SLUG"]
        self.commits(1, [self.lock_commit(4)])
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(2), "5").returncode, 10)

    def test_a_rewritten_branch_stands_down(self):
        self.gh.fixture(f"repos/{REPO}/compare/{sha(1)}...{sha(9)}", {"status": "diverged", "total_commits": 1})
        self.assertEqual(self.run_script("inputs-changed", sha(1), sha(9), "5").returncode, 10)

    def test_an_api_failure_is_an_error(self):
        self.commits(1, [{"files": ["README.md"]}])
        self.gh.remove(f"repos/{REPO}/commits/{sha(2)}?per_page=100&page=1")
        r = self.run_script("inputs-changed", sha(1), sha(2), "5")
        self.assertNotIn(r.returncode, (0, 10))

    def test_rejects_odd_arguments(self):
        for args in (("x", sha(2)), (sha(1), sha(2), "5; rm -rf /"), (sha(1), sha(2), "08")):
            with self.subTest(args=args):
                self.assertEqual(self.run_script("inputs-changed", *args).returncode, 2)

    # plan

    def head(self, branch: str, n: int) -> None:
        self.gh.fixture(f"repos/{REPO}/git/ref/heads/{branch}", {"object": {"sha": sha(n)}})

    def rpms(self, n: int, blob: str) -> None:
        self.gh.fixture(
            f"repos/{REPO}/contents/rpms?ref={sha(n)}", [{"name": "alma9.lock", "type": "file", "sha": blob}]
        )

    def test_plan_push(self):
        self.head("feature/x", 1)
        self.rpms(1, "a" * 40)
        r = self.run_script("plan", "feature/x", sha(1), "5", f"alma9={'b' * 40}")
        self.assertEqual((r.returncode, r.stdout), (0, f"push {sha(1)}\n"), r.stderr)

    def test_plan_uptodate(self):
        self.head("feature/x", 1)
        self.rpms(1, "b" * 40)
        r = self.run_script("plan", "feature/x", sha(1), "5", f"alma9={'b' * 40}")
        self.assertEqual(r.stdout, "uptodate\n")

    def test_plan_standdown(self):
        self.head("b", 2)
        self.commits(1, [{"files": ["rpms/alma9.repos"]}])
        r = self.run_script("plan", "b", sha(1), "5", f"alma9={'b' * 40}")
        self.assertEqual((r.returncode, r.stdout), (0, "standdown\n"))

    def test_plan_after_its_own_commit(self):
        # A re-run of the same lock run, after its own commit: nothing to do.
        self.head("b", 2)
        self.commits(1, [self.lock_commit(5)])
        self.rpms(2, "b" * 40)
        self.assertEqual(self.run_script("plan", "b", sha(1), "5", f"alma9={'b' * 40}").stdout, "uptodate\n")

    def test_plan_rejects_odd_arguments_before_any_call(self):
        good = ("b", sha(1), "5", f"alma9={'b' * 40}")
        cases = [(branch, *good[1:]) for branch in ("../main", "a/../b", "a%2fb", "a#b", "-x", "a b", "")]
        cases += [(*good[:3], pair) for pair in ("../x=" + "b" * 40, "alma9=xyz", "img=" + "b" * 40, "b" * 40)]
        for args in cases:
            with self.subTest(args=args):
                self.assertEqual(self.run_script("plan", *args).returncode, 2)
        self.assertEqual(self.gh.log(), [])

    # push

    def push_setup(self, content: bytes = b"lock\n") -> str:
        self.locks = self.dir / "locks"
        self.locks.mkdir()
        (self.locks / "alma9.lock").write_bytes(content)
        self.head("b", 1)
        self.rpms(1, "a" * 40)
        self.gh.fixture(f"repos/{REPO}/git/commits/{sha(1)}", {"tree": {"sha": "e" * 40}})
        return f"alma9={blob_sha(content)}"

    def moved_on(self, files: list[str]) -> None:
        """Someone else's commit, sha(2), on top of sha(1)."""
        self.commits(1, [{"files": files}])
        self.rpms(2, "a" * 40)
        self.gh.fixture(f"repos/{REPO}/git/commits/{sha(2)}", {"tree": {"sha": "e" * 40}})

    def push(self, pair: str):
        return self.run_script("push", "b", sha(1), "5", "https://run/5", str(self.locks), pair)

    def test_push_commits_the_checked_blob(self):
        pair = self.push_setup()
        self.gh.patch_outcomes("ok")
        r = self.push(pair)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Pushed ", r.stdout)
        bodies = {b["path"].rsplit("/", 1)[1]: b["body"] for b in self.gh.bodies()}
        self.assertEqual(bodies["blobs"], {"content": "lock\n", "encoding": "utf-8"})
        self.assertEqual(
            bodies["trees"],
            {
                "base_tree": "e" * 40,
                "tree": [{"path": "rpms/alma9.lock", "mode": "100644", "type": "blob", "sha": pair[6:]}],
            },
        )
        self.assertEqual(bodies["commits"]["parents"], [sha(1)])
        self.assertTrue(bodies["commits"]["message"].endswith("\n\nRPM-Lock-Run: 5"))
        self.assertEqual(bodies["b"], {"sha": f"{0xF002:040x}", "force": "false"})

    def test_push_refuses_a_blob_that_isnt_the_checked_one(self):
        pair = self.push_setup()
        (self.locks / "alma9.lock").write_bytes(b"other\n")
        r = self.push(pair)
        self.assertEqual(r.returncode, 2)
        self.assertIn("not the checked", r.stderr)
        self.assertFalse([line for line in self.gh.log() if line.startswith("PATCH") or line.endswith("/git/trees")])

    def test_push_plans_again_when_the_branch_moved(self):
        pair = self.push_setup()
        self.moved_on(["http/alma9.ks.pkrtpl"])
        self.gh.patch_outcomes(f"nff {sha(2)}")
        r = self.push(pair)
        self.assertEqual((r.returncode, r.stdout), (0, "standdown\n"), r.stderr)

    def test_push_after_the_branch_moved_on_harmlessly(self):
        pair = self.push_setup()
        self.moved_on(["README.md"])
        self.gh.patch_outcomes(f"nff {sha(2)}", "ok")
        r = self.push(pair)
        self.assertEqual(r.returncode, 0, r.stderr)
        commits = [b["body"] for b in self.gh.bodies() if b["path"].endswith("/git/commits")]
        self.assertEqual([c["parents"] for c in commits], [[sha(1)], [sha(2)]])

    def test_push_stops_on_any_other_refusal(self):
        pair = self.push_setup()
        self.gh.patch_outcomes("Repository rule violations found (HTTP 422)")
        r = self.push(pair)
        self.assertEqual(r.returncode, 2)
        self.assertIn("Repository rule violations", r.stderr)
        self.assertEqual(sum(line.startswith("PATCH") for line in self.gh.log()), 1)

    def test_push_gives_up_with_a_reason(self):
        pair = self.push_setup()
        self.moved_on(["README.md"])
        self.gh.patch_outcomes(*[f"nff {sha(2)}"] * 4)
        r = self.push(pair)
        self.assertEqual(r.returncode, 2)
        self.assertIn("gave up after four tries", r.stderr)
        # Between tries only: nothing to wait for after the last.
        self.assertEqual(self.slept.read_text().split(), ["5", "10", "15"])

    # automerge

    def pulls(self, prs: list[dict]) -> None:
        self.gh.fixture(f"repos/{REPO}/pulls?state=open&head=o:renovate/rpm-repositories&per_page=100", prs)

    def pr(self, head: int, auto_merge=None, user: str = "renovate[bot]", fork: bool = False) -> dict:
        return {
            "number": 93,
            "node_id": "PR_x",
            "user": {"login": user},
            "head": {"sha": sha(head), "repo": {"full_name": "f/r" if fork else REPO}},
            "base": {"repo": {"full_name": REPO}},
            "auto_merge": auto_merge,
        }

    def automerge(self, head: int = 2):
        return self.run_script("automerge", "renovate/rpm-repositories", sha(head))

    def test_automerge_turns_it_on_for_the_pushed_commit(self):
        self.pulls([self.pr(2)])
        r = self.automerge()
        self.assertEqual((r.returncode, r.stdout), (0, "enabled\n"), r.stderr)
        [call] = [b for b in self.gh.bodies() if b["path"] == "graphql"]
        self.assertEqual(call["body"]["id"], "PR_x")
        self.assertEqual(call["body"]["sha"], sha(2))
        self.assertIn("expectedHeadOid: $sha", call["body"]["query"])
        self.assertIn("mergeMethod: SQUASH", call["body"]["query"])

    def test_automerge_leaves_it_alone(self):
        cases = {
            "on\n": [self.pr(2, auto_merge={"merge_method": "squash"})],
            "moved\n": [self.pr(3)],
            "notrenovate\n": [],
        }
        for want, prs in cases.items():
            with self.subTest(want=want):
                self.pulls(prs)
                r = self.automerge()
                self.assertEqual((r.returncode, r.stdout), (0, want), r.stderr)
        for pr in (self.pr(2, user="someone"), self.pr(2, fork=True)):
            with self.subTest(pr=pr):
                self.pulls([pr])
                self.assertEqual(self.automerge().stdout, "notrenovate\n")
        self.assertNotIn("POST graphql", self.gh.log())

    def test_automerge_errors(self):
        self.pulls([self.pr(2), self.pr(2)])
        self.assertEqual(self.automerge().returncode, 2)
        self.assertEqual(self.run_script("automerge", "renovate/rpm-repositories", "xyz").returncode, 2)
        self.assertEqual(self.run_script("automerge", "../main", sha(2)).returncode, 2)

    # images and fetch

    def artifacts(self, run: int, entries: list[dict], query: str = "per_page=100", total: int | None = None) -> None:
        listing = {"total_count": len(entries) if total is None else total, "artifacts": entries}
        self.gh.fixture(f"repos/{REPO}/actions/runs/{run}/artifacts?{query}", listing)

    def artifact(self, run: int, image: str, members: dict[str, bytes], count: int = 1, size: int | None = None):
        data = zipped(members)
        entries = [{"id": 100 + i, "expired": False, "size_in_bytes": size or len(data)} for i in range(count)]
        self.artifacts(run, entries, f"name=lock-{image}&per_page=100")
        self.gh.fixture(f"repos/{REPO}/actions/artifacts/100/zip", data)

    def test_images(self):
        names = ["lock-alma9", "lock-alma10", "lock-x", "lock-alma9\n", "rpm-lock-push", "lock-alma11"]
        self.artifacts(5, [{"name": n, "expired": n == "lock-alma11"} for n in names])
        r = self.run_script("images", "5")
        self.assertEqual((r.returncode, r.stdout), (0, "alma9\nalma10\n"), r.stderr)

    def test_images_past_one_page(self):
        self.artifacts(5, [{"name": "lock-alma9", "expired": False}], total=101)
        r = self.run_script("images", "5")
        self.assertEqual((r.returncode, r.stdout), (2, ""))
        self.assertIn("more artifacts than one page lists", r.stderr)

    def test_fetch(self):
        self.artifact(5, "alma9", {"alma9.lock": b"lock\n"})
        out = self.dir / "alma9.lock"
        r = self.run_script("fetch", "5", "alma9", str(out))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(out.read_bytes(), b"lock\n")

    def test_fetch_none(self):
        self.artifacts(5, [], "name=lock-alma9&per_page=100")
        self.assertEqual(self.run_script("fetch", "5", "alma9", str(self.dir / "o")).returncode, 10)

    def test_fetch_rejects_odd_artifacts(self):
        cases = {
            "two artifacts": ({"alma9.lock": b"x"}, 2, None),
            "extra member": ({"alma9.lock": b"x", "other": b"y"}, 1, None),
            "other name": ({"../alma9.lock": b"x"}, 1, None),
            "a directory": ({"d/alma9.lock": b"x"}, 1, None),
            "too big to download": ({"alma9.lock": b"x"}, 1, 50_000_000),
        }
        for name, (members, count, size) in cases.items():
            with self.subTest(name):
                self.artifact(5, "alma9", members, count, size)
                self.assertEqual(self.run_script("fetch", "5", "alma9", str(self.dir / "o")).returncode, 2)

    def test_fetch_names_an_oversized_member(self):
        for size in (2_097_153, 2_200_000, 20_000_000):
            with self.subTest(size=size):
                self.artifact(5, "alma9", {"alma9.lock": b"#" * size}, size=1000)
                r = self.run_script("fetch", "5", "alma9", str(self.dir / "o"))
                self.assertEqual(r.returncode, 2)
                self.assertIn("over 2 MiB", r.stderr)

    def test_fetch_rejects_odd_names(self):
        for args in (("5", "../alma9"), ("5x", "alma9"), ("5", "img")):
            with self.subTest(args=args):
                self.assertEqual(self.run_script("fetch", *args, str(self.dir / "o")).returncode, 2)


@needs_tools
class CheckJobTest(unittest.TestCase):
    """The check job's "Download and check the lockfiles" step, as it runs."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.gh = Fake(self.dir / "gh", REPO)
        # The sparse checkout: main's two scripts.
        self.work = self.dir / "work"
        for rel in ("scripts/build/rpm-lock.py", "scripts/release/rpm-lock-run.sh"):
            (self.work / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy(ROOT / rel, self.work / rel)
        self.temp = self.dir / "temp"
        self.temp.mkdir()
        self.output = self.dir / "output"
        self.output.touch()
        self.env = {"RUNNER_TEMP": str(self.temp), "GITHUB_OUTPUT": str(self.output), "START_SHA": sha(1)}
        self.env["LOCK_RUN_ID"] = "5"
        self.repos = (ROOT / "rpms" / "alma9.repos").read_bytes()
        self.lock = (ROOT / "rpms" / "alma9.lock").read_bytes()

    def setup_run(self, lock: bytes) -> None:
        data = zipped({"alma9.lock": lock})
        runs = f"repos/{REPO}/actions/runs/5/artifacts"
        self.gh.fixture(
            f"{runs}?per_page=100", {"total_count": 1, "artifacts": [{"name": "lock-alma9", "expired": False}]}
        )
        entry = {"id": 100, "expired": False, "size_in_bytes": len(data)}
        self.gh.fixture(f"{runs}?name=lock-alma9&per_page=100", {"artifacts": [entry]})
        self.gh.fixture(f"repos/{REPO}/actions/artifacts/100/zip", data)
        content = base64.encodebytes(self.repos).decode()
        self.gh.fixture(f"repos/{REPO}/contents/rpms/alma9.repos?ref={sha(1)}", {"type": "file", "content": content})

    def step(self):
        return run_step(self.gh, PUSH, "Download and check the lockfiles", self.env, cwd=self.work)

    def test_a_valid_lockfile(self):
        self.setup_run(self.lock)
        r = self.step()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.output.read_text(), f"locks=alma9={blob_sha(self.lock)}\n")
        self.assertEqual((self.temp / "locks" / "alma9.lock").read_bytes(), self.lock)

    def test_another_host(self):
        body = self.lock.decode().rsplit("# Seal: ", 1)[0]
        body = body.replace("https://repo.almalinux.org/", "https://mirror.example.net/")
        self.setup_run((body + f"# Seal: {hashlib.sha256(body.encode()).hexdigest()}\n").encode())
        r = self.step()
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("aren't", r.stderr)
        self.assertEqual(self.output.read_text(), "")

    def test_no_lockfiles(self):
        self.gh.fixture(f"repos/{REPO}/actions/runs/5/artifacts?per_page=100", {"total_count": 0, "artifacts": []})
        r = self.step()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.output.read_text(), "locks=\n")

    def test_a_failed_listing_fails(self):
        self.assertNotEqual(self.step().returncode, 0)


@needs_tools
class MatchStepTest(unittest.TestCase):
    """The push job's "Match them to the check" step."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.gh = Fake(self.dir / "gh", REPO)
        (self.dir / "locks").mkdir()
        (self.dir / "locks" / "alma9.lock").write_bytes(b"lock\n")
        self.good = f"alma9={blob_sha(b'lock' + bytes([10]))}"

    def step(self, found: str):
        return run_step(self.gh, PUSH, "Match them to the check", {"RUNNER_TEMP": str(self.dir), "LOCKS_FOUND": found})

    def test_match(self):
        r = self.step(self.good)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_mismatches(self):
        for found in (f"alma9={'a' * 40}", blob_sha(b"x"), f"../alma9={'a' * 40}"):
            with self.subTest(found=found):
                self.assertEqual(self.step(found).returncode, 1)
        (self.dir / "locks" / "alma10.lock").write_bytes(b"x")
        self.assertEqual(self.step(self.good).returncode, 1)


@needs_tools
class PushStepTest(unittest.TestCase):
    """The push job's "Commit and push" step: it names the commit it pushed."""

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir)
        self.gh = Fake(self.dir / "gh", REPO)
        self.work = self.dir / "work"
        script = self.work / "scripts" / "release" / "rpm-lock-run.sh"
        script.parent.mkdir(parents=True)
        self.output = self.dir / "output"
        self.output.touch()
        self.script = script

    def step(self, says: str):
        self.script.write_text(f"#!/bin/sh\nprintf '%s\\n' {says!r}\n")
        self.script.chmod(0o755)
        env = {"GITHUB_OUTPUT": str(self.output), "LOCKS_FOUND": f"alma9={sha(1)}", "RUNNER_TEMP": str(self.dir)}
        return run_step(self.gh, PUSH, "Commit and push", env, cwd=self.work)

    def test_pushed(self):
        r = self.step(f"Pushed {sha(7)} to renovate/rpm-repositories")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.output.read_text(), f"pushed={sha(7)}\n")

    def test_nothing_pushed(self):
        for says in ("standdown", "uptodate"):
            with self.subTest(says=says):
                self.assertEqual(self.step(says).returncode, 0)
                self.assertEqual(self.output.read_text(), "")


if __name__ == "__main__":
    unittest.main()
