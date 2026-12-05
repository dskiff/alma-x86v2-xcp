#!/usr/bin/env python3
"""Set the last-password-change day in shadow files to a fixed day.
Usage: shadow-dates.py <epoch> <shadow file>...

Each /etc/shadow entry's third field is the day (since 1970-01-01, UTC) its
password last changed. useradd and systemd-sysusers fill it with the day they
ran (Anaconda for root, every package that adds a system user), so two builds
of the same packages on different days write different shadow files. This
sets every such day to <epoch>'s, the newest package's build day: as the
kickstart's chage does for ansible, and in the past, as the CIS rules want.

An empty field (no password aging) and 0 (change at next login) mean
something other than a date, and are kept. The file is rewritten in place,
keeping its inode and so its mode and SELinux label.

normalize.sh runs this on the finished disk, on /etc/shadow and its backup
/etc/shadow-.
"""

import sys

SECONDS_PER_DAY = 86400


def set_days(text, day):
    """The shadow file's text with each dated entry's day set to day, and how
    many entries it changed."""
    lines = text.split("\n")
    changed = 0
    for i, line in enumerate(lines):
        if not line:
            continue
        fields = line.split(":")
        if len(fields) != 9:
            raise ValueError(f"line {i + 1} has {len(fields)} fields, not 9")
        lastchg = fields[2]
        if lastchg == "" or lastchg == "0":
            continue
        if not lastchg.isdigit():
            raise ValueError(f"line {i + 1}: last change {lastchg!r} isn't a day")
        if lastchg != str(day):
            fields[2] = str(day)
            lines[i] = ":".join(fields)
            changed += 1
    return "\n".join(lines), changed


def main():
    if len(sys.argv) < 3 or not sys.argv[1].isdigit():
        print(__doc__, file=sys.stderr)
        sys.exit(2)
    day = int(sys.argv[1]) // SECONDS_PER_DAY
    for path in sys.argv[2:]:
        with open(path, "r+", encoding="utf-8") as f:
            text, changed = set_days(f.read(), day)
            f.seek(0)
            f.write(text)
            f.truncate()
        print(f"{path}: last change of {changed} entries set to day {day}")


if __name__ == "__main__":
    main()
