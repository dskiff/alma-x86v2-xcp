#!/bin/bash
# Build one image on a CI runner, as every workflow that builds one does:
# Reproducibility, Release check, Rebuild, RPM lock and Release.
# Usage: ci-build.sh <image> [--src DIR]
#
# KVM instead of the templates' default TCG, which dev machines need. The
# guest still sees an Ivy Bridge CPU. The VM gets every vCPU the runner has,
# but only 4 GiB: that is enough for the text-mode install and leaves the
# host room for QEMU.
#
# A failed build deletes its directory, serial.log included, so
# watch-install.sh copies the guest's console into the job log as it's
# written, and stops the build at once if the install fails.
#
# --src builds the checkout in DIR rather than the current directory: Rebuild
# builds the release's tree with this commit's scripts.
#
# The caller's environment passes the rest to ./build.sh: PKR_VAR_release,
# RPM_LOCK=0 (an unlocked build, for RPM lock) and FINALIZE_REQUIRE_NORMALIZE=1
# (scripts/build/finalize.sh fails rather than leave a VHD it couldn't normalize).
#
# The build directory's absolute path, without a trailing slash, goes to the
# step's output as dir=..., so that later steps don't look for it.

set -eux -o pipefail

usage() {
  echo "Usage: $0 <image> [--src DIR]" >&2
  exit 2
}

[[ $# -ge 1 ]] || usage
image=$1
shift
src=.
while [[ $# -gt 0 ]]; do
  case "$1" in
    --src)
      [[ $# -ge 2 ]] || usage
      src=$2
      shift 2
      ;;
    *) usage ;;
  esac
done
# Any image the tree being built has: alma<major>, with its template.
[[ "${image}" =~ ^alma[0-9]+$ && -f "${src}/${image}.pkr.hcl" ]] || usage

here=$(cd "$(dirname "$0")" && pwd)
cd "${src}"

shopt -s nullglob
# The build's own directory is the only one: a fresh checkout has none.
old=(output/"alma_${image#alma}"_*/)
if [[ ${#old[@]} -ne 0 ]]; then
  echo "::error::$(pwd)/output already holds a ${image} build directory: ${old[*]}"
  exit 1
fi

export PKR_VAR_accelerator=kvm
export PKR_VAR_memory=4096
PKR_VAR_cpus=$(nproc)
export PKR_VAR_cpus

"${here}/watch-install.sh" "${image}" &
watcher=$!
trap 'pkill -P "${watcher}" || true; kill "${watcher}" 2>/dev/null || true' EXIT

./build.sh "${image}"

dirs=(output/"alma_${image#alma}"_*/)
if [[ ${#dirs[@]} -ne 1 ]]; then
  echo "::error::Expected one ${image} build directory in $(pwd)/output, found ${#dirs[@]}"
  exit 1
fi
dir=$(cd "${dirs[0]}" && pwd)
echo "Build directory: ${dir}"
if [[ -n "${GITHUB_OUTPUT:-}" ]]; then
  echo "dir=${dir}" >>"${GITHUB_OUTPUT}"
fi
