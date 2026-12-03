"""Built-in adapter layer: Cummins INLINE 6 (USB 0afe:0004), raw CAN and the adapter's J1939 mode."""
from lrp1210.adapter import Adapter, NotFound as UsbNotFound, QueueFull
from lrp1210.adapter_api import AdapterBase, NotFound, TxQueueFull

API_VERSION = 1


class InlineSix(AdapterBase):
    NAME = "inline6"
    DESCRIPTION = "Cummins INLINE 6 (USB)"
    CHANNELS = 2
    PROTOCOLS = ("CAN", "J1939")
    SPEEDS = (250000, 500000)
    AUTOBAUD = True                 # the adapter detects 250k/500k from bus traffic
    DEVICE_ID = 1
    OPTIONS = {
        "backend": "USB access: auto (default), pyusb or libusb",
        "baud": "force 250 or 500 kbit/s instead of auto-detect (experimental)",
    }

    def __init__(self, options, events, dev=None):
        super().__init__(options, events)
        self._dev = dev             # tests pass a simulated USB device
        self.a = None

    def open(self):
        ev = self.events
        try:
            a = Adapter(dev=self._dev, log=ev.log, backend=self.options.get("backend", "auto"),
                        on_rx=lambda ch, ext, cid, data, ts: ev.can(ch + 1, ext, cid, data, ts),
                        on_j1939=lambda ch, ts, pgn, how, sa, da, data: ev.j1939(ch + 1, pgn, how, sa, da, data, ts),
                        on_lost=ev.lost)
        except UsbNotFound as e:
            raise NotFound(str(e)) from e
        try:
            a.init()
        except Exception:
            a.close()
            raise
        self.a = a
        self.info = dict(a.info, backend=a.backend)

    def close(self):
        if self.a:
            try:
                self.a.close()
            except Exception:
                pass

    def enable_can(self, channel, bitrate):
        force = self.options.get("baud")
        if bitrate is None and force:
            bitrate = int(force) * 1000
        self.a.enable(channel, bitrate // 1000 if bitrate else None)

    def bitrate(self, channel):
        return self.a.speed(channel)

    def send_can(self, channel, extended, can_id, data):
        try:
            self.a.send(can_id, data, extended, timeout=0, channel=channel)
        except QueueFull as e:
            raise TxQueueFull(str(e)) from e

    def enable_j1939(self, channel):
        self.a.enable_j1939(channel)

    def claim_j1939(self, channel, address, name):
        return self.a.protect(channel, address, name) == 0

    def send_j1939(self, channel, pgn, how, sa, da, data, wait=None):
        try:
            return self.a.send_j1939(channel, pgn, how, sa, da, data, timeout=0, wait=wait)
        except QueueFull as e:
            raise TxQueueFull(str(e)) from e
        except TimeoutError:
            return -1                                     # no result in time


ADAPTER = InlineSix
