#!/bin/bash
# Normalize, repack and digest a finished build's raw disk, attached once.
# Usage: sudo finalize-disk.sh <disk.raw> <epoch> <out dir>     (<out dir> new)
#
# scripts/build/finalize.sh runs this between converting Packer's disk to raw and
# converting the raw disk to the VHD. With the disk attached (scripts/build/disk.sh)
# for the whole run, it:
# 1. removes what the VM wrote while it shut down and clamps timestamps to
#    <epoch> (scripts/build/normalize.sh)
# 2. computes the disk's content digest (scripts/build/image-digest.sh)
# 3. rebuilds each XFS filesystem so that its bytes are the same on every
#    build (scripts/build/repack-xfs.sh), and the EFI system partition
#    likewise (scripts/build/repack-esp.sh)
# 4. computes the content digest again, into <out dir>, and fails unless it
#    is step 2's: repacking must change nothing a VM sees
# 5. deactivates the volume group and fixes the LVM metadata's commit stamps
#    (scripts/build/lvm-metadata.py). The content digest doesn't cover those
#    stamps, so <out dir> holds the finished disk's digest too.

set -eux -o pipefail

if [[ $# -ne 3 || ! -f "$1" || ! "$2" =~ ^[1-9][0-9]+$ || -e "$3" ]]; then
  echo "Usage: $0 <disk.raw> <epoch> <out dir>     (<out dir> new)" >&2
  exit 2
fi
raw=$1
epoch=$2
out=$3
here=$(cd "$(dirname "$0")" && pwd)

# shellcheck source=scripts/build/disk.sh
source "${here}/disk.sh"

pre=$(mktemp -d)
rmdir "${pre}"
trap disk_detach EXIT

disk_attach "${raw}"
"${here}/normalize.sh" "${disk_loop}" "${epoch}"
"${here}/image-digest.sh" "${disk_loop}" "${pre}"
"${here}/repack-xfs.sh" "${disk_loop}"
"${here}/repack-esp.sh" "${disk_loop}" "${epoch}"
"${here}/image-digest.sh" "${disk_loop}" "${out}"

if ! diff -u "${pre}/SHA256SUMS" "${out}/SHA256SUMS"; then
  for part in layout/blkid.txt layout/lvm.txt layout/raw.sha256 "${pre}"/manifest/*; do
    part=${part#"${pre}/"}
    diff -u "${pre}/${part}" "${out}/${part}" | head -40 || true
  done
  echo "ERROR: repacking the filesystems changed the image's content; differing parts above, the digest from before in ${pre}" >&2
  exit 1
fi
rm -rf "${pre}"
echo "Repacked; the content digest is unchanged"

disk_deactivate
python3 "${here}/lvm-metadata.py" "${disk_loop}p3" "${epoch}"
disk_detach
