#!/bin/bash
# Pack a finished build for release, check a pack, and name a pack's files as
# a release's assets.
#
#   package.sh pack <build dir> <image> <out dir>
#       What a release ships of one build, not yet named for a release, in
#       <out dir> (which mustn't exist):
#         image.vhd.zst      the VHD, zstd-compressed: release assets must
#                            be under 2 GiB, which the raw VHD may not be
#         vhd.sha256         the .vhd's SHA-256 (the build's SHA256SUMS)
#         content-digest     the content digest (scripts/build/image-digest.sh)
#         evidence.tar.gz    the rest of the build directory: the build
#                            evidence, the content digest's manifests, the
#                            serial log and runner.txt, this host's tool
#                            versions (scripts/repro/runner-info.sh), which a
#                            later rebuild that differs is compared with
#         almalinux-version  the AlmaLinux version the image has installed
#       Also writes runner.txt into <build dir>, so that the tarball holds
#       it. The Release check packs each build of main, so that a release it
#       calls publishes that build rather than building the commit again.
#       Fails when the image installed a different AlmaLinux version than
#       its installer's (one of the ISO and the lockfile is behind the
#       other), or when the .vhd.zst is too big to be a release asset: a
#       release must never be tagged for a build it can't publish.
#
#   package.sh verify <pack dir> <out .vhd> [<vhd sha256> <content digest>]
#       Checks every file of the pack, decompresses its .vhd.zst to
#       <out .vhd> (which mustn't exist), and fails unless that is the .vhd
#       the pack names. Given the digests the Release check judged, also
#       fails unless the pack's are those.
#
#   package.sh assets <pack dir> <image> <version> <out dir> [<vhd sha256> <content digest>]
#       Verifies the pack (as verify does, with the same digests), then
#       writes the release's assets to <out dir> (which mustn't exist), named
#       <image>-<AlmaLinux version>-<version>, such as
#       alma9-9.9-v0.20261207.0.vhd.zst: the .vhd.zst, the .evidence.tar.gz,
#       the .content-digest, and .SHA256SUMS, which lists the .vhd (under
#       the name it decompresses to) and the .vhd.zst.
#
# Two builds of the same commit have the same VHD bytes, and so the same
# content digest. The .vhd.zst and the evidence tarball can differ.

set -eux -o pipefail

usage() {
  echo "Usage: $0 pack <build dir> <image> <out dir>" >&2
  echo "       $0 verify <pack dir> <out .vhd> [<vhd sha256> <content digest>]" >&2
  echo "       $0 assets <pack dir> <image> <version> <out dir> [<vhd sha256> <content digest>]" >&2
  exit 2
}

die() {
  echo "::error::$*" >&2
  exit 1
}

need_dir() {
  [[ -d "$1" ]] || die "$1 isn't a directory"
}

need_new() {
  [[ ! -e "$1" ]] || die "$1 already exists"
}

# The first word of a file, which has to be a SHA-256 digest.
sha256_in() {
  local digest=""
  [[ -f "$1" ]] || die "$1 is missing"
  read -r digest _ <"$1" || true
  [[ "${digest}" =~ ^[0-9a-f]{64}$ ]] || die "$1 doesn't start with a SHA-256 digest"
  echo "${digest}"
}

almalinux_version_in() {
  local version=""
  [[ -f "$1" ]] || die "$1 is missing"
  read -r version <"$1" || true
  [[ "${version}" =~ ^[0-9]+\.[0-9]+$ ]] || die "$1 doesn't hold an AlmaLinux version"
  echo "${version}"
}

# verify <pack dir> <out .vhd> [<vhd sha256> <content digest>]
verify() {
  local pack=$1 out=$2 want_vhd=${3:-} want_content=${4:-}
  local vhd content got
  need_dir "${pack}"
  need_new "${out}"
  almalinux_version_in "${pack}/almalinux-version" >/dev/null
  vhd=$(sha256_in "${pack}/vhd.sha256")
  content=$(sha256_in "${pack}/content-digest")
  [[ -f "${pack}/evidence.tar.gz" ]] || die "${pack}/evidence.tar.gz is missing"
  gzip -t "${pack}/evidence.tar.gz" || die "${pack}/evidence.tar.gz isn't a gzip file"
  [[ -f "${pack}/image.vhd.zst" ]] || die "${pack}/image.vhd.zst is missing"
  if [[ -n "${want_vhd}" ]]; then
    [[ "${vhd}" == "${want_vhd}" ]] || die "The pack's .vhd is ${vhd}, not ${want_vhd}"
    [[ "${content}" == "${want_content}" ]] || die "The pack's content digest is ${content}, not ${want_content}"
  fi
  zstd -d -q -o "${out}" "${pack}/image.vhd.zst"
  got=$(sha256sum "${out}" | cut -d' ' -f1)
  [[ "${got}" == "${vhd}" ]] || die "The pack's .vhd.zst decompresses to ${got}, not its .vhd ${vhd}"
}

[[ $# -ge 1 ]] || usage
cmd=$1
shift
here=$(cd "$(dirname "$0")" && pwd)
root=$(cd "${here}/../.." && pwd)

case "${cmd}" in
  pack)
    [[ $# -eq 3 ]] || usage
    need_dir "$1"
    build_dir=$(cd "$1" && pwd)
    image=$2
    out=$3
    need_new "${out}"
    build_name=${build_dir##*/}
    template="${root}/${image}.pkr.hcl"
    [[ -f "${template}" ]] || die "No ${image}.pkr.hcl"

    installed=$(python3 "${here}/release_common.py" almalinux-version "${build_dir}/build-evidence/os-release")
    iso=$(sed -nE 's|^[[:space:]]*iso_url[[:space:]]*=.*/AlmaLinux-([0-9]+\.[0-9]+)-[^/"]*-boot\.iso".*$|\1|p' "${template}")
    if [[ ! "${installed}" =~ ^[0-9]+\.[0-9]+$ || "${installed}" != "${iso}" ]]; then
      die "rpms/${image}.lock installs AlmaLinux ${installed}, but iso_url is the ${iso} installer: bump whichever is behind"
    fi
    vhd=$(sha256_in "${build_dir}/SHA256SUMS")
    content=$(sha256_in "${build_dir}/content-digest/DIGEST")

    mkdir "${out}"
    echo "${installed}" >"${out}/almalinux-version"
    echo "${vhd}" >"${out}/vhd.sha256"
    echo "${content}" >"${out}/content-digest"
    zstd -T0 -12 -q -o "${out}/image.vhd.zst" "${build_dir}/${build_name}.vhd"
    if (($(stat -c %s "${out}/image.vhd.zst") >= 2 * 1024 ** 3)); then
      die "${image}'s .vhd.zst is over GitHub's 2 GiB limit for release assets"
    fi
    "${root}/scripts/repro/runner-info.sh" "${build_dir}/runner.txt"
    cat "${build_dir}/runner.txt"
    tar -C "${build_dir}" --exclude="${build_name}.vhd" --exclude="packer-${image}" \
      -czf "${out}/evidence.tar.gz" .
    ls -l "${out}"
    ;;

  verify)
    [[ $# -eq 2 || $# -eq 4 ]] || usage
    verify "$@"
    ;;

  assets)
    [[ $# -eq 4 || $# -eq 6 ]] || usage
    pack=$1
    image=$2
    version=$3
    dist=$4
    need_dir "${pack}"
    need_new "${dist}"
    [[ "${version}" =~ ^v0\. ]] || die "${version} isn't a release version"
    work=$(mktemp -d)
    trap 'rm -rf "${work}"' EXIT
    verify "${pack}" "${work}/image.vhd" "${@:5}"
    rm -f "${work}/image.vhd"

    name="${image}-$(almalinux_version_in "${pack}/almalinux-version")-${version}"
    mkdir "${dist}"
    cp "${pack}/image.vhd.zst" "${dist}/${name}.vhd.zst"
    cp "${pack}/evidence.tar.gz" "${dist}/${name}.evidence.tar.gz"
    cp "${pack}/content-digest" "${dist}/${name}.content-digest"
    printf '%s  %s\n' "$(sha256_in "${pack}/vhd.sha256")" "${name}.vhd" >"${dist}/${name}.SHA256SUMS"
    (cd "${dist}" && sha256sum "${name}.vhd.zst" >>"${name}.SHA256SUMS")
    ls -l "${dist}"
    ;;

  *) usage ;;
esac
