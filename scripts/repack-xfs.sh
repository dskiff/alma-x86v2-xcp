#!/bin/bash
# Rebuild every XFS filesystem of a normalized disk from its own files, so
# that where XFS puts them on the disk is the same on every build.
# Usage: sudo repack-xfs.sh <loop device>
#
# <loop device> is the disk attached with vg0 active (scripts/disk.sh), as
# scripts/finalize-disk.sh does, after scripts/normalize.sh.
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
#
# mkfs.xfs writes one record at the start of each log and leaves the rest
# zeros, which the VHD doesn't store. But a VHD's unstored blocks only read as
# zeros on a new disk: imported over a used one (a raw volume, or a VDI that
# held an earlier image), they keep what was there, and XFS refuses to mount
# a log with someone else's records after its head ("log has mismatched
# uuid", "Log inconsistent"). So each log is then formatted in full, at cycle
# 2 (xfs_db logformat): every sector of it holds a record, the VHD stores all
# of it, and a mount never depends on what the disk held before. It costs
# the VHD each log's size (64 MiB a filesystem); the records compress away.
#
# The LVM metadata's commit stamps also differ between builds;
# scripts/finalize-disk.sh fixes them next (scripts/lvm-metadata.py).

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

# Format the whole log, so that none of it is left to the disk's old contents
# (see the top of this file). xfs_db exits 0 even when a command fails, so
# check the result: no sector of the log is zeros.
fill_log() { # <name> <device>
  local name=$1 dev=$2 logstart logblocks blocksize start sectors zero
  xfs_db -x -c 'logformat -c 2' "${dev}"
  # Three lines of "<field> = <number>", in the order asked for.
  read -r logstart logblocks blocksize < <(
    xfs_db -r -c 'sb 0' -c 'p logstart logblocks blocksize' "${dev}" | awk '{print $3}' | paste -sd' '
  )
  # "0x200030 (2097200)": the log's first 512-byte sector.
  start=$(xfs_db -r -c "convert fsblock ${logstart} daddr" "${dev}" | sed -nE 's/.*\(([0-9]+)\)$/\1/p')
  sectors=$((logblocks * blocksize / 512))
  zero=$(dd if="${dev}" bs=512 skip="${start}" count="${sectors}" status=none |
    od -An -v -tx1 -w512 | grep -c -v '[1-9a-f]' || true)
  if ((sectors == 0 || zero != 0)); then
    echo "ERROR: ${name}'s log still has ${zero} of ${sectors} sectors unwritten" >&2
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
  umount "${tree}"
  fill_log "${name}" "${dev}"
  echo "Repacked ${name}"
}

repack boot "${loop}p2"
for lv in root opt var logs auditlogs home; do
  repack "${lv}" "/dev/vg0/${lv}"
done
