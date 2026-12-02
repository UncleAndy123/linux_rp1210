"""A simulated INLINE 6 that answers like the real one did in a USB capture (tests/capture_fixture.json).

Stands in for the pyusb device: write() takes host frames, read() returns adapter bytes split into random
packet sizes (frames can span packets, as on the real adapter).
"""
import json
import os
import queue
import random

HERE = os.path.dirname(os.path.abspath(__file__))
FIXTURE = json.load(open(os.path.join(HERE, "capture_fixture.json")))


class FakeAdapter:
    def __init__(self, rx_every=3, nak=False):
        self.out, self.pend = queue.Queue(), bytearray()
        self.amid, self.sent, self.rx_every, self.nak = 0, [], rx_every, nak
        self.rx = [bytes.fromhex(h) for h in FIXTURE["rx_payloads"]]
        self.replies = {int(k, 16): bytes.fromhex(v) for k, v in FIXTURE["replies"].items()}
        self.unplugged = False
        self.tx_frames = 0

    def _emit(self, typ, body, channel=0):
        hdr = (channel << 7) | typ
        f = bytes([0xDC, hdr, len(body)]) if typ == 0 else bytes([0xDC, hdr, len(body) >> 8, len(body) & 0xFF])
        self.pend += f + body + bytes([(-sum(body)) & 0xFF])
        while self.pend:
            n = random.randint(1, 64)
            self.out.put(bytes(self.pend[:n]))
            del self.pend[:n]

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
            self._emit(0, bytes([code, self._amid(), mid]) + self.replies.get(code, b"\x00"))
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
