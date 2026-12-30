# espotek-qa-server

Automatic release QA for the [EspoTek Labrador](https://espotek.com/labrador)
Unified App. A Linux machine with a Labrador board attached (signal generator
looped back into the scope) watches for new releases of
[espotek-org/labrador](https://github.com/espotek-org/labrador), installs each
one the way a user would on Linux (.deb and AppImage), Windows and macOS, runs
the installed app's own QA (`labrador --auto-qa <dir>`: hardware loopback and
GUI tests), and publishes the results, screenshots included, to a public site
that shows each run as it goes and where maintainers with the API key can queue,
cancel or stop a run.

How it works and why it's built this way: [CLAUDE.md](CLAUDE.md).

## Setting up a tester

You need an Intel machine running Ubuntu Server 26.04, with VT-x, 16 GB of RAM
and about 250 GB of disk, the Labrador plugged straight into it (SG1 looped to
CH1, SG2 to CH2), and the Cloudflare tunnel's credentials file.

The machine is only a VM host. Nothing of the tester's runs on it but QEMU and
one small script:

| | what it is | what it can reach |
| --- | --- | --- |
| **controller** VM | the harness, the queue, the results site, its tunnel and every secret | the internet; on the host, a test VM's ssh and the requests `host/qa_vm.py` takes |
| **test VMs**, one at a time | Linux, Windows and macOS, with the board passed through; a release is installed and run here and nowhere else | the internet |

The board is lent to the test VM by a service of its own (`qa-board`), which
touches no other USB device. Each VM's QEMU runs as a user of its own, under AppArmor and systemd's
sandboxing, and an nftables rule on that user keeps it off the host, the LAN
and any VPN. Test VMs boot a throwaway overlay on a golden disk they can't
write to.

**1. The host** (as root, from a checkout of this repo):

```sh
sudo host/setup.sh                             # users, sandboxing, network fence, control script
sudo host/controller.sh ~/.ssh/authorized_keys # creates the controller VM; those keys may log in to it
```

Put `/var/lib/qa-vms` on a filesystem of its own (160 GB) first, so that a
guest that fills its disk can't fill the host's.

**2. The controller** (`ssh -p 2241 qa@127.0.0.1` on the host), from a checkout
of this repo inside it:

```sh
./bootstrap.sh --tunnel-credentials <tunnel-id>.json
```

The first run stops and prints a `host/allow-controller.sh` command to run on
the host, which lets this controller's key use `qa_vm.py`. Then run it again.
Rerunning it is always safe, and `qa-deploy` runs it to deploy a change. It
installs the harness in `/srv/espotek-qa/app`, creates the unprivileged
account `qaweb` for the site and the tunnel, makes the API key the site's
controls need (`/srv/espotek-qa/secrets/queue-key`), and installs the systemd
units. It leaves the ones that start runs off.

**3. The golden images**, from the controller: `qa vm build linux` takes two
minutes. Windows and macOS are below. `qa platforms --missing` lists what is
still to build.

**4. Turn it on**, once a run by hand (`qa run`) passes:

```sh
sudo systemctl enable --now espotek-qa-poll.timer espotek-qa-dispatch.path espotek-qa-dispatch.service
```

**5. A relay, if the tests are to unplug the board.** The app's replug tests need
one, and are skipped without it. `host/relay.py` drives a one-channel HID relay
marked LCUS_HID_X1 (USB ID 5131:2007). Cut only the red 5 V wire of a short USB
extension lead and put its ends in the relay's COM and NC terminals, so that the
board has power whenever the relay is off or unplugged. The board goes on the
lead, the relay in a USB port of its own. Then tell the host about it and check
that the board leaves the bus and comes back:

```sh
sudo touch /etc/espotek-qa/relay
/usr/local/lib/espotek-qa/relay.py on; sleep 2; lsusb -d 03eb:; /usr/local/lib/espotek-qa/relay.py off
```

### The Linux images

`linux` is Ubuntu 24.04 (x86_64), made from its cloud image. `linux-i386` is
Debian 12 (32-bit x86): no current distribution publishes i386 cloud images
and Debian 13 dropped its i386 installer, so the build remasters Debian's
netinst ISO with xorriso so that it boots straight into a preseeded install
(`guest/linux-i386`). Both are then provisioned on first boot by the same
cloud-init config (`guest/linux/user-data`).

### The Windows images

Windows 7, 32-bit Windows 7, Windows 10, 32-bit Windows 10 and Windows 11 are
tested separately, each in a golden image of its own. Microsoft refuses
automated ISO downloads, so get each ISO in a browser (English) from
<https://www.microsoft.com/software-download/windows10ISO> and
<https://www.microsoft.com/software-download/windows11>. Microsoft no longer
offers Windows 7; the builds expect its retail Home Premium SP1 ISOs
(`Win7_HomePrem_SP1_English_x64.iso` and `_x32.iso`). Then run:

```sh
qa vm build windows7 --iso ~/Downloads/<the Windows 7 x64 .iso>
qa vm build windows7-x86 --iso ~/Downloads/<the Windows 7 x32 .iso>
qa vm build windows10 --iso ~/Downloads/<the Windows 10 x64 .iso>
qa vm build windows10-x86 --iso ~/Downloads/<the Windows 10 x32 .iso>
qa vm build windows11 --iso ~/Downloads/<the Windows 11 .iso>
```

The guest scripts are written for Windows 7's PowerShell 2.0, so all the
Windows guests share them, and sshd's default shell is cmd.exe in every one
(the host starts PowerShell for each command), since scp hangs with PowerShell
2.0 in that role. Windows 7 is parked: it lacks drivers the other VMs rely on,
never passed its stream tests on the previous tester (FINDINGS.md), and its
images haven't been built on this host.

The build boots a patched copy of the ISO that skips "Press any key to boot
from CD or DVD", installs unattended, then provisions OpenSSH, the
desktop-session job runner and Mesa, turns automatic updates off, and lets
Windows finish its post-install work (Defender's scan, .NET compilation,
Automatic Maintenance) until it is quiet, before the disk becomes the golden
image. Windows runs unactivated. The screens of a build are in
`/srv/espotek-qa/builds/<platform>`.

The VMs have no GPU, so the app draws with Mesa's llvmpipe, on the CPU. On
Windows its `opengl32.dll` goes next to `labrador.exe` after the install.

### The macOS image

Apple has no unattended install, so this one is made by hand, with
[OSX-KVM](https://github.com/kholia/OSX-KVM), on the host:

1. Install macOS in a VM as OSX-KVM's README says. In it, create an admin
   account for yourself and a standard account `qamac` that logs in
   automatically, allow ssh, put `/srv/espotek-qa/ssh/id_ed25519.pub` in
   qamac's `authorized_keys`, set its shell to `/bin/bash`, turn sleep, the
   screen saver and automatic updates off, and install the Xcode Command Line
   Tools (the notarisation check needs `stapler`). Set the display to
   1920x1080. Leave nothing else in it: every build under test can read it.
2. Put OSX-KVM's `OVMF_CODE_4M.fd`, `OpenCore.qcow2` and SMC key string in
   `/var/lib/qa-vms/macos/` as `code.fd`, `opencore.qcow2` and `osk`
   (`root:qavm`, mode 640). In OpenCore's `config.plist` turn
   `Misc/Boot/ShowPicker` off and set `Misc/Security/ScanPolicy` to 65795 (APFS
   on SATA disks only). A default chosen in its boot menu isn't kept, and the
   menu waits for ever.
3. As root, `qa_vm.py ctl "build-new macos"`, put the disk (qcow2) and the
   firmware variables in `build/` as `disk.qcow2` and `vars.fd`, owned by
   `qavm-macos`, and seal it: `echo '{"platform": "macos", ...}' | qa_vm.py ctl
   "build-seal macos"`.

To change it later, copy `golden.qcow2` and `golden-vars.fd` back into
`build/`, `build-start macos`, make the change over ssh, shut it down, and seal
it again.

### The Cloudflare tunnel

The first tester needs a tunnel, created once from any machine where
`cloudflared tunnel login` has been run for the espotek.com zone:

```sh
cloudflared tunnel create espotek-qa-results
cloudflared tunnel route dns espotek-qa-results qa-results.espotek.com
# then pass ~/.cloudflared/<tunnel-id>.json to bootstrap.sh
```

To move the tester to another machine, copy
`/var/lib/qaweb/.cloudflared/<tunnel-id>.json` from the old controller and pass
it to `bootstrap.sh` on the new one, and stop the tunnel on the old one. The hostname follows the tunnel.

## Day-to-day commands (on the controller)

```sh
qa run                        # test the current continuous release now
qa run --targets linux-deb    # just some targets (qa run --help lists them)
qa run --qa-release qa/<name> # test a branch's QA release (see below) instead of the published release
qa run --level quick          # a partial run: the app's quick level (a few minutes, the 831 Hz battery)
qa run --tests 'hw.gain,*_831hz' --repeat 20 --targets windows11
                              # just these tests (ids, dotted prefixes or globs), 20 times over
qa queue add ...              # the same options, but queued behind whatever is running
qa queue add --priority low ...
                              # background exploration: starts only when nothing else waits, and is
                              # stopped after 50 minutes (see "The queue" below)
qa queue list                 # what is queued and running, each item's priority, and what came of
                              # recent requests
qa queue cancel <id>          # cancel a queued request (one that has started is stopped)
qa stop [run_id]              # stop a run cleanly, whoever started it (default: the one in progress)
qa poll                       # what the timer runs: test the release if it changed
qa tidy                       # what an hourly timer runs: compress results after 7 days, delete after 60
qa vm build linux --force     # rebuild a golden image (linux, linux-i386, windows7, windows7-x86,
                              # windows10, windows10-x86, windows11)
qa vm shell linux             # fresh throwaway session with the board attached, and a shell in it
```

## Testing a branch before it is merged

Push the branch to espotek-org/labrador as `qa/<name>`. Its QA Release
workflow builds and signs every platform exactly as for a release, keeps the
results as the run's artifacts and publishes nothing. Then, on the tester:

```sh
qa run --qa-release qa/<name>
```

Downloading Actions artifacts needs a GitHub token, read from
`/srv/espotek-qa/secrets/github-token` (mode 600). Give it nothing
it doesn't need: a fine-grained token whose resource owner is espotek-org,
with access to the labrador repository only and the Actions permission set
to read-only (a classic token would need the full `repo` scope). The tester
runs unreleased builds, so it should hold no credential that can push.

## Results

<https://qa-results.espotek.com> (public). Each run lists its
targets; each target shows the install checks and the app's tests (failures
first, with measurements against their limits), the app screenshots with what
each should show, and captures of the whole VM display taken every 20 seconds.
While a target runs its page shows how far it has got ("51 of 133 tests
completed"), what the tester is doing, the app's latest progress line, the
results so far and what hasn't run yet, refreshing every 15 seconds. A run
repeated many times gets a pass count per test.

The front page shows what is running and the queue, and has a form to queue a
run: the published release or a `qa/<name>` QA release branch, some or all
targets, the suite level, a test selection and a repeat count. A running run's
page has a stop control. Reading needs no login. The controls need the API key:
enter it once on the site's `/key` page, or send it as `Authorization: Bearer
<key>` to the API; every POST without it gets 401. `qa queue` and `qa stop` on
the tester itself need no key. At most 10 requests can wait, and a request
identical to one already waiting is refused. The site never
runs anything itself: it leaves each request in the spool for `qa dispatch`.
Agents should read `/agents` there, which describes the JSON API, the
controls included.

### The queue

Runs take turns one at a time, in this order:

1. A new release, a `qa run` started by hand, and a deploy. Each holds the hold
   lock, `state/hold.lock` (the poll from the moment it finds a new release until
   its run has ended, a hand-started run while it waits and runs, bootstrap.sh
   from start to end), and the dispatcher starts nothing from the queue while it
   is held, so they go as soon as the run in progress ends.
2. Normal-priority requests, oldest first: everything queued through the site
   or its API, and `qa queue add` by default. At most 10 wait at once.
3. Low-priority requests, oldest first: the owner's background exploration,
   queued with `qa queue add --priority low`. Only the tester's admin account
   can queue at this priority (a spool file says `low` only if its owner is
   the spool directory's owner), and at most 300 wait at once.

Nothing is preempted, so a run that has started finishes before anything
else starts, but a low-priority run has a hard time limit: 50 minutes after
its `qa run` started the dispatcher asks it to stop, which ends it cleanly as
`stopped` with a queue message saying it exceeded the limit, and if it is
still running 10 minutes after that, the dispatcher kills its whole process
group. A request identical to any waiting one is refused, whatever the
priority of either. `qa queue list` and the front page show each item's
priority.

## The tests

The tests are built into the app (`labrador --auto-qa <dir>`), so every
release is tested by its own code. This server adds the install checks and
relies only on the contract described in [CLAUDE.md](CLAUDE.md). Releases
from before `--auto-qa` still get the install checks, and their runs say the
build doesn't support `--auto-qa`.

The install checks end with three of the installed `labrador-cli` against the
board (`cli_checks.py`), since `--auto-qa` drives the board in-process and
would otherwise leave the command-line tool untested: `info` finds the board on
this release's firmware, `measure` reads an 831 Hz sine on CH1 and an 831 Hz
triangle on CH2, and `capture` triggers on an 831 Hz square and writes its CSV.
A command that hangs is killed and fails its own check, so the app's tests
still get the board.
