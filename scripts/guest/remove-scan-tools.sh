#!/bin/bash
# Remove the CIS scan's tools, OpenSCAP and the SCAP content, once the scan
# and the checks after it are done. The kickstarts install them only so that
# scripts/guest/cis-scan.sh can run with the lockfile's versions; the image doesn't
# need them, and they're about 120 MB of it. To scan a VM again, install
# openscap-scanner and scap-security-guide on it.
#
# They stay in the lockfile, which lists everything the build installs. The
# build evidence lists them, with the dependencies that only they needed, in
# build-only-packages.txt, apart from packages.txt (scripts/guest/collect-evidence.sh),
# which lists the image's packages. scripts/build/rpm-lock.py lock and check take
# both lists. Run via sudo.
set -eux -o pipefail

evidence=/tmp/build-evidence
tools=(openscap-scanner scap-security-guide openscap)

before=$(mktemp)
after=$(mktemp)
trap 'rm -f "${before}" "${after}"' EXIT

rpm -qa | sort >"${before}"
# Removing needs only the rpmdb, so no repository is enabled: dnf fetches no
# metadata from the floating ones. clean_requirements_on_remove also removes
# the dependencies that nothing else needs (OpenSCAP's libraries), which dnf
# tells from the reasons Anaconda's install recorded. seal.sh removes the
# transaction's history and logs.
dnf -y --disablerepo='*' --setopt=clean_requirements_on_remove=True remove "${tools[@]}"
rpm -qa | sort >"${after}"

for p in "${tools[@]}"; do
  if rpm -q "${p}"; then
    echo "ERROR: ${p} is still installed" >&2
    exit 1
  fi
done
added=$(comm -13 "${before}" "${after}")
if [[ -n "${added}" ]]; then
  echo "ERROR: removing the scan tools installed packages:" >&2
  echo "${added}" >&2
  exit 1
fi

comm -23 "${before}" "${after}" >"${evidence}/build-only-packages.txt"
cat "${evidence}/build-only-packages.txt"
