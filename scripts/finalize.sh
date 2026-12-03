#!/bin/bash
# Turn a finished build's qcow2 disk into the release VHD.
# Usage: finalize.sh <build dir> <image>     (Packer's post-processor runs it)
#
# 0. In a locked build, checks that the image's packages are exactly the
#    lockfile's.
# 1. Converts the disk to a raw file.
# 2. Runs scripts/normalize.sh on it, which removes what the VM wrote after
#    seal.sh, while it shut down, and clamps timestamps; then
#    scripts/repack-xfs.sh, which rebuilds each XFS filesystem from its own
#    files so the VHD's bytes are the same on every build too. Both need
#    Linux, root (or passwordless sudo), LVM and mkfs.xfs 6.18 or later. On
#    other hosts they are skipped with a warning; such a VHD works the same
#    but isn't reproducible. CI and release builds set
#    FINALIZE_REQUIRE_NORMALIZE=1, which makes skipping an error.
# 3. Converts the raw file to <build dir>/<build dir name>.vhd, with a fixed
#    VHD footer (scripts/vhd-footer.py), and writes SHA256SUMS.
# 4. When it normalized, writes the VHD's content digest to
#    <build dir>/content-digest/ (scripts/image-digest.sh), and checks it is
#    what it was before repacking: repacking must change nothing a VM sees.
#
# The timestamp everything is clamped to is the newest package's build time,
# from the build evidence (scripts/collect-evidence.sh).

set -eux -o pipefail

if [[ $# -ne 2 || ! -d "$1" ]]; then
  echo "Usage: $0 <build dir> <image>" >&2
  exit 2
fi
here=$(cd "$(dirname "$0")" && pwd)
dir=$(cd "$1" && pwd)
image=$2
name=${dir##*/}
disk="${dir}/packer-${image}"
vhd="${dir}/${name}.vhd"
epoch_file="${dir}/build-evidence/source_date_epoch"

[[ -f "${disk}" ]] || {
  echo "ERROR: ${disk} not found" >&2
  exit 1
}
epoch=$(<"${epoch_file}")
[[ "${epoch}" =~ ^[1-9][0-9]+$ ]] || {
  echo "ERROR: ${epoch_file} doesn't hold a Unix time" >&2
  exit 1
}

# A locked build must have installed exactly its lockfile's packages, whatever
# installed them (scripts/rpm-lock.py check).
if grep -qx 'rpms: "locked"' "${dir}/build-evidence/build_info.yaml"; then
  python3 "${here}/rpm-lock.py" check "${image}" "${dir}/build-evidence/packages.txt"
fi

raw="${dir}/disk.raw"
trap 'rm -f "${raw}"' EXIT
qemu-img convert -O raw "${disk}" "${raw}"

# As root, directly or through sudo.
as_root() {
  if [[ ${EUID} -eq 0 ]]; then "$@"; else sudo -n "$@"; fi
}
# Why this host can't normalize, or nothing if it can.
cant_normalize=""
if [[ "$(uname -s)" != Linux ]]; then
  cant_normalize="needs Linux"
elif ! as_root true 2>/dev/null; then
  cant_normalize="needs root or passwordless sudo"
else
  # mkfs.xfs -p file=<dir>, for scripts/repack-xfs.sh.
  xfs_version=$(as_root mkfs.xfs -V 2>/dev/null | sed -nE 's/^mkfs\.xfs version ([0-9]+)\.([0-9]+).*/\1 \2/p' || true)
  read -r xfs_major xfs_minor <<<"${xfs_version:-0 0}"
  if ((xfs_major < 6 || (xfs_major == 6 && xfs_minor < 18))); then
    cant_normalize="needs mkfs.xfs 6.18 or later"
  fi
fi

pre_digest=""
if [[ -z "${cant_normalize}" ]]; then
  as_root "${here}/normalize.sh" "${raw}" "${epoch}"
  # Rebuild each XFS filesystem so the VHD's bytes are reproducible too, and
  # check below that nothing a VM sees changed.
  pre_digest=$(mktemp -d)
  rmdir "${pre_digest}"
  as_root "${here}/image-digest.sh" "${raw}" "${pre_digest}"
  as_root "${here}/repack-xfs.sh" "${raw}" "${epoch}"
elif [[ "${FINALIZE_REQUIRE_NORMALIZE:-0}" == 1 ]]; then
  echo "ERROR: normalizing ${cant_normalize}" >&2
  exit 1
else
  echo "WARNING: not normalizing ${name} (it ${cant_normalize}); the VHD won't be reproducible" >&2
fi

# vpc => vhd; see https://docs.openstack.org/image-guide/convert-images.html
qemu-img convert -O vpc "${raw}" "${vhd}"
python3 "${here}/vhd-footer.py" "${vhd}" "${epoch}" "${image}"

rm -f "${raw}"

if [[ -n "${pre_digest}" ]]; then
  rm -rf "${dir}/content-digest"
  as_root "${here}/image-digest.sh" "${vhd}" "${dir}/content-digest"
  as_root chown -R "$(id -u):$(id -g)" "${dir}/content-digest"
  if ! diff -u "${pre_digest}/SHA256SUMS" "${dir}/content-digest/SHA256SUMS"; then
    for part in layout/blkid.txt layout/lvm.txt layout/raw.sha256 "${pre_digest}"/manifest/*; do
      part=${part#"${pre_digest}/"}
      diff -u "${pre_digest}/${part}" "${dir}/content-digest/${part}" | head -40 || true
    done
    echo "ERROR: repacking the filesystems changed the image's content; differing parts above, manifests in ${pre_digest}" >&2
    exit 1
  fi
  as_root rm -rf "${pre_digest}"
  echo "Repacked; the content digest is unchanged"
fi

cd "${dir}"
{ sha256sum "${name}.vhd" 2>/dev/null || shasum -a 256 "${name}.vhd"; } >SHA256SUMS
cat SHA256SUMS
