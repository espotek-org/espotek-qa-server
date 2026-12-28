# Weird findings

Things that surprised us while building and running the QA tester, newest
first within each section. Each says what was seen, the evidence, and what was
done about it.

## The Labrador and the app

### Two firmware faults that a bulk stream start could leave behind (2026-12-26)
`hw.transport.bulk.restarts_831hz` failed twice on release 2d31909, in two
ways: CH1 flat at 2.943 V (run 20261225-042259-2d31909), and 24 of 64 frames
corrupt with both inputs reading about 911 Hz (run 20261225-052214-2d31909).
They are separate faults, both in the board's firmware (0x0015). Neither needs
QEMU, usb-redir or librador: a small libusb program that starts the stream
again and again and checks every frame shows both, the second one straight on
the host without a VM.

**An input stuck at 28.** The DMA controller has one temporary register for all
its 16- and 24-bit registers (XMEGA AU manual, 3.11). It holds the bytes of an
address until the last one is written, and reading any channel's TRFCNT puts
that count's high byte in it. A mode's set-up wrote the source addresses with
interrupts on, and the SOF interrupt reads TRFCNT every millisecond. Between
two bytes it turned 0x0224 (ADCA.CH0.RESL) or 0x0234 (ADCA.CH2.RESL) into
0x0201, which is ADCA.CTRLB: a steady 28. The 0x01 is the high byte of 375.
- Caught live twice in 878 starts in the Linux VM: CH2 stuck until the stream
  ended, its channel's source address read back as 0x0201.
- Forced, by reading TRFCNT between the two writes: on CH2's channel every
  start has CH2 flat. On CH1's every start has CH1 at 28, CH2 nearly flat and
  the same two frames repeating with good checksums, which is the capture of
  the failed run. CH1's channel no longer reads the ADC's result, and the
  frames stop being refilled.
- It explains the 2026-11-29 entry below (same value, same address), whose
  cause was given as the
  channel's interrupt running during the set-up. A counter for that found it
  once in about 16,500 set-ups, with no wrong address. 0x000E's change to the
  reset didn't touch this gap. That entry's round 598, where SG2 stopped at a
  steady level, would fit a generator channel's address going wrong the same
  way; nobody has checked that.

**Frames torn for up to hundreds of milliseconds.** The firmware reads a timer
at every SOF to keep its clock in step with the USB frame. One reading more
than 42 us out made it search for its clock settings again. The reading is
taken when the SOF handler gets to run, so another USB request in progress is
enough: many of the readings recorded at a loss were about 13,100 with the next
one, a frame later, at 11,900 (12,000 is right, 11,000 to 13,000 allowed). The
search moved a clock that was right, and the acquisition drifted back and forth
against the frame. In the two starts looked at closely the frames are torn from
where it had drifted 79 of the 375 samples until it came back: bad checksums,
nothing dropped.
- Without the change 2 starts in about 3,700 tore frames after the first 12.
  The suite's 60 iterations had it in 3 sessions of 540 (41, 108 and 387
  frames), of which one overlapped the judged window.
- The stored-calibration read (0xad), which switches the board to a slower
  clock while it runs, isn't needed for it: 12 of 304 starts without that read
  lost the clock and 20 of 304 with it.
- Why 0x0016 tore frames more often than 0x0015 (below) isn't known.

**Fix** (Labrador PR #545, as firmware 0x0018 together with the supply
fix; tested alone as 0x0017 on QA branch `qa/bulk-restarts`, never released):
the set-ups write their channels with interrupts off, and the clock counts as
lost after 30 readings out of range in a row. No RAM added.

| Measured | Without the change | With it |
|---|---|---|
| Set-ups timed to land on the SOF, wrong source addresses | 135 of 18,271 | 0 of 21,189 |
| Starts that lost the clock | about 240 of 3,700 | 0 of about 4,500 |
| Starts with frames torn after the first 12 | 2 of about 3,700 | 0 of about 4,500 |
| Furthest drift against the USB frame in a start | over 79 samples | 17 samples, but for the one start below |
| Linux VM, the restarts test 60 times, sessions with 20 or more torn frames | 3 of 540 on 0x0015, one test failed | 0 of 540 on 0x0017, none failed |
| Windows 11 VM, bulk sessions with 20 or more torn frames | 1 of 360 on 0x0015, 10 of 360 on 0x0016 (the supply fix alone) | 0 of 360 on 0x0018 (that and this) |

- The Linux runs are 20261225-052214-2d31909 and 20261226-125414-8e9dfb2.
- The Windows runs are 20261226-084302-4922e18, 20261226-075120-bd4ec5c and
  20261226-090107-bafcaf7.
- The full suite passed on all five targets with this change alone (run
  20261226-052454-8e9dfb2). With the supply fix as well (run
  20261226-091848-bafcaf7) it had one error, an iso6 stream on windows11 that
  gave no samples for 2 s at 10:09:56 UTC. The host was then short of memory
  under trial builds (09:47 to 10:36, worst from about 10:04 to 10:18; see
  "Beside builds the host swapped the test VM out" below). The
  suite passed on windows11 when repeated (run 20261226-113044-bafcaf7). Runs
  without this change have had the same error since at least 10 December, that
  test among them on the 12th. The Windows comparison above ended at 09:17,
  before those builds began.
- In a log the two kinds of loss look different: this fault gives bad checksums
  and next to nothing dropped, a host stall drops frames (about 2,048 at once
  in a Windows VM).
- One start in about 4,500 with the clock change began 118 samples out of step
  and stayed there, with no frame torn. It was in a test that restarts far
  faster than librador does. Not explained.
- Native runs up to 13:00 UTC on 25 December were on kernel 7.0.0-30, the rest
  on 7.0.0-56. The clock was lost at about the same rate on both.

### On Linux a firmware update can start erasing before the bootloader can be opened (2026-11-29)
linux-appimage failed its firmware round trip in run 20261128-175631-a45fcc0:
the first flash (to the old 0x0007) went through, the second, back to the
bundled firmware, stopped at its erase with `dfu-programmer: no device
present`, and the board was left on 0x0007 until the tester's own board check
flashed it back.

- `desktop_flash_firmware()` sends the board to its bootloader and polls
  every 100 ms until libusb lists 03eb:2fe4, then erases at once. On Linux a
  device's node is listed before udev has applied the rule that lets a user
  open it. dfu-programmer's log of the failure shows the device found and its
  DFU interface found, and then it moving on to the other devices: the open
  failed. A successful erase prints `opened interface 0...` at that point.
- It appeared on the first full run after the tester stopped running its VMs
  at a reduced priority (below): the guest is quick enough now to get there
  before udev. A fast PC is at least as exposed.
- The same function already waits out this race on the way back, when it
  connects to the application's device after the flash.
- Repetition does not show it: 40 round trips (linux-appimage and linux-deb,
  `--tests firmware --repeat 20`) passed without any fix (run
  20261128-194856-a45fcc0). Holding udev does: with the guest's event queue
  stopped (`udevadm control --stop-exec-queue`) and released 2 s after the
  bootloader appeared, its node sat at `crw------- root:root` and
  `labrador-cli update-firmware --force` failed 3 times of 3, leaving the
  board in its bootloader (`~/qa-bot/udev_race_test.py`).
- Fix (bot PR #493, branch `librador-flash-wait-bootloader-openable`): on
  Linux the wait for the bootloader ends when its device can be opened. With
  it the same test succeeded 3 times of 3, and 40 round trips passed (run
  20261128-193737-f7d54e9).

### A bulk session whose CH2 was a copy of the ADC's control register (2026-11-29)
In run 20261128-144654-08ce63a, linux-appimage's `hw.transport.bulk.measure`
opened a new session on bulk and its capture, half a second after the scope
was configured, had CH1 right (2239.7 Hz, levels and shape in limits) and
CH2 at 2.9434 V in every one of the 5,000 samples kept. No frame was lost,
and the next session (iso1) was normal. Seen once in 158 runs of that test.

- It was not a voltage. 2.9434 V is ADC code 28 at gain 4, above the 0.8 to
  2.3 V triangle SG2 was making, and every capture of a real DC level on this
  board flickers between two or three codes where this one has a single code
  5,000 times. The CH2 half of each frame held a byte that nothing was
  measuring.
- 28 is the ADC's own control register. In the two-channel mode
  `ADCA.CTRLB` is free-running, 8-bit, signed: 0x1C, at address 0x0201. The
  DMA channel that fills the CH2 half (channel 1) is meant to copy
  `ADCA.CH2.RESL`, at 0x0234. Its source address had the right high byte
  and a wrong low byte, which is what a source address written while the
  channel is live looks like.
- Four other stale sources were tried with test firmware and none reads a
  steady 28: CH2's ADC channel left in its reset state reads 25 and 26
  (a tenth of the supply), the power supply's feedback channel 33 and 34 (42
  at 6 V, 56 at 8 V), the channel the firmware never sets up 55 to 62, and
  an ADC sweeping without CH2 a steady 0 (`ch2_internal_probe.py`,
  `ch2_source_probe.py`).
- The same fault in a short-lived form shows up at about 1 in 120 bulk
  sessions that follow an iso6 session, which is where the capture above
  happened (the suite's bulk tests come straight after its iso6 main
  session). `flat_ch2_hunt.py` repeats that change of session with
  `labrador-cli` and scans librador's raw dump of the bulk stream: in 15 of
  1,500 rounds (and 2 of 500 in a second run) the CH2 half of frames 1 to 5
  was 0xFF, whatever level CH2 was at, and the firmware's own snapshot in
  each frame header had DMA channel 1 a different distance through its
  block from channel 0 (88 bytes left where channel 0 had 213; they are
  normally equal). It cleared at the next `tiny_dma_set_mode_X()`, five
  frames later. None of those 2,000 rounds stayed wrong.
- By the owner's rule (CLAUDE.md, start-of-stream glitches) the five-frame
  form is acceptable. The capture above is not that: it was still wrong
  after the stream had settled.
- The cause, from the firmware source and those snapshots:
  `tiny_dma_flush()` writes each channel's `CTRLA` to zero and then sets
  `RESET`. A channel in the middle of a burst only stops when the burst
  ends, and `RESET` can only be set on a stopped channel, so now and then a
  channel goes into the set-up with its old state. After iso6, which runs
  the two ADC channels without their interrupt, the transfer-complete flag
  is always set. `tiny_dma_set_mode_X()` resets channel 0 a second time
  before setting it up and does not do that for channel 1, so the write
  that enables channel 1's interrupt runs its handler at once, and the
  handler enables the channel before its source address has been written.
  That is why only CH2 shows it.
- (2026-12-26: the cause below is not the one; see the entry on two firmware
  faults above.)
- Not derived: why the capture above stayed wrong through the mode sets
  that follow in the same session start, when the 17 short-lived cases all
  cleared at the first of them.
- Every bulk frame's header carries the mode the firmware is in and where
  its two ADC DMA channels are (`main_aio_bulk_send`, bytes 7 to 16), and
  the iso metas carry the mode. librador reads neither. They are what made
  this diagnosable from a dump (`LABRADOR_DUMP_BULK`).
- The app's window has a watchdog for flat captures (`App.cpp`,
  "uninitialised-state suspicion"), but it acts only when both inputs are
  flat. `--auto-qa`'s hardware tests and `labrador-cli` have none.
- The suite used to turn the capture into the error "no upright square fits
  the samples". It now measures each input's swing first and fails an input
  that is flat with its level and what should have been there.
- Fix: bot PR #496, stacked on #470 (opened 2026-11-30, after the soak
  below and on the owner's word). Firmware with a `tiny_dma_flush()` that
  stops each channel, waits until it has stopped and only then resets it,
  with interrupts off for those cycles (bot branch
  `firmware-dma-rebuild-reset`; QA branch `qa/fw-000e`, the image renumbered
  0x000E and built with avr-gcc 12.5.0, which rebuilds the 0x000D image byte
  for byte). All
  rounds are the ones `flat_ch2_hunt.py` runs, counted with one rule
  (a CH1 or CH2 half constant for two or more frames after the first):

  | Firmware | Rounds | Starts with a constant half | Wrong after settling |
  |---|---|---|---|
  | 0x000D | 2,000 | 18 (17 on CH2, 1 on CH1 for 55 frames) | 0 |
  | with the fix | 3,268 | 2 | 1 |

  - The 3,268 are 168 with a test build, 600 with the image CI bundled, and
    a soak of 2,500 more on that image (owner's request, 2026-11-29).
  - The one "wrong after settling" was round 598 of the 600: SG2 stopped.
    After the last mode set of the session start its output dipped to the
    level of the old "off" table and then sat at about 2.0 V, so CH2 read a
    DC level where the triangle should have been (a real one: it flickers
    over five codes). It did not come back in the 2,500 rounds of the soak,
    and it never happened in the 2,000 without the change or in a recorded
    QA run. It cannot be pinned on the change and cannot be ruled out; with
    more rounds on the fix's side, a single event there is also where a
    rare fault unrelated to the change would most likely land.
  - The two starts the fix still had: CH1's half at 28 (the same control
    register) for five frames after a waveform's mode set, and CH2's half
    at one stale value for two frames while the session start passed
    through the one-channel mode. So the fix removes the common way into a
    half-set-up channel and not every way.
  - The suite at the `thorough` level on `qa/fw-000e` (run
    20261129-113911-06d1bea) passed on linux-deb, windows10 and macos: five
    clean 60 s windows in every transport's soak and the firmware round
    trip on 0x000E. windows10 had two interrupted soak windows first (bulk:
    287 frames lost; iso6: a window copy that fell behind), as that VM also
    has on 0x000D (1 window in 16 over the two days before, 2 in 17 here);
    the fix's code does not run during a soak.
  - A narrower change was not tried: give channel 1 the same second reset
    before its set-up that channel 0 already has in
    `tiny_dma_set_mode_X()`, and leave `tiny_dma_flush()` and the
    generators' channels alone.
- One more thing the dumps show, which is start-of-stream and harmless:
  between a single-channel mode request reconfiguring the ADC (in the USB
  interrupt) and the main loop rebuilding the DMA, channel 1 goes on copying
  CH2's result register, which has stopped changing. Usually that is a few
  samples. When the main loop is inside the previous rebuild's wait it can
  be a frame or two of one stale value, in frames whose checksum fails and
  which librador throws away.
- The tools are scratch scripts on the tester (`~/qa-bot`): `flat_ch2_hunt.py`,
  `ch2_internal_probe.py`, `ch2_source_probe.py`, `dma_rebuild_ab.py`,
  `dma_fix_verify.py`. Each flashes the release's firmware back when it ends.

### An iso6 stream that never lined up, on 32-bit Windows 10 (2026-11-29)
The second full run on the final build failed one test: windows10-x86's
`hw.transport.iso6.measure` (run 20261129-002920-1460586). Its four captures,
1.6 s apart in all, had every frame lost or corrupt, and the next test on the
same transport, in a new session, passed, as did all eight restarts after it.

- The guest did not stall. librador's log for that session shows the search
  for the six endpoints' alignment failing 740 times and the transfers
  restarted together 20 times, from the first frame to the last. A normal
  start on Windows has none or a handful of failed searches and at most
  three restarts.
- It is the start-up problem of iso6 that PRs #472, #483 and #485 work on,
  in a case their recovery did not get out of within the session. Rough
  starts (50 or more failed searches) turn up on every platform, 7 in the 425
  iso6 sessions of the newest runs outside Windows 7, and all but this one
  recovered inside a capture or two (`~/qa-bot/iso6_starts.py`).
- On the run's page the failed test's plots show it as discontinuities (the
  owner's observation): every jump in the capture sits on a 125-sample
  boundary, where one endpoint's slice of the frame meets the next, sample
  125 of every frame on CH1 and samples 125 and 375 on CH2. Endpoint 0's
  third of each frame comes from another frame than the rest. No passing
  capture of that target has a jump pattern on those boundaries.
- The cause is in the session's diagnostic dumps (the per-packet checksum of
  each endpoint, and the metas). The data is intact: a search with a wider
  reach, run offline, finds an alignment that explains the metas in 46 of the
  63 dumps, and in every one endpoint 0 is 17 to 19 frames from the other
  five, where `realign_iso6()` reaches 16.
  - At the first start no packet was empty and endpoint 0 was 16 to 19
    frames ahead: its first transfer had run that long before the others
    started (16 ms is one tick of Windows' default timer).
  - After each restart every endpoint began with empty packets, endpoint 0
    with 15 to 18 more or fewer than the others, while the first packets with
    data arrived within a frame or two of each other on all six. librador
    counted the empty ones as frames, which put endpoint 0 17 to 19 frames
    out again, so every restart ended in another.
- Fix (bot PR #495, on top of #485): each data endpoint and the meta endpoint
  count from their first packet that carries something. On the dumps, the 43
  restarted streams with a known alignment then lie 0 or 1 frame apart.
- Measured on windows10-x86 with `--tests hw.transport.iso6.restarts_831hz
  --repeat 30` (nine iso6 sessions a round). Without the fix (run
  20261129-030625-1460586): rounds 4 and 8 failed and in round 16 the stream
  stalled and labrador.exe crashed (0xC0000005) while tearing the session
  down; 10 of 158 sessions restarted their transfers, 47 times in all and 23
  in one session, and 8 realigned. With it (run 20261129-033628-0d28269): 30
  rounds of 30 passed; 46 of 300 sessions restarted, 47 times in all and
  never more than twice, and all 46 realigned.
- The crash in that run was a second fault, a race in the restart itself
  (fixed in the same PR). `hold_for_resync()` counted each transfer it held
  as retired, so the count the polling thread's loop waits on stood at zero
  from the last one being held until all were submitted again; and the
  callbacks run on whichever thread is handling libusb's events, which is the
  caller's while it is inside a synchronous control transfer. The crashed
  session's log has `iso_polling_function thread finished` straight after
  `spawned`. After that nothing handled events (the stall), and the teardown
  freed 112 transfers still in flight (the access violation). Held transfers
  now stay counted as armed. Seen once in 94 restarts; not reproducible on
  demand. With both fixes (`qa/suite-next` at dbdde69, run
  20261129-044052-dbdde69) the same 30 rounds passed again: 50 of 300
  sessions restarted, once each, all 50 realigned, and in no session did the
  polling thread finish before the teardown.
- Still there: a first start with endpoint 0 that far ahead costs one restart
  (about half a second), and that VM starts so in 6 to 15 % of iso6 sessions.
- Windows 7's iso6 trouble is not this. Of its 77 dumps from streams that
  began with empty packets, 9 line up when counted from the first data.

### A single-sample spike on CH2 added a cycle to a frequency reading (2026-11-29)
One start of `hw.transport.iso6.restarts_831hz` read CH2's 831 Hz triangle as
850.019 Hz (linux-appimage, run 20261128-200948-f7d54e9): 42 cycles counted
where 41 fit in 50 ms. No frame was lost and the triangle fitted to 1.6 %.

- This board's CH2 carries single-sample spikes: in the 13 ms of that capture
  that were kept, 23 samples sit two ADC steps (92 mV at gain 4) or more off
  their neighbours, the largest five steps (0.23 V). CH1 has none of even two
  steps.
- The crossing detector behind every frequency (`measure/SignalStats.cpp`)
  counts a rising crossing of the mid level and re-arms when the signal is
  below that level less an eighth of its swing, 0.2 V here. One sample was
  enough, so a 0.23 V dip just after the triangle's slow edge had crossed
  re-armed it and the next sample counted again.
- It is the board's noise against how the frequency is counted, and it would
  have failed about one start in 300, which is one full run in two. The gain
  tests already avoid the detector for their small signals for this reason.
- Fix (bot PR #494, branch `measure-crossings-ignore-single-sample-spikes`): a signal
  whose last period was at least 10 samples long must be below the re-arm
  level in two samples running. On the captures of the newest 12 runs the two
  detectors differ on 34 of 2,220 traces of a driven input: the failing one
  (12 cycles before, 11 after, where 11.06 fit), CH2 at gain 64 (16 to 37
  before, 11 to 14 and 29 to 30 after, where 11 or 30 fit), one capture that
  had lost frames, and idle inputs carrying crosstalk. A lost or repeated USB
  frame still moves the count by 0.4 %.
- `labrador-cli measure` uses the same detector, so the server's CLI check on
  CH2 was exposed to the same thing over its 0.2 s window.

### A shape limit had no room for the noise an input is allowed (2026-11-29)
The shape residual limits (sine 6 %, triangle 3 %, sawtooth 9 %, square 14 %)
were "about twice the worst clean capture", measured on 2 Vpp signals from one
generator, and were applied to every signal. The transport tests drive CH2
with a 1.5 Vpp triangle while SG1 runs too. Over some 400 captures that had
lost nothing its residual read 0.9 to 3.4 %, and in one run three of them
failed at 3.002, 3.13 and 3.25 % (two at 4474 Hz on linux-deb-i386, one at
831 Hz on windows10, run 20261128-175631-a45fcc0).

- The noise on that input, 20 to 37 mV RMS over a window on this board, is
  1.3 to 2.5 % of a 1.5 V swing by itself, and the noise floor test accepts
  30 mV. So a board at the noise limit could not have passed these, which is
  an inconsistency between two limits and not a reading of this board.
- The limit is now the shape's allowance plus the allowed noise as a fraction
  of the signal's swing (`tol::shapeResidual`): 5 % for those triangles,
  4.5 % for a 2 Vpp triangle, 7.5 % for a 2 Vpp sine. A capture broken by
  lost frames reads 55 to 180 %, and the expected shape must still fit best
  of the four.

### On Ubuntu 22.04 and Debian 12, unplugging the board can abort the app (2026-11-28)
linux-deb-i386 aborted at the start of the firmware round trip in two runs of
three (exit 134), always with the same line from libusb:
`usbi_mutex_destroy: Assertion `pthread_mutex_destroy(mutex) == 0' failed.`
It has nothing to do with 32 bits. The i386 guest is Debian 12, whose system
libusb is 1.0.26, and the .deb links the system libusb.

- A run under gdb in the guest (`~/qa-bot/i386_fw_gdb.py`) gave the
  backtrace: `libusb_close` <- `usbCallHandler::teardown_connection` <-
  `desktop_flash_firmware` <- `librador_flash_firmware`, on the only thread
  using the handle.
- libusb 1.0.25 and 1.0.26 have a bug in `libusb_set_interface_alt_setting`:
  when the device is no longer attached it calls
  `usbi_mutex_unlock(&dev_handle->lock)` without having locked it (1.0.24 and
  1.0.27 are balanced; checked in the four releases' `core.c`). The mutex then
  looks held for good, and `libusb_close`, which destroys it, trips the
  assertion that the same two releases have in `threads_posix.h`.
- librador's teardown deselects the streaming alt setting before closing,
  "best effort" when the board has already left. So the crash needs only a
  board that has gone before the teardown: sent to its bootloader for a flash,
  or unplugged. Whether it happens is a race with libusb's hotplug thread
  marking the device detached.
- Unplugging was tried directly in the Debian 12 guest (`~/qa-bot/
  unplug_test.py`): the app running and streaming, then the board's USB device
  removed through sysfs (`remove`, which produces the kernel's remove event as
  an unplug does). The app aborted with that assertion in 2 of 3 tries.
  Deauthorising the device instead, which leaves the device node and sends no
  remove event, never reproduced it (5 of 5 survived), because libusb never
  sees the board go.
- Ubuntu 22.04 ships libusb 1.0.25, Debian 12 ships 1.0.26; Ubuntu 24.04 (the
  tester's x86_64 guest) ships 1.0.27, which is why linux-deb never showed it.
  The AppImage, macOS and Windows builds carry their own libusb.
- Fix (bot PR #492, branch `librador-teardown-gone-device`): the teardown asks
  the board for its status first and deselects the alt setting only if it
  answers. With it (`qa/suite-next` at 5cafb9b) the app survived 3 of 3
  unplugs in the same guest, and `--tests firmware --repeat 6` on
  linux-deb-i386 passed all six round trips (run 20261128-112814-5cafb9b).

### Every librador session leaked 146 MB, which ended the 32-bit runs (2026-11-28)
The 32-bit Windows 10 target never finished `--auto-qa`: with the 831 Hz battery
it ended in `terminate called after throwing an instance of 'std::bad_alloc'`
after 115 of 118 tests (run 20261128-051028-dba7a80, exit 3), and before the
battery in an access violation (0xC0000005) inside the firmware round trip
(run 20261128-023947-961f30a). That looked like a weakness of the 32-bit
firmware flash. It was the process running out of address space, and the
round trip only got the blame because it runs last.

- A librador session allocates three `o1buffer`s (CH1, CH2 and the 750 kS/s
  one), each three `int` arrays and a `bool` array of 3.75 million entries,
  about 49 MB. `~usbCallHandler()` never deleted them, and `~o1buffer()` left
  `buffer_daq` behind, so every `librador_init()` to `librador_exit()` leaked
  146 MB.
- Measured without a board on the dev Mac, with a harness that opens and
  closes ten sessions: the heap in use went from 0.1 MB to 1,470 MB, 146.5 MB
  a session. With the fix it settles at 2.8 MB after the first.
- `--auto-qa` opens about 17 sessions (one per transport test and per firmware
  step). A 64-bit process gets away with it, since the pages are never touched
  again; a 32-bit Windows process has 2 GB and is gone after 13. The app opens
  one session per launch, so users only leaked at exit.
- With the fix (bot PR #491, branch `librador-free-session-buffers`; QA branch
  `qa/suite-next`) windows10-x86 passed 133 of 133, its first clean run, the
  firmware round trip included (run 20261128-091646-1976bff).
- linux-deb-i386 still aborts at the start of the round trip in two runs of
  three (libusb's `usbi_mutex_destroy: Assertion pthread_mutex_destroy(mutex)
  == 0`, exit 134, straight after the request that sends the board to its
  bootloader). That one is not memory: it happened again with the fix in.

### A test frequency is the one the generator makes, not the one asked for (2026-11-28)
The owner asked for the 2 kHz battery to move to 2237 Hz, so that it, like the
831 Hz one, can't hide a lost USB frame. Working out why 2 kHz hides one showed
that the nominal frequency is the wrong thing to look at.

- The generator's DAC timer and the scope's ADC share the 48 MHz clock, and
  librador rounds a request to whole timer ticks (min(512, 512000 / f) samples
  a period, each a whole number of ticks). A lost 1 ms frame moves everything
  after it by one frame, which is the fractional part of (realised frequency /
  1000) periods; near 0 or 1 the waveform lands back on itself.

  | Asked for | Realised | Samples a period | Shift from a lost frame |
  |---|---|---|---|
  | 2000 Hz | 1994.68 Hz | 188 exactly | 0.995 |
  | 1000 Hz | 997.34 Hz | 376 exactly | 0.997 |
  | 997 Hz | 997.34 Hz | 376 exactly | 0.997 |
  | 5000 Hz | 5006.26 Hz | 74.91 | 0.006 |
  | 10 kHz, 20 kHz, 50 kHz | 10012.5, 20000, 50000 Hz | 37.45, 18.75, 7.5 | 0.013, 0.000, 0.000 |
  | 831 Hz | 829.65 Hz | 452 exactly | 0.830 |
  | 2237 Hz | 2239.64 Hz | 167.44 | 0.240 |

- So 997 Hz, which looks as odd as 831, hides a lost frame exactly as well as
  1 kHz does, and every round point of the frequency sweep (100 Hz, 1, 2, 5,
  10, 20 and 50 kHz) and the 750 kS/s mode's 10 kHz were masked. They are now
  113, 1250, 1789, 5477, 10477, 19433 and 49487 Hz (shifts 0.11 to 0.79),
  chosen by their realised periods.
- The suite now guards this itself: every waveform test records the shift from
  the frequency librador reports and fails under 0.1 or over 0.9. The first run
  (20261128-091646-1976bff, macOS) recorded 88 of them, the battery's at 0.240
  and 0.830 as predicted. The sweep's 10 and 50 Hz points are recorded without
  a limit, because below 100 Hz the shift is under a tenth of a period whatever
  the frequency.

### CH2's noise floor reading sat a few millivolts under its limit for 115 runs (2026-11-28)
`hw.noise.ch2` failed for the first time in run 20261128-091646-1976bff
(linux-deb): 36.9 mV RMS against a 30 mV limit. Over the 115 runs since 25
November its whole-window RMS was 19.8 to 36.9 mV (median 25.0, 90th
percentile 26.9), while CH1's was 12.6 to 18.1 mV over 36 runs. The limit was
derived from "11.8 to 15.2 mV", measured before the tester sat next to the
router: CH2 picks up about 7 ms of a burst every 102.4 ms (the Wi-Fi beacon
finding below), and a 0.1 s window always holds one. The test now takes 0.5 s
and judges the median AC RMS of its 5 ms slices against the same 30 mV, which
a burst a tenth of the time can't move; the whole window's RMS and the
noisiest slice are recorded beside it.

### Over iso6 the signal generators run slow when both update at 1 MSa/s (2026-11-25)
In both VMs every iso6 capture of the signal generators read slightly low:
CH2's 2 kHz sine at about 1,995 Hz and its 4 kHz one at about 3,990 Hz, with a
shape residual above the 0.06 limit, so the `hw.gain.*` and
`hw.transport.iso6.measure` tests failed on Linux and Windows. It isn't the
VMs. Natively on air, through a test CLI with the macOS iso lockout lifted,
0.5 s captures (187,500 samples, fitted to a sine) gave:

| Transport | SG1 at 2 kHz | SG2 at 4 kHz |
|---|---|---|
| bulk | -0.009% | -0.023% |
| iso1 | -0.015% | -0.050% |
| iso6, three starts with no bad frames | -0.075% to -0.087% | -0.24% to -0.26% |

- The frames are intact (checksums match), so the board sends what it
  sampled; the time is lost on the generator side. Fitting each 125-sample
  packet separately shows the phase slipping steadily in two thirds of each
  millisecond for SG2 and in the other third for SG1, every frame.
- It depends on the generators' update rate. librador sends a waveform with
  min(512, 10^6/f) samples per period, so from 1.95 kHz up a generator is
  updated at 1 MSa/s, and at 1 kHz at 512 kSa/s. At 1 kHz iso6 measured
  exactly what bulk did. With SG2 held at DC (16 samples at 100 kSa/s), SG1's
  error halved, and the other way round SG2's fell from 0.23% to 0.07%.
- Giving the DMA channels round-robin priority in iso6 (firmware experiment
  A; the fixed ADC-first priority is there for bulk and iso1's re-arm cadence,
  which iso6 doesn't have) didn't remove it, so the cause in iso6's regime is
  still unknown.
- A librador build that updates each generator at most 512 kSa/s measured
  iso6, iso1 and bulk identically (1994.681 Hz and 3989.362 Hz on all
  three, which is the frequency librador reports for 256 and 128 samples a
  period), with iso6's residual down to bulk's. That's the fix in QA build 5
  (bot branch `librador-siggen-rate`): `FGEN_MAX_SPS` in usbcallhandler.h,
  used by librador, the app's waveform code and the arbitrary-waveform
  ceiling. It halves the samples per period above 1 kHz.

### CH2 picks up a burst every 102.4 ms on air: Wi-Fi beacons from the router next to it (2026-11-25)
Once #470 made every bulk frame arrive, `hw.gain.x64` failed on macOS on CH2
alone. At gain 64 the captured sine read 2,241 Hz instead of 2,000, its shape
residual was 0.073 to 0.080 (limit 0.06), and its minimum was 1.4 mV under the
limit. The raw captures show bursts of about 7 ms on CH2 every 102.4 ms. CH1,
on the same frames, is clean.

- The bursts don't change with the firmware (0x000C, 0x000D, or diagnostic
  builds), the transport (bulk or iso), the ADC sweep order, SG2's waveform,
  the PSU voltage, or with the PSU regulation loop frozen. Nothing in the
  firmware runs on that period.
- 102.4 ms is exactly 100 TU, the usual Wi-Fi beacon interval. air sits right
  next to the router, and its Wi-Fi is on and joined (its traffic goes over
  the dock's Ethernet). This hasn't been confirmed by switching Wi-Fi off,
  because the owner chose to note it rather than test it for now.
- So on this host `hw.gain.x64` failing on CH2 alone is expected, and it says
  nothing about the release. It needs the board (or its loopback leads) away
  from the router, or air's Wi-Fi off, before macOS can go green here.
- A separate, smaller effect does come from the board: ripple from the PSU's
  PWM (23.44 kHz, which is 48 MHz / `PSU_PER` 2048, and its 46.9 kHz harmonic)
  shows on both channels and grows with the PSU voltage, as the owner noticed.
  The PWM frequency is set in firmware (`tiny_timer.c`), so it could be moved,
  at a cost in the regulator's resolution and the switching losses.

### iso6 starts with endpoints out of step on most starts (2026-11-24)
iso6, the Windows and Linux default, splits each 1 ms frame across six data
endpoints (CH1 on 0x81 to 0x83, CH2 on 0x84 to 0x86), and librador rebuilds
frames by taking one packet from each endpoint's queue in lockstep, never
checking that the six queues started on the same frame. When one or more
didn't, every frame after that mixes neighbouring milliseconds: a whole channel
group out of step leaves both channels looking clean while about 90% of frames
fail their meta checksum, and a single endpoint out of step gives that channel
period anomalies (a 557 Hz sine reads about 1,499 Hz).

- Natively on air (release firmware 0x000C, a test CLI with the macOS iso
  lockout lifted, behind the hub): 5 of 8 starts went bad. In the VMware
  Fusion Ubuntu guest nearly every start did. iso1 was 100% throughout.
- Not the board: a diagnostic firmware build showed the host polling the six
  endpoints at the same times on every start (about 176 to 550 µs after SOF,
  all inside the window in which their buffer half is intact), with both ADC
  DMA channels in step. Moving iso6's DMA boundary to SOF+900 µs didn't help.
- Logging each endpoint's packet checksums and the metas and searching offline
  gave one clear answer per bad start (for example the CH1 group one packet
  out: 383 of 398 metas match when shifted, about 6% as assembled). VM starts
  needed shifts of up to 3 frames and meta lags of 0 to +2.
- Fix (librador only): after 8 metas in a row match no frame, search endpoint
  shifts within ±4 and meta lags within ±8 for the alignment 90% of the last
  24 metas match, and move the queues to it. With it, 8 of 8 starts were 100%
  natively and 8 of 8 in the VM (plus a 20 s VM run at 19,998 of 19,998).
  Opened as espotek-org/labrador PR #472 by espotek-qa-bot.
- librador also dropped a failed iso transfer (error or timeout) without a
  trace, putting that endpoint, or the meta stream, 33 packets out of step for
  good. That is out of the search's reach, and it hits iso1's meta pairing
  too. With a test build injecting one failed transfer 3 s into a 6 s stream,
  iso6 fell to 46% ok and delivered only 57% of samples (the search reran 136
  times and starved the ingest thread), and iso1 fell to 42% ok. A second
  commit on #472 queues the failed transfer's packets empty instead, so the
  same injection costs one 33 ms hole (99.9% ok). No transfer failed on its
  own in any run.
- The second round of VM starts reached the edge of the search: two of 8
  needed shifts of 4 frames, the most it tries (endpoint 0, the reference,
  was the one out of step).

My first reading of the VM symptoms (that the VM's late polling tore the
board's buffer, a VM-only artifact) was wrong; the native run on the release
firmware is what showed it's a librador bug that hits real hardware.

### Bulk behind a hub loses every other frame because the firmware skips late frames (2026-11-24)
The frame loss on air is specific to bulk, and it comes from how firmware
0x000C paces bulk frames, not from a lack of bandwidth. All figures are
20 s `labrador-cli stream-test` runs on air through the same hub, with SG1 at
891 Hz and SG2 at 557 Hz looped back:

| What ran | Frames intact |
|---|---|
| stock firmware, bulk | 50.4% (10,062 ok, 9,910 dropped) |
| stock firmware, iso1 and iso6 (a test build with librador's macOS iso lockout lifted; air runs Sonoma, which doesn't panic) | 100% (19,998 ok, 0 dropped); iso6 later turned out to fail on 5 of 8 starts for an unrelated reason (previous section) |
| stock firmware, bulk, host queue of 2 to 64 transfers of 3 KB to 128 KB | 49.3 to 49.9% in every variant |
| exp 1: a frame that misses its SOF is sent as soon as the pipe frees | 4.5% ok, 92% torn, 3.5% dropped |
| exp 1b: the same, but only within 200 µs of SOF | 77.1% (1.6% torn) |
| exp 2: 12-packet frames (the header moves into the last packet), no catch-up | 51.2% |
| exp 3: 12-packet frames plus catch-up within 250 µs of SOF | 98.3% in two runs (1 and 0 torn) |
| exp 4: exp 3, plus bytes 320-749 copied when the frame is queued, the head queued before the copy, catch-up within 700 µs | **100%**: 20,011 of 20,011 twice, 60,011 of 60,011 in a 60 s soak, and 100% in single-channel 375 kSa/s and 750 kSa/s modes |

What the numbers say:
- The loss is strictly every other frame (in the 891 Hz run's captures all 128
  loss runs were one frame long), and the host's queue depth doesn't matter: it
  queues about 315 ms ahead and the longest stall was 38 ms.
- The firmware queues a bulk frame only at SOF and skips the frame if the
  previous one is still draining. Behind this hub a frame started at SOF ends
  just after the next SOF, so every other frame is skipped.
- Sent back to back (exp 1), the link carries about 96.5% of 13-packet frames,
  so a 13-packet frame takes about 1.04 ms and a 12-packet one about 0.96 ms.
  Catch-up alone loses ground on every frame (77%). 12 packets alone don't
  help (51%), probably because the host backs off polling while the pipe sits
  idle between frames, so each frame starts late. With both, each late frame
  finishes a little earlier than the last and the catch-up converges (98.3%).
- exp 3's remaining 1.7% were frames that would start more than 250 µs after
  SOF. For bulk the ADC starts overwriting the transmitted half at about
  SOF+800 µs, from byte 0 (first channel) and byte 375 (second channel) at
  once, so a frame that starts late tears from byte 375 (exp 1 tore 92% of
  its frames this way). Timing dumps from instrumented firmware showed that
  under exp 3 nearly every frame went out late (1,275 of 1,365, at 160 to
  380 µs after SOF).
- exp 4 copies bytes 320 to 749 into a 448-byte buffer when the frame is
  queued, so only the first channel's writer can meet bytes still on the
  wire, and it starts behind them: a frame is safe if the host starts pulling
  it before about SOF+800 µs. Queuing the head before the copy also gives the
  host about 100 µs more, and only 8 to 11 frames per 1,365 went out late.
  RAM: 3,961 of 4,096 bytes are static; a stack-painting build measured a
  peak stack of about 60 bytes under streaming, leaving about 75 bytes spare.
  Not yet measured under the full `--auto-qa` run (signal generator, PSU and
  mode changes).
- Isochronous transfers get bandwidth reserved through the hub, so they don't
  lose frames this way. macOS uses bulk only (iso panics macOS Tahoe), so Mac
  users behind a USB-C hub or dock are the ones who lose half their frames.
  (iso6 has its own, unrelated start-up bug: previous section.)
- In the VMware Fusion Ubuntu guest, bulk on exp 4's firmware was also 100%.

exp 4 was opened as espotek-org/labrador PR #470 by espotek-qa-bot (firmware
`main.c`/`main.h`/`globals.h`/`Makefile` at version 0x000D, the 20-byte bulk
pad on `isoBuf` removed, librador's bulk parser and both firmware-version
constants, `labrafirm_000D_03.hex` bundled in place of 0x000C for desktop and
Android, the AIO transport test, CI checks and docs). Patches for every
experiment were kept in the session scratchpad. Not done: a full `--auto-qa`
run on it, a hub-less connection, and bulk on Windows or Linux. The board on
air was flashed back to the release firmware afterwards. The PR's Windows CI
job fails before building (MSYS2 can't find `mingw-w64-x86_64-libusb`), as it
already did on `unified-app`.

Doc nits found on the way: `usbcallhandler.h` says Linux and Win32 default to
iso1 (the code picks iso6), and the bulk queue comment's "~340 ms" divides by
the 750-byte payload rather than the 832-byte frame (about 315 ms).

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
The cause is the firmware's bulk pacing (previous section); plugging the board
straight into the Air is still expected to avoid it on this host, not yet
verified because it needs hands. In the scope screenshot the 891 Hz peaks sit
alternately 1.00 ms and 1.25 ms apart, which is what a repeated millisecond
predicts (1.000 ms, then 2 × 1.122 − 1.000 = 1.244 ms).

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
`.github/workflows/linux.yml`. Still true of release cdbbb4b (2026-11-25):
the x86_64 .deb's `labrador` needs `libOpenGL.so.0`, libc, libdl, libgcc_s,
libm, libpthread, libstdc++ and libusb-1.0 (DT_NEEDED; SDL loads X11 and GL
itself at run time), so libopengl0 is the only undeclared one. The QA branch
`qa/pr470-472` carries the one-line fix so its QA release can be tested.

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

### The Linux VM sometimes loses the board's stream for good, and the cause isn't known (2026-12-28)

- **How to recognise it:** the target's `logs/serial.log` repeats "xhci_hcd
  0000:00:03.0: ERROR Transfer event TRB DMA ptr not part of current TD" for
  about a second, on every isochronous endpoint. No transfer comes back after
  that. The tests report 0 samples, and the app makes no progress until the
  runner stops it (`auto_qa.run`). It follows no build of the app: test that
  target again.
- 5 in 37 Linux targets that used the board from 26 Dec 21:00 UTC, none in the
  77 before on this host. The five: 20261226-230549-11057e7 (linux-deb),
  20261227-083926-4d4039d (linux-deb and linux-appimage),
  20261227-100107-51297b0 (linux-deb), 20261227-152808-1acb658 (linux-appimage,
  about a second before that run was stopped by hand).
- Ruled out: a stall on the host (a trace showed nothing over 4 ms at the three
  it covered on 27 Dec), builds (only the first ran beside any), deep CPU
  sleep (it was blocked during the fifth), a restart of the host (the fifth came
  after one), and the app's USB code (51297b0 lost the stream, and 8027df2, with
  the same USB code, hasn't in 14 targets).
- Two changes to the test VMs came in just before: locked memory (26 Dec) and
  0.2 ms CPU turns (27 Dec 03:45 UTC; the first loss is older). The turns were
  compared by giving every other Linux target the ordinary 2.8 ms, from 27 Dec
  15:46 UTC to the 28th: 9 targets of each, no loss in either, so it showed
  nothing. The short turns stay. Locked memory hasn't been tried by itself.
- No loss in the 20 Linux targets since the fifth (28 Dec). If it comes back,
  compare locked memory next (`mem-lock` in `host/qa_vm.py`).
- The app's hang afterwards is a fault of its own: stopping an isochronous
  stream waits for transfers that never come, so its automatic USB reset
  freezes the window. Made to happen on the board with a shim that swallows the
  transfers, 4e5d30d froze for good; with the fix (Labrador #550, released
  28 Dec) it was back in about 5 s.

### A burst of disk writes in Windows holds up QEMU's main thread, and beside builds the vCPUs wait (2026-12-27)

- The loss left open below happened again with a trace running: run
  20261226-212628-11057e7, windows11, `hw.gain.x4`, 2,059 of 2,211 frames.
  Nothing was in swap's way and no build ran. QEMU's main thread worked for
  40.9 ms without a break at 22:17:44 UTC, holding the lock every vCPU needs.
  A Windows guest skips 2,048 frames after 32 ms.
- What it works on, sampled every 0.5 ms once it had been busy for 4 ms, in
  later runs: 288 of 324 samples were the disk. The guest had queued a burst of
  writes, and `bdrv_find_conflicting_request` compared each with every other
  one. (The 40.9 ms spell itself was before the sampling started.)
- The emulated NVMe disk took 2,047 requests on each of up to 64 queues. With
  `max_ioqpairs=2,mqes=15` a guest can have 30 waiting. Copying 3,949 files
  (1.5 GB) with `robocopy /MT:64` inside Windows 10, two VMs of each in turn,
  10 rounds each, no builds: spells over 8 ms went from 3 (longest 13.0 ms) to
  none (longest 6.8), and the time spent past 4 ms from 60 ms to 10.5. A copy
  took 22 s instead of 17.5. The worst without it was 25.3 ms, in an earlier VM.
  `max_ioqpairs=1` doesn't boot: the firmware needs two queues.
- One big file written in order (1.2 GB) never caused a spell, so it is no test
  of this. Limiting the disk's bandwidth to 100 MB/s helped less (10.2 ms).
- **Beside builds there is a second cause.** Builds have twice the CPU weight of
  everything else since 26 Dec (owner: they never wait for QA). The main thread
  has a real-time priority, but the vCPUs waited over 4 ms for a real CPU about
  2,000 times a minute, up to 40 ms. In two runs beside constant builds, windows11
  lost frames in two tests (20261227-000944-86315bc), and on linux-deb the
  stream stopped in `hw.pause.beside_trigger` (20261226-230549-11057e7). **The
  app then hung there until the runner stopped it 10 minutes later.** Why it hung
  hasn't been looked at.
- Giving the vCPU threads turns of 0.2 ms instead of 2.8 (`chrt --other
  --sched-runtime`) makes the kernel run them sooner without giving them more
  time: 670 such waits a minute instead of 1,983, switching every minute for 29
  minutes. It doesn't end them (longest 34 ms), so a test beside a build can
  still lose frames. Before blaming a build of the app for lost frames, look at
  whether one of these ran: `journalctl -u 'build-vm@*'`.
- **How often, with builds one after another all the time** (run
  20261227-061952-4e5d30d, with the disk and the short turns fixed): 3 losses in
  8 rounds of 71 tests on Windows. All three are the 2,048-frame
  skip: about 2,185 frames dropped, then the app restarts the stream. At each,
  no single wait was over 14 ms, but the vCPUs waited 5 to 9 ms again and again.
- **"The frequency of the test before, and no frame lost" is that same loss.** The
  restart takes about as long as a test waits before it measures, so the
  buffer still holds the old signal: 2,242 Hz where 829.6 was asked for, then
  829.6 where 2,242 was. `logs/auto-qa.log` says `iso6: restarted all 112
  transfers together` just before it. Three in 20,445 recorded waveform tests.
- The test VM's CPU weight of 1000 never counted: it was alone in its slice.
  `host/system-qa.slice` puts it before the host's other VMs and services.
  Builds still go before it.
- `multipathd`, which Ubuntu Server starts at a real-time priority, held a vCPU
  up for 418 ms once and 88 ms once in the same run. `host/setup.sh` switches it off.

### Beside builds the host swapped the test VM out, and QEMU waited up to 98 ms for it (2026-12-26)

- From 25 Dec 23:53 to 26 Dec, Windows guests lost frames outside bulk in 3
  runs, in about 3,000 board tests: 20261225-140529-4922e18 (`hw.noise`),
  20261225-154201-4922e18 (`hw.sweep.f44527hz`) and 20261226-004851-4922e18
  (`hw.noise.ch2`). The first was mostly torn frames (1,134 bad, 39 dropped).
  The other two were dropped ones, 4,117 and 2,056, which is about two and one
  of the 2,048-frame jumps that a stall of over 32 ms costs a Windows guest.
- A bpftrace of QEMU's main thread and `qa-board` ran beside the tester for
  7 hours. While three build VMs started (09:49 to 09:53 UTC, 317 pages a
  second swapped out), the main thread waited more than 8 ms for its own
  memory to be read back from swap about 60 times, up to 98 ms, and up to
  81 ms for a lock. That run (20261226-091848-bafcaf7) passed on Windows 10
  all the same.
- So QEMU now runs with `-overcommit mem-lock=on-fault`: what it has touched
  is never swapped out. Checked on the host in the unit's sandbox: 497 MB
  locked with it, none without. Not yet tried in a QA run.
- This doesn't explain all three. Nothing was in swap at the first (sar), and
  hardly anything moved at the third (0.6 pages a second in). No frame was
  dropped on Windows while the trace ran, so what stalled the third is open.
- Kernel 7.0.0-56 replaced 7.0.0-30 just before all this, but the counts don't
  accuse it: 0 losses in 1,230 board tests before, 3 in about 3,000 after.

### Real unplugs with a relay: the app copes on Linux (2026-12-25)
A relay in the 5 V wire of the board's USB lead (`host/relay.py`). Cutting 5 V
alone is enough: the board leaves the bus 55 to 62 ms after the command, for cuts
as short as 50 ms, and is a new device 0.36 s after its power returns.

- Eight replug tests (group `replug` of `--auto-qa`) ran in the Linux VM with real
  cuts. All eight passed on unified-app 2d31909 and on the prototype
  `qa/slow-machines` (d3b54d4), which stops listing the USB devices while frames
  arrive and notices an unplug by the stream ending. One run of each.
- Then through the tester itself, on all five targets: 809 of 809 tests of the whole
  suite with these in it (run 20261225-233455-f56ea44), and all of these on the
  prototype (runs 20261225-120646-41a99db and 20261225-230512-1c5ea6b).
- On Windows over iso1 and iso6 the app says so only after about 2.1 s, and its window
  stands still for 1 to 2 s meanwhile. Over bulk, and on Linux and macOS, it doesn't.
  Windows also goes on delivering the old stream's frames for about a second after a
  cut, which a test must not take for the new stream.
- On Linux the app said that there was no board 0.03 to 0.4 s after the last frame, was
  streaming again at most 0.7 s after the power was back, and never went 0.1 s
  without drawing.
- The tests can fail: with the app changed to do nothing on a second connection,
  both inputs read flat after the replug. Leaving out only the gain and SG2 is
  not caught, because the app sends the input mode again and librador sends the
  gain and both generators with it.
- Of five cuts of 0.4 s, 0.9 s apart, the host counted three new devices, and logged
  "device descriptor read/64, error -71" once. The board came back every time.
- A VM learns of an unplug from usb-redir, which reports the device gone. What a
  real port does electrically, and how a real host's driver reports it, is not
  tested by this.
- With the relay in the lead the board's supply reads lower: 7.83 V where it was
  8.25 V at the 10 V setting, 6.21 V where it was 6.27 V at 8 V.

### The supply sags for 10 ms whenever its voltage is sent (2026-12-25)
Above about 4.5 V. The app sends it again every second, and the firmware's request
0xa3 restarts the converter from no duty (`TC_PSU.CCA = 0`). It clipped both
generators' waves in the first replug captures. The `hw` tests never saw it: they
set the supply once. The replug tests therefore judge 2 Vpp waves, which a sag
doesn't reach, and judge the raised supply by the median of a wave's peaks.

## VMs under QEMU/KVM on Linux (2026-12-21)

### QEMU's own USB passthrough loses the board's frames whenever QEMU is busy (2026-12-21)
The first runs on the KVM host lost frames in the soaks and in a few short
captures, differently each time. The app was never at fault: with the host's
whole USB controller given to the VM (VFIO), so that QEMU took no part, all 625
tests of linux-deb, linux-appimage, windows10 and windows11 passed (run
20261221-095527-621ef7d), and 27 of 27 stream tests were whole.

What each way of getting the board into a guest did, in 12 to 15 s
`labrador-cli stream-test`s while the tester did one of the things it does
during a run (every 2 s):

| | bulk | iso6 | iso1 |
|---|---|---|---|
| `usb-host`, PNG screendumps | 0.2 s pauses | 72% lost, 2.2 s pauses | 75% lost, 2.1 s pauses |
| `usb-host`, PPM screendumps | 21 frames lost | whole | whole |
| `usb-host`, 5 MB copies out of the guest | 35 lost | 230 corrupt | not tried |
| `usb-redir` with `usbredirect` | whole | 1 of 13 broke | 4 of 6 never came into step |
| `usb-redir` with `host/labrador_board.py` | whole | whole | whole |

- `usb-host` moves everything in QEMU's main thread, which also does the
  screendumps and the user networking. A PNG screendump compresses there, for
  about 2 s. For bulk it keeps one transfer at the board at a time (its
  `pipeline` option isn't implemented), and the board buffers about 2 ms. For
  isochronous endpoints it hands data on the moment it has some, with no
  margin, so any lateness slips that endpoint a frame against the others.
- `usb-redir` queues all the guest's bulk transfers with the kernel and holds
  60 ms of each isochronous endpoint. But `usbredirect` drops isochronous
  packets when its output passes a limit that libusbredirhost sets from the
  stream started *last*. Here that is the 8-byte checksum endpoint, so the
  limit was 1,440 bytes, under two iso1 packets, and iso1's checksums were what
  it dropped. A program that owns its output buffer isn't limited.
- `labrador_board.py` is that program, on Ubuntu's libusbredirhost. It passed
  27 of 27 streams under the same loads, at under 5% of a core.
- Giving the VM the whole controller also works, but takes every USB device
  the host has with it (the owner: "VMs can't get the whole port"), and after a
  VM was killed the controller enumerated nothing until the host rebooted.
- Drawing isn't the cause: `glxgears` full screen on llvmpipe in the guest cost
  no frames on any transport.

### QEMU's emulated USB clock skips when a screendump holds it up for 4 ms (2026-12-21)
With the board lent through `labrador_board.py` every soak and firmware flash
passed on the four VM targets, but iso6 captures still lost most of their
frames now and then, a minute or more into a session (1 test of windows10, 1 of
linux-appimage, 6 in a row of linux-deb; run 20261221-105527-621ef7d).

- The emulated xHCI starts each isochronous transfer from a timer in QEMU's
  main thread. When it finds itself more than four intervals (4 ms) late it
  starts from the present instead of catching up (`xhci_calc_iso_kick`), and
  every endpoint does so for itself, which leaves the board's six iso6 streams
  a frame or two out of step. The time skipped also piles up in usb-redir's
  queues, which drop 60 ms at a time once they hold 120.
- A 1920x1080 `screendump` holds that thread for 10.6 ms even as a PPM. Every
  12 s stream with six of them came 66 frames short, on iso1 and iso6 alike,
  and none without them did.
- `qa_vm.py` now reads the frame from the VGA device's memory with `pmemsave`,
  128 kB at a time (about 0.2 ms of the main thread each), and the controller
  makes the PNG (`vmhost.png_from_ppm`). Streams with screendumps then come
  whole.
- Anything else that is ever asked of QEMU while the board streams has the same
  4 ms to answer in.

### QA beside builds: it needs QEMU's main thread on time, not a GPU (2026-12-25)
The host also builds other projects. Beside those builds Windows and Linux runs
lost USB data, whether the builds had low priority or the QA VM had cores of its
own (7 failures and 2 errors with four threads to itself).

What cured it (`host/qa_vm.py`, `host/qa-vm@.service`, `host/qa-board.service`):

- `screen.dump` on a tmpfs, because QEMU's main thread, which runs the guest's USB
  clock, waited up to 78 ms for the disk while it wrote there.
- Real-time priority for that thread and for the board's helper. systemd's
  `CPUSchedulingResetOnFork` keeps it from the threads QEMU starts, so the guest's
  CPUs run as before.
- Less load inside the guests: `LP_NUM_THREADS=1` on Linux and Windows, with
  `WGL_SWAP_INTERVAL=4` on Windows, and Windows' own update services off in its
  images. Before that a fresh Windows session downloaded updates at 250 to 470%
  CPU for minutes (measured on another host).

The standard suite on release 64cea41, every test, with all of it:

| | alone (20261224-204020-64cea41) | beside builds (20261224-213908-64cea41) |
|---|---|---|
| linux-deb | 155 of 155, 628 s | 155 of 155, 679 s |
| linux-appimage | 150 of 150, 624 s | not run |
| windows10 | 160 of 160, 720 s | 160 of 160, 765 s |
| windows11 | 160 of 160, 720 s | 160 of 160, 767 s |
| macos | 146 of 146, 10 skipped, 399 s | 146 of 146, 10 skipped, 427 s |

No iso6 stream restarted in any of them. "Beside builds" is a Linux and a Windows
VM compiling the whole time without a cache (14 builds). That is one run of each,
and a third build beside the 8 GB macOS VM was not tried, for want of memory.

What didn't help, or wasn't needed (one night's experiments, 24 to 25 December):

- VirtualBox 7.2.22 on KVM drew on the host's Radeon and streamed whole when alone.
  Beside builds iso1 failed 3 of 3 streams and iso6 2 of 5.
- A GPU. `LP_NUM_THREADS=1` took a Linux VM drawing the app from 337% CPU to 102%,
  and virgl to between 93 and 113% (on another host).
- The pending QEMU patch that ends the two-second wrap made no visible difference
  once the main thread was on time.

### A slow disk write during a screendump costs a Windows guest two seconds of USB (2026-12-24)
The release run 20261223-130338-64cea41 failed 15 tests in a row on windows10,
and 20261224-020547-64cea41 one. The tester makes the stream slip, and
librador then couldn't get it back, in two different ways.

**The slip is ours.** Windows schedules isochronous transfers by frame number.
When QEMU's main thread is more than 32 ms late its xHCI takes the number for
one that is still to come and waits a whole wrap of the counter, 2,048 ms
(`xhci_calc_iso_kick`). In the app's log that is a jump of about 2,048 in
`frame stats: dropped=`. Every jump over 300 frames in this host's logs up to
that day is that size or a multiple of it, in Windows guests only, and the
three clean repeats of 23 December had none.

- Asking for screendumps provokes it. A 15 s iso6 stream without them was
  whole; 40 s with 76 of them lost 10,262 frames, five wraps.
- What holds the thread is mostly the disk. `ctl_screendump` has QEMU write
  each 128 kB slice to `screen.dump` on the volume the guests' disks are on, and
  QEMU does that in its main thread. Its state, sampled every half millisecond
  from the host, over 48 streams with screendumps: all 14 in which it was in
  disk wait for 32 ms or more had the two-second gap, 4 more had the gap
  without such a wait (not explained), and 30 had neither. Waits of over
  100 ms were seen.
- It comes and goes with what the disk is doing. It was common in the first ten
  minutes after a guest starts and then stopped. 18 s of flushed 4 MB writes in
  the guest did not bring it back.
- What reduces it, measured on 25 December with a Linux and a Windows build
  running beside the VM (60 s streams with about 70 screendumps, fresh boots):
  24 gaps in 8 streams as things are (5 of the 8 had one), 4 in 8 with
  `screen.dump` on a tmpfs (3 of 8), and none in 4 with the tmpfs and real-time
  priority for QEMU's main thread and the board helper. The first two are half
  iso6 and half iso1, the last iso6 only. All of it has been
  installed since (the next entry up).

**Restarting without coming back was librador's.** After the gap the six
endpoints can be up to a dozen frames apart in no order, out of reach of both
its searches, and it restarts its transfers. The restart left the USB endpoints running, and
usb-redir keeps a packet queue for each one, so the difference survived. A
recording of every packet shows four restarts in a row beginning with the
offsets they were meant to clear (-11, -12, -9, 0, -1, 1). A new session
selects the alt setting again, which empties the queues.

- Fix (bot PR #529): the restart selects the alt setting again too. Restarts
  that brought the stream back into step, with screendumps throughout: 19 of 45
  before, 16 of 16 after. The most failures in a row in one stream: 12, and 0.
- With a screendump about every 2 s, `hw.gain,hw.sweep` three times on
  windows10: 28 of 87 tests not passed and 141 restarts on the release (run
  20261224-111438-64cea41), 7 of 87 and 10 restarts with the fix (run
  20261224-112556-e23590b).

**Never restarting was librador's too.** In run 20261224-115153-e23590b, with
that fix, 23 tests in a row failed without one restart: `ok=` stood still and
`unvalidated=` rose by 1,000 a second. The release does it as well (runs
20261224-011043-64cea41, -014334-, -111438- and -113721-).

- librador keeps up to 1,056 packets for each endpoint. Past that it dropped one
  from each and marked one to skip on an endpoint with none queued. An endpoint
  that far behind delivers one a frame like the rest, so every packet it
  delivered was skipped, no frame was whole again, and only frames that arrive
  wrong ask for a restart.
- Withholding 2,048 packets of one endpoint, or of every other one, 5 s into a
  20 s stream gives the same counters: 3,782 good frames and no restart. With
  the queue limit asking for a restart (second commit of #529): 17,165 and
  17,137.
- With both fixes, `hw.gain,hw.sweep` on windows10 with a screendump about
  every 2 s: 14 of 203 tests not passed, never more than 2 in a row, over 19
  gaps (runs 20261224-193336-cdbcda8 and -195828-). The release beside it: 31 of
  203, up to 17 in a row, over 13 gaps (runs 20261224-192150-64cea41 and
  -194423-).
- That a slip can leave one endpoint behind the others is inferred. The packet
  recorder never caught it: not in 11 command-line streams of 150 s with about
  90 slips between them, nor in 34 minutes of the app's own tests.

**Reading a run:**

- A gap still fails the test it lands in, with or without the fix. A windows
  run with one or two failed stream tests and a jump of about 2,048 in
  `dropped=` just before them is this, not the build.
- Run 20261224-113721-64cea41 counts for nothing: another agent traced the
  host's QEMU during it.

### An automatic library upgrade restarted the VMs in the middle of a run (2026-12-22)
Ubuntu installs security updates by itself, and needrestart then restarts every
service that still has an old library open. QEMU has about 40 libraries open,
libc, OpenSSL and glib among them. Reinstalling one of them (`libfdt1`) during
a run made it run `systemctl restart qa-controller.service
qa-vm@linux.service`: the run ended as stopped and the results site went with
it. `host/setup.sh` and `bootstrap.sh` now tell needrestart to leave the VMs,
the board's service, the poll and the dispatcher alone, and the same upgrade
during a run changed nothing. A test VM gets the new libraries at its next
start, the others at the next reboot.

### Released firmware 0x0014 fails its bulk tests on this host (2026-12-22)
The first full run of the release (d83f41e) with the wired board on this host:
764 passed, none failed, 10 skipped (the iso tests macOS doesn't run) and 7
errors, on all five targets (run 20261222-052447-d83f41e). Every error is
"reading the board's stored calibration failed", and in each log the 0xad
request was stalled on all three tries while the board streamed over bulk
(`LIBUSB_ERROR_PIPE`; the test's own message says -1001 because librador then
counts the board as disconnected). It is the firmware fault of Labrador PR
#524, whose fix is firmware 0x0015. The old tester's logs have the same stalls
in 42 targets since 1 December, nearly all of them recovered by the retry. Its
board was behind a USB hub and this one isn't. Until that firmware is
released, a release that fails here with only that error has this fault and
no other.

### A 32-bit Linux guest finds no disk when its CPU is a 64-bit one (2026-12-23)
The Debian 12 i386 image installed and then dropped to the initramfs shell with
"virtio: device uses modern interface but does not have VIRTIO_F_VERSION_1" and
no root disk. Ubuntu's SeaBIOS had put the virtio devices' registers at 56 GB
(`query-pci`: 0xe00004000), which it does when the CPU has long mode and the
guest has memory above 4 GB, and the 32-bit kernel read garbage there. Limiting
the CPU to 36 address bits didn't help. With `lm=off` the registers are at
0xfc004000 and the same disk boots. The installer had worked because its CD is
on the SATA controller. `qa_vm.py` gives every 32-bit guest such a CPU.

### The 32-bit AppImage needs a fusermount that VMware's tools used to bring (2026-12-23)
"No suitable fusermount binary found on the $PATH": the linux-i386 image has
only the FUSE library. On the old tester open-vm-tools had pulled fuse3 in, as
gvfs does on a desktop. The Linux images install fuse3 themselves now. With it
and the 32-bit CPU, linux-deb-i386 passed 155 of 155 and linux-appimage-i386
150 of 150 (run 20261222-164529-621ef7d), and windows10-x86 160 of 160 (run
20261222-145804-621ef7d).

### A restart is over before sshd is seen to be down (2026-12-21)
The Windows build waited for sshd to stop answering after `Restart-Computer`,
and gave up after ten minutes with the guest long since back. QEMU's user
networking accepts a connection to the forwarded port whether or not the guest
is there and holds it until the guest answers, and Windows restarts here in
about 20 s, so each probe outlasted the restart and succeeded. The build now
compares Windows' boot time before and after.

### Installs that never finished under HVF take minutes under KVM (2026-12-21)
On the Air, QEMU under macOS's HVF didn't get Windows Setup past its first
stage in 20 minutes. On the KVM host (4 vCPUs of an i7-6700K, NVMe disk,
Hyper-V enlightenments) Windows 10 was installed and answering ssh in 7
minutes and settled in another 25. The Ubuntu image builds in 2 minutes.

## VMs under VMware Fusion 26H1 (2026-11-25)

- **A soak in a VM is judged in windows it is allowed to have interrupted
  (2026-11-28).** Everything below about the Windows soaks comes to this: about
  once in three or four minutes of streaming, Fusion leaves the passed-through
  board unserviced for 0.1 to 0.9 s, and an isochronous stream loses those
  frames whatever the app does. With three 60 s soaks on each of eight VM
  targets, a full run needed 24 minutes of streaming without one such pause,
  and rarely got it (run 20261128-051028-dba7a80: windows10's iso6 soak lost
  739 frames in one burst at 13 s, linux-deb's iso6 soak had one 0.39 s pause
  with nothing lost). The app now reports whether it runs in a virtual machine
  (`platform.virtual_machine`, from CPUID's hypervisor bit; "VMwareVMware"
  here), and a soak judges the running stream in 60 s windows. On real
  hardware (the macOS target) the first window that isn't clean fails it, as
  before. In a VM up to seven windows may be interrupted before the clean
  one, each recorded in the result; a window that lost over 5% of its frames
  is a broken link and fails at once; and a stream that keeps losing frames
  never has a clean window. Captures that had lost frames are also retaken
  with waits of 0.2, 0.4 and 0.8 s instead of three times at once, since three
  50 ms captures fit inside one pause. First run with it
  (20261128-091646-1976bff): linux-deb's three soaks each passed in their
  first window (longest pauses 24, 36 and 101 ms).
- **Windows 7: neither of Fusion's USB controllers carries all three
  transports (2026-11-28 and 29).** The Windows 7 targets install and run
  everything, but they do not pass, and what stops them is the guest's USB
  controller and its driver, on both controllers Fusion offers. What was
  measured in the windows7 VM, through the installed `labrador-cli
  stream-test` with an 831 Hz sine (`~/qa-bot/win_transport_probe.py`,
  `~/qa-bot/soak_suspects.py`) and through the app's transport tests
  (`~/qa-bot/ctl_run.py <uhci|xhci> ...`, which overrides the controller for
  one process):
  - On UHCI, with Windows 7's own driver. Through the CLI, iso1 lost nothing
    in every stream tried (three of 20 s, one of 30 s with the app's window
    open). iso6 lost nothing in four streams of five (20 and 30 s), and in the
    fifth lost 7,697 of 30,000 frames from 20 s on; with the app's window
    open it lost 735 and 23,213 of 30,000. Bulk lost 0 to 54 frames in 20,000
    whether or not anything else ran. In the app (run
    20261128-141800-08ce63a, the host quiet), every measure test passed and
    the iso1 soak passed at its fourth window, the bulk soak lost 78 to 239
    frames in each of eight windows, and iso6 failed two of eight restarts
    and lost 20,397 frames of 60,000 in its soak. In that state librador's
    log shows all six data endpoints returning empty packets while the
    checksum endpoint keeps arriving, more transfers failing every second,
    and 34 restarts of all the transfers that change nothing.
  - On xHCI. Windows 7 has no driver for it; to a Windows 7 guest Fusion's
    USB 3 controller is an Intel 8 Series one
    (`PCI\VEN_8086&DEV_8C31&SUBSYS_077A15AD`), which Intel's Windows 7
    driver 5.0.4.43 takes (VMware's KB 344598; Intel no longer distributes
    it, HP's SoftPaq sp95228 carries it). With it, bulk lost nothing (10,005
    of 10,005 frames, three times), and both isochronous transports lost
    about four frames in five even through the CLI alone (iso1 195 good of
    about 10,000, iso6 245), whole transfers coming back empty. The app's
    default transport on Windows is iso6, so nearly every hardware test
    failed there.
  - Windows 10 on the same xHCI, with Microsoft's driver, passes every
    transport, and the Linux guest on the same UHCI does too. So it is not
    the app's transports as such, and not the controller emulation alone,
    but each controller with the driver Windows 7 has for it.
  - Which of this a real Windows 7 PC shares can't be told from a VM. The
    one part that may be the app's is iso6's recovery on UHCI: after a stall
    longer than the half second of transfers it keeps queued, restarting the
    transfers doesn't bring the data endpoints back, where on Windows 10 and
    Linux it does. That would need a Windows 7 PC, or days in this VM, to
    pin down, and wasn't pursued.
  - A full standard run of both on UHCI with the build that passes
    everywhere else (20261128-231117-1460586): windows7 passed 130 of 139,
    its 9 failures all stream tests (five waveform tests and one stall on
    the default transport, the bulk soak, iso6's restarts and soak);
    windows7-x86 passed 78 of 139, with 32 tests ending in "the sample stream
    stalled", so on the 32-bit guest iso6 does not hold up at all. Everything
    that is not the app's stream passed on both: the installer and drivers,
    the three CLI checks, the screenshots, and the firmware round trip.
  The VMs are back on UHCI, where the default transport mostly works and a
  run says something about the rest of the release (installer, drivers,
  firmware round trip, the 831 Hz battery, the screenshots); the code that
  installed Intel's driver during the build is gone (commit ed12604 has it).
  Both golden images still carry that driver from the in-place update of
  28 Nov (`~/qa-bot/win7_add_xhci.py`); with no xHCI controller in the VM it
  is not loaded. The Windows 7 platforms stay out of the tester's `[run]
  platforms`. The owner parked Windows 7 on 2026-11-29 ("If Windows 7 is
  too hard we can just park it for now").
  The first try of that in-place update on windows7-x86 stopped at the
  reboot: both packages had installed, but the guest kept answering ssh for
  ten minutes after `Restart-Computer -Force`. The second try, unchanged,
  rebooted at once; the build's reboot step now logs whatever
  Restart-Computer printed, which it used to throw away.
- **iso6 in a Linux guest on Fusion's xHCI.** The guest's `xhci_hcd` lost
  track of the transfers ("Transfer event TRB DMA ptr not part of current TD",
  then "unknown event type 37", a full event ring) and the stream stopped for
  good. The first trigger was short packets: librador asked for 128 bytes per
  iso6 packet and the board sends 125, so every packet completed short
  (completion code 13 on all six endpoints). Asking for exactly 125 (bot branch
  `librador-iso6-exact-packets`, not on Windows, whose WinUSB takes only
  multiples of the endpoint's 128) let the run reach the 60 s soak, where the
  same desync came back once (completion code 1 this time). On Fusion's UHCI
  controller instead (the Linux VM's `usb_controller`), the board enumerates on
  `uhci_hcd` and no USB errors appear at all; the first full Linux run there
  ended 92 pass, 8 fail, with the firmware round trip passing.
- **iso6 drift mid-stream in both VMs.** With librador's 4 transfers (132 ms)
  queued per endpoint, a guest held up for longer let some endpoints run dry
  and not others, and each then skipped its own number of frames (Linux's
  `ISO_ASAP` and WinUSB's ASAP both carry on from the current frame). That is
  outside the start-order realignment's model: one Linux run realigned once at
  start and then failed 2,858 searches ("best 2 of 24"), and a Windows run
  2,684. At 2 kHz the result hides (a frame shift is two whole periods); at 50
  Hz a sine read as 202 Hz. Bot branch `librador-deeper-iso-queue` keeps 16
  transfers (about half a second) queued.
- **The Windows firmware round trip fails on both controllers.** The DFU
  bootloader binds libusb0; `DFU_ABORT` (no data stage) comes back as
  `LIBUSB_ERROR_IO`, where Linux gets the bootloader's stall
  (`LIBUSB_ERROR_PIPE`, then `dfuERROR`, cleared); the erase that follows is
  acknowledged ("Erase Done"), but the blank check then finds data at address
  0, and later attempts get I/O errors on every `CLRSTATUS`. The same exchange
  passes in the Linux guest and natively on macOS, so it looks like Windows'
  libusb0 path rather than VMware; it isn't verified on a real Windows PC.
  With `LIBUSB_DEBUG=4` libusb shows why the no-data requests fail: the
  bootloader binds libusb0.sys, libusb reaches it through libusbK.dll 3.0.7,
  and `winusbx_submit_control_transfer: ControlTransfer failed: [87] The
  parameter is incorrect` comes back at once for every zero-length OUT class
  request (`DFU_ABORT`, `DFU_CLRSTATUS`). That error is returned by the
  guest's own driver stack, before anything reaches VMware or the board, so it
  probably happens on a real PC too; whether the erase after it then works on
  real hardware is the open question. It matches a known libusb-win32 bug:
  zero-length control transfers fail through libusb0.sys with libusbK.dll
  3.0.7.0, the version the installer's driver packages (shared with the Qt
  app) install, and not with 3.0.8.0
  (https://sourceforge.net/p/libusb-win32/patches/16); switching the device
  to libusbK.sys was also reported to fix it
  (https://github.com/mcuee/libusb-win32/issues/45). Either is the owner's
  call: a newer third-party DLL in the installer, or new driver packages.
  **Update 2026-11-27: neither libusb patch fixes it, and libusb0.dll does.**
  The round trip failed the same way with #459's libusb patch (QA branch
  `qa/win-libusb-459`, run 20261126-221908-ba4d438) as with #465's. In one
  session, three times in a row, the app's `update-firmware --force` failed
  (with `LIBUSB_DEBUG=4`: `ControlTransfer failed: [87] The parameter is
  incorrect` for every `DFU_ABORT` and `DFU_CLRSTATUS`, then "DFU device not
  ready" twenty times, as a bootloader holding an error status can't be
  cleared), and straight after it the Qt app's `dfu-programmer.exe`, which
  talks to libusb0.sys through libusb0.dll, erased (blank check "Empty"),
  flashed, validated and launched the board every time. Bot PR #487
  (branch `windows-flash-libusb0-dll`) brings back #458, which flashes
  through libusb0.dll. With it the Windows target passed the round trip for the
  first time (run 20261127-001343-d2ed544: 0x0007 and back in 21 s, the
  board on 0x000D afterwards), 99 of 103 checks in all; the three soaks and
  one 2 s stall in `hw.siggen.ch2.sine_2khz` failed. On the QA branch with
  the recovery fix too (f33ad47, run 20261127-012339-f33ad47) the .deb passed
  100 of 100, the AppImage 95 of 95 and macOS passed; Windows passed the
  round trip again and 98 of 103 checks, failing the three soaks,
  `hw.gain.x0_5` (shape residual 0.094 on both inputs) and a trigger
  crossing 0.9 µs outside its limit, all from lost frames.
- **The "flashing failed" after a Windows target came from the recovery, not
  the flash (2026-11-27).** `desktop_bootloader_recover()` launches a stuck
  bootloader's firmware and then waited for any Labrador to appear, which the
  bootloader's own device, still listed for a moment, satisfied at once; the
  board was sent to be reflashed after it had left the bootloader, the erase
  found no device, and the recovery failed though the board ran its
  firmware. That fits the tester's native "flashing failed (code -2)" with
  the board on 0x000D minutes later (the runner now keeps that command's
  whole output, in `logs/board-firmware-after.log`, to confirm it), and the
  Windows CLI did exactly this once launching worked there. Bot PR #488 waits
  for the application's device itself.
- **iso6 in the Windows guest drifts by about 200 frames.** A QA-only build
  that counts completed transfers per endpoint showed all seven streams
  completing steadily (about 30 transfers a second each, none failed), until
  about 120 s in, when endpoints 1 and 5 and the meta stream fell 6 to 7
  transfers behind the others and stayed there: a schedule offset of roughly
  200 frames, far outside any realignment search. With the meta stream moved
  too, no meta lands near a frame, so every frame counts as unvalidated and no
  realignment is even attempted. It looks like the guest's WinUSB/VMware
  scheduling rather than the board, and only restarting the stream recovers
  from it.
- **The VM polls iso6 in time (2026-11-26).** The board re-arms each iso6
  endpoint from the buffer half its ADC is writing, and in iso6 the ADC starts
  rewriting each channel's first slice about 505 µs after SOF (TRFCNT at SOF
  189/564 of 750), so a host that polled endpoint 1 or 4 later than that would
  get a slice torn mid-send, which no realignment explains. A diagnostic build
  of 0x000D (vendor request 0xab returning each endpoint's latest completion
  time after SOF, a count of completions 800 µs or more after SOF and a count
  of frames with none) ruled that out: natively every endpoint completed
  between 184 and 548 µs after SOF, and in the Linux VM (UHCI) all six by
  280 µs. Neither had a late completion, and 3 native and 12 VM iso6 streams
  of 20 s had no bad frame. In the VM about 1.8 frames a second showed no
  completion on any endpoint, all six together, with no frame lost or bad.
- **iso6 endpoints deliver hundreds of frames apart in the Linux VM, and
  librador's queue bound broke the alignment (2026-11-26).** Some Linux
  `--auto-qa` streams lost their alignment for good: every realignment after
  a point failed ("best 2 of 24") until the stream ended, failing the tests in
  it (the CH2 trigger tests in one run, 12 tests from `hw.gain.x32` on in
  another). A QA-only diagnostic build (queue overflows logged, alignment
  state dumped when a search fails) showed endpoints 0 to 2 at 11,979
  packets delivered while endpoints 3 to 5 were at 11,715, 264 frames behind,
  with every 10 s transfer count level. librador bounded each iso6 queue at
  132 packets (sized for 4 queued transfers, before 16) and an overflow
  dropped the long queue's packet alone, putting that endpoint one frame
  further out of step each time (1,319 overflows in one stream), and its
  128-packet checksum history couldn't span the skew. Bot branch
  `librador-iso6-queue-skew` sizes the queues, history and checksum ring from
  the queued transfers and drops whole frames on an overflow. The same build
  saw the ingest thread held up for up to 3,234 items, close to its hand-off
  queue's 4,096-item bound, which drops packets the same way; the branch
  raises that to 70,000.
- **A VM stall leaves iso1's metas out of step (2026-11-26).** An AppImage
  iso1 soak failed after a 3,055-frame stall, with 85% of frames bad from
  then on while every transfer completed. `vmrun pause` for 3 s in the
  middle of a 45 s CLI stream test reproduces it: iso1 ended with 22,777 bad
  frames, iso6 with 61 (it realigned) and bulk with none; all three dropped
  about 3,000 frames during the pause, as they must. iso1's metas come from
  their own endpoint and were paired with frames at a fixed lag (±2), so two
  endpoints resuming a few frames apart stay unpaired. Bot branch
  `librador-iso1-realign` searches the lag over the checksum ring after
  eight misses, as iso6's realignment does; with it the same pause ended
  with 30 bad frames ("iso1 realigned: meta lag 5"). A second pause test
  left iso6 bad for the rest of the stream (22,291 frames): an offline search
  of a dump found endpoints 0 to 2 had resumed 32, 27 and 4 frames off the
  others, past librador's searches (-5 to +15). Bot branch
  `librador-iso6-resync` restarts all of iso6's transfers together when
  nothing is within reach; in three paused streams it restarted once each
  and the stream recovered (about 600 bad frames).
- **The board can be back before udev lets the user open it (2026-11-26).**
  After a firmware flash in the Linux VM (AppImage), librador found the board
  back as the application and opened it at once, and the open failed with
  EACCES (`libusb requires write access to USB device nodes`): udev hadn't
  applied the Labrador rule to the new device node yet. The round trip
  errored "could not connect to a Labrador board (code -2)". Bot branch
  `librador-flash-wait-for-app` now retries the open for up to 5 s.
- **Neither the tester nor the app's window disturbs a VM stream (2026-11-26).**
  Two Linux `--auto-qa` iso6 soaks failed on a burst of about 110 bad frames
  late in the soak (at 55 and 59 s), each close to one of the tester's VNC
  screendumps. But 60 s iso6 stream tests from the CLI in the VM came through
  whole (59,994 of 59,994 frames, no period anomaly, longest stall 34 to
  76 ms) on their own, with screendumps at 10, 25 and 40 s and `scp` pulls at
  17 and 32 s, with the app's window open and drawing beside them
  (`LABRADOR_NO_USB=1`), and with both. The soak bursts were the queue bound
  above: in the next AppImage soak that failed (112 bad frames at 31 s),
  endpoint 0 had delivered 134 packets more than the others, overflowed its
  queue, and the stream was bad until a realignment.
- **Windows with the queue-skew fix (2026-11-26, QA branch ecae87b).** The
  Windows VM passed 98 of 103 checks, every hardware measurement included;
  before it, about 35 hardware tests failed on a misaligned iso6 stream. Its
  11 realignments and 75 failed searches no longer cost a test. What failed:
  the firmware round trip (libusbK's zero-length control transfers, above)
  and so `board.firmware_after`, and the three 60 s soaks, which lost frames
  the board never got to send (sequence gaps): bulk 1,850 spread over the
  whole minute, iso1 101 in one 0.25 s pause at 29 s, and iso6 173 around
  6.4 s. The Linux VM's soaks lose none, so this is the Windows guest not
  servicing the board in time on two host cores; it isn't known on real
  hardware. The tester's native reflash after this target reported
  "flashing failed (code -2)", yet the next run found the board on the
  release firmware. Sampling the guest during 30 s CLI stream tests found it
  busy with its own background work: Defender (`MsMpEng`) at up to 34% of a
  core even idle, and while streaming Edge WebView2 processes at up to 60%,
  `backgroundTaskHost` 28%, Windows Update's `MoUsoCoreWorker` 10%, the
  guest near 97% in all and the host's `vmware-vmx` at up to 128%. Bulk lost
  3% of its frames there with no long stall (887 dropped, 356 bad in 30 s),
  and an iso6 test under the same load was 73% bad. With the iso1 and iso6
  stall recovery as well (QA branch 5da8695) Windows passed 97 of 103: iso6
  restarted its transfers 7 times and every iso6 measurement passed; what
  failed was the round trip and `board.firmware_after`, the three soaks, and
  `hw.transport.bulk.measure`, whose three windows all lost frames. The
  native reflash after it again failed within 2 s of the VM powering off
  ("ERROR WRITING NEW FIRMWARE", code -2), with the board in the bootloader
  Windows left it in; minutes later the board was on 0x000D by itself.
- On UHCI, the Windows guest streamed iso6 and iso1 from the CLI at 19,998 of
  19,998 frames each (libusbK bound to the board).
- **The Windows guest's own background load doesn't cause the lost frames
  (2026-11-27).** 30 s CLI stream tests in the Windows VM on xHCI, in two
  sessions (QA branch 5da8695, then a build with librador's USB threads at
  raised priority, eaa6485), with the guest idle, with two busy loops pinning
  both vCPUs at normal priority, and with the same loops at Idle priority:

  | dropped frames | guest idle | 2 loops, normal | 2 loops, Idle priority |
  |---|---|---|---|
  | bulk | 922, 1,403 | 24, 15 | 721, 506 |
  | iso1 | 499, 0 | 0, 0 | 1,919, 0 |
  | iso6 | 0, 0 | 0, 0 | 0, 0 |

  iso6 lost nothing in any of them. Bulk lost the most with the guest idle
  and the least when the loops competed with labrador-cli at its own
  priority, and labrador-cli at High priority beside them made no difference
  (17 dropped). No transfer failed, and the longest pause in the sample
  stream was 0.08 to 0.3 s against about 0.5 s of queued transfers, so
  librador's threads always got the CPU in time. The frames went missing
  below Windows: in Fusion's emulated xHCI on air's two cores, where the
  worst tests coincided with `kernel_task` at up to 45% and the dock's
  Ethernet driver (`com.apple.DriverKit.AppleUserECM`) at up to 18%. Busy
  loops at High priority do starve librador: labrador-cli gave up after 2 s
  without samples. Raising librador's thread priorities only helps against
  load above normal priority, which also starves the app's window.
  That was CPU load alone; the guest's own disk-heavy background work does
  hold the ingest thread up, for seconds at a time (next entry).
- **A Windows guest busy with its own disk work holds librador's ingest thread
  up for 9 to 12 s (2026-11-27).** In 60 s iso6 CLI streams a few minutes
  after the app was installed, several streams went whole for 30 to 40 s and
  then delivered nothing usable for 9 to 12 s: the USB side kept completing
  transfers at the usual rate, but the ingest thread processed only a handful
  of items in that time, so its hand-off queue reached the 70,000-item
  backstop (about 10 s of iso6), the oldest items were dropped, and the
  endpoints came out of step. Guest counters sampled every 2 s beside one
  such stream showed the guest at 100% CPU with 3,000 to 5,000 disk
  transfers a second and up to 15,647 page reads a second around the stall,
  with 1.5 GB still free; a clean stream in the same session peaked at half
  that. Busy loops alone never caused it, and the tester's VNC screendumps
  and Fusion's `monitor_control.halt_desched = "FALSE"` made no difference
  (stalls in 5 of 8 streams across both, with and without dumps), and nor
  did Fusion keeping all the guest's memory resident (`MemTrimRate = "0"`,
  `prefvmx.minVmMemPct = "100"`, page sharing off: run
  20261127-030603-f33ad47 failed four signal-generator captures early on and
  the three soaks, the round trip passing). This is
  the guest's background work (Defender, Windows' services after an
  install) taking the CPU from the ingest thread in a way normal-priority
  CPU load doesn't.
  Raising librador's USB threads' priorities fixes it: in five 60 s
  streams per build under the same conditions, the combined QA branch
  (f33ad47) came through in none (pauses of 5.8 to 23.6 s, the queue
  overflowing 42 to 154 times a stream), with the event and libusb
  completion threads at time-critical and the ingest thread at high
  (`qa/win-prio2`, 8c35a48) in four (the fifth lost 55 frames, longest
  pause 0.57 s, no overflow), and with only a 60 s ingest backstop
  (`qa/win-deep`) in one, the others pausing 4 to 23 s and losing frames
  the board never sent. The guests weren't loaded identically (page reads
  peaked at 29,083, 13,985 and 38,934 a second), but all three were at
  90 to 100% CPU with 3,000 to 4,500 disk transfers a second. Bot PR #489
  (branch `librador-windows-usb-thread-priority`). The full Windows run on
  `qa/win-prio2` (run 20261127-041244-8c35a48) then passed 100 of 103, its
  best: every capture and measurement and the round trip, no queue
  overflow. Only the three 60 s soaks failed (iso6 337 dropped and 533 bad,
  iso1 311 dropped, bulk 1,234 dropped), losses this VM also has with its
  guest idle, below Windows.
- **Windows on UHCI is worse in the app (2026-11-27).** A full `--auto-qa`
  run with the Windows VM's one controller set to UHCI (run
  20261126-225839-5da8695) failed `hw.gain.x2`, the 10 Hz sweep and every
  trigger capture; iso6 ended its stream with 208,527 bad and 102,611
  dropped frames after 361 restarts, and `labrador.exe` then crashed with an
  access violation (0xC0000005) in the teardown, after "Interface released"
  and before "Device Closed" (inside `libusb_close`, or a completion arriving
  for a transfer already freed). Windows stays on xHCI. The crash hasn't
  been seen on xHCI, and the VM keeps no crash dump to look at.
  With #489's priorities as well (QA branch `qa/win-prio2`, run
  20261127-045927-8c35a48) UHCI still did worse than xHCI: 97 of 103, with
  bulk losing 6,206 frames in its soak, iso1 110 and iso6 183, and
  `hw.transport.iso6.measure` and a CH2 trigger capture failing. It didn't
  crash this time.
- **Fusion's priority on the host doesn't explain the losses (2026-11-27).**
  Every Windows session until then, hand-started runs included, ran
  `vmware-vmx` and `mksSandbox` at nice 5 (their threads at priority 26, not
  31). zsh's `BG_NICE` option, on by default even under `zsh -c`, renices a
  background job by 5, and the VM processes inherit it. The scheduled runs
  get launchd's default "light resource limits" instead, since the poll
  daemon sets no `ProcessType`. In one xHCI session started from bash, with
  both processes reniced between 60 s CLI streams (two rounds each):

  | dropped frames | nice 5 | nice 0 | nice -10 |
  |---|---|---|---|
  | bulk | 4,146, 730 | 1,673, 474 | 531, 1,930 |
  | iso1 | 0, 0 | 0, 0 | 0, 0 |
  | iso6 | 329, 0 | 864, 0 | 0, 0 |

  The 864 came with a 14.9 s pause. Bulk loses frames at every priority.
  Its anomalies come about every 21.3 ms, the length of one of librador's
  16 KB bulk transfers (16,384 / 768 bytes a frame), so the frames go
  missing where one transfer ends and the next begins, as if the next
  weren't yet queued on the real bus. The firmware can't wait for that: a
  frame has to start on the wire within 700 µs of its SOF, and the ADC
  rewrites the half being sent at about 800 µs.
  Larger transfers help without curing it. In one session (QA branch
  `qa/win-bulkx`, whose `LIBRADOR_BULK_XFER` sets the size), three rounds
  of 60 s bulk streams dropped 1,953, 490 and 156 frames with 16,384-byte
  transfers; 2,149, 784 and 378 with 16,128 (21 whole frames, so every
  transfer ends between frames); 1,258, 83 and 329 with 49,152; and 572,
  93 and 99 with 129,024 (168 frames). Ending on a frame boundary didn't
  help. Large transfers also aren't a fix for the app, since the scope
  would update in 64 to 168 ms steps, and the firmware has no RAM to
  buffer frames: the ADC's double buffer (1,500 bytes), the signal
  generators' (1,024) and the bulk tail (448) take most of the
  ATxmega32A4U's 4 KB.
- **RAW_IO cures bulk in the Windows VM (2026-11-27).** Without WinUSB's
  `RAW_IO` pipe policy (which libusbK.sys takes too) the driver queues
  librador's bulk reads itself instead of passing them all to the USB
  stack, so the pipe can sit idle between two reads. In one session, 60 s
  bulk streams alternating without and with `libusb_endpoint_set_raw_io()`
  on endpoint 0x88 lost 531, 1,889, 2,702 and 2,128 frames without it and
  none with it (60,010 of 60,010, no bad checksums, all four times). Bot
  branch `librador-windows-bulk-raw-io`. In the same session, turning the
  guest's processor idle states off (`powercfg` `IDLEDISABLE`, a hidden
  setting that `/query` lists only once `-attributes ... -ATTRIB_HIDE`
  unhides it) or keeping a host core busy (`yes`) didn't help bulk (424 to
  3,690 dropped), and iso6 was clean in five of those six streams.
  `libusb_get_max_raw_io_transfer_size()` crashes the process (0xC0000005)
  in libusbK.dll 3.0.7, the version the driver packages install;
  `libusb_endpoint_supports_raw_io()` and `libusb_endpoint_set_raw_io()`
  work. Bot PR #490. The full Windows run with it on top of #486 to #489
  (QA branch `qa/win-final`, run 20261127-081846-c16a2ad) passed 101 of
  103, the iso6 soak passing for the first time. The bulk soak lost 133
  frames and the iso1 soak 130, each in a single burst. The soaks' longest
  pauses were only 49.6 ms (bulk) and 235.7 ms (iso1), and each burst came
  within about 2 s of the one host-side screendump the runner took during
  that soak (its VNC connections in `vmware.log` at 08:30:23.4 and
  08:31:55.3 UTC, 13.6 s and 36.9 s into the soaks, against bursts 11 to
  12 s and 35.3 s into their samples). The app's log can't rule out a
  held-up thread: its big-batch check fires at 2,000 queued items, about
  0.3 s of iso6 but about 43 s of bulk. (Spotted by an independent read of
  the evidence by Codex `gpt-6.2-astra`.)
- **The runner's own follow loop doesn't cause those bursts
  (2026-11-27).** 60 s CLI streams alternately quiet and with a copy of the
  runner's follow loop beside them (two PowerShell polls every 10 s, a
  14 MB, 160-file copy every 30 s, a screendump every 20 s; QA branch
  `qa/win-final`), three rounds: 9 of 12 streams had no loss at all, and
  the bursts came with and without the loop (bulk 262 quiet, 209 watched;
  iso1 a few anomalies, no lost frames). So about once in three or four
  minutes of streaming the board goes unserviced for 130 to 260 ms, which
  no host software above Fusion can make up for. air swaps heavily: in
  3.9 days of uptime, 12.9 million pages swapped out and 12.0 million in,
  with 860 MB of swap in use with no VM running.
- **With a 4 GB Windows guest, air runs out of memory (2026-11-27).** Twelve
  60 s bulk CLI streams back to back (QA branch `qa/win-final`) with the
  host's `vm_stat 1` beside them: free memory stayed at 3 to 5 MB through
  the whole session, the host paged in up to 76,303 pages a second (median
  27, 90th percentile 3,264) and swapped in up to 9,984, and four streams
  lost frames (31, 234, 1,150 and 1,256, the last two in bursts of over a
  second). The 234 came in the middle of 6,000 to 20,000 page-ins and
  20,000 to 39,000 page-outs a second; the others don't line up as
  clearly, but the stream's start is only known to within a few seconds.
  (`vm_stat 1` repeats its header every 21 rows, followed by a row of
  totals since boot, which a parser has to skip.) With the guest at 3 GB
  (`memsize = "3072"`) swap-ins fell (90th percentile 0 a second against
  320, at most 1,280 against 9,984) but four of twelve streams still lost
  frames (79 to 988), so memory pressure isn't what causes the bursts.
- **What's left in the Windows VM is a rare freeze (2026-11-27).** Sixteen
  60 s bulk CLI streams in one session (QA branch `qa/win-final`): six lost
  frames (130 to 918), each in one burst that came with a pause of 0.5 to
  0.9 s in the data, longer than the 340 ms of reads queued, so the guest
  and Fusion's USB servicing stopped together. Fusion's `vmware.log` shows
  nothing at those times (its one notable entry, NVMe reads taking 1.1 s at
  another moment, came during a clean stream). The session was meant to
  alternate with a guest whose Defender excluded `C:\` and whose update,
  search and SysMain services were stopped, but Defender's script scanning
  refused that command as "malicious content", so nothing changed:
  excluding a whole drive looks like malware, and Tamper Protection (on)
  stops Defender being turned off from a script at all. Turning it off
  needs the Windows Security app's GUI or a golden image with Defender
  disabled during Setup.
- **Windows 10 has the same bursts as Windows 11 (2026-11-28).** A Windows 10
  22H2 golden image (target `windows10`, built in 19 minutes against Windows
  11's much longer settle) and the Windows 11 one (now target `windows11`)
  ran `qa/win-final` back to back (run 20261127-123359-c16a2ad): Windows 10
  passed 100 of 103 (bulk soak 47 dropped, iso1 soak 37, and a CH2 triangle
  capture), Windows 11 102 of 103 (only the iso6 soak, 68 dropped and 116
  bad in one burst), its best.
- **The runner's screendumps set off most of the soak bursts
  (2026-11-28).** Each host-side screendump opens a new VNC connection to
  Fusion, which sets up a remote console and sends the whole frame. In the
  Windows 10 run all three bursts fell on one: the bulk soak's dumps came
  22.7 and 52.8 s in and its bursts 22.6 and 52.76 s into its samples, the
  iso1 soak's dump 30.6 s in and its burst 30.6 s in (the iso6 soak's one
  dump at 30.6 s cost nothing). Both bursts of run
  20261127-081846-c16a2ad fell on dumps as well. Windows 11's run took five
  dumps during its soaks without a burst, and its one burst (38.6 s into the
  iso6 soak) wasn't at a dump. So five of the six soak bursts in three runs
  came with a dump, though not every dump costs frames.
- **A new VNC connection is what stalls, and only with a 3D app on screen
  (2026-11-28).** With only the CLI streaming (Windows 10, QA branch
  `qa/win-deepbulk`), sixteen 60 s bulk streams, eight of them with two
  screendumps at random recorded times and half with 64 bulk reads queued
  (1.37 s) instead of 16, lost frames once (243, no dump, 16 reads). With
  the app's GUI drawing beside them (`labrador.exe` with `LABRADOR_NO_USB=1`
  in the desktop session, QA branch `qa/win-final`), twelve streams in three
  rounds: none lost nothing in all three, full screendumps lost 315 once,
  a capture without the PNG 49 once, and a bare VNC handshake (connect to
  ServerInit, no frame) 1,859 once, at the handshake, with a 0.88 s pause.
  Every loss was in the first round, soon after boot. So setting up the
  remote console (`AddRemoteConsole`, `MVNCRegionEncoder_Create` in
  `vmware.log`) can hold Fusion's USB servicing up while the guest is
  rendering, not the frame or the host's PNG encoding.
- **A kept VNC connection can't take screendumps of a Windows guest
  (2026-11-28).** Keeping one connection per VM process and asking it for a
  full frame each time ended both Windows targets of run
  20261127-140011-c16a2ad with `TimeoutError` after about ten dumps; the
  Linux targets took 22 each over one connection and passed (run
  20261127-141617-c16a2ad: .deb 100/100, AppImage 95/95, macOS 97 plus the
  4 iso tests the app skips there). A probe holding one connection to the
  Windows 10 guest and asking for a full frame every 3 s got a whole frame
  only the first time; after that Fusion treated every request as
  incremental, answering only when something changed (the taskbar clock,
  `16x32+928+720`, once a minute) and, with the app's 3D-rendered GUI on
  screen, not at all in 3 minutes. So each screendump has to be a new
  connection, and the runner is back to that.
- **Without screendumps during `--auto-qa`, only the bulk soak fails
  (2026-11-28).** The same QA build run with the runner's periodic
  screendumps turned off (the installer's and the stall ones stayed;
  `~/qa-bot/nodump_run.py`, run 20261127-150359-c16a2ad) passed 102 of 103
  on both Windows 10 and Windows 11: the iso1 and iso6 soaks and every
  capture passed, and each bulk soak lost frames in one burst (Windows 10
  214 frames with a 0.30 s pause, Windows 11 30). So the screendumps cause
  the iso bursts in full runs, and bulk has a second cause that the CLI
  sessions saw without dumps too.
- **Windows 11 passes 103 of 103 with 64 bulk reads and no screendumps
  during `--auto-qa` (2026-11-28).** QA branch `qa/win-bulk64` (`qa/win-final`
  with `NUM_BULK_CTX` 64, 1.37 s of reads queued, instead of 16): with the
  runner's usual screendumps (run 20261127-155252-2bbc2f3) Windows 11
  passed 101 of 103 (bulk soak 152 dropped, iso6 soak a burst) and the
  Windows 10 target broke when three copies of its output in a row lost the
  `report.json.tmp` race; without periodic screendumps (run
  20261127-162850-2bbc2f3) Windows 11 passed all 103, its first clean
  Windows run, and Windows 10 had a bad session (96 of 103: 203 of 231
  frames lost in a signal-generator capture in its first two minutes, the
  bulk soak 52 dropped, the iso soaks falling behind). One clean run isn't
  proof that 64 reads matter: in the CLI 64 reads had no loss in 8 streams
  against 1 in 8 with 16.
- **The output copy no longer races the app (2026-11-28).** The runner's
  `scp -r` of `--auto-qa`'s output failed whenever the `report.json.tmp` it
  listed was renamed away mid-copy; retries usually rescued it, until three
  in a row ended a Windows 10 target. The guest now snapshots the directory
  without `*.tmp` files first (`robocopy /MIR /XF *.tmp` on Windows, `rsync
  --exclude='*.tmp'` on Linux and macOS; the Linux golden image already had
  rsync 3.2.7, and `user-data` now lists it) and the host copies the
  snapshot, with no retries.
- **The Windows 10 golden image wasn't settled (2026-11-28).** The build
  snapshotted it once an ssh `echo` answered quickly three times, 19
  minutes after starting. Booted again with automatic updates turned off by
  policy, Defender's signatures updated and its quick scan run, .NET's
  queues flushed and Automatic Maintenance started (12 minutes), it then ran
  at 90 to 100% CPU and 100 to 200 disk transfers a second for another 22
  minutes before going quiet, and every session had been reverting to the
  state before all that. It was re-snapshotted settled (`~/qa-bot/
  resettle.py`, recorded in its `base.json`), and the build now does the
  same before every Windows golden snapshot. Windows 11 needed the steps in
  another order: booted for the same treatment it was already installing
  something, and Defender's signature update failed with 0x80070652
  (another installation in progress), then, after a minute's wait, with
  0x800706BE (the RPC failed as Defender's service restarted). So
  `guest/windows/settle.ps1 -Step updates-off` turns automatic updates off,
  the build waits until the guest is quiet (six 30 s samples in a row with
  CPU under 10% and disk under 40 transfers a second), `-Step work` does
  Defender (waiting out those two codes, up to 30 minutes), .NET and
  Automatic Maintenance, and the build waits for quiet again.
  `~/qa-bot/resettle.py` runs the same `_settle` on an existing image.
- **Both Windows targets pass 103 of 103 in one run (2026-11-28).** With
  both golden images settled (Windows 11's settle took 90 minutes, nearly
  all of it waiting out the installs it was already running), QA branch
  `qa/win-bulk64` and no periodic screendumps during `--auto-qa` (run
  20261127-200844-2bbc2f3): Windows 10 103/103 (`--auto-qa` 636 s),
  Windows 11 103/103 (589 s, its installer 42 s against 86 to 122 s
  before). Which of the three changes each target needs is being separated
  by runs that leave one out.
- **Once the images are settled, the screendumps cost nothing (2026-11-28).**
  The tester exactly as deployed, screendumps every 20 s included, on the
  same QA build and the settled images (run 20261127-203510-2bbc2f3): both
  targets 103/103, with 26 and 21 screendumps taken. The dump-aligned
  bursts all came while the guests were still busy with their post-install
  work; a new VNC connection's set-up stalled USB passthrough only on top
  of that. The screendump schedule stays as it is.
- **64 bulk reads aren't needed either (2026-11-28).** `qa/win-final`
  (16 bulk reads) without periodic screendumps on the settled images (run
  20261127-205959-c16a2ad): Windows 11 103/103, Windows 10 102/103, both
  bulk soaks clean; Windows 10's one failure was `hw.transport.iso6.measure`
  (one window read CH1 at 2,030 Hz instead of 1,995). On settled images, 6
  of 7 target runs (three runs) passed every test. `qa/win-bulk64` stays an
  experiment branch.
- Rewriting a snapshotted VM's .vmx with `nvme0:0.fileName` set back to
  `disk.vmdk` makes Fusion boot the snapshot's base disk read-write
  (`DISK: OPEN nvme0:0 '.../disk.vmdk' persistent` in vmware.log), so the
  session's writes land in the golden image itself, and the next revert fails
  with "The virtual disk is used multiple times". One experiment did this to
  the Windows image, which was rebuilt. `write_vmx` now keeps whatever disk
  the .vmx already names (after a snapshot, the child `disk-00000N.vmdk`).
- On Mesa's llvmpipe the Windows guest (4 vCPUs on air's 2 cores) streamed
  badly under the app's GUI. With VMware Tools' SVGA 3D driver (9.17.11.3)
  and 2 vCPUs, `--smoke` passes and the full `--auto-qa` took 8.6 minutes
  instead of 12.8. In the 60 s soaks bulk dropped 370 frames instead of
  1,354 and iso1 41 instead of 201, but iso6 got worse: 49,404 frames came
  without their meta packet and 8,532 were dropped (one run each).
- VMware Tools' `setup.exe` is Authenticode-signed by Broadcom Inc. During
  the image build the Windows install ISO is attached too, and its own
  `setup.exe` (signed by Microsoft) is the first one a drive scan finds, so
  the installer script picks the CD labelled "VMware Tools".

- The Linux golden image (Ubuntu 24.04 cloud VMDK, cloud-init provisioning
  with the desktop packages) builds in under 5 minutes: DHCP lease after
  19 s, ssh 8 s later. OpenGL is 4.3 core from Mesa's SVGA3D driver.
- Fusion's VNC server (`RemoteDisplay.vnc.*`, bound to 127.0.0.1) offers
  security type None when no password is set, so the server captures the
  VM display with a small RFB client of its own and needs no VMware Tools.
- vmnet8's DHCP lease file is world-readable and records times in UTC; a
  lookup through `time.mktime` is an hour out under Melbourne daylight time
  and misses fresh leases, so it uses `calendar.timegm`.
- Windows 11 Setup reached 11% two minutes into the install; under QEMU it
  never finished.

## The tester's own output set Spotlight on the host, and the guests' streams lost frames (2026-11-29)

A standard run on the newest suite (20261128-121254-5cafb9b) passed linux-deb
only because a VM is allowed seven interrupted soak windows: iso6 lost 772 to
2,840 frames in each of five one-minute windows before a clean one.
linux-appimage then failed `hw.transport.iso6.restarts_831hz` on four spoilt
captures in a row. Three hours earlier (run 20261128-091646-1976bff)
linux-deb's iso6 soak had been clean at the first try.

- The host was the cause. A log of the host's CPU once a second
  (`ps`, summed for Spotlight's `mds`, `mds_stores` and `mdworker`) showed
  Spotlight at a mean of 20.7% of a core while linux-appimage ran, at 30% or
  more in 341 of 1,019 seconds and peaking at 176%, on a host with two cores
  and a VM that uses one to one and a half of them.
- What Spotlight was indexing was the QA's own output. It had 14,424 of the
  results' PNGs in its index. Every 30 s the runner copied the guest's whole
  output directory (150 to 250 files and up to 21 MB by the time of the
  soaks) and swapped it for the last copy, which made every file new again.
- Measured directly: copying one run's 254 output files into a plain
  directory under the QA home put Spotlight at 84 to 206% for seven seconds
  and indexed all 138 PNGs. The same copy into a directory whose name ends
  in `.noindex` moved it to 20% for one second and indexed nothing.
- The losses line up with the bursts to the second, three times: a
  one-minute iso6 stream in the Linux VM with every tester activity beside
  it lost 889 frames starting at 29.1 s, the second Spotlight reached 171%;
  the two soak intervals of linux-appimage that lost the most frames (1,990
  and 744) had the highest peaks (230 and 193%); and a quick run's
  `hw.siggen.ch2.triangle_831hz` failed on four spoilt captures in the eight
  seconds after the run's first pull, with Spotlight at 23 to 78%.
- No single tester activity does it alone. In the same VM a one-minute iso6
  stream through `labrador-cli` lost nothing with the runner's status polls
  beside it, or its pulls (into a temporary directory, which Spotlight
  ignores), or a screendump every 20 s, or the app's window open and
  rendering, or the window with each of those in turn
  (`~/qa-bot/soak_suspects.py` on the tester, two sessions).
- A burst of only 23 to 78% was enough once, so it is probably not the CPU
  alone; Spotlight's store also flushes to disk. That part is not measured.

What changed in the tester:

- A pull fetches only the files that are new or have changed
  (`runner.OutputPull`): the guest's snapshot command lists the copy it made
  (size and modification time per file), and the host fetches the files
  whose line changed through one sftp batch, the report last. During a soak
  that is the progress log. With the results still in a plain directory,
  Spotlight's mean while a Linux target ran fell from 20.7% to 4.0%, with
  10 seconds at 30% or more in 183.
- The results live in `results.noindex`. With both changes Spotlight's mean
  while a Linux target ran was 0.4%, with one second at 30% or more in 227,
  and its index of the results is empty. That quick run of linux-deb passed
  42 of 42 without one capture taken again (run 20261128-135715-08ce63a).
- Turning Spotlight's indexing off for the whole Mac (`sudo mdutil -a -i
  off`) would also do it. It was not done: it changes the Mac beyond the QA's
  own files, and that is the owner's decision.

**Runs started by the tester's own services ran their VM at a reduced
priority.** Looking for why 32-bit Windows 10 was taking a minute for tests
that take five seconds, the same tests turned out to take two to three times
as long on every guest as in the last run started by hand: linux-deb 664 s
against 315 s for the same 78 hardware tests, windows10 1,575 s against 507 s.

- `ps` showed the VM (`vmware-vmx`) of a queued run at priority 20, with the
  dispatcher and `qa run` at 20 as well. A process started from an ssh shell
  has 31, and a VM started that way puts itself at 63.
- A launchd daemon whose plist names no `ProcessType` runs at that reduced
  priority, and everything it starts inherits the limit: `qa dispatch`, the
  `qa run` it starts, `vmrun`, and the VM. So did `qa poll`, which means every
  scheduled release test ran this way, while most runs started during
  development were started by hand and did not.
- A VM held at 20 gives way to any ordinary process on the Mac (Spotlight,
  the results site, the News widget), which is the opposite of what a guest
  streaming USB in real time needs.
- `bootstrap.sh` now gives the poll and dispatch jobs `ProcessType
  Interactive`. A queued run's VM is at 63 again, and the 25 hardware tests
  of a quick linux-deb run took 92 s where the two quick runs before took 177
  and 182 s (run 20261128-175146-a45fcc0).

Other things the same log showed on the host, none of them changed:

- `scripts/check_site.py` fetches every link of the live site, and for those
  minutes the site's Python and `cloudflared` take about half a core each.
  Run it when no QA run is going.
- The News widget of the console account (`NewsToday2`) and `photoanalysisd`
  each took 50 to 95% of a core for a second or two, a few times an hour.
- Attaching the release's DMG for the board check sets `XProtectService` and
  `syspolicyd` to 60 to 90% for a few seconds. No VM runs at that point.

Windows 7's PowerShell 2.0 wraps what the pipeline prints at 79 characters
when its output is redirected. It cut the new listing's long paths in two,
and had been putting line breaks into the progress line the live report
shows for Windows 7. The listing, the progress line and the CLI checks' file
reads now go through `[Console]::Out`, which doesn't wrap.

## The tester itself (2026-11-26)

- `hdiutil detach` right after the DMG's `labrador-cli` exited failed once
  with exit 16 ("Resource busy"): macOS holds a just-used volume for a moment.
  That aborted a whole run before its first target; `diskimage.detach` now
  retries a busy volume for up to 30 s.
- Pulling the guest's output with `scp -r` failed once on
  `report.json.tmp`, which the app had renamed between scp listing the
  directory and copying it; the pull is tried again (up to 3 times).
- `bootstrap.sh` runs with `pipefail`, and `codesign -dv ... | grep -q`
  failed at random: `grep -q` exits at its first match, and `codesign`, still
  writing, dies of SIGPIPE. The checks let grep read all of its input.

## VMs and USB passthrough (QEMU 11.1.3, HVF, Intel macOS host; replaced by Fusion)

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
The Linux default transport is iso6, and the most likely cause is the iso6
start-up misalignment (first section), which hits nearly every start in a VM.
Under VMware Fusion (which replaced QEMU) the same guest streamed iso1 at
100%, bulk at 50% (the firmware pacing bug) and iso6 at about 9% until the
librador fix.

### QEMU's QMP socket takes one client at a time
A second connection is accepted at the socket level but never gets a greeting,
so a diagnostic script hung while the build process held QMP. The VM's VNC
display (`vncdotool`) was the way in; note that vncdotool types `:` as `;`
unless sent as the key `shift-;`.

## Windows guest

### The scheduled tasks ran the app at Below Normal priority (2026-12-13)
The December exploration campaign's F9 ("the sample stream stalled (no samples
for 2 s)", 22 times on Windows, never elsewhere) and the Windows 11 soaks whose
reader fell more than 10 s behind were neither the app nor librador. The task
definitions in `guest/windows/provision.ps1` had no `<Priority>` element, and
Task Scheduler's default is 7: the process tree under `QA-User` (svchost,
powershell, cmd, labrador.exe) ran at the Below Normal priority class (thread
base priority 6), I/O priority 1 and memory priority 2, in guests whose two
virtual CPUs are never idle (Defender, post-install work, the app's own
rendering, and on Windows 11 the console host `OpenConsole.exe` spinning at
half to three quarters of a CPU). Threads at priority 6 then sat Ready
without a CPU for seconds: thread starts, thread exits, heap allocations and
10 ms sleeps. librador's raised USB threads were not affected, which is why
streams stayed whole while everything else stalled.

Measured with a QA-only build (`qa/f9-stallwatch2` on the labrador repo) that
switched its own process between the launched priority and Normal every two
minutes of one session; operations over 400 ms, launched against Normal:

| Guest (run) | 10 ms sleeps | Thread starts | Thread exits and joins |
|---|---|---|---|
| windows11 (20261213-083054-d4c9c0b) | 180 vs 1 | 36 vs 0 | 42 vs 1 |
| windows10-x86 (20261213-090154-d4c9c0b) | 97 vs 0 | 32 vs 0 | 30 vs 0 |
| windows10 (20261213-092744-d4c9c0b) | 54 vs 0 | 10 vs 0 | 19 vs 0 |

Ruled out in the same runs: librador's raised USB threads (as many stalls with
the raise switched off), a paused guest or virtual CPU (watchdogs pinned to
each CPU at time-critical priority were never more than 0.44 s late), and the
threading library. One thread exit took 5 s at Normal priority on Windows 11,
waiting on a kernel lock, and is unexplained.

Both definitions now carry `<Priority>4</Priority>` (owner's decision,
2026-12-14). The windows10, windows11 and windows10-x86 golden images were
given the new definitions in place on 2026-12-13 (UTC): each was booted, both
tasks re-registered and the image re-snapshotted, after a `QA-User` job had
reported its priority class as BelowNormal before and Normal after (each
image's `base.json` records `task_priority_4_at`). The parked Windows 7 images
were not touched and get it when they are next built. The console host is left
alone (owner: the app should run on slow CPUs anyway).

### Atmel's DFU driver takes the bootloader and leaves it without a driver (#457, 2026-11-27)
Windows ranks all signed driver packages equally by default (the
AllSigningEqual policy, on since Windows 7), so a device gets the
newest-dated package that matches it. For the bootloader, 03EB:2FE4, that is
Atmel's `atmel_usb_dfu.inf` 2.0.0.1 (06/20/2019) wherever it's in the driver
store, ahead of Labrador's `ATxmega32A4U.inf` (02/24/2013). Atmel/Microchip
tools install it, and the Microsoft Update Catalog lists "Atmel Corporation -
Atmel USB Devices - 6/20/2019 - 2.0.0.1" for Windows 10 and later, so
Windows Update can offer it too. As #457 reports, it installs the libusb0
service but copies no `libusb0.sys`. A stand-in with those properties (same
date and version, the libusb0 service, no file copies, self-signed like
Labrador's packages) reproduced it in the Windows VM: Windows chose it over
`ATxmega32A4U.inf`, setup failed with `0xe0000217` ("A service
installation section in this INF is invalid"), the bootloader node was left
with no driver (`CM_PROB_NOT_CONFIGURED`), and `update-firmware` reported
"Board never appeared in bootloader mode". With `libusb0.sys` copied into
`System32\drivers` the node still had no driver (nothing retries it: a
`pnputil /scan-devices` didn't) until `pnputil /restart-device`; then it ran
on the stand-in's package with the libusb0 service, the app launched the
board's firmware through it, and `dfu-programmer.exe` flashed through it
three times out of three. Bot PR #486 (branch `windows-bootloader-libusb0`) makes the
installer put `libusb0.sys` there and remove bootloader nodes that have no
driver, so either package works. Verified as a user who hit #457 would get
it (QA branch `qa/win-flash-libusb0`, d2ed544, which also flashes through
libusb0.dll): with the stand-in staged, the build without the fix left the
board in its bootloader on a node with no driver; installing the fix over
it put `libusb0.sys` and `libusb0.dll` 1.2.6.0 in System32 and set the
stuck bootloader up again (dpinst's forced install on a present device did
that part). Once its node was removed, as the installer's script does with
a node that has no driver (`pnputil /remove-device` works on a node that
isn't present), the next entry into the bootloader set it up on the
stand-in's package, and a forced firmware round trip passed through it, as
two had before it on Labrador's package.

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
- A `qa run` started in the background from a non-interactive shell (`nohup
  ... &`) inherits SIGINT as ignored, so Ctrl-C-style interrupts do nothing;
  SIGTERM kills it without running its cleanup, which leaves QEMU running and
  the run's `run.json` saying "running" for good. Stopping one by hand means
  SIGTERM, then killing QEMU and removing the run's `work/` and `results/`
  directories and rebuilding the index (done once, 2026-11-24). A launchd stop
  of the poll job mid-run would leave the same mess; not handled yet.
- `launchctl bootout` returns before a KeepAlive job has gone, and bootstrapping
  it straight away fails with "5: Input/output error"; reloading also kills a
  running poll job, so bootstrap only reloads a service whose plist changed.

### With the lid closed, macOS has no display and the app stalls (2026-12-08)

From 6 Dec 2026 every macOS target stopped the same way: the app's hardware
tests all ran, then `progress.log` went quiet, and after 10 minutes the
runner stopped the app (`auto_qa.run`: "made no progress for 10 min"). The
last line in `progress.log` was whatever hardware test came last, and the
app's own log shows "phase 2/3: screenshot tour" only at 612 to 633 s, once
it was being stopped. Linux and Windows, whose displays are Fusion's, were
not affected.

- It follows the tester, not the build: release 5075270 passed the standard
  suite on macOS on 2 Dec (20261202-022815-5075270) and the same commit
  stalled on 7 Dec (20261207-020323-5075270).
- The power log has "Display is turned off" at 00:00 UTC on 6 Dec and
  nothing after it but a few blips of five seconds or less. `ioreg` reports
  `AppleClamshellState = Yes`, and `system_profiler SPDisplaysDataType`
  lists the GPU with no display at all. The last macOS target that ran to
  the end was at 14:35 UTC on 5 Dec, the first that stalled at 02:29 UTC on
  6 Dec.
- `pmset` already has `SleepDisabled 1`, `sleep 0` and `displaysleep 0`
  (`disablesleep` was set by hand), which is why the Mac kept running with
  its lid closed, and no sleep setting brings the built-in display back:
  macOS switches it off whenever the lid is shut.
- The hardware tests run on a worker thread, so they finish; what starts the
  screenshot tour is the app's main loop, which makes no progress without a
  display. Presumably it is blocked presenting frames (the app keeps vsync on
  under `--auto-qa`), but that is not confirmed.
- No user meets this: with the lid closed and no display nobody is using the
  GUI. It is the tester's surroundings, not a release fault.
- The fix that keeps the lid closed is a virtual display. An A/B on the
  tester with its lid shut, holding the run and board locks, ran the release
  DMG's own `--auto-qa` with two screenshot tests in `qamac`'s session. With
  nothing else, `CGGetActiveDisplayList` returned no active display (the
  built-in one online but asleep) and the tour hadn't started 154 s later.
  With a 1920x1080 display from CoreGraphics' private `CGVirtualDisplay`
  (what BetterDisplay and DeskPad use) active beside it, the tour finished
  in 8.4 s, both tests passed, and the screenshots show live traces from the
  board. bootstrap.sh now keeps that display up (`guest/macos/qa-display.m`).
  The other ways out were a dummy HDMI plug, or making the lid sensor read
  "open", which nobody documents for this model (its Hall sensor is reported
  to sit in the right speaker assembly) and would leave the built-in panel
  lit behind the closed lid.

Separately, from 19:29 to 22:16 UTC on 6 Dec four runs ended before their
first target because the board check (`labrador-cli update-firmware` in
`qamac`) found no board; the board was back at about 23:15 UTC. The tester's
logs don't show what took it away.

## Assumptions made while the owner was asleep (2026-11-24)

- SG2 in the screenshot tour runs at 557 Hz, a second frequency whose period
  isn't a multiple of 1 ms, alongside the suggested 891 Hz on SG1.
- Work on the app goes on labrador branches (`auto-qa-weird-freq`); nothing is
  pushed to `unified-app`, because that publishes the public beta.

## Windows 7 groundwork (2026-11-28, from research; nothing built yet)

The facts a Windows 7 SP1 target (x64 and x86) depends on, gathered from the
vendors' documentation before any build. Each needs confirming in a VM.

- Firmware: BIOS for both. 32-bit Windows 7 has no UEFI support, and 64-bit
  Windows 7 needs a CSM-style firmware (a Workstation user reported SP1 media
  not booting under VMware EFI). So the answer file needs an MBR layout, and
  the no-prompt ISO patch (UEFI only) doesn't apply.
- Disk: no inbox NVMe driver (KB2990941 adds one, but it is no longer
  distributed and has to be slipstreamed), so SATA (AHCI) instead.
- USB: no inbox xHCI driver, so UHCI, as on the Linux guest; the board is
  full speed.
- NIC: e1000e is unproven on Windows 7; plain e1000 is VMware's usual choice.
- VMware Tools: 12.4.5 is the last release for 32-bit Windows, and its
  `VMware-tools-windows-12.4.5-23787635.iso` (packages.vmware.com) supports
  Windows 7 SP1, x64 and x86, the same ISO the windows10-x86 target needs.
  Its notes require KB4474419 (SHA-2 code signing) first. Whether its SVGA
  driver gives Windows 7 OpenGL 3.2 is not documented.
- SHA-2: a fresh Windows 7 SP1 needs KB4474419 and the servicing stack update
  KB4490628 (Microsoft Update Catalog) before SHA-2-signed drivers and
  updates install; the app's driver packages and VMware Tools both need it.
- PowerShell: 2.0 ships. WMF 5.1 (KB3191566) needs .NET 4.5.2, and even then
  the OS modules the Windows 10 scripts use don't exist on 7: Get-Volume,
  Register/Start-ScheduledTask, New-NetFirewallRule, Get-PnpDevice and
  `pnputil /enum-drivers` become WMI queries, `schtasks.exe`,
  `netsh advfirewall` and `pnputil -e`.
- OpenSSH: Win32-OpenSSH's wiki says its releases install on Windows 7 and up
  (with `netsh` for the firewall rule); 10.0.0.0p2 on Windows 7 is untested.
- The app: Inno Setup 6.3+ needs an updated Windows 7 SP1 by default
  (`MinVersion` 6.1sp1); libusbK 3.0.7 still works on 7 per its maintainer,
  but whether its package is SHA-1 or SHA-256 signed is unknown; libusb
  supports Vista and newer; SDL3's docs still list every desktop Windows.
- Activation: Windows 7 Pro's KMS client key is FJ82H-XT6CR-J8D7P-XQJJ2-GPDD4;
  unactivated it runs for a 30-day grace period, which the golden snapshot
  restarts every session.

So a Windows 7 target is its own platform (BIOS, SATA, e1000, UHCI, MBR,
PowerShell-2-era provisioning), not a variant of the Windows 10 one, and it
needs three downloads besides the ISOs: VMware Tools 12.4.5, KB4474419 and
KB4490628.

## 32-bit Windows 10 on Fusion (2026-11-28)

- Fusion gives a 32-bit guest OS (`guestOS = "windows9"`) its 32-bit UEFI
  firmware (vmware.log: "The EFI ROM is EFI2.7 32-bit"), and the x86 ISO boots
  from it through bootia32.efi; the no-prompt boot image patch works as on x64.
- On an NVMe disk, Setup crashed as it started: KMODE_EXCEPTION_NOT_HANDLED in
  `stornvme.sys`, then an automatic restart into the same crash (the install
  screens showed it from 167 s on). On an IDE disk the install, provisioning,
  VMware Tools 12.4.5 (display adapter "VMware SVGA 3D" 9.17.7.4) and the
  settle all went through, and the golden image was ready in 48 minutes.
- That build was also the first with the guest scripts rewritten for
  PowerShell 2.0 (schtasks task definitions, WMI, netsh, .NET's JSON
  serializer); both desktop-session tasks ran their check job.

## 32-bit x86 Linux guest: Debian 12 i386 (2026-11-28)

- Fusion gave the `debian12` guest 32-bit UEFI firmware too, and Debian's i386
  netinst boots from it (EFI/boot/bootia32.efi), reading /boot/grub/grub.cfg,
  so replacing that file and adding preseed.cfg with xorriso (`-boot_image any
  replay` keeps both boot images) gives a menu-less, unattended install.
- The preseeded install took 8 minutes (network mirror, NVMe disk, vmxnet3),
  cloud-init's provisioning with the shared user-data 2 more, and the guest
  renders with "SVGA3D" at OpenGL 4.3 core (Mesa 22.3.6): the golden image was
  ready 11 minutes after starting.

## sshd's default shell on Windows 7 (2026-11-28)

- The first windows7 build stopped at its first file copy: ssh commands
  worked, but scp hung for half an hour. Win32-OpenSSH 10.0 installs and runs
  on Windows 7, and sftp-server.exe was on the system PATH, so it wasn't the
  PATH problem of Win32-OpenSSH #1922. With PowerShell 2.0 as sshd's default
  shell, scp hung in both modes (SFTP and legacy `scp -O`); with cmd.exe as
  the default shell both copied a file at once. PowerShell 2.0 also doesn't
  exit after `-Command` while its stdin is open.
- So every Windows image's sshd now runs cmd.exe, and the host sends each
  command as `powershell -NoProfile -NonInteractive -InputFormat None
  -EncodedCommand <base64>` with stdin closed. Run nested inside a PowerShell
  default shell, as the images built earlier had, the same command line lost
  its exit code (`exit 7` came back as 1) and PowerShell 5 wrote progress
  records to stderr as CLIXML, so the windows10, windows11 and windows10-x86
  golden images were switched to cmd.exe in place (boot, set the value,
  re-snapshot; base.json records `sshd_shell_cmd_at`).

## The i386 Linux packages and 32-bit Windows 10 on the tester (2026-11-28)

- On `qa/linux-i386` (the CI change alone, on unified-app without the fix
  PRs) every Linux target failed the same way, i386 and x86_64 alike, from the
  missing fixes (half the bulk frames lost behind the hub, iso6 out of step).
- On `qa/linux-i386-fixes` (the same CI commits on `qa/win-final`), run
  20261128-023947-961f30a: linux-appimage-i386 95/95, linux-appimage 95/95,
  linux-deb 100/100; linux-deb-i386 passed every test it reached and aborted
  in the firmware round trip (`LIBUSB_ERROR_PIPE` on a control transfer, then
  libusb's assertion `pthread_mutex_destroy(mutex) == 0`), which the x86_64
  .deb passes; windows10-x86 passed all 104 recorded tests and crashed
  (0xC0000005) in the firmware round trip after the DFU bootloader never
  appeared ("no device present"); windows10 104 passed, one sawtooth fail.
  Linux builds now report their commit; Windows builds still report null.

## The 831 Hz battery on every target (2026-11-28)

- espotek-org/labrador `qa/autoqa-831hz` (f407a2b, dba7a80, on
  `qa/linux-i386-fixes`) gives every waveform test an 831 Hz version beside
  its 2 kHz one (CLAUDE.md, the hard constraint): 28 tests. Run
  20261128-051028-dba7a80 ran them on all eight targets with images.
- At 831 Hz: 28 of 28 passed on linux-deb, linux-appimage, linux-deb-i386,
  linux-appimage-i386, windows10, windows10-x86 and windows11. On macOS 25
  passed, 2 were skipped (the iso1 and iso6 measures; librador runs bulk only
  on macOS) and `hw.trigger.ch2_rising_square_831hz` failed: no trigger within
  10 s (librador_capture_around_trigger returned -5), while its 2 kHz version
  passed in the same run and the earlier one. The one test the frame-aligned
  frequency had kept green.
- On macOS behind the hub, the bulk stream gets about one bad-checksum frame
  a second (160 in the first 140 s). Those are detected, and measure() takes
  another window, so the 2 kHz passes there aren't hiding them.

## VMware Tools on Windows 7 needs the Universal C Runtime (2026-11-28)

- With KB4490628 and KB4474419 in place, VMware Tools 12.4.5's install still
  rolled back (exit 1603): Error 1920, VGAuthService failed to start, after
  the service manager's 30 s timeouts (error 1053). The Universal C Runtime
  wasn't installed. KB2999226, the usual answer, is no longer in the Update
  Catalog for Windows 7; KB3118401 (which replaced it) installed with DISM,
  and then the Tools install succeeded (exit 3010). The build now adds it
  after the SHA-2 updates.
