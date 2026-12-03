#!/bin/bash
# Find or create the draft release this run of the release workflow builds into,
# and output its tag.
# Usage: release-draft.sh
#
# Environment:
#   GH_REPO            the repository
#   GH_TOKEN           a token that can write its releases: the workflow's
#   TAG_TOKEN          the token that creates the tag: the release App's for a
#                      full release (a ruleset keeps creating any tag but a
#                      pre/ one to it), the workflow's for a pre-release. Used
#                      for that one call and nothing else.
#   DATE               the plan's YYYYMMDD
#   PRERELEASE         true or false
#   SHA                the commit to tag
#   BASE               the latest full release when the plan ran, or empty
#   RUN_URL            this workflow run's URL, the same for every attempt
#   GITHUB_OUTPUT      where tag=<tag> and version=<version> go (default:
#                      stdout)
#
# A full release's tag is its version, v0.<date>.<patch>. A pre-release's is
# pre/ and its version, pre/v0.<date>.<patch>-pre.<n>, which the workflow's
# token may create: the ruleset that keeps creating tags to the release App
# leaves pre/ ones out. The version names the assets and goes into the build
# evidence either way.
#
# Until the publish job replaces them, a draft's notes are "Building in <run
# URL>". That marks the drafts this workflow made, and which run made each:
#   - This run's own draft, from an earlier attempt ("Re-run all jobs", or a
#     re-run of a failed draft job), is reused, so the re-run finishes it, as
#     long as its tag is one this run could have made (this date, this kind
#     of release), it is a pre-release exactly when this run makes one, and
#     its tag still points at SHA. Anything else fails the run: any workflow
#     token can write a release's notes, so the marker alone proves nothing.
#   - Another run's draft is left over from a run that failed. Release runs
#     never overlap (see release.yml's concurrency), so it's deleted, by its
#     ID, with whatever images it holds. Its tag stays: that version stays
#     used.
#
# Otherwise this tags SHA with the next version (release-version.sh), which
# reserves it, and creates the draft. When either fails it tries the next
# version, a few times: GitHub won't reuse the tag name of a deleted immutable
# release, no longer lists it, and may refuse it at either step. A tag whose
# draft couldn't be created stays: a ruleset keeps every tag from being
# deleted, so that version stays used too.
#
# A new full release also needs the latest release to still be the plan's
# BASE. "Re-run failed jobs" reuses the plan, so without this, retrying an old
# run after a newer release would release the older commit under a higher
# version, past the plan's check that the commit descends from the base.

set -eu -o pipefail

# xtrace prints expanded words and assignments, so the tokens are checked
# before it's on, and the call that uses TAG_TOKEN turns it off: the job log
# would otherwise hide them by masking alone.
if [[ -z "${GH_TOKEN:-}" || -z "${TAG_TOKEN:-}" ]]; then
  echo "::error::GH_TOKEN and TAG_TOKEN must both be set" >&2
  exit 1
fi
set -x

cd "$(dirname "$0")/.."

: "${GH_REPO:?}" "${DATE:?}" "${PRERELEASE:?}" "${SHA:?}" "${RUN_URL:?}"
if [[ ! "${DATE}" =~ ^[1-9][0-9]{7}$ || ! "${PRERELEASE}" =~ ^(true|false)$ ]]; then
  echo "::error::DATE (${DATE}) or PRERELEASE (${PRERELEASE}) isn't what the plan outputs"
  exit 1
fi
base=${BASE:-}
out=${GITHUB_OUTPUT:-/dev/stdout}
marker="Building in ${RUN_URL}"

# Outputs a tag and its version.
emit() {
  echo "tag=$1" >>"${out}"
  echo "version=${1#pre/}" >>"${out}"
}

# The tags this run could make: the plan's date, and its kind of release.
num='(0|[1-9][0-9]*)'
if [[ "${PRERELEASE}" == true ]]; then
  ours="^pre/v0\\.${DATE}\\.${num}-pre\\.${num}\$"
else
  ours="^v0\\.${DATE}\\.${num}\$"
fi

# IDs, tags, pre-release flags and notes of the drafts this workflow made:
# their notes are exactly the marker, so a hand-written draft is never
# touched. A draft is deleted by its ID: by its tag, gh would pick a
# published release on the same tag over the draft.
drafts=$(gh api --paginate "repos/${GH_REPO}/releases?per_page=100" \
  --jq '.[] | select(.draft and ((.body // "") | test("^Building in https://\\S+/actions/runs/[0-9]+$"))) | [.id, .tag_name, .prerelease, .body] | @tsv')

own=()
own_pre=()
while IFS=$'\t' read -r id tag pre body; do
  [[ -n "${id}" ]] || continue
  if [[ "${body}" == "${marker}" ]]; then
    own+=("${tag}")
    own_pre+=("${pre}")
  else
    echo "Deleting the draft ${tag} (release ${id}), left by a failed run (${body#Building in }); its tag stays"
    gh api --method DELETE "repos/${GH_REPO}/releases/${id}" </dev/null
  fi
done <<<"${drafts}"

if ((${#own[@]} > 1)); then
  echo "::error::This run has more than one draft (${own[*]}); delete the extra ones by hand"
  exit 1
fi
if ((${#own[@]} == 1)); then
  tag=${own[0]}
  if [[ ! "${tag}" =~ ${ours} || "${own_pre[0]}" != "${PRERELEASE}" ]]; then
    echo "::error::A draft marked as this run's, on ${tag} (pre-release: ${own_pre[0]}), isn't one this run could have made; delete it and start a new run"
    exit 1
  fi
  # Publishing a draft whose tag is gone would tag whatever its target is now.
  if ! points=$(gh api "repos/${GH_REPO}/git/ref/tags/${tag}" --jq .object.sha); then
    echo "::error::This run's draft ${tag} has no tag; delete the draft and start a new run"
    exit 1
  fi
  if [[ "${points}" != "${SHA}" ]]; then
    echo "::error::This run's draft ${tag} is tagged at ${points}, not ${SHA}"
    exit 1
  fi
  echo "Reusing this run's draft ${tag}"
  emit "${tag}"
  exit 0
fi

if [[ "${PRERELEASE}" == false ]]; then
  latest=$(gh api --paginate "repos/${GH_REPO}/releases?per_page=100" \
    --jq '.[] | select((.draft or .prerelease) | not) | .tag_name' |
    { grep -E '^v0\.[1-9][0-9]{7}\.(0|[1-9][0-9]*)$' || true; } | sort -t. -k2,2n -k3,3n | tail -n 1)
  if [[ "${latest}" != "${base}" ]]; then
    echo "::error::${latest} was published after this run planned against ${base:-no release}; start a new run rather than re-running this one"
    exit 1
  fi
fi

# Whether this run's draft for a tag exists. Fails the script if that can't
# be told.
draft_exists() {
  local found
  if ! found=$(gh api --paginate "repos/${GH_REPO}/releases?per_page=100" \
    --jq ".[] | select(.draft and .tag_name == \"$1\" and .body == \"${marker}\") | .tag_name"); then
    echo "::error::Couldn't check whether the draft for $1 was created"
    exit 1
  fi
  [[ -n "${found}" ]]
}

flags=(--draft --verify-tag --target "${SHA}" --notes "${marker}")
prefix=
if [[ "${PRERELEASE}" == true ]]; then
  flags+=(--prerelease)
  prefix=pre/
fi

# Versions taken that day, full releases' and pre-releases'. A failed
# listing fails the script, rather than number against half the tags.
taken=$(
  for ns in "" pre/; do
    gh api --paginate "repos/${GH_REPO}/git/matching-refs/tags/${ns}v0.${DATE}." \
      --jq ".[].ref | ltrimstr(\"refs/tags/${ns}\")" || exit 1
  done
)
for _ in 1 2 3; do
  version=$(scripts/release-version.sh "${DATE}" "${PRERELEASE}" <<<"${taken}")
  taken+=$'\n'"${version}"
  tag="${prefix}${version}"

  echo "Creating the tag ${tag} at ${SHA} with TAG_TOKEN"
  { set +x; } 2>/dev/null
  status=0
  GH_TOKEN="${TAG_TOKEN}" gh api --method POST "repos/${GH_REPO}/git/refs" \
    -f "ref=refs/tags/${tag}" -f "sha=${SHA}" >/dev/null || status=$?
  set -x
  if ((status != 0)); then
    echo "::warning::Couldn't create the tag ${tag}; trying the next version"
    continue
  fi
  echo "Tagged ${SHA} as ${tag}"

  # A tag made a moment ago may not be visible to the releases API yet.
  for delay in 0 5 15; do
    sleep "${delay}"
    if gh release create "${tag}" --title "${version}" "${flags[@]}"; then
      emit "${tag}"
      exit 0
    fi
    if draft_exists "${tag}"; then
      echo "The draft for ${tag} was created despite the error"
      emit "${tag}"
      exit 0
    fi
  done
  echo "::warning::Couldn't create a release for ${tag}; its tag stays, trying the next version"
done

echo "::error::Couldn't create a draft release for ${DATE}"
exit 1
