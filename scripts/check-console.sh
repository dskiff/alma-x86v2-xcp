#!/bin/bash
# Fail the build if the image would write to a serial port. On XCP-ng a
# serial console delays boot by seconds per secondary vCPU (see the bootloader
# command in http/storage.ks.pkrtpl). The installer boots with console=ttyS0
# for the build's serial.log, and Anaconda carries that into the installed
# system unless the kickstart's %post removes it, so check what this boot
# (the image's first) got, and what later boots and later kernels will get.
set -eux -o pipefail

files=(/proc/cmdline /etc/default/grub /boot/grub2/grub.cfg /boot/loader/entries/*.conf)
for optional in /etc/kernel/cmdline /boot/grub2/grubenv; do
  if [[ -e "${optional}" ]]; then files+=("${optional}"); fi
done

# The kernel's console, then GRUB's own: its settings in /etc/default/grub,
# and the commands grub2-mkconfig makes of them in grub.cfg.
serial='console=ttyS|^GRUB_SERIAL_COMMAND=|^GRUB_TERMINAL.*=.*serial|^[[:space:]]*serial([[:space:]]|$)|^[[:space:]]*terminal_(input|output)[[:space:]].*serial'
if grep -nE "${serial}" "${files[@]}"; then
  echo "ERROR: the image is configured to use a serial console" >&2
  exit 1
fi

# The console the kickstart asks for must still be there.
grep -qw 'console=tty0' /proc/cmdline

# systemd starts a login prompt on each serial console the kernel has.
if systemctl is-active --quiet 'serial-getty@*.service'; then
  echo "ERROR: a serial login prompt is running" >&2
  systemctl list-units 'serial-getty@*.service' >&2
  exit 1
fi
