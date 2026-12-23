#!/bin/bash
# Create the QA controller VM on a host set up with host/setup.sh, and start it. Run as root:
#
#   sudo host/controller.sh <file of ssh public keys that may log in as qa>
#
# It refuses to touch an existing controller, which holds the results and the secrets. Afterwards:
# ssh -p 2241 qa@127.0.0.1 on the host.
set -euo pipefail

HERE=$(cd "$(dirname "$0")" && pwd)
DIR=/var/lib/qa-controller
SERIES=26.04
BASE=https://cloud-images.ubuntu.com/releases/$SERIES/release
IMAGE=ubuntu-$SERIES-server-cloudimg-amd64.img
DISK_GB=80

die() { echo "controller: error: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root"
[ $# = 1 ] && [ -s "$1" ] || die "usage: controller.sh <file of ssh public keys>"
id vmqacontroller >/dev/null 2>&1 || die "run host/setup.sh first"
[ ! -e "$DIR/disk.qcow2" ] || die "$DIR/disk.qcow2 exists"

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
curl -fsSL --retry 3 -o "$tmp/$IMAGE" "$BASE/$IMAGE"
curl -fsSL --retry 3 -o "$tmp/SHA256SUMS" "$BASE/SHA256SUMS"
(cd "$tmp" && grep "\*$IMAGE\$" SHA256SUMS | sha256sum -c -)
qemu-img convert -f qcow2 -O qcow2 "$tmp/$IMAGE" "$tmp/disk.qcow2"
qemu-img resize -q "$tmp/disk.qcow2" "${DISK_GB}G"

keys=$(grep -E '^(ssh-|ecdsa-|sk-)' "$1" | sed 's/^/      - /')
[ -n "$keys" ] || die "$1 has no ssh public keys"
awk -v keys="$keys" '/^\{\{SSH_KEYS\}\}$/ { print keys; next } { print }' "$HERE/controller/user-data" > "$tmp/user-data"
printf 'instance-id: qa-controller-%s\nlocal-hostname: qa-controller\n' "$(date +%s)" > "$tmp/meta-data"
cloud-localds "$tmp/seed.img" "$tmp/user-data" "$tmp/meta-data"

install -o vmqacontroller -g vmqacontroller -m 600 "$tmp/seed.img" "$DIR/seed.img"
install -o vmqacontroller -g vmqacontroller -m 600 "$tmp/disk.qcow2" "$DIR/disk.qcow2"
systemctl enable --now qa-controller.service
echo "controller: started; it provisions itself on its first boot (a few minutes)"
