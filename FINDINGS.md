# Weird findings

Things that surprised us while building and running the QA tester, newest
first within each section. Each says what was seen, the evidence, and what was
done about it.

## The Labrador and the app

### air loses every other USB frame, and only an odd frequency shows it (2026-11-24)
The board on air sits behind a VIA VL820 USB 2.0 hub inside a USB-C dock (with
a Realtek Ethernet adapter on the same dock). Full-speed bulk through it
delivers half the 1 ms frames: the 60 s soak got 29,991 of 60,000 (another run
31,429 intact and 28,555 dropped). With the screenshot tour driving a 1 kHz sine
and a 500 Hz square, the scope shots looked perfect anyway, because those
periods repeat exactly every frame or two. Driving 891 Hz and 557 Hz instead
(owner's suggestion) makes the loss obvious: kinks and steps in the sine every
millisecond or so, square pulses of uneven width, and the wrong cycle count.
The tour now uses 891 Hz / 557 Hz (labrador branch `auto-qa-weird-freq`).
Expected fix: plug the board straight into the Air (USB-C to micro-USB cable,
no hub). Not yet verified, because it needs hands.

### Lost frames make every signal read as 1 kHz
In the tour's screenshots the SG2 square looked like about twice its set
frequency (500 Hz drew like 1 kHz, 557 Hz like 1.1 kHz), and the first guess
was a GUI bug. It isn't: librador fills a lost frame with a repeat of the
previous one, and with half the frames lost that stamps a 1 ms period on any
signal. Natively on air over bulk, `labrador-cli measure` read the 891 Hz sine
as 950.7 Hz and the 557 Hz square as 960.0 Hz, and a 15 s `stream-test` found
the median period of both inputs at exactly 375 samples (1000 Hz) with 7,405 of
14,986 frames dropped.

### An intermittent "copying CH2's samples failed (code -2)"
One native macOS run of release 4d60d71 errored `hw.gain.x32` with "copying
CH2's samples failed (code -2)"; the next run passed it. Not reproduced yet;
librador's sample copy returning -2 under the lossy link is the suspect.

### The .deb doesn't declare libopengl0 (release c9a578a and later)
`Depends: libgl1` is declared, but `/usr/bin/labrador` links `libOpenGL.so.0`,
which comes from `libopengl0`, a package nothing in the dependency closure
pulls in. On a system without it the GUI fails to start ("error while loading
shared libraries: libOpenGL.so.0"). The server's `install.dependency_closure`
check catches it on every run. Fix: add `libopengl0` to Depends in
`.github/workflows/linux.yml`.

### Old builds ignore unknown arguments
Releases before `--auto-qa` ignore it and just open the GUI forever, so the
server waits 120 s for `progress.log` and records "this build doesn't support
--auto-qa". The `--auto-qa` commit also makes unknown arguments an error.

### UI findings from the --auto-qa screenshots (reported by the Opus subagent)
- Compact layout: the SG2 button reads "Squa 500 Hz" (`%.4s`, LowResFrontend.cpp:555).
- Tablet at 1280x720 draws text about half the size it uses at 1024x768.
- Mobile at 480x720: the sine aliases at the 0.5 s timebase, the ±2 V default
  view clips it, and the DAQ "End" button is cut off.
- The GUI runs a 65536-point FFT on both channels every frame (`ApplyFFT`,
  commented "unused will remove"), the biggest part of each frame's work on air.
- The GUI silently ignores a failed calibration read.

## VMs and USB passthrough (QEMU 11.1.3, HVF, Intel macOS host)

### QEMU aborts when the board re-enumerates through its bootloader
`--auto-qa`'s firmware round trip (flash 0x0007, then the bundled image back,
both through the DFU bootloader) killed the Linux VM with
`Assertion failed: (alt < conf->interface[i].num_altsetting), function
usb_host_ep_update, file host-libusb.c, line 908`. After the guest selects
alternate setting 1, which the real board accepts, QEMU re-reads the
configuration descriptor through libusb and finds fewer alternate settings
than the device has, apparently a stale descriptor from before the
re-enumeration. Worse, the crash came between the two flashes, so the board
was left on firmware 0x0007 and every later target in that run failed
`hw.board.present`. The board was restored natively on the host with
`labrador-cli update-firmware`, and every run now checks and restores the
board after each target (`board.firmware_after`).

Likely mechanism (a hypothesis, not yet confirmed with QEMU's `usb_host_*`
trace events): the flashing code calls `libusb_reset_device` (libdfuprog in
`STATE_APP_DETACH` / `STATE_DFU_MANIFEST_WAIT_RESET` and on `launch`, librador's
`send_device_reset`). QEMU forwards a guest's reset to the host, and libusb on
macOS implements it by re-enumerating the device under the same handle. The
board comes back as a different device (DFU bootloader 03eb:2fe4 becoming the
app 03eb:ba94, or the reverse) behind a QEMU `usb-host` object that still holds
the old descriptors, so the first SET_INTERFACE to alt 1 trips the assert. On
a Linux host the kernel would report a new device instead. If that's right,
firmware flashing can't be tested in QEMU VMs on a macOS host at all, and the
round trip belongs to the native macOS target (and to Linux/Windows machines
with their own boards).

### Inside the Linux VM the board connects but measurements fail
In the same run, `hw.board.present` passed in the VM and then the wiring
tests failed at once, so everything that depends on them failed within 11 s.
Under investigation: whether the stream through `usb-host` on this host
carries usable data (iso1, iso6 and bulk), separately from the hub loss.

### QEMU's QMP socket takes one client at a time
A second connection is accepted at the socket level but never gets a greeting,
so a diagnostic script hung while the build process held QMP. The VM's VNC
display (`vncdotool`) was the way in; note that vncdotool types `:` as `;`
unless sent as the key `shift-;`.

## Windows guest

### Microsoft refuses automated ISO downloads from this network
The software-download API (the flow quickget and Fido use) answered "Sentinel
marked this request as rejected". The ISO is fetched by hand in a browser; we
did not try to get round the block. Microsoft now names the file
`Windows11_Client_x64_en-us_26300_9457.iso`, not `Win11_*.iso`, so the build
takes whichever single ISO is in its directory.

### "Press any key to boot from CD or DVD" is a race in a VM
Pressing space for the first 20 s after power-on worked once and missed once
(the prompt appeared later than the presses), leaving the VM in the UEFI shell
for an hour. Fix: the build boots a clone of the ISO whose El Torito UEFI
entry points at `efisys_noprompt.bin` (also on the disc). The ISO's files live
only in UDF (the ISO9660 tree is a README), so xorriso can't remaster it
without losing UDF; instead the clone (an APFS `cp -c`, instant) has one
4-byte field patched, the EFI entry's load address. The disk is now first in
the boot order so the no-prompt CD can't restart Setup once Windows has
installed its boot files.

### Setup reset mid-copy under `-cpu host`
The first unattended install got to "Installing Windows 11, 12%" and then
the VM rebooted with an empty EFI partition (no blue screen in the captures,
which were 60 s apart then). UTM users report Windows bugchecks under HVF on
Intel with `-cpu host` (utmapp/UTM#2368), so Windows now runs as
`Skylake-Client-noTSX-IBRS` (air's i5-8210Y is Amber Lake, Skylake-class,
without TSX), and the build keeps every distinct screen at 5 s intervals.

## The tester (air) and macOS

- Homebrew's installer refuses Intel Macs outright, so the project uses
  MacPorts. MacPorts had no prebuilt QEMU for its default variants on Intel
  Sonoma; it compiles from source in about an hour.
- `sysadminctl -autologin set` over ssh prints `SACSetAutoLoginPassword
  error:22` and exits 0 without writing `/etc/kcpassword`. Bootstrap writes
  the auto-login user and `kcpassword` itself.
- The standalone Tailscale app's state is system-wide (`/Library/Tailscale`),
  so a launch agent that opens Tailscale.app in the `qamac` session brings
  the same node up after a reboot (back on the tailnet 49 s after boot). The
  docs only say the standalone app doesn't run before login.
- werkzeug's scrypt hashes contain `$`; a launchd job that sourced the env
  file as shell mangled the stored hash, so the right password was refused.
  (Moot now: the site has no password.)
- macOS has no `lockf(1)`; the board lock is a plain `flock(2)` on a shared
  file. On macOS flock and fcntl locks exclude each other.
- `qamac`'s zsh errored on a glob that matched nothing; its shell is bash now,
  like the Linux guest's, because the runner's guest commands are bash.
- Notarization: the ticket is stapled to the DMG, not to the app inside it,
  which is Apple's guidance; the check validates the DMG.
- `launchctl bootout` returns before a KeepAlive job has gone, and bootstrapping
  it straight away fails with "5: Input/output error"; reloading also kills a
  running poll job, so bootstrap only reloads a service whose plist changed.

## Assumptions made while the owner was asleep (2026-11-24)

- SG2 in the screenshot tour runs at 557 Hz, a second frequency whose period
  isn't a multiple of 1 ms, alongside the suggested 891 Hz on SG1.
- Work on the app goes on labrador branches (`auto-qa-weird-freq`); nothing is
  pushed to `unified-app`, because that publishes the public beta.
