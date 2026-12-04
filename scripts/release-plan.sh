#!/bin/bash
# Decide whether this run of the release workflow releases, and why.
# Usage: release-plan.sh < published-releases
#
# stdin: one line per published, non-pre-release release, "<tag> <published_at>"
# (as GitHub gives it). Any order; tags outside the v0.<YYYYMMDD>.<patch>
# scheme are ignored. The latest of them is the base every release is
# compared against.
#
# Environment:
#   RELEASE_EVENT   the workflow's event: workflow_dispatch, or the caller's
#                   event when the Release check calls it
#   RELEASE_REF     the ref it runs on, such as refs/heads/main
#   RELEASE_REASON  the reason given for a manual run
#   CHECK_REASONS   the Release check's reasons, one per line: set only when
#                   the Release check calls the workflow
#   CHECK_BASE      the latest release when the Release check decided
#   RELEASE_TODAY   YYYYMMDD to plan for (default: today, UTC), for testing
#   GITHUB_OUTPUT   where the result goes (default: stdout)
#
# There are two ways to release:
#   - The Release check (release-check.yml) found that main's images differ
#     from the latest release, through explained changes, or was approved by
#     hand. It releases only if the latest release is still the one it
#     compared against (CHECK_BASE): otherwise another release landed in
#     between, and the next check decides again rather than release twice.
#   - A manual run of the Release workflow, such as for a pre-release. From
#     a branch other than main, it makes a pre-release.
#
# The commit being released must descend from the base. A re-run keeps its
# run's commit but plans again for today, so re-running an old run would
# otherwise release old code under today's version. That fails a manual run;
# for the Release check it means a later release already covers the commit.
#
# Output: release, prerelease (true/false), date (YYYYMMDD), base (a tag, or
# empty) and reasons (one per line). Needs the base's tag in the local clone.

set -eux -o pipefail

cd "$(dirname "$0")/.."

event=${RELEASE_EVENT:-}
ref=${RELEASE_REF:-}
check_reasons=${CHECK_REASONS:-}
check_base=${CHECK_BASE:-}
today=${RELEASE_TODAY:-$(date -u +%Y%m%d)}
out=${GITHUB_OUTPUT:-/dev/stdout}

if [[ ! "${today}" =~ ^[1-9][0-9]{7}$ ]]; then
  echo "ERROR: RELEASE_TODAY must be YYYYMMDD, not '${today}'" >&2
  exit 2
fi

# The latest published release in this scheme.
base_line=$(grep -E '^v0\.[1-9][0-9]{7}\.(0|[1-9][0-9]*)( |$)' | sort -t. -k2,2n -k3,3n | tail -n 1 || true)
base=${base_line%% *}

reasons=""
stale=""
add_reason() {
  reasons+="${reasons:+$'\n'}$1"
}

prerelease=false
if [[ -n "${check_reasons}" ]]; then
  if [[ "${ref}" != refs/heads/main ]]; then
    echo "ERROR: the Release check releases only from main, not ${ref}" >&2
    exit 1
  fi
  if [[ "${base}" != "${check_base}" ]]; then
    stale="the Release check compared against ${check_base:-no release}, but the latest release is now ${base:-none}; the next check decides again"
  else
    while IFS= read -r line; do
      line=$(printf '%s' "${line}" | tr '\r\t' '  ' | sed -E 's/^ +//; s/ +$//')
      if [[ -n "${line}" ]]; then
        add_reason "${line}"
      fi
    done <<<"${check_reasons}"
  fi
elif [[ "${event}" == workflow_dispatch ]]; then
  # One line, whatever was typed: it goes into the release notes.
  reason=$(printf '%s' "${RELEASE_REASON:-}" | tr '\r\n\t' '   ' | sed -E 's/^ +//; s/ +$//')
  if [[ "${ref}" != refs/heads/main ]]; then
    prerelease=true
    reason="${reason:-no reason given} (pre-release from ${ref#refs/*/})"
  fi
  add_reason "Manual: ${reason:-no reason given}"
else
  echo "ERROR: the Release workflow runs by hand or from the Release check, not on '${event}'" >&2
  exit 1
fi

# A pre-release is for testing a branch: it needn't descend from the base.
if [[ "${prerelease}" == false && -n "${base}" && -z "${stale}" ]]; then
  if ! git rev-parse -q --verify "refs/tags/${base}^{commit}" >/dev/null; then
    echo "ERROR: the latest release's tag, ${base}, isn't in this clone (fetch it with its history)" >&2
    exit 1
  elif ! git merge-base --is-ancestor "refs/tags/${base}^{commit}" HEAD; then
    head=$(git rev-parse --short HEAD)
    if [[ -z "${check_reasons}" ]]; then
      echo "ERROR: this run's commit, ${head}, doesn't descend from the latest release, ${base}." >&2
      echo "A re-run of an old run would release old code under today's version; start a new run instead." >&2
      exit 1
    fi
    stale="this run's commit, ${head}, is older than the latest release, ${base}, which covers it"
  fi
fi

if [[ -n "${stale}" ]]; then
  reasons=""
fi
release=false
if [[ -n "${reasons}" ]]; then
  release=true
fi

{
  echo "Base: ${base:-none}."
  if [[ -n "${stale}" ]]; then
    echo "Nothing to release: ${stale}."
  elif [[ "${release}" == true ]]; then
    echo "Releasing (pre-release: ${prerelease}):"
    while IFS= read -r line; do
      echo "  - ${line}"
    done <<<"${reasons}"
  else
    echo "Nothing to release."
  fi
} >&2

# A random delimiter, so a reason can't end the value early.
delimiter="EOF_$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')"
{
  echo "release=${release}"
  echo "prerelease=${prerelease}"
  echo "date=${today}"
  echo "base=${base}"
  echo "reasons<<${delimiter}"
  if [[ -n "${reasons}" ]]; then
    echo "${reasons}"
  fi
  echo "${delimiter}"
} >>"${out}"
