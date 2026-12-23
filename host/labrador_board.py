#!/usr/bin/python3 -I
"""Lends the Labrador, and no other USB device, to the test VM that is running (qa-board.service).

QEMU connects to a socket here and gets the board through the usbredir protocol, as one USB device
of the guest's: its application firmware, or its bootloader while it is flashed. The board belongs
to the guest while QEMU is connected, and to the host otherwise.

Why not QEMU's own USB passthrough (usb-host), or the usbredirect tool (FINDINGS.md, 2026-12-21):

- usb-host does the board's transfers in QEMU's main thread, one bulk transfer at a time, and hands
  isochronous data on with no margin, so a screendump or a file copy of a few milliseconds cost
  frames. Here the guest's transfers stay queued with the kernel whatever QEMU is doing.
- usbredirect drops isochronous packets once its output is over a limit, which libusbredirhost sizes
  by the stream that started last. On this board that is the 8-byte checksum endpoint, so it threw
  iso1's checksums away. A program that owns its output buffer, as this one does, never drops.

Standard library only, over Ubuntu's libusb and libusbredirhost."""

from __future__ import annotations

import ctypes
import gc
import os
import select
import socket
import sys
import time
from ctypes import CFUNCTYPE, POINTER, Structure, byref, c_char_p, c_int, c_long, c_short, c_ssize_t, c_uint8, c_uint16, c_void_p
from pathlib import Path

# App firmware, Atmel DFU bootloader, legacy: the board re-enumerates while it is flashed.
BOARD_IDS = {(0x03EB, 0xBA94), (0x03EB, 0x2FE4), (0x03EB, 0xA000)}
SOCKET = Path("/run/qa-board/board.sock")
SCAN_EVERY_S = 0.1
WARNING = 2  # usbredirparser_warning: log warnings and errors
WRITE_CB_OWNS_BUFFER = 1  # usbredirhost_fl_write_cb_owns_buffer

usb = ctypes.CDLL("libusb-1.0.so.0")
redir = ctypes.CDLL("libusbredirhost.so.1")


class PollFd(Structure):
    _fields_ = [("fd", c_int), ("events", c_short)]


class TimeVal(Structure):
    _fields_ = [("tv_sec", c_long), ("tv_usec", c_long)]


class DeviceDescriptor(Structure):
    _fields_ = [("bLength", c_uint8), ("bDescriptorType", c_uint8), ("bcdUSB", c_uint16), ("bDeviceClass", c_uint8),
                ("bDeviceSubClass", c_uint8), ("bDeviceProtocol", c_uint8), ("bMaxPacketSize0", c_uint8),
                ("idVendor", c_uint16), ("idProduct", c_uint16), ("bcdDevice", c_uint16), ("iManufacturer", c_uint8),
                ("iProduct", c_uint8), ("iSerialNumber", c_uint8), ("bNumConfigurations", c_uint8)]


LogFn = CFUNCTYPE(None, c_void_p, c_int, c_char_p)
IoFn = CFUNCTYPE(c_int, c_void_p, c_void_p, c_int)
usb.libusb_get_device_list.restype = c_ssize_t
usb.libusb_get_device_list.argtypes = [c_void_p, POINTER(POINTER(c_void_p))]
usb.libusb_free_device_list.argtypes = [POINTER(c_void_p), c_int]
usb.libusb_get_device_descriptor.argtypes = [c_void_p, POINTER(DeviceDescriptor)]
usb.libusb_get_bus_number.argtypes = usb.libusb_get_device_address.argtypes = [c_void_p]
usb.libusb_open.argtypes = [c_void_p, POINTER(c_void_p)]
usb.libusb_get_pollfds.restype = POINTER(POINTER(PollFd))
usb.libusb_get_pollfds.argtypes = [c_void_p]
usb.libusb_free_pollfds.argtypes = [c_void_p]
usb.libusb_handle_events_timeout_completed.argtypes = [c_void_p, POINTER(TimeVal), c_void_p]
usb.libusb_error_name.restype = c_char_p
redir.usbredirhost_open.restype = c_void_p
redir.usbredirhost_open.argtypes = [c_void_p, c_void_p, LogFn, IoFn, IoFn, c_void_p, c_char_p, c_int, c_int]
redir.usbredirhost_close.argtypes = [c_void_p]
redir.usbredirhost_set_device.argtypes = [c_void_p, c_void_p]
redir.usbredirhost_read_guest_data.argtypes = [c_void_p]
redir.usbredirhost_has_data_to_write.argtypes = [c_void_p]
redir.usbredirhost_write_guest_data.argtypes = [c_void_p]
redir.usbredirhost_free_write_buffer.argtypes = [c_void_p, c_void_p]


def log(message: str) -> None:
    print(message, flush=True)


def check(result: int, what: str) -> int:
    if result < 0:
        raise OSError(f"{what}: {usb.libusb_error_name(result).decode()}")
    return result


class Lender:
    """One connection from QEMU, for as long as it lasts."""

    def __init__(self, ctx: c_void_p, conn: socket.socket):
        self.ctx, self.conn = ctx, conn
        conn.setblocking(False)
        self.closed = False
        self.out = bytearray()  # what QEMU hasn't taken yet
        self.where: tuple[int, int] | None = None  # the lent board's bus and address
        # Kept on self, because the library keeps the pointers.
        self.callbacks = (LogFn(self.on_log), IoFn(self.on_read), IoFn(self.on_write))
        self.host = redir.usbredirhost_open(ctx, None, *self.callbacks, None, b"labrador-board", WARNING,
                                            WRITE_CB_OWNS_BUFFER)
        if not self.host:
            raise RuntimeError("usbredirhost_open failed")

    def on_log(self, _priv, level: int, message: bytes) -> None:
        log(f"usbredir ({'error' if level == 1 else 'warning'}): {message.decode(errors='replace')}")

    def on_read(self, _priv, data: int, count: int) -> int:
        try:
            n = self.conn.recv_into((ctypes.c_char * count).from_address(data))
        except BlockingIOError:
            return 0
        except ConnectionError:
            n = 0
        if n == 0:
            self.closed = True
            return -1
        return n

    def on_write(self, _priv, data: int, count: int) -> int:
        self.out += ctypes.string_at(data, count)
        redir.usbredirhost_free_write_buffer(self.host, data)
        return count

    def send(self) -> None:
        while redir.usbredirhost_has_data_to_write(self.host) > 0:
            redir.usbredirhost_write_guest_data(self.host)
        if self.out:
            try:
                del self.out[:self.conn.send(self.out)]
            except BlockingIOError:
                pass
            except ConnectionError:
                self.closed = True

    def scan(self) -> None:
        """Lend the board when it is there and not lent yet, and take note when it has left."""
        devices = POINTER(c_void_p)()
        n = check(usb.libusb_get_device_list(self.ctx, byref(devices)), "listing USB devices")
        try:
            found = {}
            for i in range(n):
                d = DeviceDescriptor()
                check(usb.libusb_get_device_descriptor(devices[i], byref(d)), "reading a device descriptor")
                if (d.idVendor, d.idProduct) in BOARD_IDS:
                    at = (usb.libusb_get_bus_number(devices[i]), usb.libusb_get_device_address(devices[i]))
                    found[at] = (devices[i], f"{d.idVendor:04x}:{d.idProduct:04x}")
            if self.where is not None and self.where not in found:
                log(f"the board left bus {self.where[0]} address {self.where[1]}")
                redir.usbredirhost_set_device(self.host, None)
                self.where = None
            if self.where is None and found:
                at, (device, name) = next(iter(found.items()))
                handle = c_void_p()
                r = usb.libusb_open(device, byref(handle))
                if r < 0:  # udev hasn't given us a device that has only just appeared: next scan
                    log(f"can't open {name} yet: {usb.libusb_error_name(r).decode()}")
                    return
                r = redir.usbredirhost_set_device(self.host, handle)
                if r != 0:
                    log(f"can't lend {name} yet: usbredir status {r}")
                    return
                self.where = at
                log(f"lending {name}, bus {at[0]} address {at[1]}")
        finally:
            usb.libusb_free_device_list(devices, 1)

    def poll(self, timeout_s: float) -> None:
        poller = select.poll()
        poller.register(self.conn, select.POLLIN | (select.POLLOUT if self.out else 0))
        fds = usb.libusb_get_pollfds(self.ctx)
        i = 0
        while fds[i]:
            poller.register(fds[i].contents.fd, fds[i].contents.events)
            i += 1
        usb.libusb_free_pollfds(fds)
        poller.poll(timeout_s * 1000)

    def run(self) -> None:
        next_scan = 0.0
        while not self.closed:
            now = time.monotonic()
            if now >= next_scan:
                self.scan()
                next_scan = now + SCAN_EVERY_S
            self.send()
            self.poll(max(0.0, next_scan - time.monotonic()))
            check(usb.libusb_handle_events_timeout_completed(self.ctx, byref(TimeVal(0, 0)), None), "libusb events")
            redir.usbredirhost_read_guest_data(self.host)

    def close(self) -> None:
        redir.usbredirhost_close(self.host)  # gives the board back to the host
        self.conn.close()


def main() -> None:
    ctx = c_void_p()
    check(usb.libusb_init(byref(ctx)), "libusb_init")
    SOCKET.unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(SOCKET))
    os.chmod(SOCKET, 0o660)
    server.listen(1)
    gc.disable()  # nothing here makes reference cycles, and a collection is a pause
    log(f"waiting for a test VM on {SOCKET}")
    while True:
        conn, _ = server.accept()
        log("a test VM connected")
        lender = Lender(ctx, conn)
        try:
            lender.run()
        finally:
            lender.close()
        log("the test VM is gone; the board is the host's again")


if __name__ == "__main__":
    sys.exit(main())
