"""rp1210d: serves RP1210 devices to programs on this machine.

    adapter layer (plugin)  <->  Hub  <->  RP1210 clients (lrp1210.so, over a Unix socket): CAN and J1939
                                      <->  SocketCAN interface (optional, e.g. vcan "rp1210can0")

Every adapter layer (plugin) found becomes an RP1210 device: one Hub each (docs/ADAPTER-SPEC.md, config.py).
Every frame on the bus, or sent by any user of a hub, reaches every other user on the same CAN channel (RP1210
clients through their own filters), like a shared bus. J1939 runs in the adapter: it claims addresses and does
transport protocol (BAM, RTS/CTS) and reassembly.
"""
import argparse
import os
import queue
import socket
import struct
import sys
import threading
import time

from . import __version__, adapter_api as A, config, ipc, plugins
from . import rp1210 as R

BRIDGE = object()            # transmit source: the SocketCAN interface
J1939_SOURCE = object()      # CAN copy of a J1939 message sent by a client (already delivered to J1939 clients)


def log(msg):
    sys.stderr.write(msg + "\n")             # one write: lines from several threads don't interleave
    sys.stderr.flush()


class Connection:
    """One process using lrp1210.so. Outgoing frames go through a queue so a slow client never stalls the hub."""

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


class _Events(A.Events):
    def __init__(self, hub):
        self.hub = hub

    def can(self, channel, extended, can_id, data, timestamp_ms=None):
        h = self.hub
        h._deliver(channel, bool(extended), can_id, bytes(data), h._rx_ts(channel, timestamp_ms), source=None)

    def j1939(self, channel, pgn, how, sa, da, data, timestamp_ms=None):
        h = self.hub
        h._deliver_j1939(channel, h._rx_ts(channel, timestamp_ms), pgn & 0x3FFFF, how, sa, da, bytes(data),
                         source=None)

    def lost(self, reason=""):
        self.hub.lost = reason or "lost"

    def log(self, message):
        log(f"[device {self.hub.dev_id}] {message}")


class Hub:
    """One RP1210 device: an adapter layer plus everything RP1210 on top of it."""

    def __init__(self, dev_id=1, factory=None, autobaud_timeout_ms=3000, description="", registry=None):
        self.dev_id, self.description = dev_id, description
        self.factory = factory                    # factory(events) -> adapter layer instance (AdapterBase)
        self.cls = None                           # its class, known after the first open
        self.registry = registry or Registry()
        self.lock = threading.RLock()
        self.dev, self.ready, self.lost = None, False, None
        self.clients = {}                         # cid -> rp1210.Client
        self.bridges = []                         # (channel, send_fn)
        self.speed, self.last_rx = {}, {}
        self.min_lag = {}                         # channel -> host ms - adapter ms (smallest seen)
        self.autobaud_timeout = autobaud_timeout_ms / 1000.0
        self.wanted_channels = set()
        self.j1939_channels = set()
        self.claimed = {}                         # (channel, address) -> {"name": NAME, "owners": {client ids}}
        self.firmware = ""
        self.events = _Events(self)
        self.stopped = threading.Event()
        self.plugin_class, self.bridge_iface = None, ""

    def shutdown(self):
        """Device removed: stop, close the adapter, and tell its clients (they get 142 from now on)."""
        self.stopped.set()
        with self.lock:
            clients = list(self.clients.values())
            self.clients = {}
            was_ready, self.ready = self.ready, False
            dev, self.dev = self.dev, None
        for c in clients:
            self.registry.release(c.cid)
            c.conn.send(ipc.pack(ipc.E_LOST, 0, c.cid, struct.pack("<i", R.ERR_HARDWARE_NOT_RESPONDING)))
        if dev is not None:
            _close(dev)

    def caps(self, name, default):
        return getattr(self.cls, name, default) if self.cls else default

    # ---------------------------------------------------------------- adapter
    def attach(self, dev):
        with self.lock:
            for ch in sorted(self.wanted_channels):
                dev.enable_can(ch, None)
            for ch in sorted(self.j1939_channels):
                dev.enable_j1939(ch)
            for (ch, addr), e in sorted(self.claimed.items()):      # adapter replugged: claim them again
                if not dev.claim_j1939(ch, addr, e["name"]):
                    self.events.log(f"J1939 address {addr:02X} on CAN{ch}: claim failed after reconnect")
            self.dev, self.ready, self.min_lag = dev, True, {}
            self.firmware = str(dev.info.get("firmware", ""))
            extra = ", ".join(f"{k} {v}" for k, v in dev.info.items())
            self.events.log(f"{type(dev).DESCRIPTION} ready{' (' + extra + ')' if extra else ''}")
            clients = list(self.clients.values())
        for c in clients:                         # adapter back: clients keep their state
            c.conn.send(ipc.pack(ipc.E_LOST, 0, c.cid, struct.pack("<i", 0)))

    def detach(self):
        with self.lock:
            if not self.ready:
                return
            self.ready, self.speed = False, {}
            dev, self.dev = self.dev, None
            clients = list(self.clients.values())
        self.events.log(f"adapter gone ({self.lost or 'closed'})")
        for c in clients:
            c.conn.send(ipc.pack(ipc.E_LOST, 0, c.cid, struct.pack("<i", R.ERR_HARDWARE_NOT_RESPONDING)))
        try:
            dev.close()
        except Exception:
            pass

    def device_loop(self, stop):
        last_poll, last_err = 0.0, ""
        while not stop():
            if not self.ready:
                dev = None
                try:
                    dev = self.factory(self.events)
                    self.cls = type(dev)
                    self.lost = None
                    dev.open()
                    self.attach(dev)
                    last_err = ""
                except A.NotFound:
                    if dev is not None:
                        _close(dev)
                    time.sleep(1.0)
                    continue
                except Exception as e:
                    if str(e) != last_err:
                        self.events.log(f"start-up failed: {e}")
                        last_err = str(e)
                    if dev is not None:
                        _close(dev)
                    time.sleep(3.0)
                    continue
            if self.lost:
                self.detach()
                continue
            if time.monotonic() - last_poll > 1.0:
                last_poll = time.monotonic()
                for ch in sorted(self.wanted_channels | self.j1939_channels):
                    try:
                        self.speed[ch] = int(self.dev.bitrate(ch) or 0)
                    except Exception:
                        pass
            time.sleep(0.1)

    def ensure_channel(self, ch):
        with self.lock:
            new = ch not in self.wanted_channels
            self.wanted_channels.add(ch)
            if self.ready and new:
                self.dev.enable_can(ch, None)

    def ensure_j1939(self, ch):
        with self.lock:
            new = ch not in self.j1939_channels
            self.j1939_channels.add(ch)
            if self.ready and new:
                self.dev.enable_j1939(ch)

    def now_ts(self, ch=1):
        host = int(time.monotonic() * 1000)
        lag = self.min_lag.get(ch)
        return (host - lag) & 0xFFFFFFFF if lag is not None else host & 0xFFFFFFFF

    # ---------------------------------------------------------------- frames
    def _rx_ts(self, ch, ts):
        """Timestamp for a received frame; keeps the host <-> adapter clock offset for frames sent here."""
        self.last_rx[ch] = time.monotonic()
        if ts is None:
            return self.now_ts(ch)
        lag = int(time.monotonic() * 1000) - ts
        if self.min_lag.get(ch) is None or lag < self.min_lag[ch]:
            self.min_lag[ch] = lag
        return ts & 0xFFFFFFFF

    def _clients(self, ch, protocol):
        with self.lock:
            return [c for c in self.clients.values() if c.channel == ch and c.protocol == protocol]

    def _deliver(self, ch, ext, cid, data, ts, source):
        """A CAN frame: to CAN clients and the SocketCAN interface. Frames sent here (source set) also go to J1939
        clients, as the bus would show them; frames from the bus reach those through the adapter's J1939 mode."""
        for c in self._clients(ch, "CAN"):
            if c is source and not c.echo:
                continue
            m = c.rx_message(ts, ext, cid, data, own=c is source)
            if m is not None:
                c.conn.send(ipc.pack(ipc.E_RX, 0, c.cid, m))
        if source is not BRIDGE:
            with self.lock:
                bridges = [b for b in self.bridges if b[0] == ch]
            for _, send in bridges:
                send(ext, cid, data)
        if source is not None and source is not J1939_SOURCE and ext:
            pgn, prio, sa, da = R.can_to_j1939(cid)
            self._deliver_j1939(ch, ts, pgn, prio, sa, da, data, source, can_too=False)

    def _deliver_j1939(self, ch, ts, pgn, how, sa, da, data, source, can_too=True):
        """A J1939 message: to J1939 clients. Single frames sent here (source set) also go to CAN clients and the
        SocketCAN interface. Multi-packet ones don't: the adapter sends their transport frames itself."""
        for c in self._clients(ch, "J1939"):
            if c is source and not c.echo:
                continue
            m = c.j1939_message(ts, pgn, how, sa, da, data, own=c is source)
            if m is not None:
                c.conn.send(ipc.pack(ipc.E_RX, 0, c.cid, m))
        if source is not None and can_too and len(data) <= 8:
            self._deliver(ch, True, R.j1939_to_can(pgn, how, sa, da), data, ts, source=J1939_SOURCE)

    def transmit(self, ch, ext, cid, data, source):
        dev = self.dev
        if not self.ready or dev is None:
            return R.ERR_HARDWARE_NOT_RESPONDING
        try:
            dev.send_can(ch, ext, cid, data)
        except A.TxQueueFull:
            return R.ERR_TX_QUEUE_FULL
        except Exception:
            return R.ERR_HARDWARE_NOT_RESPONDING
        self._deliver(ch, ext, cid, data, self.now_ts(ch), source)
        return 0

    def transmit_j1939(self, ch, pgn, how, sa, da, data, source, block=False):
        """Send one J1939 message through the adapter. Multi-packet RTS/CTS needs the source address to be
        protected by the sending client. With block, waits for the adapter's result (transport done or failed)."""
        dev = self.dev
        if not self.ready or dev is None:
            return R.ERR_HARDWARE_NOT_RESPONDING
        multi = len(data) > 8
        rts = multi and da != 0xFF and not how & R.BAM_BIT
        if rts and isinstance(source, R.Client) and sa not in source.addresses:
            return R.ERR_ADDRESS_NEVER_CLAIMED
        packets = (len(data) + 6) // 7
        wait = 5.0 + 0.2 * packets if multi and block else None
        try:
            result = dev.send_j1939(ch, pgn, how, sa, da, data, wait=wait)
        except A.TxQueueFull:
            return R.ERR_TX_QUEUE_FULL
        except Exception:
            return R.ERR_HARDWARE_NOT_RESPONDING
        if result:
            return R.ERR_MESSAGE_NOT_SENT
        self._deliver_j1939(ch, self.now_ts(ch), pgn, how, sa, da, data, source)
        return 0

    # ---------------------------------------------------------------- RP1210 requests
    def handle(self, conn, typ, seq, cid, p):
        try:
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
                if len(p) < 1:
                    return ipc.reply(typ, seq, cid, R.ERR_INVALID_COMMAND)
                flags, msg = p[0], p[1:]
                try:
                    parsed = c.parse_send(msg)
                except OverflowError:
                    return ipc.reply(typ, seq, cid, R.ERR_MESSAGE_TOO_LONG)
                except ValueError:
                    return ipc.reply(typ, seq, cid, R.ERR_INVALID_COMMAND)
                if c.protocol == "J1939":
                    rc = self.transmit_j1939(c.channel, *parsed, c, block=bool(flags & ipc.SEND_BLOCK))
                else:
                    rc = self.transmit(c.channel, *parsed, c)
                return ipc.reply(typ, seq, cid, rc)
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
        try:
            name, opts = R.parse_protocol(proto)
        except R.ConnectError as e:
            return e.code
        if name not in ("CAN", "J1939", "NULL"):
            return R.ERR_INVALID_PROTOCOL             # ISO15765 / J1708: later phases
        if name == "J1939" and pkt:
            return R.ERR_INVALID_PROTOCOL             # the adapter does transport itself; raw TP frames aren't available
        if not self.ready:
            return R.ERR_HARDWARE_NOT_RESPONDING
        if name == "J1939" and A.PROTOCOL_J1939 not in self.caps("PROTOCOLS", ()):
            return R.ERR_INVALID_PROTOCOL
        ch = opts["channel"]
        if not 1 <= ch <= self.caps("CHANNELS", 1):
            return R.ERR_INVALID_PROTOCOL
        baud = opts["baud"]
        if baud not in (None, "auto") and baud not in self.caps("SPEEDS", ()):
            return R.ERR_INVALID_PROTOCOL
        with self.lock:
            if any(c.disallow for c in self.clients.values()):
                return R.ERR_MULTIPLE_CONNECTIONS_NOT_ALLOWED_NOW
        if name in ("CAN", "J1939"):
            try:
                if name == "CAN":
                    self.ensure_channel(ch)
                else:
                    self.ensure_j1939(ch)
            except Exception as e:
                log(f"enable {name} on CAN{ch}: {e}")
                return R.ERR_HARDWARE_NOT_RESPONDING
            if baud == "auto":
                end = time.monotonic() + self.autobaud_timeout
                while not self._bitrate(ch) and time.monotonic() < end:
                    time.sleep(0.1)
                if not self.speed.get(ch):
                    return R.ERR_CANNOT_DETERMINE_BAUD_RATE
            elif baud is not None and not self.caps("AUTOBAUD", False):
                have = self.speed.get(ch) or self._bitrate(ch)
                if have and have != baud:
                    return R.ERR_CAN_BAUD_SET_NONSTANDARD   # the interface runs at another rate
        free = self.registry.allocate(conn, self)
        if free < 0:
            return R.ERR_CLIENT_AREA_FULL
        with self.lock:
            self.clients[free] = R.Client(free, conn, name, ch, pkt)
        self.events.log(f"RP1210 client {free} connected: {proto or name}")
        return free

    def _bitrate(self, ch):
        try:
            self.speed[ch] = int(self.dev.bitrate(ch) or 0) if self.dev else 0
        except Exception:
            pass
        return self.speed.get(ch, 0)

    def _forget(self, c):
        """Client gone: it no longer protects its J1939 addresses. (The adapter has no known release command, so
        it keeps answering for an address until it is reset; the daemon only stops tracking the owner.)"""
        for addr in list(c.addresses):
            self._release(c, addr)

    def _release(self, c, addr):
        with self.lock:
            c.addresses.discard(addr)
            e = self.claimed.get((c.channel, addr))
            if e:
                e["owners"].discard(c.cid)
                if not e["owners"]:
                    del self.claimed[(c.channel, addr)]

    def remove(self, cid):
        with self.lock:
            c = self.clients.pop(cid, None)
        if c:
            self.registry.release(cid)
            self._forget(c)
            self.events.log(f"RP1210 client {cid} disconnected")

    def drop_connection(self, conn):
        with self.lock:
            gone = [k for k, c in self.clients.items() if c.conn is conn]
            dropped = [self.clients.pop(k) for k in gone]
        for c in dropped:
            self.registry.release(c.cid)
            self._forget(c)
        if gone:
            self.events.log(f"RP1210 clients {gone} closed (application exited)")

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
        j1939 = c.protocol == "J1939"
        if cmd in (R.CMD_FILTER_CAN, R.CMD_FILTER_J1939):
            if (cmd == R.CMD_FILTER_J1939) != j1939:
                return R.ERR_INVALID_COMMAND, b""
            try:
                c.add_j1939_filters(buf) if j1939 else c.add_can_filters(buf)
            except OverflowError:
                return R.ERR_MAX_FILTERS_EXCEEDED, b""
            except ValueError:
                return R.ERR_INVALID_COMMAND, b""
            return 0, b""
        if cmd in (R.CMD_CAN_FILTER_TYPE, R.CMD_J1939_FILTER_TYPE):
            if (cmd == R.CMD_J1939_FILTER_TYPE) != j1939:
                return R.ERR_INVALID_COMMAND, b""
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
        if cmd in (R.CMD_BROADCAST_CAN, R.CMD_BROADCAST_J1939):
            if (cmd == R.CMD_BROADCAST_J1939) != j1939:
                return R.ERR_INVALID_COMMAND, b""
            return c.broadcast_command(buf)
        if cmd == R.CMD_PROTECT_J1939:
            return self.protect(c, buf), b""
        if cmd == R.CMD_RELEASE_J1939:
            if not j1939 or len(buf) < 1:
                return R.ERR_INVALID_COMMAND, b""
            if buf[0] not in c.addresses:
                return R.ERR_ADDRESS_RELEASE_FAILED, b""
            self._release(c, buf[0])
            return 0, b""
        if cmd == R.CMD_J1939_INTERPACKET:
            return R.ERR_COMMAND_NOT_SUPPORTED, b""   # the adapter's transport timing isn't known to be settable
        if cmd == R.CMD_DISALLOW_FURTHER:
            with self.lock:
                if any(k != c.cid for k in self.clients):
                    return R.ERR_MULTIPLE_CLIENTS_CONNECTED, b""
                c.disallow = True
            return 0, b""
        if cmd == R.CMD_GET_SPEED:
            s = str((self.speed.get(c.channel) or self._bitrate(c.channel)) if self.ready else 0).encode()
            return 0, s.ljust(17, b"\0")[:17]
        if cmd in (R.CMD_SET_CAN_BAUD, R.CMD_SET_J1939_BAUD):
            if (cmd == R.CMD_SET_J1939_BAUD) != j1939:
                return R.ERR_INVALID_COMMAND, b""
            if len(buf) < 2 or buf[1] not in R.RP1210_BAUD_SPEEDS:
                return R.ERR_INVALID_COMMAND, b""
            if j1939 and any(k is not c for k in self._clients(c.channel, "J1939")):
                return R.ERR_MULTIPLE_CLIENTS_CONNECTED, b""
            want, have = R.RP1210_BAUD_SPEEDS[buf[1]], self.speed.get(c.channel, 0)
            if want in self.caps("SPEEDS", ()) and have in (0, want):
                return 0, b""                         # the rate is the bus's (auto-detect) or the interface's
            return (R.ERR_J1939_BAUD_SET_NONSTANDARD if j1939 else R.ERR_CANNOT_SET_CAN_BAUDRATE), b""
        if cmd == R.CMD_GET_WIRELESS:
            return 0, bytes([R.CONNECTED_WIRED])
        if cmd in (R.CMD_FLUSH, R.CMD_BLOCK_TIMEOUT, R.CMD_SET_MAX_ERROR_MSG_SIZE):
            return 0, b""                             # done in the library
        return R.ERR_COMMAND_NOT_SUPPORTED, b""

    def protect(self, c, buf):
        """Protect_J1939_Address: address, NAME (8), status byte. The adapter does the J1939 address claim."""
        if c.protocol != "J1939" or len(buf) < 10:
            return R.ERR_INVALID_COMMAND
        addr, name = buf[0], bytes(buf[1:9])
        if addr == 0xFF:
            return R.ERR_CANNOT_CLAIM_BROADCAST_ADDRESS
        key = (c.channel, addr)
        with self.lock:
            e = self.claimed.get(key)
            if e is not None:
                if e["name"] != name:
                    return R.ERR_ADDRESS_CLAIM_FAILED          # another client holds it with a different NAME
                e["owners"].add(c.cid)
                c.addresses.add(addr)
                return 0
            if sum(1 for k in self.claimed if k[0] == c.channel) >= R.MAX_J1939_ADDRESSES:
                return R.ERR_OUT_OF_ADDRESS_RESOURCES
            dev = self.dev if self.ready else None
        if dev is None:
            return R.ERR_HARDWARE_NOT_RESPONDING
        try:
            ok = dev.claim_j1939(c.channel, addr, name)
        except Exception:
            return R.ERR_HARDWARE_NOT_RESPONDING
        if not ok:
            self.events.log(f"J1939 address {addr:02X} on CAN{c.channel}: claim failed")
            return R.ERR_ADDRESS_CLAIM_FAILED
        with self.lock:
            e = self.claimed.setdefault(key, {"name": name, "owners": set()})
            e["owners"].add(c.cid)
            c.addresses.add(addr)
        self.events.log(f"J1939 address {addr:02X} claimed on CAN{c.channel} for client {c.cid}")
        return 0

    def hwstatus(self, conn, seq, cid, p):
        ex, size = struct.unpack("<BH", p[:3])
        c = self.clients.get(cid)
        if c is None or c.conn is not conn:
            return ipc.reply(ipc.T_HWSTATUS, seq, cid, R.ERR_INVALID_CLIENT_ID)
        with self.lock:
            clients = list(self.clients.values())
        now = time.monotonic()
        chans = range(1, min(self.caps("CHANNELS", 1), 6) + 1)
        on = {ch: [k for k in clients if k.protocol in ("CAN", "J1939") and k.channel == ch] for ch in chans}
        j1939 = [k for k in clients if k.protocol == "J1939"]
        traffic = {ch: now - self.last_rx.get(ch, 0.0) < 1.0 for ch in chans}
        if ex:
            b = bytearray(256)
            b[0] = (0x01 if self.ready else 0) | 0x04 | (0x20 if self.caps("AUTOBAUD", False) else 0)
            b[1] = min(len(clients), 255)
            b[2] = len(chans)                                      # CAN channels
            for ch in chans:
                o = 64 + 8 * (ch - 1)
                protos = (0x80 if any(k.protocol == "CAN" for k in on[ch]) else 0) | \
                    (0x10 if any(k.protocol == "J1939" for k in on[ch]) else 0)
                b[o] = (0x01 if on[ch] else 0) | (0x02 if traffic[ch] else 0) | protos
                rate = (self.speed.get(ch) or self._bitrate(ch)) if on[ch] and self.ready else 0
                struct.pack_into("<I", b, o + 1, rate)
                b[o + 5] = min(len(on[ch]), 255)
            return ipc.reply(ipc.T_HWSTATUS, seq, cid, 0, bytes(b))
        b = bytearray(max(0, min(size, 64)))
        if len(b) >= 2:
            b[0] = (0x01 if self.ready else 0) | 0x04
            b[1] = min(len(clients), 255)
        any_traffic = any(traffic.values())
        if len(b) >= 4:
            b[2] = (0x01 if j1939 else 0) | (0x02 if j1939 and any_traffic else 0)
            b[3] = min(len(j1939), 255)
        if len(b) >= 8:
            can = [k for ch in chans for k in on[ch] if k.protocol == "CAN"]
            b[6] = (0x01 if can else 0) | (0x02 if any_traffic else 0)
            b[7] = min(len(can), 255)
        return ipc.reply(ipc.T_HWSTATUS, seq, cid, 0, bytes(b))

    # ---------------------------------------------------------------- broadcast lists
    def broadcast_tick(self):
        now = time.monotonic()
        with self.lock:
            due = [(c, e) for c in self.clients.values() for e in c.broadcast if e[2] <= now]
        if due:
            for c, e in due:
                interval, msg = e[0], e[1]
                e[2] = max(e[2] + interval / 1000.0, now)
                try:
                    if c.protocol == "J1939":
                        self.transmit_j1939(c.channel, *R.parse_j1939_send(msg), c)
                    else:
                        self.transmit(c.channel, *R.parse_can_send(msg), c)
                except Exception:
                    pass


def _close(dev):
    try:
        dev.close()
    except Exception:
        pass


class Registry:
    """All devices (hubs) and the client IDs shared between them (RP1210 client IDs are per application)."""

    def __init__(self, hubs=None):
        self.lock = threading.Lock()
        self.hubs = {}
        self.owner = {}                           # cid -> (hub, conn)
        for h in (hubs or {}).values():
            self.add(h)

    def add(self, hub):
        hub.registry = self
        self.hubs[hub.dev_id] = hub

    def allocate(self, conn, hub):
        with self.lock:
            if len(self.owner) >= R.MAX_CLIENTS or \
                    sum(1 for _, c in self.owner.values() if c is conn) >= R.MAX_CLIENTS_PER_APP:
                return -1
            free = next(i for i in range(R.MAX_CLIENTS) if i not in self.owner)
            self.owner[free] = (hub, conn)
            return free

    def release(self, cid):
        with self.lock:
            self.owner.pop(cid, None)

    def remove(self, dev_id):
        hub = self.hubs.pop(dev_id, None)
        if hub:
            hub.shutdown()

    def handle(self, conn, typ, seq, cid, p):
        if typ == ipc.T_CONNECT:
            dev_id = struct.unpack("<H", p[:2])[0] if len(p) >= 12 else -1
            hub = self.hubs.get(dev_id)
            rc = hub.connect(conn, p) if hub else R.ERR_INVALID_DEVICE
            return ipc.reply(typ, seq, rc if rc < 128 else -1, rc)
        with self.lock:
            hub, owner = self.owner.get(cid, (None, None))
        if hub is None or owner is not conn:
            return ipc.reply(typ, seq, cid, R.ERR_INVALID_CLIENT_ID)
        return hub.handle(conn, typ, seq, cid, p)

    def drop_connection(self, conn):
        for h in list(self.hubs.values()):
            h.drop_connection(conn)

    def broadcast_loop(self, stop):
        while not stop():
            for h in list(self.hubs.values()):
                h.broadcast_tick()
            time.sleep(0.002)


# -------------------------------------------------------------------- servers
def serve_ipc(registry, path, mode, stop):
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
        threading.Thread(target=_serve_conn, args=(registry, s), daemon=True).start()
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


class Manager:
    """Finds adapter layers and keeps one Hub per device: new plugins become devices, removed ones go away,
    changed ones are reloaded. Writes the vendor INI and the device ID list when something changes."""

    def __init__(self, registry, stop, autobaud_timeout_ms=3000, extra_overrides=None, write_files=True,
                 quiet=False):
        self.reg, self.stop, self.autobaud = registry, stop, autobaud_timeout_ms
        self.extra = extra_overrides or {}        # from legacy command-line options
        self.write_files, self.quiet = write_files, quiet
        self.loaded = {}                          # name -> (path, mtime, class)
        self.managed = set()                      # device IDs of the hubs this manager started
        self.devices = {}                         # id -> config.Device
        self.reported = set()
        self.reported_msgs = []

    def _say_once(self, key, msg):
        if key not in self.reported:
            self.reported.add(key)
            self.reported_msgs.append(msg)
            if not self.quiet:
                log(msg)

    def discover(self):
        """{name: class} of the usable adapter layers, and the overrides."""
        try:
            overrides = config.read_overrides()
        except ValueError as e:
            self._say_once(str(e), str(e))
            overrides = {}
        for name, o in self.extra.items():
            base = overrides.setdefault(name, config.Override())
            base.socketcan = o.socketcan or base.socketcan
            base.socketcan_channel = o.socketcan_channel if o.socketcan else base.socketcan_channel
            base.options.update(o.options)
        classes = {}
        for name, path in plugins.find_all().items():
            if not overrides.get(name, config.Override()).enabled:
                continue
            mt = plugins.mtime(path)
            old = self.loaded.get(name)
            if old and old[0] == path and old[1] == mt:
                classes[name] = old[2]
                continue
            try:
                cls = plugins.load(name, path)
            except Exception as e:
                self._say_once((path, mt), f"adapter layer {name} not loaded: {e}")
                continue
            self.loaded[name] = (path, mt, cls)
            classes[name] = cls
        classes = {n: c for n, c in classes.items() if getattr(c, "AUTO_ENABLE", True) or n in overrides}
        return classes, overrides

    def scan(self):
        classes, overrides = self.discover()
        state = config.read_state()
        before = dict(state)
        problems = []
        others = set(self.reg.hubs) - self.managed if self.reg else set()
        devices = config.assign(classes, overrides, state, problems, reserved=others)
        for p in problems:
            self._say_once(p, p)
        if self.write_files and state != before:
            config.write_state(state)
        changed = False
        for dev_id in sorted(self.managed):                    # gone or changed
            hub, d = self.reg.hubs[dev_id], devices.get(dev_id)
            if d is None or d.cls is not hub.plugin_class or d.socketcan != hub.bridge_iface:
                log(f"device {dev_id} ({hub.plugin_class.NAME}): " +
                    ("adapter layer removed" if d is None or d.name != hub.plugin_class.NAME else "reloading"))
                self.reg.remove(dev_id)
                self.managed.discard(dev_id)
                changed = True
        for dev_id, d in sorted(devices.items()):
            if dev_id not in self.reg.hubs:
                self.start(d)
                changed = True
        self.devices = devices
        if changed and self.write_files:
            try:
                config.write_vendor_ini(devices, __version__)
            except OSError as e:
                self._say_once(("ini", str(e)), f"can't write {config.ini_path()}: {e}")
        return changed

    def start(self, d):
        cls = d.cls
        unknown = sorted(set(d.options) - set(cls.OPTIONS))
        if unknown:
            self._say_once((d.name, tuple(unknown)), f"{d.name}: unknown option(s) {', '.join(unknown)} (ignored)")
        opts = {k: v for k, v in d.options.items() if k in cls.OPTIONS}
        hub = Hub(d.id, (lambda ev, cls=cls, opts=opts: cls(opts, ev)), self.autobaud, d.description)
        hub.plugin_class, hub.bridge_iface = cls, d.socketcan
        self.reg.add(hub)
        self.managed.add(d.id)
        hstop = (lambda: self.stop() or hub.stopped.is_set())
        threading.Thread(target=hub.device_loop, args=(hstop,), daemon=True, name=f"device{d.id}").start()
        if d.socketcan:
            threading.Thread(target=serve_socketcan, args=(hub, d.socketcan, d.socketcan_channel, hstop),
                             daemon=True, name=f"socketcan{d.id}").start()
        log(f"device {d.id}: {d.description} (adapter layer {d.name}, {getattr(cls, 'SOURCE', '?')})"
            + (f", SocketCAN {d.socketcan}" if d.socketcan else ""))

    def run(self, every=3.0):
        while not self.stop():
            time.sleep(every)
            try:
                self.scan()
            except Exception as e:
                self._say_once(("scan", str(e)), f"adapter scan: {e!r}")


def legacy_overrides(a):
    """0.3.0 command-line options (--iface, --channel, --baud, --backend) as settings for the INLINE 6."""
    o = config.Override()
    if a.iface:
        o.socketcan, o.socketcan_channel = a.iface, a.channel or 1
    if a.baud:
        o.options["baud"] = str(a.baud)
    if a.backend:
        o.options["backend"] = a.backend
    return {"inline6": o} if (a.iface or a.baud or a.backend) else {}


def main(argv=None):
    ap = argparse.ArgumentParser(prog="rp1210d", description="Linux RP1210 daemon: every adapter layer it finds "
                                 "becomes an RP1210 device (CAN, J1939) for lrp1210.so, optionally bridged to SocketCAN.")
    ap.add_argument("--adapter-path", default="", help="extra directories with adapter layers (colon-separated)")
    ap.add_argument("--socket", default=ipc.socket_path(), help="RP1210 Unix socket")
    ap.add_argument("--socket-mode", default="0666", help="permissions of the RP1210 socket (octal)")
    ap.add_argument("--autobaud-timeout", type=int, default=3000, help="ms to wait for Baud=Auto connects")
    ap.add_argument("--rescan", type=float, default=3.0, help="seconds between looks for new adapter layers")
    ap.add_argument("--prepare", action="store_true",
                    help="(as root, before start) create missing vcan interfaces and write the vendor INI, then exit")
    ap.add_argument("--iface", help=argparse.SUPPRESS)              # 0.3.0 options, now [inline6] in adapters.conf
    ap.add_argument("--channel", type=int, help=argparse.SUPPRESS)
    ap.add_argument("--baud", type=int, choices=(250, 500), help=argparse.SUPPRESS)
    ap.add_argument("--backend", choices=("auto", "pyusb", "libusb"), help=argparse.SUPPRESS)
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    a = ap.parse_args(argv)
    sys.dont_write_bytecode = True               # never leave __pycache__ in plugin folders
    if a.adapter_path:
        os.environ["RP1210D_ADAPTER_PATH"] = a.adapter_path + ":" + os.environ.get("RP1210D_ADAPTER_PATH", "")
    if a.prepare:
        from . import admin
        return admin.prepare(legacy_overrides(a))
    stopped = threading.Event()
    stop = stopped.is_set
    reg = Registry()
    mgr = Manager(reg, stop, a.autobaud_timeout, legacy_overrides(a))
    mgr.scan()
    threading.Thread(target=reg.broadcast_loop, args=(stop,), daemon=True, name="broadcast").start()
    threading.Thread(target=mgr.run, args=(a.rescan,), daemon=True, name="scan").start()
    log(f"rp1210d {__version__}: devices " +
        (", ".join(f"{i} ({d.name})" for i, d in sorted(mgr.devices.items())) or "none") +
        f"; adapter layers from {', '.join(plugins.search_path())}")
    try:
        serve_ipc(reg, a.socket, int(a.socket_mode, 8), stop)
    except KeyboardInterrupt:
        pass
    finally:
        stopped.set()
        for hub in list(reg.hubs.values()):
            if hub.dev:
                _close(hub.dev)
    return 0


if __name__ == "__main__":
    sys.exit(main())
