#!/bin/bash
# Record the build host's details that can change an image's bytes without a
# change to the repository: the runner image, kernel, CPU, and the versions of
# the host tools that write the disk (QEMU, xfsprogs, LVM; Python, which runs
# the scripts that rewrite parts of it, and whose sqlite3 module's SQLite
# rewrites the image's RPM database (rpmdb-times.py's VACUUM) and stamps its
# own version into it; and GNU tar, which repack-xfs.sh copies each
# filesystem through) and of Packer.
# Usage: runner-info.sh <out file>
#
# Writes one "key: value" line per detail, in a fixed order, so two hosts'
# files diff line by line. A detail the host can't report is "unknown" rather
# than missing. The release ships it as runner.txt in each image's evidence
# tarball and in release.json, the Reproducibility and Rebuild release
# workflows put it in their snapshots, and the image-digests ledger records it
# with each build, so a report of drift can say which of these moved.
#
# The *_path lines say where each tool came from: a /nix/store path names the
# exact build devbox.lock pins (CI takes QEMU, xfsprogs, LVM, Python and tar
# from there), /usr/bin or /usr/sbin the host's package. The deb_* lines give
# the Ubuntu package versions of xfsprogs and LVM, which stay installed for
# their udev rules.
#
# ImageOS and ImageVersion are set by GitHub's hosted runners, such as
# ubuntu26 and 20261130.1; elsewhere they are "unknown".

# No -x: the file it writes is the record, and tracing each probe would
# bury it, in every build job's log.
set -eu -o pipefail

if [[ $# -ne 1 ]]; then
  echo "Usage: $0 <out file>" >&2
  exit 2
fi
out=$1

# The first line of a command's output, or "unknown" when it fails or prints
# nothing.
first_line() {
  local line
  line=$("$@" 2>/dev/null | head -n 1 || true)
  echo "${line:-unknown}"
}

# A Debian package's installed version, or "unknown" when it isn't installed
# or the host has no dpkg.
deb_version() {
  local v
  v=$(dpkg-query -W -f='${Version}' "$1" 2>/dev/null || true)
  echo "${v:-unknown}"
}

# Where a command is on PATH, or "unknown" when it isn't.
tool_path() {
  local p
  p=$(command -v "$1" 2>/dev/null || true)
  echo "${p:-unknown}"
}

# lvm needs root for some commands, but not for version; sudo -n in case the
# host has no lvm on the user's PATH.
lvm_version() {
  local v
  v=$({ lvm version 2>/dev/null || sudo -n env "PATH=${PATH}" lvm version 2>/dev/null || true; } \
    | sed -nE 's/^[[:space:]]*LVM version:[[:space:]]*//p' | head -n 1)
  echo "${v:-unknown}"
}

cpu=$(sed -n 's/^model name[[:space:]]*: //p' /proc/cpuinfo 2>/dev/null | head -n 1 || true)

{
  echo "image_os: ${ImageOS:-unknown}"
  echo "image_version: ${ImageVersion:-unknown}"
  echo "kernel: $(uname -r)"
  echo "cpu: ${cpu:-unknown}"
  echo "cpus: $(nproc)"
  echo "kvm: $([[ -w /dev/kvm ]] && echo yes || echo no)"
  echo "qemu: $(first_line qemu-system-x86_64 --version)"
  echo "qemu_img: $(first_line qemu-img --version)"
  echo "mkfs_xfs: $(first_line mkfs.xfs -V)"
  echo "lvm: $(lvm_version)"
  echo "packer: $(first_line packer version)"
  echo "python3: $(first_line python3 --version)"
  echo "python3_sqlite: $(first_line python3 -c 'import sqlite3; print(sqlite3.sqlite_version)')"
  echo "tar: $(first_line tar --version)"
  echo "qemu_path: $(tool_path qemu-system-x86_64)"
  echo "qemu_img_path: $(tool_path qemu-img)"
  echo "mkfs_xfs_path: $(tool_path mkfs.xfs)"
  echo "lvm_path: $(tool_path lvm)"
  echo "python3_path: $(tool_path python3)"
  echo "tar_path: $(tool_path tar)"
  echo "deb_xfsprogs: $(deb_version xfsprogs)"
  echo "deb_lvm2: $(deb_version lvm2)"
} >"${out}"
