#!/bin/bash
# Collect the build's records so they ship next to the VHD. They describe the
# build VM, so they don't belong inside the image itself.
set -eux -o pipefail

evidence=/tmp/build-evidence

# The CIS scan writes its results here; a missing result means it didn't run.
test -s "${evidence}/oscap_arf.xml"
test -s "${evidence}/oscap_report.html"

cp /tmp/build_info.yaml /root/anaconda-post.log "${evidence}/"
# The image's packages. Those the build installed only for itself and then
# removed are in build-only-packages.txt (scripts/guest/remove-scan-tools.sh).
test -s "${evidence}/build-only-packages.txt"
rpm -qa | sort >"${evidence}/packages.txt"
# The newest installed package's build time. scripts/build/finalize.sh clamps every
# later timestamp in the image to it, so timestamps depend on the packages,
# not on when the image was built. Nothing installs or removes packages after
# this script: seal.sh only removes state.
rpm -qa --qf '%{BUILDTIME}\n' | sort -n | tail -n 1 >"${evidence}/source_date_epoch"
grep -Eqx '[1-9][0-9]+' "${evidence}/source_date_epoch"

# The scan's ARF and HTML report differ on every build: they record when the
# scan ran, OVAL item IDs that embed oscap's PID, files' access times, and the
# remediations' own output (AIDE's database digests, authselect's backup
# names, dnf's download speeds). Each rule's result alone, which two builds of
# the same inputs share:
python3 - "${evidence}/oscap_arf.xml" >"${evidence}/oscap_results.txt" <<'PY'
import sys
import xml.etree.ElementTree as ET

ns = "{http://checklists.nist.gov/xccdf/1.2}"
for r in ET.parse(sys.argv[1]).iter(ns + "rule-result"):
    print(r.get("idref"), r.findtext(ns + "result"))
PY
test -s "${evidence}/oscap_results.txt"
# A rule that couldn't be evaluated or remediated fails the build.
if grep -E ' (error|unknown)$' "${evidence}/oscap_results.txt"; then
  echo "collect-evidence: CIS rules ended in error or unknown (above)" >&2
  exit 1
fi
# The AlmaLinux version actually installed, which names the release assets. The
# packages come from the repositories (locked or not), not the ISO, so this can
# be newer than the ISO's version. (-L: /etc/os-release is a symlink.)
cp -L /etc/os-release "${evidence}/os-release"

# Packer downloads the directory as the (unprivileged) build user.
chown -R "${SUDO_USER:?run this script via sudo}:" "${evidence}"
