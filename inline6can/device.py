"""Talks to one INLINE 6 over USB (pyusb / libusb)."""
import errno
import queue
import struct
import threading
import time

from .protocol import (C_BAUD, C_CAN_RETRY, C_CLIENT, C_CLOSE, C_ID, C_INIT_DELAY, C_OPEN, C_OPEN_DEV,
                       C_PASS_ALL, C_STATUS, C_TX_DONE, BAUD_CODES, EP_IN, EP_OUT, PID, TYPE_CAN, TYPE_CMD,
                       VID, Parser, build)


class NotFound(OSError):
    pass


NO_PERMISSION = ("no permission for the INLINE 6: install the udev rule (the .deb does) and replug, "
                 "or run as root")


class _PyusbDevice:
    """pyusb device with the same write()/read()/close() as LibusbDevice."""

    def __init__(self, d):
        self.d = d

    def write(self, ep, data, timeout=1000):
        return self.d.write(ep, data, timeout)

    def read(self, ep, size, timeout=1000):
        return bytes(self.d.read(ep, size, timeout))

    def close(self):
        import usb.util
        usb.util.dispose_resources(self.d)


def _find_pyusb():
    import usb.core                                    # ImportError -> caller falls back to libusb
    try:
        d = usb.core.find(idVendor=VID, idProduct=PID)
    except usb.core.NoBackendError as e:
        raise ImportError("pyusb has no libusb backend") from e
    if d is None:
        raise NotFound(f"INLINE 6 (USB {VID:04x}:{PID:04x}) not found")
    try:
        if d.is_kernel_driver_active(0):
            d.detach_kernel_driver(0)
    except Exception:
        pass
    try:
        d.set_configuration()
    except Exception as e:
        if getattr(e, "errno", None) in (errno.EACCES, errno.EPERM):
            raise OSError(NO_PERMISSION) from e
        raise
    return _PyusbDevice(d)


def _find_libusb():
    from .libusb import LibusbDevice
    try:
        return LibusbDevice(VID, PID)
    except OSError as e:
        if e.errno == errno.ENOENT and "libusb-1.0 not found" not in str(e):
            raise NotFound(f"INLINE 6 (USB {VID:04x}:{PID:04x}) not found") from e
        if e.errno in (errno.EACCES, errno.EPERM):
            raise OSError(NO_PERMISSION) from e
        raise


def find_device(backend="auto"):
    """Open the first INLINE 6. backend: "pyusb" (python3-usb), "libusb" (built-in ctypes), or "auto"
    (pyusb if it's installed, otherwise libusb). Returns (device, backend name)."""
    if backend in ("auto", "pyusb"):
        try:
            return _find_pyusb(), "pyusb"
        except ImportError as e:
            if backend == "pyusb":
                raise OSError(f"pyusb unavailable ({e}): sudo apt install python3-usb") from e
    return _find_libusb(), "libusb"


def _is_timeout(e):
    return getattr(e, "errno", None) in (errno.ETIMEDOUT, 60) or "timed out" in str(e).lower() or \
        isinstance(e, TimeoutError)


def _is_gone(e):
    return getattr(e, "errno", None) == errno.ENODEV or \
        "no such device" in str(e).lower()


class Inline6:
    """Raw CAN over an INLINE 6.

    on_rx(channel, extended, can_id, data, timestamp_ms) is called from the reader thread.
    """

    def __init__(self, dev=None, on_rx=None, log=print, max_inflight=16, backend="auto"):
        self.on_rx, self.log = on_rx or (lambda *a: None), log
        if dev is None:
            dev, self.backend = find_device(backend)
        else:
            self.backend = "custom"
        self.dev = dev
        self.msgid, self.lock = 0, threading.Lock()
        self.replies, self.parser = queue.Queue(), Parser()
        self.inflight = threading.BoundedSemaphore(max_inflight)
        self.alive, self.gone, self.channel = True, False, 0
        self.enabled = set()
        self.tx_ok = self.tx_err = self.rx_n = 0
        self.info = {}
        self._rx_thread = threading.Thread(target=self._reader, name="inline6-rx", daemon=True)
        self._rx_thread.start()

    # ---------------------------------------------------------------- link
    def _next(self):
        with self.lock:
            m = self.msgid
            self.msgid = (self.msgid + 1) & 0xFF
            return m

    def _write(self, frame):
        try:
            self.dev.write(EP_OUT, frame, 1000)
        except Exception as e:
            if _is_gone(e):
                self._lost(e)
            raise

    def _lost(self, e):
        if not self.gone:
            self.gone, self.alive = True, False
            self.log(f"INLINE 6 disconnected ({e})")

    def _reader(self):
        while self.alive:
            try:
                data = bytes(self.dev.read(EP_IN, 64, 200))
            except Exception as e:
                if _is_timeout(e):
                    continue
                if _is_gone(e):
                    self._lost(e)
                    break
                if self.alive:
                    self.log(f"INLINE 6 read error: {e}")
                    time.sleep(0.2)
                continue
            for hdr, body in self.parser.feed(data):
                typ, ch = hdr & 7, hdr >> 7
                if typ == TYPE_CMD:
                    if body[0] == C_TX_DONE:                     # code, adapter msgid, host msgid, status
                        if len(body) > 3 and body[3]:
                            self.tx_err += 1
                        else:
                            self.tx_ok += 1
                        try:
                            self.inflight.release()
                        except ValueError:
                            pass
                    else:
                        self.replies.put((body[0], body[2:]))  # (code, [host msgid echo, result...])
                elif typ == TYPE_CAN and len(body) >= 10:        # msgid, ts(4), flag, id(4), data
                    ts, flag, cid = struct.unpack(">IBI", body[1:10])
                    self.rx_n += 1
                    try:
                        self.on_rx(ch, bool(flag & 1), cid, body[10:18], ts)
                    except Exception as e:
                        self.log(f"rx handler: {e}")

    def cmd(self, code, data=b"", timeout=1.0, channel=0):
        """Send a type-0 command and return the adapter's result bytes (after the echoed MSGID)."""
        mid = self._next()
        self._write(build(TYPE_CMD, mid, data, channel, code))
        end = time.time() + timeout
        while time.time() < end and not self.gone:
            try:
                c, rest = self.replies.get(timeout=max(0.01, min(0.2, end - time.time())))
            except queue.Empty:
                continue
            if c == code and rest and rest[0] == mid:
                return rest[1:]
        raise TimeoutError(f"INLINE 6: no reply to command 0x{code:02X}")

    # ---------------------------------------------------------------- CAN
    def init(self):
        """Adapter start-up sequence (as the Windows driver does it). Channels are enabled separately."""
        st = self.cmd(C_STATUS)
        if len(st) >= 9:
            self.info["firmware"] = f"{st[7]}.{st[8]:02d}"
        self.cmd(C_OPEN_DEV)
        self.cmd(C_OPEN)
        self.cmd(C_INIT_DELAY, b"\x44")
        self.cmd(C_CAN_RETRY, b"\x00\x32\x0a")                 # 50 ticks between retries, 10 retries
        ident = self.cmd(C_ID, b"\x00")
        if len(ident) > 1:
            self.info["id"] = ident[1:].decode("ascii", "replace").strip(",!= ")
        self.cmd(C_STATUS)
        self.enabled = set()

    def enable(self, channel, baud=None):
        """Receive raw CAN on channel 1 (CAN1, J1939 pins C/D) or 2 (CAN2)."""
        if channel not in (1, 2):
            raise ValueError("channel must be 1 or 2")
        ch = channel - 1
        if baud:
            if int(baud) not in BAUD_CODES:
                raise ValueError("the INLINE 6 supports 250 or 500 kbit/s")
            r = self.cmd(C_BAUD, bytes([0, BAUD_CODES[int(baud)]]), channel=ch)
            self.log(f"set {baud}k -> {r.hex() or 'ok'}")
        if channel not in self.enabled:
            r = self.cmd(C_PASS_ALL, bytes([TYPE_CAN]), channel=ch)
            if r[:1] != b"\x00":
                raise OSError(f"INLINE 6 refused raw CAN on CAN{channel} ({r.hex()})")
            self.enabled = self.enabled | {channel}

    def speed(self, channel=1):
        """Bit rate the adapter has detected on a channel, in bit/s; 0 = not detected yet (silent bus).

        Status reply bytes 2-3 seen: 40 41 silent bus, 42 42 and 43 42 live 500k bus, 40 40 after close.
        Taken as: byte 2 bit 1 = rate detected, byte 3 low bits = rate (2 = 500k; 1 = 250k assumed).
        Only CAN1's bytes are known.
        """
        st = self.cmd(C_STATUS)
        if channel != 1 or len(st) < 4 or not st[2] & 2:
            return 0
        return {1: 250000, 2: 500000}.get(st[3] & 3, 0)

    def open(self, channel=1, baud=None):
        """init() + enable(channel); channel also becomes the default for send()."""
        self.init()
        self.enable(channel, baud)
        self.channel = channel - 1
        fw = self.info.get("firmware", "?")
        self.log(f"INLINE 6 (firmware {fw}, {self.backend}) open on CAN{channel}, " +
                 (f"{baud} kbit/s" if baud else "bit rate auto-detected from bus traffic"))

    def send(self, can_id, data, extended=True, timeout=1.0, channel=None):
        """Queue one frame on `channel` (1/2; default: the one open() used). timeout=0 never waits.
        Raises TimeoutError when frames aren't being acknowledged on the bus (in-flight window full)."""
        if self.gone:
            raise OSError("INLINE 6 disconnected")
        ok = self.inflight.acquire(timeout=timeout) if timeout else self.inflight.acquire(False)
        if not ok:
            raise TimeoutError("INLINE 6: frames not acknowledged (bus silent, wrong channel or bit rate?)")
        ch = self.channel if channel is None else channel - 1
        payload = bytes([0, 1 if extended else 0]) + struct.pack(">I", can_id) + bytes(data[:8])
        self._write(build(TYPE_CAN, self._next(), payload, ch))

    def close(self):
        if not self.gone:
            for code, data in ((C_CLIENT, b"\x40"), (C_STATUS, b""), (C_CLOSE, b"")):
                try:
                    self.cmd(code, data, timeout=0.5)
                except Exception:
                    break
        self.alive = False
        self._rx_thread.join(1)
        close = getattr(self.dev, "close", None)
        if close:
            try:
                close()
            except Exception:
                pass
