#!/bin/bash
# Set up a Linux KVM host for the Labrador QA VMs: the users, the control script, the sandboxing
# and the network fence. Run as root from a checkout of this repo; safe to run again.
#
#   sudo host/setup.sh
#
# It creates no VM. README.md has the steps that follow: the controller VM (host/controller.sh),
# then `qa vm build <platform>` from inside it, and the macOS image, which is made by hand.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
LIB=/usr/local/lib/espotek-qa
VMS=/var/lib/qa-vms
NAMES=$(sed -n '/^VMS = {/,/^}/s/^    "\([a-z0-9-]*\)": Vm(.*/\1/p' "$HERE/qa_vm.py")

step() { printf '\n==> %s\n' "$*"; }
die() { echo "setup: error: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root"
# Nothing here is changed under a test VM, and none starts until this ends: qa_vm.py takes the same lock.
exec 9>>/run/qa-vm.lock
flock -w 120 9 || die "another change to the VMs is going on (/run/qa-vm.lock)"
up=$(systemctl list-units 'qa-vm@*' --state=active,activating,deactivating --plain --no-legend)
[ -z "$up" ] || die "a test VM is running, so a QA run may be going on: $up"
[ -n "$NAMES" ] || die "found no VMs in qa_vm.py"
grep -q '^flags.* vmx ' /proc/cpuinfo || die "this CPU has no VT-x (the macOS guest needs an Intel one)"

step "Packages"
DEBIAN_FRONTEND=noninteractive apt-get install -y -q qemu-system-x86 qemu-utils ovmf nftables apparmor cloud-image-utils libusb-1.0-0 libusbredirhost1t64

step "Users: one per test VM, one for the controller VM, one for the board, and qactl, which the controller logs in as"
getent group labrador >/dev/null || groupadd --system labrador
getent group qavm >/dev/null || groupadd --system qavm
for name in $NAMES; do
  id "qavm-$name" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin --gid qavm "qavm-$name"
  install -d -o root -g qavm -m 750 "$VMS/$name"
  for d in run build; do install -d -o "qavm-$name" -g qavm -m 700 "$VMS/$name/$d"; done
done
id vmqacontroller >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin --user-group vmqacontroller
install -d -o vmqacontroller -g vmqacontroller -m 700 /var/lib/qa-controller
id qaboard >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin --gid qavm --groups labrador qaboard
id qactl >/dev/null 2>&1 || useradd --system --home-dir /var/lib/qactl --create-home --shell /bin/sh qactl

step "Control script, services and sandboxing"
install -d -m 755 "$LIB" /etc/espotek-qa
install -m 755 "$HERE/qa_vm.py" "$HERE/labrador_board.py" "$HERE/relay.py" "$HERE/controller-poweroff" "$LIB/"
install -m 644 "$HERE/system-qa.slice" "$HERE/qa-vm@.service" "$HERE/qa-board.service" "$HERE/qa-controller.service" \
  "$HERE/qa-unplug.service" "$HERE/qa-relay-off.service" /etc/systemd/system/
printf 'nameserver 1.1.1.1\nnameserver 1.0.0.1\n' > /etc/espotek-qa/resolv.conf
for p in qa-vm qa-controller; do
  install -m 644 "$HERE/$p.apparmor" "/etc/apparmor.d/$p"
  apparmor_parser -r "/etc/apparmor.d/$p"
done
systemctl daemon-reload
new=$(mktemp)
echo 'qactl ALL=(root) NOPASSWD: /usr/local/lib/espotek-qa/qa_vm.py ctl *' > "$new"
visudo -cqf "$new"
install -m 440 "$new" /etc/sudoers.d/espotek-qa
rm -f "$new"

step "The board and its relay belong to group labrador, and no guest gets virtualisation of its own"
cat > /etc/udev/rules.d/70-labrador-qa.rules <<'RULE'
# Labrador (application, DFU bootloader, legacy): for qa-board.service, which lends it to the QA test VMs
SUBSYSTEM=="usb", ENV{DEVTYPE}=="usb_device", ATTR{idVendor}=="03eb", ATTR{idProduct}=="ba94|2fe4|a000", MODE="0660", GROUP="labrador"
# The USB relay that can cut its power (relay.py)
SUBSYSTEM=="hidraw", ATTRS{idVendor}=="5131", ATTRS{idProduct}=="2007", MODE="0660", GROUP="labrador"
RULE
udevadm control --reload
udevadm trigger --subsystem-match=usb --attr-match=idVendor=03eb
udevadm trigger --subsystem-match=hidraw
echo 'options kvm_intel nested=0' > /etc/modprobe.d/espotek-qa.conf

systemctl enable qa-board.service qa-relay-off.service
systemctl restart qa-board.service  # with what was just installed

step "Nothing runs before the test VM that this machine has no use for"
# Ubuntu Server starts multipathd (disks with several paths, as in a SAN) at real-time priority, before any guest's
# CPUs. It held one up for 418 ms on 2026-12-27; a Windows guest loses USB frames after 32. Desktop doesn't have it.
if systemctl cat multipathd.service >/dev/null 2>&1; then systemctl disable --now multipathd.socket multipathd.service; fi

step "Automatic upgrades don't restart the VMs"
# Ubuntu installs security updates by itself, and needrestart then restarts every service that has an
# old library open. For these that would end a run and take the results site down with it. A test VM
# gets the new libraries at its next start, the controller and the board's service at the next reboot.
install -d /etc/needrestart/conf.d
echo '$nrconf{override_rc}->{qr(^qa-)} = 0;' > /etc/needrestart/conf.d/espotek-qa.conf

step "Network fence"
install -d /etc/nftables.d
install -m 755 "$HERE/qa-vms.nft" /etc/nftables.d/qa-vms.nft
grep -qF 'include "/etc/nftables.d/*.nft"' /etc/nftables.conf || echo 'include "/etc/nftables.d/*.nft"' >> /etc/nftables.conf
nft -f /etc/nftables.d/qa-vms.nft
systemctl enable nftables

step "Done"
[ "$(cat /sys/module/kvm_intel/parameters/nested)" = N ] || echo "nested virtualisation goes off with the next reboot"
