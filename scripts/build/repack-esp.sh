#!/bin/bash
# Rebuild a normalized disk's EFI system partition from its own files, so that
# its bytes are the same on every build.
# Usage: sudo repack-esp.sh <loop device> <epoch>
#
# <loop device> is the disk attached (scripts/build/disk.sh), as
# scripts/build/finalize-disk.sh does, after scripts/build/normalize.sh, which
# sets every directory's time to <epoch>.
#
# The installer's FAT records when each file was created and last read, to
# the day or better, which a mounted filesystem can't set, and keeps deleted
# files' data and names. This copies the files out, makes a new filesystem
# with the same volume ID in a blank file, adds the directories and files in
# sorted order with mtools, and writes the result over the whole partition.
# SOURCE_DATE_EPOCH gives mtools the time for everything but the files' own
# modification times, which mcopy -m keeps.
#
# The filesystem's own tables are mostly zeros, which a VHD stores only in a
# 2 MiB block that also holds something else. XCP-ng can fill what the VHD
# leaves out with stale data, and a FAT full of that has no free space or
# worse. So the boot sector and both FATs must share one block: the partition
# starts on a block boundary, and 2 KiB clusters (-s 4) keep the FATs small
# enough. This fails if they don't fit.

set -eux -o pipefail

if [[ $# -ne 2 || ! -b "$1" || ! "$2" =~ ^[1-9][0-9]+$ ]]; then
  echo "Usage: $0 <loop device> <epoch>" >&2
  exit 2
fi
dev="${1}p4"
# mtools converts times to the local time zone, and reads names in its locale.
export TZ=UTC LC_ALL=C.UTF-8 SOURCE_DATE_EPOCH=$2
export MTOOLSRC=/dev/null
vhd_block=$((2 * 1024 * 1024))

work=$(mktemp -d)
mnt="${work}/mnt"
img="${work}/esp.img"
mkdir "${mnt}"
cleanup() {
  set +e
  mountpoint -q "${mnt}" && umount "${mnt}"
  rm -rf "${work}"
}
trap cleanup EXIT

start=$(<"/sys/class/block/${dev##*/}/start")
if ((start * 512 % vhd_block != 0)); then
  echo "ERROR: the EFI system partition doesn't start on a VHD block boundary (sector ${start})" >&2
  exit 1
fi

uuid=$(blkid -p -s UUID -o value "${dev}")
[[ "${uuid}" =~ ^[0-9A-F]{4}-[0-9A-F]{4}$ ]] || {
  echo "ERROR: the EFI system partition's volume ID is '${uuid}'" >&2
  exit 1
}

# The same options as http/storage.ks.pkrtpl's mkfs.vfat.
truncate -s "$(blockdev --getsize64 "${dev}")" "${img}"
mkfs.vfat --invariant -F 32 -s 4 -h "${start}" -i "${uuid/-/}" "${img}"

# Reserved sectors, FAT count and sectors per FAT, from the boot sector.
field() { od -An -j "$1" -N "$2" -t "u$2" --endian=little "${img}" | tr -d ' '; }
tables=$((($(field 14 2) + $(od -An -j 16 -N 1 -t u1 "${img}") * $(field 36 4)) * 512))
if ((tables > vhd_block)); then
  echo "ERROR: the EFI system partition's tables take ${tables} bytes, more than one VHD block" >&2
  exit 1
fi

mount -t vfat -o ro,tz=UTC "${dev}" "${mnt}"
while IFS= read -r -d '' path; do
  if [[ -d "${mnt}/${path}" ]]; then
    mmd -i "${img}" "::${path}"
  else
    mcopy -m -i "${img}" "${mnt}/${path}" "::${path}"
  fi
done < <(cd "${mnt}" && find . -mindepth 1 -printf '%P\0' | LC_ALL=C sort -z)
umount "${mnt}"

fsck.vfat -n "${img}"
dd if="${img}" of="${dev}" bs=1M conv=fsync status=none
echo "Repacked the EFI system partition"
