"""Built-in adapter layer: any Linux SocketCAN interface (PEAK, Kvaser, CANable, MCP2515 HATs ...), CAN only.

Not used unless enabled in /etc/rp1210d/adapters.conf:

    [socketcan]
    interface = can0          # bring it up first: sudo ip link set can0 up type can bitrate 250000
"""
import errno
import json
import os
import socket
import subprocess
import threading
import time

from lrp1210 import socketcan as S
from lrp1210.adapter_api import AdapterBase, NotFound, TxQueueFull

API_VERSION = 1


class SocketCanAdapter(AdapterBase):
    NAME = "socketcan"
    DESCRIPTION = "SocketCAN interface"
    CHANNELS = 1
    PROTOCOLS = ("CAN",)
    SPEEDS = (125000, 250000, 500000, 1000000)
    AUTOBAUD = False
    AUTO_ENABLE = False             # needs an interface name: only used when adapters.conf has [socketcan]
    OPTIONS = {
        "interface": "SocketCAN interface (default can0); set its bit rate with ip link",
        "bitrate": "bit rate to report if `ip` can't tell (virtual interfaces), bit/s",
    }

    def __init__(self, options, events):
        super().__init__(options, events)
        self.iface = self.options.get("interface", "can0")
        self.sock, self.running, self._rate = None, False, (0, 0.0)

    def open(self):
        sysfs = f"/sys/class/net/{self.iface}"
        if not os.path.exists(sysfs):
            raise NotFound(f"no interface {self.iface}")
        try:
            with open(f"{sysfs}/operstate") as f:
                if f.read().strip() == "down":
                    raise NotFound(f"{self.iface} is down (sudo ip link set {self.iface} up type can bitrate ...)")
        except OSError:
            pass
        self.sock = S.open_socket(self.iface)
        self.sock.settimeout(0.5)
        self.running = True
        self.info = {"interface": self.iface}
        threading.Thread(target=self._reader, name=f"socketcan-{self.iface}", daemon=True).start()

    def close(self):
        self.running = False
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass

    def enable_can(self, channel, bitrate):
        pass                                             # the interface already receives; its rate is set by ip

    def send_can(self, channel, extended, can_id, data):
        try:
            self.sock.send(S.to_socketcan(extended, can_id, data))
        except OSError as e:
            if e.errno == errno.ENOBUFS:
                raise TxQueueFull(f"{self.iface}: transmit queue full") from e
            self.events.lost(f"{self.iface}: {e}")
            raise

    def bitrate(self, channel):
        rate, when = self._rate
        if time.monotonic() - when > 5:
            rate = 0
            try:
                out = subprocess.run(["ip", "-details", "-json", "link", "show", self.iface],
                                     capture_output=True, text=True, timeout=2).stdout
                rate = json.loads(out)[0]["linkinfo"]["info_data"]["bittiming"]["bitrate"]
            except (OSError, ValueError, KeyError, IndexError, TypeError, subprocess.SubprocessError):
                pass
            rate = int(rate or self.options.get("bitrate") or 0)
            self._rate = (rate, time.monotonic())
        return rate

    def _reader(self):
        while self.running:
            try:
                raw = self.sock.recv(S.FRAME.size)
            except socket.timeout:
                continue
            except OSError as e:
                if self.running:
                    self.events.lost(f"{self.iface}: {e}")
                return
            f = S.from_socketcan(raw)
            if f:
                self.events.can(1, f[0], f[1], f[2])


ADAPTER = SocketCanAdapter
