"""End to end: lrp1210.so (C) -> Unix socket -> rp1210d hub -> simulated INLINE 6. No hardware, no root.

    make -C rp1210 && python3 tests/test_rp1210.py
"""
import ctypes
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
from fake_adapter import FakeAdapter, FIXTURE, TCU, TCU_FEDA   # noqa: E402
from lrp1210 import daemon as D                      # noqa: E402
from lrp1210 import adapter_api as A                  # noqa: E402
from lrp1210.adapters.inline6 import InlineSix        # noqa: E402

SO = os.path.join(ROOT, "rp1210", "lrp1210.so")
CLIENT = os.path.join(ROOT, "rp1210", "rp1210-test")
passed = 0


def check(cond, what):
    global passed
    if not cond:
        raise AssertionError(what)
    passed += 1


# --- daemon with a simulated adapter on a temporary socket ---------------------------------------------------
tmp = tempfile.mkdtemp()
SOCK = os.path.join(tmp, "rp1210.sock")
os.environ["LRP1210_SOCKET"] = SOCK
adapters = []
plugged = [True]


def factory(events):
    """Device 1: the built-in INLINE 6 adapter layer on a simulated USB device."""
    if not plugged[0]:
        raise A.NotFound("unplugged")
    fake = FakeAdapter(rx_every=0)
    adapters.append(fake)
    return InlineSix({}, events, dev=fake)


D.log = lambda m: None
hub = D.Hub(1, factory, autobaud_timeout_ms=600)
hub.plugin_class = InlineSix
reg = D.Registry()
reg.add(hub)
stopped = threading.Event()
for target, args in ((hub.device_loop, (stopped.is_set,)), (reg.broadcast_loop, (stopped.is_set,)),
                     (D.serve_ipc, (reg, SOCK, 0o666, stopped.is_set))):
    threading.Thread(target=target, args=args, daemon=True).start()
end = time.time() + 5
while not (hub.ready and os.path.exists(SOCK)) and time.time() < end:
    time.sleep(0.05)
check(hub.ready and os.path.exists(SOCK), "daemon up with the simulated adapter")


def fake():
    return adapters[-1]


def inject(can_id, data, ts=1000, channel=0, ext=True):
    fake().inject_rx(struct.pack(">IBI", ts, 1 if ext else 0, can_id) + bytes(data), channel)


def adapter_tx():
    """CAN payloads the adapter received from the host (after MSGID): 00 FLAG ID(4) DATA."""
    return [f[5:-1] for f in fake().sent if f[1] & 7 == 4]


# --- the shared library --------------------------------------------------------------------------------------
L = ctypes.CDLL(SO)
S, U8P, CP = ctypes.c_short, ctypes.POINTER(ctypes.c_ubyte), ctypes.c_char_p
L.RP1210_ClientConnect.argtypes = [ctypes.c_ulong, S, CP, ctypes.c_int, ctypes.c_int, S]
L.RP1210_ClientDisconnect.argtypes = [S]
L.RP1210_SendMessage.argtypes = [S, ctypes.c_char_p, S, S, S]
L.RP1210_ReadMessage.argtypes = [S, ctypes.c_char_p, S, S]
L.RP1210_SendCommand.argtypes = [S, S, ctypes.c_char_p, S]
L.RP1210_ReadVersion.argtypes = [CP, CP, CP, CP]
L.RP1210_ReadVersion.restype = None
L.RP1210_ReadDetailedVersion.argtypes = [S, CP, CP, CP]
L.RP1210_GetErrorMsg.argtypes = [S, CP, S]
L.RP1210_GetLastErrorMsg.argtypes = [S, ctypes.POINTER(ctypes.c_int), CP, S]
L.RP1210_GetHardwareStatus.argtypes = [S, ctypes.c_char_p, S, S]
L.RP1210_GetHardwareStatusEx.argtypes = [S, ctypes.c_char_p]
L.RP1210_Ioctl.argtypes = [S, ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
for f in ("ClientConnect", "ClientDisconnect", "SendMessage", "ReadMessage", "SendCommand", "ReadDetailedVersion",
          "GetErrorMsg", "GetLastErrorMsg", "GetHardwareStatus", "GetHardwareStatusEx", "Ioctl"):
    getattr(L, "RP1210_" + f).restype = S


def connect(proto="CAN:Baud=Auto", dev=1, rx=0):
    return L.RP1210_ClientConnect(0, dev, proto.encode(), 0, rx, 0)


def cmd(c, number, data=b"", size=None):
    buf = ctypes.create_string_buffer(bytes(data), max(len(data), 64))
    rc = L.RP1210_SendCommand(number, c, buf, len(data) if size is None else size)
    return rc, buf.raw


def send(c, msg):
    return L.RP1210_SendMessage(c, bytes(msg), len(msg), 0, 0)


def read(c, block=0, size=64):
    buf = ctypes.create_string_buffer(size)
    n = L.RP1210_ReadMessage(c, buf, size, block)
    return n, buf.raw[:max(n, 0)]


def read_all(c, wait=0.3):
    end, out = time.time() + wait, []
    while time.time() < end:
        n, m = read(c)
        if n > 0:
            out.append(m)
        else:
            time.sleep(0.01)
    return out


def ext_msg(can_id, data):
    return bytes([1]) + struct.pack(">I", can_id) + bytes(data)


# --- versions, errors --------------------------------------------------------------------------------------------
a, b, cc, d = (ctypes.create_string_buffer(2) for _ in range(4))
L.RP1210_ReadVersion(a, b, cc, d)
check((cc.raw[:1], d.raw[:1]) == (b"6", b"0"), "ReadVersion reports RP1210E (6.0)")
txt = ctypes.create_string_buffer(80)
check(L.RP1210_GetErrorMsg(142, txt, 0) == 0 and b"not responding" in txt.value, "GetErrorMsg 142")
check(L.RP1210_GetErrorMsg(1000, txt, 0) == 154, "GetErrorMsg unknown code -> ERR_CODE_NOT_FOUND")

# --- connect -----------------------------------------------------------------------------------------------------
check(connect(dev=2) == 134, "invalid device -> 134")
check(connect("ISO15765") == 136, "ISO15765 not supported yet -> 136")
check(connect("CAN:Baud=125") == 136, "125k not supported by the adapter -> 136")
check(connect("CAN:SampleLocation=80") == 136, "other CAN formats -> 136")
c1 = connect("CAN:Baud=Auto")
check(0 <= c1 <= 127, f"CAN:Baud=Auto connects ({c1})")
api, dll, fw = (ctypes.create_string_buffer(17) for _ in range(3))
check(L.RP1210_ReadDetailedVersion(c1, api, dll, fw) == 0 and fw.value == b"6.67", "detailed version: firmware")

# --- initial state discards, then pass all ----------------------------------------------------------------------
inject(0x18FFE0E0, b"\x10" * 8)
check(read_all(c1, 0.2) == [], "nothing received before filters (initial state: discard)")
check(cmd(c1, 3)[0] == 0, "Set_All_Filters_States_to_Pass")
inject(0x18FFE0E0, bytes(range(8)), ts=0x01020304)
got = read_all(c1)
check(got == [bytes.fromhex("01020304") + b"\x01" + struct.pack(">I", 0x18FFE0E0) + bytes(range(8))],
      f"received frame in RP1210 CAN format {got}")
inject(0x123, b"\xAA\xBB", ext=False)
got = read_all(c1)
check(got and got[0][4:] == b"\x00\x01\x23\xAA\xBB", f"11-bit frame: type 0, 2-byte ID {got}")

# --- filters --------------------------------------------------------------------------------------------------------
check(cmd(c1, 17)[0] == 0, "Set_All_Filters_States_to_Discard")
flt = b"\x01" + struct.pack(">II", 0x1FFFFFFF, 0x0CF00400)
check(cmd(c1, 5, flt)[0] == 0, "CAN filter for EEC1")
check(cmd(c1, 5, flt[:8])[0] == 144, "filter not a multiple of 9 bytes -> 144")
inject(0x18FFE0E0, b"\x00" * 8)
inject(0x0CF00400, b"\x01" * 8)
got = read_all(c1)
check(len(got) == 1 and got[0][5:9] == struct.pack(">I", 0x0CF00400), "inclusive filter passes only EEC1")
check(cmd(c1, 26, b"\x01")[0] == 0 and cmd(c1, 5, flt)[0] == 0, "exclusive filter type")
inject(0x18FFE0E0, b"\x00" * 8)
inject(0x0CF00400, b"\x01" * 8)
got = read_all(c1)
check(len(got) == 1 and got[0][5:9] == struct.pack(">I", 0x18FFE0E0), "exclusive filter drops EEC1 only")
check(cmd(c1, 5, flt * 70)[0] == 161, "more than 64 filters -> 161")
cmd(c1, 26, b"\x00")
cmd(c1, 3)

# --- send ------------------------------------------------------------------------------------------------------------
n0 = len(adapter_tx())
check(send(c1, ext_msg(0x0CF00400, b"\xF1\xFF\x85\x20\x1C\xFF\xF0\xFF")) == 0, "SendMessage 29-bit")
check(send(c1, b"\x00\x07\x23\x01\x02") == 0, "SendMessage 11-bit")
time.sleep(0.1)
tx = adapter_tx()[n0:]
check(tx == [bytes.fromhex("00010cf00400f1ff85201cfff0ff"), bytes.fromhex("0000000007230102")],
      f"adapter got the frames in its own format {[t.hex() for t in tx]}")
check(send(c1, b"\x01\x00\x00") == 144, "malformed message -> 144")
check(send(c1, ext_msg(1, b"\x00" * 9)) == 141, "9 data bytes -> 141")
check(read_all(c1, 0.1) == [], "own frames not returned while echo is off")
check(cmd(c1, 16, b"\x01")[0] == 0, "echo on")
send(c1, ext_msg(0x18EAFF00, b"\x00\xEE\x00"))
got = read_all(c1)
check(len(got) == 1 and got[0][4] == 1 and got[0][5] == 1 and got[0][10:] == b"\x00\xEE\x00",
      f"echoed frame carries echo byte 1 {got}")
inject(0x18FFE0E0, b"\x05" * 8)
got = read_all(c1)
check(len(got) == 1 and got[0][4] == 0, "bus frame carries echo byte 0 while echo is on")
cmd(c1, 16, b"\x00")

# --- a second client sees the first one's transmissions -----------------------------------------------------------
c2 = connect("CAN")
check(0 <= c2 <= 127 and c2 != c1, "second client")
cmd(c2, 3)
send(c1, ext_msg(0x18FEF100, b"\x11" * 8))
got = read_all(c2)
check(len(got) == 1 and got[0][5:9] == struct.pack(">I", 0x18FEF100), "client 2 receives client 1's frame")
check(read_all(c1, 0.1) == [], "client 1 doesn't (echo off)")

# --- commands --------------------------------------------------------------------------------------------------------
rc, out = cmd(c1, 45, b"", 17)
check(rc == 0 and out[:17].rstrip(b"\0") == b"500000", f"Get_Protocol_Connection_Speed {out[:17]}")
rc, out = cmd(c1, 48, b"\xFF", 1)
check(rc == 0 and out[0] == 0, "Get_Wireless_State: wired")
check(cmd(c1, 47, b"\x00\x06")[0] == 0, "Set_CAN_Baud 500k on a 500k bus -> ok")
check(cmd(c1, 47, b"\x00\x05")[0] == 224, "Set_CAN_Baud 250k on a 500k bus -> 224")
check(cmd(c1, 999)[0] == 143, "unknown command -> 143")
check(cmd(c1, 29)[0] == 156, "Disallow_Further_Connections with another client -> 156")
buf = ctypes.create_string_buffer(256)
check(L.RP1210_GetHardwareStatusEx(c1, buf) == 0, "GetHardwareStatusEx")
hw = buf.raw
check(hw[0] & 1 and hw[0] & 0x20 and hw[2] == 2 and hw[1] >= 2, f"hardware byte 0 {hw[0]:#x}, clients {hw[1]}")
check(hw[64] & 0x81 == 0x81 and struct.unpack("<I", hw[65:69])[0] == 500000 and hw[69] >= 2,
      f"CAN1 block {hw[64:72].hex()}")
buf = ctypes.create_string_buffer(64)
check(L.RP1210_GetHardwareStatus(c1, buf, 16, 0) == 0 and buf.raw[0] & 1 and buf.raw[6] & 1, "GetHardwareStatus")
check(L.RP1210_Ioctl(c1, 1, None, None) == 143, "Ioctl not supported")

# --- broadcast list ----------------------------------------------------------------------------------------------------
entry = ext_msg(0x18FEF100, b"\x22" * 8)
rc, out = cmd(c1, 21, bytes([1, 0]) + struct.pack("<HH", 20, len(entry)) + entry)
check(rc == 0 and out[1] == 0, "broadcast ADD_LIST -> entry 0")
n0 = len(adapter_tx())
time.sleep(0.5)
sent = [t for t in adapter_tx()[n0:] if t[2:6] == struct.pack(">I", 0x18FEF100)]
check(15 <= len(sent) <= 30, f"broadcast every 20 ms ({len(sent)} in 0.5 s)")
rc, out = cmd(c1, 21, bytes([5, 0, 0]))
check(rc == 0 and out[1] == 1, "LIST_LENGTH 1")
rc, out = cmd(c1, 21, bytes([2, 0, 0]))
check(rc == 0 and out[1] == 0 and out[2:6] == struct.pack("<HH", 20, len(entry)) and out[6:6 + len(entry)] == entry,
      "VIEW_B_LIST returns the entry")
rc, out = cmd(c1, 21, bytes([4, 0, 0]))
check(rc == 0 and out[1] == 0, "REMOVE_ENTRY")
n0 = len(adapter_tx())
time.sleep(0.2)
check(not [t for t in adapter_tx()[n0:] if t[2:6] == struct.pack(">I", 0x18FEF100)], "broadcast stopped")

# --- blocking reads, timeout, queue overflow ---------------------------------------------------------------------------
check(len(read_all(c2, 0.2)) >= 10, "client 2 also got client 1's broadcast frames (shared bus)")
check(cmd(c2, 39)[0] == 0 and read(c2)[0] == 0, "Flush_Tx_Rx_Buffers empties the queue")
check(cmd(c2, 215, b"\x32\x04")[0] == 0, "Set_BlockTimeout 200 ms")
t0 = time.time()
n, _ = read(c2, block=1)
check(n == 0 and 0.15 < time.time() - t0 < 1.0, f"blocking read times out after ~200 ms ({time.time() - t0:.2f} s)")
threading.Timer(0.15, lambda: inject(0x18FFE0E0, b"\x07" * 8)).start()
t0 = time.time()
n, m = read(c2, block=1)
check(n == 17 and time.time() - t0 < 0.5, "blocking read wakes on a frame")
for _ in range(600):                                   # 600 * 17 bytes > 8 KB receive queue
    inject(0x18FFE0E0, b"\x00" * 8)
time.sleep(0.5)
n, _ = read(c2)
check(n == -139, f"receive queue overflow reported once ({n})")
check(cmd(c2, 39)[0] == 0, "Flush_Tx_Rx_Buffers")

# --- J1939 (adapter's J1939 mode, replies as captured 2026-12-03) -----------------------------------------------------
def j1939_msg(pgn, how, sa, da, data=b""):
    return bytes([pgn & 0xFF, pgn >> 8 & 0xFF, pgn >> 16, how, sa, da]) + bytes(data)


def jsend(c, msg, block=0):
    return L.RP1210_SendMessage(c, bytes(msg), len(msg), 0, block)


def jread_all(c, wait=0.4, size=2048):
    end, out = time.time() + wait, []
    while time.time() < end:
        n, m = read(c, size=size)
        if n > 0:
            out.append(m)
        else:
            time.sleep(0.01)
    return out


def jparse(m, echo=False):
    o = 5 if echo else 4
    return (m[o] | m[o + 1] << 8 | m[o + 2] << 16, m[o + 4], m[o + 5], m[o + 6:])        # pgn, sa, da, data


NAME = bytes.fromhex("1012e0ff00810080")
check(L.RP1210_ClientConnect(0, 1, b"J1939", 0, 0, 1) == 136, "J1939 with application packetizing -> 136")
cj = connect("J1939:Baud=Auto")
check(0 <= cj <= 127, f"J1939:Baud=Auto connects ({cj})")
check("0d02" in fake().commands(), "adapter switched to J1939 mode (0D 02)")
inject_j = fake().inject_j1939
inject_j(0xFFE0, 6, 0xE0, 0xFF, b"\x10" * 8)
check(jread_all(cj, 0.2) == [], "J1939: nothing before filters")
cmd(cj, 3)
inject_j(0xFFE0, 6, 0xE0, 0xFF, bytes(range(8)), ts=0x01020304)
got = jread_all(cj)
check(got == [bytes.fromhex("01020304") + bytes.fromhex("e0ff0006e0ff") + bytes(range(8))],
      f"J1939 message in RP1210 format {got}")
check(jsend(cj, j1939_msg(0xEA00, 6, 0xF9, 0xFF, b"\x00\xEE\x00")) == 0, "request address claim (single frame, unclaimed SA)")
got = [jparse(m) for m in jread_all(cj)]
check((0xEE00, TCU, 0xFF, bytes.fromhex("0000c01d00030210")) in got, f"TCU address claim received {got}")
check(fake().j1939_sent[-1] == (0, 0xEA00, 6, 0xF9, 0xFF, b"\x00\xEE\x00"), f"adapter got 00+RP1210 format {fake().j1939_sent[-1]}")
check(jsend(cj, j1939_msg(0xEF00, 6, 0xF9, TCU, b"\xFF" * 20)) == 157, "RTS/CTS before claiming -> 157")
check(cmd(cj, 19, bytes([0xFF]) + NAME + b"\x00")[0] == 225, "claim FF -> 225")
check(cmd(cj, 19, bytes([0xF9]) + NAME + b"\x00")[0] == 0 and fake().claimed.get(0xF9) == NAME, "Protect_J1939_Address F9")
cj2 = connect("J1939")
check(cmd(cj2, 19, bytes([0xF9]) + NAME + b"\x00")[0] == 0, "second client protects F9 with the same NAME")
check(cmd(cj2, 19, bytes([0xF9]) + b"\x01" * 8 + b"\x00")[0] == 146, "same address, other NAME -> 146")
check(cmd(c1, 19, bytes([0xF9]) + NAME + b"\x00")[0] == 144, "Protect on a CAN client -> 144")
check(jsend(cj, j1939_msg(0xEA00, 6, 0xF9, TCU, b"\xDA\xFE\x00")) == 0, "request FEDA from the TCU")
got = [jparse(m) for m in jread_all(cj)]
check((0xFEDA, TCU, 0xF9, TCU_FEDA) in got, f"66-byte software ID reassembled by the adapter {[(hex(a), b, c, len(d)) for a, b, c, d in got]}")
check(jsend(cj, j1939_msg(0xFEEB, 0x86, 0xF9, 0xFF, b"\xFF" * 20)) == 0 and fake().j1939_sent[-1][2] == 0x86,
      "20-byte BAM")
t0 = time.time()
check(jsend(cj, j1939_msg(0xEF00, 6, 0xF9, 0x80, b"\xFF" * 20), block=1) == 159 and time.time() - t0 >= 0.25,
      "blocking RTS/CTS to a silent address -> 159 when the adapter gives up")
check(jsend(cj, j1939_msg(0xEF00, 6, 0xF9, 0x80, b"\xFF" * 20)) == 0, "non-blocking RTS/CTS returns at once")
check(jsend(cj, j1939_msg(0xEF00, 6, 0xF9, TCU, b"\x11" * 20), block=1) == 0, "blocking RTS/CTS to the TCU")
check(jsend(cj, j1939_msg(0xEF00, 6, 0xF9, TCU, b"\x00" * 1786)) == 141, "1786 data bytes -> 141")
check(jsend(cj, b"\x00\xEF") == 144, "malformed J1939 message -> 144")
jread_all(cj2, 0.2)
# filters
check(cmd(cj, 17)[0] == 0 and cmd(cj, 4, bytes([1, 0xDA, 0xFE, 0, 0, 0, 0]))[0] == 0, "J1939 filter PGN FEDA")
check(cmd(cj, 4, bytes(8))[0] == 144 and cmd(cj, 5, bytes(9))[0] == 144, "bad J1939 filter / CAN filter on J1939 -> 144")
jsend(cj, j1939_msg(0xEA00, 6, 0xF9, TCU, b"\xDA\xFE\x00"))
inject_j(0xFFE0, 6, 0xE0, 0xFF, b"\x00" * 8)
got = [jparse(m) for m in jread_all(cj)]
check([g[0] for g in got] == [0xFEDA], f"only FEDA passes {[hex(g[0]) for g in got]}")
cmd(cj, 17)
cmd(cj, 4, bytes([4, 0, 0, 0, 0, 0xE0, 0]))
inject_j(0xFFE0, 6, 0xE0, 0xFF, b"\x00" * 8)
inject_j(0xFEF1, 6, 0x00, 0xFF, b"\x00" * 8)
got = [jparse(m) for m in jread_all(cj)]
check([g[1] for g in got] == [0xE0], "source filter")
check(cmd(cj, 25, b"\x01")[0] == 0 and cmd(cj, 4, bytes([8, 0, 0, 0, 0, 0, 0xF9]))[0] == 0, "exclusive filter on DA F9")
jsend(cj, j1939_msg(0xEA00, 6, 0xF9, TCU, b"\xDA\xFE\x00"))
inject_j(0xFFE0, 6, 0xE0, 0xFF, b"\x00" * 8)
got = [jparse(m) for m in jread_all(cj)]
check([g[0] for g in got] == [0xFFE0], f"exclusive drops the reply to F9 {[hex(g[0]) for g in got]}")
check(cmd(cj, 26, b"\x00")[0] == 144, "CAN filter type on J1939 -> 144")
cmd(cj, 25, b"\x00")
cmd(cj, 3)
# echo, and J1939 and CAN clients seeing each other's single frames
check(cmd(cj, 16, b"\x01")[0] == 0, "J1939 echo on")
jread_all(c1, 0.1)
cmd(c1, 3)
jsend(cj, j1939_msg(0xEA00, 6, 0xF9, TCU, b"\xE0\xFE\x00"))
got = jread_all(cj)
check(got and got[0][4] == 1 and jparse(got[0], echo=True)[:3] == (0xEA00, 0xF9, TCU), f"own message echoed {got[:1]}")
got = read_all(c1)
check(any(m[5:9] == struct.pack(">I", 0x18EA03F9) for m in got), "CAN client sees the J1939 request as 18EA03F9")
cmd(cj, 16, b"\x00")
jread_all(cj2, 0.1)
cmd(cj2, 3)
send(c1, ext_msg(0x0CF00400, b"\x01" * 8))
got = [jparse(m) for m in jread_all(cj2)]
check((0xF004, 0x00, 0xFF, b"\x01" * 8) in got, f"J1939 client sees the CAN client's EEC1 {got}")
# commands
check(cmd(cj, 37, b"\x00\x06")[0] == 156, "Set_J1939_Baud with two J1939 clients -> 156")
check(cmd(cj, 27, b"\x00" * 4)[0] == 143, "Set_J1939_Interpacket_Time -> 143")
rc, out = cmd(cj, 45, b"", 17)
check(rc == 0 and out[:17].rstrip(b"\0") == b"500000", "J1939 connection speed")
buf = ctypes.create_string_buffer(256)
L.RP1210_GetHardwareStatusEx(cj, buf)
check(buf.raw[64] & 0x90 == 0x90, f"CAN1 block shows CAN and J1939 ({buf.raw[64]:#x})")
buf = ctypes.create_string_buffer(64)
L.RP1210_GetHardwareStatus(cj, buf, 16, 0)
check(buf.raw[2] & 1 and buf.raw[3] == 2, "legacy status: J1939 link, 2 clients")
entry = j1939_msg(0xFEF1, 6, 0xF9, 0xFF, b"\x22" * 8)
n0 = len(fake().j1939_sent)
rc, out = cmd(cj, 22, bytes([1, 0]) + struct.pack("<HH", 20, len(entry)) + entry)
check(rc == 0 and out[1] == 0, "Set_Broadcast_For_J1939 add")
time.sleep(0.3)
check(len([x for x in fake().j1939_sent[n0:] if x[1] == 0xFEF1]) >= 8, "J1939 broadcast list runs")
cmd(cj, 22, bytes([3, 0]))
check(cmd(c1, 22, bytes([5, 0, 0]))[0] == 144, "J1939 broadcast on a CAN client -> 144")
check(L.RP1210_ClientDisconnect(cj2) == 0, "second J1939 client disconnects")
check(cmd(cj, 37, b"\x00\x06")[0] == 0 and cmd(cj, 37, b"\x00\x05")[0] == 457, "Set_J1939_Baud: 500k ok, 250k -> 457")
check(cmd(cj, 31, b"\x80")[0] == 227, "release an address never claimed -> 227")

# --- unplug and replug --------------------------------------------------------------------------------------------------
plugged[0] = False
fake().unplugged = True
end = time.time() + 3
while hub.ready and time.time() < end:
    time.sleep(0.05)
time.sleep(0.2)
cmd(c1, 39)
check(send(c1, ext_msg(1, b"")) == 142, "send while unplugged -> 142")
n, _ = read(c1)
check(n == -142, "read while unplugged -> -142")
d = ctypes.c_int(0)
check(L.RP1210_GetLastErrorMsg(142, ctypes.byref(d), txt, c1) == 0 and txt.value, "GetLastErrorMsg")
plugged[0] = True
end = time.time() + 5
while not hub.ready and time.time() < end:
    time.sleep(0.05)
time.sleep(0.3)
check(send(c1, ext_msg(0x0CF00400, b"\x00" * 8)) == 0, "send works again after replug (client kept)")
check(read(c1)[0] >= 0, "no error after replug")
check(fake().claimed.get(0xF9) == NAME and "0d02" in fake().commands(), "after replug: J1939 mode and address F9 again")
check(cmd(cj, 31, b"\xF9")[0] == 0 and cmd(cj, 31, b"\xF9")[0] == 227, "Release_J1939_Address F9")
check(L.RP1210_ClientDisconnect(cj) == 0 and not hub.claimed, "J1939 client gone, nothing claimed")

# --- NULL protocol, disallow, disconnect ------------------------------------------------------------------------------
cn = connect("NULL")
check(0 <= cn <= 127, "NULL protocol connects")
check(send(cn, ext_msg(1, b"")) == 129, "NULL client can't send")
check(L.RP1210_GetHardwareStatusEx(cn, ctypes.create_string_buffer(256)) == 0, "NULL client: hardware status")
for c in (cn, c2):
    check(L.RP1210_ClientDisconnect(c) == 0, f"disconnect {c}")
check(L.RP1210_ClientDisconnect(c2) == 129, "second disconnect -> 129")
check(read(c2)[0] == -129, "read after disconnect -> -129")
check(cmd(c1, 29)[0] == 0, "Disallow_Further_Connections when alone")
check(connect("CAN") == 455, "further connections refused -> 455")
check(L.RP1210_ClientDisconnect(c1) == 0, "disconnect last client")
c3 = connect("CAN")
check(0 <= c3 <= 127, "connections allowed again")
L.RP1210_ClientDisconnect(c3)

# --- Baud=Auto on a silent bus -> cannot determine baud rate ------------------------------------------------------
st = bytearray(fake().replies[0x2B])
fake().replies[0x2B] = bytes(st[:2]) + b"\x40\x41" + bytes(st[4:])          # what a silent bus looked like
time.sleep(1.5)                                                                 # daemon re-polls the rate
t0 = time.time()
check(connect("CAN:Baud=Auto") == 603 and time.time() - t0 >= 0.5, "Baud=Auto on a silent bus -> 603 after timeout")
c4 = connect("CAN")
check(0 <= c4 <= 127, "plain CAN still connects on a silent bus")
rc, out = cmd(c4, 45, b"", 17)
check(rc == 0 and out[:17].rstrip(b"\0") == b"0", "connection speed '0' until the rate is detected")
L.RP1210_ClientDisconnect(c4)
fake().replies[0x2B] = bytes(st[:2]) + b"\x43\x42" + bytes(st[4:])          # live bus, J1939 capture 12-03
time.sleep(1.5)
c5 = connect("CAN")
rc, out = cmd(c5, 45, b"", 17)
check(out[:17].rstrip(b"\0") == b"500000", f"status 43 42 -> 500000 ({out[:17]})")
L.RP1210_ClientDisconnect(c5)
fake().replies[0x2B] = bytes(st)
time.sleep(1.5)

# --- clients limit --------------------------------------------------------------------------------------------------------
cs = [connect("CAN") for _ in range(17)]
check(cs[-1] == 131 and all(0 <= c <= 127 for c in cs[:16]), "16 clients per application, 17th -> 131")
for c in cs[:16]:
    L.RP1210_ClientDisconnect(c)

# --- the C test client in its own process ----------------------------------------------------------------------------
if os.path.exists(CLIENT):
    threading.Timer(0.8, lambda: [inject(0x18FFE0E0, bytes([k] * 8)) for k in range(3)]).start()
    r = subprocess.run([CLIENT, "-n", SO, "-t", "2", "-x", "18EAFF00#00EE00"], capture_output=True, text=True,
                       timeout=20, env=dict(os.environ))
    out = r.stdout
    check(r.returncode == 0 and "connected" in out and "firmware 6.67" in out and "connection speed 500000" in out,
          f"rp1210-test runs:\n{out}{r.stderr}")
    check("echo 18EAFF00" in out and "18FFE0E0" in out, f"rp1210-test sends (echoed) and receives:\n{out}")
    time.sleep(0.3)
    check(not hub.clients, "daemon dropped the client when the process exited")
    r = subprocess.run([CLIENT, "-n", SO, "-p", "J1939", "-a", "F9", "-t", "1", "-x", "18EA03F9#DAFE00"],
                       capture_output=True, text=True, timeout=20, env=dict(os.environ))
    out = r.stdout
    check(r.returncode == 0 and "claimed J1939 address F9" in out and "PGN 0FEDA  SA 03  DA F9  [66]" in out,
          f"rp1210-test J1939: claim, request, 66-byte reply:\n{out}{r.stderr}")

# --- adapter layers dropped into a folder become RP1210 devices ---------------------------------------------------------
import shutil  # noqa: E402
pdir = os.path.join(tmp, "adapters")
os.makedirs(pdir)
cfg, state, ini = (os.path.join(tmp, n) for n in ("adapters.conf", "device-ids", "lrp1210.ini"))
with open(cfg, "w") as f:
    f.write("[inline6]\nenabled = no\n\n[demo]\nheartbeat_ms = 50\nnonsense = 1\n")
os.environ.update(RP1210D_ADAPTER_PATH=pdir, RP1210D_CONFIG=cfg, RP1210D_STATE=state, RP1210D_VENDOR_INI=ini)
mgr = D.Manager(reg, stopped.is_set, 600, quiet=True)
mgr.scan()
check(set(reg.hubs) == {1}, f"empty folder, built-in disabled: only the test device {set(reg.hubs)}")
shutil.copy(os.path.join(ROOT, "examples", "adapters", "demo.py"), pdir)
check(mgr.scan() and 2 in reg.hubs, "demo.py dropped in the folder -> device 2")
check(any("nonsense" in m for m in mgr.reported_msgs), "unknown option reported")
text = open(ini).read()
check("[DeviceInformation2]" in text and "DeviceDescription=Demo adapter (simulated bus)" in text and
      "Devices=2" in text and "J1939FormatsSupported=1,2" in text, f"vendor INI written:\n{text}")
check("demo = 2" in open(state).read(), "device ID remembered")
end = time.time() + 3
while not reg.hubs[2].ready and time.time() < end:
    time.sleep(0.05)
check(connect("CAN", dev=3) == 134, "unknown device 3 -> 134")
check(connect("CAN:Baud=500", dev=2) == 454, "500k on the 250k demo bus -> 454")
d2 = connect("J1939", dev=2)
check(0 <= d2 <= 127, f"J1939 client on device 2 ({d2})")
cmd(d2, 3)
check(cmd(d2, 19, bytes([0x00]) + NAME + b"\x00")[0] == 146, "demo: address 00 is the ECU's -> 146")
check(cmd(d2, 19, bytes([0xF9]) + NAME + b"\x00")[0] == 0, "demo: claim F9")
jsend(d2, j1939_msg(0xEA00, 6, 0xF9, 0x00, b"\xDA\xFE\x00"))
got = [jparse(m) for m in jread_all(d2, 0.5)]
check(any(g[0] == 0xFEDA and g[2] == 0xF9 and g[3].startswith(b"\x01DEMO") for g in got), "demo ECU answers FEDA")
check(any(g[0] == 0xF004 for g in got), "demo ECU heartbeat (EEC1) as J1939")
check(jsend(d2, j1939_msg(0xEF00, 6, 0xF9, 0x55, b"\x00" * 20), block=1) == 159, "demo: RTS/CTS to nobody -> 159")
buf = ctypes.create_string_buffer(256)
check(L.RP1210_GetHardwareStatusEx(d2, buf) == 0 and buf.raw[2] == 1 and struct.unpack("<I", buf.raw[65:69])[0] == 250000,
      "device 2 hardware status: 1 channel, 250k")
c9 = connect("CAN", dev=2)
cmd(c9, 3)
got = read_all(c9, 0.3)
check(any(m[5:9] == struct.pack(">I", 0x0CF00400) for m in got), "CAN client on device 2 gets the heartbeat")
check(connect("CAN") >= 0 and True, "device 1 still serves clients")
L.RP1210_ClientDisconnect(c9)
r = subprocess.run([sys.executable, "-m", "lrp1210.admin", "list"], capture_output=True, text=True, cwd=ROOT,
                   env=dict(os.environ))
check("device 2   demo" in r.stdout and "inline6" not in r.stdout.split("not used")[0], f"rp1210-adapter list:\n{r.stdout}")
os.remove(os.path.join(pdir, "demo.py"))
check(mgr.scan() and 2 not in reg.hubs, "plugin removed -> device 2 gone")
time.sleep(0.2)
n = 1
for _ in range(1000):
    n = read(d2)[0]
    if n <= 0:
        break
check(n == -142, f"its client gets 142 after the queued messages ({n})")
check("[DeviceInformation2]" not in open(ini).read(), "INI updated")
with open(os.path.join(pdir, "broken.py"), "w") as f:
    f.write("API_VERSION = 1\nimport nonexistent_module_xyz\n")
shutil.copy(os.path.join(ROOT, "examples", "adapters", "demo.py"), pdir)
mgr.scan()
check(2 in reg.hubs and any("broken" in m for m in mgr.reported_msgs), "demo back as device 2; broken plugin reported, not fatal")
mgr.stop = lambda: True
for k in [k for k in mgr.managed]:
    reg.remove(k)

# --- no daemon: connect fails cleanly ----------------------------------------------------------------------------------
code = ("import ctypes,sys; L=ctypes.CDLL(sys.argv[1]); f=L.RP1210_ClientConnect; f.restype=ctypes.c_short;"
        "f.argtypes=[ctypes.c_ulong,ctypes.c_short,ctypes.c_char_p,ctypes.c_int,ctypes.c_int,ctypes.c_short];"
        "print(f(0,1,b'CAN',0,0,0))")
r = subprocess.run([sys.executable, "-c", code, SO], capture_output=True, text=True, timeout=20,
                   env=dict(os.environ, LRP1210_SOCKET=os.path.join(tmp, "nope.sock")))
check(r.stdout.strip() == "142", f"no daemon -> 142 ({r.stdout.strip()} {r.stderr})")

# --- SocketCAN bridge shares the bus with RP1210 clients (CI creates vcan0) -------------------------------------------
vcan = os.environ.get("TEST_VCAN", "vcan0")
if os.path.exists(f"/sys/class/net/{vcan}"):
    from lrp1210 import socketcan as SC
    threading.Thread(target=D.serve_socketcan, args=(hub, vcan, 1, stopped.is_set), daemon=True).start()
    time.sleep(0.5)
    s = SC.open_socket(vcan)
    s.settimeout(1)
    c = connect("CAN")
    cmd(c, 3)
    send(c, ext_msg(0x18FEF100, b"\x33" * 8))
    f = SC.from_socketcan(s.recv(16))
    check(f == (True, 0x18FEF100, b"\x33" * 8), f"RP1210 frame appears on {vcan}: {f}")
    n0 = len(adapter_tx())
    s.send(SC.to_socketcan(True, 0x0CF00400, b"\x44" * 8))
    got = read_all(c)
    check(len(got) == 1 and got[0][5:9] == struct.pack(">I", 0x0CF00400), f"{vcan} frame reaches the RP1210 client")
    check(any(t[2:6] == struct.pack(">I", 0x0CF00400) for t in adapter_tx()[n0:]), f"{vcan} frame sent to the adapter")
    inject(0x18FFE0E0, b"\x55" * 8)
    f = SC.from_socketcan(s.recv(16))
    check(f == (True, 0x18FFE0E0, b"\x55" * 8), "bus frame appears on the interface")
    L.RP1210_ClientDisconnect(c)
    print(f"SocketCAN bridge on {vcan}: ok")
    # the built-in socketcan adapter layer serving the same interface as RP1210 device 5
    from lrp1210.adapters.socketcan import SocketCanAdapter
    h5 = D.Hub(5, lambda ev: SocketCanAdapter({"interface": vcan, "bitrate": "250000"}, ev), 600)
    reg.add(h5)
    threading.Thread(target=h5.device_loop, args=(stopped.is_set,), daemon=True).start()
    end = time.time() + 3
    while not h5.ready and time.time() < end:
        time.sleep(0.05)
    c5 = connect("CAN:Baud=250", dev=5)
    check(0 <= c5 <= 127, f"socketcan adapter layer on {vcan} as device 5 ({c5})")
    cmd(c5, 3)
    s.send(SC.to_socketcan(True, 0x18FEF155, b"\x55" * 8))
    got = read_all(c5)
    check(any(m[5:9] == struct.pack(">I", 0x18FEF155) for m in got), "device 5 receives from the interface")
    send(c5, ext_msg(0x18FEF166, b"\x66" * 8))
    seen = []
    end = time.time() + 1
    while time.time() < end and 0x18FEF166 not in seen:
        try:
            f = SC.from_socketcan(s.recv(16))
            seen.append(f[1] if f else None)
        except socket.timeout:
            break
    check(0x18FEF166 in seen, "device 5 sends to the interface")
    rc, out = cmd(c5, 45, b"", 17)
    check(out[:17].rstrip(b"\0") == b"250000", "device 5 speed from the bitrate option")
    L.RP1210_ClientDisconnect(c5)
    reg.remove(5)
    print(f"socketcan adapter layer on {vcan}: ok")
else:
    print(f"(no {vcan}: SocketCAN bridge test skipped)")

stopped.set()
print(f"PASS ({passed} checks)")
