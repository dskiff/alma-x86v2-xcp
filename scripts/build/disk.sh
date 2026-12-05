# shellcheck shell=bash
# No set line: it's sourced, so the sourcing script's flags apply.
# Attach an image's raw disk to this host, with its volume group active.
# Sourced, as root, by scripts/build/finalize-disk.sh and scripts/build/image-digest.sh.
#
#   disk_attach <disk.raw>   attach it; sets disk_loop (e.g. /dev/loop3)
#   disk_deactivate          deactivate vg0, keeping the loop device
#   disk_detach              deactivate vg0 and detach; safe to call twice,
#                            and from an EXIT trap after a failure
#
# The partitions are then ${disk_loop}p1 to p3, and the volumes /dev/vg0/<lv>
# (the kickstarts' layout, http/storage.ks.pkrtpl).
#
# Every image's volume group is vg0, and device-mapper names (vg0-root) are
# global to the host, so only one image can be attached at a time (./build.sh
# builds both images in parallel). disk_attach waits for the other; the lock
# is released when the sourcing script exits.

disk_loop=""

disk_attach() {
  exec 9>/run/lock/alma-x86v2-xcp-disk.lock
  flock 9
  # LVM's commands would warn about the lock's descriptor.
  export LVM_SUPPRESS_FD_WARNINGS=1
  disk_loop=$(losetup --find --show --partscan "$1")
  udevadm settle
  # --devices: the host's LVM may only scan devices in its own devices file.
  vgchange --devices "${disk_loop}p3" -ay vg0 >/dev/null
  udevadm settle
}

disk_deactivate() {
  vgchange --devices "${disk_loop}p3" -an vg0 >/dev/null
  udevadm settle
}

disk_detach() {
  if [[ -n "${disk_loop}" ]]; then
    vgchange --devices "${disk_loop}p3" -an vg0 >/dev/null 2>&1 || true
    losetup -d "${disk_loop}" || true
    disk_loop=""
  fi
}
