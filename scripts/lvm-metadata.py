#!/usr/bin/env python3
"""Make an LVM physical volume's metadata area the same on every build.

Usage: lvm-metadata.py <pv device or file> <epoch>

Every time LVM commits metadata it stamps the text with the committing
host's name and the time (creation_host, creation_time), and it leaves the
previous copies in the metadata area's ring buffer. http/storage.ks.pkrtpl
fixes the IDs and the volumes' own creation times, but the commit stamps and
stale copies still differ between builds. This rewrites the current copy with
creation_host "localhost" and creation_time <epoch> at the start of the ring,
zeroes everything else in the area, and recomputes LVM's checksums. Run it
with the volume group deactivated.
"""

import re
import struct
import sys
import zlib

SECTOR = 512
INITIAL_CRC = 0xF597A6CF
MDA_MAGIC = b" LVM2 x[5A%r0N*>"
MDA_HEADER_SIZE = 512


def lvm_crc(data: bytes, initial: int = INITIAL_CRC) -> int:
    # LVM's calc_crc: CRC-32 (0xEDB88320) from <initial>, without the final
    # inversion zlib applies.
    return (~zlib.crc32(data, ~initial & 0xFFFFFFFF)) & 0xFFFFFFFF


def read_label(f) -> tuple[list, list]:
    for sector in range(4):
        f.seek(sector * SECTOR)
        buf = f.read(SECTOR)
        if buf[:8] == b"LABELONE":
            break
    else:
        sys.exit("no LVM label in the first four sectors")
    crc = struct.unpack_from("<I", buf, 16)[0]
    if lvm_crc(buf[20:]) != crc:
        sys.exit("LVM label checksum mismatch")
    (offset,) = struct.unpack_from("<I", buf, 20)
    pos = offset + 32 + 8  # pv_header: uuid[32], device_size
    areas = []
    for _ in range(2):  # data areas, then metadata areas
        lst = []
        while True:
            off, size = struct.unpack_from("<QQ", buf, pos)
            pos += 16
            if off == 0 and size == 0:
                break
            lst.append((off, size))
        areas.append(lst)
    return areas[0], areas[1]


def main() -> None:
    if len(sys.argv) != 3 or not sys.argv[2].isdigit():
        sys.exit(__doc__)
    path, epoch = sys.argv[1], sys.argv[2]
    with open(path, "r+b", buffering=0) as f:
        _, mdas = read_label(f)
        if len(mdas) != 1:
            sys.exit(f"expected one metadata area, found {len(mdas)}")
        mda_off, mda_size = mdas[0]
        f.seek(mda_off)
        mda = bytearray(f.read(mda_size))
        hdr_crc, magic, version, start, size = struct.unpack_from("<I16sIQQ", mda, 0)
        if magic != MDA_MAGIC or version != 1 or start != mda_off or size != mda_size:
            sys.exit("unexpected metadata area header")
        if lvm_crc(bytes(mda[4:MDA_HEADER_SIZE])) != hdr_crc:
            sys.exit("metadata area header checksum mismatch")
        locn = 4 + 16 + 4 + 8 + 8
        off, tsize, tcrc, flags = struct.unpack_from("<QQII", mda, locn)
        nxt = struct.unpack_from("<QQII", mda, locn + 24)
        if nxt[0] != 0 or nxt[1] != 0:
            sys.exit("more than one metadata location in use")
        if off + tsize > mda_size:
            sys.exit("the metadata text wraps around the ring; not handled")
        text = bytes(mda[off : off + tsize])
        if lvm_crc(text) != tcrc:
            sys.exit("metadata text checksum mismatch")

        # creation_time carries a comment with the time in words, in the
        # host's time zone; the new line has none.
        old = re.findall(rb"^creation_(?:host|time) = [^\n]*", text, re.M)
        new = re.sub(rb'^creation_host = "[^"\n]*"[^\n]*', b'creation_host = "localhost"', text, flags=re.M)
        new = re.sub(rb"^creation_time = \d+[^\n]*", b"creation_time = " + epoch.encode(), new, flags=re.M)
        new_off = MDA_HEADER_SIZE

        out = bytearray(mda_size)
        struct.pack_into("<I16sIQQ", out, 0, 0, MDA_MAGIC, 1, start, size)
        struct.pack_into("<QQII", out, locn, new_off, len(new), lvm_crc(new), flags)
        out[new_off : new_off + len(new)] = new
        struct.pack_into("<I", out, 0, lvm_crc(bytes(out[4:MDA_HEADER_SIZE])))
        f.seek(mda_off)
        f.write(out)
        for line in old:
            print(f"{path}: was {line.decode()}")
        seqno = re.search(rb"seqno = (\d+)", new)
        print(f"{path}: metadata (seqno {seqno.group(1).decode() if seqno else '?'}) rewritten at the start of the ring")


if __name__ == "__main__":
    main()
