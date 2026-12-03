"""RP1210 client logic for rp1210d: message formats, filters, commands (CAN and J1939).

Behaviour follows TMC RP1210E (RP1210E's non-Windows addendum for the file layout). TMC does not consider any
non-Windows implementation RP1210-compliant, so this is "RP1210 API on Linux", not a compliance claim.
Only the numbers and identifiers needed for interoperability are used here.
"""
import struct
import time

# --- error codes ----------------------------------------------------------------------------------------------
ERR_DLL_NOT_INITIALIZED = 128
ERR_INVALID_CLIENT_ID = 129
ERR_CLIENT_ALREADY_CONNECTED = 130
ERR_CLIENT_AREA_FULL = 131
ERR_NOT_ENOUGH_MEMORY = 133
ERR_INVALID_DEVICE = 134
ERR_DEVICE_IN_USE = 135
ERR_INVALID_PROTOCOL = 136
ERR_TX_QUEUE_FULL = 137
ERR_RX_QUEUE_FULL = 139
ERR_MESSAGE_TOO_LONG = 141
ERR_HARDWARE_NOT_RESPONDING = 142
ERR_COMMAND_NOT_SUPPORTED = 143
ERR_INVALID_COMMAND = 144
ERR_TX_MESSAGE_STATUS = 145
ERR_ADDRESS_CLAIM_FAILED = 146
ERR_CLIENT_DISCONNECTED = 148
ERR_BUS_OFF = 151
ERR_CODE_NOT_FOUND = 154
ERR_MULTIPLE_CLIENTS_CONNECTED = 156
ERR_ADDRESS_NEVER_CLAIMED = 157
ERR_MESSAGE_NOT_SENT = 159
ERR_MAX_FILTERS_EXCEEDED = 161
ERR_CANNOT_SET_CAN_BAUDRATE = 224
ERR_CANNOT_CLAIM_BROADCAST_ADDRESS = 225
ERR_OUT_OF_ADDRESS_RESOURCES = 226
ERR_ADDRESS_RELEASE_FAILED = 227
ERR_CAN_BAUD_SET_NONSTANDARD = 454
ERR_MULTIPLE_CONNECTIONS_NOT_ALLOWED_NOW = 455
ERR_J1939_BAUD_SET_NONSTANDARD = 457
ERR_CANNOT_DETERMINE_BAUD_RATE = 603

# --- SendCommand numbers ----------------------------------------------------------------------------------------
CMD_RESET_DEVICE = 0
CMD_ALL_PASS = 3
CMD_FILTER_J1939 = 4
CMD_FILTER_CAN = 5
CMD_GENERIC = 14
CMD_ECHO = 16
CMD_ALL_DISCARD = 17
CMD_MESSAGE_RECEIVE = 18
CMD_PROTECT_J1939 = 19
CMD_BROADCAST_CAN = 21
CMD_BROADCAST_J1939 = 22
CMD_J1939_FILTER_TYPE = 25
CMD_CAN_FILTER_TYPE = 26
CMD_J1939_INTERPACKET = 27
CMD_SET_MAX_ERROR_MSG_SIZE = 28
CMD_DISALLOW_FURTHER = 29
CMD_RELEASE_J1939 = 31
CMD_SET_J1939_BAUD = 37
CMD_FLUSH = 39
CMD_GET_SPEED = 45
CMD_SET_CAN_BAUD = 47
CMD_GET_WIRELESS = 48
CMD_GET_VEHICLE_POWER = 52
CMD_BLOCK_TIMEOUT = 215

STANDARD_CAN, EXTENDED_CAN = 0, 1
FILTER_INCLUSIVE, FILTER_EXCLUSIVE = 0, 1
ADD_LIST, VIEW_B_LIST, DESTROY_LIST, REMOVE_ENTRY, LIST_LENGTH = 1, 2, 3, 4, 5
RP1210_BAUD_SPEEDS = {4: 125000, 5: 250000, 6: 500000, 7: 1000000, 8: 666000}
CONNECTED_WIRED = 0

DEVICE_ID = 1
MAX_CLIENTS = 128
MAX_CLIENTS_PER_APP = 16
MAX_FILTERS = 64
MAX_BROADCAST = 16
MAX_J1939_DATA = 1785
MAX_J1939_ADDRESSES = 16
FILTER_PGN, FILTER_PRIORITY, FILTER_SOURCE, FILTER_DESTINATION = 0x01, 0x02, 0x04, 0x08
BAM_BIT = 0x80
SUPPORTED_BAUDS = (250000, 500000)          # what the INLINE 6 can run CAN at


class ConnectError(Exception):
    def __init__(self, code, why=""):
        super().__init__(why or str(code))
        self.code = code


def parse_protocol(s):
    """'CAN:Baud=500,Channel=2' -> ('CAN', {'baud': ..., 'channel': 2}). Raises ConnectError(INVALID_PROTOCOL)."""
    s = (s or "").strip()
    name, _, rest = s.partition(":")
    name = name.strip().upper()
    opts = {"baud": None, "channel": 1}
    for part in rest.replace(";", ",").split(","):
        if not part.strip():
            continue
        k, _, v = part.partition("=")
        k, v = k.strip().lower(), v.strip()
        if k == "baud":
            if v.lower() == "auto":
                opts["baud"] = "auto"
            else:
                try:
                    n = int(v)
                except ValueError:
                    raise ConnectError(ERR_INVALID_PROTOCOL, f"bad Baud={v}")
                opts["baud"] = n * 1000 if n <= 1000 else n            # kbit/s values, or bit/s above 1000
        elif k == "channel":
            try:
                opts["channel"] = int(v)
            except ValueError:
                raise ConnectError(ERR_INVALID_PROTOCOL, f"bad Channel={v}")
        else:
            # other CAN connect formats (sample point, segments, Transport=...) aren't supported
            raise ConnectError(ERR_INVALID_PROTOCOL, f"unsupported connect option {k}")
    return name, opts


# --- message formats -----------------------------------------------------------------------------------------
def parse_can_send(msg):
    """RP1210 CAN transmit buffer -> (extended, id, data). Raises ValueError for a malformed message."""
    if len(msg) < 3:
        raise ValueError("too short")
    typ = msg[0]
    if typ == STANDARD_CAN:
        cid, data = struct.unpack(">H", msg[1:3])[0], msg[3:]
        if cid > 0x7FF:
            raise ValueError("11-bit ID out of range")
    elif typ == EXTENDED_CAN:
        if len(msg) < 5:
            raise ValueError("too short")
        cid, data = struct.unpack(">I", msg[1:5])[0], msg[5:]
        if cid > 0x1FFFFFFF:
            raise ValueError("29-bit ID out of range")
    else:
        raise ValueError("message type must be 0 (11-bit) or 1 (29-bit)")
    if len(data) > 8:
        raise OverflowError("more than 8 data bytes")
    return typ == EXTENDED_CAN, cid, bytes(data)


def format_can_read(ts_ms, extended, cid, data, echo=None):
    """RP1210 CAN receive buffer: timestamp (4, big endian), [echo byte], type, ID (2 or 4, big endian), data."""
    out = struct.pack(">I", ts_ms & 0xFFFFFFFF)
    if echo is not None:
        out += bytes([1 if echo else 0])
    if extended:
        return out + bytes([EXTENDED_CAN]) + struct.pack(">I", cid & 0x1FFFFFFF) + bytes(data)
    return out + bytes([STANDARD_CAN]) + struct.pack(">H", cid & 0x7FF) + bytes(data)


def parse_j1939_send(msg):
    """RP1210 J1939 transmit buffer -> (pgn, how, sa, da, data). PGN 3 bytes little endian, How/Priority, SA, DA."""
    if len(msg) < 6:
        raise ValueError("too short")
    pgn = msg[0] | msg[1] << 8 | msg[2] << 16
    if pgn > 0x3FFFF:
        raise ValueError("PGN out of range")
    data = bytes(msg[6:])
    if len(data) > MAX_J1939_DATA:
        raise OverflowError("more than 1785 data bytes")
    return pgn, msg[3], msg[4], msg[5], data


def format_j1939_read(ts_ms, pgn, how, sa, da, data, echo=None):
    """RP1210 J1939 receive buffer: timestamp (4, big endian), [echo byte], PGN (3, little endian), How/Priority,
    SA, DA, data."""
    out = struct.pack(">I", ts_ms & 0xFFFFFFFF)
    if echo is not None:
        out += bytes([1 if echo else 0])
    return out + bytes([pgn & 0xFF, pgn >> 8 & 0xFF, pgn >> 16 & 0x03, how, sa, da]) + bytes(data)


def j1939_to_can(pgn, how, sa, da):
    """29-bit CAN ID of a single-frame J1939 message."""
    pf = pgn >> 8 & 0xFF
    ps = da if pf < 240 else pgn & 0xFF
    return (how & 7) << 26 | (pgn & 0x30000) << 8 | pf << 16 | ps << 8 | sa


def can_to_j1939(cid):
    """29-bit CAN ID -> (pgn, priority, sa, da); PDU1 PGNs have the destination byte cleared, as RP1210 does."""
    pf, ps = cid >> 16 & 0xFF, cid >> 8 & 0xFF
    pgn = cid >> 8 & 0x3FF00
    if pf >= 240:
        return pgn | ps, cid >> 26 & 7, cid & 0xFF, 0xFF
    return pgn, cid >> 26 & 7, cid & 0xFF, ps


class J1939Filter:
    __slots__ = ("flags", "pgn", "sa", "da")

    def __init__(self, flags, pgn, sa, da):
        self.flags, self.pgn, self.sa, self.da = flags, pgn, sa, da

    def match(self, pgn, sa, da):
        f = self.flags
        return (not f & FILTER_PGN or pgn == self.pgn) and (not f & FILTER_SOURCE or sa == self.sa) and \
            (not f & FILTER_DESTINATION or da == self.da)


class CanFilter:
    __slots__ = ("extended", "mask", "header")

    def __init__(self, extended, mask, header):
        self.extended, self.mask, self.header = extended, mask, header

    def match(self, extended, cid):
        return extended == self.extended and (cid & self.mask) == (self.header & self.mask)


DISCARD, PASS, LIST = "discard", "pass", "list"


class Client:
    """One RP1210 client connection (state the daemon keeps for it)."""

    def __init__(self, cid, conn, protocol, channel, packetize=0):
        self.cid, self.conn, self.protocol, self.channel = cid, conn, protocol, channel
        self.addresses = set()                                  # J1939 addresses this client protects
        self.echo, self.receive = False, True
        self.state, self.filters, self.filter_type = DISCARD, [], FILTER_INCLUSIVE   # spec: start discarding
        self.broadcast = []                                     # [interval_ms, message bytes, next due]
        self.disallow = False
        self.packetize = packetize

    # filters
    def wants(self, extended, cid):
        if not self.receive or self.state == DISCARD:
            return False
        if self.state == PASS:
            return True
        hit = any(f.match(extended, cid) for f in self.filters)
        return hit if self.filter_type == FILTER_INCLUSIVE else not hit

    def wants_j1939(self, pgn, sa, da):
        if not self.receive or self.state == DISCARD:
            return False
        if self.state == PASS:
            return True
        hit = any(f.match(pgn, sa, da) for f in self.filters)
        return hit if self.filter_type == FILTER_INCLUSIVE else not hit

    def add_j1939_filters(self, buf):
        if len(buf) == 0 or len(buf) % 7:
            raise ValueError("J1939 filter frames are 7 bytes each")
        new = []
        for k in range(0, len(buf), 7):
            flags = buf[k]
            pgn = buf[k + 1] | buf[k + 2] << 8 | buf[k + 3] << 16
            new.append(J1939Filter(flags, pgn & 0x3FFFF, buf[k + 5], buf[k + 6]))   # byte 5 (priority) is ignored
        self._add_filters(new)

    def _add_filters(self, new):
        if (len(self.filters) if self.state == LIST else 0) + len(new) > MAX_FILTERS:
            raise OverflowError("too many filters")
        if self.state != LIST:
            self.filters = []
        self.filters += new
        self.state = LIST

    def j1939_message(self, ts_ms, pgn, how, sa, da, data, own=False):
        if not self.wants_j1939(pgn, sa, da):
            return None
        return format_j1939_read(ts_ms, pgn, how, sa, da, data, echo=own if self.echo else None)

    def add_can_filters(self, buf):
        if len(buf) == 0 or len(buf) % 9:
            raise ValueError("CAN filter frames are 9 bytes each")
        new = []
        for k in range(0, len(buf), 9):
            typ = buf[k]
            if typ not in (STANDARD_CAN, EXTENDED_CAN):
                raise ValueError("filter CAN type")
            mask, header = struct.unpack(">II", buf[k + 1:k + 9])
            new.append(CanFilter(typ == EXTENDED_CAN, mask, header))
        self._add_filters(new)

    def rx_message(self, ts_ms, extended, cid, data, own=False):
        """Buffer for this client, or None if its filters drop it."""
        if not self.wants(extended, cid):
            return None
        return format_can_read(ts_ms, extended, cid, data, echo=own if self.echo else None)

    def parse_send(self, msg):
        return parse_j1939_send(msg) if self.protocol == "J1939" else parse_can_send(msg)

    # broadcast list (Set_Broadcast_For_CAN / _J1939); returns (rc, reply buffer)
    def broadcast_command(self, buf):
        out = bytearray(buf)
        if len(buf) < 1:
            return ERR_INVALID_COMMAND, bytes(out)
        fn = buf[0]

        def ret(rc):
            return rc, bytes(out)
        if fn == ADD_LIST:
            if len(buf) < 6:
                return ret(ERR_INVALID_COMMAND)
            interval, n = struct.unpack("<HH", buf[2:6])
            msg = bytes(buf[6:6 + n])
            try:
                self.parse_send(msg)
            except (ValueError, OverflowError):
                if len(out) > 1:
                    out[1] = 0xFF
                return ret(ERR_INVALID_COMMAND)
            if len(self.broadcast) >= MAX_BROADCAST or n != len(msg):
                out[1] = 0xFF
                return ret(ERR_INVALID_COMMAND)
            self.broadcast.append([max(1, interval), msg, time.monotonic()])
            out[1] = len(self.broadcast) - 1
            return ret(0)
        if fn == VIEW_B_LIST:
            k = buf[2] if len(buf) > 2 else 255
            if k >= len(self.broadcast):
                if len(out) > 1:
                    out[1] = 1
                return ret(0)
            interval, msg, _ = self.broadcast[k]
            rec = struct.pack("<HH", interval, len(msg)) + msg
            out = bytearray(out[:2].ljust(2, b"\0")) + rec
            out[1] = 0
            return ret(0)
        if fn == DESTROY_LIST:
            n = len(self.broadcast)
            self.broadcast = []
            if len(out) > 1:
                out[1] = n
            return ret(0)
        if fn == REMOVE_ENTRY:
            k = buf[2] if len(buf) > 2 else 255
            ok = k < len(self.broadcast)
            if ok:
                del self.broadcast[k]
            if len(out) > 1:
                out[1] = 0 if ok else 1
            return ret(0)
        if fn == LIST_LENGTH:
            if len(out) > 1:
                out[1] = len(self.broadcast)
            return ret(0)
        return ret(ERR_INVALID_COMMAND)
