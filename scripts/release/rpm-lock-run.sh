#!/bin/bash
# What the RPM lock workflows read about a lock run and a branch, and RPM lock
# push's commit, through the GitHub API: used by rpm-lock.yml's guard job and
# rpm-lock-push.yml's check and push jobs. Needs gh and jq (1.7 or later),
# with GH_TOKEN and GITHUB_REPOSITORY set (all but is-input).
#
# Usage:
#   rpm-lock-run.sh is-input <path>
#       Exit 0 if <path> is an RPM lock input: a change to it can change
#       which packages a build installs, so it needs a new lockfile. Exit 1
#       if not. The same list is rpm-lock.yml's on.pull_request.paths
#       (scripts/tests/test_lock_inputs.py checks that they agree).
#   rpm-lock-run.sh images <run>
#       Print the images RPM lock run <run> uploaded a lockfile for: the
#       <image> of each unexpired lock-<image> artifact, one per line.
#   rpm-lock-run.sh fetch <run> <image> <out>
#       Write the <image>.lock that run <run> uploaded (its artifact
#       lock-<image>, which must hold that one file and nothing else, of at
#       most 2 MiB) to <out>. Exit 10 if the run has no such artifact.
#   rpm-lock-run.sh inputs-changed <from> <to> [<run>]
#       Exit 0 if no commit after <from>, up to and including <to>, changed
#       an RPM lock input (a rename counts as both its names). Exit 10, with
#       the reason on stderr, if one did, or if <to> isn't simply <from> plus
#       at most 250 commits of fewer than 3000 files each. With <run> and
#       APP_SLUG set, the RPM lock App's own lock commits (see below) don't
#       count, unless one came from a lock run newer than <run>.
#   rpm-lock-run.sh plan <branch> <from> <run> <image>=<blob sha>...
#       What RPM lock push should do with <branch> as it is now, given the
#       lockfiles run <run> wrote at <from> (each image's git blob sha).
#       Prints "standdown" (something since <from> needs a newer lock run),
#       "uptodate" (the branch already has these lockfiles) or
#       "push <head sha>".
#   rpm-lock-run.sh push <branch> <from> <run> <run url> <dir> <image>=<blob sha>...
#       Commit <dir>/<image>.lock, each of which must be the blob named, to
#       <branch> as rpms/<image>.lock, while plan says push: blobs, a tree on
#       the head's, a commit with an RPM-Lock-Run: <run> trailer, then a
#       fast-forward-only ref update. If the branch moved meanwhile, the
#       update is refused and it plans again from the new head, up to four
#       times. Prints what it did.
#   rpm-lock-run.sh automerge <branch> <sha>
#       Turn GitHub's auto-merge (squash) back on for Renovate's open PR
#       from <branch>, if it's off and the PR's head is still <sha>, the
#       commit push just made. Renovate turns auto-merge on when it opens a
#       PR or pushes to an open one, but not when it reopens one it had
#       closed as "autoclosed" (its tryReuseAutoclosedPr), so a reopened RPM
#       PR would pass every check and then sit. Prints "on" (already on),
#       "moved" (the head isn't <sha>: a later push's run sees to it),
#       "notrenovate" (no open PR from <branch> by Renovate) or "enabled".
#       Needs a token that may write pull requests.
#
# Any other exit status is an error, such as a failed API call. Callers
# treat it as one, never as an answer.
#
# The RPM lock App's own commits: made by push through the Git Data API with
# the App's token, so GitHub signs them (committer web-flow) as the App's
# bot, <APP_SLUG>[bot]; they change only rpms/<image>.lock files, none
# renamed, and carry an RPM-Lock-Run: <run id> trailer. A commit that only
# claims to be one (an unsigned commit with the bot's email) counts like any
# other.
#
# rpm-lock-push.yml's push job runs this script while it holds the App's
# token, from main's commit (github.workflow_sha), never a branch's: keep it
# to bash, gh and jq, and review a change to it as a change to that job.
# rpm-lock.yml's guard runs the PR head's copy, which only ever decides
# whether that run builds.

# No -x: it would print every API response it assigns, compare's whole JSON
# included, and plan's stdout must stay one line.
set -euo pipefail

STANDDOWN=10

fail() {
  echo "::error::rpm-lock-run.sh: $*" >&2
  exit 2
}

# release/inputs.toml's image name rule (scripts/release/inputs.py
# IMAGE_NAME; scripts/tests/test_rpm_lock_push.py checks the copies).
image_re='^alma[0-9]+$'
# In jq, $ also matches before a final newline: \A and \z don't.
lock_path_jq='\Arpms/alma[0-9]+\.lock\z'
sha_re='^[0-9a-f]{40}$'
run_re='^[1-9][0-9]{0,17}$'
pair_re='^(alma[0-9]+)=([0-9a-f]{40})$'
max_lock=2097152

is_input() {
  case "$1" in
    .github/workflows/rpm-lock.yml | http/* | rpms/* | scripts/guest/cis-scan.sh | scripts/build/rpm-lock.py) return 0 ;;
    */*) return 1 ;;
    *.pkr.hcl) return 0 ;;
  esac
  return 1
}

check_pairs() {
  local pair
  [[ $# -gt 0 ]] || fail "no lockfiles"
  for pair in "$@"; do
    [[ "${pair}" =~ ${pair_re} ]] || fail "not <image>=<blob sha>: ${pair@Q}"
  done
}

check_branch() {
  # The branch goes into API paths, which decode %-escapes and drop anything
  # after #: only plain names, so that it can't address another ref.
  if [[ ! "$1" =~ ^[A-Za-z0-9_][A-Za-z0-9._-]*(/[A-Za-z0-9_][A-Za-z0-9._-]*)*$ || "$1" == *..* ]]; then
    fail "not a plain branch name: ${1@Q}"
  fi
}

images() {
  local run=$1 listed
  [[ "${run}" =~ ${run_re} ]] || fail "not a run id: ${run@Q}"
  # One page, 100 artifacts, is all of a lock run's (one per image). More
  # would be a run this didn't expect: fail rather than push some of them.
  listed="$(gh api "${repo}/actions/runs/${run}/artifacts?per_page=100")" \
    || fail "couldn't list run ${run}'s artifacts"
  jq -e '(.artifacts | length) == .total_count' <<<"${listed}" >/dev/null \
    || fail "run ${run} has more artifacts than one page lists"
  jq -r '.artifacts[] | select(.expired | not) | .name | select(test("\\Alock-alma[0-9]+\\z")) | ltrimstr("lock-")' <<<"${listed}"
}

fetch() {
  local run=$1 image=$2 out=$3 listed ids id size zip members
  [[ "${run}" =~ ${run_re} ]] || fail "not a run id: ${run@Q}"
  [[ "${image}" =~ ${image_re} ]] || fail "not an image name: ${image@Q}"
  listed="$(gh api "${repo}/actions/runs/${run}/artifacts?name=lock-${image}&per_page=100" \
    --jq '[.artifacts[] | select(.expired | not) | "\(.id) \(.size_in_bytes)"] | join("\n")')" \
    || fail "couldn't list run ${run}'s artifacts"
  mapfile -t ids <<<"${listed}"
  if [[ -z "${listed}" ]]; then
    echo "Run ${run} has no lockfile for ${image}" >&2
    exit "${STANDDOWN}"
  fi
  [[ ${#ids[@]} -eq 1 ]] || fail "run ${run} has more than one lock-${image} artifact"
  read -r id size <<<"${ids[0]}"
  # A zip of a lockfile of at most 2 MiB is smaller than that.
  [[ "${size}" =~ ^[0-9]+$ && "${size}" -le $((max_lock + 65536)) ]] || fail "lock-${image} is ${size@Q} bytes: too big"
  zip="$(mktemp)"
  gh api "${repo}/actions/artifacts/${id}/zip" >"${zip}" || fail "couldn't download lock-${image}"
  members="$(unzip -Z1 "${zip}")" || fail "lock-${image} isn't a zip"
  [[ "${members}" == "${image}.lock" ]] || fail "lock-${image} must hold exactly ${image}.lock; it holds: ${members//$'\n'/, }"
  # Extracted by name to stdout, so unzip creates no file of its own, and
  # cut one byte past the limit, which head may do by closing the pipe on
  # unzip: so the size, not the pipe's status, decides.
  unzip -p "${zip}" "${image}.lock" | head -c $((max_lock + 1)) >"${out}" || true
  rm -f "${zip}"
  [[ "$(wc -c <"${out}")" -le "${max_lock}" ]] || fail "${image}.lock is over 2 MiB"
}

inputs_changed() {
  local from=$1 to=$2 run=${3:-} bot="" compare commits sha author committer verified objs got n page message newer file
  [[ "${from}" =~ ${sha_re} && "${to}" =~ ${sha_re} ]] || fail "not commit shas: ${from@Q} ${to@Q}"
  if [[ -n "${run}" ]]; then
    [[ "${run}" =~ ${run_re} ]] || fail "not a run id: ${run@Q}"
    bot="${APP_SLUG:+${APP_SLUG}[bot]}"
  fi
  [[ "${from}" != "${to}" ]] || exit 0
  compare="$(gh api "${repo}/compare/${from}...${to}")" || fail "couldn't compare ${from}...${to}"
  if ! jq -e '.status == "ahead" and .total_commits <= 250' <<<"${compare}" >/dev/null; then
    echo "::notice::${to} isn't simply ${from} plus at most 250 commits." >&2
    exit "${STANDDOWN}"
  fi
  # A short list would read as fewer commits, so it's an error.
  jq -e '(.commits | length) == .total_commits' <<<"${compare}" >/dev/null || fail "compare listed fewer commits than it counted"
  commits="$(jq -r '.commits[] | "\(.sha) \(.author.login // "-") \(.committer.login // "-") \(.commit.verification.verified)"' <<<"${compare}")"
  objs="$(mktemp)"
  while read -r sha author committer verified; do
    # Every page of the commit's files, 100 at a time (the API's most),
    # each into a variable first, so that a failed call is an error
    # instead of reading as no files. GitHub lists at most 3000.
    : >"${objs}"
    for ((page = 1; ; page++)); do
      got="$(gh api "${repo}/commits/${sha}?per_page=100&page=${page}" --jq '[.files[] | {filename, previous_filename}]')" \
        || fail "couldn't read ${sha}'s files"
      n="$(jq length <<<"${got}")"
      jq -c '.[]' <<<"${got}" >>"${objs}"
      [[ ${n} -eq 100 ]] || break
      if [[ ${page} -ge 30 ]]; then
        echo "::notice::${sha} changes 3000 files or more; not reading further." >&2
        exit "${STANDDOWN}"
      fi
    done
    if [[ -n "${bot}" && "${author}" == "${bot}" && ("${committer}" == web-flow || "${committer}" == "${bot}") && "${verified}" == true ]] \
      && jq -se --arg re "${lock_path_jq}" 'length > 0 and all(.[]; (.filename | test($re)) and .previous_filename == null)' \
        "${objs}" >/dev/null; then
      message="$(jq -r --arg sha "${sha}" '.commits[] | select(.sha == $sha) | .commit.message' <<<"${compare}")"
      newer="$(sed -n 's/^RPM-Lock-Run: \([1-9][0-9]\{0,17\}\)$/\1/p' <<<"${message}" | tail -n1)"
      if [[ -n "${newer}" && "${newer}" -gt "${run}" ]]; then
        echo "::notice::${sha} has lockfiles from a newer RPM lock run (${newer})." >&2
        exit "${STANDDOWN}"
      fi
      continue
    fi
    while IFS= read -r -d '' file; do
      if is_input "${file}"; then
        echo "::notice::${sha} changes ${file@Q}, after ${from}." >&2
        exit "${STANDDOWN}"
      fi
    done < <(jq -j '.filename, "\u0000", (.previous_filename // empty | ., "\u0000")' "${objs}")
  done <<<"${commits}"
  exit 0
}

plan() {
  local branch=$1 from=$2 run=$3 head entries pair have rc
  shift 3
  check_branch "${branch}"
  [[ "${from}" =~ ${sha_re} ]] || fail "not a commit sha: ${from@Q}"
  [[ "${run}" =~ ${run_re} ]] || fail "not a run id: ${run@Q}"
  check_pairs "$@"
  head="$(gh api "${repo}/git/ref/heads/${branch}" --jq .object.sha)" || fail "couldn't read ${branch}'s head"
  rc=0
  # A process of its own, not the function: inputs_changed answers by
  # exiting, and inside || a function or subshell would run with errexit
  # off, so a failed call could read as an answer.
  "${BASH_SOURCE[0]}" inputs-changed "${from}" "${head}" "${run}" || rc=$?
  if [[ ${rc} -eq ${STANDDOWN} ]]; then
    echo "::notice::The RPM lock run for ${branch}'s newer commits writes its lockfiles." >&2
    echo standdown
    exit 0
  fi
  [[ ${rc} -eq 0 ]] || exit "${rc}"
  entries="$(gh api "${repo}/contents/rpms?ref=${head}")" || fail "couldn't list rpms/ at ${head}"
  for pair in "$@"; do
    [[ "${pair}" =~ ${pair_re} ]]
    have="$(jq -r --arg name "${BASH_REMATCH[1]}.lock" '.[] | select(.name == $name and .type == "file") | .sha' <<<"${entries}")"
    if [[ "${have}" != "${BASH_REMATCH[2]}" ]]; then
      echo "push ${head}"
      exit 0
    fi
  done
  echo uptodate
}

push() {
  local branch=$1 from=$2 run=$3 run_url=$4 dir=$5 attempt plan action head base_tree entries pair image want blob tree message commit out
  shift 5
  check_branch "${branch}"
  check_pairs "$@"
  for attempt in 1 2 3 4; do
    plan="$("${BASH_SOURCE[0]}" plan "${branch}" "${from}" "${run}" "$@")"
    read -r action head <<<"${plan}"
    if [[ "${action}" != push ]]; then
      echo "${action}"
      exit 0
    fi
    base_tree="$(gh api "${repo}/git/commits/${head}" --jq .tree.sha)" || fail "couldn't read ${head}"
    entries='[]'
    for pair in "$@"; do
      [[ "${pair}" =~ ${pair_re} ]]
      image="${BASH_REMATCH[1]}" want="${BASH_REMATCH[2]}"
      blob="$(jq -n --rawfile c "${dir}/${image}.lock" '{content: $c, encoding: "utf-8"}' \
        | gh api -X POST "${repo}/git/blobs" --input - --jq .sha)" || fail "couldn't create ${image}.lock's blob"
      # The commit holds exactly the checked bytes, whatever the JSON
      # round trip did to them.
      [[ "${blob}" == "${want}" ]] || fail "${image}.lock's blob is ${blob}, not the checked ${want}"
      entries="$(jq -c --arg path "rpms/${image}.lock" --arg sha "${blob}" '. + [{path: $path, mode: "100644", type: "blob", sha: $sha}]' <<<"${entries}")"
    done
    tree="$(jq -n --arg base "${base_tree}" --argjson tree "${entries}" '{base_tree: $base, tree: $tree}' \
      | gh api -X POST "${repo}/git/trees" --input - --jq .sha)" || fail "couldn't create the tree"
    message="$(printf 'Update the RPM lockfiles\n\nWritten by the RPM lock workflow: %s\n\nRPM-Lock-Run: %s\n' "${run_url}" "${run}")"
    commit="$(jq -n --arg m "${message}" --arg tree "${tree}" --arg parent "${head}" '{message: $m, tree: $tree, parents: [$parent]}' \
      | gh api -X POST "${repo}/git/commits" --input - --jq .sha)" || fail "couldn't create the commit"
    # Fast-forward only, which isn't compare-and-swap: a branch rewound to
    # an ancestor of head in these seconds would get the rewound commits
    # back. Only someone who can push to the branch can do that, and the
    # REST API has no compare-and-swap. Only a refused fast-forward (the
    # branch moved on) is worth planning again; anything else is an error.
    if out="$(gh api -X PATCH "${repo}/git/refs/heads/${branch}" -f sha="${commit}" -F force=false --silent 2>&1)"; then
      echo "Pushed ${commit} to ${branch}"
      exit 0
    fi
    # GitHub answers a refused fast-forward with a 422, "Update is not a
    # fast forward", which gh prints. That wording is GitHub's, not a
    # documented contract: if it changes, this fails rather than retries.
    if [[ "${out}" != *"not a fast forward"* && "${out}" != *"not a fast-forward"* ]]; then
      fail "the update of ${branch} was refused: ${out}"
    fi
    [[ ${attempt} -lt 4 ]] || break
    echo "${branch} moved on from ${head}; planning again." >&2
    sleep $((attempt * 5))
  done
  fail "${branch} kept moving; gave up after four tries"
}

automerge() {
  local branch=$1 sha=$2 pr
  check_branch "${branch}"
  [[ "${sha}" =~ ${sha_re} ]] || fail "not a commit sha: ${sha@Q}"
  pr="$(gh api "${repo}/pulls?state=open&head=${GITHUB_REPOSITORY%%/*}:${branch}&per_page=100" \
    --jq '[.[] | select(.user.login == "renovate[bot]" and .head.repo.full_name == .base.repo.full_name)]')" \
    || fail "couldn't list ${branch}'s PRs"
  case "$(jq length <<<"${pr}")" in
    0)
      echo notrenovate
      exit 0
      ;;
    1) ;;
    *) fail "more than one open PR from ${branch}" ;;
  esac
  if [[ "$(jq -r '.[0].head.sha' <<<"${pr}")" != "${sha}" ]]; then
    echo moved
    exit 0
  fi
  if [[ "$(jq -r '.[0].auto_merge != null' <<<"${pr}")" == true ]]; then
    echo on
    exit 0
  fi
  # expectedHeadOid: GitHub refuses if the head moved on since the check
  # above, so auto-merge is only ever turned on for the commit just pushed.
  # Every merge still waits for main's required checks.
  # shellcheck disable=SC2016 # GraphQL variables, not shell ones
  gh api graphql \
    -f query='mutation($id: ID!, $sha: GitObjectID!) { enablePullRequestAutoMerge(input: {pullRequestId: $id, mergeMethod: SQUASH, expectedHeadOid: $sha}) { clientMutationId } }' \
    -f id="$(jq -r '.[0].node_id' <<<"${pr}")" -f sha="${sha}" --silent \
    || fail "couldn't turn auto-merge on for PR #$(jq -r '.[0].number' <<<"${pr}")"
  echo "::notice::Turned auto-merge back on for PR #$(jq -r '.[0].number' <<<"${pr}")" >&2
  echo enabled
}

if [[ "${1:-}" != is-input ]]; then
  repo="repos/${GITHUB_REPOSITORY:?}"
fi

case "${1:-}" in
  is-input)
    [[ $# -eq 2 ]] || fail "usage: is-input <path>"
    is_input "$2"
    ;;
  images)
    [[ $# -eq 2 ]] || fail "usage: images <run>"
    images "$2"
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
  push)
    [[ $# -ge 7 ]] || fail "usage: push <branch> <from> <run> <run url> <dir> <image>=<blob sha>..."
    push "${@:2}"
    ;;
  automerge)
    [[ $# -eq 3 ]] || fail "usage: automerge <branch> <sha>"
    automerge "$2" "$3"
    ;;
  *) fail "usage: is-input | images | fetch | inputs-changed | plan | push | automerge" ;;
esac
