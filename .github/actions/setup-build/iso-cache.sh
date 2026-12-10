#!/bin/bash
# The boot ISO cache setup-build keeps with actions/cache. Without it, every
# build downloads its image's boot ISO from repo.almalinux.org again: about a
# minute on a good run, and five on a bad one, on every build of every
# workflow. It also lets a release tag still rebuild for a while after
# AlmaLinux moves its ISO to vault.almalinux.org.
#
# The ISO goes where Packer's own download cache keeps it, under the name
# Packer gives it (the SHA-1 of the template's iso_checksum string, plus
# .iso), so Packer finds it there and downloads nothing. Packer checks a
# cached ISO against iso_checksum before it uses it, as it does a download,
# so the cache is only ever a faster way to get the same bytes. If a Packer
# release names its cache files differently, Packer just downloads the ISO
# again, as it did before this cache.
#
# This script comes from the workflow's commit, not the checkout being
# built, and only reads the checkout's template.
#
#   iso-cache.sh key <image>
#       Write the actions/cache key and path to $GITHUB_OUTPUT. When the
#       template's ISO can't be read (no single iso_url with an
#       iso_checksum = "sha256:..." right after it), write skip=true
#       instead, and Packer downloads the ISO itself.
#   iso-cache.sh fill <image>
#       Unless the restored file is the ISO, download it and check it
#       against iso_checksum. complete=true in $GITHUB_OUTPUT when the file
#       is the ISO; a failed download is a warning here, since Packer then
#       downloads the ISO itself and fails the build if it can't.
#
# Run from the checkout being built.
set -eux -o pipefail

usage() {
  echo "usage: $0 key|fill <image>" >&2
  exit 2
}
[[ $# -eq 2 ]] || usage
cmd="$1"
image="$2"
template="${image}.pkr.hcl"
[[ -f "${template}" ]] || {
  echo "::error::No ${template} in this checkout"
  exit 1
}

# "<iso_url> <sha256>", or nothing unless the template has exactly one ISO in
# the form Renovate and verify-iso.sh keep it: iso_url, then iso_checksum on
# the next line.
iso() {
  local line url="" found=""
  while IFS= read -r line; do
    if [[ -n "${url}" ]]; then
      [[ "${line}" =~ ^[[:space:]]*iso_checksum[[:space:]]*=[[:space:]]*\"sha256:([0-9a-f]{64})\"[[:space:]]*$ ]] || return 0
      [[ -z "${found}" ]] || return 0
      found="${url} ${BASH_REMATCH[1]}"
      url=""
    elif [[ "${line}" =~ ^[[:space:]]*iso_url[[:space:]]*=[[:space:]]*\"(https://[^\"]+)\"[[:space:]]*$ ]]; then
      url=${BASH_REMATCH[1]}
    fi
  done <"${template}"
  [[ -z "${url}" ]] || return 0
  echo "${found}"
}

read -r url sha256 <<<"$(iso)" || true
if [[ -z "${url:-}" ]]; then
  if [[ "${cmd}" == key ]]; then
    echo "::warning::Couldn't read ${template}'s ISO; Packer downloads it without the cache"
    echo "skip=true" >>"${GITHUB_OUTPUT}"
    exit 0
  fi
  echo "::error::Couldn't read ${template}'s ISO"
  exit 1
fi

# Packer's cache directory, as Packer works it out on Linux, and the name it
# gives the ISO there.
cache_dir="${PACKER_CACHE_DIR:-${XDG_CACHE_HOME:-${HOME}/.cache}/packer}"
name="$(printf '%s' "sha256:${sha256}" | sha1sum | cut -c1-40).iso"
path="${cache_dir}/${name}"

case "${cmd}" in
  key)
    {
      # v1 is the cache layout; bump it if Packer's file name changes.
      echo "key=iso-v1-${sha256}"
      echo "path=${path}"
    } >>"${GITHUB_OUTPUT}"
    echo "ISO cache key: iso-v1-${sha256} (${url})"
    ;;

  fill)
    mkdir -p "${cache_dir}"
    if [[ -f "${path}" ]] && echo "${sha256}  ${path}" | sha256sum -c --status -; then
      echo "ISO cache: ${url##*/} restored"
      echo "complete=true" >>"${GITHUB_OUTPUT}"
      exit 0
    fi
    rm -f "${path}" "${path}.part"
    complete=false
    if curl -fsSL --retry 3 -o "${path}.part" "${url}" &&
      echo "${sha256}  ${path}.part" | sha256sum -c -; then
      mv "${path}.part" "${path}"
      complete=true
    else
      echo "::warning::Couldn't download ${url}; Packer downloads it itself, and the ISO cache won't be saved"
      rm -f "${path}.part"
    fi
    echo "complete=${complete}" >>"${GITHUB_OUTPUT}"
    ;;

  *)
    usage
    ;;
esac
