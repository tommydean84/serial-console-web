"""Low-level serial port handling using only the Python standard library.

We talk to /dev/tty* directly with termios instead of pulling in pyserial,
so the only third-party dependency of the whole project is aiohttp.
"""

import errno
import fcntl
import glob
import os
import re
import struct
import termios
import time

# Linux values that the termios module does not always export.
CRTSCTS = getattr(termios, "CRTSCTS", 0o20000000000)
CMSPAR = getattr(termios, "CMSPAR", 0o10000000000)
TIOCEXCL = getattr(termios, "TIOCEXCL", 0x540C)
TIOCNXCL = getattr(termios, "TIOCNXCL", 0x540D)
TIOCSBRK = getattr(termios, "TIOCSBRK", 0x5427)
TIOCCBRK = getattr(termios, "TIOCCBRK", 0x5428)
TIOCMBIS = getattr(termios, "TIOCMBIS", 0x5416)
TIOCMBIC = getattr(termios, "TIOCMBIC", 0x5417)
TIOCMGET = getattr(termios, "TIOCMGET", 0x5415)
TIOCM_DTR = getattr(termios, "TIOCM_DTR", 0x002)
TIOCM_RTS = getattr(termios, "TIOCM_RTS", 0x004)

BAUD_RATES = [
    300, 600, 1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200,
    230400, 460800, 500000, 576000, 921600, 1000000, 1152000, 1500000,
    2000000, 2500000, 3000000, 3500000, 4000000,
]
BAUD_CONST = {b: getattr(termios, "B%d" % b) for b in BAUD_RATES if hasattr(termios, "B%d" % b)}
DATA_BITS = {5: termios.CS5, 6: termios.CS6, 7: termios.CS7, 8: termios.CS8}
PARITIES = ("none", "even", "odd", "mark", "space")
STOP_BITS = (1, 2)
FLOW_CONTROLS = ("none", "rtscts", "xonxoff")

LOCK_DIRS = ("/run/lock", "/var/lock")


class SerialError(Exception):
    pass


class PortBusy(SerialError):
    pass


class SerialSettings(object):
    __slots__ = ("baud", "data_bits", "parity", "stop_bits", "flow")

    def __init__(self, baud=9600, data_bits=8, parity="none", stop_bits=1, flow="none"):
        self.baud = int(baud)
        self.data_bits = int(data_bits)
        self.parity = str(parity).lower()
        self.stop_bits = int(stop_bits)
        self.flow = str(flow).lower()
        if self.baud not in BAUD_CONST:
            raise ValueError("unsupported baud rate %s" % baud)
        if self.data_bits not in DATA_BITS:
            raise ValueError("data bits must be 5-8")
        if self.parity not in PARITIES:
            raise ValueError("parity must be one of %s" % ", ".join(PARITIES))
        if self.stop_bits not in STOP_BITS:
            raise ValueError("stop bits must be 1 or 2")
        if self.flow not in FLOW_CONTROLS:
            raise ValueError("flow control must be one of %s" % ", ".join(FLOW_CONTROLS))

    def as_dict(self):
        return {k: getattr(self, k) for k in self.__slots__}

    def short(self):
        p = self.parity[0].upper()
        s = "%d %d%s%d" % (self.baud, self.data_bits, p, self.stop_bits)
        if self.flow != "none":
            s += " " + self.flow
        return s


# --------------------------------------------------------------------------
# Port discovery
# --------------------------------------------------------------------------

def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


def _usb_info(devname):
    """Walk sysfs upward from the tty to find the USB device attributes."""
    info = {}
    dev = os.path.realpath("/sys/class/tty/%s/device" % devname)
    driver = os.path.basename(os.path.realpath(os.path.join(dev, "driver")))
    if driver and driver != "driver":
        info["driver"] = driver
    cur = dev
    for _ in range(6):
        if os.path.exists(os.path.join(cur, "idVendor")):
            info["vid"] = _read(os.path.join(cur, "idVendor"))
            info["pid"] = _read(os.path.join(cur, "idProduct"))
            info["manufacturer"] = _read(os.path.join(cur, "manufacturer"))
            info["product"] = _read(os.path.join(cur, "product"))
            info["serial"] = _read(os.path.join(cur, "serial"))
            info["usb_path"] = os.path.basename(cur)
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return {k: v for k, v in info.items() if v}


def _placeholder(name):
    """The 8250 driver makes ttyS0-ttyS31 on most PCs whether or not there is
    a UART behind them; those report type 0 ("unknown") in sysfs."""
    return bool(re.match(r"ttyS\d+$", name)) and _read("/sys/class/tty/%s/type" % name) == "0"


def _box_uses(name):
    """The box's own kernel console or a login prompt on this port."""
    if name in (_read("/sys/class/tty/console/active") or "").split():
        return True
    return os.path.isdir("/sys/fs/cgroup/system.slice/system-serial\\x2dgetty.slice/serial-getty@%s.service" % name)


def _devices(globs):
    """Real device paths the globs allow, in order. A built-in ttyS with no
    hardware behind it is always left out; a wildcard also leaves out ports
    the box itself uses as its console. Name a port exactly to list it anyway."""
    out = []
    for pattern in globs:
        wild = any(c in pattern for c in "*?[")
        for dev in sorted(glob.glob(pattern)):
            real = os.path.realpath(dev)
            if real in out or not os.path.exists(real):
                continue
            name = os.path.basename(real)
            if _placeholder(name) or (wild and _box_uses(name)):
                continue
            out.append(real)
    return out


def _links(directory):
    """Map real device path -> symlink name for /dev/serial/by-*."""
    out = {}
    for link in glob.glob(os.path.join(directory, "*")):
        out.setdefault(os.path.realpath(link), os.path.basename(link))
    return out


def list_ports(globs, aliases=None):
    aliases = aliases or {}
    by_id = _links("/dev/serial/by-id")
    by_path = _links("/dev/serial/by-path")
    ports = []
    for real in _devices(globs):
        name = os.path.basename(real)
        entry = {
            "id": name,
            "device": real,
            "by_id": by_id.get(real),
            "by_path": by_path.get(real),
        }
        entry.update(_usb_info(name))
        if "vid" not in entry and re.match(r"tty(S|AMA)\d+$", name):
            entry["product"] = "Built-in serial port"
        entry["alias"] = (
            aliases.get(entry["by_id"] or "")
            or aliases.get(entry["by_path"] or "")
            or aliases.get(name)
        )
        ports.append(entry)
    return ports


def resolve_port(port_id, globs):
    """Return the real device path for a port id, or None if not allowed.

    Accepts a bare name (ttyUSB0), a /dev path, or a by-id / by-path name.
    Only devices matched by the configured globs can ever be opened.
    """
    if not port_id or "\x00" in port_id:
        return None
    candidates = [port_id]
    if not port_id.startswith("/"):
        candidates = [
            "/dev/" + port_id,
            "/dev/serial/by-id/" + port_id,
            "/dev/serial/by-path/" + port_id,
        ]
    allowed = _devices(globs)
    for c in candidates:
        if os.path.exists(c):
            real = os.path.realpath(c)
            if real in allowed:
                return real
    for real in allowed:  # the "id" that list_ports() hands out
        if os.path.basename(real) == port_id:
            return real
    return None


# --------------------------------------------------------------------------
# UUCP-style lock files (what minicom, screen, cu, picocom also honour)
# --------------------------------------------------------------------------

def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _lockfile_owner(path):
    try:
        with open(path) as f:
            pid = int(f.read().strip().split()[0])
    except (OSError, ValueError, IndexError):
        return None
    return pid if _pid_alive(pid) else None


def acquire_uucp_lock(device):
    """Create /run/lock/LCK..ttyUSB0. Returns lock path or None if lock dirs
    are not writable. Raises PortBusy if another live process holds it."""
    name = os.path.basename(device)
    for d in LOCK_DIRS:
        if not os.path.isdir(d):
            continue
        path = os.path.join(d, "LCK.." + name)
        owner = _lockfile_owner(path) if os.path.exists(path) else None
        if owner and owner != os.getpid():
            raise PortBusy("%s is locked by process %d (%s)" % (device, owner, path))
        try:
            if os.path.exists(path):
                os.unlink(path)  # stale
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
            os.write(fd, ("%10d\n" % os.getpid()).encode())
            os.close(fd)
            return path
        except OSError:
            continue  # not writable for us; flock + TIOCEXCL still protect us
    return None


def release_uucp_lock(path):
    if path and _lockfile_owner(path) == os.getpid():
        try:
            os.unlink(path)
        except OSError:
            pass


# --------------------------------------------------------------------------
# The port itself
# --------------------------------------------------------------------------

class SerialPort(object):
    def __init__(self, device, settings, use_uucp_locks=True):
        self.device = device
        self.settings = settings
        self.fd = None
        self._uucp = None
        self._use_uucp = use_uucp_locks

    def open(self):
        if self._use_uucp:
            self._uucp = acquire_uucp_lock(self.device)
        try:
            fd = os.open(self.device, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
        except OSError as e:
            release_uucp_lock(self._uucp)
            if e.errno == errno.EBUSY:
                raise PortBusy("%s is in use by another program" % self.device)
            raise SerialError("cannot open %s: %s" % (self.device, e.strerror))
        try:
            # Advisory lock: catches another copy of this server or tools
            # that use flock (picocom, newer screen, systemd tools).
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                raise PortBusy("%s is locked by another program" % self.device)
            # Kernel exclusive mode: further open() calls by non-root
            # processes fail with EBUSY while we hold the port.
            fcntl.ioctl(fd, TIOCEXCL)
            self.fd = fd
            self.apply(self.settings)
        except Exception:
            os.close(fd)
            self.fd = None
            release_uucp_lock(self._uucp)
            raise
        return self

    def apply(self, s):
        attrs = termios.tcgetattr(self.fd)
        iflag, oflag, cflag, lflag, ispeed, ospeed, cc = attrs
        # equivalent of cfmakeraw()
        iflag &= ~(termios.IGNBRK | termios.BRKINT | termios.PARMRK | termios.ISTRIP
                   | termios.INLCR | termios.IGNCR | termios.ICRNL | termios.IXON
                   | termios.IXOFF | termios.IXANY | termios.INPCK)
        oflag &= ~termios.OPOST
        lflag &= ~(termios.ECHO | termios.ECHONL | termios.ICANON | termios.ISIG | termios.IEXTEN)
        cflag &= ~(termios.CSIZE | termios.PARENB | termios.PARODD | CMSPAR
                   | termios.CSTOPB | CRTSCTS | termios.HUPCL)
        cflag |= termios.CREAD | termios.CLOCAL | DATA_BITS[s.data_bits]
        if s.parity != "none":
            cflag |= termios.PARENB
            if s.parity in ("odd", "mark"):
                cflag |= termios.PARODD
            if s.parity in ("mark", "space"):
                cflag |= CMSPAR
        if s.stop_bits == 2:
            cflag |= termios.CSTOPB
        if s.flow == "rtscts":
            cflag |= CRTSCTS
        elif s.flow == "xonxoff":
            iflag |= termios.IXON | termios.IXOFF
        cc = list(cc)
        cc[termios.VMIN] = 0
        cc[termios.VTIME] = 0
        speed = BAUD_CONST[s.baud]
        termios.tcsetattr(self.fd, termios.TCSANOW,
                          [iflag, oflag, cflag, lflag, speed, speed, cc])
        termios.tcflush(self.fd, termios.TCIOFLUSH)
        self.settings = s

    def read(self, n=4096):
        try:
            return os.read(self.fd, n)
        except BlockingIOError:
            return b""

    def write(self, data):
        """Write all of data; the fd is non-blocking so loop on EAGAIN."""
        view = memoryview(data)
        deadline = time.monotonic() + 5
        while view:
            try:
                n = os.write(self.fd, view)
                view = view[n:]
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise SerialError("write timed out (flow control stuck?)")
                time.sleep(0.005)

    def send_break(self, ms=300):
        """Hold the line in BREAK for ms milliseconds (blocking; run in executor)."""
        ms = max(50, min(int(ms), 5000))
        fcntl.ioctl(self.fd, TIOCSBRK)
        try:
            time.sleep(ms / 1000.0)
        finally:
            fcntl.ioctl(self.fd, TIOCCBRK)

    def set_lines(self, dtr=None, rts=None):
        for flag, val in ((TIOCM_DTR, dtr), (TIOCM_RTS, rts)):
            if val is None:
                continue
            fcntl.ioctl(self.fd, TIOCMBIS if val else TIOCMBIC, struct.pack("I", flag))

    def get_lines(self):
        buf = fcntl.ioctl(self.fd, TIOCMGET, struct.pack("I", 0))
        bits = struct.unpack("I", buf)[0]
        return {"dtr": bool(bits & TIOCM_DTR), "rts": bool(bits & TIOCM_RTS)}

    def close(self):
        if self.fd is not None:
            try:
                fcntl.ioctl(self.fd, TIOCNXCL)
            except OSError:
                pass
            try:
                os.close(self.fd)
            except OSError:
                pass
            self.fd = None
        release_uucp_lock(self._uucp)
        self._uucp = None
