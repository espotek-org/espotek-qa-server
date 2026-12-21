#!/bin/bash
# Let the QA controller's key use the VM host, for host/qa_vm.py's requests and nothing else.
# Run as root on the host: host/allow-controller.sh '<the controller's host_ed25519.pub>'
# It replaces the key of any earlier controller.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "run as root" >&2; exit 1; }
key='^ssh-ed25519 [A-Za-z0-9+/=]+( [A-Za-z0-9._@-]+)?$'
[[ $# = 1 && $1 =~ $key ]] || { echo "usage: $0 '<ssh-ed25519 public key>'" >&2; exit 2; }
install -d -o qactl -g qactl -m 700 /var/lib/qactl/.ssh
printf 'restrict,from="127.0.0.1",command="sudo -n /usr/local/lib/espotek-qa/qa_vm.py ctl \\"$SSH_ORIGINAL_COMMAND\\"" %s\n' "$1" \
  > /var/lib/qactl/.ssh/authorized_keys
chown qactl:qactl /var/lib/qactl/.ssh/authorized_keys
chmod 600 /var/lib/qactl/.ssh/authorized_keys
