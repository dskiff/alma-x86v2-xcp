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

echo "== small filesystems: which environment lifts the 300 MB minimum?"
strings "$(command -v mkfs.xfs)" | grep -E '^[A-Z][A-Z0-9_]{3,}$' | sort -u | tr '\n' ' '; echo
truncate -s 128m small.img
for var in none QA_CHECK_FS=xfs TEST_DIR=/tmp TEST_DEV=/dev/null TEST_DIR=/tmp,TEST_DEV=/dev/null; do
  env_args=()
  if [[ ${var} != none ]]; then IFS=, read -ra env_args <<<"${var}"; fi
  if env "${env_args[@]}" mkfs.xfs -q -f small.img >/dev/null 2>&1; then
    echo "${var}: mkfs.xfs made a 128 MiB filesystem"
  else
    echo "${var}: refused"
  fi
done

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

# The features EL9's mkfs.xfs (xfsprogs 6.4) enables, so EL9's 5.14 kernel can
# mount the result. 6.18 adds rmapbt and nrext64 by default.
features=(-m "crc=1,finobt=1,rmapbt=0,reflink=1,bigtime=1,inobtcount=1" -i "sparse=1,nrext64=0,exchange=0" -n "ftype=1,parent=0")

populate() { # <source dir> <out image>
  rm -f "$2"
  truncate -s "${size}" "$2"
  SOURCE_DATE_EPOCH=${epoch} DETERMINISTIC_SEED=1 \
    mkfs.xfs -q -f "${features[@]}" -m uuid=12345678-1234-4123-8123-123456789abc -L spike \
    -p file="$1" "$2"
}

# Copy a tree into a tmpfs in sorted order, so that readdir order (which
# mkfs.xfs -p walks in) no longer depends on how the source was created.
stage() { # <source dir> <stage dir>
  mkdir -p "$2"
  mount -t tmpfs -o mode=0755 tmpfs "$2"
  tar --sort=name --xattrs --xattrs-include='*' --acls --numeric-owner -C "$1" -cf - . |
    tar --xattrs --xattrs-include='*' --acls --numeric-owner -C "$2" -xpf -
}

src s1 fwd
sleep 3
src s2 rev

echo "== source xattrs (s1)"
getfattr -R -d -m - -h mnt-s1/etc
stage mnt-s1 stage1
stage mnt-s2 stage2
echo "== readdir order: sources, then staged"
for d in mnt-s1 mnt-s2 stage1 stage2; do
  find "${d}/usr/bin" -mindepth 1 -maxdepth 1 -printf '%f ' ; echo
done
echo "== staged xattrs (stage2)"
getfattr -R -d -m - -h stage2/etc

populate mnt-s1 out1a.img
populate mnt-s1 out1b.img
sleep 2
populate mnt-s2 out2.img
populate stage1 outs1.img
sleep 2
populate stage2 outs2.img

# mkfs.xfs gives the root directory SOURCE_DATE_EPOCH as its mtime; set the
# source's.
root_mtime=$(stat -c %Y mnt-s1)
for img in outs1.img outs2.img; do
  root_ino=$(xfs_db -r -c sb -c 'print rootino' "${img}" | awk '{print $3}')
  xfs_db -x -c "inode ${root_ino}" -c "write -d core.mtime.sec ${root_mtime}" -c "write -d core.mtime.nsec 0" "${img}" >/dev/null
  if xfs_repair -n "${img}" >/dev/null 2>&1; then
    echo "${img}: xfs_repair -n clean"
  else
    echo "${img}: xfs_repair -n FOUND PROBLEMS"
  fi
done

echo "== image digests"
sha256sum out1a.img out1b.img out2.img outs1.img outs2.img
cmp -l out1a.img out1b.img | wc -l | sed 's/^/differing bytes 1a vs 1b: /'
cmp -l out1a.img out2.img | wc -l | sed 's/^/differing bytes 1a vs 2: /'
cmp -l outs1.img outs2.img | wc -l | sed 's/^/differing bytes staged 1 vs staged 2: /'

echo "== result"
mkdir -p mnt-out
mount -o loop,ro outs2.img mnt-out
xfs_info mnt-out
find mnt-out -printf '%y %m %U:%G n=%n s=%s blocks=%b a=%A@ m=%T@ c=%C@ %p\n' | sort -k9
echo "-- birth times"
find mnt-out -type f -exec stat -c '%W %n' {} + | sort -k2
echo "-- xattrs"
getfattr -R -d -m - -h mnt-out 2>/dev/null
getfacl -R mnt-out/etc 2>/dev/null || true
umount mnt-out
echo "-- inode generations"
xfs_db -r -c "inode 131" -c "print core.gen core.crtime core.ctime core.atime core.mtime" outs2.img || true
echo "== source sizes vs out (default mkfs on source)"
xfs_info mnt-s1 | head -3
umount mnt-s1 mnt-s2 stage1 stage2
