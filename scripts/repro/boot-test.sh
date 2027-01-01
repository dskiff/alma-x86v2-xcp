#!/bin/bash
# Boot a finished image in QEMU, as a clone would first boot, in BIOS or UEFI
# mode, and check it
# comes up: cloud-init runs from a NoCloud seed, every filesystem mounts, and
# SSH lets the default user in with the seed's key. The blocks the VHD leaves
# out read as junk, not zeros, as they can in XCP-ng (scripts/repro/stale-fill.py).
# Usage: boot-test.sh <bios|uefi> <image.vhd>
#                                      (needs qemu-system-x86_64, mtools,
#                                       dosfstools, ssh; KVM if available)
#
# The image itself is never written: the VM runs on a throwaway overlay.

set -eux -o pipefail

if [[ $# -ne 2 || ! "$1" =~ ^(bios|uefi)$ || ! -f "$2" ]]; then
  echo "Usage: $0 <bios|uefi> <image.vhd>" >&2
  exit 2
fi
mode=$1
vhd=$(cd "$(dirname "$2")" && pwd)/$(basename "$2")

work=$(mktemp -d)
qemu=""
cleanup() {
  if [[ -n "${qemu}" ]]; then kill "${qemu}" 2>/dev/null || true; fi
  rm -rf "${work}"
}
trap cleanup EXIT

ssh-keygen -q -t ed25519 -N '' -C boot-test -f "${work}/key"
cat >"${work}/user-data" <<YAML
#cloud-config
ssh_authorized_keys:
  - $(<"${work}/key.pub")
YAML
printf 'instance-id: boot-test\nlocal-hostname: boot-test\n' >"${work}/meta-data"
mkfs.vfat -n CIDATA -C "${work}/seed.img" 2048 >/dev/null
mcopy -i "${work}/seed.img" "${work}/user-data" "${work}/meta-data" ::

# zstd rather than qcow2's default zlib for the compressed clusters
# stale-fill.py writes: the junk covers most of the 20 GiB disk, and zlib
# took about two minutes to compress it on a runner; zstd, about a quarter
# of that.
qemu-img create -q -f qcow2 -o compression_type=zstd -b "${vhd}" -F vpc "${work}/overlay.qcow2"
# Boot as XCP-ng would after importing the VHD onto storage it doesn't zero:
# every block the VHD leaves out reads as junk rather than zeros.
python3 "$(dirname "$0")/stale-fill.py" "${vhd}" "${work}/overlay.qcow2"

accel=tcg cpu=max
if [[ -w /dev/kvm ]]; then accel=kvm cpu=host; fi
port=$(python3 -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1",0)); print(s.getsockname()[1])')

# QEMU's default firmware is a BIOS. In UEFI mode the variable store starts
# blank, as a new VM's does: the firmware finds the image by the fallback path
# on its EFI system partition (EFI/BOOT/BOOTX64.EFI).
firmware=()
if [[ "${mode}" == uefi ]]; then
  ovmf=$("$(dirname "$0")/../build/uefi-firmware.sh")
  install -m 0600 "${ovmf}/edk2-i386-vars.fd" "${work}/efivars.fd"
  firmware=(
    -drive "if=pflash,unit=0,format=raw,readonly=on,file=${ovmf}/edk2-x86_64-code.fd"
    -drive "if=pflash,unit=1,format=raw,file=${work}/efivars.fd"
  )
fi

qemu-system-x86_64 \
  -machine "q35,accel=${accel}" -cpu "${cpu}" \
  -smp 2 -m 2048 \
  "${firmware[@]}" \
  -device virtio-scsi-pci,id=scsi0 \
  -drive "file=${work}/overlay.qcow2,if=none,id=d0,format=qcow2" -device scsi-hd,drive=d0,bus=scsi0.0 \
  -drive "file=${work}/seed.img,if=virtio,format=raw,readonly=on" \
  -netdev "user,id=n0,hostfwd=tcp:127.0.0.1:${port}-:22" -device virtio-net-pci,netdev=n0 \
  -serial "file:${work}/serial.log" -display none &
qemu=$!

ssh_vm() {
  ssh -i "${work}/key" -p "${port}" -o BatchMode=yes -o ConnectTimeout=5 \
    -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR \
    ansible@127.0.0.1 "$@"
}

deadline=$((SECONDS + 600))
until ssh_vm true 2>/dev/null; do
  if ! kill -0 "${qemu}" 2>/dev/null || ((SECONDS > deadline)); then
    # The image has no serial console (see below), so there's no log of
    # this boot to show: the build's serial.log has the same image's boot.
    echo "ERROR: no SSH login within 10 minutes" >&2
    exit 1
  fi
  sleep 5
done
echo "SSH up after ${SECONDS}s"

status=0
ssh_vm 'sudo cloud-init status --wait --long' || status=1
state=$(ssh_vm 'systemctl is-system-running --wait' || true)
echo "system state: ${state}"
ssh_vm 'systemctl --failed --no-legend; findmnt -rno TARGET,SOURCE,FSTYPE,OPTIONS -t xfs,swap; swapon --show; uname -r; getenforce'
if [[ "${state}" != running ]]; then
  echo "ERROR: the system isn't fully running (${state})" >&2
  status=1
fi
booted=$(ssh_vm 'if [[ -d /sys/firmware/efi ]]; then echo uefi; else echo bios; fi')
if [[ "${booted}" != "${mode}" ]]; then
  echo "ERROR: the image booted in ${booted} mode, not ${mode}" >&2
  status=1
fi
for m in / /boot /boot/efi /opt /var /var/log /var/log/audit /home; do
  ssh_vm "findmnt -n ${m} >/dev/null" || {
    echo "ERROR: ${m} isn't mounted" >&2
    status=1
  }
done
# The junk in the blocks the VHD leaves out mustn't reach the EFI system
# partition's tables (scripts/build/repack-esp.sh).
if ! ssh_vm 'sudo bash -c "umount /boot/efi && fsck.vfat -n /dev/disk/by-partlabel/EFI* && mount /boot/efi && ls -R /boot/efi"'; then
  echo "ERROR: the EFI system partition is damaged" >&2
  status=1
fi
# The image ships an empty resolv.conf; NetworkManager writes the clone's.
if ! ssh_vm 'cat /etc/resolv.conf; getent ahosts repo.almalinux.org | head -1'; then
  echo "ERROR: DNS doesn't resolve" >&2
  status=1
fi
[[ "$(ssh_vm getenforce)" == Enforcing ]] || {
  echo "ERROR: SELinux isn't enforcing" >&2
  status=1
}
# Labels survived: a mislabelled file system shows up as AVC denials.
if ssh_vm 'sudo ausearch -m avc -ts boot 2>/dev/null | grep -q denied'; then
  echo "ERROR: SELinux denials since boot:" >&2
  ssh_vm 'sudo ausearch -m avc -ts boot' >&2 || true
  status=1
fi
# No serial console (scripts/guest/seal.sh): not on the kernel command line, no
# login prompt on one, and so nothing written to the VM's serial port, by
# GRUB or by the system. (Not checked in UEFI mode: the firmware sends its own
# messages there, and GRUB's menu with them.)
cmdline=$(ssh_vm 'cat /proc/cmdline')
if [[ "${cmdline}" == *console=ttyS* || " ${cmdline} " != *" console=tty0 "* ]]; then
  echo "ERROR: the kernel command line's consoles aren't tty0 alone: ${cmdline}" >&2
  status=1
fi
if ssh_vm "systemctl is-active --quiet 'serial-getty@*.service'"; then
  echo "ERROR: a serial login prompt is running" >&2
  status=1
fi
if [[ "${mode}" == bios && -s "${work}/serial.log" ]]; then
  echo "ERROR: the image wrote to the serial port:" >&2
  head -c 2000 "${work}/serial.log" >&2
  status=1
fi
ssh_vm 'sudo systemctl poweroff' 2>/dev/null || true
wait "${qemu}" 2>/dev/null || true
qemu=""
if ((status != 0)); then exit 1; fi
echo "Boot test passed"
