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
# remediations find them; scripts/build/finalize.sh fails a locked build that
# installed any package its lockfile doesn't list.
set -eux -o pipefail

: "${DATASTREAM:?}"
install -d -m 0755 /tmp/build-evidence

# The profile, tailored. With systemd-journal-remote installed (see the
# kickstarts), service_systemd-journal-upload_enabled applies, and its
# remediation fails: systemd-journal-upload needs a log server to upload to,
# which only a VM's own configuration can name. Enable it there.
tailoring=/tmp/cis-tailoring.xml
cat >"${tailoring}" <<'XML'
<?xml version="1.0" encoding="UTF-8"?>
<xccdf:Tailoring xmlns:xccdf="http://checklists.nist.gov/xccdf/1.2" id="xccdf_alma-x86v2-xcp_tailoring_cis">
  <xccdf:version time="2026-01-01T00:00:00">1</xccdf:version>
  <xccdf:Profile id="xccdf_org.ssgproject.content_profile_cis_server_l1_customized" extends="xccdf_org.ssgproject.content_profile_cis_server_l1">
    <xccdf:title>CIS Server Level 1, without remote journal upload</xccdf:title>
    <xccdf:select idref="xccdf_org.ssgproject.content_rule_service_systemd-journal-upload_enabled" selected="false"/>
  </xccdf:Profile>
</xccdf:Tailoring>
XML

# oscap exits 2 when a rule fails, which is expected before remediation.
oscap xccdf eval \
  --progress \
  --remediate \
  --tailoring-file "${tailoring}" \
  --profile xccdf_org.ssgproject.content_profile_cis_server_l1_customized \
  --results-arf /tmp/build-evidence/oscap_arf.xml \
  --report /tmp/build-evidence/oscap_report.html \
  "${DATASTREAM}" </dev/null || true
rm -f "${tailoring}"
