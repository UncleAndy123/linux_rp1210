"""Talks to one INLINE 6 over USB (pyusb / libusb)."""
import errno
import struct
import threading
import time

from .protocol import (C_BAUD, C_CAN_RETRY, C_CLIENT, C_CLOSE, C_ID, C_INIT_DELAY, C_OPEN, C_OPEN_DEV,
                       C_PASS_ALL, C_PROTECT, C_STATUS, C_TX_DONE, BAUD_CODES, CLOSE_CAN, CLOSE_J1939, EP_IN,
                       EP_OUT, PASS_CAN, PASS_J1939, PID, TYPE_CAN, TYPE_CMD, TYPE_J1939, VID, Parser, build)


class NotFound(OSError):
    pass


class QueueFull(TimeoutError):
    """No room in the in-flight window (frames not being acknowledged)."""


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


class Adapter:
    """Raw CAN and J1939 over an INLINE 6.

    Called from the reader thread:
      on_rx(channel_index, extended, can_id, data, timestamp_ms)          raw CAN frame
      on_j1939(channel_index, timestamp_ms, pgn, how, sa, da, data)       J1939 message (reassembled by the adapter)
    """

    def __init__(self, dev=None, on_rx=None, log=print, max_inflight=16, backend="auto", on_j1939=None,
                 on_lost=None):
        self.on_rx, self.log = on_rx or (lambda *a: None), log
        self.on_j1939 = on_j1939 or (lambda *a: None)
        self.on_lost = on_lost or (lambda reason: None)
        self.pending = {}                                  # host msgid -> [Event, result] for sends that wait
        if dev is None:
            dev, self.backend = find_device(backend)
        else:
            self.backend = "custom"
        self.dev = dev
        self.msgid, self.lock = 0, threading.Lock()
        self.waiters, self.parser = {}, Parser()            # host msgid -> [Event, code, reply data]
        self.inflight = threading.BoundedSemaphore(max_inflight)
        self.alive, self.gone, self.channel = True, False, 0
        self.enabled = set()
        self.j1939 = set()
        self.tx_ok = self.tx_err = self.rx_n = 0
        self.info = {}
        self._rx_thread = threading.Thread(target=self._reader, name="adapter-rx", daemon=True)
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
            try:
                self.on_lost(str(e))
            except Exception:
                pass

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
                        status = body[3] if len(body) > 3 else 0
                        if status:
                            self.tx_err += 1
                        else:
                            self.tx_ok += 1
                        try:
                            self.inflight.release()
                        except ValueError:
                            pass
                        w = self.pending.pop(body[2], None) if len(body) > 2 else None
                        if w:
                            w[1] = status
                            w[0].set()
                    elif len(body) >= 3:                         # reply: code, adapter msgid, host msgid, data
                        w = self.waiters.get(body[2])
                        if w and w[1] == body[0]:
                            del self.waiters[body[2]]
                            w[2] = body[3:]
                            w[0].set()
                elif typ == TYPE_CAN and len(body) >= 10:        # msgid, ts(4), flag, id(4), data
                    ts, flag, cid = struct.unpack(">IBI", body[1:10])
                    self.rx_n += 1
                    try:
                        self.on_rx(ch, bool(flag & 1), cid, body[10:18], ts)
                    except Exception as e:
                        self.log(f"rx handler: {e}")
                elif typ == TYPE_J1939 and len(body) >= 11:       # msgid, ts(4), pgn(3 LE), how, sa, da, data
                    ts = struct.unpack(">I", body[1:5])[0]
                    pgn = body[5] | body[6] << 8 | body[7] << 16
                    self.rx_n += 1
                    try:
                        self.on_j1939(ch, ts, pgn, body[8], body[9], body[10], body[11:])
                    except Exception as e:
                        self.log(f"J1939 rx handler: {e}")

    def cmd(self, code, data=b"", timeout=1.0, channel=0):
        """Send a type-0 command and return the adapter's result bytes (after the echoed MSGID).
        Safe to call from several threads: replies are matched by MSGID."""
        if self.gone:
            raise OSError("INLINE 6 disconnected")
        mid = self._next()
        w = self.waiters[mid] = [threading.Event(), code, None]
        try:
            self._write(build(TYPE_CMD, mid, data, channel, code))
            end = time.time() + timeout
            while not w[0].wait(min(0.2, max(0.0, end - time.time()))):
                if self.gone or time.time() >= end:
                    break
        finally:
            self.waiters.pop(mid, None)
        if w[2] is None:
            raise TimeoutError(f"INLINE 6: no reply to command 0x{code:02X}")
        return w[2]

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
        self.j1939 = set()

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
            r = self.cmd(C_PASS_ALL, bytes([PASS_CAN]), channel=ch)
            if r[:1] != b"\x00":
                raise OSError(f"INLINE 6 refused raw CAN on CAN{channel} ({r.hex()})")
            self.enabled = self.enabled | {channel}

    def enable_j1939(self, channel):
        """Receive J1939 messages on a channel. The adapter then does transport protocol (BAM, RTS/CTS) and
        reassembly itself; messages arrive whole through on_j1939."""
        if channel not in (1, 2):
            raise ValueError("channel must be 1 or 2")
        if channel not in self.j1939:
            r = self.cmd(C_PASS_ALL, bytes([PASS_J1939]), channel=channel - 1)
            if r[:1] != b"\x00":
                raise OSError(f"INLINE 6 refused J1939 on CAN{channel} ({r.hex()})")
            self.j1939 = self.j1939 | {channel}

    def protect(self, channel, address, name, timeout=3.0):
        """Claim and keep a J1939 address (the adapter answers claims and requests for it).
        Returns the adapter's result: 0 = claimed. Takes about 0.3 s (the J1939 claim wait)."""
        r = self.cmd(C_PROTECT, bytes([address]) + bytes(name[:8]).ljust(8, b"\0") + b"\x00\x00",
                     timeout=timeout, channel=channel - 1)
        return r[9] if len(r) >= 10 else 0xFF

    def send_j1939(self, channel, pgn, how, sa, da, data, timeout=0.0, wait=None):
        """Queue one J1939 message (any length up to 1785; the adapter does BAM or RTS/CTS). timeout: how long to
        wait for room in the in-flight window. wait: seconds to wait for the adapter's result (None = don't).
        Returns the adapter's result (0 = sent; 7 = transport failed) when waiting, else None."""
        if self.gone:
            raise OSError("INLINE 6 disconnected")
        ok = self.inflight.acquire(timeout=timeout) if timeout else self.inflight.acquire(False)
        if not ok:
            raise QueueFull("INLINE 6: messages not acknowledged")
        mid = self._next()
        w = None
        if wait is not None:
            w = self.pending[mid] = [threading.Event(), None]
        payload = bytes([0, pgn & 0xFF, pgn >> 8 & 0xFF, pgn >> 16 & 0x03, how, sa, da]) + bytes(data)
        self._write(build(TYPE_J1939, mid, payload, channel - 1))
        if w is None:
            return None
        if not w[0].wait(wait):
            self.pending.pop(mid, None)
            raise TimeoutError("INLINE 6: no result for a J1939 message")
        return w[1]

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
            raise QueueFull("INLINE 6: frames not acknowledged (bus silent, wrong channel or bit rate?)")
        ch = self.channel if channel is None else channel - 1
        payload = bytes([0, 1 if extended else 0]) + struct.pack(">I", can_id) + bytes(data[:8])
        self._write(build(TYPE_CAN, self._next(), payload, ch))

    def close(self):
        if not self.gone:
            seq = ([(C_CLIENT, bytes([CLOSE_J1939]))] if self.j1939 else []) + \
                [(C_CLIENT, bytes([CLOSE_CAN])), (C_STATUS, b""), (C_CLOSE, b"")]
            for code, data in seq:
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
