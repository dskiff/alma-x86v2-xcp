#!/bin/bash
# Record everything about one finished build that a second build could differ
# in, so scripts/repro/compare.py can diff two of them.
# Usage: snapshot.sh <build dir> <out dir>
#
# <build dir> is a Packer output directory (output/alma_<N>_<id>/), with the
# .vhd, SHA256SUMS, the build evidence and the content digest
# (content-digest/, written by scripts/build/finalize.sh). <out dir> gets:
#   files.sha256    digests of the build directory's files (vhd, evidence)
#   evidence/       a copy of the build evidence, without the CIS scan's
#                   full reports (tens of MB; oscap_results.txt has each
#                   rule's result)
#   digest/         the content digest: its layout files and a manifest of
#                   every filesystem (see scripts/build/image-digest.sh)
#   runner.txt      this host's details (runner-info.sh), to tell runners
#                   apart in a report
#
# It needs no root, and the snapshot is a few tens of MB: CI uploads it from
# each build's runner.

set -eux -o pipefail

if [[ $# -ne 2 || ! -d "$1" ]]; then
  echo "Usage: $0 <build dir> <out dir>" >&2
  exit 2
fi
build_dir=$(cd "$1" && pwd)
out=$2
here=$(cd "$(dirname "$0")" && pwd)

# shellcheck source=scripts/repro/snapshot-lib.sh
source "${here}/snapshot-lib.sh"

shopt -s nullglob
disks=("${build_dir}"/*.vhd)
if [[ ${#disks[@]} -ne 1 ]]; then
  echo "ERROR: expected one .vhd in ${build_dir}, found ${#disks[@]}" >&2
  exit 1
fi
if [[ ! -f "${build_dir}/content-digest/DIGEST" ]]; then
  echo "ERROR: ${build_dir} has no content digest (scripts/build/finalize.sh writes it when it normalizes)" >&2
  exit 1
fi

mkdir -p "${out}"
out=$(cd "${out}" && pwd)

(cd "${build_dir}" && find . -type f \( -name '*.vhd' -o -name SHA256SUMS -o -path './build-evidence/*' \) -print0 \
  | LC_ALL=C sort -z | xargs -0 sha256sum) >"${out}/files.sha256"
snapshot_copy "${build_dir}" "${out}"
"${here}/runner-info.sh" "${out}/runner.txt"

echo "Snapshot of ${build_dir} written to ${out}"
