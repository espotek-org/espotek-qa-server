# espotek-qa-server

Automatic release QA for the [EspoTek Labrador](https://espotek.com/labrador)
Unified App. A spare MacBook with a Labrador board attached (signal generator
looped back into the scope) watches for new releases of
[espotek-org/labrador](https://github.com/espotek-org/labrador), installs each
one the way a user would on Linux (.deb and AppImage), Windows and macOS, runs
the installed app's own QA (`labrador --auto-qa <dir>`: hardware loopback and
GUI tests), and publishes the results, screenshots included, to a public site
that shows each run as it goes and where maintainers with the API key can queue,
cancel or stop a run.

How it works and why it's built this way: [CLAUDE.md](CLAUDE.md).

## Turning a MacBook into a QA tester

You need an admin account that can sudo, the Labrador plugged in (SG1 looped
to CH1, SG2 to CH2), the Cloudflare tunnel's credentials file, and VMware
Fusion installed (free for any use, but Broadcom's download needs a login, so
get it in a browser) and opened once from the Dock, which sets up its NAT
network.

```sh
git clone https://github.com/espotek-org/espotek-qa-server.git
cd espotek-qa-server
./bootstrap.sh --tunnel-credentials <tunnel-id>.json
```

What it does, in order (rerunning it is safe, and `qa-deploy` runs it to deploy a change):

1. Turns sleep off and enables restart after power loss.
2. Installs the Xcode Command Line Tools, then MacPorts (Homebrew no longer
   installs on Intel Macs), then `cloudflared` and `xorriso` from MacPorts, and checks that
   VMware Fusion is installed, signed by VMware and set up.
3. Installs uv (for this server's own Python), copies this checkout to `/Users/Shared/espotek-qa/app`,
   links `qa` into `/usr/local/bin`, and installs `qa-deploy` there, the one
   command the QA bot's deploy key may run (it deploys a commit the owner
   approved by merging its pull request, with this script; CLAUDE.md,
   "Deploying to the tester").
4. Creates the SSH key the runner uses for its guests, and `config.toml`.
5. Creates `qaweb`, an unprivileged account that runs the public-facing
   pieces: the results site and the Cloudflare tunnel. Makes the API key that
   the site's controls need, `/Users/Shared/espotek-qa/secrets/queue-key`.
6. Creates `qamac`, the standard account the macOS target runs in, and makes
   it the auto-login user (reboot once afterwards). A virtual display stays
   up in its session, so the macOS target has a screen with the lid closed.
7. Creates the request spool (`/Users/Shared/espotek-qa/requests`), which
   only `qaweb` may add files to, and installs four launchd services: the
   results site, the tunnel, the 15-minute release poll and the dispatcher,
   which acts on the requests the site and `qa queue` leave in the spool.
8. Builds the Linux golden VM images. The Windows images need ISOs that
   Microsoft won't serve to scripts, so see below.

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

Fusion bundles VMware Tools only for 64-bit Windows 10 and later, and VMware
Tools 12.5 dropped 32-bit Windows, so before building `windows10-x86` or either
Windows 7 put 12.4.5's ISO,
<https://packages.vmware.com/tools/releases/12.4.5/windows/VMware-tools-windows-12.4.5-23787635.iso>,
in `/Users/Shared/espotek-qa/cache/vmware-tools-12.4.5/`. VMware signs a hash
of each of its sectors (the `.sha` and `.sig` beside it), and the build checks
the signature of its installer in the guest.

Windows 7 is built differently, because it lacks drivers the other VMs rely
on: BIOS instead of UEFI, an IDE disk and an e1000 NIC, and before VMware Tools
the build installs the servicing stack and SHA-2 code signing updates
(KB4490628 and KB4474419, from the Microsoft Update Catalog), without which
Windows 7 can't check SHA-256 signatures. Its USB controller is UHCI, which
Windows 7 has its own driver for. Neither of Fusion's controllers carries all
three of the board's USB transports for a Windows 7 guest (on xHCI with
Intel's Windows 7 driver only bulk works, on UHCI iso6 breaks down and bulk
loses a few frames a minute; FINDINGS.md), so the Windows 7 targets don't pass
their stream tests. The guest scripts are
written for Windows 7's PowerShell 2.0, so all the Windows guests share them,
and sshd's default shell is cmd.exe in every Windows guest (the host starts
PowerShell for each command), since scp hangs with PowerShell 2.0 in that role.

The build boots a patched clone of the ISO that skips "Press any key to boot
from CD or DVD", installs unattended, then provisions OpenSSH, the
desktop-session job runner and VMware Tools (from Fusion's own bundle, for
its SVGA 3D display driver and OpenGL), turns automatic updates off, and lets
Windows finish its post-install work (Defender's scan, .NET compilation,
Automatic Maintenance) until it is quiet, which takes about half an hour,
before the golden snapshot. Windows runs unactivated. Watch it with a VNC viewer on `127.0.0.1:5912` (Linux builds
are on 5911).

Each platform has one Fusion VM in `/Users/Shared/espotek-qa/vms/<platform>`
with a snapshot called `golden`. Every session reverts to that snapshot before
it starts and again when it ends, so a test run never changes the image.

### The Cloudflare tunnel

The first tester needs a tunnel, created once from any machine where
`cloudflared tunnel login` has been run for the espotek.com zone:

```sh
cloudflared tunnel create espotek-qa-results
cloudflared tunnel route dns espotek-qa-results qa-results.espotek.com
# then pass ~/.cloudflared/<tunnel-id>.json to bootstrap.sh
```

To move the tester to another MacBook, copy
`/Users/qaweb/.cloudflared/<tunnel-id>.json` from the old one and pass it to
`bootstrap.sh` on the new one. The hostname follows the tunnel.

## Day-to-day commands (on the tester)

```sh
qa run                        # test the current unified-continuous release now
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
qa poll                       # what launchd runs: test the release if it changed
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
`/Users/Shared/espotek-qa/secrets/github-token` (mode 600). Give it nothing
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
