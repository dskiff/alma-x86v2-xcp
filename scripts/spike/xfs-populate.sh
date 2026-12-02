#!/bin/bash
# Spike: can mkfs.xfs -p file=<dir> rebuild a filesystem bit-identically?
# Builds two source XFS filesystems with the same content but created in
# opposite orders (so inode numbers, readdir order and ctimes differ), then
# populates fresh filesystems from each and from the same one twice, and
# compares the images' bytes. Prints what survives the copy: link counts,
# timestamps, xattrs, sparse files, inode generations.
# Usage: sudo xfs-populate.sh <work dir>
set -euo pipefail
work=$1
mkdir -p "${work}"
cd "${work}"

echo "== versions"
uname -r
mkfs.xfs -V
xfs_db -V || true

epoch=1700000000
size=512m

make_tree() { # <mount point> <order: fwd|rev>
  local m=$1 order=$2 names i
  names=(a b c d e f g h)
  [[ ${order} == rev ]] && names=(h g f e d c b a)
  mkdir -p "${m}/usr/bin" "${m}/etc" "${m}/var/empty"
  for i in "${names[@]}"; do
    head -c $((4096 * 3 + 17)) /dev/zero | tr '\0' "${i}" >"${m}/usr/bin/${i}"
    setfattr -n security.selinux -v "system_u:object_r:bin_t:s0" "${m}/usr/bin/${i}"
    chmod 0755 "${m}/usr/bin/${i}"
  done
  ln "${m}/usr/bin/a" "${m}/usr/bin/a-hardlink"
  ln -s a "${m}/usr/bin/a-symlink"
  truncate -s 10M "${m}/var/sparse"
  printf 'tail' | dd of="${m}/var/sparse" bs=1 seek=$((9 * 1024 * 1024)) conv=notrunc status=none
  mkfifo "${m}/var/fifo"
  mknod "${m}/var/null" c 1 3
  printf 'secret\n' >"${m}/etc/shadow"
  chmod 0000 "${m}/etc/shadow"
  setfattr -n user.test -v hello "${m}/etc/shadow"
  setfattr -n trusted.test -v hello "${m}/etc/shadow"
  setfacl -m u:1000:r "${m}/etc/shadow" 2>/dev/null || echo "(no setfacl)"
  chown -h 1000:1000 "${m}/usr/bin/a-symlink"
  # mtimes as a package would have them, atimes different on purpose
  find "${m}" -exec touch -h -m -d "@$((epoch - 86400))" {} +
  find "${m}" -exec touch -h -a -d "@$((epoch + 999))" {} +
}

src() { # <name> <order>
  local name=$1 order=$2
  truncate -s "${size}" "${name}.img"
  mkfs.xfs -q -f "${name}.img"
  mkdir -p "mnt-${name}"
  mount -o loop "${name}.img" "mnt-${name}"
  make_tree "mnt-${name}" "${order}"
  sync
  sleep 2 # different ctimes between the two sources
  mount -o remount,ro "mnt-${name}"
}

populate() { # <source mount> <out image>
  rm -f "$2"
  truncate -s "${size}" "$2"
  SOURCE_DATE_EPOCH=${epoch} DETERMINISTIC_SEED=1 \
    mkfs.xfs -f -m uuid=12345678-1234-4123-8123-123456789abc -L spike \
    -p file="$1" "$2"
}

src s1 fwd
sleep 3
src s2 rev

echo "== source readdir order"
ls -U mnt-s1/usr/bin | tr '\n' ' '; echo
ls -U mnt-s2/usr/bin | tr '\n' ' '; echo

populate mnt-s1 out1a.img
populate mnt-s1 out1b.img
sleep 2
populate mnt-s2 out2.img

echo "== image digests"
sha256sum out1a.img out1b.img out2.img
cmp -l out1a.img out1b.img | wc -l | sed 's/^/differing bytes 1a vs 1b: /'
cmp -l out1a.img out2.img | wc -l | sed 's/^/differing bytes 1a vs 2: /'

echo "== result"
mkdir -p mnt-out
mount -o loop,ro out1a.img mnt-out
xfs_info mnt-out
find mnt-out -printf '%y %m %U:%G n=%n s=%s blocks=%b a=%A@ m=%T@ c=%C@ %p\n' | sort -k9
echo "-- birth times"
find mnt-out -type f -exec stat -c '%W %n' {} + | sort -k2
echo "-- xattrs"
getfattr -R -d -m - -h mnt-out 2>/dev/null
getfacl -R mnt-out/etc 2>/dev/null || true
umount mnt-out
echo "-- inode generations"
xfs_db -r -c "inode 128" -c "print core.gen core.crtime core.ctime core.atime" out1a.img || true
xfs_db -r -c "inode 131" -c "print core.gen core.crtime core.ctime core.atime" out1a.img || true
xfs_db -r -c "inode 131" -c "print core.gen" out2.img || true
echo "== source sizes vs out (default mkfs on source)"
xfs_info mnt-s1 | head -3
umount mnt-s1 mnt-s2
