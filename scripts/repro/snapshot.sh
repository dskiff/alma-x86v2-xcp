#!/bin/bash
# Record everything about one finished build that a second build could differ
# in, so scripts/repro/compare.py can diff two of them.
# Usage: [sudo] snapshot.sh [--content-only] <build dir> <out dir>
#
# <build dir> is a Packer output directory (output/alma_<N>_<id>/), with the
# .vhd, SHA256SUMS, the build evidence and the content digest
# (content-digest/, written by scripts/finalize.sh). The snapshot is of the
# .vhd: the release asset, after scripts/finalize.sh. <out dir> gets:
#   files.sha256    digests of the build directory's files (vhd, evidence)
#   evidence/       a copy of the build evidence, without the CIS scan's
#                   full reports (tens of MB; oscap_results.txt has each
#                   rule's result)
#   digest/         the content digest: its layout files and a manifest of
#                   every filesystem (see scripts/image-digest.sh)
# and, unless --content-only:
#   blocks/<dev>    a digest of every 4 KiB block of each partition and LV
#   tree/<fs>/      a copy of each filesystem, for diffing file contents
#
# --content-only needs no root, and its snapshot is a few tens of MB: CI
# uploads it from each build's runner. The full snapshot is for chasing the
# bytes that still differ between two VHDs, on one machine.
#
# The disk is converted to a raw sparse file and attached with losetup, which
# every runner kernel has (nbd may not be). The copy is throwaway, so nothing
# here can change the build's own disk.

set -euo pipefail

full=true
if [[ "${1:-}" == --content-only ]]; then
  full=false
  shift
fi
if [[ $# -ne 2 || ! -d "$1" ]]; then
  echo "Usage: $0 [--content-only] <build dir> <out dir>" >&2
  exit 2
fi
build_dir=$(cd "$1" && pwd)
out=$2
here=$(cd "$(dirname "$0")" && pwd)

shopt -s nullglob
disks=("${build_dir}"/*.vhd)
if [[ ${#disks[@]} -ne 1 ]]; then
  echo "ERROR: expected one .vhd in ${build_dir}, found ${#disks[@]}" >&2
  exit 1
fi
disk=${disks[0]}

mkdir -p "${out}"
out=$(cd "${out}" && pwd)

(cd "${build_dir}" && find . -type f \( -name '*.vhd' -o -name SHA256SUMS -o -path './build-evidence/*' \) -print0 \
  | LC_ALL=C sort -z | xargs -0 sha256sum) >"${out}/files.sha256"
if [[ -d "${build_dir}/build-evidence" ]]; then
  rm -rf "${out}/evidence"
  cp -a "${build_dir}/build-evidence" "${out}/evidence"
  rm -f "${out}/evidence/oscap_arf.xml" "${out}/evidence/oscap_report.html"
fi
if [[ -f "${build_dir}/content-digest/DIGEST" ]]; then
  rm -rf "${out}/digest"
  cp -a "${build_dir}/content-digest" "${out}/digest"
else
  rm -rf "${out}/digest"
  "${here}/../image-digest.sh" "${disk}" "${out}/digest"
fi

if [[ "${full}" == false ]]; then
  echo "Snapshot of ${build_dir} written to ${out}"
  exit 0
fi

mkdir -p "${out}"/{blocks,tree}
work=$(mktemp -d)
loop=""
mnt="${work}/mnt"
mkdir -p "${mnt}"
cleanup() {
  set +e
  mountpoint -q "${mnt}" && umount "${mnt}"
  if [[ -n "${loop}" ]]; then
    vgchange --devices "${loop}p3" -an vg0 >/dev/null 2>&1
    losetup -d "${loop}"
  fi
  rm -rf "${work}"
}
trap cleanup EXIT

qemu-img convert -O raw "${disk}" "${work}/disk.raw"
exec 9>/run/lock/alma-x86v2-xcp-normalize.lock
flock 9
export LVM_SUPPRESS_FD_WARNINGS=1
loop=$(losetup --find --show --partscan "${work}/disk.raw")
udevadm settle
# The PV is the third partition (biosboot, /boot, pv.01 in the kickstarts).
# --devices: Ubuntu's LVM only scans devices in its devices file otherwise.
vgchange --devices "${loop}p3" -ay vg0 >/dev/null
udevadm settle

# name:device for every partition and LV, in a fixed order.
devices=(
  "p1-biosboot:${loop}p1"
  "p2-boot:${loop}p2"
  "p3-pv:${loop}p3"
  "lv-root:/dev/vg0/root"
  "lv-opt:/dev/vg0/opt"
  "lv-var:/dev/vg0/var"
  "lv-logs:/dev/vg0/logs"
  "lv-auditlogs:/dev/vg0/auditlogs"
  "lv-home:/dev/vg0/home"
  "lv-swap:/dev/vg0/swap"
)

for entry in "${devices[@]}"; do
  name=${entry%%:*}
  dev=${entry#*:}
  # The whole disk's blocks, too, are in p3-pv; the LVs are listed separately
  # so a difference can be put down to a filesystem.
  python3 "${here}/blocks.py" "${dev}" >"${out}/blocks/${name}"
done
python3 "${here}/blocks.py" "${loop}" >"${out}/blocks/disk"

# tree/<fs> is named as digest/manifest/<fs> is.
for entry in "${devices[@]}"; do
  name=${entry%%:*}
  dev=${entry#*:}
  case "${name}" in
    p2-boot) fs=boot ;;
    lv-swap) continue ;;
    lv-*) fs=${name#lv-} ;;
    *) continue ;;
  esac
  # norecovery: never replay the log, which would write. nouuid: don't care
  # whether another filesystem with this UUID was mounted before.
  mount -o ro,norecovery,nouuid "${dev}" "${mnt}"
  mkdir -p "${out}/tree/${fs}"
  rsync -aH --numeric-ids "${mnt}/" "${out}/tree/${fs}/"
  umount "${mnt}"
done

echo "Snapshot of ${build_dir} written to ${out}"
