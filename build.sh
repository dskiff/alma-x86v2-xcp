#!/bin/bash
# Build one image, or every image (in parallel).
# Usage: ./build.sh [<image>]
#
# The images are the templates here: <image>.pkr.hcl, besides common.pkr.hcl.
# release/inputs.toml's images lists the same ones, which CI checks
# (scripts/release/inputs.py check).

set -eux -o pipefail

# Rerun this script under a private ssh-agent, which holds the throwaway build
# key below so that its private half never stays on disk. The agent exits
# within seconds of this script's process ending, even after a SIGKILL or crash
# that skips the EXIT trap, and takes the key with it.
if [[ -z "${BUILD_SH_AGENT:-}" ]]; then
  export BUILD_SH_AGENT=1
  exec ssh-agent "${BASH}" "$0" "$@"
fi
unset BUILD_SH_AGENT

cd "$(dirname "$0")"

all_images=()
for template in *.pkr.hcl; do
  if [[ "${template}" != common.pkr.hcl ]]; then
    all_images+=("${template%.pkr.hcl}")
  fi
done
if [[ $# -gt 1 || ($# -eq 1 && ("$1" == common || "$1" == */* || ! -f "$1.pkr.hcl")) ]]; then
  echo "Usage: $0 [${all_images[*]}]" >&2
  exit 2
fi

# Record exactly what the image is built from. Uncommitted changes in the
# repository are flagged, since the hash alone wouldn't describe them.
git_hash=$(git rev-parse HEAD)
changes=$(git status --porcelain -- .)
if [[ -n "${changes}" ]]; then
  echo "WARNING: the repository has uncommitted changes; labelling the build ${git_hash}-dirty" >&2
  git_hash="${git_hash}-dirty"
fi

# Throwaway SSH key for Packer's build session. Its public half goes into the
# kickstart, and scripts/guest/seal.sh removes it from the image again. Its private
# half is on disk only until the agent has loaded it; Packer signs with the
# agent (ssh_agent_auth).
key_dir=$(mktemp -d)
# Stopping the agent here clears the key at once instead of seconds later.
trap 'rm -rf "${key_dir}"; ssh-agent -k >/dev/null' EXIT
ssh-keygen -q -t ed25519 -N '' -C packer-build -f "${key_dir}/id_ed25519"
ssh-add -q "${key_dir}/id_ed25519"
build_ssh_public_key=$(<"${key_dir}/id_ed25519.pub")
rm -rf "${key_dir}"

# Keep the build directories private. Each holds the disk being installed and
# the VM's QMP socket (see vnc_use_password), and anyone who can open either can
# change the image before it's sealed. Locking the parent works whatever the
# umask, and leaves the modes of the files themselves (and so of the release
# assets) unchanged.
mkdir -p output
chmod 700 output

vars=(
  -var "git_hash=${git_hash}"
  -var "build_ssh_public_key=${build_ssh_public_key}"
)

# The build VM boots in UEFI mode, with the firmware that comes with QEMU.
firmware=$(scripts/build/uefi-firmware.sh)
vars+=(
  -var "efi_firmware_code=${firmware}/edk2-x86_64-code.fd"
  -var "efi_firmware_vars=${firmware}/edk2-i386-vars.fd"
)

# Packages. A locked build (the default) installs exactly the packages
# rpms/<image>.lock lists, from a repository of only those that this script
# serves to the installer on the host's loopback. RPM_LOCK=0 installs from the
# floating repositories in rpms/<image>.repos instead: that is how the
# lockfile is made (scripts/build/rpm-lock.py lock), and the image isn't
# reproducible.
if [[ $# -eq 1 ]]; then images=("$1"); else images=("${all_images[@]}"); fi
server=""
port_file=""
trap 'if [[ -n "${server}" ]]; then kill "${server}" 2>/dev/null; fi; rm -f "${port_file}"; ssh-agent -k >/dev/null' EXIT
case "${RPM_LOCK:-1}" in
  1)
    rm -rf output/rpms
    for image in "${images[@]}"; do
      python3 scripts/build/rpm-lock.py fetch "${image}" "output/rpms/${image}"
    done
    port_file=$(mktemp)
    rm -f "${port_file}"
    python3 scripts/build/serve-rpms.py output/rpms "${port_file}" &
    server=$!
    until [[ -s "${port_file}" ]]; do
      kill -0 "${server}" 2>/dev/null || { echo "ERROR: the package server didn't start" >&2; exit 1; }
      sleep 0.2
    done
    vars+=(-var "rpm_repo_url=http://10.0.2.2:$(<"${port_file}")")
    ;;
  0)
    echo "WARNING: RPM_LOCK=0: installing from the floating repositories in rpms/, not the lockfiles" >&2
    ;;
  *)
    echo "ERROR: RPM_LOCK must be 1 (the default) or 0" >&2
    exit 2
    ;;
esac

set -x

packer init .

# Validate templates before building
packer validate "${vars[@]}" .

if [[ $# -eq 1 ]]; then
  packer build "${vars[@]}" -only="qemu.$1" .
else
  packer build "${vars[@]}" .
fi
