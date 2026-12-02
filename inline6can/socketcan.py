"""Bridge an Inline6 to a SocketCAN interface (usually a vcan created for it)."""
import socket
import struct
import time

CAN_EFF_FLAG, CAN_RTR_FLAG, CAN_ERR_FLAG = 0x80000000, 0x40000000, 0x20000000
CAN_EFF_MASK, CAN_SFF_MASK = 0x1FFFFFFF, 0x7FF
FRAME = struct.Struct("=IB3x8s")                       # struct can_frame


def open_socket(iface):
    s = socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW)
    s.bind((iface,))
    return s


def to_socketcan(extended, can_id, data):
    cid = (can_id & CAN_EFF_MASK) | CAN_EFF_FLAG if extended else can_id & CAN_SFF_MASK
    return FRAME.pack(cid, len(data), bytes(data).ljust(8, b"\0"))


def from_socketcan(raw):
    """(extended, id, data) or None for RTR/error frames, which the adapter can't send."""
    cid, dlc, data = FRAME.unpack(raw[:FRAME.size])
    if cid & (CAN_RTR_FLAG | CAN_ERR_FLAG):
        return None
    ext = bool(cid & CAN_EFF_FLAG)
    return ext, cid & (CAN_EFF_MASK if ext else CAN_SFF_MASK), data[:min(dlc, 8)]


def bridge(i6, iface, log=print, stats_every=60.0, stop=None):
    """Forward frames both ways until the adapter goes away (returns) or stop() is true."""
    s = open_socket(iface)

    def bus_to_host(ch, ext, cid, data, ts):
        try:
            s.send(to_socketcan(ext, cid, data))
        except OSError:
            pass                                        # interface queue full or down: drop
    i6.on_rx = bus_to_host
    log(f"bridging INLINE 6 <-> {iface}")
    s.settimeout(0.5)
    last_stats, last_warn = time.time(), 0.0
    try:
        while i6.alive and not (stop and stop()):
            try:
                raw = s.recv(FRAME.size)
            except socket.timeout:
                raw = None
            if raw:
                f = from_socketcan(raw)
                if f:
                    try:
                        i6.send(f[1], f[2], f[0])
                    except TimeoutError as e:
                        if time.time() - last_warn > 10:
                            last_warn = time.time()
                            log(str(e))
                    except OSError:
                        break
            if stats_every and time.time() - last_stats > stats_every:
                last_stats = time.time()
                log(f"rx {i6.rx_n}  tx ok {i6.tx_ok}  tx err {i6.tx_err}  bad bytes {i6.parser.bad}")
    finally:
        s.close()
