#!/bin/bash
# Spike: where do two builds' VHD bytes differ? Prints, per partition and
# volume, how many 4 KiB blocks differ, and for XFS which structure owns
# them (xfs_db blockuse), with the first differing block in hex.
# Usage: sudo diff-images.sh <a.vhd> <b.vhd>
set -eu
work=$(mktemp -d)
export LVM_SUPPRESS_FD_WARNINGS=1
qemu-img convert -O raw "$1" "${work}/a.raw"
qemu-img convert -O raw "$2" "${work}/b.raw"
cmp -l "${work}/a.raw" "${work}/b.raw" | awk '{print int(($1-1)/4096)}' | uniq >"${work}/blocks" || true
wc -l <"${work}/blocks" | sed 's/^/differing 4 KiB blocks on the disk: /'

loop=$(losetup --find --show --partscan "${work}/a.raw")
udevadm settle
vgchange --devices "${loop}p3" -ay vg0 >/dev/null
udevadm settle
sector() { # <partition number>
  sfdisk -d "${loop}" | sed -nE "s|^${loop}p$1 : start= *([0-9]+),.*|\\1|p"
}
p2=$(sector 2)
p3=$(sector 3)
# start (in 4 KiB disk blocks) and length of each region
declare -A start len
start[boot]=$((p2 / 8))
len[boot]=$(($(blockdev --getsize64 "${loop}p2") / 4096))
start[pvhead]=$((p3 / 8))
len[pvhead]=256
for lv in root opt var logs auditlogs home swap; do
  read -r _ length _ _ off < <(dmsetup table "vg0-${lv}")
  start[${lv}]=$(((p3 + off) / 8))
  len[${lv}]=$((length / 8))
done
for region in pvhead boot root opt var logs auditlogs home swap; do
  s=${start[${region}]}
  e=$((s + len[${region}]))
  awk -v s="${s}" -v e="${e}" '$1 >= s && $1 < e {print $1 - s}' "${work}/blocks" >"${work}/d.${region}"
  n=$(wc -l <"${work}/d.${region}")
  echo "== ${region}: ${n} differing blocks (region starts at disk block ${s})"
  ((n == 0)) && continue
  head -20 "${work}/d.${region}" | tr '\n' ' '
  echo
  first=$(head -1 "${work}/d.${region}")
  echo "-- block ${first}: a, then b"
  dd if="${work}/a.raw" bs=4096 skip=$((s + first)) count=1 status=none | xxd | grep -v '0000 0000 0000 0000 0000 0000 0000 0000' | head -8
  dd if="${work}/b.raw" bs=4096 skip=$((s + first)) count=1 status=none | xxd | grep -v '0000 0000 0000 0000 0000 0000 0000 0000' | head -8
  if [[ ${region} == pvhead ]]; then
    echo "-- LVM metadata text, a vs b"
    diff <(dd if="${work}/a.raw" bs=4096 skip=$((s + 1)) count=1 status=none | strings -n 1) \
      <(dd if="${work}/b.raw" bs=4096 skip=$((s + 1)) count=1 status=none | strings -n 1)
    echo "-- mda header, a vs b"
    cmp -l <(dd if="${work}/a.raw" bs=4096 skip=$((s + 1)) count=1 status=none) \
      <(dd if="${work}/b.raw" bs=4096 skip=$((s + 1)) count=1 status=none) | head -20
  fi
  case ${region} in pvhead | swap) continue ;; esac
  dev=/dev/vg0/${region}
  [[ ${region} == boot ]] && dev=${loop}p2
  agblocks=$(xfs_db -r -c sb -c 'print agblocks' "${dev}" | awk '{print $3}')
  agblklog=$(xfs_db -r -c sb -c 'print agblklog' "${dev}" | awk '{print $3}')
  cmds=(-c "blockget -n")
  while read -r d; do
    fsb=$(((d / agblocks) << agblklog | (d % agblocks)))
    cmds+=(-c "fsblock ${fsb}" -c "blockuse -n")
  done < <(head -500 "${work}/d.${region}")
  xfs_db -r "${cmds[@]}" "${dev}" >"${work}/use.${region}" 2>&1 || true
  echo "-- owners (first 500 differing blocks), by type"
  sed -nE 's/.* type ([a-z0-9]+).*/\1/p' "${work}/use.${region}" | sort | uniq -c | sort -rn
  echo "-- sample"
  head -15 "${work}/use.${region}"
done
vgchange --devices "${loop}p3" -an vg0 >/dev/null
losetup -d "${loop}"
rm -rf "${work}"
