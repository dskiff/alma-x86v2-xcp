#!/usr/bin/env python3
"""Fill what a VHD doesn't store with junk, in a qcow2 overlay of it.

Usage: stale-fill.py <image.vhd> <overlay.qcow2>

A dynamic VHD leaves out every block that is all zeros, and a reader is meant
to see zeros there. XCP-ng doesn't always: importing a VHD onto storage it
doesn't zero first leaves whatever that storage held before in the blocks the
VHD left out. An image that needs any of those blocks to read as zeros (an
XFS log is one) boots in QEMU and fails in XCP-ng.

This writes a non-zero pattern into <overlay.qcow2> (whose backing file is
<image.vhd>) over every range the VHD doesn't store, so a VM booted from the
overlay sees what such an import would. The writes are compressed clusters
of one repeated byte, so the overlay stays small.
"""

import json
import subprocess
import sys

PATTERN = "0xa5"
CLUSTER = 64 * 1024  # qcow2's default; compressed writes must be whole clusters
CHUNK = 1 << 30  # qemu-io takes at most ~2 GiB in one write


def commands(extents: list[dict]) -> list[str]:
    cmds = []

    def write(start: int, length: int, compressed: bool) -> None:
        flag = "-c " if compressed else ""
        for off in range(start, start + length, CHUNK):
            n = min(CHUNK, start + length - off)
            cmds.append(f"write {flag}-P {PATTERN} {off} {n}")

    for e in extents:
        if e["data"]:
            continue
        start, end = e["start"], e["start"] + e["length"]
        a = -(-start // CLUSTER) * CLUSTER
        b = end // CLUSTER * CLUSTER
        if a >= b:
            write(start, end - start, False)
            continue
        if start < a:
            write(start, a - start, False)
        write(a, b - a, True)
        if b < end:
            write(b, end - b, False)
    return cmds


def main() -> None:
    if len(sys.argv) != 3:
        sys.exit("Usage: stale-fill.py <image.vhd> <overlay.qcow2>")
    vhd, overlay = sys.argv[1], sys.argv[2]
    extents = json.loads(subprocess.check_output(["qemu-img", "map", "--output=json", "-f", "vpc", vhd]))
    cmds = commands(extents)
    args = ["qemu-io", "-f", "qcow2"]
    for c in cmds:
        args += ["-c", c]
    out = subprocess.run([*args, overlay], check=True, capture_output=True, text=True).stdout
    # qemu-io reports a failed command but still exits 0 for some of them.
    if out.count("wrote ") != len(cmds):
        sys.exit(f"qemu-io didn't complete every write:\n{out}")
    hidden = sum(e["length"] for e in extents if not e["data"])
    print(f"{overlay}: filled {hidden} bytes the VHD doesn't store with {PATTERN}")


if __name__ == "__main__":
    main()
