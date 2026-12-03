"""rp1210-adapter: list the adapter layers rp1210d uses and check new ones; and `rp1210d --prepare`.

    rp1210-adapter list [-v]        devices, their adapter layers and options
    rp1210-adapter check FILE.py    check a plugin before copying it to /usr/local/lib/rp1210d/adapters/
"""
import argparse
import grp
import os
import pwd
import subprocess
import sys

from . import __version__, adapter_api as A, config, plugins


def _devices(extra=None):
    from .daemon import Manager
    m = Manager(None, lambda: True, extra_overrides=extra, write_files=False, quiet=True)
    classes, overrides = m.discover()
    state = config.read_state()
    problems = []
    devices = config.assign(classes, overrides, state, problems)
    return devices, state, problems, m


def _chown(path, user="rp1210"):
    try:
        os.chown(path, pwd.getpwnam(user).pw_uid, grp.getgrnam(user).gr_gid)
    except (KeyError, OSError):
        pass


def prepare(extra=None, log=print):
    """As root, before rp1210d starts: remember device IDs, write the vendor INI, create missing vcans."""
    devices, state, problems, _ = _devices(extra)
    for p in problems:
        log(p)
    if config.write_state(state):
        _chown(config.state_path())
        _chown(os.path.dirname(config.state_path()))
    try:
        config.write_vendor_ini(devices, __version__)
        _chown(config.ini_path())
    except OSError as e:
        log(f"can't write {config.ini_path()}: {e}")
    for d in devices.values():
        if d.socketcan and not os.path.exists(f"/sys/class/net/{d.socketcan}"):
            r = subprocess.run(["/usr/lib/linux-rp1210/vcan-up", d.socketcan], capture_output=True, text=True)
            if r.returncode:
                log(f"device {d.id}: can't create vcan {d.socketcan}: {r.stderr.strip() or r.returncode}")
    return 0


def cmd_list(a):
    devices, _, problems, m = _devices()
    if not devices:
        print("no adapter layers found")
    for i in sorted(devices):
        d, c = devices[i], devices[i].cls
        rates = ",".join(str(s // 1000) for s in c.SPEEDS) + ("+auto" if c.AUTOBAUD else "")
        print(f"device {i:<3} {d.name:<12} {d.description}")
        print(f"           {'/'.join(c.PROTOCOLS)}, {c.CHANNELS} channel{'s' if c.CHANNELS > 1 else ''}, "
              f"{rates} kbit/s" + (f", SocketCAN {d.socketcan} (CAN{d.socketcan_channel})" if d.socketcan else ""))
        if a.verbose:
            print(f"           {getattr(c, 'SOURCE', '?')}")
            for k, help_ in c.OPTIONS.items():
                v = d.options.get(k)
                print(f"           option {k}{' = ' + v if v is not None else ''}: {help_}")
    overrides = config.read_overrides() if os.path.exists(config.config_path()) else {}
    for name, path in sorted(plugins.find_all().items()):
        if name not in {d.name for d in devices.values()}:
            why = "disabled in " + config.config_path() if name in overrides and not overrides[name].enabled else \
                "needs a [" + name + "] section in " + config.config_path() if name in m.loaded and \
                not getattr(m.loaded[name][2], "AUTO_ENABLE", True) else "not loaded (see problems)"
            print(f"not used   {name:<12} {why}")
    for p in problems + sorted(str(r) for r in m.reported_msgs):
        print(f"problem    {p}")
    if a.verbose:
        print("adapter folders: " + ", ".join(plugins.search_path()))
        print(f"settings: {config.config_path()}   vendor INI: {config.ini_path()}")
    return 0


def cmd_check(a):
    path = os.path.abspath(a.file)
    if os.path.isdir(path):
        path = os.path.join(path, "__init__.py")
    name = os.path.basename(os.path.dirname(path)) if path.endswith("__init__.py") else \
        os.path.splitext(os.path.basename(path))[0]
    try:
        mod = plugins.load_module(path, name)
    except Exception as e:
        print(f"{a.file}: can't import: {e!r}")
        return 1
    errors = plugins.check_module(mod, name)
    if errors:
        for e in errors:
            print(f"{a.file}: {e}")
        return 1
    c = mod.ADAPTER
    print(f"{a.file}: OK - adapter layer {c.NAME!r}: {c.DESCRIPTION}; {'/'.join(c.PROTOCOLS)}, {c.CHANNELS} "
          f"channel(s), API {A.API_VERSION}")
    print(f"install: sudo cp {'-r ' + os.path.dirname(path) if path.endswith('__init__.py') else a.file} "
          f"{plugins.LOCAL_DIR}/   (rp1210d picks it up within seconds)")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="rp1210-adapter", description="Adapter layers (plugins) of rp1210d.")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = ap.add_subparsers(dest="cmd")
    p = sub.add_parser("list", help="devices and their adapter layers")
    p.add_argument("-v", "--verbose", action="store_true", help="also files and options")
    p = sub.add_parser("check", help="check a plugin file (or folder) before installing it")
    p.add_argument("file")
    a = ap.parse_args(argv)
    sys.dont_write_bytecode = True               # never leave __pycache__ in plugin folders
    if a.cmd == "check":
        return cmd_check(a)
    if a.cmd is None:
        a.verbose = False
    return cmd_list(a)


if __name__ == "__main__":
    sys.exit(main())
