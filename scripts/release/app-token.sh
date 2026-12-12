#!/bin/bash
# Mint an installation token for a GitHub App, scoped to this repository's
# contents (or to APP_PERMISSIONS), and write it (masked) to $GITHUB_OUTPUT as token=<token>; or
# revoke one.
# Usage: app-token.sh           mint
#        app-token.sh revoke    revoke $TOKEN; only warns if that fails
#
# Environment:
#   APP_CLIENT_ID    the App's Client ID (mint)
#   APP_PRIVATE_KEY  the App's private key, PEM (mint)
#   APP_SLUG         optional: fail unless the key is this App's (mint)
#   APP_PERMISSIONS  optional: the token's permissions, a JSON object;
#                    default {"contents":"write"} (mint)
#   TOKEN            the token to revoke (revoke)
#   GITHUB_REPOSITORY, GITHUB_API_URL, GITHUB_OUTPUT  set by Actions
#
# The token is an RS256 JWT signed with the App's key, exchanged for an
# installation token with only contents: write (or APP_PERMISSIONS) on this
# one repository. The
# key goes to openssl through a pipe and never touches the disk; it's checked
# first, so a wrong secret fails with a message that says so. The JWT and
# the token reach curl through a pipe too, never on a command line, where
# other processes could read them. Revoke the token when done.
#
# Used for two Apps, each key a secret of an environment that only main may
# use:
# - the release App (see "one-time setup" in docs/maintaining.md), whose token
#   may write tags and the image-digests branch, which rulesets protect from
#   everyone else;
# - the RPM lock App (see "package sources"), whose token may update
#   Renovate's branches, whose RPM PRs merge themselves. RPM lock push runs
#   this file from main's commit (github.workflow_sha), with APP_SLUG set.
# Both keys pass through this file: review a change to it as a change to
# both Apps' jobs.

# No -x: xtrace would print the key's PEM, the JWT and the token as it
# expands them, with only the Actions log's masking between them and the log.
set -euo pipefail

api_url=${GITHUB_API_URL:-https://api.github.com}

# curl, with a timeout and retries on transient failures (timeouts, 429,
# 5xx). -f keeps a failed attempt's body out of the output, so a retry
# can't garble it. $1 is the bearer credential, which curl reads from a
# pipe; printf is a builtin, so it's on no command line.
call() {
  local credential=$1
  shift
  curl -fsS --max-time 30 --retry 3 --retry-connrefused \
    -H @<(printf 'Authorization: Bearer %s\n' "${credential}") \
    -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28" \
    "$@"
}

if [[ "${1:-}" == revoke ]]; then
  : "${TOKEN:?}"
  if ! call "${TOKEN}" -X DELETE "${api_url}/installation/token"; then
    echo "::warning::Couldn't revoke the App's token; it expires within the hour"
  fi
  exit 0
fi

: "${APP_CLIENT_ID:?}" "${GITHUB_REPOSITORY:?}" "${GITHUB_OUTPUT:?}"
if [[ -z "${APP_PRIVATE_KEY:-}" ]]; then
  echo "::error::The App's private key isn't set" >&2
  exit 1
fi

b64url() { openssl base64 -A | tr '+/' '-_' | tr -d '='; }
# Carriage returns from a pasted PEM are dropped.
key() { printf '%s\n' "${APP_PRIVATE_KEY}" | tr -d '\r'; }
if ! openssl pkey -in <(key) -noout 2>/dev/null; then
  echo "::error::The App's private key isn't a PEM private key; paste the whole .pem the App's settings downloaded, BEGIN and END lines included." >&2
  exit 1
fi
now=$(date +%s)
header=$(printf '{"alg":"RS256","typ":"JWT"}' | b64url)
payload=$(jq -cn --arg iss "${APP_CLIENT_ID}" --argjson now "${now}" '{iat: ($now - 60), exp: ($now + 540), iss: $iss}' | b64url)
signature=$(printf '%s.%s' "${header}" "${payload}" | openssl dgst -sha256 -sign <(key) -binary | b64url)
jwt="${header}.${payload}.${signature}"

# The RPM lock workflows recognise the App's own commits by its bot's name,
# so a key that's another App's would make every later push stand down.
if [[ -n "${APP_SLUG:-}" ]]; then
  if ! slug=$(call "${jwt}" "${api_url}/app" | jq -er .slug); then
    echo "::error::Couldn't read the App this key belongs to. A 401 above means the key isn't the App's whose Client ID is ${APP_CLIENT_ID}." >&2
    exit 1
  fi
  if [[ "${slug}" != "${APP_SLUG}" ]]; then
    echo "::error::The App's slug is ${slug}, not ${APP_SLUG}: the key and the slug are different Apps'." >&2
    exit 1
  fi
fi

if ! installation=$(call "${jwt}" "${api_url}/repos/${GITHUB_REPOSITORY}/installation" | jq -er .id); then
  echo "::error::Couldn't find the App's installation on ${GITHUB_REPOSITORY}. A 404 above means the App isn't installed on it, or the Client ID is another App's." >&2
  exit 1
fi
permissions=${APP_PERMISSIONS:-'{"contents":"write"}'}
if ! jq -e 'type == "object" and length > 0 and all(.[]; . == "read" or . == "write")' <<<"${permissions}" >/dev/null 2>&1; then
  echo "::error::APP_PERMISSIONS isn't a JSON object of read/write permissions: ${permissions}" >&2
  exit 1
fi
body=$(jq -cn --arg repo "${GITHUB_REPOSITORY#*/}" --argjson permissions "${permissions}" '{repositories: [$repo], permissions: $permissions}')
if ! token=$(call "${jwt}" -X POST "${api_url}/app/installations/${installation}/access_tokens" -d "${body}" | jq -er .token); then
  echo "::error::Couldn't get an installation token for the App. A 422 above means it lacks one of ${permissions} on ${GITHUB_REPOSITORY}." >&2
  exit 1
fi
echo "::add-mask::${token}"
echo "token=${token}" >>"${GITHUB_OUTPUT}"
