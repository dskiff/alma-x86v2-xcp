"""Tests for scripts/release/inputs.py and release/inputs.toml.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release" / "inputs.py"
TABLE = ROOT / "release" / "inputs.toml"

sys.path.insert(0, str(ROOT / "scripts" / "release"))  # the scripts import release_common
spec = importlib.util.spec_from_file_location("release_inputs", SCRIPT)
release_inputs = importlib.util.module_from_spec(spec)
sys.modules["release_inputs"] = release_inputs  # dataclasses look their module up
spec.loader.exec_module(release_inputs)

LOCK = """\
# header
repo baseos https://example.org/9/BaseOS/ 100
comps baseos repodata/c.xml aaaa
rpm baseos Packages/bash-5.1.rpm bbbb 10
"""

HCL = """\
source "qemu" "IMAGE" {
  iso_url      = "https://example.org/1.iso"
  iso_checksum = "sha256:1111"
  memory       = 4096
}
"""

COMMON = """\
packer {
  required_plugins {
    qemu = {
      version = "1.1.8"
      source  = "github.com/hashicorp/qemu"
    }
  }
}
locals { x = 1 }
"""


class Repo:
    """A throwaway git repository with the real class table."""

    def __init__(self, root: Path):
        self.root = root
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.email", "test@example.org")
        self.git("config", "user.name", "test")
        self.git("config", "commit.gpgsign", "false")
        (root / "release").mkdir()
        shutil.copy(TABLE, root / "release" / "inputs.toml")
        files = {"README.md": "readme\n", "build.sh": "#!/bin/bash\n", "common.pkr.hcl": COMMON}
        for image in ("alma9", "alma10"):
            files[f"rpms/{image}.lock"] = LOCK
            files[f"{image}.pkr.hcl"] = HCL.replace("IMAGE", image)
        self.commit(files, "initial")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(self.root), *args], check=True, capture_output=True, text=True
        ).stdout.strip()

    def commit(self, files: dict[str, str | None], message: str = "change") -> str:
        for name, content in files.items():
            path = self.root / name
            if content is None:
                path.unlink()
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)
        return self.git("rev-parse", "HEAD")

    def edit(self, name: str, old: str, new: str) -> str:
        text = (self.root / name).read_text()
        if old not in text:
            raise AssertionError(f"{old!r} not in {name}")
        return self.commit({name: text.replace(old, new)})

    def run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(self.root), *args], capture_output=True, text=True
        )

    def classify(self, base: str, head: str = "HEAD", *extra: str) -> dict:
        result = self.run("classify", *extra, base, head)
        if result.returncode != 0:
            raise AssertionError(result.stderr)
        return json.loads(result.stdout)


class GlobTest(unittest.TestCase):
    def match(self, glob: str, path: str) -> bool:
        import re

        return re.fullmatch(release_inputs.glob_regex(glob), path) is not None

    def test_star_stays_in_segment(self):
        self.assertTrue(self.match("scripts/guest/check-*.sh", "scripts/guest/check-sshd.sh"))
        self.assertFalse(self.match("scripts/*.sh", "scripts/repro/snapshot.sh"))

    def test_double_star_crosses_segments(self):
        self.assertTrue(self.match("scripts/repro/**", "scripts/repro/a/b.py"))
        self.assertTrue(self.match("**/x.yml", "x.yml"))
        self.assertTrue(self.match("**/x.yml", "a/b/x.yml"))

    def test_dots_are_literal(self):
        self.assertFalse(self.match("build.sh", "buildxsh"))


class ClassifyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.tmp.name))
        self.base = self.repo.git("rev-parse", "HEAD")

    def tearDown(self):
        self.tmp.cleanup()

    def test_nothing_changed(self):
        r = self.repo.classify(self.base)
        self.assertEqual(r["paths"], [])
        for image in r["images"].values():
            self.assertEqual(image["rule"], "drift")
        self.assertFalse(r["reproducibility_check"])

    def test_readme_only_is_drift(self):
        self.repo.commit({"README.md": "new\n"})
        r = self.repo.classify(self.base)
        self.assertEqual(r["images"]["alma9"]["rule"], "drift")
        self.assertEqual(r["images"]["alma9"]["classes"], {"not-input": ["README.md"]})
        self.assertFalse(r["reproducibility_check"])

    def test_package_change_releases_only_that_image(self):
        self.repo.edit("rpms/alma9.lock", "bash-5.1.rpm bbbb", "bash-5.2.rpm cccc")
        r = self.repo.classify(self.base)
        self.assertEqual(r["images"]["alma9"]["rule"], "release")
        self.assertEqual(r["images"]["alma9"]["classes"], {"packages": ["rpms/alma9.lock"]})
        # Image scope: alma9's lockfile can't explain a change to alma10.
        self.assertEqual(r["images"]["alma10"]["rule"], "drift")
        self.assertEqual(r["images"]["alma10"]["classes"], {})
        self.assertTrue(r["reproducibility_check"])

    def test_revision_only_lock_bump(self):
        self.repo.edit("rpms/alma9.lock", "BaseOS/ 100", "BaseOS/ 101")
        r = self.repo.classify(self.base)
        alma9 = r["images"]["alma9"]
        self.assertEqual(alma9["rule"], "drift")
        self.assertTrue(alma9["revision_only_lock_bump"])
        self.assertEqual(alma9["classes"], {"repo-revision": ["rpms/alma9.lock"]})
        self.assertFalse(r["images"]["alma10"]["revision_only_lock_bump"])
        # The Reproducibility workflow still builds, to show nothing changed.
        self.assertTrue(r["reproducibility_check"])

    def test_revision_and_package_bump_releases(self):
        text = LOCK.replace("BaseOS/ 100", "BaseOS/ 101").replace("c.xml aaaa", "c.xml dddd")
        self.repo.commit({"rpms/alma9.lock": text})
        alma9 = self.repo.classify(self.base)["images"]["alma9"]
        self.assertEqual(alma9["rule"], "release")
        self.assertFalse(alma9["revision_only_lock_bump"])
        self.assertEqual(set(alma9["classes"]), {"packages", "repo-revision"})

    def test_lock_comment_is_not_an_input(self):
        self.repo.edit("rpms/alma10.lock", "# header", "# a new header")
        alma10 = self.repo.classify(self.base)["images"]["alma10"]
        self.assertEqual(alma10["classes"], {"not-input": ["rpms/alma10.lock"]})
        self.assertEqual(alma10["rule"], "drift")

    def test_iso_lines(self):
        self.repo.edit("alma10.pkr.hcl", "sha256:1111", "sha256:2222")
        r = self.repo.classify(self.base)
        self.assertEqual(r["images"]["alma10"]["classes"], {"iso": ["alma10.pkr.hcl"]})
        self.assertEqual(r["images"]["alma10"]["rule"], "release")
        self.assertEqual(r["images"]["alma9"]["rule"], "drift")

    def test_other_template_lines_are_definition(self):
        self.repo.edit("alma9.pkr.hcl", "4096", "8192")
        alma9 = self.repo.classify(self.base)["images"]["alma9"]
        self.assertEqual(alma9["classes"], {"definition": ["alma9.pkr.hcl"]})

    def test_plugin_pin_is_tooling(self):
        self.repo.edit("common.pkr.hcl", '"1.1.8"', '"1.1.9"')
        r = self.repo.classify(self.base)
        for image in ("alma9", "alma10"):
            self.assertEqual(r["images"][image]["classes"], {"tooling": ["common.pkr.hcl"]})
            self.assertEqual(r["images"][image]["rule"], "hold")

    def test_tooling_holds_over_release(self):
        self.repo.edit("rpms/alma9.lock", "bbbb", "eeee")
        self.repo.commit({"build.sh": "#!/bin/bash\necho\n"})
        alma9 = self.repo.classify(self.base)["images"]["alma9"]
        self.assertEqual(alma9["rule"], "hold")
        self.assertEqual(alma9["reason"], "Build tooling changed")
        self.assertEqual(list(alma9["classes"]), ["packages", "tooling"])

    def test_unknown_path_is_tooling(self):
        self.repo.commit({"scripts/new-thing.sh": "#!/bin/bash\n"})
        r = self.repo.classify(self.base)
        (path,) = r["paths"]
        self.assertTrue(path["unclassified"])
        self.assertEqual(path["classes"], ["tooling"])
        self.assertEqual(r["images"]["alma9"]["rule"], "hold")

    def test_deleted_file(self):
        self.repo.commit({"rpms/alma10.lock": None})
        alma10 = self.repo.classify(self.base)["images"]["alma10"]
        self.assertEqual(alma10["rule"], "release")
        self.assertIn("packages", alma10["classes"])

    def test_check_machinery_reruns_reproducibility(self):
        self.repo.commit({".github/workflows/reproducibility.yml": "name: x\n"})
        r = self.repo.classify(self.base)
        self.assertTrue(r["reproducibility_check"])

    def test_merge_base(self):
        self.repo.git("checkout", "-q", "-b", "pr")
        self.repo.commit({"README.md": "pr\n"})
        self.repo.git("checkout", "-q", "main")
        main = self.repo.commit({"build.sh": "#!/bin/bash\nmain\n"})
        # Two-dot: main's change shows as reverted. From the merge base: only the PR's.
        self.assertEqual(self.repo.classify(main, "pr")["images"]["alma9"]["rule"], "hold")
        r = self.repo.classify(main, "pr", "--merge-base")
        self.assertEqual(r["base"], self.base)
        self.assertEqual(r["images"]["alma9"]["rule"], "drift")

    def test_summary(self):
        self.repo.edit("rpms/alma9.lock", "bbbb", "ffff")
        out = Path(self.tmp.name) / "summary.md"
        self.repo.classify(self.base, "HEAD", "--summary", str(out))
        text = out.read_text()
        self.assertIn("| alma9 | release | Packages changed | Packages |", text)
        self.assertIn("`rpms/alma9.lock`", text)


class CheckTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.repo = Repo(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def write_table(self, paths: str) -> None:
        table = """\
images = ["alma9", "alma10"]
[classes.not-input]
title = "Not an input"
rule = "drift"
description = ""
[classes.tooling]
title = "Build tooling"
rule = "hold"
description = ""
"""
        (self.repo.root / "release" / "inputs.toml").write_text(table + paths)

    def test_unmatched_overlap_and_unused(self):
        self.write_table("""
[[paths]]
globs = ["release/**", "README.md", "*.pkr.hcl", "rpms/**"]
default-class = "not-input"
[[paths]]
globs = ["README.md"]
default-class = "tooling"
[[paths]]
globs = ["nothing/**"]
default-class = "tooling"
""")
        result = self.repo.run("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("build.sh: not in release/inputs.toml", result.stderr)
        self.assertIn("README.md: in more than one entry", result.stderr)
        self.assertIn("(nothing/**): matches no tracked file", result.stderr)

    def test_unknown_class(self):
        self.write_table("""
[[paths]]
globs = ["**"]
default-class = "nope"
""")
        result = self.repo.run("check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown class nope", result.stderr)


class ImageListTest(unittest.TestCase):
    FILES = {"common.pkr.hcl", "alma9.pkr.hcl", "http/alma9.ks.pkrtpl", "rpms/alma9.repos", "rpms/alma9.lock"}

    def test_complete_image(self):
        self.assertEqual(release_inputs.image_errors(["alma9"], self.FILES), [])

    def test_new_image_needs_no_lockfile(self):
        files = self.FILES | {"alma11.pkr.hcl", "http/alma11.ks.pkrtpl", "rpms/alma11.repos"}
        self.assertEqual(release_inputs.image_errors(["alma9", "alma11"], files), [])

    def test_missing_files(self):
        errors = release_inputs.image_errors(["alma9", "alma11"], self.FILES | {"alma11.pkr.hcl"})
        self.assertEqual(len(errors), 2, errors)
        self.assertIn("image alma11: no http/alma11.ks.pkrtpl", errors[0])
        self.assertIn("image alma11: no rpms/alma11.repos", errors[1])

    def test_unlisted_template(self):
        errors = release_inputs.image_errors([], self.FILES)
        self.assertIn("alma9.pkr.hcl: a template for an image release/inputs.toml's images doesn't list", errors)

    def test_bad_name_and_duplicate(self):
        errors = release_inputs.image_errors(["alma9", "alma9", "rocky9"], self.FILES)
        self.assertTrue(any("twice" in e for e in errors), errors)
        self.assertTrue(any("'rocky9': names are alma<major version>" in e for e in errors), errors)

    def test_images_command(self):
        images = release_inputs.Table.load(TABLE).images
        for args, want in ((["images"], " ".join(images)), (["images", "--json"], json.dumps(images))):
            cmd = [sys.executable, str(SCRIPT), "--repo", str(ROOT), *args]
            p = subprocess.run(cmd, capture_output=True, text=True)
            self.assertEqual((p.returncode, p.stdout), (0, want + "\n"), p.stderr)


class RealTableTest(unittest.TestCase):
    def test_every_tracked_file_has_one_entry(self):
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "--repo", str(ROOT), "check"], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
