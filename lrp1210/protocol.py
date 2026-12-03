"""INLINE 6 USB link protocol: framing, checksum and stream parsing.

Reverse engineered for interoperability; see docs/PROTOCOL.md.

    SYNC HDR LEN.. MSGID ... CK
    SYNC  0xCD host -> adapter, 0xDC adapter -> host
    HDR   (channel << 7) | type; type 0 = command, 4 = raw CAN (1 J1939, 2 J1708, 3 ISO15765, 5 J1850)
    type 0:   SYNC HDR LEN CODE MSGID DATA CK          LEN = 2 + len(DATA)
    type 1-7: SYNC HDR LENhi LENlo MSGID PAYLOAD CK    LEN = 1 + len(PAYLOAD)
    CK = -(sum of the bytes after LEN) & 0xFF
"""

VID, PID = 0x0AFE, 0x0004
EP_OUT, EP_IN = 0x01, 0x82
SYNC_HOST, SYNC_ADAPTER = 0xCD, 0xDC
MAX_LEN = 0x1400

TYPE_CMD, TYPE_J1939, TYPE_J1708, TYPE_ISO15765, TYPE_CAN, TYPE_J1850 = 0, 1, 2, 3, 4, 5

# type-0 command codes
C_INIT_DELAY = 0x04
C_CLIENT = 0x05             # client close: 0x40 raw CAN, 0x20 J1939
C_PASS_ALL = 0x0D           # pass all: 0x04 raw CAN, 0x02 J1939 (| 0x10 = discard)
C_J1939_FILTER = 0x0F       # 7 bytes, the RP1210 J1939 filter frame
C_PROTECT = 0x1F            # J1939 address claim: addr, NAME(8), 00 00 -> addr, NAME, result
C_BAUD = 0x22
C_STATUS = 0x2B
C_TX_DONE = 0x2D            # adapter -> host: transmit confirmation
C_OPEN = 0x3C
C_CLOSE = 0x3D
C_ID = 0x46
C_OPEN_DEV = 0x50
C_CAN_RETRY = 0x54
C_EVENT_48 = 0x48           # adapter -> host, unsolicited, data 01 seen once after start-up (meaning unknown)

PASS_CAN, PASS_J1939 = 0x04, 0x02
CLOSE_CAN, CLOSE_J1939 = 0x40, 0x20

BAUD_CODES = {250: 0, 500: 1}   # data byte 1 of C_BAUD


def checksum(body):
    return (-sum(body)) & 0xFF


def build(typ, msgid, payload=b"", channel=0, code=None, sync=SYNC_HOST):
    """One frame. For type 0 pass `code`; payload is the command data. Otherwise payload follows MSGID."""
    hdr = ((channel & 1) << 7) | (typ & 7)
    if typ == TYPE_CMD:
        body = bytes([code, msgid & 0xFF]) + bytes(payload)
        return bytes([sync, hdr, len(body)]) + body + bytes([checksum(body)])
    body = bytes([msgid & 0xFF]) + bytes(payload)
    return bytes([sync, hdr, len(body) >> 8, len(body) & 0xFF]) + body + bytes([checksum(body)])


class Parser:
    """Splits a byte stream into (hdr, body) frames. Frames may share or span USB packets.

    body is everything between the length and the checksum: for type 0 that is CODE MSGID DATA,
    otherwise MSGID PAYLOAD. Bytes that don't form a valid frame are skipped and counted in `bad`.
    """

    def __init__(self, sync=SYNC_ADAPTER):
        self.sync, self.buf, self.bad = sync, bytearray(), 0

    def feed(self, data):
        self.buf += data
        out, b = [], self.buf
        while b:
            if b[0] != self.sync:
                del b[0]
                self.bad += 1
                continue
            if len(b) < 3:
                break
            if b[1] & 7 == TYPE_CMD:
                n, start = b[2], 3
            else:
                if len(b) < 4:
                    break
                n, start = (b[2] << 8) | b[3], 4
                if n > MAX_LEN:
                    del b[0]
                    self.bad += 1
                    continue
            end = start + n
            if len(b) < end + 1:
                break
            body = bytes(b[start:end])
            if (sum(body) + b[end]) & 0xFF:
                del b[0]                                  # resync at the next sync byte
                self.bad += 1
                continue
            out.append((b[1], body))
            del b[:end + 1]
        return out
