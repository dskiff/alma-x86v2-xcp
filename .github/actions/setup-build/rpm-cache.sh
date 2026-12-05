#!/usr/bin/env bash
# The RPM cache setup-build keeps with actions/cache, so a release tag still
# builds after upstream deletes its locked packages (EPEL keeps only the latest
# build of each package; AlmaLinux moves old ones to vault at point releases).
#
# The cache is rpm-lock.py's own download cache ($RPM_CACHE): files named by
# their SHA-256, so it can hold any lockfile's packages and a file's name says
# what it must contain. This script comes from the workflow's
# commit, not the checkout being built, and only reads the checkout's
# lockfile.
#
#   rpm-cache.sh key <cache dir> <image>
#       Write the actions/cache key, restore prefix and path to $GITHUB_OUTPUT,
#       and RPM_CACHE to $GITHUB_ENV. Without a lockfile (a new image's
#       first, which RPM lock's unlocked build writes), write skip=true
#       instead: there's nothing to cache. A locked build then fails in
#       rpm-lock.py fetch, which says the lockfile is missing.
#   rpm-cache.sh fill <cache dir> <image>
#       Drop every cached file the lockfile doesn't list or whose content
#       doesn't match its name, then download what's missing with the
#       checkout's rpm-lock.py fetch. complete=true in $GITHUB_OUTPUT when
#       every locked file is now cached; a failed download is a warning
#       here, since the build's own fetch reports it where it fails the job.
#
# Run from the checkout being built.
set -eux -o pipefail

usage() {
  echo "usage: $0 key|fill <cache dir> <image>" >&2
  exit 2
}
[[ $# -eq 3 ]] || usage
cmd="$1"
cache="$2"
image="$3"
if [[ ! -f "rpms/${image}.lock" ]]; then
  if [[ "${cmd}" == key ]]; then
    echo "::notice::No rpms/${image}.lock yet (a new image's first lock): not using the RPM cache"
    echo "skip=true" >>"${GITHUB_OUTPUT}"
    exit 0
  fi
  echo "::error::No rpms/${image}.lock in this checkout"
  exit 1
fi

# The SHA-256 of every file the lockfile locks (rpm and comps lines), sorted
# and unique. Repository revision lines don't change what's fetched, so they
# aren't in it.
digests() {
  awk '$1 == "rpm" || $1 == "comps" { print $4 }' "rpms/${image}.lock" | sort -u
}

case "${cmd}" in
  key)
    # Keyed by what the lockfile fetches, not its bytes: a revision-only
    # bump reuses the entry. The prefix restores the newest entry for the
    # same image, so a lock bump downloads only the packages that changed.
    # v1 is the cache layout; bump it if rpm-lock.py's layout changes.
    prefix="rpms-v1-${image}-"
    sum="$(digests | sha256sum | cut -d' ' -f1)"
    {
      echo "key=${prefix}${sum}"
      echo "restore-prefix=${prefix}"
      echo "path=${cache}"
    } >>"${GITHUB_OUTPUT}"
    echo "RPM_CACHE=${cache}" >>"${GITHUB_ENV}"
    echo "RPM cache key: ${prefix}${sum} ($(digests | wc -l) files)"
    ;;

  fill)
    mkdir -p "${cache}"
    declare -A want=()
    set +x
    while read -r digest; do
      want["${digest}"]=1
    done < <(digests)
    set -x

    # A restored entry may be an older lockfile's (the restore prefix), so
    # prune it to this one's files: the saved entry then holds exactly what
    # this lockfile needs. Checking every file's content makes the cache
    # only ever a faster way to get the same bytes.
    kept=0
    dropped=0
    set +x # one line per file
    while IFS= read -r -d '' file; do
      name="$(basename "${file}")"
      if [[ -n "${want[${name}]:-}" ]] && [[ "$(sha256sum "${file}" | cut -d' ' -f1)" == "${name}" ]]; then
        kept=$((kept + 1))
      else
        rm -f "${file}"
        dropped=$((dropped + 1))
      fi
    done < <(find "${cache}" -type f -print0)
    set -x
    find "${cache}" -mindepth 1 -type d -empty -delete
    echo "RPM cache: ${kept} of ${#want[@]} locked files restored, ${dropped} others dropped"

    complete=true
    out="$(mktemp -d)"
    # The checkout's own rpm-lock.py, wherever its tree keeps it: releases
    # tagged before the scripts moved into directories (v0.20261204.3 and
    # earlier) have it at scripts/rpm-lock.py, and rebuild.yml still
    # rebuilds them.
    rpm_lock=scripts/build/rpm-lock.py
    if [[ ! -f "${rpm_lock}" ]]; then
      rpm_lock=scripts/rpm-lock.py
    fi
    # A stale lockfile (a Renovate bump, before RPM lock rewrites it) is
    # still cached: RPM lock's run on it mostly locks the same packages.
    if ! RPM_LOCK_ALLOW_STALE=1 RPM_CACHE="${cache}" python3 "${rpm_lock}" fetch "${image}" "${out}/${image}"; then
      echo "::warning::Couldn't fetch every package rpms/${image}.lock locks; the RPM cache won't be saved"
      complete=false
    fi
    rm -rf "${out}"
    echo "complete=${complete}" >>"${GITHUB_OUTPUT}"
    ;;

  *)
    usage
    ;;
esac
