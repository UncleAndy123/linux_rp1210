"""Wire protocol between the RP1210 shared library (lrp1210.so) and rp1210d, over a Unix stream socket.

Every frame: u32 length (of what follows, little endian), u8 type, u32 seq, i16 client id, payload.
Requests carry a seq the reply echoes; events use seq 0. Keep in sync with rp1210/lrp1210.c.
"""
import os
import struct

DEFAULT_SOCKET = "/run/rp1210d/api.sock"


def socket_path():
    return os.environ.get("LRP1210_SOCKET", DEFAULT_SOCKET)


# requests (library -> daemon); the reply has type | 0x80 and payload: i32 rc, then data
T_CONNECT = 1          # u16 device, u32 tx size, u32 rx size, u16 packetize, protocol string -> rc = client id
T_DISCONNECT = 2       # -
T_SEND = 3             # u8 flags (SEND_BLOCK), message bytes (RP1210 SendMessage format)
T_COMMAND = 4          # u16 command, command buffer -> rc, buffer written back (same or longer)
T_HWSTATUS = 5         # u8 ex (0/1), u16 size -> rc, status bytes
T_VERSION = 6          # - -> rc, firmware version string
REPLY = 0x80
SEND_BLOCK = 0x01      # T_SEND flag: wait until the adapter has sent it (J1939 multi-packet: transport done)
# events (daemon -> library)
E_RX = 0x40            # RP1210 ReadMessage buffer for client
E_LOST = 0x41          # i32 rc: client lost (adapter unplugged = 142)

HDR = struct.Struct("<IBIh")          # length, type, seq, client


def pack(typ, seq, cid, payload=b""):
    body = struct.pack("<BIh", typ, seq, cid) + payload
    return struct.pack("<I", len(body)) + body


def reply(typ, seq, cid, rc, data=b""):
    return pack(typ | REPLY, seq, cid, struct.pack("<i", rc) + data)


class Reader:
    """Incremental frame reader for a stream socket."""

    def __init__(self):
        self.buf = bytearray()

    def feed(self, data):
        self.buf += data
        out = []
        while len(self.buf) >= 4:
            n = struct.unpack_from("<I", self.buf, 0)[0]
            if n < 7 or n > 1 << 20:
                raise ValueError("bad IPC frame")
            if len(self.buf) < 4 + n:
                break
            typ, seq, cid = struct.unpack_from("<BIh", self.buf, 4)
            out.append((typ, seq, cid, bytes(self.buf[11:4 + n])))
            del self.buf[:4 + n]
        return out
