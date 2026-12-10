# AGENTS.md

AlmaLinux 9 and 10 cloud-init images for XCP-ng (x86_64_v2), built so that the
same commit always gives the same `.vhd`, byte for byte. README.md is the full
reference; this file is the short version for working in the repo.

## Build

- `./build.sh [<image>]` (`alma9`, `alma10`) runs Packer with QEMU (`alma*.pkr.hcl`,
  `common.pkr.hcl`, kickstarts in `http/`). Set `PKR_VAR_accelerator=kvm` on
  an x86 Linux host. Output goes to `output/alma_<major>_<commit>_<time>/`.
- Run it inside `devbox shell` (or direnv): Packer, QEMU, xfsprogs, LVM,
  Python and GNU tar are pinned in `devbox.json`/`devbox.lock`, and CI uses
  those exact Nix store paths (`.github/actions/setup-build`). Don't add
  tools from the runner's apt. Python matters in its own right: it runs every host-side script that
  rewrites the disk or computes the content digest (`rpmdb-times.py`,
  `shadow-dates.py`, `lvm-*.py`, `vhd-footer.py`, `manifest.py`), and its
  SQLite rewrites the image's RPM database (`rpmdb-times.py`'s VACUUM),
  stamping its own version into the header.
- Packages come only from `rpms/<image>.lock` (path + SHA-256 per RPM, from
  the repos in `rpms/<image>.repos`), served to the installer on loopback.
  `RPM_LOCK=0` builds from the floating repos; that's only for making a lock.
- Each lockfile ends with a seal (SHA-256 of the rest). Never edit a lockfile
  by hand: the **RPM lock** workflow rewrites it on a PR (Renovate repo bumps,
  or changes to templates, kickstarts or the CIS scan), and **RPM lock push**
  commits it to the PR branch as the rpm-lock GitHub App, so the PR's checks
  run on that commit. A PR with a stale seal fails Reproducible at once and
  waits for the lock commit.
- Reproducibility comes from the lockfiles, `scripts/build/normalize.sh` (clamps
  timestamps to the newest package's build time, removes shutdown writes) and
  `scripts/build/repack-xfs.sh` (rebuilds each XFS so files land in the same place,
  and writes every log sector: XCP-ng may import onto storage it doesn't
  zero, so the boot test fills the VHD's unstored blocks with junk first).
  Byte-identical output needs Linux, root and the pinned xfsprogs; it's only
  guaranteed on GitHub's `ubuntu-26.04` runners with KVM.
- Compare `.vhd` and `.content-digest`, not the `.vhd.zst` or the evidence
  tarball. `scripts/build/image-digest.sh` and `scripts/repro/compare.py` say which
  paths differ.

- `release/inputs.toml`'s `images` is the one list of images; the workflows
  read it (`scripts/release/inputs.py images`; RPM lock push takes the
  images the lock run uploaded a lockfile for). Adding an image is one PR:
  README.md, "adding an image" (the image's files and the list; RPM lock
  writes its first lockfile).
- RPM lock push (`rpm-lock-push.yml`) holds the RPM lock App's key and runs
  `scripts/release/rpm-lock-run.sh` and `scripts/release/app-token.sh` from
  main: a change to either is a change to that job, so review it as one.

## CI and merging

- Required: **CI** (`ci.yml`: packer fmt/validate, ksvalidator, shellcheck,
  ruff check + format, `scripts/release/inputs.py check`, unit tests in
  `scripts/tests`), **Reproducible** (`reproducibility.yml`: builds each
  image twice on separate runners, fails on any difference, boot-tests one)
  and **Automerge scope** (`automerge-scope.yml`: a Renovate PR that can
  merge itself may change only lockfiles), plus code scanning results from
  CodeQL and zizmor (`zizmor.yml`). Each of these must run on every PR: one
  that never reports blocks the merge.
- The Reproducibility run's summary previews what merging does to each image
  versus main's latest build in the ledger. A build tooling change that
  changes an image fails unless the PR has the `image-change-expected` label;
  add it and re-run the failed jobs.
- Every tracked file must match exactly one entry in `release/inputs.toml`
  (packages, installer ISO, image definition, build tooling, or not an
  input). Adding a file means adding or extending an entry.
- Main's ruleset requires branches to be up to date before merging, so merges
  are serialized: expect to rebase (or merge main) often and wait for the
  checks to re-run. This is deliberate; each merge gets its own build in the
  ledger, which is how image changes are attributed to commits.
- Renovate (`renovate.json`) bumps everything pinned: devbox tools, the boot
  ISOs, Packer plugins, Nix, linters in `.github/ci-requirements.txt`, action
  pins, and the RPM repo revisions that trigger a relock.
- Workflow changes: actions are pinned in `.github/workflows/actions.lock`
  (regenerate with `gh actions-lock`, never by hand), and zizmor audits the
  workflows. Keep `permissions: {}` at the top and grant per job.

## Releases

- Versions are `v0.<UTC date>.<patch>` (`scripts/release/version.sh`). Full
  release tags and the `image-digests` branch (`ledger.jsonl`, every
  release's and every main build's digests) are written only by the release
  App from the `release` environment; tags can't be moved or deleted.
- Releases are hash-driven, with no schedule. **Release check**
  (`release-check.yml`) builds main on every push and daily, compares each
  `.vhd` with the latest release, and walks the ledger commit by commit to
  explain any change by its classes: packages, ISO and image definition
  release; build tooling holds unless its PR had `image-change-expected`;
  anything else is drift. If every change is explained, it calls
  **Release** (`release.yml`) in the same run, which rebuilds and publishes
  only if each image matches the check's bytes, only from main's head, and
  only if the latest release is still the one compared against. Rules live
  in `scripts/release/check.py`.
- Holds, drift and broken builds don't release; each keeps one issue open
  (labels `release-held`, `drift`, `build-broken`), and an open drift issue
  holds explained changes too. To release past them, run Release check by
  hand on main with an `approve` reason.
- The daily run also rebuilds the latest full release from its tag
  (`rebuild.yml`, also runnable by hand); a mismatch with the published bytes
  is drift.
- Running Release by hand releases main as it is; from any other branch it
  makes a pre-release, tagged `pre/v0.<date>.<patch>-pre.<n>`.

## Conventions

- Scripts live by class: `scripts/guest/` runs in the VM (image
  definition), `scripts/build/` is the host-side build (tooling),
  `scripts/repro/` and `scripts/release/` are CI and release machinery (not
  inputs). A new script goes in the directory for its class, and still needs
  its own entry in `release/inputs.toml`.
- Shell: `#!/bin/bash` with `set -eux -o pipefail`; must pass shellcheck.
- Python: stdlib only, `python3 scripts/<dir>/x.py`, ruff-clean (`ruff.toml`);
  tests with `python3 -m unittest discover -s scripts/tests`.
- Comments and docs explain why, in full sentences. Update README.md when
  behaviour changes.
- PRs are squash-merged with an imperative, sentence-style title.
