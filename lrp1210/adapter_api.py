"""Adapter API, version 1: what rp1210d needs from an adapter layer (a "plugin").

An adapter layer turns one kind of hardware into CAN (and optionally J1939) for rp1210d. rp1210d does everything
RP1210 on top: clients, filters, echo, broadcast lists, the SocketCAN bridge, sharing between programs.

Full specification: docs/ADAPTER-SPEC.md. Minimal plugin file, myadapter.py, installed by copying it to
/usr/local/lib/rp1210d/adapters/ (rp1210d picks it up within seconds and it becomes an RP1210 device):

    from lrp1210.adapter_api import AdapterBase, NotFound, TxQueueFull

    API_VERSION = 1

    class MyAdapter(AdapterBase):
        NAME = "myadapter"
        DESCRIPTION = "Acme USB-CAN"
        def open(self): ...                                   # find the hardware or raise NotFound
        def close(self): ...
        def enable_can(self, channel, bitrate): ...
        def send_can(self, channel, extended, can_id, data): ...

    ADAPTER = MyAdapter
"""

API_VERSION = 1

PROTOCOL_CAN, PROTOCOL_J1939 = "CAN", "J1939"


class NotFound(OSError):
    """open(): the hardware isn't there (yet). rp1210d retries every second."""


class TxQueueFull(OSError):
    """send_can() / send_j1939(): no room to queue the frame right now (RP1210 error 137)."""


class Events:
    """How an adapter reports to rp1210d. All methods may be called from any thread.

    Channels are numbered from 1. Timestamps are the adapter's own milliseconds (any 32-bit counter); pass None
    and rp1210d uses the host clock.
    """

    def can(self, channel, extended, can_id, data, timestamp_ms=None):
        """A CAN frame received from the bus (not frames this adapter sent)."""

    def j1939(self, channel, pgn, how, sa, da, data, timestamp_ms=None):
        """A whole J1939 message received (PROTOCOLS includes "J1939"). pgn: 18 bits, PDU1 PGNs with the
        destination byte cleared; how: RP1210 How/Priority byte; data: up to 1785 bytes."""

    def lost(self, reason=""):
        """The hardware went away (unplugged, interface down). rp1210d calls close() and later open() again."""

    def log(self, message):
        """A line for the daemon's log (journalctl -u rp1210d)."""


class AdapterBase:
    """Base class for adapter layers. Override the class attributes and the methods marked required."""

    # ---- description (class attributes) ------------------------------------------------------------------------
    NAME = ""                       # required: short id, [a-z0-9_], 1-20 characters; must match the file name
    DESCRIPTION = ""                # required: shown in the RP1210 vendor INI and `rp1210-adapter list`
    CHANNELS = 1                    # CAN channels (1..6); RP1210 "Channel=N"
    PROTOCOLS = (PROTOCOL_CAN,)     # "CAN", optionally "J1939" (then implement the J1939 methods)
    SPEEDS = (250000, 500000)       # bit rates the hardware can run, bit/s
    AUTOBAUD = False                # True if the hardware detects the bus rate itself (RP1210 "Baud=Auto")
    OPTIONS = {}                    # option name -> help text, for keys in this adapter's adapters.conf section
    DEVICE_ID = None                # preferred RP1210 device ID (1..254), or None for the next free one
    AUTO_ENABLE = True              # False: only used when adapters.conf has a [NAME] section (needs settings)

    def __init__(self, options, events):
        """options: dict of this adapter's adapters.conf keys (strings). events: an Events object.
        Don't touch hardware here; do that in open()."""
        self.options, self.events = dict(options), events
        self.info = {}              # optional, filled by open(): "firmware", "serial", ... (shown in logs/status)

    # ---- required -------------------------------------------------------------------------------------------
    def open(self):
        """Find and initialise the hardware. Raise NotFound if it isn't connected; any other exception is logged
        and open() is retried a few seconds later."""
        raise NotImplementedError

    def close(self):
        """Release the hardware. Must not raise, and must work after lost()."""
        raise NotImplementedError

    def enable_can(self, channel, bitrate):
        """Start receiving on a channel. bitrate: bit/s, or None to keep the current / auto-detected rate.
        Called again (idempotently) after every open()."""
        raise NotImplementedError

    def send_can(self, channel, extended, can_id, data):
        """Queue one frame (0-8 data bytes) and return at once. Raise TxQueueFull if there's no room, OSError
        if the hardware is gone."""
        raise NotImplementedError

    # ---- optional -------------------------------------------------------------------------------------------
    def bitrate(self, channel):
        """The channel's current bit rate in bit/s; 0 if not known yet (auto-detect still waiting)."""
        return 0

    # J1939: only if "J1939" in PROTOCOLS. The adapter does address claim and transport protocol (BAM, RTS/CTS).
    def enable_j1939(self, channel):
        """Start J1939 on a channel; received messages go to events.j1939()."""
        raise NotImplementedError

    def claim_j1939(self, channel, address, name):
        """Claim and keep defending a source address with an 8-byte NAME. Return True if claimed. May block
        (a J1939 claim takes 250 ms)."""
        raise NotImplementedError

    def send_j1939(self, channel, pgn, how, sa, da, data, wait=None):
        """Queue one J1939 message (0-1785 data bytes; BAM if da is 0xFF or how bit 7 is set, else RTS/CTS).
        wait=None: return None at once. wait=seconds: block until sent and return 0, or a non-zero adapter
        result if the transport failed or no result arrived in time. Raise TxQueueFull / OSError as send_can."""
        raise NotImplementedError
