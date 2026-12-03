# Adapter layer specification (Adapter API 1)

An **adapter layer** (plugin) teaches `rp1210d` one kind of hardware. You write the part that talks to your
device; `rp1210d` does everything RP1210 on top of it: client connections, filters, echo, blocking reads,
broadcast lists, hardware status, sharing between programs, the SocketCAN bridge and the vendor INI.

```
RP1210 program ─ lrp1210.so ─┐                     ┌─ your adapter layer ─ your hardware
                             ├─ rp1210d ─ Hub ─────┤
SocketCAN tools ─ vcan ──────┘   (one per device)  └─ built-in: inline6, socketcan
```

**Drop-in:** a plugin is one Python file (or folder). Put it in the adapters folder and it becomes an RP1210
device within a few seconds; delete it and the device goes away. No restart, no registration.

## 1. Quick start

1. Copy the example: `/usr/share/linux-rp1210/examples/adapters/demo.py`
   ([examples/adapters/demo.py](../examples/adapters/demo.py)), a simulated bus with one ECU, CAN and J1939.
2. Rename it to your adapter's name, e.g. `acme_usbcan.py`, and set `NAME = "acme_usbcan"`.
3. Replace the simulated bus with calls to your hardware (sections 3 and 4).
4. Check it: `rp1210-adapter check acme_usbcan.py`
5. Install it: `sudo cp acme_usbcan.py /usr/local/lib/rp1210d/adapters/`
6. See it: `rp1210-adapter list` shows its RP1210 device ID; try it with `rp1210-test -d <id>`.

## 2. Files and folders

| Where | What for |
|---|---|
| `/usr/local/lib/rp1210d/adapters/` | plugins you copy in by hand |
| `/usr/lib/rp1210d/adapters/` | plugins installed by a `.deb` package (section 7) |
| `/usr/lib/python3/dist-packages/lrp1210/adapters/` | built-in plugins (`inline6`, `socketcan`) |
| `/etc/rp1210d/adapters.conf` | optional settings per plugin (section 5) |
| `/var/lib/rp1210d/device-ids` | device IDs already given out (kept so they don't change) |
| `/rp1210/lrp1210.ini` | vendor INI, generated from the devices; don't edit |

A plugin is either `NAME.py` or a folder `NAME/` with `__init__.py` (for plugins with several modules). The
first plugin found with a name wins, in the order of the table (an extra folder given with
`RP1210D_ADAPTER_PATH` or `rp1210d --adapter-path` comes first), so a local plugin can replace a built-in one.
`rp1210d` looks for changes every 3 seconds: new files are loaded, changed files reloaded, removed files stop
their device. When a device stops or reloads, programs connected to it get error 142 and have to connect again.

One plugin is one RP1210 device (with up to 6 CAN channels). A plugin that can't be imported or fails the
checks is skipped and reported in `rp1210-adapter list` and `journalctl -u rp1210d`.

## 3. The plugin module

```python
from lrp1210.adapter_api import AdapterBase, NotFound, TxQueueFull

API_VERSION = 1                       # required: the API this plugin was written for

class AcmeUsbCan(AdapterBase):
    NAME = "acme_usbcan"              # required: [a-z0-9_]{1,20}, same as the file name
    DESCRIPTION = "Acme USB-CAN"      # required: one line, up to 60 characters
    CHANNELS = 1                      # CAN channels, 1..6 (RP1210 "Channel=N")
    PROTOCOLS = ("CAN",)              # "CAN", plus "J1939" if the hardware does J1939 transport
    SPEEDS = (250000, 500000)         # bit rates the hardware supports, bit/s
    AUTOBAUD = False                  # True if it detects the bus rate itself ("Baud=Auto")
    DEVICE_ID = None                  # preferred RP1210 device ID, or None for the next free one
    AUTO_ENABLE = True                # False: only used when adapters.conf has an [acme_usbcan] section
    OPTIONS = {"serial": "use the adapter with this serial number"}   # settings it reads, with help text

    def open(self): ...
    def close(self): ...
    def enable_can(self, channel, bitrate): ...
    def send_can(self, channel, extended, can_id, data): ...

ADAPTER = AcmeUsbCan                  # required: the class rp1210d uses
```

`self.options` (dict of strings from `adapters.conf`, only keys listed in `OPTIONS`) and `self.events`
(section 4) are set by `AdapterBase.__init__(options, events)`; if you override `__init__`, call it first
and don't touch hardware there.

### Required methods

| Method | Called | Must |
|---|---|---|
| `open()` | when the device starts, and again after the hardware was lost | Find and initialise the hardware. Raise `NotFound` if it isn't connected (retried every second, not logged). Any other exception is logged and retried after 3 seconds. Optionally fill `self.info` (e.g. `{"firmware": "1.2", "serial": "123"}`); `info["firmware"]` is what `RP1210_ReadDetailedVersion` reports. |
| `close()` | device stops, hardware lost, plugin removed or reloaded | Release everything. Must not raise. Must work after a failed `open()` and after `lost()`. |
| `enable_can(channel, bitrate)` | after every `open()` for each channel in use, and when a program first uses a channel | Start receiving on `channel` (1-based). `bitrate` is bit/s or `None` (keep the current or auto-detected rate). Idempotent. |
| `send_can(channel, extended, can_id, data)` | for every frame a program or the SocketCAN bridge sends | Queue the frame (`extended`: 29-bit ID; `data`: 0-8 bytes) and return at once. Raise `TxQueueFull` if there's no room (RP1210 error 137); raise `OSError` if the hardware is gone (error 142). |

### Optional methods

| Method | Default | Notes |
|---|---|---|
| `bitrate(channel)` | `0` (unknown) | Current bit rate in bit/s. Called about once a second and for `Baud=Auto` connects (which wait for a non-zero value) and `Get_Protocol_Connection_Speed`. Keep it cheap. |
| `enable_j1939(channel)` | — | Required if `PROTOCOLS` has `"J1939"`. Start J1939 on the channel. |
| `claim_j1939(channel, address, name)` | — | Required for J1939. Claim `address` with the 8-byte J1939 `name` and keep defending it; return `True` if claimed. May block (a claim takes 250 ms). Called again for every claimed address after a reconnect. |
| `send_j1939(channel, pgn, how, sa, da, data, wait=None)` | — | Required for J1939. `data` 0-1785 bytes; use BAM if `da == 0xFF` or `how & 0x80`, otherwise RTS/CTS. `wait=None`: queue and return `None`. `wait=seconds`: block until sent and return `0`, or non-zero if the transport failed or didn't finish in time (RP1210 error 159). Raise `TxQueueFull` / `OSError` as `send_can`. |

### J1939 conventions

J1939 support means the **hardware or your plugin** does address claim and the transport protocol (BAM,
RTS/CTS), and reports whole messages. `pgn` is 18 bits; for PDU1 PGNs (PF < 240) the destination is in
`da` and the PGN's low byte is 0 (as RP1210 uses them). `how` is the RP1210 How/Priority byte: bits 0-2
priority, bit 7 = BAM. rp1210d checks that a client claimed `sa` before an RTS/CTS send. A plugin without
J1939 still serves CAN; J1939 connects to it get RP1210 error 136.

## 4. Reporting to rp1210d: `self.events`

All of these may be called from any thread, typically your receive thread.

| Call | When |
|---|---|
| `events.can(channel, extended, can_id, data, timestamp_ms=None)` | a CAN frame arrived from the bus. Don't report frames you sent yourself (rp1210d already delivers those to the other programs). |
| `events.j1939(channel, pgn, how, sa, da, data, timestamp_ms=None)` | a whole J1939 message arrived (J1939 plugins). |
| `events.lost(reason="")` | the hardware went away (unplugged, interface down, read error). rp1210d calls `close()`, tells clients (error 142, they stay connected), and calls `open()` again until it's back. |
| `events.log(message)` | a line for `journalctl -u rp1210d` (prefixed with the device ID). |

`timestamp_ms`: the hardware's own millisecond clock (any 32-bit counter) if it has one, else `None` and
rp1210d uses the host clock. RP1210 programs see it as the message timestamp (`TimestampWeight=1000`).

Threading: rp1210d calls your methods from several threads (one per connected program, the broadcast list
timer, the bit-rate poll). Make `send_can` / `send_j1939` safe to call concurrently; a lock around the
hardware write is usually enough. Never block in `send_can`.

## 5. Settings: `/etc/rp1210d/adapters.conf`

Nothing is needed for a plugin to work. A `[NAME]` section changes how it's used:

```ini
[acme_usbcan]
device_id = 5                 # RP1210 device ID (default: DEVICE_ID, else the next free one from 2)
description = Shop truck A    # shown to RP1210 programs (default: DESCRIPTION)
socketcan = acmecan0          # also bridge it to this SocketCAN interface (a vcan is created if missing)
socketcan_channel = 1         # which CAN channel to bridge
serial = 123456               # anything else goes to self.options (only keys listed in OPTIONS)
# enabled = no                # ignore this plugin
```

After editing: `sudo systemctl restart rp1210d`. A plugin with `AUTO_ENABLE = False` (one that can't work
without settings, like the built-in `socketcan`) is only used when it has a section here.

Device IDs: once a plugin gets an ID it keeps it (`/var/lib/rp1210d/device-ids`), so RP1210 programs set to
"device 5" keep working when other plugins come and go. The built-in INLINE 6 is device 1.

## 6. Permissions and hardware access

`rp1210d` runs as user `rp1210` (groups `rp1210`, `plugdev`, `dialout`), without root, with the file system
read-only except `/run/rp1210d`, `/var/lib/rp1210d` and `/rp1210`. So:

- **USB devices:** ship a udev rule giving the `plugdev` group access, e.g.
  `SUBSYSTEM=="usb", ATTR{idVendor}=="1234", ATTR{idProduct}=="5678", MODE="0660", GROUP="plugdev"`.
- **Serial adapters:** `/dev/ttyUSB*` / `/dev/ttyACM*` are group `dialout`, which rp1210d is in.
- **Python libraries:** use what Debian packages (`python3-usb`, `python3-serial`, ...) and declare them as
  dependencies of your `.deb`; rp1210d uses the system `python3`.
- Don't write files outside the folders above; keep state in memory.

## 7. Shipping a plugin as a .deb

Install the plugin to `/usr/lib/rp1210d/adapters/NAME.py` (plus any udev rule to
`/usr/lib/udev/rules.d/`), and depend on `linux-rp1210 (>= 0.4.0)`. That's all: rp1210d picks it up when the
package is installed and drops it when it's removed. Minimal layout for `dpkg-deb --build`:

```
acme-rp1210/DEBIAN/control              Package: acme-rp1210 / Depends: linux-rp1210 (>= 0.4.0), python3-usb
acme-rp1210/usr/lib/rp1210d/adapters/acme_usbcan.py
acme-rp1210/usr/lib/udev/rules.d/60-acme-usbcan.rules
```

## 8. Testing

- `rp1210-adapter check FILE` imports the plugin and checks names, attributes and required methods.
- Without installing, as yourself, next to the running service (the extra settings file keeps this second
  daemon away from the INLINE 6, which only one program can open):

  ```sh
  printf '[inline6]\nenabled = no\n' > /tmp/test.conf
  RP1210D_CONFIG=/tmp/test.conf RP1210D_STATE=/tmp/ids RP1210D_VENDOR_INI=/tmp/lrp1210.ini \
      rp1210d --adapter-path ./myplugins --socket /tmp/rp.sock
  LRP1210_SOCKET=/tmp/rp.sock rp1210-test -d 2 -t 10          # in another terminal
  ```
- `rp1210-test -d <id> -t 10` (CAN) and `rp1210-test -d <id> -p J1939 -a F9 -x 18EA00F9#DAFE00` (J1939).
- The project's own tests run the INLINE 6 plugin against a simulated device (`tests/fake_adapter.py`) and
  the demo plugin through the whole stack (`tests/test_rp1210.py`); the same approach works for yours.

## 9. Versioning

`API_VERSION` is 1. Additions that don't break existing plugins (new optional methods or attributes) keep
version 1. A change that would break plugins gets version 2, and rp1210d will say so in
`rp1210-adapter list` instead of loading a plugin it can't run.

## 10. Licence note

Plugins are loaded into `rp1210d`, which is GPL-3.0-or-later. Check what that means for a plugin you
distribute; this note isn't legal advice.
