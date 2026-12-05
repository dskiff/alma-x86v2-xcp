#!/bin/bash
# What the RPM lock workflows read about a lock run and a branch, through the
# GitHub API: rpm-lock.yml's guard job, and rpm-lock-push.yml's plan and push
# jobs. Needs gh and jq, with GH_TOKEN and GITHUB_REPOSITORY set.
#
# Usage:
#   rpm-lock-run.sh is-input <path>
#       Exit 0 if <path> is an RPM lock input: a change to it can change
#       which packages a build installs, so it needs a new lockfile. Exit 1
#       if not. The same list is rpm-lock.yml's on.pull_request.paths
#       (scripts/tests/test_lock_inputs.py checks that they agree).
#   rpm-lock-run.sh fetch <run> <image> <out>
#       Write the <image>.lock that RPM lock run <run> uploaded (its artifact
#       lock-<image>, which must hold that one file and nothing else) to
#       <out>. Exit 10 if the run has no such artifact.
#   rpm-lock-run.sh inputs-changed <from> <to> [<run>]
#       Exit 0 if no commit after <from>, up to and including <to>, changed
#       an RPM lock input. Exit 10, with the reason on stderr, if one did,
#       or if <to> isn't simply <from> plus at most 250 commits of fewer
#       than 300 files each. With <run> and APP_SLUG set, the RPM lock App's
#       own lock commits (see below) don't count, unless one came from a
#       lock run newer than <run>.
#   rpm-lock-run.sh plan <branch> <from> <run> <image>=<blob sha>...
#       What RPM lock push should do with <branch> as it is now, given the
#       lockfiles run <run> wrote at <from> (each image's git blob sha).
#       Prints "standdown" (something since <from> needs a newer lock run),
#       "uptodate" (the branch already has these lockfiles) or
#       "push <head sha>".
#
# Any other exit status is an error, such as a failed API call. Callers
# treat it as one, never as an answer.
#
# The RPM lock App's own commits: made by RPM lock push through the Git Data
# API, so GitHub signs them (committer web-flow) as the App's bot,
# <APP_SLUG>[bot], and they change only rpms/<image>.lock files, with an
# RPM-Lock-Run: <run id> trailer. A commit that only claims to be one (an
# unsigned commit with the bot's email) counts like any other.
#
# rpm-lock-push.yml's push job runs this script while it holds the App's
# token, from main's commit (github.workflow_sha), never a branch's: keep it
# to bash, gh and jq, and review a change to it as a change to that job.

# No -x: it would print every API response it assigns, compare's whole
# JSON included, and the plan's stdout must stay one line.
set -euo pipefail

STANDDOWN=10

fail() {
  echo "::error::rpm-lock-run.sh: $*" >&2
  exit 2
}

repo="repos/${GITHUB_REPOSITORY:?}"
image_re='^[a-z0-9]+$'
sha_re='^[0-9a-f]{40}$'
run_re='^[0-9]{1,20}$'

is_input() {
  case "$1" in
    .github/workflows/rpm-lock.yml | http/* | rpms/* | scripts/guest/cis-scan.sh | scripts/build/rpm-lock.py) return 0 ;;
    */*) return 1 ;;
    *.pkr.hcl) return 0 ;;
  esac
  return 1
}

fetch() {
  local run=$1 image=$2 out=$3 ids zip members
  [[ "${run}" =~ ${run_re} ]] || fail "not a run id: ${run@Q}"
  [[ "${image}" =~ ${image_re} ]] || fail "not an image name: ${image@Q}"
  ids="$(gh api "${repo}/actions/runs/${run}/artifacts?name=lock-${image}&per_page=100" \
    --jq '[.artifacts[] | select(.expired | not) | .id] | join(" ")')" || fail "couldn't list run ${run}'s artifacts"
  read -ra ids <<<"${ids}"
  if [[ ${#ids[@]} -eq 0 ]]; then
    echo "Run ${run} has no lockfile for ${image}" >&2
    exit "${STANDDOWN}"
  fi
  [[ ${#ids[@]} -eq 1 ]] || fail "run ${run} has more than one lock-${image} artifact"
  zip="$(mktemp)"
  gh api "${repo}/actions/artifacts/${ids[0]}/zip" >"${zip}" || fail "couldn't download lock-${image}"
  members="$(unzip -Z1 "${zip}")" || fail "lock-${image} isn't a zip"
  [[ "${members}" == "${image}.lock" ]] || fail "lock-${image} must hold exactly ${image}.lock; it holds: ${members//$'\n'/, }"
  # Extracted by name to stdout, so unzip creates no file of its own; one
  # byte over rpm-lock.py validate's limit, so that it fails there.
  unzip -p "${zip}" "${image}.lock" | head -c 2097153 >"${out}"
  rm -f "${zip}"
}

inputs_changed() {
  local from=$1 to=$2 run=${3:-} bot="" compare commits sha author committer verified files message newer file
  [[ "${from}" =~ ${sha_re} && "${to}" =~ ${sha_re} ]] || fail "not commit shas: ${from@Q} ${to@Q}"
  if [[ -n "${run}" ]]; then
    [[ "${run}" =~ ${run_re} ]] || fail "not a run id: ${run@Q}"
    bot="${APP_SLUG:+${APP_SLUG}[bot]}"
  fi
  [[ "${from}" != "${to}" ]] || exit 0
  compare="$(gh api "${repo}/compare/${from}...${to}")" || fail "couldn't compare ${from}...${to}"
  if [[ "$(jq -r .status <<<"${compare}")" != ahead || "$(jq -r .total_commits <<<"${compare}")" -gt 250 ]]; then
    echo "::notice::${to} isn't simply ${from} plus at most 250 commits." >&2
    exit "${STANDDOWN}"
  fi
  # Each commit's files are fetched into a variable first, so that a failed
  # call is an error instead of reading as no files.
  commits="$(jq -r '.commits[] | "\(.sha) \(.author.login // "-") \(.committer.login // "-") \(.commit.verification.verified)"' <<<"${compare}")"
  while read -r sha author committer verified; do
    files="$(gh api "${repo}/commits/${sha}?per_page=300" --jq '[.files[].filename]')" || fail "couldn't read ${sha}'s files"
    if [[ "$(jq length <<<"${files}")" -ge 300 ]]; then
      echo "::notice::${sha} changes 300 files or more; not reading further." >&2
      exit "${STANDDOWN}"
    fi
    if [[ -n "${bot}" && "${author}" == "${bot}" && ("${committer}" == web-flow || "${committer}" == "${bot}") && "${verified}" == true ]] \
      && jq -e 'length > 0 and all(.[]; test("^rpms/[a-z0-9]+\\.lock$"))' <<<"${files}" >/dev/null; then
      message="$(jq -r --arg sha "${sha}" '.commits[] | select(.sha == $sha) | .commit.message' <<<"${compare}")"
      newer="$(sed -n 's/^RPM-Lock-Run: \([0-9]\{1,20\}\)$/\1/p' <<<"${message}" | tail -n1)"
      if [[ -n "${newer}" && "${newer}" -gt "${run}" ]]; then
        echo "::notice::${sha} has lockfiles from a newer RPM lock run (${newer})." >&2
        exit "${STANDDOWN}"
      fi
      continue
    fi
    while read -r file; do
      if is_input "${file}"; then
        echo "::notice::${sha} changes ${file}, after ${from}." >&2
        exit "${STANDDOWN}"
      fi
    done < <(jq -r '.[]' <<<"${files}")
  done <<<"${commits}"
  exit 0
}

plan() {
  local branch=$1 from=$2 run=$3 head entries pair image blob have rc
  shift 3
  # The branch goes into API paths, which decode %-escapes and drop anything
  # after #: only plain names, so that it can't address another ref.
  if [[ ! "${branch}" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$ || "${branch}" == *..* ]]; then
    fail "not a plain branch name: ${branch@Q}"
  fi
  [[ $# -gt 0 ]] || fail "no lockfiles"
  head="$(gh api "${repo}/git/ref/heads/${branch}" --jq .object.sha)" || fail "couldn't read ${branch}'s head"
  rc=0
  "$0" inputs-changed "${from}" "${head}" "${run}" || rc=$?
  if [[ ${rc} -eq ${STANDDOWN} ]]; then
    echo "::notice::The RPM lock run for ${branch}'s newer commits writes its lockfiles." >&2
    echo standdown
    exit 0
  fi
  [[ ${rc} -eq 0 ]] || exit "${rc}"
  entries="$(gh api "${repo}/contents/rpms?ref=${head}")" || fail "couldn't list rpms/ at ${head}"
  for pair in "$@"; do
    image="${pair%%=*}" blob="${pair#*=}"
    [[ "${image}" =~ ${image_re} && "${blob}" =~ ${sha_re} ]] || fail "not <image>=<blob sha>: ${pair@Q}"
    have="$(jq -r --arg name "${image}.lock" '.[] | select(.name == $name and .type == "file") | .sha' <<<"${entries}")"
    if [[ "${have}" != "${blob}" ]]; then
      echo "push ${head}"
      exit 0
    fi
  done
  echo uptodate
}

case "${1:-}" in
  is-input)
    [[ $# -eq 2 ]] || fail "usage: is-input <path>"
    is_input "$2"
    ;;
  fetch)
    [[ $# -eq 4 ]] || fail "usage: fetch <run> <image> <out>"
    fetch "$2" "$3" "$4"
    ;;
  inputs-changed)
    [[ $# -eq 3 || $# -eq 4 ]] || fail "usage: inputs-changed <from> <to> [<run>]"
    inputs_changed "$2" "$3" "${4:-}"
    ;;
  plan)
    [[ $# -ge 5 ]] || fail "usage: plan <branch> <from> <run> <image>=<blob sha>..."
    plan "${@:2}"
    ;;
  *) fail "usage: is-input | fetch | inputs-changed | plan" ;;
esac
