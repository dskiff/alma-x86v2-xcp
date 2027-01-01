#!/bin/bash
# Print the directory that holds the UEFI firmware (EDK2's OVMF) that comes
# with the qemu-system-x86_64 on PATH, so that whatever boots in UEFI mode
# uses the firmware devbox.lock pins along with QEMU.
# Usage: uefi-firmware.sh
#
# The directory has edk2-x86_64-code.fd, the firmware, without Secure Boot,
# and edk2-i386-vars.fd, a blank variable store for it (the store is the same
# for 32-bit and 64-bit firmware, hence its name).

# No -x: callers read the output, and the trace only adds noise to theirs.
set -eu -o pipefail

while IFS= read -r dir; do
  if [[ -f "${dir}/edk2-x86_64-code.fd" && -f "${dir}/edk2-i386-vars.fd" ]]; then
    cd "${dir}"
    pwd -P
    exit 0
  fi
done < <(qemu-system-x86_64 -L help)
echo "ERROR: the qemu-system-x86_64 on PATH ($(command -v qemu-system-x86_64 || echo none)) comes without UEFI firmware (edk2-x86_64-code.fd); run this inside devbox shell" >&2
exit 1
