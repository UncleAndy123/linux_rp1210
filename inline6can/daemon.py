"""inline6d: owns the INLINE 6 and shares it between RP1210 clients and a SocketCAN interface.

    adapter  <->  hub  <->  RP1210 clients (inline6.so, over a Unix socket)
                       <->  SocketCAN interface (vcan "inline6")

Every frame on the bus, or sent by any user of the hub, reaches every other user on the same CAN channel
(RP1210 clients through their own filters), like a shared bus.
"""
import argparse
import os
import queue
import socket
import struct
import sys
import threading
import time

from . import __version__, ipc
from . import rp1210 as R
from .device import Inline6, NotFound

BRIDGE = object()            # transmit source: the SocketCAN interface


def log(msg):
    print(msg, file=sys.stderr, flush=True)


class Connection:
    """One process using inline6.so. Outgoing frames go through a queue so a slow client never stalls the hub."""

    def __init__(self, sock, hub):
        self.sock, self.hub, self.alive = sock, hub, True
        self.out = queue.Queue(maxsize=50000)
        self.dropped = 0
        self.pid = None
        threading.Thread(target=self._writer, daemon=True).start()

    def send(self, frame):
        try:
            self.out.put_nowait(frame)
        except queue.Full:
            self.dropped += 1                     # the library sees a gap; its own queue rules apply

    def _writer(self):
        while self.alive:
            try:
                f = self.out.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self.sock.sendall(f)
            except OSError:
                self.alive = False

    def close(self):
        self.alive = False
        try:
            self.sock.close()
        except OSError:
            pass


class Hub:
    def __init__(self, autobaud_timeout_ms=3000, dev_factory=None, backend="auto", bridge_baud=None):
        self.lock = threading.RLock()
        self.dev, self.ready = None, False
        self.clients = {}                         # cid -> rp1210.Client
        self.bridges = []                         # (channel, send_fn)
        self.speed = {1: 0, 2: 0}
        self.last_rx = {1: 0.0, 2: 0.0}
        self.min_lag = None                       # host ms - adapter ms (smallest seen): timestamp mapping
        self.autobaud_timeout = autobaud_timeout_ms / 1000.0
        self.dev_factory = dev_factory or (lambda: Inline6(log=log, on_rx=self.on_adapter_rx, backend=backend))
        self.bridge_baud = bridge_baud            # experimental: force a rate on the bridged channel
        self.wanted_channels = {1}
        self.bridge_channel = 1
        self.firmware = ""

    # ---------------------------------------------------------------- adapter
    def attach(self, dev):
        with self.lock:
            dev.on_rx = self.on_adapter_rx
            dev.init()
            for ch in sorted(self.wanted_channels):
                dev.enable(ch, self.bridge_baud if ch == self.bridge_channel else None)
            self.dev, self.ready, self.min_lag = dev, True, None
            self.firmware = dev.info.get("firmware", "")
            log(f"INLINE 6 ready (firmware {self.firmware or '?'}, {getattr(dev, 'backend', '?')}), "
                f"CAN{'+'.join(map(str, sorted(self.wanted_channels)))}")
            conns = {c.conn for c in self.clients.values()}
        for conn in conns:                        # adapter back: clients keep their state
            for c in list(self.clients.values()):
                if c.conn is conn:
                    conn.send(ipc.pack(ipc.E_LOST, 0, c.cid, struct.pack("<i", 0)))

    def detach(self):
        with self.lock:
            if not self.ready:
                return
            self.ready, self.speed = False, {1: 0, 2: 0}
            dev, self.dev = self.dev, None
            clients = list(self.clients.values())
        log("INLINE 6 gone")
        for c in clients:
            c.conn.send(ipc.pack(ipc.E_LOST, 0, c.cid, struct.pack("<i", R.ERR_HARDWARE_NOT_RESPONDING)))
        try:
            dev.close()
        except Exception:
            pass

    def device_loop(self, stop):
        last_poll = 0.0
        while not stop():
            if not self.ready:
                try:
                    dev = self.dev_factory()
                except NotFound:
                    time.sleep(1.0)
                    continue
                except Exception as e:
                    log(f"INLINE 6: {e}")
                    time.sleep(3.0)
                    continue
                try:
                    self.attach(dev)
                except Exception as e:
                    log(f"INLINE 6 start-up failed: {e}")
                    try:
                        dev.close()
                    except Exception:
                        pass
                    time.sleep(3.0)
                    continue
            dev = self.dev
            if dev is None or dev.gone:
                self.detach()
                continue
            if time.monotonic() - last_poll > 1.0:
                last_poll = time.monotonic()
                try:
                    self.speed[1] = dev.speed(1)
                except Exception:
                    if dev.gone:
                        self.detach()
            time.sleep(0.1)

    def ensure_channel(self, ch):
        with self.lock:
            self.wanted_channels.add(ch)
            if self.ready and ch not in getattr(self.dev, "enabled", {ch}):
                self.dev.enable(ch)

    def now_ts(self):
        host = int(time.monotonic() * 1000)
        return (host - self.min_lag) & 0xFFFFFFFF if self.min_lag is not None else host & 0xFFFFFFFF

    # ---------------------------------------------------------------- frames
    def on_adapter_rx(self, chidx, ext, cid, data, ts):
        ch = chidx + 1
        host = int(time.monotonic() * 1000)
        lag = host - ts
        if self.min_lag is None or lag < self.min_lag:
            self.min_lag = lag
        self.last_rx[ch] = time.monotonic()
        self._deliver(ch, ext, cid, data, ts, source=None)

    def _deliver(self, ch, ext, cid, data, ts, source):
        with self.lock:
            clients = [c for c in self.clients.values() if c.channel == ch and c.protocol == "CAN"]
            bridges = [b for b in self.bridges if b[0] == ch]
        for c in clients:
            if c is source and not c.echo:
                continue
            m = c.rx_message(ts, ext, cid, data, own=c is source)
            if m is not None:
                c.conn.send(ipc.pack(ipc.E_RX, 0, c.cid, m))
        if source is not BRIDGE:
            for _, send in bridges:
                send(ext, cid, data)

    def transmit(self, ch, ext, cid, data, source):
        dev = self.dev
        if not self.ready or dev is None:
            return R.ERR_HARDWARE_NOT_RESPONDING
        try:
            dev.send(cid, data, ext, timeout=0, channel=ch)
        except TimeoutError:
            return R.ERR_TX_QUEUE_FULL
        except OSError:
            return R.ERR_HARDWARE_NOT_RESPONDING
        self._deliver(ch, ext, cid, data, self.now_ts(), source)
        return 0

    # ---------------------------------------------------------------- RP1210 requests
    def handle(self, conn, typ, seq, cid, p):
        try:
            if typ == ipc.T_CONNECT:
                rc = self.connect(conn, p)
                return ipc.reply(typ, seq, rc if rc < 128 else -1, rc)
            if typ == ipc.T_VERSION:
                c = self.clients.get(cid)
                if c is None or c.conn is not conn:
                    return ipc.reply(typ, seq, cid, R.ERR_INVALID_CLIENT_ID)
                return ipc.reply(typ, seq, cid, 0, self.firmware.encode()[:16])
            if typ == ipc.T_HWSTATUS:
                return self.hwstatus(conn, seq, cid, p)
            c = self.clients.get(cid)
            if c is None or c.conn is not conn:
                return ipc.reply(typ, seq, cid, R.ERR_INVALID_CLIENT_ID)
            if typ == ipc.T_DISCONNECT:
                self.remove(cid)
                return ipc.reply(typ, seq, cid, 0)
            if c.protocol == "NULL":
                return ipc.reply(typ, seq, cid, R.ERR_INVALID_CLIENT_ID)
            if typ == ipc.T_SEND:
                try:
                    ext, can_id, data = R.parse_can_send(p)
                except OverflowError:
                    return ipc.reply(typ, seq, cid, R.ERR_MESSAGE_TOO_LONG)
                except ValueError:
                    return ipc.reply(typ, seq, cid, R.ERR_INVALID_COMMAND)
                return ipc.reply(typ, seq, cid, self.transmit(c.channel, ext, can_id, data, c))
            if typ == ipc.T_COMMAND:
                cmd = struct.unpack("<H", p[:2])[0]
                rc, out = self.command(c, cmd, p[2:])
                return ipc.reply(typ, seq, cid, rc, out)
            return ipc.reply(typ, seq, cid, R.ERR_COMMAND_NOT_SUPPORTED)
        except Exception as e:                       # never take the daemon down for one bad request
            log(f"request {typ} from client {cid}: {e!r}")
            return ipc.reply(typ, seq, cid, R.ERR_INVALID_COMMAND)

    def connect(self, conn, p):
        dev_id, tx, rx, pkt = struct.unpack("<HIIH", p[:12])
        proto = p[12:].split(b"\0")[0].decode("ascii", "replace")
        if dev_id != R.DEVICE_ID:
            return R.ERR_INVALID_DEVICE
        try:
            name, opts = R.parse_protocol(proto)
        except R.ConnectError as e:
            return e.code
        if name not in ("CAN", "NULL"):
            return R.ERR_INVALID_PROTOCOL             # J1939 / ISO15765 / J1708: later phases
        ch = opts["channel"]
        if ch not in (1, 2):
            return R.ERR_INVALID_PROTOCOL
        baud = opts["baud"]
        if baud not in (None, "auto") and baud not in R.SUPPORTED_BAUDS:
            return R.ERR_INVALID_PROTOCOL
        with self.lock:
            if any(c.disallow for c in self.clients.values()):
                return R.ERR_MULTIPLE_CONNECTIONS_NOT_ALLOWED_NOW
            if len(self.clients) >= R.MAX_CLIENTS or \
                    sum(1 for c in self.clients.values() if c.conn is conn) >= R.MAX_CLIENTS_PER_APP:
                return R.ERR_CLIENT_AREA_FULL
        if not self.ready:
            return R.ERR_HARDWARE_NOT_RESPONDING
        if name == "CAN":
            try:
                self.ensure_channel(ch)
            except Exception as e:
                log(f"enable CAN{ch}: {e}")
                return R.ERR_HARDWARE_NOT_RESPONDING
            if baud == "auto":
                end = time.monotonic() + self.autobaud_timeout
                while not self.speed.get(ch) and time.monotonic() < end:
                    try:
                        self.speed[ch] = self.dev.speed(ch) if self.dev else 0
                    except Exception:
                        pass
                    if not self.speed.get(ch):
                        time.sleep(0.1)
                if not self.speed.get(ch):
                    return R.ERR_CANNOT_DETERMINE_BAUD_RATE
        with self.lock:
            free = next(i for i in range(R.MAX_CLIENTS) if i not in self.clients)
            self.clients[free] = R.Client(free, conn, name, ch, pkt)
        log(f"RP1210 client {free} connected: {proto or name}")
        return free

    def remove(self, cid):
        with self.lock:
            c = self.clients.pop(cid, None)
        if c:
            log(f"RP1210 client {cid} disconnected")

    def drop_connection(self, conn):
        with self.lock:
            gone = [k for k, c in self.clients.items() if c.conn is conn]
            for k in gone:
                del self.clients[k]
        if gone:
            log(f"RP1210 clients {gone} closed (application exited)")

    def command(self, c, cmd, buf):
        if cmd == R.CMD_RESET_DEVICE:
            with self.lock:
                if len(self.clients) > 1:
                    return R.ERR_MULTIPLE_CLIENTS_CONNECTED, b""
            self.remove(c.cid)
            return 0, b""
        if cmd == R.CMD_ALL_PASS:
            c.state, c.filters = R.PASS, []
            return 0, b""
        if cmd == R.CMD_ALL_DISCARD:
            c.state, c.filters = R.DISCARD, []
            return 0, b""
        if cmd == R.CMD_FILTER_CAN:
            try:
                c.add_can_filters(buf)
            except OverflowError:
                return R.ERR_MAX_FILTERS_EXCEEDED, b""
            except ValueError:
                return R.ERR_INVALID_COMMAND, b""
            return 0, b""
        if cmd == R.CMD_CAN_FILTER_TYPE:
            if len(buf) < 1 or buf[0] not in (R.FILTER_INCLUSIVE, R.FILTER_EXCLUSIVE):
                return R.ERR_INVALID_COMMAND, b""
            c.filter_type, c.state, c.filters = buf[0], R.LIST, []      # changing the type clears the filters
            return 0, b""
        if cmd in (R.CMD_ECHO, R.CMD_MESSAGE_RECEIVE):
            if len(buf) < 1 or buf[0] not in (0, 1):
                return R.ERR_INVALID_COMMAND, b""
            if cmd == R.CMD_ECHO:
                c.echo = bool(buf[0])
            else:
                c.receive = bool(buf[0])
            return 0, b""
        if cmd == R.CMD_BROADCAST_CAN:
            return c.broadcast_command(buf)
        if cmd == R.CMD_DISALLOW_FURTHER:
            with self.lock:
                if any(k != c.cid for k in self.clients):
                    return R.ERR_MULTIPLE_CLIENTS_CONNECTED, b""
                c.disallow = True
            return 0, b""
        if cmd == R.CMD_GET_SPEED:
            s = str(self.speed.get(c.channel, 0) if self.ready else 0).encode()
            return 0, s.ljust(17, b"\0")[:17]
        if cmd == R.CMD_SET_CAN_BAUD:
            if len(buf) < 2 or buf[1] not in R.RP1210_BAUD_SPEEDS:
                return R.ERR_INVALID_COMMAND, b""
            want, have = R.RP1210_BAUD_SPEEDS[buf[1]], self.speed.get(c.channel, 0)
            if want in R.SUPPORTED_BAUDS and have in (0, want):
                return 0, b""                         # the adapter follows the bus rate by itself
            return R.ERR_CANNOT_SET_CAN_BAUDRATE, b""
        if cmd == R.CMD_GET_WIRELESS:
            return 0, bytes([R.CONNECTED_WIRED])
        if cmd in (R.CMD_FLUSH, R.CMD_BLOCK_TIMEOUT, R.CMD_SET_MAX_ERROR_MSG_SIZE):
            return 0, b""                             # done in the library
        return R.ERR_COMMAND_NOT_SUPPORTED, b""

    def hwstatus(self, conn, seq, cid, p):
        ex, size = struct.unpack("<BH", p[:3])
        c = self.clients.get(cid)
        if c is None or c.conn is not conn:
            return ipc.reply(ipc.T_HWSTATUS, seq, cid, R.ERR_INVALID_CLIENT_ID)
        with self.lock:
            clients = list(self.clients.values())
        now = time.monotonic()
        on = {ch: [k for k in clients if k.protocol == "CAN" and k.channel == ch] for ch in (1, 2)}
        traffic = {ch: now - self.last_rx[ch] < 1.0 for ch in (1, 2)}
        if ex:
            b = bytearray(256)
            b[0] = (0x01 if self.ready else 0) | 0x04 | 0x20      # ready, external wired, CAN auto-baud capable
            b[1] = min(len(clients), 255)
            b[2] = 2                                               # CAN channels
            for ch in (1, 2):
                o = 64 + 8 * (ch - 1)
                b[o] = (0x01 if on[ch] else 0) | (0x02 if traffic[ch] else 0) | (0x80 if on[ch] else 0)
                struct.pack_into("<I", b, o + 1, self.speed.get(ch, 0) if on[ch] and self.ready else 0)
                b[o + 5] = min(len(on[ch]), 255)
            return ipc.reply(ipc.T_HWSTATUS, seq, cid, 0, bytes(b))
        b = bytearray(max(0, min(size, 64)))
        if len(b) >= 2:
            b[0] = (0x01 if self.ready else 0) | 0x04
            b[1] = min(len(clients), 255)
        if len(b) >= 8:
            can = on[1] + on[2]
            b[6] = (0x01 if can else 0) | (0x02 if traffic[1] or traffic[2] else 0)
            b[7] = min(len(can), 255)
        return ipc.reply(ipc.T_HWSTATUS, seq, cid, 0, bytes(b))

    # ---------------------------------------------------------------- broadcast lists
    def broadcast_loop(self, stop):
        while not stop():
            now = time.monotonic()
            with self.lock:
                due = [(c, e) for c in self.clients.values() for e in c.broadcast if e[2] <= now]
            for c, e in due:
                interval, msg = e[0], e[1]
                e[2] = max(e[2] + interval / 1000.0, now)
                try:
                    ext, can_id, data = R.parse_can_send(msg)
                    self.transmit(c.channel, ext, can_id, data, c)
                except Exception:
                    pass
            time.sleep(0.002)


# -------------------------------------------------------------------- servers
def serve_ipc(hub, path, mode, stop):
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(path)
    os.chmod(path, mode)
    srv.listen(16)
    srv.settimeout(0.5)
    log(f"RP1210 server on {path}")
    while not stop():
        try:
            s, _ = srv.accept()
        except socket.timeout:
            continue
        threading.Thread(target=_serve_conn, args=(hub, s), daemon=True).start()
    srv.close()


def _serve_conn(hub, s):
    conn, rd = Connection(s, hub), ipc.Reader()
    try:
        while conn.alive:
            data = s.recv(65536)
            if not data:
                break
            for typ, seq, cid, p in rd.feed(data):
                conn.send(hub.handle(conn, typ, seq, cid, p))
    except (OSError, ValueError):
        pass
    finally:
        hub.drop_connection(conn)
        conn.close()


def serve_socketcan(hub, iface, channel, stop):
    from . import socketcan as S
    warned = False
    while not stop():
        try:
            s = S.open_socket(iface)
        except OSError as e:
            if not warned:
                log(f"SocketCAN {iface}: {e}; RP1210 works without it, retrying in the background")
                warned = True
            time.sleep(5)
            continue
        warned = False
        lock = threading.Lock()

        def to_iface(ext, cid, data):
            with lock:
                try:
                    s.send(S.to_socketcan(ext, cid, data))
                except OSError:
                    pass
        entry = (channel, to_iface)
        with hub.lock:
            hub.bridges.append(entry)
        hub.ensure_channel(channel)
        log(f"SocketCAN {iface} <-> CAN{channel}")
        s.settimeout(0.5)
        last_warn = 0.0
        try:
            while not stop():
                try:
                    raw = s.recv(S.FRAME.size)
                except socket.timeout:
                    continue
                f = S.from_socketcan(raw)
                if f:
                    rc = hub.transmit(channel, f[0], f[1], f[2], BRIDGE)
                    if rc and time.monotonic() - last_warn > 10:
                        last_warn = time.monotonic()
                        log(f"{iface}: frame not sent ({'adapter not connected' if rc == 142 else 'not acknowledged on the bus'})")
        except OSError as e:
            log(f"SocketCAN {iface}: {e}")
        finally:
            with hub.lock:
                hub.bridges.remove(entry)
            s.close()
        time.sleep(1)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="inline6d", description="Cummins INLINE 6 daemon: RP1210 API and SocketCAN.")
    ap.add_argument("--iface", default="inline6", help="SocketCAN interface to bridge ('' = none)")
    ap.add_argument("--channel", type=int, choices=(1, 2), default=1, help="CAN channel for the SocketCAN bridge")
    ap.add_argument("--socket", default=ipc.socket_path(), help="RP1210 Unix socket")
    ap.add_argument("--socket-mode", default="0666", help="permissions of the RP1210 socket (octal)")
    ap.add_argument("--autobaud-timeout", type=int, default=3000, help="ms to wait for Baud=Auto connects")
    ap.add_argument("--baud", type=int, choices=(250, 500), help="force a bit rate on the bridged channel "
                                                                 "(experimental; default: auto-detect)")
    ap.add_argument("--backend", choices=("auto", "pyusb", "libusb"), default="auto", help="USB access")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    a = ap.parse_args(argv)
    hub = Hub(a.autobaud_timeout, backend=a.backend, bridge_baud=a.baud)
    hub.bridge_channel = a.channel
    hub.wanted_channels = {a.channel}
    stopped = threading.Event()
    stop = stopped.is_set
    threading.Thread(target=hub.device_loop, args=(stop,), daemon=True, name="device").start()
    threading.Thread(target=hub.broadcast_loop, args=(stop,), daemon=True, name="broadcast").start()
    if a.iface:
        threading.Thread(target=serve_socketcan, args=(hub, a.iface, a.channel, stop), daemon=True,
                         name="socketcan").start()
    log(f"inline6d {__version__}")
    try:
        serve_ipc(hub, a.socket, int(a.socket_mode, 8), stop)
    except KeyboardInterrupt:
        pass
    finally:
        stopped.set()
        if hub.dev:
            try:
                hub.dev.close()
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
