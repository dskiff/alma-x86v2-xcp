source "qemu" "alma9" {
  accelerator = var.accelerator
  headless    = true
  cpus        = var.cpus
  memory      = var.memory
  # Renovate bumps iso_url + iso_checksum together (see renovate.json); keep them adjacent.
  iso_url      = "https://repo.almalinux.org/almalinux/9/isos/x86_64/AlmaLinux-9.9-x86_64-boot.iso"
  iso_checksum = "sha256:b42da86274caabc56294ab9bc37d1bb8b2298fcf4304dca40c21d4cfb938f651"

  # The kickstart is rendered per build because it carries the throwaway build
  # key. Serve it on loopback only: QEMU user networking maps the guest's
  # 10.0.2.2 to the host's 127.0.0.1, so the installer can still fetch it.
  # The boot command names 10.0.2.2 rather than {{.HTTPIP}}: since qemu plugin
  # 1.1.7, {{.HTTPIP}} is the bind address, which to the guest is its own
  # loopback.
  http_bind_address = "127.0.0.1"
  http_content = {
    "/alma9.ks" = local.kickstarts.alma9
  }
  # The boot ISO's UEFI menu is GRUB2, and starts on "Test this media". Press
  # up for the plain install and 'e' to edit it, navigate to the kernel line,
  # jump to end of line with Ctrl+E, append parameters, then Ctrl+X to boot.
  boot_command = [
    "<up><wait>",
    "e<wait>",
    "<down><down><leftCtrlOn>e<leftCtrlOff>",
    "<spacebar>",
    # For the build's serial.log: the install, and the image's boot and
    # shutdown in this build. scripts/guest/seal.sh keeps it out of the image.
    "console=ttyS0,115200",
    "<spacebar>",
    "rd.multipath=0 rd.iscsi=0 rd.znet=0 rd.fcoe=0 net.ifnames=0",
    "<spacebar>",
    "inst.cmdline inst.ks=http://10.0.2.2:{{.HTTPPort}}/alma9.ks",
    "<leftCtrlOn>x<leftCtrlOff>",
  ]
  # The firmware takes longer than a BIOS to reach the menu, which waits a
  # minute: keys typed before it is up are lost.
  boot_wait = "20s"
  # The boot command is typed over VNC, which listens on 127.0.0.1 with no
  # password by default: any local user could type into the installer (and its
  # root shell on another console) before the image is sealed. The builder
  # generates a random password per build and sets it over a QMP socket in the
  # output directory, which build.sh keeps private.
  vnc_use_password = true

  communicator = "ssh"
  ssh_username = "ansible"
  # build.sh holds the build key in a private ssh-agent; there's no key file.
  ssh_agent_auth = true
  ssh_timeout    = "60m"

  # Builder options, not raw -machine/-cpu qemuargs: a raw -machine replaces the
  # builder's "-machine type=...,accel=..." and silently drops `accelerator`.
  machine_type = "q35"
  cpu_model    = "IvyBridge"
  qemuargs = [
    # The builder forwards the guest's SSH port on 0.0.0.0; keep it on loopback.
    ["-netdev", "user,id=user.0,hostfwd=tcp:127.0.0.1:{{ .SSHHostPort }}-:22"],
    # A per-build file rather than a fixed TCP port, so builds can run in
    # parallel. Follow the install with: tail -f output/<build>/serial.log
    ["-serial", "file:{{ .OutputDir }}/serial.log"],
    ["-display", "none"],
  ]

  # Install in UEFI mode, so that Anaconda sets up the UEFI bootloader (shim
  # and GRUB, on the EFI system partition); the kickstart adds GRUB for BIOS.
  # build.sh passes the firmware that comes with QEMU. Its variable store
  # isn't part of the image.
  efi_boot          = true
  efi_firmware_code = var.efi_firmware_code
  efi_firmware_vars = var.efi_firmware_vars
  efi_drop_efivars  = true

  cdrom_interface = "ide"
  net_device      = "virtio-net"

  disk_size          = "20480M"
  disk_interface     = "virtio-scsi"
  disk_discard       = "unmap"
  disk_detect_zeroes = "unmap"

  # The qcow2 is only finalize.sh's input, which converts it to raw at once:
  # recompressing it (another full copy of the disk) would only cost time.
  disk_compression = false
  skip_compaction  = true

  format           = "qcow2"
  output_directory = "output/alma_9_${local.build_id}"

  shutdown_command = "sudo systemctl poweroff"
  shutdown_timeout = "10m"
}

build {
  sources = ["source.qemu.alma9"]

  # Build evidence only (scripts/guest/collect-evidence.sh), not part of the image:
  # a commit, release or time inside the image would make two builds of the
  # same inputs differ.
  provisioner "file" {
    content     = <<-YAML
git_hash: "${var.git_hash}"
release: "${var.release}"
timestamp: "${local.timestamp}"
source: "${source.name}"
packer_version: "${packer.version}"
rpms: "${var.rpm_repo_url != "" ? "locked" : "unlocked"}"
YAML
    destination = "/tmp/build_info.yaml"
  }

  provisioner "shell" {
    execute_command = "{{ .Vars }} bash '{{ .Path }}'"
    script          = "${path.root}/scripts/guest/check-guest-agent.sh"
  }

  # The CIS scan and remediation (see the script).
  provisioner "shell" {
    execute_command = "{{ .Vars }} sudo -E bash '{{ .Path }}'"
    environment_vars = [
      "DATASTREAM=/usr/share/xml/scap/ssg/content/ssg-almalinux9-ds.xml",
    ]
    script = "${path.root}/scripts/guest/cis-scan.sh"
  }

  # The CIS scan remounts /tmp noexec, so later scripts run via bash, not exec.
  provisioner "shell" {
    execute_command = "{{ .Vars }} sudo -E bash '{{ .Path }}'"
    script          = "${path.root}/scripts/guest/check-sshd.sh"
  }

  # After the CIS scan, which can install packages too.
  provisioner "shell" {
    execute_command = "{{ .Vars }} sudo -E bash '{{ .Path }}'"
    script          = "${path.root}/scripts/guest/check-signatures.sh"
  }

  provisioner "shell" {
    execute_command = "{{ .Vars }} sudo -E bash '{{ .Path }}'"
    script          = "${path.root}/scripts/guest/check-cloud-init-users.sh"
  }

  # The scan's tools are only for the build. After the checks, and before
  # collect-evidence.sh lists the image's packages (see the script).
  provisioner "shell" {
    execute_command = "{{ .Vars }} sudo -E bash '{{ .Path }}'"
    script          = "${path.root}/scripts/guest/remove-scan-tools.sh"
  }

  provisioner "shell" {
    execute_command = "{{ .Vars }} sudo -E bash '{{ .Path }}'"
    script          = "${path.root}/scripts/guest/collect-evidence.sh"
  }

  provisioner "file" {
    direction   = "download"
    source      = "/tmp/build-evidence/"
    destination = "output/alma_9_${local.build_id}/"
  }

  # Must stay last: everything above creates per-instance state.
  provisioner "shell" {
    execute_command = "{{ .Vars }} sudo -E bash '{{ .Path }}'"
    script          = "${path.root}/scripts/guest/seal.sh"
  }

  # scripts/build/finalize.sh turns the qcow2 into the VHD, after normalizing what
  # the VM wrote while it shut down (see there), and writes SHA256SUMS.
  post-processor "shell-local" {
    inline = [
      "${path.root}/scripts/build/finalize.sh output/alma_9_${local.build_id} alma9",
    ]
  }
}
