#!/bin/bash
# Rebuild every XFS filesystem of a normalized disk from its own files, so
# that where XFS puts them on the disk is the same on every build.
# Usage: sudo repack-xfs.sh <loop device>
#
# <loop device> is the disk attached with vg0 active (scripts/build/disk.sh), as
# scripts/build/finalize-disk.sh does, after scripts/build/normalize.sh.
#
# The installer's XFS allocates in whatever order and from whatever CPU the
# install's writes happened to come, so two builds with identical files have
# different bytes on disk. This copies each filesystem's tree into a tmpfs in
# sorted order (readdir order is what mkfs.xfs walks), then recreates the
# filesystem on the same device with mkfs.xfs -p file=<tree> (xfsprogs 6.18+),
# with the original's UUID, label, geometry and features, and with
# DETERMINISTIC_SEED=1 and SOURCE_DATE_EPOCH set to the root directory's
# mtime: mkfs.xfs then lays the files out the same way every time, gives
# every inode the same generation number, and sets every atime, ctime and
# birth time (and the root's mtime) to that time. Other mtimes, modes,
# owners, xattrs (SELinux labels), hard links and holes are kept. mkfs.xfs
# discards the whole device first, so blocks no file uses read as zeros.
# The log is then formatted in full (xfs_db logformat), because a log that
# is mostly zeros isn't stored in the VHD, and XCP-ng can fill what the VHD
# leaves out with stale data, which the kernel won't mount.
#
# The LVM metadata's commit stamps also differ between builds;
# scripts/build/finalize-disk.sh fixes them next (scripts/build/lvm-metadata.py).

set -eux -o pipefail

if [[ $# -ne 1 || ! -b "$1" ]]; then
  echo "Usage: $0 <loop device>" >&2
  exit 2
fi
loop=$1

version=$(mkfs.xfs -V | sed -nE 's/^mkfs\.xfs version ([0-9]+)\.([0-9]+).*/\1 \2/p')
read -r major minor <<<"${version}"
if ((major < 6 || (major == 6 && minor < 18))); then
  echo "ERROR: repacking needs mkfs.xfs 6.18 or later (for -p file=<dir>); this is $(mkfs.xfs -V)" >&2
  exit 1
fi

work=$(mktemp -d)
mnt="${work}/mnt"
tree="${work}/tree"
mkdir -p "${mnt}" "${tree}"
cleanup() {
  set +e
  mountpoint -q "${mnt}" && umount "${mnt}"
  mountpoint -q "${tree}" && umount "${tree}"
  rm -rf "${work}"
}
trap cleanup EXIT

# The value of key=<value> in xfs_info's output.
info_value() { # <xfs_info output> <key>
  grep -oE "(^|[[:space:],])$2=[^[:space:],]+" <<<"$1" | head -1 | sed -E 's/.*=//'
}

# Fail unless every sector of <device>'s internal log has data: one of zeros
# would be missing from the VHD (see repack).
check_log_written() { # <name> <device>
  local name=$1 dev=$2 sb logstart logblocks blocksize daddr zeros
  sb=$(xfs_db -r -c "sb 0" -c "p logstart logblocks blocksize" "${dev}")
  logstart=$(sed -n 's/^logstart = //p' <<<"${sb}")
  logblocks=$(sed -n 's/^logblocks = //p' <<<"${sb}")
  blocksize=$(sed -n 's/^blocksize = //p' <<<"${sb}")
  # logstart is a filesystem block number (AG and block in it), not an offset.
  daddr=$(xfs_db -r -c "convert fsb ${logstart} daddr" "${dev}" | sed -nE 's/.*\(([0-9]+)\).*/\1/p')
  zeros=$(python3 -c '
import sys

dev, start, length = sys.argv[1], int(sys.argv[2]), int(sys.argv[3])
zero = bytes(512)
n = 0
with open(dev, "rb") as f:
    f.seek(start)
    while length > 0:
        chunk = f.read(min(length, 1 << 20))
        if not chunk:
            sys.exit("short read")
        length -= len(chunk)
        n += sum(chunk[i : i + 512] == zero for i in range(0, len(chunk), 512))
print(n)
' "${dev}" "$((daddr * 512))" "$((logblocks * blocksize))")
  if ((zeros != 0)); then
    echo "ERROR: ${name}'s XFS log has ${zeros} zeroed sectors, which the VHD wouldn't store" >&2
    exit 1
  fi
}

repack() { # <name> <device>
  local name=$1 dev=$2 info uuid label agcount isize logblocks k sde
  local -A f=()
  info=$(xfs_info "${dev}")
  for k in crc finobt sparse rmapbt reflink bigtime inobtcount nrext64 exchange metadir ftype parent; do
    f[${k}]=$(info_value "${info}" "${k}")
    f[${k}]=${f[${k}]:-0}
  done
  agcount=$(info_value "${info}" agcount)
  isize=$(info_value "${info}" isize)
  # The log line is the one after "log      =internal".
  logblocks=$(grep -E '^log[[:space:]]+=internal' <<<"${info}" | grep -oE 'blocks=[0-9]+' | cut -d= -f2)
  uuid=$(blkid -p -s UUID -o value "${dev}")
  label=$(blkid -p -s LABEL -o value "${dev}" || true)
  if ((f[metadir] != 0)); then
    echo "ERROR: ${name} uses metadir, which this script doesn't reproduce" >&2
    exit 1
  fi

  # Sorted, with holes, xattrs in every namespace but system.* (an ACL is
  # also in trusted.SGI_ACL_*, which XFS reads it from; mkfs.xfs 6.18 would
  # copy system.posix_acl_* as a user.* xattr).
  mount -o ro,norecovery,nouuid "${dev}" "${mnt}"
  # mkfs.xfs gives the root directory SOURCE_DATE_EPOCH as its mtime, so that
  # is the root's own mtime (normalize.sh clamped it to <epoch> or earlier).
  sde=$(stat -c %.9Y "${mnt}")
  if [[ ! "${sde}" =~ ^([1-9][0-9]*)\.0{9}$ ]]; then
    echo "ERROR: ${name}'s root directory mtime ${sde} isn't a whole second" >&2
    exit 1
  fi
  sde=${BASH_REMATCH[1]}
  mount -t tmpfs -o mode=0755,size=90% tmpfs "${tree}"
  tar --sort=name --sparse --numeric-owner --xattrs --xattrs-include='*' --xattrs-exclude='system.*' \
    -C "${mnt}" -cf - . |
    tar --numeric-owner --xattrs --xattrs-include='*' --xattrs-exclude='system.*' -C "${tree}" -xpf -
  umount "${mnt}"

  local args=(
    -f -q
    -m "uuid=${uuid},crc=${f[crc]},finobt=${f[finobt]},rmapbt=${f[rmapbt]},reflink=${f[reflink]},bigtime=${f[bigtime]},inobtcount=${f[inobtcount]}"
    -i "size=${isize},sparse=${f[sparse]},nrext64=${f[nrext64]},exchange=${f[exchange]}"
    -n "ftype=${f[ftype]},parent=${f[parent]}"
    -d "agcount=${agcount}"
    -l "size=${logblocks}b"
    -p "file=${tree}"
  )
  if [[ -n "${label}" ]]; then args+=(-L "${label}"); fi
  SOURCE_DATE_EPOCH=${sde} DETERMINISTIC_SEED=1 mkfs.xfs "${args[@]}" "${dev}"
  # mkfs.xfs writes only the log's first record and leaves the rest of the
  # log discarded, i.e. zeros, so the VHD doesn't store it. A hypervisor that
  # imports the VHD onto storage it doesn't zero first (XCP-ng does) then has
  # stale bytes there, and the kernel refuses the log ("Log inconsistent",
  # "log has mismatched uuid") and won't mount the filesystem. Formatting the
  # log at cycle 2 stamps every one of its sectors with cycle 1 behind the
  # cycle 2 head (as xfs_repair does), so the VHD carries the whole log.
  xfs_db -x -c "logformat -c 2" "${dev}"
  check_log_written "${name}" "${dev}"
  umount "${tree}"
  echo "Repacked ${name}"
}

repack boot "${loop}p2"
for lv in root opt var logs auditlogs home; do
  repack "${lv}" "/dev/vg0/${lv}"
done
