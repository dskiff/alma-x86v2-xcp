# alma-x86v2-xcp

AlmaLinux cloud-init images for XCP-ng on x86_64_v2 hardware.

Their intent is to be small, reproducible, and reasonably secure.

## should I use this?

Probably not. I made these for a homelab use case.
However, they may be useful as a reference for your own builds.

This repo is licensed under MIT, though, and the resulting image is licensed under the appropriate linux kernel and AlmaLinux distro licenses.

## build

```bash
# Build a specific image (any <image>.pkr.hcl here)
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

Run it inside `devbox shell`, which pins Packer, QEMU, xfsprogs, LVM,
mtools and dosfstools. Each build writes
`output/alma_<major>_<commit>_<timestamp>/`; follow the install with
`tail -f output/<build>/serial.log`.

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

## what's in the image

- **cloud-init** reads only a local seed disk: NoCloud (`cidata`, which Xen
  Orchestra attaches) or ConfigDrive (`config-2`). It doesn't probe metadata
  services.
- **CIS Server Level 1** autofixes are applied with OpenSCAP at build time,
  with minor tailoring and no manual steps, so the image is *not* CIS
  compliant. The scan report is in the build evidence; OpenSCAP itself is
  removed.
- **Security updates** install daily via `dnf-automatic`. It never reboots.
- **AIDE** is installed without a database. Run `aide --init` on each VM.
- **Logs** go to the journal only (`journalctl`). There is no rsyslog.
- **Console** is `tty0` only. A serial console slows boot on XCP-ng, so the
  build fails if one is left in the image.

## package sources

| Image | Packages from |
|---|---|
| `alma9` | AlmaLinux 9, Fedora EPEL 9 |
| `alma10` | AlmaLinux 10 (x86_64_v2), AlmaLinux's x86_64_v2 rebuild of EPEL 10 |

Fedora's EPEL 10 targets x86_64_v3, so `alma10` uses AlmaLinux's rebuild: a
different publisher.

Each image installs exactly the RPMs in `rpms/<image>.lock` (path and SHA-256),
from the repositories in `rpms/<image>.repos`. Renovate bumps the repositories
and CI rewrites the lockfile on the same PR; don't edit lockfiles by hand.
`RPM_LOCK=0` builds from the live repositories instead, which isn't
reproducible.

## reproducible builds

Building the same commit twice gives the same `.vhd`, byte for byte. CI checks
this on every PR that changes an image and rebuilds the latest release daily.

To verify a release, decompress the `.vhd.zst` and compare `sha256sum` of the
`.vhd` with the release's `.SHA256SUMS`. To verify your own build of a
release's tag, compare against the same digest. If they differ,
`scripts/build/image-digest.sh` and `scripts/repro/compare.py` show which
files changed.

Only the `.vhd` and `.content-digest` reproduce. The `.vhd.zst` and the build
evidence don't.

Limits:

- Byte-identical output needs Linux, root, and the xfsprogs pinned in
  `devbox.json`. On other hosts (macOS included) the build works but isn't
  reproducible.
- Old releases may stop building: AlmaLinux moves packages to the vault at
  each point release, and EPEL drops old versions soon after an update.
- `v0.20261124.0` and earlier aren't reproducible.

Maintaining the repo (CI, releases, GitHub App setup, adding an image) is
covered in [docs/maintaining.md](docs/maintaining.md).

## AI disclosure

Early versions of this were pre-LLM, but in the last few years there have
been significant contributions using generative AI tools.
Take that as you will. Use at your own risk.
