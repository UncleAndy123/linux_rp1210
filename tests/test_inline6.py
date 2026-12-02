"""Protocol and driver tests against the simulated adapter. No hardware, no root.

    python3 tests/test_inline6.py           (SocketCAN part runs only if a vcan interface named by
                                             $TEST_VCAN, default vcan0, exists)
"""
import os
import socket
import struct
import sys
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tests"))
from fake_adapter import FIXTURE, FakeAdapter               # noqa: E402
from inline6can import protocol as P                          # noqa: E402
from inline6can.device import Inline6                         # noqa: E402
from inline6can import socketcan as S                         # noqa: E402

passed = 0


def check(cond, what):
    global passed
    if not cond:
        raise AssertionError(what)
    passed += 1


# --- framing ----------------------------------------------------------------------------------------------
check(P.build(0, 1, b"", code=0x2B) == bytes.fromhex("cd00022b01d4"), "status command bytes (from capture)")
check(P.build(0, 4, b"\x44", code=0x04) == bytes.fromhex("cd00030404 44b4".replace(" ", "")), "InitDelay bytes")
check(P.build(4, 9, bytes.fromhex("000104ff5205df647de8c400fffc")) ==
      bytes.fromhex("cd04000f09000104ff5205df647de8c400fffc35"), "CAN TX frame bytes (from capture)")
p = P.Parser()
stream = bytes.fromhex("dc000f2b010104000000000ac806430614009a") + b"\x00\x13" + \
    bytes.fromhex("dc0004 2d090900c1".replace(" ", ""))
got = []
for i in range(len(stream)):                                   # one byte at a time
    got += p.feed(stream[i:i + 1])
check([b[0] for _, b in got] == [0x2B, 0x2D] and p.bad == 2, "parser: split frames, skips junk")
bad = bytearray(P.build(4, 1, b"\x00" * 14, sync=0xDC))
bad[-1] ^= 1
p = P.Parser()
check(p.feed(bytes(bad) + P.build(0, 2, b"\x00", code=0x2D, sync=0xDC))[-1][1][0] == 0x2D,
      "parser: resyncs after a bad checksum")

# --- open / send / receive / close, compared with what the Windows driver sent -----------------------------
fake = FakeAdapter()
rx = []
logs = []
i6 = Inline6(dev=fake, on_rx=lambda *a: rx.append(a), log=logs.append)
i6.open(1)
check(fake.commands() == FIXTURE["windows_open_sequence"], f"open sequence {fake.commands()}")
check(i6.info.get("firmware") == "6.67", "firmware version from status")
for _ in range(300):
    i6.send(0x04FF5205, bytes.fromhex("df647de8e000fffc"))
check(fake.sent[-1][5:-1].hex() == FIXTURE["tx_example"]["payload"], "TX payload matches the capture")
i6.send(0x123, b"\x01\x02", extended=False)
check(fake.sent[-1][5:-1] == bytes.fromhex("000000000123 0102".replace(" ", "")), "11-bit TX payload")
time.sleep(0.5)
check(i6.tx_ok == 301 and i6.tx_err == 0, f"all TX confirmed ({i6.tx_ok})")
check(len(rx) == 60 and all(r[2] == 0x18FFE0E0 and r[1] and len(r[3]) == 8 for r in rx), "RX decoded")
ts = [r[4] for r in rx]
check(ts == sorted(ts) and ts[1] - ts[0] == 20, "RX timestamps in ms")
check(i6.parser.bad == 0, "no bad bytes")
n = len(fake.sent)
i6.close()
check(fake.commands()[-3:] == FIXTURE["windows_close_sequence"], "close sequence")

# --- CAN2 uses header bit 7 --------------------------------------------------------------------------------
fake = FakeAdapter()
i6 = Inline6(dev=fake, log=lambda m: None)
i6.open(2)
i6.send(0x18FEF100, b"\x00" * 8)
check(fake.sent[-1][1] == 0x84 and fake.sent[-2][1] == 0x80, "CAN2 sets header bit 7")
i6.close()

# --- silent bus: unacknowledged frames fill the in-flight window and raise ------------------------------
fake = FakeAdapter(nak=True)
i6 = Inline6(dev=fake, log=lambda m: None, max_inflight=4)
i6.open(1)
try:
    for _ in range(5):
        i6.send(0x1, b"", timeout=0.2)
    check(False, "silent bus should time out")
except TimeoutError:
    check(True, "silent bus times out")
i6.close()

# --- unplug: reader notices, send raises, close doesn't hang -----------------------------------------------
fake = FakeAdapter()
i6 = Inline6(dev=fake, log=logs.append)
i6.open(1)
fake.unplugged = True
end = time.time() + 2
while i6.alive and time.time() < end:
    time.sleep(0.05)
check(i6.gone and not i6.alive, "unplug detected")
try:
    i6.send(0x1, b"")
    check(False, "send after unplug")
except OSError:
    check(True, "send after unplug raises")
t0 = time.time()
i6.close()
check(time.time() - t0 < 2, "close after unplug is quick")

# --- USB backend choice: pyusb when installed, else the built-in libusb backend ----------------------------
import inline6can.device as D                                  # noqa: E402
calls = []


def no_pyusb():
    calls.append("pyusb")
    raise ImportError("No module named 'usb'")


def libusb_ok():
    calls.append("libusb")
    return "LIBUSB-DEV"


real = (D._find_pyusb, D._find_libusb)
D._find_pyusb, D._find_libusb = no_pyusb, libusb_ok
check(D.find_device("auto") == ("LIBUSB-DEV", "libusb") and calls == ["pyusb", "libusb"], "auto falls back")
try:
    D.find_device("pyusb")
    check(False, "forced pyusb without pyusb")
except OSError as e:
    check("python3-usb" in str(e), "forced pyusb says what to install")
D._find_pyusb = lambda: "PYUSB-DEV"
check(D.find_device("auto") == ("PYUSB-DEV", "pyusb"), "auto prefers pyusb")
check(D.find_device("libusb") == ("LIBUSB-DEV", "libusb"), "forced libusb")
D._find_pyusb, D._find_libusb = real
from inline6can import libusb as LU                            # noqa: E402
check(LU._err(-4, "x").errno == 19 and LU._err(-7, "x").errno == 110, "libusb errors map to errno")

# --- SocketCAN conversion ----------------------------------------------------------------------------------
raw = S.to_socketcan(True, 0x18FFE0E0, b"\x01\x02")
check(struct.unpack("=I", raw[:4])[0] == 0x98FFE0E0 and raw[4] == 2, "to can_frame (EFF flag, dlc)")
check(S.from_socketcan(raw) == (True, 0x18FFE0E0, b"\x01\x02"), "from can_frame")
check(S.from_socketcan(S.FRAME.pack(0x123 | S.CAN_RTR_FLAG, 0, b"\0" * 8)) is None, "RTR dropped")

# --- end to end through a vcan interface (CI creates vcan0) ------------------------------------------------
vcan = os.environ.get("TEST_VCAN", "vcan0")
if os.path.exists(f"/sys/class/net/{vcan}"):
    fake = FakeAdapter(rx_every=1)
    i6 = Inline6(dev=fake, log=lambda m: None)
    i6.open(1)
    stop = [False]
    t = threading.Thread(target=S.bridge, args=(i6, vcan), kwargs=dict(log=lambda m: None, stop=lambda: stop[0]))
    t.start()
    time.sleep(0.3)
    s = S.open_socket(vcan)
    s.settimeout(2)
    for k in range(20):
        s.send(S.to_socketcan(True, 0x0CF00400, bytes([k] * 8)))
    seen = []
    end = time.time() + 3
    while time.time() < end and len(seen) < 20:
        try:
            seen.append(S.from_socketcan(s.recv(16)))
        except socket.timeout:
            break
    stop[0] = True
    t.join(2)
    i6.close()
    tx = [f for f in fake.sent if f[1] & 7 == 4]
    check(len(tx) == 20 and tx[5][5:-1].hex() == "00010cf00400" + "05" * 8, "vcan -> adapter")
    check(len(seen) == 20 and all(f[1] == 0x18FFE0E0 for f in seen), f"adapter -> vcan ({len(seen)})")
    print(f"SocketCAN end-to-end on {vcan}: ok")
else:
    print(f"(no {vcan}: SocketCAN end-to-end skipped)")

print(f"PASS ({passed} checks)")
