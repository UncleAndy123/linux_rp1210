"""Minimal libusb-1.0 backend via ctypes, used when pyusb (python3-usb) isn't installed.

Only what the INLINE 6 needs: find by VID/PID, claim interface 0, synchronous bulk transfers.
Errors are raised as OSError with an errno, like pyusb, so the driver handles both backends the same way.
"""
import ctypes
import ctypes.util
import errno

# libusb error codes -> errno
_ERRNO = {-1: errno.EIO, -2: errno.EINVAL, -3: errno.EACCES, -4: errno.ENODEV, -5: errno.ENOENT,
          -6: errno.EBUSY, -7: errno.ETIMEDOUT, -8: errno.EOVERFLOW, -9: errno.EPIPE, -10: errno.EINTR,
          -11: errno.ENOMEM, -12: errno.ENOSYS}
_NAMES = {-1: "I/O error", -2: "invalid parameter", -3: "access denied", -4: "no such device",
          -5: "not found", -6: "busy", -7: "timed out", -8: "overflow", -9: "pipe error",
          -10: "interrupted", -11: "out of memory", -12: "not supported"}


class _DeviceDescriptor(ctypes.Structure):
    _fields_ = [("bLength", ctypes.c_uint8), ("bDescriptorType", ctypes.c_uint8), ("bcdUSB", ctypes.c_uint16),
                ("bDeviceClass", ctypes.c_uint8), ("bDeviceSubClass", ctypes.c_uint8),
                ("bDeviceProtocol", ctypes.c_uint8), ("bMaxPacketSize0", ctypes.c_uint8),
                ("idVendor", ctypes.c_uint16), ("idProduct", ctypes.c_uint16), ("bcdDevice", ctypes.c_uint16),
                ("iManufacturer", ctypes.c_uint8), ("iProduct", ctypes.c_uint8),
                ("iSerialNumber", ctypes.c_uint8), ("bNumConfigurations", ctypes.c_uint8)]


def _load():
    for name in (ctypes.util.find_library("usb-1.0"), "libusb-1.0.so.0", "libusb-1.0.so"):
        if name:
            try:
                lib = ctypes.CDLL(name)
                break
            except OSError:
                continue
    else:
        raise OSError(errno.ENOENT, "libusb-1.0 not found: sudo apt install libusb-1.0-0")
    vp, pp, i, u8, uc_p = ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p), ctypes.c_int, ctypes.c_uint8, \
        ctypes.POINTER(ctypes.c_ubyte)
    sig = {
        "libusb_init": (i, [pp]),
        "libusb_exit": (None, [vp]),
        "libusb_get_device_list": (ctypes.c_ssize_t, [vp, ctypes.POINTER(pp)]),
        "libusb_free_device_list": (None, [pp, i]),
        "libusb_get_device_descriptor": (i, [vp, ctypes.POINTER(_DeviceDescriptor)]),
        "libusb_open": (i, [vp, pp]),
        "libusb_close": (None, [vp]),
        "libusb_get_configuration": (i, [vp, ctypes.POINTER(i)]),
        "libusb_set_configuration": (i, [vp, i]),
        "libusb_kernel_driver_active": (i, [vp, i]),
        "libusb_detach_kernel_driver": (i, [vp, i]),
        "libusb_claim_interface": (i, [vp, i]),
        "libusb_release_interface": (i, [vp, i]),
        "libusb_bulk_transfer": (i, [vp, u8, uc_p, i, ctypes.POINTER(i), ctypes.c_uint]),
    }
    for fn, (res, args) in sig.items():
        f = getattr(lib, fn)
        f.restype, f.argtypes = res, args
    return lib


def _err(rc, what):
    return OSError(_ERRNO.get(rc, errno.EIO), f"{what}: {_NAMES.get(rc, 'libusb error %d' % rc)}")


class LibusbDevice:
    """Opened and claimed USB device with pyusb-style write()/read()."""

    def __init__(self, vid, pid, interface=0):
        self.lib, self.ctx, self.h, self.intf = _load(), ctypes.c_void_p(), None, interface
        rc = self.lib.libusb_init(ctypes.byref(self.ctx))
        if rc:
            raise _err(rc, "libusb_init")
        try:
            self._open(vid, pid)
        except BaseException:
            self.close()
            raise

    def _open(self, vid, pid):
        L = self.lib
        lst = ctypes.POINTER(ctypes.c_void_p)()
        n = L.libusb_get_device_list(self.ctx, ctypes.byref(lst))
        if n < 0:
            raise _err(n, "libusb_get_device_list")
        found, last = False, 0
        try:
            for k in range(n):
                d = _DeviceDescriptor()
                if L.libusb_get_device_descriptor(lst[k], ctypes.byref(d)) or \
                        (d.idVendor, d.idProduct) != (vid, pid):
                    continue
                found = True
                h = ctypes.c_void_p()
                last = L.libusb_open(lst[k], ctypes.byref(h))
                if last == 0:
                    self.h = h
                    break
        finally:
            L.libusb_free_device_list(lst, 1)
        if self.h is None:
            if found:
                raise _err(last, "open")
            raise OSError(errno.ENOENT, "device not found")
        if L.libusb_kernel_driver_active(self.h, self.intf) == 1:
            L.libusb_detach_kernel_driver(self.h, self.intf)
        cfg = ctypes.c_int(0)
        if L.libusb_get_configuration(self.h, ctypes.byref(cfg)) or cfg.value != 1:
            rc = L.libusb_set_configuration(self.h, 1)
            if rc:
                raise _err(rc, "set_configuration")
        rc = L.libusb_claim_interface(self.h, self.intf)
        if rc:
            raise _err(rc, "claim_interface")

    def _bulk(self, ep, buf, n, timeout):
        done = ctypes.c_int(0)
        rc = self.lib.libusb_bulk_transfer(self.h, ep, buf, n, ctypes.byref(done), int(timeout))
        if rc and not (rc == -7 and done.value):           # a timeout after partial data still returns it
            raise _err(rc, "bulk transfer")
        return done.value

    def write(self, ep, data, timeout=1000):
        data = bytes(data)
        buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        return self._bulk(ep, buf, len(data), timeout)

    def read(self, ep, size, timeout=1000):
        buf = (ctypes.c_ubyte * size)()
        n = self._bulk(ep, buf, size, timeout)
        return bytes(buf[:n])

    def close(self):
        if self.h is not None:
            self.lib.libusb_release_interface(self.h, self.intf)
            self.lib.libusb_close(self.h)
            self.h = None
        if self.ctx:
            self.lib.libusb_exit(self.ctx)
            self.ctx = ctypes.c_void_p()
