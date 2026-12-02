#!/bin/bash
# Run the CIS Server Level 1 scan and remediation, writing its results to
# /tmp/build-evidence. Run via sudo.
#
# DATASTREAM: the SCAP data stream, from the locked scap-security-guide.
#
# The scan doesn't fetch the remote resources the data stream refers to (the
# vendor's security advisory OVAL feed, which changes daily): no rule of this
# profile reads them.
#
# Some remediations install packages with dnf, from the image's own (floating)
# repositories. The kickstarts install those packages already, so the
# remediations find them; scripts/finalize.sh fails a locked build that
# installed any package its lockfile doesn't list.
set -euxo pipefail

: "${DATASTREAM:?}"
install -d -m 0755 /tmp/build-evidence

# oscap exits 2 when a rule fails, which is expected before remediation.
oscap xccdf eval \
  --progress \
  --remediate \
  --results-arf /tmp/build-evidence/oscap_arf.xml \
  --report /tmp/build-evidence/oscap_report.html \
  --profile xccdf_org.ssgproject.content_profile_cis_server_l1 \
  "${DATASTREAM}" </dev/null || true
