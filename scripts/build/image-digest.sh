#!/bin/bash
# Compute an image's content digest: one SHA-256 over what a VM booted from
# the image would see, and over nothing that only reflects how the install
# happened to lay it out on the disk.
# Usage: sudo image-digest.sh <disk image> <out dir>     (<out dir> new or empty)
#
# <disk image> is anything qemu-img reads: the build's .vhd, or a release's
# .vhd once decompressed. It is read through a throwaway raw copy. It may
# instead be a loop device that already holds the disk with vg0 active
# (scripts/build/disk.sh), as scripts/build/finalize-disk.sh passes; the caller then
# holds disk.sh's lock. Two images have the same digest when they have:
#   - the same partition table, the same bytes before the first partition
#     (the protective MBR, GRUB's boot sector and the GPT), the same backup
#     GPT, the same BIOS boot partition (GRUB's core image) and the same swap
#     volume
#   - the same filesystem and LVM IDs, labels and LVM layout
#   - in every filesystem, the same paths, with the same type, mode, owner,
#     link count, size, content, link target, device number, extended
#     attributes (SELinux labels among them) and mtime (scripts/build/manifest.py)
# Where each filesystem put its files on the disk isn't part of it, so the
# digest says what differs where two VHDs' bytes do. (Builds rebuild each
# filesystem deterministically, scripts/build/repack-xfs.sh, so two builds of the
# same commit have the same bytes too.)
#
# <out dir> gets:
#   layout/partitions.txt  the partition table
#   layout/blkid.txt       each partition's and volume's IDs and labels
#   layout/lvm.txt         the PV, VG and LV metadata
#   layout/raw.sha256      digests of the disk areas that hold no filesystem
#   manifest/<fs>          one JSON line per path in each filesystem
#   SHA256SUMS             the digest of each file above
#   DIGEST                 the digest of SHA256SUMS: the image's content digest
# Comparing two SHA256SUMS shows which part differs; scripts/repro/compare.py
# shows which paths.
#
# Every filesystem is mounted read-only, and never replays its log, so
# nothing here changes the disk.

set -eux -o pipefail

if [[ $# -ne 2 || ! (-f "$1" || -b "$1") ]]; then
  echo "Usage: $0 <disk image> <out dir>" >&2
  exit 2
fi
image=$1
out=$2
here=$(cd "$(dirname "$0")" && pwd)
# lvs prints lv_time in the host's time zone and locale.
export TZ=UTC LC_ALL=C

if [[ -e "${out}" && -n "$(ls -A "${out}")" ]]; then
  echo "ERROR: ${out} isn't empty" >&2
  exit 1
fi
mkdir -p "${out}/layout" "${out}/manifest"
out=$(cd "${out}" && pwd)

# shellcheck source=scripts/build/disk.sh
source "${here}/disk.sh"

work=$(mktemp -d)
mnt="${work}/mnt"
mkdir -p "${mnt}"
cleanup() {
  set +e
  mountpoint -q "${mnt}" && umount "${mnt}"
  disk_detach
  rm -rf "${work}"
}
trap cleanup EXIT

if [[ -b "${image}" ]]; then
  loop=${image}
else
  qemu-img convert -O raw "${image}" "${work}/disk.raw"
  disk_attach "${work}/disk.raw"
  loop=${disk_loop}
fi

sfdisk -d "${loop}" | sed "s|${loop}|DISK|g" >"${out}/layout/partitions.txt"

# Partitions and volumes, in a fixed order: the kickstarts' layout
# (http/storage.ks.pkrtpl).
devices=(
  "p1:${loop}p1"
  "boot:${loop}p2"
  "esp:${loop}p4"
  "pv:${loop}p3"
  "root:/dev/vg0/root"
  "opt:/dev/vg0/opt"
  "var:/dev/vg0/var"
  "logs:/dev/vg0/logs"
  "auditlogs:/dev/vg0/auditlogs"
  "home:/dev/vg0/home"
  "swap:/dev/vg0/swap"
)
for entry in "${devices[@]}"; do
  name=${entry%%:*}
  dev=${entry#*:}
  # -p: probe the device itself rather than read blkid's cache.
  # DEVNAME and PART_ENTRY_DISK name the host's loop device, not the image.
  printf '%s: %s\n' "${name}" "$(blkid -p -o export "${dev}" 2>/dev/null | grep -Ev '^(DEVNAME|PART_ENTRY_DISK)=' | sort | tr '\n' ' ')"
done >"${out}/layout/blkid.txt"

{
  pvs --devices "${loop}p3" -o pv_uuid,pv_size,pe_start --noheadings
  vgs --devices "${loop}p3" -o vg_name,vg_uuid,vg_extent_size,vg_seqno --noheadings
  lvs --devices "${loop}p3" -o lv_name,lv_uuid,lv_attr,seg_start_pe,seg_size_pe,devices,lv_time --noheadings
} | sed "s|${loop}|DISK|g" >"${out}/layout/lvm.txt"

# The areas no filesystem covers, byte for byte: from the start of the disk to
# the first partition (the MBR and the GPT), the backup GPT, the BIOS boot
# partition (GRUB's core image), and swap.
first_sector=$(sfdisk -d "${loop}" | sed -nE 's/^[^:]+ : start= *([0-9]+),.*/\1/p' | sort -n | head -1)
[[ "${first_sector}" =~ ^[1-9][0-9]*$ ]] || {
  echo "ERROR: couldn't read the first partition's start from the partition table" >&2
  exit 1
}
# The backup GPT is the 33 sectors that end with its header, which the primary
# header (sector 1) locates. That isn't always the end of the disk: the VHD
# is a little larger than the disk it's made from.
backup=$(od -An -j $((512 + 32)) -N 8 -t u8 --endian=little "${loop}" | tr -d ' ')
[[ "$(dd if="${loop}" bs=512 skip="${backup}" count=1 status=none | head -c 8)" == "EFI PART" ]] || {
  echo "ERROR: no backup GPT header at sector ${backup}" >&2
  exit 1
}
{
  printf '%s  boot-sectors\n' "$(head -c "$((first_sector * 512))" "${loop}" | sha256sum | cut -d' ' -f1)"
  printf '%s  p1\n' "$(sha256sum <"${loop}p1" | cut -d' ' -f1)"
  printf '%s  gpt-backup\n' "$(dd if="${loop}" bs=512 skip=$((backup - 32)) count=33 status=none | sha256sum | cut -d' ' -f1)"
  printf '%s  swap\n' "$(sha256sum </dev/vg0/swap | cut -d' ' -f1)"
} >"${out}/layout/raw.sha256"

for entry in "${devices[@]}"; do
  name=${entry%%:*}
  dev=${entry#*:}
  case "${name}" in
    p1 | pv | swap) continue ;;
  esac
  # norecovery: never replay the log, which would write. nouuid: don't care
  # whether another filesystem with this UUID was mounted before.
  # tz=UTC: FAT stores local times.
  options=ro,norecovery,nouuid
  if [[ "${name}" == esp ]]; then options=ro,tz=UTC; fi
  mount -o "${options}" "${dev}" "${mnt}"
  python3 "${here}/manifest.py" "${mnt}" >"${out}/manifest/${name}"
  umount "${mnt}"
done

cd "${out}"
find layout manifest -type f -print0 | LC_ALL=C sort -z | xargs -0 sha256sum >SHA256SUMS
sha256sum <SHA256SUMS | cut -d' ' -f1 >DIGEST
echo "Content digest of ${image}: $(<DIGEST)"
