#!/bin/bash
# Rebuild every XFS filesystem of a normalized raw disk from its own files, so
# that where XFS puts them on the disk is the same on every build.
# Usage: sudo repack-xfs.sh <disk.raw> <epoch>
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
# owners, xattrs (SELinux labels), hard links and holes are kept.
#
# Last, it rewrites the LVM metadata area with fixed commit stamps
# (scripts/lvm-metadata.py <epoch>): the only other bytes that differ.
#
# finalize.sh checks that the content digest (scripts/image-digest.sh) is
# the same before and after, i.e. that this changed nothing a VM would see.

set -eux -o pipefail

if [[ $# -ne 2 || ! -f "$1" || ! "$2" =~ ^[1-9][0-9]+$ ]]; then
  echo "Usage: $0 <disk.raw> <epoch>" >&2
  exit 2
fi
raw=$1
epoch=$2
here=$(cd "$(dirname "$0")" && pwd)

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
loop=""
cleanup() {
  set +e
  mountpoint -q "${mnt}" && umount "${mnt}"
  mountpoint -q "${tree}" && umount "${tree}"
  if [[ -n "${loop}" ]]; then
    vgchange --devices "${loop}p3" -an vg0 >/dev/null 2>&1
    losetup -d "${loop}"
  fi
  rm -rf "${work}"
}
trap cleanup EXIT

# As in normalize.sh: one image at a time on this host.
exec 9>/run/lock/alma-x86v2-xcp-normalize.lock
flock 9
export LVM_SUPPRESS_FD_WARNINGS=1

loop=$(losetup --find --show --partscan "${raw}")
udevadm settle
vgchange --devices "${loop}p3" -ay vg0 >/dev/null
udevadm settle

# The value of key=<value> in xfs_info's output.
info_value() { # <xfs_info output> <key>
  grep -oE "(^|[[:space:],])$2=[^[:space:],]+" <<<"$1" | head -1 | sed -E 's/.*=//'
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
  # mkfs.xfs discards the whole device first, so the old blocks read as zeros.
  SOURCE_DATE_EPOCH=${sde} DETERMINISTIC_SEED=1 mkfs.xfs "${args[@]}" "${dev}"
  umount "${tree}"
  echo "Repacked ${name}"
}

repack boot "${loop}p2"
for lv in root opt var logs auditlogs home; do
  repack "${lv}" "/dev/vg0/${lv}"
done

vgchange --devices "${loop}p3" -an vg0 >/dev/null
udevadm settle
python3 "${here}/lvm-metadata.py" "${loop}p3" "${epoch}"
