"""Tests for scripts/build/shadow-dates.py.

Run: python3 -m unittest discover -s scripts/tests
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "build" / "shadow-dates.py"

spec = importlib.util.spec_from_file_location("shadow_dates", SCRIPT)
sd = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sd)

# 2026-12-04T23:00:00Z and 2026-12-05T00:30:00Z: days 20791 and 20792.
EPOCH = 1796425200
DAY = EPOCH // 86400

SHADOW = (
    "root:!*:20792:0:99999:7:::\n"
    "bin:*:20792:0:99999:7:::\n"
    "sshd:!*:20792::::::\n"
    "nobody:!*:::::::\n"
    "temp:$6$x:0:0:99999:7:::\n"
    f"ansible:!!:{DAY}:7:999999999999:7:::\n"
)


class SetDays(unittest.TestCase):
    def test_dated_entries_get_the_epoch_day(self):
        text, changed = sd.set_days(SHADOW, DAY)
        self.assertEqual(changed, 3)
        self.assertEqual(
            text,
            f"root:!*:{DAY}:0:99999:7:::\n"
            f"bin:*:{DAY}:0:99999:7:::\n"
            f"sshd:!*:{DAY}::::::\n"
            "nobody:!*:::::::\n"
            "temp:$6$x:0:0:99999:7:::\n"
            f"ansible:!!:{DAY}:7:999999999999:7:::\n",
        )

    def test_builds_on_different_days_agree(self):
        other = SHADOW.replace(":20792:", ":20791:")
        self.assertEqual(sd.set_days(SHADOW, DAY)[0], sd.set_days(other, DAY)[0])

    def test_rejects_a_malformed_line(self):
        with self.assertRaises(ValueError):
            sd.set_days("root:!*:20792\n", DAY)
        with self.assertRaises(ValueError):
            sd.set_days("root:!*:-1:0:99999:7:::\n", DAY)


class Main(unittest.TestCase):
    def test_rewrites_in_place(self):
        with tempfile.TemporaryDirectory() as d:
            paths = [Path(d, "shadow"), Path(d, "shadow-")]
            for p in paths:
                p.write_text(SHADOW)
            inodes = [os.stat(p).st_ino for p in paths]
            subprocess.run([sys.executable, str(SCRIPT), str(EPOCH), *map(str, paths)], check=True)
            for p, ino in zip(paths, inodes):
                self.assertEqual(os.stat(p).st_ino, ino)
                self.assertEqual(p.read_text(), sd.set_days(SHADOW, DAY)[0])

    def test_usage(self):
        r = subprocess.run([sys.executable, str(SCRIPT), "x", "/nonexistent"], capture_output=True)
        self.assertEqual(r.returncode, 2)


if __name__ == "__main__":
    unittest.main()
