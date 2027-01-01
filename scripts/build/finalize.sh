#!/bin/bash
# Turn a finished build's qcow2 disk into the release VHD.
# Usage: finalize.sh <build dir> <image>     (Packer's post-processor runs it)
#
# 0. In a locked build, checks that the packages the build installed are
#    exactly the lockfile's.
# 1. Converts the disk to a raw file.
# 2. Runs scripts/build/finalize-disk.sh on it, which removes what the VM wrote
#    while it shut down, clamps timestamps, rebuilds each filesystem so
#    that the VHD's bytes are the same on every build, and writes the content
#    digest to <build dir>/content-digest/ (scripts/build/image-digest.sh). That
#    needs Linux, root (or passwordless sudo), LVM, mtools, dosfstools and
#    mkfs.xfs 6.18 or later. On other hosts it is skipped with a warning; such a VHD works the
#    same but isn't reproducible. CI and release builds set
#    FINALIZE_REQUIRE_NORMALIZE=1, which makes skipping an error.
# 3. Converts the raw file to <build dir>/<build dir name>.vhd, with a fixed
#    VHD footer (scripts/build/vhd-footer.py), checks the VHD holds the same disk
#    (so the content digest is the VHD's), and writes SHA256SUMS.
#
# The timestamp everything is clamped to is the newest package's build time,
# from the build evidence (scripts/guest/collect-evidence.sh).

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
# installed them (scripts/build/rpm-lock.py check): the image's, and those the build
# removed again (scripts/guest/remove-scan-tools.sh).
if grep -qx 'rpms: "locked"' "${dir}/build-evidence/build_info.yaml"; then
  python3 "${here}/rpm-lock.py" check "${image}" \
    "${dir}/build-evidence/packages.txt" "${dir}/build-evidence/build-only-packages.txt"
fi

# The build VM's UEFI variables: they belong to the VM, not to its disk.
rm -f "${dir}/efivars.fd"

raw="${dir}/disk.raw"
trap 'rm -f "${raw}"' EXIT
qemu-img convert -O raw "${disk}" "${raw}"

# As root, directly or through sudo, with this PATH: sudo's own would find the
# host's mkfs.xfs and LVM rather than the ones devbox pins (devbox shell, CI).
as_root() {
  if [[ ${EUID} -eq 0 ]]; then "$@"; else sudo -n env "PATH=${PATH}" "$@"; fi
}
# Why this host can't normalize, or nothing if it can.
cant_normalize=""
if [[ "$(uname -s)" != Linux ]]; then
  cant_normalize="needs Linux"
elif ! as_root true 2>/dev/null; then
  cant_normalize="needs root or passwordless sudo"
else
  # mtools and dosfstools, for scripts/build/repack-esp.sh.
  for tool in mcopy mkfs.vfat; do
    # shellcheck disable=SC2016 # $1 is the inner shell's.
    as_root sh -c 'command -v "$1"' sh "${tool}" >/dev/null || cant_normalize="needs ${tool}"
  done
  # mkfs.xfs -p file=<dir>, for scripts/build/repack-xfs.sh.
  xfs_version=$(as_root mkfs.xfs -V 2>/dev/null | sed -nE 's/^mkfs\.xfs version ([0-9]+)\.([0-9]+).*/\1 \2/p' || true)
  read -r xfs_major xfs_minor <<<"${xfs_version:-0 0}"
  if ((xfs_major < 6 || (xfs_major == 6 && xfs_minor < 18))); then
    cant_normalize="needs mkfs.xfs 6.18 or later"
  fi
fi

normalized=0
if [[ -z "${cant_normalize}" ]]; then
  rm -rf "${dir}/content-digest"
  as_root "${here}/finalize-disk.sh" "${raw}" "${epoch}" "${dir}/content-digest"
  as_root chown -R "$(id -u):$(id -g)" "${dir}/content-digest"
  normalized=1
elif [[ "${FINALIZE_REQUIRE_NORMALIZE:-0}" == 1 ]]; then
  echo "ERROR: normalizing ${cant_normalize}" >&2
  exit 1
else
  echo "WARNING: not normalizing ${name} (it ${cant_normalize}); the VHD won't be reproducible" >&2
fi

# vpc => vhd; see https://docs.openstack.org/image-guide/convert-images.html
qemu-img convert -O vpc "${raw}" "${vhd}"
python3 "${here}/vhd-footer.py" "${vhd}" "${epoch}" "${image}"
if ((normalized)); then
  # The content digest is the raw disk's; the VHD must hold the same disk.
  qemu-img compare -f raw -F vpc "${raw}" "${vhd}"
fi
rm -f "${raw}"

cd "${dir}"
{ sha256sum "${name}.vhd" 2>/dev/null || shasum -a 256 "${name}.vhd"; } >SHA256SUMS
cat SHA256SUMS
