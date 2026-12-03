#!/bin/bash
# Mint an installation token for a GitHub App, scoped to this repository's
# contents, and write it (masked) to $GITHUB_OUTPUT as token=<token>.
# Usage: app-token.sh
#
# Environment:
#   APP_CLIENT_ID    the App's Client ID
#   APP_PRIVATE_KEY  the App's private key (PEM)
#   GITHUB_REPOSITORY, GITHUB_API_URL, GITHUB_OUTPUT  set by Actions
#
# The token is an RS256 JWT signed with the App's key, exchanged for an
# installation token with only contents: write on this one repository. The
# key goes to openssl through a pipe and never touches the disk; it's checked
# first, so a wrong secret fails with a message that says so. Revoke the
# token when done: DELETE /installation/token with it.
#
# Used for the release App (see "reproducible builds" in README.md), whose
# token may write tags and the image-digests branch, which rulesets protect
# from everyone else. Only jobs in the release environment, which main alone
# may use, have its key.

set -euo pipefail

: "${APP_CLIENT_ID:?}" "${GITHUB_REPOSITORY:?}" "${GITHUB_OUTPUT:?}"
if [[ -z "${APP_PRIVATE_KEY:-}" ]]; then
  echo "::error::The App's private key isn't set" >&2
  exit 1
fi
api_url=${GITHUB_API_URL:-https://api.github.com}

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

api() { curl -fsS -H "Authorization: Bearer ${jwt}" -H "Accept: application/vnd.github+json" -H "X-GitHub-Api-Version: 2022-11-28" "$@"; }
installation=$(api "${api_url}/repos/${GITHUB_REPOSITORY}/installation" | jq -r .id)
token=$(api -X POST "${api_url}/app/installations/${installation}/access_tokens" \
  -d "$(jq -cn --arg repo "${GITHUB_REPOSITORY#*/}" '{repositories: [$repo], permissions: {contents: "write"}}')" | jq -r .token)
if [[ -z "${token}" || "${token}" == null ]]; then
  echo "::error::Couldn't get an installation token for the App" >&2
  exit 1
fi
echo "::add-mask::${token}"
echo "token=${token}" >>"${GITHUB_OUTPUT}"
