#!/bin/bash
# Package a finished build for release, and name the package's files as a
# release's assets.
#
#   package.sh pack <build dir> <image> <out dir>
#       What the release ships of one build, not yet named for a release:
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
#       The Release check packs each build of main, so that a release it
#       calls publishes that build rather than building the commit again.
#       Fails when the image installed a different AlmaLinux version than its
#       installer's: AlmaLinux has shipped a point release and the ISO needs
#       bumping, and a release mustn't ship an installer older than its
#       packages.
#
#   package.sh assets <pack dir> <image> <version> <out dir>
#       The release's assets, named <image>-<AlmaLinux version>-<version>,
#       such as alma9-9.9-v0.20261207.0.vhd.zst: the .vhd.zst, the
#       .evidence.tar.gz, the .content-digest, and .SHA256SUMS, which lists
#       the .vhd (under the name it decompresses to) and the .vhd.zst. Checks
#       that the .vhd.zst decompresses to the .vhd the pack names, and leaves
#       it decompressed in <pack dir>/image.vhd, for the boot test.
#
# Two builds of the same commit have the same VHD bytes, and so the same
# content digest. The .vhd.zst and the evidence tarball can differ.
#
# Run from the checkout: pack reads <image>.pkr.hcl's iso_url.

set -eux -o pipefail

usage() {
  echo "Usage: $0 pack <build dir> <image> <out dir>" >&2
  echo "       $0 assets <pack dir> <image> <version> <out dir>" >&2
  exit 2
}

sha256_of() {
  local digest
  read -r digest _ <"$1"
  if [[ ! "${digest}" =~ ^[0-9a-f]{64}$ ]]; then
    echo "ERROR: $1 doesn't start with a SHA-256 digest" >&2
    return 1
  fi
  echo "${digest}"
}

[[ $# -ge 1 ]] || usage
cmd=$1
shift
here=$(cd "$(dirname "$0")" && pwd)

case "${cmd}" in
  pack)
    [[ $# -eq 3 && -d "$1" ]] || usage
    build_dir=$(cd "$1" && pwd)
    image=$2
    out=$3
    build_name=${build_dir##*/}

    installed=$(python3 "${here}/release_common.py" almalinux-version "${build_dir}/build-evidence/os-release")
    iso=$(sed -nE 's|^[[:space:]]*iso_url[[:space:]]*=.*/AlmaLinux-([0-9]+\.[0-9]+)-[^/"]*-boot\.iso".*$|\1|p' "${image}.pkr.hcl")
    if [[ ! "${installed}" =~ ^[0-9]+\.[0-9]+$ || "${installed}" != "${iso}" ]]; then
      echo "::error::${image} installed AlmaLinux '${installed}' with the '${iso}' installer; bump the ISO in ${image}.pkr.hcl"
      exit 1
    fi

    mkdir -p "${out}"
    echo "${installed}" >"${out}/almalinux-version"
    zstd -T0 -12 -q -o "${out}/image.vhd.zst" "${build_dir}/${build_name}.vhd"
    vhd_sha256=$(sha256_of "${build_dir}/SHA256SUMS")
    echo "${vhd_sha256}" >"${out}/vhd.sha256"
    content_digest=$(<"${build_dir}/content-digest/DIGEST")
    if [[ ! "${content_digest}" =~ ^[0-9a-f]{64}$ ]]; then
      echo "::error::${build_dir}/content-digest/DIGEST doesn't hold a SHA-256 digest"
      exit 1
    fi
    echo "${content_digest}" >"${out}/content-digest"
    "${here}/../repro/runner-info.sh" "${build_dir}/runner.txt"
    cat "${build_dir}/runner.txt"
    tar -C "${build_dir}" --exclude="${build_name}.vhd" --exclude="packer-${image}" \
      -czf "${out}/evidence.tar.gz" .
    ls -l "${out}"
    ;;

  assets)
    [[ $# -eq 4 && -d "$1" ]] || usage
    pack=$(cd "$1" && pwd)
    image=$2
    version=$3
    dist=$4

    installed=$(<"${pack}/almalinux-version")
    [[ "${installed}" =~ ^[0-9]+\.[0-9]+$ ]] || {
      echo "::error::${pack}/almalinux-version doesn't hold an AlmaLinux version"
      exit 1
    }
    vhd_sha256=$(sha256_of "${pack}/vhd.sha256")
    zstd -d -q -f -o "${pack}/image.vhd" "${pack}/image.vhd.zst"
    read -r got _ < <(sha256sum "${pack}/image.vhd")
    if [[ "${got}" != "${vhd_sha256}" ]]; then
      echo "::error::${image}'s .vhd.zst doesn't decompress to the .vhd ${vhd_sha256}"
      exit 1
    fi

    name="${image}-${installed}-${version}"
    mkdir -p "${dist}"
    cp "${pack}/image.vhd.zst" "${dist}/${name}.vhd.zst"
    cp "${pack}/evidence.tar.gz" "${dist}/${name}.evidence.tar.gz"
    cp "${pack}/content-digest" "${dist}/${name}.content-digest"
    printf '%s  %s\n' "${vhd_sha256}" "${name}.vhd" >"${dist}/${name}.SHA256SUMS"
    (cd "${dist}" && sha256sum "${name}.vhd.zst" >>"${name}.SHA256SUMS")

    for f in "${dist}"/*; do
      if (($(stat -c %s "${f}") >= 2 * 1024 ** 3)); then
        echo "::error::${f##*/} exceeds GitHub's 2 GiB limit for release assets"
        exit 1
      fi
    done
    ls -l "${dist}"
    ;;

  *) usage ;;
esac
