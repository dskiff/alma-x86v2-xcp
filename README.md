# alma-x86v2-xcp

AlmaLinux cloud-init images for XCP-ng on x86_64_v2 hardware. 

Their intent is to be small, reproducible, and reasonably secure.

## should I use this?

Probably not. I made these for a homelab use case.
However, they may be useful as a reference for your own builds.

This repo is licensed under MIT, though, and the resulting image is licensed under the appropriate linux kernel and AlmaLinux distro licenses.

## build

```bash
# Build a specific image (any <image>.pkr.hcl here; see adding an image)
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

Each build writes `output/alma_<major>_<commit>_<timestamp>/`, Follow the
install with `tail -f output/<build>/serial.log`.

## accounts

The only login is `ansible`, with passwordless sudo. The image gives it no SSH
keys and no password: install keys on first boot with cloud-init. `ansible` is
cloud-init's default user.

```yaml
#cloud-config
ssh_authorized_keys:
  - ssh-ed25519 AAAA...
```

SSH does not allow passwords and is restricted to the `localssh` group. 
Password aging is enabled, but is disabled for ansible (in part, as it has no password).
To exempt another user, add to user-data:

```yaml
runcmd:
  - chage -M -1 -I -1 alice
```

## first boot

cloud-init reads its configuration only from a local seed disk: a NoCloud disk
labelled `cidata`, which is what Xen Orchestra attaches for a VM's cloud config,
or a ConfigDrive (`config-2`). It doesn't probe cloud metadata services.

The image is hardened with the CIS Server Level 1 profile at build time (the
scan report ships in the build evidence). Their are minor modifications to the
profile and the resulting image is NOT CIS SL 1, as we also do not apply any
manual actions. We just run autofixes via openscap. 

We don't ship openscap (`scripts/guest/remove-scan-tools.sh`). 
`oscap_results.txt` lists each rule's result, and a
rule that ends in `error` should fail the build. 

Security updates install
automatically through `dnf-automatic`, without rebooting. The image ships
without an AIDE database: run `aide --init` on each VM once it is configured.

Logs go to the systemd journal only, kept on disk in `/var/log/journal`: the
CIS profile configures journald, and the image has no rsyslog, so there's no
`/var/log/messages`. Read them with `journalctl`.

The output kernel's only console is
`tty0`, GRUB uses the VGA console, and no login prompt runs on `ttyS0`. On
XCP-ng, there have been issues with serial consoles significantly slowing boot. 
The build fails if a
serial console ends up in the image, and the boot test fails if a clone
writes to one. The build VM itself does use a serial console, for
`serial.log` for debugging. `scripts/guest/seal.sh` removes it.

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
installed into the lockfile (`scripts/build/rpm-lock.py lock`), and pushes the
lockfile to the PR. Reproducibility then builds each image twice from the
new lockfile, on the lock commit, so a lockfile that doesn't build fails
there. Merging that PR is what moves the images to newer packages, and
Renovate turns on GitHub's auto-merge for it, so it merges once main's
required checks pass on its head: never on Renovate's own commit, whose
broken seal fails Reproducibility at once (below), only on the lock commit
once it builds byte-identically. `renovate.json` lists the App's bot in
`gitIgnoredAuthors`, so Renovate still treats the PR as its own after the
lock commit: when main moves ahead or a newer revision appears, it rebuilds
the branch from main (dropping the lock commit), and RPM lock relocks it. The
workflow also runs on a PR that changes what a build installs (the templates,
the kickstarts or the CIS scan), so a new package lands in the lockfile with
the change that needs it. That list of inputs is written twice (the
workflow's path filter, and `scripts/release/rpm-lock-run.sh is-input`, which
its guard job and the push workflow below use), and
`scripts/tests/test_lock_inputs.py` fails if the two differ. Every locked
build checks that it installed exactly its lockfile's packages, whatever
installed them (`scripts/build/rpm-lock.py check` on both lists, run by
`scripts/build/finalize.sh`), and fetches only from the repositories in
`rpms/<image>.repos`: a lockfile whose repo lines name anything else fails
the build, whoever committed it.

The lockfile commit is made by a second workflow,
`.github/workflows/rpm-lock-push.yml`, as a GitHub App rather than with the
workflow's own token: the commit becomes the PR's head, and its checks (CI,
Reproducibility) only count toward the merge if the push starts them as a
normal `pull_request` run. A push with `GITHUB_TOKEN` starts them only once
someone approves them, and runs started by `workflow_dispatch` aren't the PR's
checks. The push workflow runs on `workflow_run`, so always as it is on
`main`; the App's key is a secret of an environment that only `main` may use,
so a workflow added or changed on a branch can't read it. The scripts it runs
are checked out from the same commit of `main` (`github.workflow_sha`), never
the branch; it reads the branch and the lockfiles only through the API. It
has two jobs, so that the job with the key parses no file that a branch or a
lock run produced. The first, with no secrets, takes the images the lock run
uploaded a lockfile for (names that match `release/inputs.toml`'s rule,
`alma<N>`), unzips each, and checks its format and seal and that its
repositories are the branch's `rpms/<image>.repos`
(`scripts/build/rpm-lock.py validate`). The second, in the environment,
unpacks the first job's archive with GitHub's pinned download action,
handles the lockfiles as opaque bytes checked against the first job's
hashes, mints the App's token only if there's something to push, and
commits through the API (`scripts/release/rpm-lock-run.sh push`), so GitHub
signs the commit as the App's bot. If the first job were ever subverted by
what it parses, the second would commit a lockfile nobody validated; what
bounds that is the repositories check every locked build makes (above). A
lock commit, like any push, dismisses the PR's approvals. On the lock
commit, RPM lock skips its builds only if the head's lockfiles are byte for
byte the named lock run's, for the same inputs; a lock that covered only
some images builds again, so the failed image shows on the PR.

Renovate's RPM PRs merge themselves and the App may update Renovate's
branches, so the **Automerge scope** check (`automerge-scope.yml`, required
on `main`) fails a Renovate PR that can merge itself, or that touches a
lockfile, if it changes anything but `rpms/<image>.lock`. It's inline in the
workflow because the App can't change a workflow file. What it leaves open:
a lockfile still merges unreviewed, which can choose packages by digest but
only from the repositories in `rpms/<image>.repos`, which such a PR can't
change; and it reads only Renovate's branches (see what this doesn't
protect, under reproducible builds).

Each lockfile ends with a seal: the SHA-256 of the rest of the file, written
by `scripts/build/rpm-lock.py lock`. Renovate's bump changes only the repository
revisions, so it breaks the seal, and the lockfile is stale until RPM lock
rewrites it. An edit to `rpms/<image>.repos` (a repository added, removed or
moved) makes it stale too, since a lockfile's repo lines must be exactly
those. The Reproducibility check fails a head with a stale lockfile at
once, without building (`scripts/build/rpm-lock.py sealed`): RPM lock's commit is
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
   ruleset's bypass list but the `renovate/*` one (step 1). That bypass is
   why step 6's check is required.
4. Generate a private key for it. In the `rpm-lock` environment, add the
   PEM as the secret `RPM_LOCK_APP_PRIVATE_KEY` and the App's Client ID as
   the variable `RPM_LOCK_APP_CLIENT_ID`, and the App's slug (the last part
   of its public page's URL) as the variable `RPM_LOCK_APP_SLUG`.
5. If an Actions policy limits who can trigger workflows, add the App's bot
   (`<slug>[bot]`) to its allowed actors, as for Renovate.
6. Add **Automerge scope** to `main`'s ruleset's required status checks,
   once the workflow is on `main`.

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

## adding an image

Each image is named `alma<major version>` (such as `alma11`): the build
directory, the release assets and the ledger take the major version from the
name, and so does CI's kickstart check (`almaN` is checked as RHEL N).
`release/inputs.toml`'s `images` is the one list of images. The workflows'
matrices read it (`scripts/release/inputs.py images`), `build.sh` and
`common.pkr.hcl` find the images by their files, and CI checks the two agree
(`inputs.py check`, and `scripts/tests/test_image_list.py`, which fails if
anything else names an image). RPM lock pushes a lockfile for each image
the lock run's matrix built, which reads the list, so adding an image takes
one PR:

- `<image>.pkr.hcl`, copied from the nearest one: the `source` and
  `build` names, `iso_url` and `iso_checksum`, `output_directory`
  (`output/alma_<major>_...`), the SCAP datastream and the paths that name
  the image.
- `http/<image>.ks.pkrtpl`, its kickstart.
- `rpms/<image>.repos`, its package repositories. Not a lockfile: RPM lock
  writes the first one.
- The image in `release/inputs.toml`'s `images`. The class table's
  `{image}` entries then cover its files.
- For a new major release, its signing key in `keys/` and its fingerprint
  in `verify-iso.sh`, and a row in the table under package sources.

On that PR, Reproducible fails at once: the image has no lockfile, which
counts as stale. RPM lock builds it from the floating repositories (the
build setup skips the RPM cache, which has nothing for it) and RPM lock
push commits `rpms/<image>.lock`, and Reproducible then runs in full on
that commit. Its preview can't compare the new image with anything (main's
ledger has no build of it) and says so.

To make the lockfile by hand instead: `RPM_LOCK=0 ./build.sh <image>`,
then `python3 scripts/build/rpm-lock.py lock <image>` with the build's
`build-evidence/packages.txt` and `build-only-packages.txt`.

Once it merges, the Release check builds the new image with the others. The
latest release doesn't have it, so it's new: that releases (every release
carries every image), with "`<image>` is new" among the reasons, and its
package changes say it's new in this release. Until then the daily rebuild of
the latest release rebuilds only the images that release has.

## reproducible builds

Building the same commit twice gives the same `.vhd`, byte for byte: the same
SHA-256, whenever and on whichever runner it's built. Packages come from the
lockfiles; `scripts/build/normalize.sh` clamps every timestamp to the newest
package's build time (file times, the RPM database's install times and
`/etc/shadow`'s password-change days, which `useradd` and `systemd-sysusers`
set to the day they ran) and removes what the VM wrote while it shut down; and
`scripts/build/repack-xfs.sh` rebuilds each filesystem so its files land in the same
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
  jobs. Main's build there is normally the PR base's own. When the base's
  push run was replaced by a newer one or failed, it's the closest earlier
  commit's; if an input of that image changed in between, the preview can't
  tell what the PR alone did. It still holds a build tooling change that
  changes the image (label it, or re-run once main's build of the base is in
  the ledger) and only warns otherwise.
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
  v0.20261206.0 on, the first built with sealed RPM lockfiles, pinned
  `/etc/shadow` dates and today's script layout (an older tag fails at once);
  it fails if either image differs.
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
  build. `scripts/release/check.py` has the rules. Drift, a held release and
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
input. `scripts/release/inputs.py classify <tag>` says which of these changed
since a release, per image; CI fails if a tracked file isn't in the table.
`scripts/release/inputs.py list` prints every tracked file with its classes
and the images it can affect, to see where a file falls.

The scripts are grouped by that table, so a script's directory says what a
change to it means:

- `scripts/guest/`: run inside the VM by Packer (image definition).
- `scripts/build/`: the host side of the build, from serving the locked
  packages to the finished VHD (build tooling).
- `scripts/repro/`: the Reproducibility workflow's machinery: snapshots,
  comparisons, the boot test (not an input).
- `scripts/release/`: the release check, the ledger, release.json and the
  release's notes and tags (not an input).

The build evidence isn't part of the image, and some of it differs on every
build: `build_info.yaml` (the build's time and release), `anaconda-post.log`
(the build's throwaway SSH key) and the CIS scan's `oscap_arf.xml` and
`oscap_report.html` (the scan's times). So does the `.vhd.zst`, if zstd's
output changes. The `.vhd` and `.content-digest` are what to compare.

To check a release, decompress its `.vhd.zst` and compare `sha256sum` of the
`.vhd` with the release notes and the `.SHA256SUMS` asset. To check a build of
your own, compare its `.vhd`'s SHA-256 with the release's. Where they differ,
`scripts/build/image-digest.sh <vhd> <dir>` computes the content digest, and its
manifests say which paths differ (`scripts/repro/compare.py` diffs two).

Each release also has a `release.json` asset (`scripts/release/metadata.py`): the
commit and base release, the commits since the base, and for each image its
digests, whether it changed since the base, and `runner`, the build runner's
image version, kernel, CPU and QEMU, xfsprogs, LVM, Python, SQLite, tar and
Packer versions (`scripts/repro/runner-info.sh`, also `runner.txt` in the evidence tarball).
When a rebuild differs, its runner is diffed against the release's. Every full
release's digests, and every Release check build of main, are appended to
`ledger.jsonl` on the `image-digests` branch, by commit
(`scripts/release/ledger.py`).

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
step of its own. `scripts/release/app-token.sh` mints a token for each job and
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
  with the key, and anyone with write access can re-run. The same goes for
  RPM lock push and the RPM lock App's key.
- Which branch the RPM lock App pushes to. Anyone with write access can run
  RPM lock on any branch, Renovate's included, and RPM lock push then
  commits that run's lockfiles there: the lockfiles of a run of the workflow
  at `.github/workflows/rpm-lock.yml` with that head branch, which for a PR
  is the base's copy of the file wherever the head doesn't change it. They
  still pass `validate`, and every build holds them to the branch's
  `rpms/<image>.repos`.
- Other people's PR branches. The RPM lock App's token can write any branch
  no ruleset covers, and RPM lock push commits to PR branches as a matter of
  course; `main` needs no approval, so a PR with auto-merge on merges
  whatever lands on it after its author last looked. Automerge scope reads
  only Renovate's branches, so a green Automerge scope on a person's PR says
  nothing about this.
- `pre/` tags. Any branch can create them, and no one can delete them; junk
  ones only use up pre-release numbers.

Limits:

- The bytes depend on the build host's tools. `mkfs.xfs` (xfsprogs 6.18 or
  later is required) lays out the filesystems, so a new xfsprogs can change
  the `.vhd`'s bytes but not the content digest. Python runs the scripts
  that rewrite parts of the disk, and its SQLite stamps its own version into
  the RPM database it vacuums, so a different Python or SQLite can change
  the content digest too. To match a release, build in `devbox shell` at its
  tag. Its devbox.lock pins the xfsprogs and LVM its build used, and from
  the first release after #96 on also its Python and tar; earlier releases
  used the runner's. `REPACK_XFS=0` skips the repack, for hosts without it;
  the content digest is still reproducible.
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
