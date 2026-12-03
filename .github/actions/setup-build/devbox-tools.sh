#!/bin/bash
# The host tools devbox.json pins, for CI: the same builds `devbox shell` uses.
#
#   devbox-tools.sh version <devbox.json> <package>
#       Print the version devbox.json pins <package> to, or nothing (and exit
#       1) when it doesn't list <package>. Reads both of devbox.json's forms:
#       a list of "name@version", or an object of name to version or to
#       {"version": ..., "platforms": [...]}.
#
#   devbox-tools.sh paths <dir> <package>...
#       Print the store paths <dir>/devbox.lock records for each <package>,
#       at the version <dir>/devbox.json pins, for this host's system: the
#       outputs devbox installs. Every package must be pinned in
#       <dir>/devbox.json, with a lock entry for that version: Renovate bumps
#       both together.
#
#   devbox-tools.sh install <dir> <cache dir> <package>...
#       Fetch those store paths and add their bin/ directories to
#       $GITHUB_PATH. Nix tries <cache dir> first, a binary cache that
#       `save` wrote (the Actions cache restores it), then the NixOS binary
#       cache. Needs Nix (nix-store on PATH, or in ~/.nix-profile/bin).
#
#   devbox-tools.sh save <dir> <cache dir> <package>...
#       Replace <cache dir>'s binary cache with those store paths and
#       everything they need, from the local store, after install. Leaves
#       other files in <cache dir> (the Nix tarball) alone.
#
# devbox.lock names each package's build by its Nix store path (a hash of
# everything that went into it), and Nix only accepts a substitute signed by
# the cache's key, so a pinned tool is the same bytes on every runner and
# every day, until a reviewed PR changes the pin. Devbox itself isn't needed:
# it would only resolve the same store paths from the same lockfile.

set -eu -o pipefail

usage() {
  echo "Usage: $0 version <devbox.json> <package> | paths <dir> <package>..." >&2
  echo "       $0 install|save <dir> <cache dir> <package>..." >&2
  exit 2
}

# The version devbox.json pins <package> to; empty when it isn't listed.
pinned_version() { # <devbox.json> <package>
  jq -r --arg name "$2" '
    .packages
    | if type == "array" then
        (map(select(startswith($name + "@")) | ltrimstr($name + "@")) | first // "")
      else
        (.[$name] // "" | if type == "object" then .version // "" else . end)
      end' "$1"
}

nix_system() {
  case "$(uname -m)-$(uname -s)" in
    x86_64-Linux) echo x86_64-linux ;;
    aarch64-Linux) echo aarch64-linux ;;
    *)
      echo "ERROR: no devbox.lock system for $(uname -m) $(uname -s)" >&2
      exit 1
      ;;
  esac
}

# Nix's own commands: on PATH, or where the single-user installer puts them.
nix_cmd() { # <command>
  command -v "$1" || echo "${HOME}/.nix-profile/bin/$1"
}

# Every store path devbox.lock pins for <package>... (see paths, above).
lock_paths() { # <dir> <package>...
  local dir=$1 system pkg version out
  local -a outs
  shift
  system=$(nix_system)
  for pkg in "$@"; do
    version=$(pinned_version "${dir}/devbox.json" "${pkg}")
    if [[ -z "${version}" ]]; then
      echo "ERROR: ${dir}/devbox.json doesn't pin ${pkg}" >&2
      exit 1
    fi
    # The outputs devbox installs (the package's outputsToInstall).
    mapfile -t outs < <(jq -r --arg key "${pkg}@${version}" --arg system "${system}" '
      .packages[$key].systems[$system].outputs // [] | .[] | select(.default) | .path' "${dir}/devbox.lock")
    if [[ ${#outs[@]} -eq 0 ]]; then
      echo "ERROR: ${dir}/devbox.lock has no ${system} build of ${pkg}@${version}; run devbox install" >&2
      exit 1
    fi
    for out in "${outs[@]}"; do
      if [[ ! "${out}" =~ ^/nix/store/[0-9a-z]{32}-[^/]+$ ]]; then
        echo "ERROR: ${dir}/devbox.lock gives ${pkg}@${version} the store path '${out}'" >&2
        exit 1
      fi
      echo "${out}"
    done
  done
}

cmd=${1:-}
case "${cmd}" in
  version)
    [[ $# -eq 3 ]] || usage
    v=$(pinned_version "$2" "$3")
    [[ -n "${v}" ]] || exit 1
    echo "${v}"
    ;;

  paths)
    [[ $# -ge 3 ]] || usage
    lock_paths "$2" "${@:3}"
    ;;

  install)
    [[ $# -ge 4 ]] || usage
    cache=$3
    listed=$(lock_paths "$2" "${@:4}")
    mapfile -t paths <<<"${listed}"
    printf '%s\n' "${paths[@]}"
    # A binary cache keeps each path's signature from the NixOS cache, and
    # Nix still requires one by that cache's key: a tampered entry is
    # refused, and Nix falls back to the NixOS cache for what it lacks.
    substituters=()
    if [[ -f "${cache}/nix-cache-info" ]]; then
      substituters=(--option extra-substituters "file://${cache}?priority=10")
    fi
    # One call, so Nix downloads them in parallel.
    "$(nix_cmd nix-store)" "${substituters[@]}" --realise "${paths[@]}" >/dev/null
    for out in "${paths[@]}"; do
      if [[ -d "${out}/bin" ]]; then
        echo "${out}/bin" >>"${GITHUB_PATH}"
      fi
    done
    ;;

  save)
    [[ $# -ge 4 ]] || usage
    cache=$3
    listed=$(lock_paths "$2" "${@:4}")
    mapfile -t paths <<<"${listed}"
    # Only what these need, so an entry doesn't grow with every bump.
    rm -rf "${cache:?}/nar" "${cache}"/*.narinfo "${cache}/nix-cache-info" "${cache}/log" "${cache}/realisations"
    # zstd -12 on every core: about 600 MB, in under a minute.
    "$(nix_cmd nix)" --extra-experimental-features nix-command \
      copy --to "file://${cache}?compression=zstd&compression-level=12&parallel-compression=true" "${paths[@]}"
    du -sh "${cache}"
    ;;

  *) usage ;;
esac
