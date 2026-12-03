"""Device setup for rp1210d: every adapter layer found becomes an RP1210 device. Optional overrides in
/etc/rp1210d/adapters.conf; device IDs are remembered in /var/lib/rp1210d/device-ids; the vendor INI
(/rp1210/lrp1210.ini) is generated from the result."""
import configparser
import os
import re

DEFAULT_CONFIG = "/etc/rp1210d/adapters.conf"
DEFAULT_STATE = "/var/lib/rp1210d/device-ids"
VENDOR_INI = "/rp1210/lrp1210.ini"
RESERVED = ("enabled", "device_id", "description", "socketcan", "socketcan_channel")


def config_path():
    return os.environ.get("RP1210D_CONFIG", DEFAULT_CONFIG)


def state_path():
    return os.environ.get("RP1210D_STATE", DEFAULT_STATE)


def ini_path():
    return os.environ.get("RP1210D_VENDOR_INI", VENDOR_INI)


class Override:
    """[name] section of adapters.conf."""

    def __init__(self, enabled=True, device_id=None, description="", socketcan="", socketcan_channel=1, options=None):
        self.enabled, self.device_id, self.description = enabled, device_id, description
        self.socketcan, self.socketcan_channel = socketcan, socketcan_channel
        self.options = dict(options or {})


def read_overrides(path=None):
    """{adapter name: Override}. Raises ValueError for a malformed file; a missing file is fine."""
    path = path or config_path()
    cp = configparser.ConfigParser(interpolation=None)
    cp.optionxform = str.lower
    try:
        with open(path, encoding="utf-8") as f:
            cp.read_file(f)
    except FileNotFoundError:
        return {}
    except configparser.Error as e:
        raise ValueError(f"{path}: {e}") from e
    out = {}
    for name in cp.sections():
        s = cp[name]
        try:
            dev_id = int(s["device_id"]) if s.get("device_id", "").strip() else None
            ch = int(s.get("socketcan_channel", "1"))
        except ValueError:
            raise ValueError(f"{path}: [{name}] device_id and socketcan_channel must be numbers")
        if dev_id is not None and not 1 <= dev_id <= 254:
            raise ValueError(f"{path}: [{name}] device_id must be 1..254")
        enabled = s.get("enabled", "yes").strip().lower() not in ("no", "false", "0", "off")
        out[name.strip()] = Override(enabled, dev_id, s.get("description", "").strip(), s.get("socketcan", "").strip(),
                                     ch, {k: v.strip() for k, v in s.items() if k not in RESERVED})
    return out


def read_state(path=None):
    path = path or state_path()
    ids = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^\s*([a-z0-9_]+)\s*=\s*(\d+)\s*$", line)
                if m:
                    ids[m.group(1)] = int(m.group(2))
    except OSError:
        pass
    return ids


def write_state(ids, path=None):
    path = path or state_path()
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("# RP1210 device IDs given to adapter layers by rp1210d (kept so they don't change)\n")
            for name, i in sorted(ids.items(), key=lambda kv: kv[1]):
                f.write(f"{name} = {i}\n")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


class Device:
    def __init__(self, dev_id, cls, override=None):
        o = override or Override()
        self.id, self.cls, self.name = dev_id, cls, cls.NAME
        self.description = o.description or cls.DESCRIPTION
        self.socketcan, self.socketcan_channel = o.socketcan, o.socketcan_channel
        self.options = o.options

    def __repr__(self):
        return f"Device({self.id}, {self.name!r})"


def assign(classes, overrides, state, problems=None, reserved=()):
    """{device id: Device} for the adapter layers found. Order of preference for an ID: adapters.conf
    device_id, the ID it had before (state), the layer's DEVICE_ID, then the lowest free ID from 2.
    Updates `state` in place."""
    problems = problems if problems is not None else []
    taken, out = {}, {i: None for i in reserved}
    names = [n for n in sorted(classes) if overrides.get(n, Override()).enabled]
    for stage in ("conf", "state", "plugin", "free"):
        for n in names:
            if n in taken:
                continue
            want = {"conf": overrides.get(n, Override()).device_id, "state": state.get(n),
                    "plugin": getattr(classes[n], "DEVICE_ID", None)}.get(stage)
            if stage == "free":
                want = next(i for i in range(2, 255) if i not in out)
            if want is None:
                continue
            if want in out:
                if stage == "conf":
                    problems.append(f"{n}: device_id {want} is already used" +
                                    (f" by {out[want].name}" if out[want] else ""))
                continue
            out[want] = Device(want, classes[n], overrides.get(n))
            taken[n] = want
    state.update(taken)
    return {i: d for i, d in out.items() if d is not None}


HEADER = """\
# Optional settings for rp1210d's adapter layers. Every adapter layer found in
#   /usr/local/lib/rp1210d/adapters/   (copy a plugin .py file or folder here)
#   /usr/lib/rp1210d/adapters/         (plugins installed by .deb packages)
# becomes an RP1210 device by itself; add a [name] section only to change something:
#   enabled            no = ignore this adapter layer
#   device_id          RP1210 device ID (default: the plugin's own, or the next free one; kept once given)
#   description        shown to RP1210 programs
#   socketcan          SocketCAN interface to bridge (a vcan is created if missing)
#   socketcan_channel  CAN channel bridged to it (default 1)
#   anything else      option for the adapter layer (rp1210-adapter list -v shows them)
# rp1210d notices new/removed plugins by itself; after editing this file: sudo systemctl restart rp1210d
"""


def render_vendor_ini(devices, version):
    """Vendor INI text for the devices ({id: Device})."""
    devs = [devices[k] for k in sorted(devices)]
    j1939 = [d for d in devs if "J1939" in d.cls.PROTOCOLS]
    autobaud = any(d.cls.AUTOBAUD for d in devs)

    def kbps(ds):
        out = [str(r // 1000) for r in sorted({s for d in ds for s in d.cls.SPEEDS})]
        if any(d.cls.AUTOBAUD for d in ds):
            out.append("Auto")
        return ",".join(out)

    def clean(s):
        return re.sub(r"[\r\n;\[\],]", " ", s).strip()
    L = [
        "; linux_rp1210 - RP1210 vendor INI (/rp1210/lrp1210.ini). GENERATED by rp1210d from the adapter",
        "; layers it found (rp1210-adapter list) - change /etc/rp1210d/adapters.conf, not this file.",
        "; Follows RP1210E's non-Windows addendum. TMC does not consider any non-Windows implementation",
        "; RP1210-compliant. Not affiliated with or endorsed by Cummins Inc. or other adapter makers.",
        "",
        "[VendorInformation]",
        "Name=linux_rp1210 (Linux RP1210 driver)",
        "VendorURL=https://github.com/UncleAndy123/linux_rp1210",
        "MessageString=LRP1210_MSG",
        "ErrorString=LRP1210_ERR",
        "TimestampWeight=1000",
        "AutoDetectCapable=Yes",
        f"Version={version}",
        "RP1210=E",
        "DebugLevel=-1",
        "NumberOfRTSCTSSessions=" + ("1" if j1939 else ""),
        "; CAN: 4 = \"CAN\", 5 = \"CAN:Baud=X\"; J1939: 1 = \"J1939:Baud=X\", 2 = \"J1939\"; \"Channel=N\" accepted",
        "CANFormatsSupported=4,5",
        "J1939FormatsSupported=" + ("1,2" if j1939 else ""),
        "J1939Addresses=" + ("16" if j1939 else ""),
        f"CANAutoBaud={'TRUE' if autobaud else 'FALSE'}",
        f"AutoBaudCANByDefault={'TRUE' if autobaud else 'FALSE'}",
        "AutoBaudCANConnectTimeout=3000",
        "J1708FormatsSupported=",
        "ISO15765FormatsSupported=",
        "Devices=" + ",".join(str(d.id) for d in devs),
        "Protocols=" + ("1,2" if j1939 else ("1" if devs else "")),
        "",
    ]
    for d in devs:
        c = d.cls
        L += [f"[DeviceInformation{d.id}]", f"DeviceID={d.id}", f"DeviceDescription={clean(d.description)}",
              f"DeviceName={clean(d.description)}", "DeviceParams=", f"MultiCANChannels={c.CHANNELS}",
              f"MultiJ1939Channels={c.CHANNELS if 'J1939' in c.PROTOCOLS else 0}", "MultiISO15765Channels=0", ""]
    if devs:
        L += ["[ProtocolInformation1]", "ProtocolString=CAN", "ProtocolDescription=CAN Network Protocol",
              f"ProtocolSpeed={kbps(devs)}", "ProtocolParams=", "Devices=" + ",".join(str(d.id) for d in devs), ""]
    if j1939:
        L += ["[ProtocolInformation2]", "ProtocolString=J1939", "ProtocolDescription=SAE J1939 Protocol",
              f"ProtocolSpeed={kbps(j1939)}", "ProtocolParams=", "Devices=" + ",".join(str(d.id) for d in j1939), ""]
    return "\n".join(L)


def write_vendor_ini(devices, version, path=None):
    """Write the INI if it changed. Returns True if written."""
    path = path or ini_path()
    text = render_vendor_ini(devices, version)
    try:
        with open(path, encoding="utf-8") as f:
            if f.read() == text:
                return False
    except OSError:
        pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
    os.chmod(tmp, 0o664)
    os.replace(tmp, path)
    return True
