"""Tests for scripts/release/package.sh.

Run: python3 -m unittest discover -s scripts/tests

Needs zstd, as the release's runners have it; skipped without it.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "release" / "package.sh"
VERSION = "v0.20261210.0"


def iso_version(image: str) -> str:
    """The AlmaLinux version of the image's installer ISO, from its template."""
    m = re.search(r"/AlmaLinux-([0-9]+\.[0-9]+)-[^/\"]*-boot\.iso\"", (ROOT / f"{image}.pkr.hcl").read_text())
    assert m, f"{image}.pkr.hcl's iso_url moved: update this test"
    return m.group(1)


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(shutil.which("zstd"), "needs zstd")
class PackageTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.image = "alma9"
        self.build = self.make_build(iso_version(self.image))

    def make_build(self, installed: str) -> Path:
        build = self.tmp / f"alma_9_{installed}"
        (build / "build-evidence").mkdir(parents=True)
        (build / "content-digest").mkdir()
        (build / "packer-alma9").mkdir()
        (build / "packer-alma9" / "disk").write_bytes(b"qcow2")
        vhd = build / f"{build.name}.vhd"
        vhd.write_bytes(os.urandom(1 << 16) + bytes(1 << 20))
        (build / "SHA256SUMS").write_text(f"{sha256(vhd)}  {vhd.name}\n")
        (build / "build-evidence" / "os-release").write_text(f'NAME="AlmaLinux"\nVERSION_ID="{installed}"\n')
        (build / "content-digest" / "DIGEST").write_text("c" * 64 + "\n")
        return build

    def run_script(self, *args: str | Path) -> subprocess.CompletedProcess:
        return subprocess.run([str(SCRIPT), *map(str, args)], capture_output=True, text=True, cwd=self.tmp, check=False)

    def pack(self) -> Path:
        out = self.tmp / "pack"
        p = self.run_script("pack", self.build, self.image, out)
        self.assertEqual(p.returncode, 0, p.stderr)
        return out

    def assertFails(self, p: subprocess.CompletedProcess, message: str) -> None:
        self.assertEqual(p.returncode, 1, p.stderr)
        self.assertIn(f"::error::{message}", p.stderr)

    def test_round_trip(self):
        pack = self.pack()
        vhd = self.build / f"{self.build.name}.vhd"
        dist = self.tmp / "dist"
        p = self.run_script("assets", pack, self.image, VERSION, dist, sha256(vhd), "c" * 64)
        self.assertEqual(p.returncode, 0, p.stderr)
        name = f"alma9-{iso_version(self.image)}-{VERSION}"
        self.assertEqual(
            sorted(f.name for f in dist.iterdir()),
            sorted(f"{name}{ext}" for ext in (".SHA256SUMS", ".content-digest", ".evidence.tar.gz", ".vhd.zst")),
        )
        zst = dist / f"{name}.vhd.zst"
        self.assertEqual(
            (dist / f"{name}.SHA256SUMS").read_text(),
            f"{sha256(vhd)}  {name}.vhd\n{sha256(zst)}  {name}.vhd.zst\n",
        )
        self.assertEqual((dist / f"{name}.content-digest").read_text(), "c" * 64 + "\n")
        with tarfile.open(dist / f"{name}.evidence.tar.gz") as t:
            names = t.getnames()
        self.assertIn("./runner.txt", names)
        self.assertIn("./build-evidence/os-release", names)
        self.assertNotIn(f"./{vhd.name}", names)
        self.assertFalse([n for n in names if n.startswith("./packer-alma9")])

    def test_verify_decompresses_the_vhd(self):
        pack = self.pack()
        out = self.tmp / "image.vhd"
        vhd = self.build / f"{self.build.name}.vhd"
        p = self.run_script("verify", pack, out)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(out.read_bytes(), vhd.read_bytes())

    def test_installed_newer_than_the_iso(self):
        self.build = self.make_build(iso_version(self.image) + "1")
        p = self.run_script("pack", self.build, self.image, self.tmp / "pack")
        self.assertFails(p, "rpms/alma9.lock installs AlmaLinux")
        self.assertIn("bump whichever is behind", p.stderr)

    def test_installed_older_than_the_iso(self):
        major, minor = iso_version(self.image).split(".")
        self.build = self.make_build(f"{major}.{int(minor) - 1}" if int(minor) else f"{int(major) - 1}.9")
        self.assertFails(self.run_script("pack", self.build, self.image, self.tmp / "pack"), "rpms/alma9.lock")

    def test_tampered_vhd_zst(self):
        pack = self.pack()
        other = self.tmp / "other"
        other.write_bytes(b"not the image")
        subprocess.run(["zstd", "-q", "-f", "-o", str(pack / "image.vhd.zst"), str(other)], check=True)
        p = self.run_script("assets", pack, self.image, VERSION, self.tmp / "dist")
        self.assertFails(p, "The pack's .vhd.zst decompresses to")
        self.assertFalse((self.tmp / "dist").exists())

    def test_bad_content_digest(self):
        pack = self.pack()
        (pack / "content-digest").write_text("not-a-digest\n")
        p = self.run_script("assets", pack, self.image, VERSION, self.tmp / "dist")
        self.assertFails(p, f"{pack}/content-digest doesn't start with a SHA-256 digest")

    def test_not_what_the_check_judged(self):
        pack = self.pack()
        vhd = sha256(self.build / f"{self.build.name}.vhd")
        p = self.run_script("verify", pack, self.tmp / "a.vhd", "0" * 64, "c" * 64)
        self.assertFails(p, f"The pack's .vhd is {vhd}, not {'0' * 64}")
        p = self.run_script("verify", pack, self.tmp / "b.vhd", vhd, "d" * 64)
        self.assertFails(p, f"The pack's content digest is {'c' * 64}, not {'d' * 64}")

    def test_missing_pack_dir(self):
        p = self.run_script("assets", self.tmp / "nope", self.image, VERSION, self.tmp / "dist")
        self.assertFails(p, f"{self.tmp / 'nope'} isn't a directory")

    def test_out_dir_must_be_new(self):
        pack = self.pack()
        (self.tmp / "dist").mkdir()
        p = self.run_script("assets", pack, self.image, VERSION, self.tmp / "dist")
        self.assertFails(p, f"{self.tmp / 'dist'} already exists")
        self.assertFails(self.run_script("pack", self.build, self.image, pack), f"{pack} already exists")

    def test_arguments(self):
        self.assertEqual(self.run_script("pack").returncode, 2)
        self.assertEqual(self.run_script("verify", "x").returncode, 2)
        self.assertEqual(self.run_script("frobnicate").returncode, 2)


if __name__ == "__main__":
    unittest.main()
