# shellcheck shell=bash
# The part of a snapshot that snapshot.sh (from a build directory) and
# release-snapshot.sh (from a release's evidence tarball) write the same way,
# so that compare.py sees the same layout from either. Sourced by both.
#
#   snapshot_copy <dir> <out dir>
#
# <dir> is a build directory, or the evidence tarball unpacked, with
# content-digest/ and (normally) build-evidence/. Writes:
#   <out>/evidence/  the build evidence, without the CIS scan's full reports
#                    (tens of MB; oscap_results.txt has each rule's result)
#   <out>/digest/    the content digest (scripts/build/image-digest.sh)

snapshot_copy() {
  local dir=$1 out=$2
  rm -rf "${out}/evidence" "${out}/digest"
  if [[ -d "${dir}/build-evidence" ]]; then
    cp -a "${dir}/build-evidence" "${out}/evidence"
    rm -f "${out}/evidence/oscap_arf.xml" "${out}/evidence/oscap_report.html"
  fi
  cp -a "${dir}/content-digest" "${out}/digest"
}
