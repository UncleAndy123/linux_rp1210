# Cummins INLINE 6 USB protocol

Reverse engineered for interoperability from the Windows driver stack (`I6_Server.exe`, `CMNSI632.dll`,
`I6USB.dll`) and USB captures of it on a live 500 kbit/s J1939 bus. Firmware seen: 6.67. Everything below
the "confirmed" headings was verified against captures (every frame checksum valid); the rest comes from
the Windows driver code and is marked as such.

## Background

- The Windows stack is: RP1210 app → `CMNSI632.dll` (RP1210 API) → shared memory → `I6_Server.exe` (owns
  the device) → `I6USB.dll` → `I6USB.sys` → USB. The kernel driver is a plain bulk pipe (a renamed DDK
  `bulkusb` sample), so the whole protocol is the bytes `I6_Server.exe` writes, and libusb can replace it.
- Windows 11 refuses `I6USB.sys` when Memory Integrity (HVCI) is on: it has a writable+executable `INIT`
  section and allocates executable pool. There is no newer driver.
- The same framing is used over the adapter's RS-232 port (not tested here).

## USB (confirmed)

- VID `0afe`, PID `0004`, USB 1.1 full speed, class FF, one interface.
- EP `0x01` bulk OUT and EP `0x82` bulk IN, 64-byte packets. No vendor control requests.
- The host sends one frame per transfer. The adapter packs several frames into an IN packet, and a frame can
  continue in the next packet.

## Frames (confirmed)

```
SYNC  HDR  LEN…  MSGID  …  CK
SYNC  0xCD host → adapter, 0xDC adapter → host
HDR   (channel << 7) | type          channel 0 = CAN1, 1 = CAN2
      type 0 = command, 1 = J1939, 2 = J1708, 3 = ISO15765, 4 = raw CAN, 5 = J1850
type 0:    SYNC HDR LEN CODE MSGID DATA… CK         LEN = 2 + len(DATA)
type 1–7:  SYNC HDR LENhi LENlo MSGID PAYLOAD… CK   LEN = 1 + len(PAYLOAD), big endian, ≤ 0x1400
CK = (−sum of the bytes after LEN, before CK) & 0xFF
```

- MSGID counts 00…FF and wraps, separately in each direction.
- Every host command is answered with a type-0 frame carrying the same CODE, the adapter's MSGID, the host
  MSGID echoed, then the result. Every host data frame is answered with code `0x2D`.

## Opening raw CAN (confirmed; what the Windows driver sends)

| Host CODE DATA | Meaning | Adapter result |
|---|---|---|
| `2b` | status / version | `04 00 xx xx 00 0a c8 06 43 06 14 xx` (`06 43` = firmware 6.67; byte 0: 04 idle, 05 open) |
| `50` | open device | `01 01 07` |
| `3c` | open | status with byte 0 = 05 |
| `04 44` | init delay | `42` |
| `54 00 32 0a` | CAN retries: 0x0032 ticks apart, 10 retries | `00` |
| `46 00` | read adapter ID | `00` + ASCII ID |
| `2b` | status | bytes 2–3: `40 41` on a silent bus, `42 42` once the bit rate is detected. inline6d reads the rate from the low bits of byte 2 (2 = 500k seen on a live bus; 1 = 250k assumed, unverified) |
| `0d 04` | pass all frames of protocol 4 (raw CAN); channel in HDR bit 7 | `00` |

Close: `05 40`, `2b`, `3d`.

## Bit rate

- **Confirmed:** the adapter detects the bit rate from traffic on the bus. The Windows driver never sent a
  bit-rate command in any capture. On a silent bus every transmitted frame took ~551 ms (10 retries × 50
  ticks) before its `0x2D`, and nothing was received; on a live bus `0x2D` came back in ~1 ms.
- **From the driver code, not seen on the wire:** code `0x22`, data `[0 (change now), 0 = 250k / 1 = 500k]`
  sets a fixed rate. `I6_Server.exe` only sends it for RP1210 `SendCommand` 47 (Set_CAN_Baud) or 37
  (Set_J1939_Baud), and only 250k and 500k are accepted.

## Raw CAN transmit (confirmed)

```
CD 04 LENhi LENlo MSGID  00  FLAG  ID(4, BE)  DATA(0–8)  CK
FLAG 01 = 29-bit ID (00 = 11-bit, assumed)
e.g. CD 04 00 0F 09 00 01 04 FF 52 05 DF 64 7D E8 C4 00 FF FC 35   ID 04FF5205, 8 data bytes
confirmation: DC 00 04 2D MSGID hostMSGID 00 CK                     status 00 = sent
```

The Windows driver keeps up to ~21 frames unconfirmed. About 275 frames/s went through without loss.

## Raw CAN receive (confirmed)

```
DC 04 LENhi LENlo MSGID  TIMESTAMP(4, BE, ms)  FLAG  ID(4, BE)  DATA  CK
```

This is the RP1210 `ReadMessage` layout. The adapter doesn't echo its own transmissions.

## Other command codes (from the driver code)

| Code | Meaning |
|---|---|
| 0x06 | ACK / adapter reset |
| 0x0E | J1708 filter |
| 0x0F, 0x43 | J1939 filter |
| 0x10 | high speed mode |
| 0x11 | raw CAN filter (9 bytes) |
| 0x1F | protect J1939 address (address claim on the adapter) |
| 0x2F | disconnect bookkeeping |
| 0x32 | NACK / resend request `[msgid, 1]` |
| 0x33 | data packet TX rate |
| 0x34 | ISO15765 filter |
| 0x44 | clear filters |
| 0x51, 0x52 | ?, engineering mode |
| 0x53 | J1708 RX inter-packet delay |

## Not known yet

- 11-bit frames on the wire (FLAG assumed 00), error / bus-off reports, whether `0x22` forces a rate on a
  silent bus.
