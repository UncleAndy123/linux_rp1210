# linux_rp1210: Linux RP1210 driver for the Cummins INLINE 6

Use a **Cummins INLINE 6** datalink adapter on Linux through

- an **RP1210 API** for **CAN and J1939** (`/rp1210/so/lrp1210.so`), laid out as in RP1210E's non-Windows
  addendum, and
- a normal **SocketCAN** interface, `rp1210can0`: `candump`, SavvyCAN, python-can, Wireshark etc.

The INLINE 6 has no Linux driver, and its Windows driver no longer loads on Windows 11 (Memory Integrity
blocks it). This package is a small userspace USB driver: it talks to the adapter directly with libusb
(no Cummins software needed).

> Not affiliated with or endorsed by Cummins Inc. or TMC. The USB protocol was reverse engineered for
> interoperability ([docs/PROTOCOL.md](docs/PROTOCOL.md)); no Cummins software or firmware is included.
> The RP1210 library follows RP1210E's non-Windows addendum; TMC does not consider any non-Windows
> implementation RP1210-compliant.

## Install

Download the `.deb` for your machine from [Releases](https://github.com/UncleAndy123/linux_rp1210/releases)
(`amd64` for PCs, `arm64` for Raspberry Pi 4/5 and similar), then:

```sh
sudo apt install ./linux-rp1210_*_amd64.deb
```

Debian/Ubuntu (and derivatives) with systemd. USB access goes through `python3-usb` if apt can install it,
otherwise straight through `libusb-1.0-0` (normally already installed). `can-utils` is recommended, not
required.

**Upgrading from 0.2.x:** everything was renamed in 0.3.0 (see [Names](#names)). Settings in
`/etc/default/inline6d` move to `/etc/default/rp1210d`, the RP1210 implementation `inline6` becomes
`lrp1210`, and the default SocketCAN interface `inline6` becomes `rp1210can0`. Update RP1210 programs that
were set to `inline6`.

## How it works

```
RP1210 program ─ /rp1210/so/lrp1210.so ─┐
                                        ├─ rp1210d ─ USB ─ INLINE 6 ─ CAN bus
SocketCAN tools ─ rp1210can0 (vcan) ────┘
```

`rp1210d` (systemd service, runs as user `rp1210`) owns the adapter and shares it: frames sent by one
program are seen by the others, as on a real bus. The adapter can be unplugged and replugged while
programs stay connected.

The adapter **detects the bit rate (250k or 500k) from traffic already on the bus**. On a silent bus
(nothing else transmitting) there's nothing to detect from, so your frames aren't acknowledged.

## Names

| What | Name |
|---|---|
| RP1210 implementation | `lrp1210` (listed in `/rp1210/rp121032.ini`) |
| RP1210 library, vendor INI | `/rp1210/so/lrp1210.so`, `/rp1210/lrp1210.ini` |
| Daemon, service, settings | `rp1210d`, `rp1210d.service`, `/etc/default/rp1210d` |
| SocketCAN interface | `rp1210can0` |
| Tools | `rp1210-test` (RP1210 test client), `rp1210-can` (bare SocketCAN bridge) |
| Python package | `lrp1210` |

## RP1210

| | |
|---|---|
| Device ID | `1` |
| CAN | `CAN`, `CAN:Baud=250`, `CAN:Baud=500`, `CAN:Baud=Auto`; add `,Channel=2` for CAN2 |
| J1939 | `J1939`, `J1939:Baud=250`, `J1939:Baud=500`, `J1939:Baud=Auto`; `,Channel=2` for CAN2 |
| Functions | all 12, with the UNIX prototypes from the addendum |

Try it:

```sh
rp1210-test -l                                   # list installed RP1210 implementations
rp1210-test -t 10                                # CAN: connect, print status and 10 s of traffic
rp1210-test -x 18EAFF00#00EE00                   # CAN: also send a frame
rp1210-test -p J1939 -a F9 -x 18EA03F9#DAFE00    # J1939: claim F9, request software ID from address 03
```

From your own program: `dlopen("/rp1210/so/lrp1210.so")`, `dlsym` the `RP1210_*` functions, connect with
`RP1210_ClientConnect(0, 1, "J1939:Baud=Auto", 0, 0, 0)`. RP1210 starts with all filters set to discard, so
send `RP1210_Set_All_Filters_States_to_Pass` (3) or add filters before reading.

### J1939

J1939 uses the adapter's own J1939 mode: the adapter claims addresses and does the transport protocol (BAM
and RTS/CTS) and reassembly, so messages up to 1785 bytes go in and come out whole.

- Claim an address with `Protect_J1939_Address` (19) before sending or receiving RTS/CTS messages; BAM and
  single frames work from any source address. Up to 16 addresses per channel.
- `nIsAppPacketizingIncomingMsgs` must be 0 (the adapter doesn't pass transport frames through).
- `SendMessage` with `nBlockOnSend` set waits until a multi-packet message has been sent; error 159 means the
  transport failed (for example nobody answered the RTS).
- J1939 clients and CAN clients on the same channel see each other's single frames.

### Commands

| | |
|---|---|
| Both | Reset_Device, Set_All_Filters_States_to_Pass/Discard, Set_Echo_Transmitted_Messages, Set_Message_Receive, Disallow_Further_Connections, Flush_Tx_Rx_Buffers, Get_Protocol_Connection_Speed, Get_Wireless_State, Set_BlockTimeout, Set_Max_Error_Msg_Return_Size |
| CAN | Set_Message_Filtering_For_CAN, Set_CAN_Filter_Type, Set_Broadcast_For_CAN, Set_CAN_Baud |
| J1939 | Set_Message_Filtering_For_J1939, Set_J1939_Filter_Type, Set_Broadcast_For_J1939, Protect_J1939_Address, Release_J1939_Address, Set_J1939_Baud |

`Set_CAN_Baud` / `Set_J1939_Baud` are accepted only if they match the rate the adapter detected.
Others, including `Set_J1939_Interpacket_Time`, return `ERR_COMMAND_NOT_SUPPORTED` (143).

The API is reachable by every local user by default; to limit it to root and the `rp1210` group, set
`OPTIONS="--socket-mode 0660"` (below) and add users with `sudo adduser <user> rp1210`.

## SocketCAN

```sh
candump rp1210can0                 # watch the bus
cansend rp1210can0 18EAFF00#00EE00 # send a frame
```

- **python-can:** `can.Bus(interface="socketcan", channel="rp1210can0")`
- **SavvyCAN:** add a SocketCAN device connection on `rp1210can0`

## Settings

`/etc/default/rp1210d`, then `sudo systemctl restart rp1210d`:

| Setting | Default | |
|---|---|---|
| `IFACE` | `rp1210can0` | SocketCAN interface name (empty: none) |
| `CHANNEL` | `1` | channel on the interface: `1` = CAN1 (J1939, 9-pin Deutsch pins C/D), `2` = CAN2 |
| `OPTIONS` | | see `rp1210d --help`, e.g. `--socket-mode 0660`, `--baud 500` (experimental) |

### Status and logs

```sh
systemctl status rp1210d
journalctl -u rp1210d -f
```

### Without the daemon

`rp1210-can` is the bare SocketCAN bridge. Only one program can use the adapter, so stop the daemon first:

```sh
sudo systemctl stop rp1210d
rp1210-can --info                # firmware and adapter ID
rp1210-can --dump                # print received frames
```

## Limits

- CAN (classic, up to 8 bytes) and J1939. ISO15765 and J1708 connects return `ERR_INVALID_PROTOCOL` (136).
- Not yet confirmed on hardware: raw CAN and J1939 users on the same channel at the same time, broadcast
  traffic in J1939 mode, J1939 address-lost reports, releasing an address in the adapter.
- One adapter at a time. 11-bit frames, error frames and bus-off reporting are untested on hardware.
- Built from captures of firmware 6.67.

## Development

```sh
make -C rp1210                    # lrp1210.so and rp1210-test
python3 tests/test_adapter.py     # USB protocol, simulated adapter from a real capture; no hardware needed
python3 tests/test_rp1210.py      # lrp1210.so -> rp1210d -> simulated adapter, CAN and J1939, end to end
packaging/build-deb.sh            # -> dist/linux-rp1210_<version>_<arch>.deb
```

`tools/capture_j1939_windows.py` (also released as a Windows exe) records the adapter's J1939 mode through
the Cummins driver on Windows, for protocol work.

`rp1210/rp1210.h` is this project's own header, written from the published function signatures. The
version lives in `lrp1210/__init__.py`. Each push to `main` builds and tests the packages, and publishes a
release when the version is new.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
