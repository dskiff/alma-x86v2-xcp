#!/usr/bin/env python3
"""Give an LVM devices file (/etc/lvm/devices/system.devices) a fixed HOSTNAME.

Usage: lvm-devices-file.py <system.devices>

LVM records the host's name in the devices file. The installer's hostname
comes from a reverse DNS lookup of the build VM's address through the build
host's resolver, so it names the build host's network on some runners
(ip-10-0-2-15.<region>.compute.internal) and is localhost.localdomain on
others. This sets it to localhost.localdomain and recomputes the file's
HASH line (LVM's CRC of the lines after the header), rewriting the file in
place so it keeps its inode and SELinux label.
"""

import re
import sys
import zlib

INITIAL_CRC = 0xF597A6CF


def lvm_crc(data: bytes) -> int:
    # As in scripts/build/lvm-metadata.py.
    return (~zlib.crc32(data, ~INITIAL_CRC & 0xFFFFFFFF)) & 0xFFFFFFFF


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    path = sys.argv[1]
    with open(path, "rb") as f:
        text = f.read()
    m = re.match(rb"((?:#[^\n]*\n)*?)# HASH=(\d+)\n(.*)\Z", text, re.S)
    if not m:
        sys.exit(f"{path}: no HASH line")
    head, old_hash, body = m.group(1), int(m.group(2)), m.group(3)
    if lvm_crc(body) != old_hash:
        sys.exit(f"{path}: HASH doesn't match the file; not changing it")
    body = re.sub(rb"^HOSTNAME=[^\n]*", b"HOSTNAME=localhost.localdomain", body, count=1, flags=re.M)
    with open(path, "r+b") as f:
        f.write(head + b"# HASH=%d\n" % lvm_crc(body) + body)
        f.truncate()


if __name__ == "__main__":
    main()
