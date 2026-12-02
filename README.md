# linux_rp1210: Cummins INLINE 6 on Linux

Use a **Cummins INLINE 6** datalink adapter on Linux through

- an **RP1210 API** (`/rp1210/so/inline6.so`) laid out as in RP1210E's non-Windows addendum, and
- a normal **SocketCAN** interface, `inline6`: `candump`, SavvyCAN, python-can, Wireshark etc.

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

Upgrading from 0.1.x: `inline6-can.service` is replaced by `inline6d.service`, and the settings in
`/etc/default/inline6-can` are carried over to `/etc/default/inline6d`.

## How it works

```
RP1210 program ─ /rp1210/so/inline6.so ─┐
                                        ├─ inline6d ─ USB ─ INLINE 6 ─ CAN bus
SocketCAN tools ─ "inline6" (vcan) ─────┘
```

`inline6d` (systemd service, runs as user `rp1210`) owns the adapter and shares it: frames sent by one
program are seen by the others, as on a real bus. The adapter can be unplugged and replugged while
programs stay connected.

The adapter **detects the bit rate (250k or 500k) from traffic already on the bus**. On a silent bus
(nothing else transmitting) there's nothing to detect from, so your frames aren't acknowledged.

## RP1210

| | |
|---|---|
| Implementation name | `inline6` (listed in `/rp1210/rp121032.ini`) |
| Library | `/rp1210/so/inline6.so`, vendor INI `/rp1210/inline6.ini` |
| Device ID | `1` |
| Protocols | `CAN`, `CAN:Baud=250`, `CAN:Baud=500`, `CAN:Baud=Auto`; add `,Channel=2` for CAN2 |
| Functions | all 12, with the UNIX prototypes from the addendum |

Try it:

```sh
rp1210-test -l                              # list installed RP1210 implementations
rp1210-test -t 10                           # connect, print status and 10 s of traffic
rp1210-test -x 18EAFF00#00EE00              # also send a frame (J1939 request for address claim)
```

From your own program: `dlopen("/rp1210/so/inline6.so")`, `dlsym` the `RP1210_*` functions, connect with
`RP1210_ClientConnect(0, 1, "CAN:Baud=Auto", 0, 0, 0)`. RP1210 starts with all filters set to discard, so
send `RP1210_Set_All_Filters_States_to_Pass` (3) or add CAN filters (5) before reading.

Supported commands: Reset_Device, Set_All_Filters_States_to_Pass/Discard, Set_Message_Filtering_For_CAN,
Set_Echo_Transmitted_Messages, Set_Message_Receive, Set_Broadcast_For_CAN, Set_CAN_Filter_Type,
Set_Max_Error_Msg_Return_Size, Disallow_Further_Connections, Flush_Tx_Rx_Buffers,
Get_Protocol_Connection_Speed, Set_CAN_Baud (accepted only if it matches the detected rate),
Get_Wireless_State, Set_BlockTimeout. Others return `ERR_INVALID_COMMAND` (143).

The API is reachable by every local user by default; to limit it to root and the `rp1210` group, set
`OPTIONS="--socket-mode 0660"` (below) and add users with `sudo adduser <user> rp1210`.

## SocketCAN

```sh
candump inline6                 # watch the bus
cansend inline6 18EAFF00#00EE00 # send a frame
```

- **python-can:** `can.Bus(interface="socketcan", channel="inline6")`
- **SavvyCAN:** add a SocketCAN device connection on `inline6`

## Settings

`/etc/default/inline6d`, then `sudo systemctl restart inline6d`:

| Setting | Default | |
|---|---|---|
| `IFACE` | `inline6` | SocketCAN interface name (empty: none) |
| `CHANNEL` | `1` | channel on the interface: `1` = CAN1 (J1939, 9-pin Deutsch pins C/D), `2` = CAN2 |
| `OPTIONS` | | see `inline6d --help`, e.g. `--socket-mode 0660`, `--baud 500` (experimental) |

### Status and logs

```sh
systemctl status inline6d
journalctl -u inline6d -f
```

### Without the daemon

`inline6-can` is the bare SocketCAN bridge from 0.1.x. Only one program can use the adapter, so stop the
daemon first:

```sh
sudo systemctl stop inline6d
inline6-can --info                # firmware and adapter ID
inline6-can --dump                # print received frames
```

## Limits

- CAN only (classic CAN, up to 8 bytes). RP1210 J1939, ISO15765 and J1708 connects return
  `ERR_PROTOCOL_NOT_SUPPORTED` (136) for now; J1939 is next. SocketCAN tools can already do J1939 and
  ISO-TP on the host (`j1939` and `can-isotp` kernel modules).
- One adapter at a time.
- 11-bit frames, error frames and bus-off reporting are untested on hardware.
- Built from captures of firmware 6.67.

## Development

```sh
make -C rp1210                    # inline6.so and rp1210-test
python3 tests/test_inline6.py     # USB protocol, simulated adapter from a real capture; no hardware needed
python3 tests/test_rp1210.py      # inline6.so -> inline6d -> simulated adapter, end to end
packaging/build-deb.sh            # -> dist/linux-rp1210_<version>_<arch>.deb
```

`rp1210/rp1210.h` is this project's own header, written from the published function signatures. The
version lives in `inline6can/__init__.py`. Each push to `main` builds and tests the packages, and
publishes a release when the version is new.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
