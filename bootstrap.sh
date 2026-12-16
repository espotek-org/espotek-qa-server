#!/bin/bash
# Turn this MacBook into a Labrador QA tester. Run it from a checkout of this
# repo, as an admin account that can sudo, with the Labrador plugged in.
# Idempotent: rerun it after `git pull` to deploy changes.
#
#   ./bootstrap.sh --tunnel-credentials <file.json>   # first run on a new machine
#   ./bootstrap.sh                                    # later runs
#
# The tunnel credentials file comes from `cloudflared tunnel create` (see
# README.md). Moving the tester to another MacBook: copy
# /Users/qaweb/.cloudflared/<tunnel-id>.json from the old tester and pass it here.
set -euo pipefail

QA_HOME=/Users/Shared/espotek-qa

# A deploy goes before the run queue (CLAUDE.md, "How a run works"): it holds the hold lock
# for the whole of this script, so the dispatcher starts nothing from the queue meanwhile, and
# first waits for the run in progress to end, at most 75 min (longer than a low-priority run
# can last). The script runs again as a child of this perl, which holds the lock until the
# child exits. macOS has no flock(1), so perl takes it (flock(2), like Python's fcntl.flock).
if [ -z "${QA_BOOTSTRAP_HOLDING:-}" ]; then
  mkdir -p "$QA_HOME/state"
  QA_BOOTSTRAP_HOLDING=1 exec perl -MFcntl=:flock -e '
    my ($hold, $run, @cmd) = @ARGV;
    my $deadline = time + 75 * 60;
    sub wait_for {
      my ($path, $what, $keep) = @_;
      open(my $fh, ">>", $path) or die "bootstrap: error: $path: $!\n";
      my $said = 0;
      until (flock($fh, LOCK_EX | LOCK_NB)) {
        die "bootstrap: error: waited 75 min for $what; rerun later\n" if time > $deadline;
        if (time - $said >= 60) { print STDERR "bootstrap: waiting for $what\n"; $said = time; }
        sleep 5;
      }
      flock($fh, LOCK_UN) unless $keep;
      return $fh;
    }
    my $held = wait_for($hold, "the hold lock (a new release being tested, a run started by hand, or another deploy)", 1);
    wait_for($run, "the QA run in progress to end (nothing new starts from the queue meanwhile)", 0);
    my $rc = system(@cmd);
    exit($rc == -1 ? 1 : ($rc & 127) ? 128 + ($rc & 127) : $rc >> 8);
  ' "$QA_HOME/state/hold.lock" "$QA_HOME/state/run.lock" "$0" "$@"
fi

WEB_USER=qaweb
MAC_USER=qamac
WEB_PORT=8890
HOSTNAME_PUBLIC=qa-results.espotek.com
ADMIN_USER=$(id -un)
REPO_DIR=$(cd "$(dirname "$0")" && pwd)
TUNNEL_CREDS=""
SKIP_VMS=0

while [ $# -gt 0 ]; do
  case "$1" in
    --tunnel-credentials) TUNNEL_CREDS=$2; shift 2 ;;
    --skip-vms) SKIP_VMS=1; shift ;;  # build golden images later with `qa vm build <platform>`
    *) echo "unknown argument: $1" >&2; exit 2 ;;
  esac
done

T0=$(date +%s)
step() { printf '\n==> [%4ss] %s\n' "$(( $(date +%s) - T0 ))" "$*"; }
die() { echo "bootstrap: error: $*" >&2; exit 1; }
# Random hex secret of $1 characters (finite output, so no SIGPIPE under pipefail).
rand() { openssl rand -hex 64 | cut -c "1-$1"; }

[ "$(uname -s)" = Darwin ] || die "this is for macOS hosts"
[ "$ADMIN_USER" != root ] || die "run as an admin account, not root"
sudo -n true 2>/dev/null || sudo -v || die "needs sudo"

step "Power: never sleep, restart after power loss"
sudo pmset -a sleep 0 disksleep 0 womp 1 autorestart 1

step "Xcode Command Line Tools"
if ! xcode-select -p >/dev/null 2>&1; then
  sudo touch /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
  label=$(softwareupdate -l 2>/dev/null | sed -n 's/^\* Label: \(Command Line Tools for Xcode-.*\)$/\1/p' | sort -V | tail -1)
  [ -n "$label" ] || die "softwareupdate offers no Command Line Tools package"
  echo "installing $label (a large download)"
  sudo softwareupdate -i "$label" --verbose
  sudo rm -f /tmp/.com.apple.dt.CommandLineTools.installondemand.in-progress
fi
xcode-select -p

step "MacPorts (Homebrew no longer installs on Intel Macs, so this project uses MacPorts on every host)"
if [ ! -x /opt/local/bin/port ]; then
  major=$(sw_vers -productVersion | cut -d. -f1)
  case "$major" in
    13) name=Ventura ;; 14) name=Sonoma ;; 15) name=Sequoia ;; 26) name=Tahoe ;;
    *) die "no MacPorts installer mapping for macOS $major; add it here" ;;
  esac
  ver=$(curl -fsSL https://api.github.com/repos/macports/macports-base/releases/latest | sed -n 's/.*"tag_name": "v\([0-9.]*\)".*/\1/p')
  [ -n "$ver" ] || die "could not find the latest MacPorts version"
  pkg="MacPorts-$ver-$major-$name.pkg"
  tmp=$(mktemp -d)
  curl -fsSL -o "$tmp/$pkg" "https://github.com/macports/macports-base/releases/download/v$ver/$pkg"
  pkgutil --check-signature "$tmp/$pkg" | grep "trusted by the Apple notary service" > /dev/null || die "$pkg is not notarized"
  sudo installer -pkg "$tmp/$pkg" -target /
  rm -rf "$tmp"
fi
sudo /opt/local/bin/port -q selfupdate

step "cloudflared from MacPorts"
sudo /opt/local/bin/port -N install cloudflared
/opt/local/bin/cloudflared --version

step "xorriso from MacPorts (remasters the Debian installer ISO for linux-i386's golden image)"
sudo /opt/local/bin/port -N install xorriso
/opt/local/bin/xorriso -version | head -1

step "VMware Fusion (runs the Linux and Windows VMs)"
FUSION="/Applications/VMware Fusion.app"
[ -x "$FUSION/Contents/Library/vmrun" ] || die "VMware Fusion isn't installed. It's free for any use but sits behind a Broadcom login: download it in a browser, install it, open it once from the Dock, then rerun bootstrap.sh"
codesign --verify --deep --strict "$FUSION" || die "$FUSION has a broken code signature"
# grep reads all of its input (no -q): under pipefail, grep -q exiting at its first match
# can kill the writer with SIGPIPE and fail the check at random.
codesign -dv "$FUSION" 2>&1 | grep "TeamIdentifier=EG7KH642X6" > /dev/null || die "$FUSION isn't signed by VMware, Inc. (EG7KH642X6)"
# Fusion sets up its NAT network on its first GUI launch; until then vmrun can't start a VM.
[ -f "/Library/Preferences/VMware Fusion/vmnet8/dhcpd.conf" ] || die "open VMware Fusion once from the Dock (it sets up its networking on first launch), then rerun bootstrap.sh"
"$FUSION/Contents/Library/vmrun" list | head -1

step "uv (shared by every account)"
if [ ! -x /usr/local/bin/uv ]; then
  sudo mkdir -p /usr/local/bin
  curl -LsSf https://astral.sh/uv/install.sh | sudo env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi
/usr/local/bin/uv --version

step "Directories under $QA_HOME"
sudo mkdir -p "$QA_HOME"
sudo chown "$ADMIN_USER":staff "$QA_HOME"
chmod 755 "$QA_HOME"
# The results directory's name ends in .noindex so that Spotlight doesn't index what a run
# writes there while a VM needs the CPU (FINDINGS.md, 2026-11-29).
mkdir -p "$QA_HOME"/{app,python,results.noindex,state,logs,cache,work,requests}
mkdir -p -m 700 "$QA_HOME"/{secrets,ssh,vms}
chmod 755 "$QA_HOME"/{app,python,results.noindex,state,logs,cache,work,requests}
touch /Users/Shared/labrador-board.lock
chmod 666 /Users/Shared/labrador-board.lock

step "Deploy this checkout to $QA_HOME/app"
# A QA run, an image build or a VM shell runs the code in $QA_HOME/app, so the deploy holds the
# run and VM locks (the ones the runner takes, flock(2) like Python's fcntl.flock) while it
# replaces it, and stops if either is held. macOS has no flock(1), so perl takes them.
export QA_HOME REPO_DIR
perl -MFcntl=:flock -e '
  for my $path (@ARGV[0, 1]) {
    open(my $fh, ">>", $path) or die "$path: $!\n";
    flock($fh, LOCK_EX | LOCK_NB) or die "bootstrap: error: $path is held: a QA run, image build or VM shell is using the deployed app; rerun once it has finished\n";
    push @held, $fh;
  }
  exit(system(@ARGV[2 .. $#ARGV]) == 0 ? 0 : 1);
' "$QA_HOME/state/run.lock" "$QA_HOME/state/vm.lock" bash -euo pipefail -c '
  rsync -a --delete --exclude .git --exclude .venv --exclude __pycache__ --exclude .pytest_cache \
    --exclude config.toml "$REPO_DIR"/ "$QA_HOME/app/"
  chmod -R go+rX "$QA_HOME/app"
  (cd "$QA_HOME/app" && UV_PYTHON_INSTALL_DIR="$QA_HOME/python" UV_CACHE_DIR="$QA_HOME/cache/uv" \
    /usr/local/bin/uv sync --quiet --python 3.12)
  chmod -R go+rX "$QA_HOME/app/.venv" "$QA_HOME/python"
'
sudo ln -sf "$QA_HOME/app/.venv/bin/qa" /usr/local/bin/qa
# The forced command of the QA bot's deploy key (CLAUDE.md, "Deploying to the tester"). root's,
# so that a build under test can't rewrite what that key runs.
sudo install -o root -g wheel -m 755 "$REPO_DIR/scripts/qa-deploy" /usr/local/bin/qa-deploy

step "SSH key the runner uses to reach its VMs"
[ -f "$QA_HOME/ssh/id_ed25519" ] || ssh-keygen -q -t ed25519 -N "" -C "espotek-qa-vms" -f "$QA_HOME/ssh/id_ed25519"

step "Host config ($QA_HOME/config.toml)"
if [ ! -f "$QA_HOME/config.toml" ]; then
  winpw=$(rand 20)
  sed "s/{{WINDOWS_PASSWORD}}/$winpw/" "$REPO_DIR/config.example.toml" > "$QA_HOME/config.toml"
  chmod 600 "$QA_HOME/config.toml"
  echo "wrote a new config.toml"
fi

step "Unprivileged account '$WEB_USER' for the public-facing results site and tunnel"
if ! id "$WEB_USER" >/dev/null 2>&1; then
  sudo sysadminctl -addUser "$WEB_USER" -fullName "Labrador QA web" -shell /usr/bin/false \
    -password "$(rand 32)" 2>&1 | grep -v -i "secure token" || true
  id "$WEB_USER" >/dev/null || die "could not create $WEB_USER"
  sudo dscl . create "/Users/$WEB_USER" IsHidden 1
fi
WEB_HOME=$(dscl . -read "/Users/$WEB_USER" NFSHomeDirectory | awk '{print $2}')
sudo mkdir -p "$WEB_HOME/.cloudflared" "$WEB_HOME/Library/Logs"
sudo chown -R "$WEB_USER":staff "$WEB_HOME/.cloudflared" "$WEB_HOME/Library"
sudo chmod 700 "$WEB_HOME/.cloudflared"

step "Spool $QA_HOME/requests: '$WEB_USER' may add request files, which only qa dispatch acts on"
# An ACL for that one account rather than a group-writable directory: $MAC_USER, which runs the
# app under test, is in the same group. add_file creates a file and delete_child lets the site
# rename its temporary file into place; no add_subdirectory, so nothing but files can appear.
# chmod -N first, so that rerunning this leaves exactly one entry.
chmod -N "$QA_HOME/requests"
chmod +a "$WEB_USER allow list,search,add_file,delete_child,readattr,readextattr,readsecurity" "$QA_HOME/requests"
ls -led "$QA_HOME/requests"

step "API key that queueing, cancelling and stopping on the results site need"
# $QA_HOME/secrets/queue-key is the original (admin only). '$WEB_USER' gets a copy only it can
# read: $MAC_USER, which runs the app under test, is in the same group. To change the key,
# delete the original, rerun this, and give the new one to everything that uses it.
if [ ! -f "$QA_HOME/secrets/queue-key" ]; then
  (umask 077; rand 48 > "$QA_HOME/secrets/queue-key")
  echo "wrote a new key to $QA_HOME/secrets/queue-key"
fi
WEB_KEY="$WEB_HOME/.config/espotek-qa-queue-key"
sudo install -d -o "$WEB_USER" -g staff -m 700 "$WEB_HOME/.config"
sudo install -o "$WEB_USER" -g staff -m 400 "$QA_HOME/secrets/queue-key" "$WEB_KEY"

step "Cloudflare tunnel for $HOSTNAME_PUBLIC"
if [ -n "$TUNNEL_CREDS" ]; then
  tid=$(sed -n 's/.*"TunnelID":"\([^"]*\)".*/\1/p' "$TUNNEL_CREDS")
  [ -n "$tid" ] || die "$TUNNEL_CREDS has no TunnelID"
  sudo install -o "$WEB_USER" -g staff -m 600 "$TUNNEL_CREDS" "$WEB_HOME/.cloudflared/$tid.json"
fi
creds=$(sudo find "$WEB_HOME/.cloudflared" -name '*.json' | head -1)
[ -n "$creds" ] || die "no tunnel credentials yet; pass --tunnel-credentials <file> (README.md explains how to get one)"
tid=$(basename "$creds" .json)
sudo tee "$WEB_HOME/.cloudflared/config.yml" >/dev/null <<EOF
tunnel: $tid
credentials-file: $creds
no-autoupdate: true
ingress:
  - hostname: $HOSTNAME_PUBLIC
    service: http://127.0.0.1:$WEB_PORT
  - service: http_status:404
EOF
sudo chown "$WEB_USER":staff "$WEB_HOME/.cloudflared/config.yml"

step "Standard account '$MAC_USER' whose desktop the macOS target runs in"
if ! id "$MAC_USER" >/dev/null 2>&1; then
  rand 24 > "$QA_HOME/secrets/$MAC_USER-password"
  chmod 600 "$QA_HOME/secrets/$MAC_USER-password"
  sudo sysadminctl -addUser "$MAC_USER" -fullName "Labrador QA (macOS)" -shell /bin/bash \
    -password "$(cat "$QA_HOME/secrets/$MAC_USER-password")"
  id "$MAC_USER" >/dev/null || die "could not create $MAC_USER"
  sudo createhomedir -c -u "$MAC_USER" >/dev/null
fi
MAC_HOME=$(dscl . -read "/Users/$MAC_USER" NFSHomeDirectory | awk '{print $2}')
# The runner's guest commands are written for bash (as on the Linux guest); zsh
# errors on globs that match nothing.
sudo dscl . -create "/Users/$MAC_USER" UserShell /bin/bash
if dscl . -read /Groups/com.apple.access_ssh >/dev/null 2>&1; then
  sudo dseditgroup -o edit -a "$MAC_USER" -t user com.apple.access_ssh
fi
sudo mkdir -p "$MAC_HOME/.ssh"
sudo cp "$QA_HOME/ssh/id_ed25519.pub" "$MAC_HOME/.ssh/authorized_keys"
sudo chown -R "$MAC_USER":staff "$MAC_HOME/.ssh"
sudo chmod 700 "$MAC_HOME/.ssh"
sudo chmod 600 "$MAC_HOME/.ssh/authorized_keys"
# Its first login would otherwise open Setup Assistant (Apple ID, Siri, Screen Time...) over the desktop.
osver=$(sw_vers -productVersion); osbuild=$(sw_vers -buildVersion)
for key in DidSeeCloudSetup DidSeeSiriSetup DidSeePrivacy DidSeeScreenTime DidSeeAppearanceSetup \
           DidSeeAccessibility DidSeeTouchIDSetup DidSeeApplePaySetup DidSeeAvatarSetup DidSeeiCloudLoginForStorageServices \
           DidSeeActivationLock DidSeeTermsOfAddress DidSeeIntelligence; do
  sudo -u "$MAC_USER" defaults write com.apple.SetupAssistant "$key" -bool true
done
sudo -u "$MAC_USER" defaults write com.apple.SetupAssistant LastSeenCloudProductVersion "$osver"
sudo -u "$MAC_USER" defaults write com.apple.SetupAssistant LastSeenBuddyBuildVersion "$osbuild"
sudo -u "$MAC_USER" defaults write com.apple.SetupAssistant LastPreLoginTasksPerformedVersion "$osver"
sudo -u "$MAC_USER" defaults write com.apple.SetupAssistant LastPreLoginTasksPerformedBuild "$osbuild"
sudo -u "$MAC_USER" defaults -currentHost write com.apple.screensaver idleTime -int 0
# A tester reached over Tailscale must stay reachable when qamac is the one logged
# in: the standalone Tailscale app doesn't run before login, but its tailnet
# state is system-wide (/Library/Tailscale), so starting the app in qamac's
# session brings the same node up.
if [ -d /Applications/Tailscale.app ]; then
  sudo -u "$MAC_USER" defaults write io.tailscale.ipn.macsys AppIntroShown -bool true
  sudo mkdir -p "$MAC_HOME/Library/LaunchAgents"
  sudo tee "$MAC_HOME/Library/LaunchAgents/com.espotek.qa.tailscale.plist" >/dev/null <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.espotek.qa.tailscale</string>
  <key>ProgramArguments</key><array>
    <string>/usr/bin/open</string><string>-g</string><string>-a</string><string>/Applications/Tailscale.app</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>LimitLoadToSessionType</key><string>Aqua</string>
</dict></plist>
PLIST
  sudo chown "$MAC_USER":staff "$MAC_HOME/Library/LaunchAgents"
  # root's, so that a build under test, which runs as $MAC_USER, can't rewrite it to start
  # itself at every login; the macOS target's reset fails if it is anyone else's.
  sudo chown root:wheel "$MAC_HOME/Library/LaunchAgents/com.espotek.qa.tailscale.plist"
  sudo chmod 644 "$MAC_HOME/Library/LaunchAgents/com.espotek.qa.tailscale.plist"
fi

step "Virtual display in the $MAC_USER session, so the macOS target has a screen with the lid closed"
# With the lid shut macOS switches the built-in panel off and has no active display, and the app
# stops when its screenshot tour starts (FINDINGS.md, 2026-12-08). The helper and its launch agent
# are root's, like the Tailscale agent, so a build running as qamac can't replace them, and the
# macOS target's reset leaves both alone. clang's output differs from build to build, so the
# installed copy of the source records what is built, and only a changed source rebuilds and
# restarts it.
DISPLAY_BIN=/usr/local/libexec/espotek-qa-display
DISPLAY_LABEL=com.espotek.qa.display
DISPLAY_AGENT="$MAC_HOME/Library/LaunchAgents/$DISPLAY_LABEL.plist"
display_changed=0
sudo mkdir -p /usr/local/libexec "$MAC_HOME/Library/LaunchAgents"
sudo chown "$MAC_USER":staff "$MAC_HOME/Library/LaunchAgents"
sudo -u "$MAC_USER" mkdir -p "$MAC_HOME/Library/Logs"
if ! sudo cmp -s "$REPO_DIR/guest/macos/qa-display.m" "$DISPLAY_BIN.m"; then
  display_build=$(mktemp -d)
  clang -fobjc-arc -Wall -Werror -framework Foundation -framework CoreGraphics \
    -o "$display_build/espotek-qa-display" "$REPO_DIR/guest/macos/qa-display.m"
  sudo install -o root -g wheel -m 755 "$display_build/espotek-qa-display" "$DISPLAY_BIN"
  sudo install -o root -g wheel -m 644 "$REPO_DIR/guest/macos/qa-display.m" "$DISPLAY_BIN.m"
  rm -rf "$display_build"
  display_changed=1
fi
display_plist=$(mktemp)
cat > "$display_plist" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$DISPLAY_LABEL</string>
  <key>ProgramArguments</key><array><string>$DISPLAY_BIN</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>LimitLoadToSessionType</key><string>Aqua</string>
  <key>StandardOutPath</key><string>$MAC_HOME/Library/Logs/espotek-qa-display.log</string>
  <key>StandardErrorPath</key><string>$MAC_HOME/Library/Logs/espotek-qa-display.log</string>
</dict></plist>
PLIST
if ! sudo cmp -s "$display_plist" "$DISPLAY_AGENT"; then
  sudo install -o root -g wheel -m 644 "$display_plist" "$DISPLAY_AGENT"
  display_changed=1
fi
rm -f "$display_plist"
mac_uid=$(id -u "$MAC_USER")
if sudo launchctl print "gui/$mac_uid" >/dev/null 2>&1; then
  if [ "$display_changed" = 1 ] && sudo launchctl print "gui/$mac_uid/$DISPLAY_LABEL" >/dev/null 2>&1; then
    sudo launchctl bootout "gui/$mac_uid/$DISPLAY_LABEL"
    for _ in $(seq 1 30); do
      sudo launchctl print "gui/$mac_uid/$DISPLAY_LABEL" >/dev/null 2>&1 || break
      sleep 1
    done
  fi
  sudo launchctl print "gui/$mac_uid/$DISPLAY_LABEL" >/dev/null 2>&1 || sudo launchctl bootstrap "gui/$mac_uid" "$DISPLAY_AGENT"
  for _ in $(seq 1 10); do
    pgrep -u "$MAC_USER" -x espotek-qa-display >/dev/null && break
    sleep 1
  done
  pgrep -u "$MAC_USER" -x espotek-qa-display >/dev/null \
    || die "the virtual display helper isn't running in $MAC_USER's session; see $MAC_HOME/Library/Logs/espotek-qa-display.log"
  echo "virtual display helper running in $MAC_USER's session"
else
  echo "$MAC_USER isn't logged in yet: the virtual display starts with its first login"
fi
# The macOS target needs a desktop session: log this account in automatically at boot.
# (sysadminctl -autologin fails over ssh with SACSetAutoLoginPassword error 22, so
# write the login window's two settings directly: the user, and /etc/kcpassword.)
if [ "$(sudo defaults read /Library/Preferences/com.apple.loginwindow autoLoginUser 2>/dev/null)" != "$MAC_USER" ] \
   || ! sudo test -f /etc/kcpassword; then
  sudo defaults write /Library/Preferences/com.apple.loginwindow autoLoginUser "$MAC_USER"
  "$QA_HOME/app/.venv/bin/python" -c '
import sys
pw = sys.stdin.read().strip().encode()
key = bytes([0x7D, 0x89, 0x52, 0x23, 0xD2, 0xBC, 0xDD, 0xEA, 0xA3, 0xB9, 0x1F])
data = pw + b"\0"
data += b"\0" * (-len(data) % 12)
sys.stdout.buffer.write(bytes(b ^ key[i % len(key)] for i, b in enumerate(data)))
' < "$QA_HOME/secrets/$MAC_USER-password" | sudo tee /etc/kcpassword >/dev/null
  sudo chown root:wheel /etc/kcpassword
  sudo chmod 600 /etc/kcpassword
  echo "auto-login is now $MAC_USER; reboot before running the macOS target"
fi

step "launchd services"
install_daemon() {  # label, then the plist body via stdin
  local plist="/Library/LaunchDaemons/$1.plist" new
  new=$(mktemp)
  cat > "$new"
  # Reloading stops the job (a running QA run included), so only reload on a change.
  if sudo launchctl print "system/$1" >/dev/null 2>&1 && sudo cmp -s "$new" "$plist"; then
    rm -f "$new"
    echo "$1 unchanged"
    return
  fi
  sudo install -o root -g wheel -m 644 "$new" "$plist"
  rm -f "$new"
  if sudo launchctl print "system/$1" >/dev/null 2>&1; then
    # bootout returns before a KeepAlive job has fully unloaded; bootstrapping
    # too early fails with "5: Input/output error", so wait for it to go.
    sudo launchctl bootout "system/$1"
    for _ in $(seq 1 30); do
      sudo launchctl print "system/$1" >/dev/null 2>&1 || break
      sleep 1
    done
    if sudo launchctl print "system/$1" >/dev/null 2>&1; then die "$1 did not unload"; fi
  fi
  sudo launchctl bootstrap system "$plist"
}
install_daemon com.espotek.qa.web <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.espotek.qa.web</string>
  <key>UserName</key><string>$WEB_USER</string>
  <key>ProgramArguments</key><array>
    <string>$QA_HOME/app/.venv/bin/qa</string><string>web</string>
    <string>--results-dir</string><string>$QA_HOME/results.noindex</string>
    <string>--port</string><string>$WEB_PORT</string>
    <string>--spool-dir</string><string>$QA_HOME/requests</string>
    <string>--key-file</string><string>$WEB_KEY</string>
  </array>
  <key>EnvironmentVariables</key><dict><key>HOME</key><string>$WEB_HOME</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$WEB_HOME/Library/Logs/espotek-qa-web.log</string>
  <key>StandardErrorPath</key><string>$WEB_HOME/Library/Logs/espotek-qa-web.log</string>
</dict></plist>
EOF
install_daemon com.espotek.qa.tunnel <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.espotek.qa.tunnel</string>
  <key>UserName</key><string>$WEB_USER</string>
  <key>ProgramArguments</key><array>
    <string>/opt/local/bin/cloudflared</string><string>--config</string><string>$WEB_HOME/.cloudflared/config.yml</string>
    <string>tunnel</string><string>run</string>
  </array>
  <key>EnvironmentVariables</key><dict><key>HOME</key><string>$WEB_HOME</string></dict>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$WEB_HOME/Library/Logs/espotek-qa-tunnel.log</string>
  <key>StandardErrorPath</key><string>$WEB_HOME/Library/Logs/espotek-qa-tunnel.log</string>
</dict></plist>
EOF
# The two jobs that start QA runs are ProcessType Interactive: a launchd daemon without it
# runs, with everything it starts, at a reduced scheduling priority (20 where a process started
# from a terminal has 31). The VM inherited that, and every hardware test in a run started by
# these jobs took two to three times as long as in one started by hand (FINDINGS.md, 2026-11-29).
install_daemon com.espotek.qa.poll <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.espotek.qa.poll</string>
  <key>UserName</key><string>$ADMIN_USER</string>
  <key>ProgramArguments</key><array><string>/usr/local/bin/qa</string><string>poll</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>HOME</key><string>$HOME</string>
    <key>PATH</key><string>/usr/local/bin:/opt/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>StartInterval</key><integer>900</integer>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$QA_HOME/logs/poll.log</string>
  <key>StandardErrorPath</key><string>$QA_HOME/logs/poll.log</string>
</dict></plist>
EOF

# Starts whenever the spool has a file in it and at boot (so a queue left by a reboot carries on),
# and again if it crashes; it exits by itself once the spool and the queue are empty.
install_daemon com.espotek.qa.dispatch <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.espotek.qa.dispatch</string>
  <key>UserName</key><string>$ADMIN_USER</string>
  <key>ProgramArguments</key><array><string>/usr/local/bin/qa</string><string>dispatch</string></array>
  <key>EnvironmentVariables</key><dict>
    <key>HOME</key><string>$HOME</string>
    <key>PATH</key><string>/usr/local/bin:/opt/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
  </dict>
  <key>QueueDirectories</key><array><string>$QA_HOME/requests</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ProcessType</key><string>Interactive</string>
  <key>StandardOutPath</key><string>$QA_HOME/logs/dispatch.log</string>
  <key>StandardErrorPath</key><string>$QA_HOME/logs/dispatch.log</string>
</dict></plist>
EOF
# Start the dispatcher once with the code just deployed, so that it brings the queue it keeps up
# to date (a one-time migration, such as giving the items of an older queue a priority) before
# the site reads it. It exits by itself once there is nothing to do. Without -k this leaves a
# dispatcher that is already running alone, along with the run it may have started.
sudo launchctl kickstart system/com.espotek.qa.dispatch

step "LAN firewall: the tester starts no connection to the network it sits on"
# The tester runs unreleased builds, so pf blocks every connection it or its VMs would start to
# a private, link-local, multicast or broadcast address, apart from DHCP and the runner's own
# traffic to its VMs; connections that come in, their replies and the internet are untouched.
# Only root can change pf, and no build runs as root. The rules go into an anchor under
# com.apple/, which Apple's own pf.conf evaluates, so a macOS update that resets /etc/pf.conf
# doesn't drop them, and com.espotek.qa.pf loads them and enables pf at every boot.
FUSION_NET="/Library/Preferences/VMware Fusion/networking"
vm_subnet=$(awk '/VNET_8_HOSTONLY_SUBNET/ {print $3}' "$FUSION_NET")
vm_mask=$(awk '/VNET_8_HOSTONLY_NETMASK/ {print $3}' "$FUSION_NET")
[ -n "$vm_subnet" ] || die "no VNET_8_HOSTONLY_SUBNET in $FUSION_NET"
[ "$vm_mask" = 255.255.255.0 ] || die "Fusion's NAT network has netmask '$vm_mask'; the firewall rules assume a /24"
PF_ANCHOR=com.apple/990.espotek-qa
PF_RULES=/etc/pf.anchors/com.espotek.qa
pf_new=$(mktemp)
sed "s#__VM_NET__#$vm_subnet/24#" > "$pf_new" <<'PF'
# The Labrador QA tester's LAN firewall, written by espotek-qa-server's bootstrap.sh and loaded
# into the anchor com.apple/990.espotek-qa by the launchd job com.espotek.qa.pf. The tester
# runs unreleased builds, so it starts no connection to the network it sits on: nothing it or
# its VMs send may reach a private, link-local, multicast or broadcast address, apart from DHCP
# and the runner's own traffic to its VMs. Connections that come in, and their replies, still
# work, and so does the internet.
vm_net = "__VM_NET__"
local_nets = "{ 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 224.0.0.0/4, 255.255.255.255 }"

# The VMs may reach their own NAT network (the gateway, DHCP and DNS proxy there) and the
# internet, and nothing else that is local.
pass in quick inet from $vm_net to $vm_net keep state
block return in quick inet from $vm_net to $local_nets
# DHCP, so the tester keeps its address; the runner's ssh, scp and VNC into its VMs.
pass out quick inet proto udp from any port 68 to any port 67 keep state
pass out quick inet to $vm_net keep state
# Everything else local that the tester itself would start.
block return out quick inet to $local_nets
pass out quick inet6 proto icmp6 icmp6-type { routersol, neighbrsol, neighbradv } keep state
block return out quick inet6 to { fe80::/10, fc00::/7, ff00::/8 }
# Whatever comes in may be answered.
pass in all keep state
PF
sudo pfctl -n -a "$PF_ANCHOR" -f "$pf_new" || die "pf rejects the firewall rules in $pf_new"
sudo install -o root -g wheel -m 644 "$pf_new" "$PF_RULES"
rm -f "$pf_new"
install_daemon com.espotek.qa.pf <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.espotek.qa.pf</string>
  <key>ProgramArguments</key><array>
    <string>/bin/sh</string><string>-c</string>
    <string>/sbin/pfctl -a $PF_ANCHOR -f $PF_RULES &amp;&amp; /sbin/pfctl -E</string>
  </array>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$QA_HOME/logs/pf.log</string>
  <key>StandardErrorPath</key><string>$QA_HOME/logs/pf.log</string>
</dict></plist>
EOF
# install_daemon reloads the job only when its plist changed, so load the rules every time.
sudo pfctl -a "$PF_ANCHOR" -f "$PF_RULES"
sudo pfctl -s info | grep -q '^Status: Enabled' || sudo pfctl -E
sudo pfctl -a "$PF_ANCHOR" -s rules | grep -q '^block return out quick inet from any to' \
  || die "the firewall rules aren't loaded in pf's anchor $PF_ANCHOR"

step "Checking the results site"
# launchd restarts the site only when its plist changes, and Flask keeps the templates it has
# loaded, so restart it to serve the code just deployed (from 24 to 28 Nov 2026 it served the
# 24 Nov templates through every deploy). -k stops the running instance first.
sudo launchctl kickstart -k system/com.espotek.qa.web
for i in $(seq 1 30); do
  curl -fsS "http://127.0.0.1:$WEB_PORT/healthz" >/dev/null 2>&1 && break
  sleep 1
done
curl -fsS "http://127.0.0.1:$WEB_PORT/healthz" >/dev/null || die "results site isn't answering on 127.0.0.1:$WEB_PORT; see $WEB_HOME/Library/Logs/espotek-qa-web.log"
echo "results site up on 127.0.0.1:$WEB_PORT, public at https://$HOSTNAME_PUBLIC"

if [ "$SKIP_VMS" = 0 ]; then
  for p in $(/usr/local/bin/qa platforms --images); do
    if [ ! -f "$QA_HOME/vms/$p/base.json" ]; then
      step "Golden image for $p (long: OS install and provisioning)"
      /usr/local/bin/qa vm build "$p"
    fi
  done
fi

step "Done"
echo "Results: https://$HOSTNAME_PUBLIC"
