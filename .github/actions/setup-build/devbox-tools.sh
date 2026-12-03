#!/bin/bash
# The host tools devbox.json pins, for CI: the same builds `devbox shell` uses.
#
#   devbox-tools.sh version <devbox.json> <package>
#       Print the version devbox.json pins <package> to, or nothing (and exit
#       1) when it doesn't list <package>. Reads both of devbox.json's forms:
#       a list of "name@version", or an object of name to version or to
#       {"version": ..., "platforms": [...]}.
#
#   devbox-tools.sh install <dir> <package>...
#       Fetch each <package> at the store paths <dir>/devbox.lock records for
#       this host's system, from the NixOS binary cache, and add their bin/
#       directories to $GITHUB_PATH. Needs Nix (nix-store on PATH, or in
#       ~/.nix-profile/bin). Every package must be pinned in <dir>/devbox.json,
#       with a lock entry for that version: Renovate bumps both together.
#
# devbox.lock names each package's build by its Nix store path (a hash of
# everything that went into it), and Nix only accepts a substitute signed by
# the cache's key, so a pinned tool is the same bytes on every runner and
# every day, until a reviewed PR changes the pin. Devbox itself isn't needed:
# it would only resolve the same store paths from the same lockfile.

set -eu -o pipefail

usage() {
  echo "Usage: $0 version <devbox.json> <package> | install <dir> <package>..." >&2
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

cmd=${1:-}
case "${cmd}" in
  version)
    [[ $# -eq 3 ]] || usage
    v=$(pinned_version "$2" "$3")
    [[ -n "${v}" ]] || exit 1
    echo "${v}"
    ;;

  install)
    [[ $# -ge 3 ]] || usage
    dir=$2
    shift 2
    system=$(nix_system)
    nix_store=$(command -v nix-store || echo "${HOME}/.nix-profile/bin/nix-store")
    paths=()
    bins=()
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
        paths+=("${out}")
        bins+=("${out}/bin")
        echo "${pkg}@${version}: ${out}"
      done
    done

    # One call, so Nix downloads them in parallel.
    "${nix_store}" --realise "${paths[@]}" >/dev/null

    for bin in "${bins[@]}"; do
      if [[ -d "${bin}" ]]; then
        echo "${bin}" >>"${GITHUB_PATH}"
      fi
    done
    ;;

  *) usage ;;
esac
