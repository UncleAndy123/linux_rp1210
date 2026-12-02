# linux_rp1210: Cummins INLINE 6 on Linux

Use a **Cummins INLINE 6** datalink adapter as a normal Linux **SocketCAN** interface: `candump`,
SavvyCAN, python-can, Wireshark and anything else that speaks SocketCAN.

The INLINE 6 has no Linux driver, and its Windows driver no longer loads on Windows 11 (Memory Integrity
blocks it). This package is a small userspace USB driver: it talks to the adapter directly with libusb
(no Cummins software needed) and bridges it to a SocketCAN interface named `inline6`.

> Not affiliated with or endorsed by Cummins Inc. The USB protocol was reverse engineered for
> interoperability ([docs/PROTOCOL.md](docs/PROTOCOL.md)); no Cummins software or firmware is included.

## Install

Download the `.deb` from [Releases](https://github.com/UncleAndy123/linux_rp1210/releases), then:

```sh
sudo apt install ./linux-rp1210_*_all.deb
```

Debian/Ubuntu (and derivatives) with systemd. USB access goes through `python3-usb` if apt can install it,
otherwise straight through `libusb-1.0-0` (in Ubuntu main, normally already installed), so the package also
installs on machines without the universe section or without internet. `can-utils` is recommended, not
required.

## Use

Plug in the INLINE 6. The `inline6` interface comes up by itself:

```sh
candump inline6                 # watch the bus
cansend inline6 18EAFF00#00EE00 # send a frame (J1939 request for address claim)
```

- **python-can:** `can.Bus(interface="socketcan", channel="inline6")`
- **SavvyCAN:** add a SocketCAN device connection on `inline6`

The adapter **detects the bit rate (250k or 500k) from traffic already on the bus**. On a silent bus
(nothing else transmitting) there's nothing to detect from, so your frames aren't acknowledged. Plug into a
live bus, or try `OPTIONS="--baud 500"` below.

### Settings

`/etc/default/inline6-can`:

| Setting | Default | |
|---|---|---|
| `IFACE` | `inline6` | interface name |
| `CHANNEL` | `1` | `1` = CAN1 (J1939, 9-pin Deutsch pins C/D), `2` = CAN2 |
| `OPTIONS` | | e.g. `--baud 500` to force the bit rate (experimental) |

Then `sudo systemctl restart inline6-can`.

### Status and logs

```sh
systemctl status inline6-can
journalctl -u inline6-can -f      # adapter firmware, frame counters every minute, errors
inline6-can --info                # firmware and adapter ID (stop the service first)
```

### Without the service

```sh
sudo systemctl stop inline6-can
inline6-can --dump                # print received frames
sudo ip link add dev mycan type vcan && sudo ip link set mycan up
inline6-can mycan --channel 2     # bridge CAN2 to "mycan"
```

## How it works

```
your app ⇄ SocketCAN "inline6" (vcan) ⇄ inline6-can (python3 + libusb) ⇄ USB ⇄ INLINE 6 ⇄ CAN bus
```

- The udev rule (`/usr/lib/udev/rules.d/60-cummins-inline6.rules`) gives logged-in users access and starts
  `inline6-can.service` on plug-in.
- The service creates the vcan interface and runs the bridge. It stops when the adapter is unplugged and
  starts again when it's plugged back in.
- Timestamps come from the host when frames reach `inline6`. The adapter's own millisecond timestamps are
  available through the Python API.

### Python API

```python
from inline6can.device import Inline6
i6 = Inline6(on_rx=lambda ch, ext, can_id, data, ts_ms: print(hex(can_id), data.hex()))
i6.open(channel=1)
i6.send(0x18EAFF00, b"\x00\xee\x00")
```

## Limits

- Raw CAN only (classic CAN, up to 8 bytes). J1708, ISO15765 and the adapter's own J1939 transport and
  address claim are in the protocol but not used: SocketCAN tools (`can-isotp`, `j1939` kernel module)
  do those on the host.
- One adapter at a time.
- 11-bit frames, error frames and bus-off reporting are untested.
- Built from captures of firmware 6.67.

## Development

```sh
python3 tests/test_inline6.py     # simulated adapter built from a real USB capture; no hardware needed
packaging/build-deb.sh            # -> dist/linux-rp1210_<version>_all.deb
```

The version lives in `inline6can/__init__.py`. Each push to `main` builds and tests the package, and
publishes a release when the version is new.

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
