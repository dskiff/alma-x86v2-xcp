# alma-x86v2-xcp

AlmaLinux cloud-init images for XCP-ng on x86_64_v2 hardware. Their intent is to be small, reproducible, and to make an effort to follow best practices.

## should I use this?

Probably not. I made these for a homelab use case.
However, they may be useful as a reference for your own builds.

This repo is licensed under MIT, though, and the resulting image is licensed under the appropriate linux kernel and AlmaLinux distro licenses.

## build

```bash
# Build a specific image
./build.sh alma9
./build.sh alma10

# Build all images (in parallel)
./build.sh
```

| Variable | Default | |
|---|---|---|
| `PKR_VAR_accelerator` | `tcg` | QEMU accelerator. `tcg` emulates the CPU in software, the only way macOS can run x86 guests. On an x86 Linux host, `kvm` is far faster |
| `PKR_VAR_cpus` | `8` | vCPUs |
| `PKR_VAR_memory` | `8192` | MiB |
| `RPM_LOCK` | `1` | `0` installs from the floating repositories instead of the lockfiles; see [package sources](#package-sources) |

```bash
PKR_VAR_accelerator=kvm ./build.sh alma9   # on an x86 Linux host with /dev/kvm
```

Every CI workflow that builds an image does it through
`scripts/repro/ci-build.sh`: KVM, every vCPU, 4 GiB, and a watcher that
copies the installer's console into the job log and stops the build at once
if the install fails.

Build inside `devbox shell` (or with direnv, through `.envrc`): it gives
Packer, QEMU and, on Linux, xfsprogs and LVM at the versions `devbox.json`
pins. CI fetches the very same builds of QEMU, xfsprogs and LVM, the Nix store
paths `devbox.lock` records (`.github/actions/setup-build/devbox-tools.sh`),
rather than the runner's Ubuntu packages, so a new version reaches the images
only through a Renovate PR. It keeps them, and the Nix release that fetches
them, in the GitHub Actions cache; each path is still checked against
cache.nixos.org's signature. Packer is HashiCorp's release of the pinned
version.

Each build writes `output/alma_<major>_<commit>_<timestamp>/`, Follow the
install with `tail -f output/<build>/serial.log`.

## accounts

The only login is `ansible`, with passwordless sudo. The image gives it no SSH
keys and no password: install keys on first boot with cloud-init. `ansible` is
cloud-init's default user, in place of the stock `almalinux` or `cloud-user`,
so keys from the VM's metadata and top-level `ssh_authorized_keys` go to it:

```yaml
#cloud-config
ssh_authorized_keys:
  - ssh-ed25519 AAAA...
```

Naming `ansible` in a `users` list works too. But a `users` list replaces the
default user: unless it includes `default`, keys from metadata or top-level
`ssh_authorized_keys` go to no one.

SSH takes keys only, and only from members of the `localssh` group, so other
users you create need `groups: localssh`. They also get the CIS scan's password
aging, even with no password: about a year after cloud-init creates one, SSH
logins as it fail with "Password change required but no TTY available".
`ansible` is exempt. To exempt another user, add to user-data:

```yaml
runcmd:
  - chage -M -1 -I -1 alice
```

## first boot

cloud-init reads its configuration only from a local seed disk: a NoCloud disk
labelled `cidata`, which is what Xen Orchestra attaches for a VM's cloud config,
or a ConfigDrive (`config-2`). It doesn't probe cloud metadata services.

The image is hardened with the CIS Server Level 1 profile at build time (the
scan report ships in the build evidence). The scan uses only the SCAP content of
the locked `scap-security-guide` package and fetches no remote content. The
packages its remediations would install are in the kickstarts already, so they
come from the lockfile too. The profile leaves out one rule,
`service_systemd-journal-upload_enabled`: journal upload needs a log server,
which each VM's own configuration has to name (`scripts/cis-scan.sh`). `oscap_results.txt` lists each rule's result, and a
rule that ends in `error` fails the build. The scanner and the SCAP content
are removed once the scan is done (`scripts/remove-scan-tools.sh`), so the
image doesn't ship them: to scan a VM again, install `openscap-scanner` and
`scap-security-guide` on it. Security updates install
automatically through `dnf-automatic`, without rebooting. The image ships
without an AIDE database: run `aide --init` on each VM once it is configured.

Logs go to the systemd journal only, kept on disk in `/var/log/journal`: the
CIS profile configures journald, and the image has no rsyslog, so there's no
`/var/log/messages`. Read them with `journalctl`.

The image writes nothing to a serial port: the kernel's only console is
`tty0`, GRUB uses the VGA console, and no login prompt runs on `ttyS0`. On
XCP-ng a serial console delays boot by seconds per vCPU. The build fails if a
serial console ends up in the image, and the boot test fails if a clone
writes to one. The build VM itself does use a serial console, for
`serial.log`: `scripts/seal.sh` removes it as the last step.

## package sources

Each image installs exactly the packages its lockfile lists, `rpms/<image>.lock`:
each RPM's path and SHA-256, from the repositories in `rpms/<image>.repos`.
`build.sh` downloads them (cached in `~/.cache/alma-x86v2-xcp/rpms`), checks
each digest, and serves the installer a repository of only those packages, so
a build installs the same packages whatever the upstream repositories hold by
then. The lockfile lists every package the build installs, the CIS scan's
tools included, which the build removes again before sealing the image. The
build evidence lists the image's packages in `packages.txt`, and the ones the
build removed in `build-only-packages.txt`.

Renovate opens a PR when a repository's metadata changes. On that PR, the RPM
lock workflow (`.github/workflows/rpm-lock.yml`) builds each image from the
floating repositories (`RPM_LOCK=0 ./build.sh`), writes the packages it
installed into the lockfile (`scripts/rpm-lock.py lock`), and pushes the
lockfile to the PR. Reproducibility then builds each image twice from the
new lockfile, on the lock commit, so a lockfile that doesn't build fails
there. Merging that PR is what moves the images to newer packages. The
workflow also runs on a PR that changes what a build installs (the templates,
the kickstarts or the CIS scan), so a new package lands in the lockfile with
the change that needs it. That list of inputs is written three times (the
workflow's path filter, its guard job, and the push workflow below), and
`scripts/tests/test_lock_inputs.py` fails if the copies differ. Every locked
build checks that it installed exactly its lockfile's packages, whatever
installed them (`scripts/rpm-lock.py check` on both lists, run by
`scripts/finalize.sh`).

The lockfile commit is made by a second workflow,
`.github/workflows/rpm-lock-push.yml`, as a GitHub App rather than with the
workflow's own token: the commit becomes the PR's head, and its checks (CI,
Reproducibility) only count toward the merge if the push starts them as a
normal `pull_request` run. A push with `GITHUB_TOKEN` starts them only once
someone approves them, and runs started by `workflow_dispatch` aren't the PR's
checks. The push workflow runs on `workflow_run`, so always as it is on
`main`; the App's key is a secret of an environment that only `main` may use,
so a workflow added or changed on a branch can't read it. It reads the
branch and the lockfiles only through the API, checks the lockfiles' format
and that their repositories are the branch's `rpms/<image>.repos`, and
commits through the API, so GitHub signs the commit as the App's bot. A lock
commit, like any push, dismisses the PR's approvals. On the lock commit, RPM
lock skips its builds only if the head's lockfiles are byte for byte the
named lock run's, for the same inputs; a lock that covered only some images
builds again, so the failed image shows on the PR.

Each lockfile ends with a seal: the SHA-256 of the rest of the file, written
by `scripts/rpm-lock.py lock`. Renovate's bump changes only the repository
revisions, so it breaks the seal, and the lockfile is stale until RPM lock
rewrites it. The Reproducibility check fails a head with a stale lockfile at
once, without building (`scripts/rpm-lock.py sealed`): RPM lock's commit is
about to replace it, and the builds run in full on that commit. A locked
build refuses a stale lockfile too.

Setting the App up, once, in this order (the environment must exist, limited
to `main`, before the workflow that names it is merged: a job naming a
missing environment creates it, unrestricted):

1. Protect what the App's token could otherwise write to. Contents: write
   reaches every ref a ruleset doesn't cover, so besides `main`'s, add these
   rulesets, and turn on immutable releases:
   - Tags: one that restricts creating any tag but `pre/*`, whose bypass
     actor is the release App (under reproducible builds), and one that
     blocks updating and deleting every tag, `pre/*` included, with no
     bypass actor.
   - `image-digests`: one that restricts creating and updating the branch,
     whose bypass actor is the release App, and one that blocks deleting and
     force-pushing it, with no bypass actor.
   - `renovate/*`: one that restricts updating Renovate's branches, with
     this App among its bypass actors, since it pushes the lockfile commits
     there. That is the one ruleset this App bypasses.

   Creating and updating can be bypassed; deleting, force-pushing and moving
   a tag can't, by anyone. That split is what keeps a leaked release App
   token from moving a release's tag or rewriting the ledger: it can only
   add to them.
2. In Settings → Environments, create an environment named `rpm-lock`, with
   Deployment branches set to "Selected branches" and only `main` allowed.
3. Create a GitHub App (Settings → Developer settings → GitHub Apps → New):
   no webhook, no events, "Only on this account", and one repository
   permission, **Contents: Read and write** (Metadata: Read comes with it).
   Never grant it **Workflows**: without it, its token can't put a workflow
   file on any ref. Install it on this repository only. Add it to no
   ruleset's bypass list but the `renovate/*` one (step 1).
4. Generate a private key for it. In the `rpm-lock` environment, add the
   PEM as the secret `RPM_LOCK_APP_PRIVATE_KEY` and the App's Client ID as
   the variable `RPM_LOCK_APP_CLIENT_ID`, and the App's slug (the last part
   of its public page's URL) as the variable `RPM_LOCK_APP_SLUG`.
5. If an Actions policy limits who can trigger workflows, add the App's bot
   (`<slug>[bot]`) to its allowed actors, as for Renovate.

Upstream keeps old packages only for a while: AlmaLinux moves them to
vault.almalinux.org at each point release, and EPEL drops a package's old
version soon after an update. A lockfile that old no longer builds until
Renovate's next PR updates it, except in CI: the build setup
(`.github/actions/setup-build`) keeps each lockfile's packages in the GitHub
Actions cache, keyed by their digests, so a release tag still rebuilds there
while its entry lasts. GitHub evicts an entry after 7 days unused, or the least
recently used once the repository's cache passes 10 GB (about 270 MB per image
and lockfile), so a tag that hasn't been built for a week may not be cached.

| Image | Packages from |
|---|---|
| `alma9` | AlmaLinux 9 and Fedora's EPEL 9 |
| `alma10` | AlmaLinux 10 (x86_64_v2) and AlmaLinux's x86_64_v2 rebuild of EPEL 10 (`almalinux-epel/10z`) |

Fedora's EPEL 10 is built for x86_64_v3, so `alma10` uses AlmaLinux's v2 rebuild
instead. That is a different publisher from Fedora EPEL: AlmaLinux, not the
Fedora Project, builds those packages.

## reproducible builds

Building the same commit twice gives the same `.vhd`, byte for byte: the same
SHA-256, whenever and on whichever runner it's built. Packages come from the
lockfiles; `scripts/normalize.sh` clamps every timestamp to the newest
package's build time and removes what the VM wrote while it shut down; and
`scripts/repack-xfs.sh` rebuilds each filesystem so its files land in the same
place on the disk every time.

What's guaranteed is checked only on GitHub's `ubuntu-26.04` runners with KVM:

- The Reproducibility workflow builds each image twice, side by side, on every
  PR that changes an image's inputs, and fails if the two differ. Its
  `Reproducible` check is the one to require. It also compares each image
  with main's newest build in the ledger (below) and writes to the run's
  summary what merging would do: change the image or not, through which
  inputs, and whether it will release (`scripts/repro/preview.py`). A build
  tooling change that changes an image fails the check unless the PR is
  labelled `image-change-expected`; after adding the label, re-run the failed
  jobs. Until every push to main is in the ledger, main's build there is the
  latest release's; when an input of that image changed on main since, the
  preview can't tell what the PR alone did and only warns, so a green check
  doesn't mean a tooling change was verified.
- Every day, the Release check rebuilds the latest full release (never a
  `pre/` tag) from its tag through the Rebuild release workflow. That catches
  what a side-by-side build can't: anything that depends on the date, on the
  runner's tools as they're updated, or on upstream still serving the locked
  packages. A rebuild that differs from what the release published is drift:
  it never releases, and it opens the `drift` issue, naming the image, the
  parts of its content digest and the paths that differ, and the runner tools
  that moved. The same drift the next day doesn't comment again; a different
  one does, and a day whose rebuild matches again says so on the issue. Run
  the Rebuild release workflow by hand to rebuild any release from
  v0.20261204.1 on, the first built with sealed RPM lockfiles (an older tag
  fails at once); it fails if either image differs.
- The Release check workflow builds main's images on every push to main and
  daily, and compares them with the latest release. Every build goes into the
  image-digests ledger, so when an image differs from the release, the check
  finds the commit (or, where a push run was replaced, the few commits) it
  changed at, and that commit's classes in `release/inputs.toml` say what the
  change means: packages, installer ISO and image definition release; build
  tooling holds unless its PR is labelled `image-change-expected`; anything
  else is drift. A commit that left the image as it was needs nothing, so a
  tool bump that changes nothing is never held, whatever merged around it.
  Main's ruleset requires a PR to be up to date with main before it merges
  (its required status checks' "Require branches to be up to date before
  merging"), so merges land one at a time and each usually has its own
  build.
  Nothing is rebuilt on a push. Drift is the daily run's to catch: it rebuilds
  the release's tag (the Rebuild release workflow), which has to give the
  published bytes, and builds main's head again, which has to match its first
  build. `scripts/release-check.py` has the rules. Drift, a held release and
  a broken build each keep a GitHub issue open, labelled `drift`,
  `release-held` and `build-broken`.

Releases are cut by the Release check, not on a schedule. When main's images
differ from the latest release and every change is explained (above), the
check calls the Release workflow in the same run, which builds each image
again and publishes it only if it's the `.vhd` the check built. It releases
only from main's head, and only if the latest release is still the one it
compared with; the next check of main waits for it, so a change is never
released twice. A drift issue left open holds explained changes too, until
it's closed. To release past drift or a hold, run the Release check by hand
on main with an `approve` reason. Running the Release workflow by hand still
releases main as it is, or a pre-release from any other branch.

`release/inputs.toml` sorts every file in the repo by what it can do to an
image: packages, installer ISO, image definition, build tooling, or not an
input. `scripts/release-inputs.py classify <tag>` says which of these changed
since a release, per image; CI fails if a tracked file isn't in the table.
`scripts/release-inputs.py list` prints every tracked file with its classes
and the images it can affect, to see where a file falls.

The build evidence isn't part of the image, and some of it differs on every
build: `build_info.yaml` (the build's time and release), `anaconda-post.log`
(the build's throwaway SSH key) and the CIS scan's `oscap_arf.xml` and
`oscap_report.html` (the scan's times). So does the `.vhd.zst`, if zstd's
output changes. The `.vhd` and `.content-digest` are what to compare.

To check a release, decompress its `.vhd.zst` and compare `sha256sum` of the
`.vhd` with the release notes and the `.SHA256SUMS` asset. To check a build of
your own, compare its `.vhd`'s SHA-256 with the release's. Where they differ,
`scripts/image-digest.sh <vhd> <dir>` computes the content digest, and its
manifests say which paths differ (`scripts/repro/compare.py` diffs two).

Each release also has a `release.json` asset (`scripts/release-json.py`): the
commit and base release, the commits since the base, and for each image its
digests, whether it changed since the base, and `runner`, the build runner's
image version, kernel, CPU and QEMU, xfsprogs, LVM and Packer versions
(`scripts/repro/runner-info.sh`, also `runner.txt` in the evidence tarball).
When a rebuild differs, its runner is diffed against the release's. Every full
release's digests, and every Release check build of main, are appended to
`ledger.jsonl` on the `image-digests` branch, by commit
(`scripts/release-ledger.py`).

Rulesets (see package sources, step 1) keep release tags and the ledger to a
second GitHub App, the release App: only it can create a tag other than a
`pre/` one, or write the `image-digests` branch, and no one can move or
delete a tag, or delete or force-push the ledger. A pre-release (a manual
release from a branch other than `main`) is tagged `pre/<version>`, which
any workflow's token may create, with the workflow's own token; its assets
and build evidence still carry the version, `v0.<date>.<patch>-pre.<n>`.

The release App's key is a secret of the `release` environment, which only
`main` may use, and only three jobs ask for it: Release's draft job for a
full release, which uses the App's token only to create the tag, and the
ledger jobs of Release and Release check, which use it only to append, in a
step of its own. `scripts/app-token.sh` mints a token for each job and
revokes it at the job's end. Listing, uploading and publishing releases use
the workflow's token. Setting it up, once:

1. Create a GitHub App, as for the RPM lock App (see package sources): no
   webhook, no events, "Only on this account", one repository permission,
   **Contents: Read and write**, installed on this repository only. Never
   grant it **Workflows**: without it, its token can't put a workflow file
   on any ref. Don't reuse the RPM lock App: that one handles data from PR
   branches.
2. Make it the bypass actor (and the only one besides admins, if any) of
   the rulesets that restrict creating tags and writing `image-digests`, and
   of no other: not `main`'s, and not those that block moving or deleting
   tags and deleting or force-pushing `image-digests`.
3. Create an environment named `release`, Deployment branches "Selected
   branches" with only `main` allowed. Add the App's private key as the
   secret `RELEASE_APP_PRIVATE_KEY` and its Client ID as the variable
   `RELEASE_APP_CLIENT_ID`. Unlike the workflow's token, an App's pushes do
   start workflows; no workflow starts on a tag or on `image-digests`, so it
   needn't be an allowed actor. Keep it that way: an `on: push` with `tags`,
   or without `branches`, would start on every release tag and ledger
   append.

What this doesn't protect:

- Releases. Rulesets don't cover them, so until a release is published, any
  branch's workflow token can replace its draft's assets, a `.vhd.zst` with
  its `.SHA256SUMS` included, and the publish job writes `release.json` from
  what it downloads; it can also publish a release on an existing tag that
  has none. The tag is protected; what users download is protected only once
  the release is published, and so immutable.
- Old commits. Re-running an old run on `main` runs that commit's scripts,
  with the key, and anyone with write access can re-run.
- `pre/` tags. Any branch can create them, and no one can delete them; junk
  ones only use up pre-release numbers.

Limits:

- The bytes depend on the build host's `mkfs.xfs` (xfsprogs 6.18 or later is
  required), which lays out the filesystems: a new xfsprogs can change the
  `.vhd`'s bytes but not the content digest. To match a release, build in
  `devbox shell` at its tag, which has the xfsprogs and LVM its build used
  (releases before `devbox.json` pinned xfsprogs used Ubuntu's; see
  `runner.txt`). `REPACK_XFS=0` skips the repack,
  for hosts without it; the content digest is still reproducible.
- Normalizing needs Linux and root (`sudo`). Elsewhere, such as on macOS, the
  build works but isn't reproducible.
- A rebuild needs every locked package and the boot ISO still to be
  downloadable. AlmaLinux moves them to vault.almalinux.org at each point
  release (the templates would need the new URL), and EPEL deletes old
  versions soon after an update, so an old release may no longer build. The
  package cache (`~/.cache/alma-x86v2-xcp/rpms`) keeps what a host has
  downloaded, and CI's cache what recent builds have (see package sources).
- `v0.20261124.0` and earlier predate byte-identical builds.

## AI disclosure

Early versions of this were pre-LLM, but in the last few years there have
been significant contributions using generative AI tools.
Take that as you will. Use at your own risk.
