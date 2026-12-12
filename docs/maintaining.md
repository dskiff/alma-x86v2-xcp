# Maintaining

How CI, lockfiles and releases work day to day is in [AGENTS.md](../AGENTS.md).
This covers the rest.

## adding an image

Images are named `alma<major>` (such as `alma11`); the major version is read
from the name. One PR adds:

- `<image>.pkr.hcl`, copied from the nearest image. Update the names, ISO URL
  and checksum, output directory and SCAP datastream.
- `http/<image>.ks.pkrtpl`, its kickstart.
- `rpms/<image>.repos`, its repositories. Not a lockfile: CI writes that.
- The image in `release/inputs.toml`'s `images`.
- For a new major release, its signing key in `keys/`, its fingerprint in
  `verify-iso.sh`, and a row in the README's package sources table.

Reproducible fails at first because there's no lockfile. RPM lock builds the
image, RPM lock push commits `rpms/<image>.lock`, and Reproducible then runs
on that commit. Once merged, the next Release check releases it as new.

To make the lockfile by hand: `RPM_LOCK=0 ./build.sh <image>`, then
`python3 scripts/build/rpm-lock.py lock <image>` with the build's
`build-evidence/packages.txt` and `build-only-packages.txt`.

## one-time setup

Two GitHub Apps write to the repo: the **RPM lock App** pushes lockfile
commits to Renovate's branches, and the **release App** creates release tags
and appends to the `image-digests` ledger. Keep them separate: the RPM lock
App handles data from PR branches.

Create each environment, limited to `main`, before merging a workflow that
names it. A job naming a missing environment creates it unrestricted.

1. **Rulesets.** Turn on immutable releases, and add:
   - Tags: restrict creating any tag except `pre/*` (bypass: release App);
     block updating and deleting all tags (no bypass).
   - `image-digests`: restrict creating and updating (bypass: release App);
     block deleting and force-pushing (no bypass).
   - `renovate/*`: restrict updating (bypass: RPM lock App).
   - `main`: require **CI**, **Reproducible** and **Automerge scope**, and
     require branches to be up to date.
2. **Apps.** For each: no webhook, no events, "Only on this account",
   installed on this repo only, with **Contents: Read and write**. The RPM
   lock App also needs **Pull requests: Read and write**, to turn auto-merge
   back on for a Renovate RPM PR that Renovate reopened without it (see RPM
   lock push's "Keep auto-merge on"). Never grant **Workflows**. Each
   bypasses only the rulesets above.
3. **Environments.** Deployment branches: only `main`.
   - `rpm-lock`: secret `RPM_LOCK_APP_PRIVATE_KEY`; variables
     `RPM_LOCK_APP_CLIENT_ID` and `RPM_LOCK_APP_SLUG`.
   - `release`: secret `RELEASE_APP_PRIVATE_KEY`; variable
     `RELEASE_APP_CLIENT_ID`.
4. If an Actions policy limits who can trigger workflows, allow the RPM lock
   App's bot (`<slug>[bot]`), as for Renovate.

No workflow may start on tags or on `image-digests`. The release App's pushes
start workflows, so an `on: push` without a `branches` filter would run on
every release.

## known gaps

- **Draft releases.** Rulesets don't cover releases, so any branch's workflow
  can replace a draft's assets before it's published.
- **Old commits.** Anyone with write access can re-run an old run on `main`,
  which runs that commit's scripts with the App keys.
- **Other branches.** The RPM lock App can write any branch no ruleset covers.
  Its key can also turn on auto-merge for any PR; the workflow only does so
  for Renovate's own PR from `renovate/rpm-repositories`, at the commit it
  just pushed, and main's required checks still gate the merge.
  Automerge scope only checks Renovate's branches, and any lockfile still has
  to use the branch's `rpms/<image>.repos`.
- **`pre/` tags.** Any branch can create them and no one can delete them.
- **CI's package cache.** Old packages that upstream has dropped survive only
  in the Actions cache, which evicts entries after 7 days unused.
