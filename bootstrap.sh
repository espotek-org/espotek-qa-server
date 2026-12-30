#!/bin/bash
# Turn the controller VM (host/controller.sh) into the Labrador QA tester: the harness, the
# results site, its Cloudflare tunnel and the services that start runs. Run it inside the VM
# from a checkout of this repo, as its admin account (qa). Idempotent: rerun it after
# `git pull` to deploy changes.
#
#   ./bootstrap.sh --tunnel-credentials <file.json>   # first run on a new tester
#   ./bootstrap.sh                                    # later runs
#
# The tunnel credentials file comes from `cloudflared tunnel create` (see README.md). Without one
# the tester still works; only the public address doesn't.
set -euo pipefail

QA_HOME=/srv/espotek-qa
WEB_USER=qaweb
WEB_PORT=8890
HOSTNAME_PUBLIC=qa-results.espotek.com
ADMIN_USER=$(id -un)
REPO_DIR=$(cd "$(dirname "$0")" && pwd)

T0=$(date +%s)
step() { printf '\n==> [%4ss] %s\n' "$(( $(date +%s) - T0 ))" "$*"; }
die() { echo "bootstrap: error: $*" >&2; exit 1; }
# Random hex secret of $1 characters (finite output, so no SIGPIPE under pipefail).
rand() { openssl rand -hex 64 | cut -c "1-$1"; }

[ "$ADMIN_USER" != root ] || die "run as an admin account, not root"
sudo -n true || die "needs sudo without a password"

# A deploy goes before the run queue (CLAUDE.md, "How a run works"): it holds the hold lock for
# the whole of this script, so the dispatcher starts nothing from the queue meanwhile, and first
# waits for the run in progress to end, at most 75 min (longer than a low-priority run can last).
if [ -z "${QA_BOOTSTRAP_HOLDING:-}" ]; then
  sudo install -d -o "$ADMIN_USER" -g "$ADMIN_USER" -m 755 "$QA_HOME"
  mkdir -p "$QA_HOME/state"
  exec env QA_BOOTSTRAP_HOLDING=1 flock --wait 4500 --verbose "$QA_HOME/state/hold.lock" "$0" "$@"
fi
flock --wait 4500 --verbose "$QA_HOME/state/run.lock" true || die "waited 75 min for the run in progress; rerun later"

TUNNEL_CREDS=""
while [ $# -gt 0 ]; do
  case "$1" in
    --tunnel-credentials) TUNNEL_CREDS=$2; shift 2 ;;
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

step "Packages"
if [ ! -f /etc/apt/sources.list.d/cloudflared.list ]; then
  sudo install -d -m 755 /etc/apt/keyrings
  curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg | sudo tee /etc/apt/keyrings/cloudflare-main.gpg >/dev/null
  echo "deb [signed-by=/etc/apt/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" \
    | sudo tee /etc/apt/sources.list.d/cloudflared.list >/dev/null
  sudo apt-get update -q
fi
# 7zip reads Windows' ISOs and Mesa's archive; xorriso writes the unattended installs' CDs.
sudo DEBIAN_FRONTEND=noninteractive apt-get install -y -q 7zip acl cloudflared openssh-client rsync xorriso
if [ ! -x /usr/local/bin/uv ]; then
  curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi

step "Directories under $QA_HOME"
mkdir -p "$QA_HOME"/{app,python,results.noindex,state,logs,cache,work,builds,requests}
mkdir -p -m 700 "$QA_HOME"/{secrets,ssh}
chmod 700 "$QA_HOME"/{secrets,ssh}
chmod 755 "$QA_HOME"/{app,python,results.noindex,state,logs,cache,work,requests}

step "Deploy this checkout to $QA_HOME/app"
# A QA run, an image build or a VM shell runs the code in $QA_HOME/app, so the deploy holds the
# run and VM locks while it replaces it, and stops if either is held.
export QA_HOME REPO_DIR
flock --nonblock "$QA_HOME/state/run.lock" flock --nonblock "$QA_HOME/state/vm.lock" bash -euo pipefail -c '
  rsync -a --delete --exclude .git --exclude .venv --exclude __pycache__ --exclude .pytest_cache \
    --exclude config.toml "$REPO_DIR"/ "$QA_HOME/app/"
  chmod -R go+rX "$QA_HOME/app"
  cd "$QA_HOME/app"
  UV_PYTHON_INSTALL_DIR="$QA_HOME/python" UV_CACHE_DIR="$QA_HOME/cache/uv" \
    /usr/local/bin/uv sync --quiet --no-dev --python 3.12
  chmod -R go+rX "$QA_HOME/app/.venv" "$QA_HOME/python"
' || die "couldn't replace the deployed app; if a QA run, image build or VM shell is using it, rerun once it has finished"
sudo ln -sf "$QA_HOME/app/.venv/bin/qa" /usr/local/bin/qa
# The forced command of the QA bot's deploy key (CLAUDE.md, "Deploying to the tester").
sudo install -o root -g root -m 755 "$REPO_DIR/scripts/qa-deploy" /usr/local/bin/qa-deploy

step "Host config ($QA_HOME/config.toml)"
if [ ! -f "$QA_HOME/config.toml" ]; then
  (umask 077; sed "s/{{WINDOWS_PASSWORD}}/$(rand 20)/" "$REPO_DIR/config.example.toml" > "$QA_HOME/config.toml")
  echo "wrote a new config.toml"
fi

step "SSH keys: one for the guests, one for the VM host's qa_vm.py"
[ -f "$QA_HOME/ssh/id_ed25519" ] || ssh-keygen -q -t ed25519 -N "" -C "espotek-qa-vms" -f "$QA_HOME/ssh/id_ed25519"
[ -f "$QA_HOME/ssh/host_ed25519" ] || ssh-keygen -q -t ed25519 -N "" -C "qa-controller" -f "$QA_HOME/ssh/host_ed25519"
if [ ! -s "$QA_HOME/ssh/host_known_hosts" ]; then
  ssh-keyscan -t ed25519 10.0.2.2 2>/dev/null > "$QA_HOME/ssh/host_known_hosts"
fi
/usr/local/bin/qa platforms >/dev/null || die "config.toml doesn't load; config.example.toml shows the keys it needs"
/usr/local/bin/qa platforms --missing >/dev/null || die "the VM host doesn't take this controller's key. On the host:
  sudo host/allow-controller.sh '$(cat "$QA_HOME/ssh/host_ed25519.pub")'"

step "Unprivileged account '$WEB_USER' for the public-facing results site and tunnel"
id "$WEB_USER" >/dev/null 2>&1 || sudo useradd --system --create-home --home-dir "/var/lib/$WEB_USER" --shell /usr/sbin/nologin "$WEB_USER"
WEB_HOME=$(getent passwd "$WEB_USER" | cut -d: -f6)
sudo install -d -o "$WEB_USER" -g "$WEB_USER" -m 700 "$WEB_HOME" "$WEB_HOME/.cloudflared"

step "Spool $QA_HOME/requests: '$WEB_USER' may add request files, which only qa dispatch acts on"
setfacl --remove-all "$QA_HOME/requests"
setfacl -m "u:$WEB_USER:rwx" "$QA_HOME/requests"

step "API key that queueing, cancelling and stopping on the results site need"
# $QA_HOME/secrets/queue-key is the original (admin only), and '$WEB_USER' gets a copy. To change
# the key, delete the original, rerun this, and give the new one to everything that uses it.
if [ ! -f "$QA_HOME/secrets/queue-key" ]; then
  (umask 077; rand 48 > "$QA_HOME/secrets/queue-key")
  echo "wrote a new key to $QA_HOME/secrets/queue-key"
fi
WEB_KEY="$WEB_HOME/queue-key"
sudo install -o "$WEB_USER" -g "$WEB_USER" -m 400 "$QA_HOME/secrets/queue-key" "$WEB_KEY"

step "systemd services"
# Ubuntu installs security updates by itself, and needrestart then restarts every service that has an
# old library open. For these two that would stop the run they started.
sudo install -d /etc/needrestart/conf.d
echo '$nrconf{override_rc}->{qr(^espotek-qa-(poll|dispatch))} = 0;' | sudo tee /etc/needrestart/conf.d/espotek-qa.conf >/dev/null
unit() { sudo tee "/etc/systemd/system/$1" >/dev/null; }
unit espotek-qa-web.service <<EOF
[Unit]
Description=Labrador QA results site
[Service]
User=$WEB_USER
ExecStart=$QA_HOME/app/.venv/bin/qa web --results-dir $QA_HOME/results.noindex --port $WEB_PORT --spool-dir $QA_HOME/requests --key-file $WEB_KEY
Restart=always
RestartSec=3
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=$QA_HOME/requests
ProtectHome=yes
PrivateTmp=yes
InaccessiblePaths=$QA_HOME/secrets $QA_HOME/ssh
[Install]
WantedBy=multi-user.target
EOF
unit espotek-qa-tunnel.service <<EOF
[Unit]
Description=Cloudflare tunnel for $HOSTNAME_PUBLIC
Wants=network-online.target
After=network-online.target
[Service]
User=$WEB_USER
ExecStart=/usr/bin/cloudflared --no-autoupdate --config $WEB_HOME/.cloudflared/config.yml tunnel run
Restart=always
RestartSec=5
NoNewPrivileges=yes
ProtectSystem=strict
ProtectHome=yes
PrivateTmp=yes
InaccessiblePaths=$QA_HOME/secrets $QA_HOME/ssh
[Install]
WantedBy=multi-user.target
EOF
unit espotek-qa-poll.service <<EOF
[Unit]
Description=Test the Labrador release if it changed
[Service]
Type=oneshot
User=$ADMIN_USER
ExecStart=/usr/local/bin/qa poll
# 143: stopped on request, which qa stop does by design
SuccessExitStatus=143
TimeoutStartSec=infinity
EOF
unit espotek-qa-poll.timer <<EOF
[Unit]
Description=Look for a new Labrador release every 15 minutes
[Timer]
OnBootSec=2min
OnUnitInactiveSec=15min
[Install]
WantedBy=timers.target
EOF
unit espotek-qa-tidy.service <<EOF
[Unit]
Description=Compress and delete old Labrador QA results
[Service]
Type=oneshot
User=$ADMIN_USER
Nice=10
ExecStart=/usr/local/bin/qa tidy
TimeoutStartSec=infinity
EOF
unit espotek-qa-tidy.timer <<EOF
[Unit]
Description=Tidy old Labrador QA results every hour
[Timer]
OnBootSec=30min
OnUnitInactiveSec=1h
[Install]
WantedBy=timers.target
EOF
# Starts whenever the spool has a file in it and at boot (so a queue left by a reboot carries on),
# and again if it crashes; it exits by itself once the spool and the queue are empty. KillMode
# leaves the run it started alone when only the dispatcher stops.
unit espotek-qa-dispatch.service <<EOF
[Unit]
Description=Act on the Labrador QA queue
[Service]
User=$ADMIN_USER
ExecStart=/usr/local/bin/qa dispatch
Restart=on-failure
RestartSec=10
KillMode=process
[Install]
WantedBy=multi-user.target
EOF
unit espotek-qa-dispatch.path <<EOF
[Unit]
Description=Start the QA dispatcher when a request arrives
[Path]
DirectoryNotEmpty=$QA_HOME/requests
[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload

step "Cloudflare tunnel for $HOSTNAME_PUBLIC"
if [ -n "$TUNNEL_CREDS" ]; then
  tid=$(sed -n 's/.*"TunnelID":"\([^"]*\)".*/\1/p' "$TUNNEL_CREDS")
  [ -n "$tid" ] || die "$TUNNEL_CREDS has no TunnelID"
  sudo install -o "$WEB_USER" -g "$WEB_USER" -m 600 "$TUNNEL_CREDS" "$WEB_HOME/.cloudflared/$tid.json"
  sudo tee "$WEB_HOME/.cloudflared/config.yml" >/dev/null <<EOF
tunnel: $tid
credentials-file: $WEB_HOME/.cloudflared/$tid.json
ingress:
  - hostname: $HOSTNAME_PUBLIC
    service: http://127.0.0.1:$WEB_PORT
  - service: http_status:404
EOF
fi
if sudo test -f "$WEB_HOME/.cloudflared/config.yml"; then
  sudo systemctl enable --now espotek-qa-tunnel.service
else
  echo "no tunnel credentials yet, so the site isn't public: pass --tunnel-credentials <file> (README.md)"
fi

step "Checking the results site"
# Restarted every time, because Flask keeps the templates it has loaded.
sudo systemctl enable --quiet espotek-qa-web.service
sudo systemctl restart espotek-qa-web.service
for _ in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:$WEB_PORT/healthz" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "http://127.0.0.1:$WEB_PORT/healthz" >/dev/null || die "the results site isn't answering on 127.0.0.1:$WEB_PORT; see journalctl -u espotek-qa-web"
echo "results site up on 127.0.0.1:$WEB_PORT"
# Only now: what it compresses, only a site running this version can show.
sudo systemctl enable --quiet --now espotek-qa-tidy.timer

step "Done"
missing=$(/usr/local/bin/qa platforms --missing | tr '\n' ' ')
[ -z "$missing" ] || echo "still without a golden image: $missing(qa vm build <platform>)"
if systemctl is-enabled --quiet espotek-qa-poll.timer; then
  # Restart the dispatcher, so that the code just deployed runs the queue. With requests waiting it
  # never exits by itself: on 26 December 2026 one from before a deploy was still in charge after it.
  # It has no run going (this script waited for that, and holds the hold lock), but needs a moment to
  # record how the last one ended.
  for _ in $(seq 1 15); do
    grep -qs '"status": "running"' "$QA_HOME/state/queue.json" || break
    sleep 1
  done
  sudo systemctl restart espotek-qa-dispatch.service
else
  echo "nothing starts runs yet. Once a run by hand passes:"
  echo "  sudo systemctl enable --now espotek-qa-poll.timer espotek-qa-dispatch.path espotek-qa-dispatch.service"
fi
