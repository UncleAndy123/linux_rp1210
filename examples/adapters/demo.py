"""Example adapter layer for rp1210d: a simulated bus with one ECU, no hardware needed.

Use it as a template for your own adapter layer (docs/ADAPTER-SPEC.md), and to try RP1210 programs on a machine
without an adapter:

    sudo cp demo.py /usr/local/lib/rp1210d/adapters/       # becomes an RP1210 device within seconds
    rp1210-adapter list                                     # its device ID, e.g. 2
    rp1210-test -d 2 -p J1939 -a F9 -x 18EA00F9#DAFE00     # claim F9, request the software ID

The simulated ECU (J1939 address 00):
  - sends EEC1 (CAN ID 0CF00400) every `heartbeat_ms`,
  - answers a J1939 request for the software ID (PGN FEDA) with a 25-byte message (multi-packet),
  - answers raw CAN frames sent to ID 7DF on ID 7E8 with the same data.
"""
import threading
import time

from lrp1210.adapter_api import AdapterBase, NotFound, TxQueueFull  # noqa: F401  (NotFound: see open())

API_VERSION = 1

ECU = 0x00
SOFTWARE_ID = b"\x01DEMO*1.0*linux_rp1210*\x00"


class DemoAdapter(AdapterBase):
    NAME = "demo"
    DESCRIPTION = "Demo adapter (simulated bus)"
    CHANNELS = 1
    PROTOCOLS = ("CAN", "J1939")
    SPEEDS = (250000, 500000)
    AUTOBAUD = False
    OPTIONS = {
        "bitrate": "simulated bus rate in bit/s (default 250000)",
        "heartbeat_ms": "how often the simulated ECU sends EEC1, ms (default 100; 0 = never)",
    }

    def __init__(self, options, events):
        super().__init__(options, events)
        self.rate = int(self.options.get("bitrate", "250000"))
        self.period = int(self.options.get("heartbeat_ms", "100")) / 1000.0
        self.can_on, self.j1939_on = set(), set()
        self.claimed = {}
        self.running = False
        self.thread = None

    # -- required ------------------------------------------------------------------------------------------
    def open(self):
        # Real hardware: look for the device here; if it isn't plugged in: raise NotFound("...").
        self.running = True
        self.thread = threading.Thread(target=self._ecu, name="demo-ecu", daemon=True)
        self.thread.start()
        self.info = {"firmware": "1.0", "serial": "DEMO0001"}

    def close(self):
        self.running = False
        if self.thread:
            self.thread.join(1)

    def enable_can(self, channel, bitrate):
        if bitrate and bitrate != self.rate:
            raise ValueError(f"the demo bus runs at {self.rate} bit/s")
        self.can_on.add(channel)

    def send_can(self, channel, extended, can_id, data):
        if not self.running:
            raise OSError("demo adapter closed")
        if not extended and can_id == 0x7DF:                     # the simulated ECU answers
            self._bus_can(False, 0x7E8, bytes(data))

    # -- optional ------------------------------------------------------------------------------------------
    def bitrate(self, channel):
        return self.rate

    def enable_j1939(self, channel):
        self.j1939_on.add(channel)

    def claim_j1939(self, channel, address, name):
        if address == ECU:
            return False                                        # the simulated ECU has that address
        self.claimed[address] = bytes(name)
        return True

    def send_j1939(self, channel, pgn, how, sa, da, data, wait=None):
        if not self.running:
            raise OSError("demo adapter closed")
        rts = len(data) > 8 and da != 0xFF and not how & 0x80
        if rts and da != ECU:
            return 7 if wait is not None else None             # nobody answers the RTS: transport fails
        if pgn == 0xEA00 and da in (ECU, 0xFF) and bytes(data[:3]) == b"\xDA\xFE\x00":
            threading.Timer(0.05, self._bus_j1939, (0xFEDA, 6, ECU, sa if da == ECU else 0xFF, SOFTWARE_ID)).start()
        return 0 if wait is not None else None

    # -- the simulated bus ---------------------------------------------------------------------------------
    def _ecu(self):
        n = 0
        while self.running:
            if self.period:
                data = bytes([0xF1, 0x7D, 0x7D, n & 0xFF, n >> 8 & 0xFF, 0x00, 0xF0, 0x7D])
                self._bus_can(True, 0x0CF00400, data)
                self._bus_j1939(0xF004, 3, ECU, 0xFF, data)
                n += 1
            time.sleep(self.period or 0.2)

    def _now(self):
        return int(time.monotonic() * 1000) & 0xFFFFFFFF

    def _bus_can(self, extended, can_id, data):
        if 1 in self.can_on:
            self.events.can(1, extended, can_id, data, self._now())

    def _bus_j1939(self, pgn, how, sa, da, data):
        if 1 in self.j1939_on:
            self.events.j1939(1, pgn, how, sa, da, data, self._now())


ADAPTER = DemoAdapter
