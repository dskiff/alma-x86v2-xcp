#!/bin/bash
# Turn a published release's assets for one image into a snapshot, as
# snapshot.sh writes for a build, so that compare.py can diff
# a rebuild against what the release published.
# Usage: release-snapshot.sh <SHA256SUMS asset> <evidence.tar.gz asset> <out dir>
#
# The assets are the release's <image>-<version>-<tag>.SHA256SUMS and
# .evidence.tar.gz (see release.yml). The evidence tarball holds the build
# directory without its .vhd: the build evidence, the content digest and the
# build's own SHA256SUMS and the runner's details (runner.txt). The .vhd's
# digest comes from the SHA256SUMS asset, so nothing here needs the multi-GB
# image. Every release Rebuild supports (v0.20261204.1 and later, see
# .github/workflows/rebuild.yml) has all of these.

set -eux -o pipefail

if [[ $# -ne 3 || ! -f "$1" || ! -f "$2" ]]; then
  echo "Usage: $0 <SHA256SUMS asset> <evidence.tar.gz asset> <out dir>" >&2
  exit 2
fi
sums=$1
evidence=$2
out=$3

# The asset's first line is the .vhd's digest, under the name it
# decompresses to.
read -r vhd_digest vhd_name <"${sums}"
if [[ ! "${vhd_digest}" =~ ^[0-9a-f]{64}$ || "${vhd_name}" != *.vhd ]]; then
  echo "ERROR: ${sums} doesn't start with a .vhd's SHA-256" >&2
  exit 1
fi

work=$(mktemp -d)
trap 'rm -rf "${work}"' EXIT
tar -xzf "${evidence}" -C "${work}"
for path in content-digest/DIGEST build-evidence runner.txt; do
  if [[ ! -e "${work}/${path}" ]]; then
    echo "ERROR: ${evidence} has no ${path}" >&2
    exit 1
  fi
done

mkdir -p "${out}"
out=$(cd "${out}" && pwd)

# The same files, and the same names, as snapshot.sh's files.sha256. compare.py
# matches any ./<name>.vhd with any other.
{
  printf '%s  ./%s\n' "${vhd_digest}" "${vhd_name}"
  (cd "${work}" && find . -type f \( -name SHA256SUMS -o -path './build-evidence/*' \) -print0 \
    | LC_ALL=C sort -z | xargs -0 sha256sum)
} | LC_ALL=C sort -k2 >"${out}/files.sha256"

rm -rf "${out}/evidence" "${out}/digest"
cp -a "${work}/build-evidence" "${out}/evidence"
rm -f "${out}/evidence/oscap_arf.xml" "${out}/evidence/oscap_report.html"
cp -a "${work}/content-digest" "${out}/digest"
# The release's runner (scripts/repro/runner-info.sh).
cp "${work}/runner.txt" "${out}/runner.txt"

echo "Snapshot of ${evidence##*/} written to ${out}"
