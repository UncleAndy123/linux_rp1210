"""Drive the Cummins INLINE 6 in RP1210 J1939 mode on Windows, step by step, while USBPcap records.

Purpose: a USB capture of the adapter's J1939 mode (address claim, transport protocol, filters) so that
linux_rp1210 can implement J1939 (phase 2). Only uses the Cummins RP1210 DLL that is already installed.

Needs
  - Windows with the INLINE 6 driver working (Memory Integrity off) and 32-bit Python 3 (CMNSI632.dll is
    32-bit). No extra packages.
  - The adapter on a LIVE bus (the adapter detects the bit rate from traffic), ideally with the 648L TCU
    powered: it answers requests, including the 66-byte software ID (FEDA) by multi-packet transport.
  - Nothing else using the adapter (close the bench panel).

Run
  1. Wireshark -> USBPcap -> start capturing.
  2. Double-click capture_j1939_windows.exe (from the Releases page), or  py -3-32 capture_j1939_windows.py
     (options: --help)
  3. When it says DONE, stop the capture and save it as .pcapng. Send the .pcapng and the .log it wrote.

What it does (each step is separated by a ~2 s pause and logged with the time, to match the capture)
  1  connect "J1939:Baud=Auto,Channel=1"
  2  all filters pass, receive
  3  echo on / off
  4  claim address 0xF9 (Protect_J1939_Address)
  5  request address claim (EA00 -> FF): single-frame replies
  6  request software ID (FEDA) from the TCU (-> 03): reply by RTS/CTS to us
  7  request software ID globally (-> FF): reply by BAM
  8  send a 20-byte BAM (FEEB component ID, all 0xFF)
  9  send a 20-byte RTS/CTS message (Proprietary A, EF00) to an unused address (0x80; --rts-da to change)
 10  discard all, then J1939 filters by PGN (FEDA) and by source (03)
 11  disconnect
Steps 8 and 9 only put harmless frames on the bus: a broadcast component ID and a message to an address
that nobody uses (the RTS is not answered and the adapter gives up).
"""
import argparse
import configparser
import traceback
import ctypes
import os
import struct
import sys
import time

FILTER_PGN, FILTER_SOURCE, FILTER_DESTINATION = 0x01, 0x04, 0x08
CMD_PASS, CMD_FILT_J1939, CMD_ECHO, CMD_DISCARD, CMD_PROTECT = 3, 4, 16, 17, 19
TCU = 0x03
ME = 0xF9
# J1939 NAME: arbitrary address capable, industry group 0, function 129 (off-board service tool)
NAME = struct.pack("<Q", (1 << 63) | (129 << 40) | (0x7FF << 21) | 0x1210)

log_file = None
t0 = time.time()


def say(msg):
    line = f"{time.strftime('%H:%M:%S')}.{int(time.time() * 1000) % 1000:03d} +{time.time() - t0:7.3f}  {msg}"
    print(line)
    log_file.write(line + "\n")
    log_file.flush()


def find_device(dll_name):
    """First INLINE 6 USB device in C:\\Windows\\<dll>.ini (prints them all)."""
    ini = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), dll_name + ".ini")
    cp = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        cp.read(ini, encoding="latin-1")
    except configparser.Error:
        pass
    found = []
    for sec in cp.sections():
        if sec.lower().startswith("deviceinformation"):
            d = {k.lower(): v for k, v in cp.items(sec)}
            found.append((int(d.get("deviceid", "0") or 0), d.get("devicedescription", ""), d.get("devicename", "")))
    for dev, desc, name in found:
        say(f"INI device {dev}: {desc} / {name}")
    for dev, desc, name in found:
        if "usb" in (desc + name).lower() and ("6" in desc + name):
            return dev
    return found[0][0] if found else 1


def main():
    global log_file
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dll", default="CMNSI632", help="RP1210 DLL (default CMNSI632)")
    ap.add_argument("--device", type=int, help="RP1210 device ID (default: the INLINE 6 USB entry in the INI)")
    ap.add_argument("--baud", default="Auto", help="Auto, 250 or 500 (default Auto)")
    ap.add_argument("--channel", type=int, default=1, help="CAN channel (default 1)")
    ap.add_argument("--rts-da", type=lambda s: int(s, 0), default=0x80, help="destination of the RTS/CTS send")
    a = ap.parse_args()

    log_file = open(f"j1939_capture_{time.strftime('%Y%m%d_%H%M%S')}.log", "w")
    if struct.calcsize("P") != 4:
        sys.exit("Needs 32-bit Python (CMNSI632.dll is 32-bit): run with  py -3-32 " + os.path.basename(__file__))

    dll = ctypes.WinDLL(a.dll)
    S, CP = ctypes.c_short, ctypes.c_char_p
    dll.RP1210_ClientConnect.argtypes = [ctypes.c_void_p, S, CP, ctypes.c_long, ctypes.c_long, S]
    dll.RP1210_ClientDisconnect.argtypes = [S]
    dll.RP1210_SendMessage.argtypes = [S, CP, S, S, S]
    dll.RP1210_ReadMessage.argtypes = [S, CP, S, S]
    dll.RP1210_SendCommand.argtypes = [S, S, CP, S]
    dll.RP1210_GetErrorMsg.argtypes = [S, CP]
    for f in ("ClientConnect", "ClientDisconnect", "SendMessage", "ReadMessage", "SendCommand", "GetErrorMsg"):
        getattr(dll, "RP1210_" + f).restype = S

    def err(code):
        b = ctypes.create_string_buffer(256)
        dll.RP1210_GetErrorMsg(abs(code), b)
        return f"{code} {b.value.decode('latin-1', 'replace')}"

    v = [ctypes.create_string_buffer(8) for _ in range(4)]
    dll.RP1210_ReadVersion(*v)
    say(f"{a.dll} version {v[0].value.decode()}.{v[1].value.decode()}, API {v[2].value.decode()}.{v[3].value.decode()}")
    dev = a.device if a.device is not None else find_device(a.dll)

    counts = {}

    def read(seconds, echo=False):
        buf = ctypes.create_string_buffer(2048)
        end = time.time() + seconds
        while time.time() < end:
            n = dll.RP1210_ReadMessage(cid, buf, len(buf), 0)
            if n < 0:
                say(f"  ReadMessage: {err(n)}")
                time.sleep(0.1)
                continue
            if n == 0:
                time.sleep(0.005)
                continue
            m = buf.raw[:n]
            ts = struct.unpack(">I", m[:4])[0]
            off = 4
            eb = ""
            if echo:
                eb, off = f" echo={m[4]}", 5
            pgn = m[off] | m[off + 1] << 8 | m[off + 2] << 16
            how, sa, da, data = m[off + 3], m[off + 4], m[off + 5], m[off + 6:]
            key = (pgn & 0x3FFFF, sa)
            counts[key] = counts.get(key, 0) + 1
            interesting = len(data) > 8 or sa == ME or da == ME or pgn & 0x3FF00 in (0xEA00, 0xEE00, 0xEC00, 0xEB00) \
                or (pgn & 0x3FFFF) in (0xFEDA, 0xFEEB, 0xE800) or counts[key] <= 1
            if interesting:
                say(f"  RX ts={ts} pgn={pgn:05X} how={how:02X} sa={sa:02X} da={da:02X} len={len(data)}{eb} "
                    f"{data[:24].hex(' ')}{' ...' if len(data) > 24 else ''}")

    def command(name, number, data=b""):
        buf = ctypes.create_string_buffer(bytes(data), max(len(data), 16))
        rc = dll.RP1210_SendCommand(number, cid, buf, len(data))
        say(f"{name}: {'ok' if rc == 0 else err(rc)}")
        return rc

    def send(name, pgn, how, sa, da, data):
        msg = bytes([pgn & 0xFF, pgn >> 8 & 0xFF, pgn >> 16 & 0xFF, how, sa, da]) + bytes(data)
        rc = dll.RP1210_SendMessage(cid, msg, len(msg), 0, 1)        # blocking: returns after the transport
        say(f"{name}: SendMessage({msg.hex(' ')}) -> {'ok' if rc == 0 else err(rc)}")
        return rc

    def step(n, text):
        time.sleep(2)
        say(f"===== STEP {n}: {text}")

    # 1 connect
    step(1, "connect")
    cid = -1
    for baud in [a.baud] + [b for b in ("500", "250") if a.baud.lower() == "auto"]:
        proto = f"J1939:Baud={baud},Channel={a.channel}"
        cid = dll.RP1210_ClientConnect(None, dev, proto.encode(), 0, 0, 0)
        say(f"ClientConnect(device {dev}, \"{proto}\") -> {cid if 0 <= cid <= 127 else err(cid)}")
        if 0 <= cid <= 127:
            break
    if not 0 <= cid <= 127:
        say("DONE (connect failed)")
        return 1
    try:
        step(2, "all filters pass, receive 3 s")
        command("Set_All_Filters_States_to_Pass", CMD_PASS)
        read(3)

        step(3, "echo on, receive 1 s, echo off")
        command("Set_Echo_Transmitted_Messages on", CMD_ECHO, b"\x01")
        read(1, echo=True)
        command("Set_Echo_Transmitted_Messages off", CMD_ECHO, b"\x00")

        step(4, f"claim address {ME:02X}")
        command(f"Protect_J1939_Address {ME:02X} NAME {NAME.hex()}", CMD_PROTECT, bytes([ME]) + NAME + b"\x00")
        read(1)

        step(5, "request address claim (EA00 -> FF)")
        send("request EE00", 0xEA00, 6, ME, 0xFF, b"\x00\xEE\x00")
        read(2)

        step(6, f"request software ID FEDA from TCU ({TCU:02X}) -> RTS/CTS to {ME:02X}")
        send("request FEDA", 0xEA00, 6, ME, TCU, b"\xDA\xFE\x00")
        read(4)

        step(7, "request software ID FEDA globally -> BAM")
        send("request FEDA global", 0xEA00, 6, ME, 0xFF, b"\xDA\xFE\x00")
        read(4)

        step(8, "send 20-byte BAM (FEEB)")
        send("BAM FEEB", 0xFEEB, 0x80 | 6, ME, 0xFF, b"\xFF" * 20)
        read(2)

        step(9, f"send 20-byte RTS/CTS (EF00) to {a.rts_da:02X}")
        send("RTS/CTS EF00", 0xEF00, 6, ME, a.rts_da, b"\xFF" * 20)
        read(2)

        step(10, "discard all, filter PGN FEDA and source 03")
        command("Set_All_Filters_States_to_Discard", CMD_DISCARD)
        read(1)
        command("J1939 filter PGN FEDA", CMD_FILT_J1939, bytes([FILTER_PGN, 0xDA, 0xFE, 0x00, 0, 0, 0]))
        send("request FEDA", 0xEA00, 6, ME, TCU, b"\xDA\xFE\x00")
        read(3)
        command("J1939 filter source 03", CMD_FILT_J1939, bytes([FILTER_SOURCE, 0, 0, 0, 0, TCU, 0]))
        read(2)
        command("J1939 filter destination F9", CMD_FILT_J1939, bytes([FILTER_DESTINATION, 0, 0, 0, 0, 0, ME]))
        read(1)
    finally:
        step(11, "disconnect")
        rc = dll.RP1210_ClientDisconnect(cid)
        say(f"ClientDisconnect -> {'ok' if rc == 0 else err(rc)}")
        say("frames per (PGN, SA): " + ", ".join(f"{p:05X}/{s:02X}:{n}" for (p, s), n in sorted(counts.items())))
        time.sleep(1)
        say("DONE - stop the Wireshark capture now")
        log_file.close()
    return 0


if __name__ == "__main__":
    try:
        rc = main()
    except SystemExit as e:
        if isinstance(e.code, str):
            print(e.code)
        rc = e.code if isinstance(e.code, int) else 1
    except Exception:
        traceback.print_exc()
        rc = 1
    if getattr(sys, "frozen", False) and "-h" not in sys.argv and "--help" not in sys.argv:
        input("\nPress Enter to close...")
    sys.exit(rc)
