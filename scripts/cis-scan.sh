#!/bin/bash
# Run the CIS Server Level 1 scan and remediation, writing its results to
# /tmp/build-evidence. Run via sudo.
#
# DATASTREAM: the SCAP data stream, from the locked scap-security-guide.
# RPM_REPO_URL: the repository of locked packages that the installer used
#   (see build.sh); empty for an unlocked build.
#
# The scan doesn't fetch the remote resources the data stream refers to (the
# vendor's security advisory OVAL feed, which changes daily): no rule of this
# profile reads them.
#
# Some remediations install packages with dnf (AIDE, systemd-journal-remote,
# sequoia-sq). In a locked build they must come from the locked repository too,
# so for the scan dnf reads its repositories from a directory of its own that
# holds only that one. The image's repository files stay where they are, so the
# rules that check them (gpgcheck) see and fix the files the image ships.
# (Installing those packages in the kickstart instead would change the scan:
# with systemd-journal-remote present from the start, the journal-upload rule
# applies, and its remediation can't succeed without a log server to upload
# to.) scripts/finalize.sh then checks that a locked build installed exactly
# its lockfile's packages.
set -euxo pipefail

: "${DATASTREAM:?}"
install -d -m 0755 /tmp/build-evidence

if [[ -n "${RPM_REPO_URL:-}" ]]; then
  reposdir=/etc/cis-scan-repos.d
  install -d -m 0755 "${reposdir}"
  restore() {
    sed -i "\\#^reposdir=${reposdir}\$#d" /etc/dnf/dnf.conf
    rm -rf "${reposdir}"
    # dnf clean leaves the cache directory of a repository that is no longer
    # configured, and its name derives from the URL, whose port changes.
    rm -rf /var/cache/dnf/locked-*
    dnf clean all
  }
  trap restore EXIT
  # Only the key the image's BaseOS repository checks packages against, as an
  # unlocked build's dnf would import it. dnf imports every key a repository
  # lists the first time a package needs one, and the other keys in
  # /etc/pki/rpm-gpg (EPEL's) would end up in the rpmdb too.
  gpgkey=$(sed -n '/^gpgkey\s*=\s*/{s///p;q}' /etc/yum.repos.d/almalinux-baseos.repo)
  [[ -n "${gpgkey}" ]]
  cat >"${reposdir}/locked.repo" <<REPO
[locked]
name=Locked packages for this build
baseurl=${RPM_REPO_URL}
gpgcheck=1
gpgkey=${gpgkey}
REPO
  sed -i "/^\[main\]\$/a reposdir=${reposdir}" /etc/dnf/dnf.conf
  grep -qx "reposdir=${reposdir}" /etc/dnf/dnf.conf
  dnf clean all
fi

# oscap exits 2 when a rule fails, which is expected before remediation.
oscap xccdf eval \
  --progress \
  --remediate \
  --results-arf /tmp/build-evidence/oscap_arf.xml \
  --report /tmp/build-evidence/oscap_report.html \
  --profile xccdf_org.ssgproject.content_profile_cis_server_l1 \
  "${DATASTREAM}" </dev/null || true
