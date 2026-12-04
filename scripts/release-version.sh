#!/bin/bash
# The release tag scheme: what a release tag looks like, and the next one.
#
# Usage:
#   release-version.sh <YYYYMMDD> <true|false (pre-release)> < taken-tags
#   release-version.sh check <tag>
#   release-version.sh latest < lines
#
# The first prints the next release version for a UTC date, given the tags
# already taken. check says whether tag is a release's tag: it prints
# "full <date> <patch>" for v0.<date>.<patch>, or "pre <date> <patch> <n>"
# for a pre-release's pre/v0.<date>.<patch>-pre.<n>; anything else exits 1.
# latest prints the latest full release's tag among the first words of its
# input's lines (nothing when there's none). The modes are told apart by
# their first argument: check and latest can't be dates.
#
# This file owns the pattern. The scripts and workflows call check or latest
# rather than keep their own copy, except where they can't run it; those
# copies are checked against this file by scripts/tests/test_release_version.py:
#   - scripts/release-ledger.py RELEASE_TAG (Python: validates ledger entries)
#   - common.pkr.hcl, variable "release" (Packer's own validation, of a
#     version: the tag less pre/)
#
# Versions are SemVer: v0.<date>.<patch>. The major is the scheme's version, so
# a later scheme starts at v1 and sorts above every tag of this one. The patch
# counts that day's releases:
#
#   - It's one more than the highest patch already tagged that day, not a count,
#     so a release that failed or was deleted never has its number reused.
#   - A pre-release doesn't use a patch. It's a pre-release of the next one,
#     v0.<date>.<patch>-pre.<n>, which SemVer sorts before the release that
#     later takes that patch.
#
# Pass every tag that exists, including those of failed attempts: the release
# workflow creates the tag before the draft, so tags are the reservations. A
# name that can't be created anyway (GitHub keeps a deleted immutable release's
# tag name from being reused, but no longer lists it) is the caller's to skip:
# add it to the input and ask again.

set -eux -o pipefail

# Numeric parts never have leading zeros (SemVer forbids them).
num='(0|[1-9][0-9]*)'
date_re='[1-9][0-9]{7}'

full_tag_re="^v0\\.(${date_re})\\.${num}\$"
pre_tag_re="^pre/v0\\.(${date_re})\\.${num}-pre\\.${num}\$"

if [[ $# -eq 2 && "$1" == check ]]; then
  tag=$2
  if [[ "${tag}" =~ ${full_tag_re} ]]; then
    echo "full ${BASH_REMATCH[1]} ${BASH_REMATCH[2]}"
  elif [[ "${tag}" =~ ${pre_tag_re} ]]; then
    echo "pre ${BASH_REMATCH[1]} ${BASH_REMATCH[2]} ${BASH_REMATCH[3]}"
  else
    echo "'${tag}' isn't a release tag (v0.YYYYMMDD.N, or pre/v0.YYYYMMDD.N-pre.M)" >&2
    exit 1
  fi
  exit 0
fi

if [[ $# -eq 1 && "$1" == latest ]]; then
  # Traced line by line, the list would flood the log.
  { set +x; } 2>/dev/null
  latest=""
  latest_date=0
  latest_patch=-1
  while read -r tag _; do
    if [[ "${tag}" =~ ${full_tag_re} ]] \
      && ((BASH_REMATCH[1] > latest_date || (BASH_REMATCH[1] == latest_date && BASH_REMATCH[2] > latest_patch))); then
      latest=${tag}
      latest_date=${BASH_REMATCH[1]}
      latest_patch=${BASH_REMATCH[2]}
    fi
  done
  set -x
  echo "${latest}"
  exit 0
fi

if [[ $# -ne 2 || ! "$1" =~ ^${date_re}$ || ! "$2" =~ ^(true|false)$ ]]; then
  echo "Usage: $0 <YYYYMMDD> <true|false> < taken-tags" >&2
  echo "       $0 check <tag>" >&2
  echo "       $0 latest < lines" >&2
  exit 2
fi
date=$1
prerelease=$2

full_re="^v0\\.${date}\\.${num}\$"

tags=$(cat)

patch=-1
while IFS= read -r tag; do
  if [[ "${tag}" =~ ${full_re} ]] && ((BASH_REMATCH[1] > patch)); then
    patch=${BASH_REMATCH[1]}
  fi
done <<<"${tags}"
patch=$((patch + 1))

if [[ "${prerelease}" == false ]]; then
  echo "v0.${date}.${patch}"
  exit 0
fi

pre=-1
pre_re="^v0\\.${date}\\.${patch}-pre\\.${num}\$"
while IFS= read -r tag; do
  if [[ "${tag}" =~ ${pre_re} ]] && ((BASH_REMATCH[1] > pre)); then
    pre=${BASH_REMATCH[1]}
  fi
done <<<"${tags}"
echo "v0.${date}.${patch}-pre.$((pre + 1))"
