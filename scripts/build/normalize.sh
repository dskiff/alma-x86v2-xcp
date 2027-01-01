#!/bin/bash
# Normalize a finished image's disk, after its VM has powered off.
# Usage: sudo normalize.sh <loop device> <epoch>
#
# <loop device> is the disk attached with vg0 active (scripts/build/disk.sh), as
# scripts/build/finalize-disk.sh does.
#
# seal.sh cleans the image from inside the VM, but the VM goes on writing
# while it shuts down: systemd saves a fresh random seed, chronyd its drift,
# NetworkManager its lease and timestamps, and the logs get the shutdown's
# own lines. Each of these differs between two builds, and the random seed
# would be shared by every clone. This removes them, sets the RPM database's
# install times and the shadow files' password-change days to <epoch>, then
# sets every timestamp later than <epoch> (the newest package's build time)
# to <epoch>, so that files the install generated carry the same times in
# every build.
# Files from packages keep their own times, which are all earlier.
#
# Freed blocks needn't be trimmed here: scripts/build/repack-xfs.sh, which runs
# next, recreates each filesystem, and mkfs.xfs discards the whole device.
# (scripts/build/repack-esp.sh overwrites the whole EFI system partition.)

set -eux -o pipefail

if [[ $# -ne 2 || ! -b "$1" || ! "$2" =~ ^[1-9][0-9]+$ ]]; then
  echo "Usage: $0 <loop device> <epoch>" >&2
  exit 2
fi
loop=$1
epoch=$2
here=$(cd "$(dirname "$0")" && pwd)

mnt=$(mktemp -d)
cleanup() {
  set +e
  mountpoint -q "${mnt}" && umount "${mnt}"
  rmdir "${mnt}"
}
trap cleanup EXIT

# Rewrite a file in place, keeping its inode and so its SELinux label (this
# host doesn't run SELinux, so a new file would have none).
rewrite() {
  local file=$1 content=$2
  printf '%s\n' "${content}" >"${file}"
}

# One filesystem at a time, at its own mount point. Paths are relative to it.
normalize_fs() {
  local name=$1 dev=$2
  local options=nouuid
  # FAT stores local times: read and write them as UTC.
  if [[ "${name}" == esp ]]; then options=tz=UTC; fi
  mount -o "${options}" "${dev}" "${mnt}"
  # The RPM database records when each package was installed
  # (scripts/build/rpmdb-times.py). It is on / on AlmaLinux 10, on /var on 9.
  local rpmdb=""
  case "${name}" in
    root) rpmdb="${mnt}/usr/lib/sysimage/rpm/rpmdb.sqlite" ;;
    var) rpmdb="${mnt}/lib/rpm/rpmdb.sqlite" ;;
  esac
  if [[ -n "${rpmdb}" && -f "${rpmdb}" && ! -L "${rpmdb}" ]]; then
    python3 "${here}/rpmdb-times.py" "${rpmdb}" "${epoch}"
  fi
  case "${name}" in
    root)
      # useradd and systemd-sysusers date each account's last password
      # change with the day they ran (scripts/build/shadow-dates.py).
      local shadows=()
      for shadow in "${mnt}/etc/shadow" "${mnt}/etc/shadow-"; do
        if [[ -f "${shadow}" && ! -L "${shadow}" ]]; then shadows+=("${shadow}"); fi
      done
      if [[ ${#shadows[@]} -gt 0 ]]; then
        python3 "${here}/shadow-dates.py" "${epoch}" "${shadows[@]}"
      fi
      if [[ -f "${mnt}/etc/lvm/devices/system.devices" ]]; then
        python3 "${here}/lvm-devices-file.py" "${mnt}/etc/lvm/devices/system.devices"
      fi
      # NetworkManager's copy of the build VM's DNS settings, which name the
      # build host's search domains. A clone's NetworkManager writes its own.
      if [[ -f "${mnt}/etc/resolv.conf" && ! -L "${mnt}/etc/resolv.conf" ]]; then
        : >"${mnt}/etc/resolv.conf"
      fi
      ;;
    var)
      rm -f "${mnt}/lib/systemd/random-seed" \
        "${mnt}/lib/chrony/drift" \
        "${mnt}/lib/NetworkManager/timestamps" \
        "${mnt}"/lib/NetworkManager/*.lease
      ;;
    logs | auditlogs)
      # As seal.sh does: keep the files (their modes and labels), empty them,
      # except the journal's, which journald would take for corrupt: remove
      # those, with the directories named after the build VM's machine ID.
      if [[ -d "${mnt}/journal" ]]; then
        find "${mnt}/journal" -mindepth 1 -delete
      fi
      find "${mnt}" -type f -exec truncate -s 0 {} +
      ;;
  esac
  # mtools can't copy a directory's time, so scripts/build/repack-esp.sh makes
  # every one on the EFI system partition with this time.
  if [[ "${name}" == esp ]]; then
    find "${mnt}" -mindepth 1 -type d -exec touch -d "@${epoch}" {} +
  fi
  # systemd's ConditionNeedsUpdate= compares this with /usr's mtime, which
  # the clamp below sets to the epoch.
  # (/etc/.updated is on the root filesystem, /var/.updated on /var's.)
  for updated in "${mnt}/.updated" "${mnt}/etc/.updated"; do
    if [[ -f "${updated}" ]]; then
      rewrite "${updated}" "$(sed -E "s/^TIMESTAMP_NSEC=.*/TIMESTAMP_NSEC=${epoch}000000000/" "${updated}")"
    fi
  done
  # -h: a symlink's own time, not its target's.
  find "${mnt}" -xdev -newermt "@${epoch}" -exec touch -h -d "@${epoch}" {} +
  umount "${mnt}"
}

normalize_fs boot "${loop}p2"
normalize_fs esp "${loop}p4"
for lv in root opt var logs auditlogs home; do
  normalize_fs "${lv}" "/dev/vg0/${lv}"
done

echo "Normalized ${loop} to $(date -u -d "@${epoch}" +%FT%TZ)"
