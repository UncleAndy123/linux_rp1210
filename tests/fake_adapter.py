"""A simulated INLINE 6 that answers like the real one did in a USB capture (tests/capture_fixture.json).

Stands in for the pyusb device: write() takes host frames, read() returns adapter bytes split into random
packet sizes (frames can span packets, as on the real adapter).
"""
import json
import os
import queue
import random
import struct
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = json.load(open(os.path.join(HERE, "capture_fixture.json")))

# J1939 mode, from the 2026-12-03 capture (648L TCU at address 03)
TCU = 0x03
TCU_NAME = bytes.fromhex("0000c01d00030210")
TCU_FEDA = bytes.fromhex("053630353720333132203034332a7230335f342e3120202020202a3436363420303232203030342a41543430"
                         "32373936202020202a4154343533323633202020202a")


class FakeAdapter:
    def __init__(self, rx_every=3, nak=False):
        self.out, self.pend = queue.Queue(), bytearray()
        self.amid, self.sent, self.rx_every, self.nak = 0, [], rx_every, nak
        self.rx = [bytes.fromhex(h) for h in FIXTURE["rx_payloads"]]
        self.replies = {int(k, 16): bytes.fromhex(v) for k, v in FIXTURE["replies"].items()}
        self.unplugged = False
        self.tx_frames = 0
        self.lock = threading.RLock()
        self.claimed = {}                  # address -> NAME (J1939 Protect)
        self.claim_result = 0
        self.j1939_sent = []               # (channel, pgn, how, sa, da, data) the host asked to send
        self.dead_addresses = {0x80}       # RTS/CTS to these fails (status 07), as in the capture
        self.rts_fail_delay = 0.3

    def _emit(self, typ, body, channel=0):
        hdr = (channel << 7) | typ
        f = bytes([0xDC, hdr, len(body)]) if typ == 0 else bytes([0xDC, hdr, len(body) >> 8, len(body) & 0xFF])
        with self.lock:
            self.pend += f + body + bytes([(-sum(body)) & 0xFF])
            while self.pend:
                n = random.randint(1, 64)
                self.out.put(bytes(self.pend[:n]))
                del self.pend[:n]

    def inject_j1939(self, pgn, how, sa, da, data, ts=None, channel=0):
        ts = int(time.monotonic() * 1000) & 0xFFFFFFFF if ts is None else ts
        self._emit(1, bytes([self._amid()]) + struct.pack(">I", ts) +
                   bytes([pgn & 0xFF, pgn >> 8 & 0xFF, pgn >> 16, how, sa, da]) + bytes(data), channel)

    def _j1939_bus(self, ch, pgn, how, sa, da, data):
        """What the bench bus answers: the TCU replies to requests; the adapter answers address-claim requests."""
        if pgn == 0xEA00 and len(data) >= 3:
            req = data[0] | data[1] << 8 | data[2] << 16
            if req == 0xEE00:
                for a, name in list(self.claimed.items()):
                    self.inject_j1939(0xEE00, 6, a, 0xFF, name, channel=ch)
                self.inject_j1939(0xEE00, 6, TCU, 0xFF, TCU_NAME, channel=ch)
            elif req == 0xFEDA and da in (TCU, 0xFF):
                self.inject_j1939(0xFEDA, 7, TCU, sa if da == TCU else 0xFF, TCU_FEDA, channel=ch)

    def _amid(self):
        a = self.amid
        self.amid = (a + 1) & 0xFF
        return a

    def inject_rx(self, payload, channel=0):
        self._emit(4, bytes([self._amid()]) + payload, channel)

    def write(self, ep, data, timeout):
        if self.unplugged:
            e = OSError(19, "No such device (it may have been disconnected)")
            raise e
        assert ep == 0x01 and data[0] == 0xCD, data.hex()
        typ = data[1] & 7
        body = data[3:-1] if typ == 0 else data[4:-1]
        n = data[2] if typ == 0 else (data[2] << 8) | data[3]
        assert len(body) == n, "length field"
        assert (sum(body) + data[-1]) & 0xFF == 0, "host checksum"
        self.sent.append(bytes(data))
        if typ == 0:
            code, mid = body[0], body[1]
            if code == 0x1F:                                   # Protect J1939 address
                addr, name = body[2], body[3:11]
                if self.claim_result == 0:
                    self.claimed[addr] = name
                self._emit(0, bytes([code, self._amid(), mid, addr]) + name + bytes([self.claim_result]))
            else:
                self._emit(0, bytes([code, self._amid(), mid]) + self.replies.get(code, b"\x00"))
        elif typ == 1:                                         # J1939: 00 PGN(3) HOW SA DA DATA
            mid, p, ch = body[0], body[1:], data[1] >> 7
            pgn, how, sa, da, payload = p[1] | p[2] << 8 | p[3] << 16, p[4], p[5], p[6], p[7:]
            self.j1939_sent.append((ch, pgn, how, sa, da, bytes(payload)))
            if len(payload) > 8 and da != 0xFF and not how & 0x80 and da in self.dead_addresses:
                threading.Timer(self.rts_fail_delay,
                                lambda: self._emit(0, bytes([0x2D, self._amid(), mid, 7]))).start()
            else:
                self._emit(0, bytes([0x2D, self._amid(), mid, 0]))
                self._j1939_bus(ch, pgn, how, sa, da, payload)
        else:
            self.tx_frames += 1
            if not self.nak:
                self._emit(0, bytes([0x2D, self._amid(), body[0], 0]))
                if self.rx_every and self.tx_frames % self.rx_every == 0 and self.rx:
                    self.inject_rx(self.rx.pop(0), data[1] >> 7)
        return len(data)

    def read(self, ep, n, timeout):
        assert ep == 0x82
        if self.unplugged:
            raise OSError(19, "No such device (it may have been disconnected)")
        try:
            return self.out.get(timeout=timeout / 1000)
        except queue.Empty:
            raise TimeoutError("timed out")

    def commands(self):
        """Host type-0 frames as CODE+DATA hex (MSGID removed), in order."""
        return [(f[3:4] + f[5:-1]).hex() for f in self.sent if f[1] & 7 == 0]
