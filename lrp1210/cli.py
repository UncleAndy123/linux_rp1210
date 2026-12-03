"""rp1210-can: use a Cummins INLINE 6 as a SocketCAN adapter."""
import argparse
import sys
import time

from . import __version__
from .adapter import Adapter, NotFound

EXIT_NOT_FOUND = 3          # the systemd unit doesn't restart on this


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="rp1210-can",
        description="Bridge a Cummins INLINE 6 (USB 0afe:0004) to a SocketCAN interface.",
        epilog="The bit rate (250k/500k) is detected by the adapter from traffic on the bus; on a silent bus "
               "nothing acknowledges your frames. Example: sudo ip link add dev rp1210can0 type vcan && "
               "sudo ip link set rp1210can0 up && rp1210-can rp1210can0")
    ap.add_argument("iface", nargs="?", default="rp1210can0", help="SocketCAN interface (default: rp1210can0)")
    ap.add_argument("--channel", type=int, choices=(1, 2), default=1, help="CAN1 (J1939 pins, default) or CAN2")
    ap.add_argument("--baud", type=int, choices=(250, 500), help="force a bit rate instead of auto-detect "
                                                                 "(experimental)")
    ap.add_argument("--backend", choices=("auto", "pyusb", "libusb"), default="auto",
                    help="USB access: pyusb (python3-usb) or the built-in libusb-1.0 backend; auto = pyusb if "
                         "installed, else libusb")
    ap.add_argument("--dump", action="store_true", help="print received frames instead of bridging")
    ap.add_argument("--info", action="store_true", help="print adapter firmware and ID, then exit")
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    a = ap.parse_args(argv)

    try:
        i6 = Adapter(log=log, backend=a.backend)
    except NotFound as e:
        log(str(e))
        return EXIT_NOT_FOUND
    except OSError as e:
        log(str(e))
        return 1
    try:
        if a.info:
            from .protocol import C_ID, C_STATUS
            st = i6.cmd(C_STATUS)
            ident = i6.cmd(C_ID, b"\x00")
            print(f"firmware {st[7]}.{st[8]:02d}" if len(st) >= 9 else f"status {st.hex(' ')}")
            print(f"usb backend {i6.backend}")
            print("id " + ident[1:].decode("ascii", "replace").strip(",!= "))
            return 0
        i6.open(a.channel, a.baud)
        if a.dump:
            def show(ch, ext, cid, d, ts):
                ident = f"{cid:08X}" if ext else f"{cid:03X}"
                print(f"{ts / 1000:10.3f}  CAN{ch + 1}  {ident}  [{len(d)}]  {d.hex(' ')}", flush=True)
            i6.on_rx = show
            while i6.alive:
                time.sleep(0.5)
        else:
            from .socketcan import bridge
            try:
                bridge(i6, a.iface, log)
            except OSError as e:
                log(f"{a.iface}: {e} (create it first: sudo ip link add dev {a.iface} type vcan && "
                    f"sudo ip link set {a.iface} up)")
                return 1
        return 0                    # also on unplug: udev starts the service again when it's replugged
    except KeyboardInterrupt:
        return 0
    except (OSError, TimeoutError) as e:
        log(str(e))
        return 1
    finally:
        i6.close()


if __name__ == "__main__":
    sys.exit(main())
