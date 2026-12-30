"""Network scanner: finds devices on one subnet and what they answer on.

On demand only: a scan runs once when someone presses Scan (or Re-check for
one host) and nothing runs in the background. No root and no nmap:

* TCP connect to a short port list (an answer or a refusal both mean the
  host is up)
* UDP 623: IPMI/RMCP presence ping (BMCs)
* UDP 67: DHCPINFORM, answered by DHCP servers
* UDP 137: NetBIOS name query (Windows, Samba, some appliances)
* then the ARP table for MACs, the MAC prefix for the vendor, reverse DNS
  and DHCP leases for host names

Probes are rate limited, subnets are capped at /22, and only one scan runs
at a time.
"""

import asyncio
import ipaddress
import json
import os
import random
import re
import secrets
import socket
import struct
import time

from . import netctl

TCP_PORTS = [22, 23, 80, 443, 2200, 3389, 5900, 8080, 8443]
UDP_NAMES = {623: "IPMI", 67: "DHCP server", 137: "NetBIOS"}
MAX_PREFIX = 22          # biggest subnet: /22 = 1022 hosts
RATE = 400               # TCP connection attempts started per second
CONNECT_TIMEOUT = 1.2
UDP_WAIT = 2.5           # seconds to listen after the last UDP probe

RMCP_PING = bytes([0x06, 0x00, 0xFF, 0x06, 0x00, 0x00, 0x11, 0xBE, 0x80, 0x00, 0x00, 0x00])
NBSTAT = b"\x00\x00\x00\x01\x00\x00\x00\x00" + b"\x20" + b"CK" + b"AA" * 15 + b"\x00" + b"\x00\x21\x00\x01"


class ScanError(Exception):
    pass


# ---------------------------------------------------------------- MAC vendors
OUI_FILES = ("/usr/share/ieee-data/oui.txt", "/usr/share/hwdata/oui.txt",
             "/usr/share/misc/oui.txt", "/usr/share/nmap/nmap-mac-prefixes", "/usr/share/wireshark/manuf")
# used when no vendor list is installed
OUI_BUILTIN = {
    "001EC9": "Dell", "002219": "Dell", "00219B": "Dell", "14187D": "Dell", "246E96": "Dell",
    "D4AE52": "Dell", "F8BC12": "Dell", "B083FE": "Dell", "509A4C": "Dell", "E4434B": "Dell",
    "3C2C30": "Dell", "6C2B59": "Dell", "98E743": "Dell", "C8F750": "Dell", "D09466": "Dell",
    "001B78": "HPE", "0017A4": "HPE", "9457A5": "HPE", "1402EC": "HPE", "3CA82A": "HPE",
    "08F1EA": "HPE", "B47AF1": "HPE", "5065F3": "HPE", "94188A": "HPE", "E83935": "HPE",
    "0025B5": "Cisco", "001B54": "Cisco", "00000C": "Cisco", "00E0F7": "Cisco",
    "0CC47A": "Supermicro", "002590": "Supermicro", "AC1F6B": "Supermicro", "3CECEF": "Supermicro",
    "08946F": "Lenovo", "7CD30A": "Lenovo", "E8A4C1": "Lenovo", "6CAE8B": "IBM", "40F2E9": "IBM",
    "000255": "IBM", "34409C": "IBM", "B8CA3A": "Dell", "000AF7": "Broadcom", "001B21": "Intel",
    "A0369F": "Intel", "3CFDFE": "Intel", "B8273B": "Raspberry Pi", "DCA632": "Raspberry Pi",
    "E45F01": "Raspberry Pi", "2CCF67": "Raspberry Pi",
}
_oui = None


def _load_oui():
    global _oui
    table = {}
    for path in OUI_FILES:
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                for line in f:
                    if "(hex)" in line:            # IEEE: "98-E7-43   (hex)\t\tDell Inc."
                        k, _, v = line.partition("(hex)")
                        table[k.strip().replace("-", "").upper()] = v.strip()
                    elif path.endswith("nmap-mac-prefixes") and len(line) > 7 and line[6] == " ":
                        table[line[:6].upper()] = line[7:].strip()
                    elif path.endswith("manuf") and line[:1] not in ("#", "\n") and len(line) > 9:
                        parts = line.rstrip("\n").split("\t")
                        if len(parts[0]) == 8:
                            table[parts[0].replace(":", "").upper()] = (parts[2] if len(parts) > 2 else parts[1]).strip()
            if table:
                break
        except OSError:
            continue
    _oui = table or dict(OUI_BUILTIN)


def vendor(mac):
    if not mac:
        return ""
    if _oui is None:
        _load_oui()
    h = mac.replace(":", "").replace("-", "").upper()
    if len(h) < 6:
        return ""
    if int(h[1], 16) & 2:
        return "(random MAC)"
    return _oui.get(h[:6], "")


# ---------------------------------------------------------------- UDP probes
def _nbstat_name(data):
    """First unique workstation name from a NetBIOS node status reply."""
    try:
        if len(data) < 57:
            return None
        n = data[56]
        for i in range(n):
            off = 57 + i * 18
            raw = data[off:off + 15]
            suffix = data[off + 15]
            flags = struct.unpack(">H", data[off + 16:off + 18])[0]
            if suffix == 0x00 and not flags & 0x8000:
                return raw.decode("ascii", "replace").strip()
        return None
    except (IndexError, struct.error):
        return None


def _dhcp_inform(src_ip, mac, xid):
    chaddr = bytes.fromhex((mac or "00:00:00:00:00:00").replace(":", ""))[:6].ljust(16, b"\0")
    pkt = struct.pack(">BBBBIHH4s4s4s4s", 1, 1, 6, 0, xid, 0, 0, socket.inet_aton(src_ip),
                      b"\0" * 4, b"\0" * 4, b"\0" * 4)
    pkt += chaddr + b"\0" * 192 + b"\x63\x82\x53\x63"
    pkt += b"\x35\x01\x08" + b"\x37\x03\x01\x03\x06" + b"\xff"
    return pkt


class _UDP(asyncio.DatagramProtocol):
    def __init__(self, on_reply):
        self.on_reply = on_reply

    def datagram_received(self, data, addr):
        self.on_reply(data, addr)

    def error_received(self, exc):
        pass


# ---------------------------------------------------------------- scan
class Scan(object):
    def __init__(self, cidr, user, iface=None, single=False):
        self.id = secrets.token_hex(6)
        self.cidr = cidr
        self.iface = iface
        self.user = user
        self.single = single
        self.started = time.time()
        self.ended = None
        self.state = "running"
        self.error = None
        self.total = 0
        self.done = 0
        self.hosts = {}           # ip -> info
        self.notes = []
        self.task = None

    def host(self, ip):
        h = self.hosts.get(ip)
        if h is None:
            h = self.hosts[ip] = {"ip": ip, "ports": [], "udp": [], "up": False, "mac": "", "vendor": "",
                                  "hostname": "", "netbios": ""}
        return h

    def summary(self):
        hosts = sorted((h for h in self.hosts.values() if h["up"]),
                       key=lambda h: tuple(int(x) for x in h["ip"].split(".")))
        return {"id": self.id, "cidr": self.cidr, "iface": self.iface, "user": self.user, "state": self.state,
                "error": self.error, "started": self.started, "ended": self.ended, "total": self.total,
                "done": self.done, "hosts": hosts, "notes": self.notes}


MAX_ADDRESSES = 2 ** (32 - MAX_PREFIX) - 2


def parse_target(text):
    """What to scan, from what someone typed: subnets (10.0.0.0/24), single
    addresses, and ranges (10.0.0.5-10.0.0.50, or 10.0.0.5-50 for the last
    number), separated by commas or spaces. Returns (label, [addresses])."""
    parts = [p.strip() for p in re.split(r"[,\s]+", str(text or "")) if p.strip()]
    if not parts:
        raise ScanError("Enter a subnet (192.168.0.0/24), a range (192.168.0.10-50) or an address")
    out, seen = [], set()

    def v4(value):
        try:
            a = ipaddress.ip_address(value)
        except ValueError:
            raise ScanError("%s isn't an IPv4 address" % value)
        if a.version != 4:
            raise ScanError("Only IPv4 can be scanned")
        return a

    for p in parts:
        if "-" in p:
            a, b = p.split("-", 1)
            first = v4(a)
            last = v4(b) if "." in b else v4(a.rsplit(".", 1)[0] + "." + b)
            if last < first:
                raise ScanError("The range %s goes backwards" % p)
            if int(last) - int(first) + 1 > MAX_ADDRESSES:
                raise ScanError("The range %s is too big: up to %d addresses" % (p, MAX_ADDRESSES))
            addrs = [ipaddress.IPv4Address(i) for i in range(int(first), int(last) + 1)]
        elif "/" in p:
            try:
                net = ipaddress.ip_network(p, strict=False)
            except ValueError:
                raise ScanError("%s isn't a subnet like 192.168.0.0/24" % p)
            if net.version != 4:
                raise ScanError("Only IPv4 can be scanned")
            if net.prefixlen < MAX_PREFIX:
                raise ScanError("%s is too big to scan here: /%d is the largest (up to %d addresses)" % (
                    p, MAX_PREFIX, MAX_ADDRESSES))
            addrs = list(net.hosts()) if net.num_addresses > 2 else list(net)
        else:
            addrs = [v4(p)]
        for a in addrs:
            if a.is_loopback or a.is_multicast or a.is_unspecified:
                raise ScanError("%s can't be scanned" % a)
            if a not in seen:
                seen.add(a)
                out.append(a)
        if len(out) > MAX_ADDRESSES:
            raise ScanError("That's too many addresses: up to %d in one scan" % MAX_ADDRESSES)
    return ", ".join(parts), out


async def subnets(allowed=None):
    """The subnets on this box's ports, marked LAN (uplink, or not a spare
    port this app may change) or spare."""
    ups = await netctl.uplinks()
    phys = set(netctl.physical_ifaces())
    out = []
    for e in await netctl._ip_json("addr", "show"):
        name = e.get("ifname")
        if not name or name == "lo" or name not in phys:
            continue
        for a in e.get("addr_info", []):
            if a.get("family") != "inet":
                continue
            net = ipaddress.ip_network("%s/%s" % (a["local"], a["prefixlen"]), strict=False)
            scan_net = net if net.prefixlen >= MAX_PREFIX else ipaddress.ip_network("%s/24" % a["local"], strict=False)
            spare = name not in ups and (not allowed or name in allowed)
            out.append({"iface": name, "address": a["local"], "subnet": str(net), "scan": str(scan_net),
                        "lan": not spare})
    return out


async def is_lan(addrs, allowed=None):
    """A scan counts as a LAN scan unless every address is inside a spare
    port's subnet."""
    spare = [ipaddress.ip_network(s["subnet"]) for s in await subnets(allowed) if not s["lan"]]
    return not all(any(a in n for n in spare) for a in addrs)


async def run(scan, addrs, own_ips):
    targets = [str(a) for a in addrs if str(a) not in own_ips]
    scan.total = len(targets) * len(TCP_PORTS)
    try:
        await asyncio.gather(_udp_probes(scan, targets), _tcp_probes(scan, targets))
        await asyncio.sleep(0.3)
        await _fill_details(scan, targets)
        scan.state = "done"
    except asyncio.CancelledError:
        scan.state = "cancelled"
    except Exception as e:  # report instead of dying silently
        scan.state = "failed"
        scan.error = str(e)
    scan.ended = time.time()
    scan.done = scan.total


async def _tcp_probes(scan, targets):
    sem = asyncio.Semaphore(256)

    async def one(ip, port):
        async with sem:
            try:
                _, w = await asyncio.wait_for(asyncio.open_connection(ip, port), CONNECT_TIMEOUT)
                w.close()
                h = scan.host(ip)
                h["up"] = True
                h["ports"].append(port)
            except ConnectionRefusedError:
                scan.host(ip)["up"] = True   # it answered with a reset: there's a host
            except (OSError, asyncio.TimeoutError):
                pass
            finally:
                scan.done += 1

    tasks = []
    n = 0
    for ip in targets:
        for port in TCP_PORTS:
            tasks.append(asyncio.ensure_future(one(ip, port)))
            n += 1
            if n % 20 == 0:
                await asyncio.sleep(20.0 / RATE)
    await asyncio.gather(*tasks)
    for h in scan.hosts.values():
        h["ports"].sort()


async def _udp_probes(scan, targets):
    loop = asyncio.get_event_loop()
    xid = random.getrandbits(32)

    def mark(ip, what, extra=None):
        h = scan.host(ip)
        h["up"] = True
        if what not in h["udp"]:
            h["udp"].append(what)
        if extra:
            h.update(extra)

    def on_rmcp(data, addr):
        if len(data) >= 9 and data[0] == 0x06 and data[8] == 0x40:
            mark(addr[0], 623)

    def on_nb(data, addr):
        name = _nbstat_name(data)
        if name:
            mark(addr[0], 137, {"netbios": name})

    def on_dhcp(data, addr):
        if len(data) >= 240 and data[0] == 2 and struct.unpack(">I", data[4:8])[0] == xid:
            mark(addr[0], 67)

    transports = []
    rmcp, _ = await loop.create_datagram_endpoint(lambda: _UDP(on_rmcp), local_addr=("0.0.0.0", 0))
    nb, _ = await loop.create_datagram_endpoint(lambda: _UDP(on_nb), local_addr=("0.0.0.0", 0))
    transports += [rmcp, nb]
    # DHCP servers answer to port 68 on the address we name, so bind there.
    dhcp = None
    src_ip, mac = await _source_for(targets[0]) if targets else (None, None)
    if src_ip:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            s.bind((src_ip, 68))
            dhcp, _ = await loop.create_datagram_endpoint(lambda: _UDP(on_dhcp), sock=s)
            transports.append(dhcp)
        except OSError as e:
            scan.notes.append("DHCP server check skipped: can't use UDP port 68 (%s)" % (e.strerror or e))
    inform = _dhcp_inform(src_ip, mac, xid) if dhcp else None
    try:
        for i, ip in enumerate(targets):
            for t, pkt, port in ((rmcp, RMCP_PING, 623), (nb, NBSTAT, 137), (dhcp, inform, 67)):
                if t is None:
                    continue
                try:
                    t.sendto(pkt, (ip, port))
                except OSError:
                    pass
            if i % 16 == 15:
                await asyncio.sleep(0.02)
        await asyncio.sleep(UDP_WAIT)
    finally:
        for t in transports:
            t.close()


async def _source_for(ip):
    for r in await netctl._ip_json("route", "get", ip):
        src, dev = r.get("prefsrc"), r.get("dev")
        if src and dev:
            return src, netctl._read("/sys/class/net/%s/address" % dev)
    return None, None


async def _fill_details(scan, targets):
    wanted = set(targets)
    # MACs: everything the probes made the box ARP for
    devs = set()
    firsts = {}
    for ip in targets:  # one route lookup per /24 is enough
        firsts.setdefault(ip.rsplit(".", 1)[0], ip)
    for ip in list(firsts.values())[:8]:
        for r in await netctl._ip_json("route", "get", ip):
            if r.get("dev") and not r.get("gateway"):
                devs.add(r["dev"])
    for dev in devs:
        for n in await netctl._ip_json("neigh", "show", "dev", dev):
            ip, mac = n.get("dst"), n.get("lladdr")
            states = n.get("state", [])
            if ip in wanted and mac and "FAILED" not in states and "INCOMPLETE" not in states:
                h = scan.host(ip)
                h["up"] = True
                h["mac"] = mac
                h["vendor"] = vendor(mac)
        for lease in netctl.leases(dev):
            h = scan.hosts.get(lease["ip"])
            if h and lease.get("hostname"):
                h["hostname"] = lease["hostname"]
    # reverse DNS for the hosts that are up
    loop = asyncio.get_event_loop()
    sem = asyncio.Semaphore(32)

    async def rdns(h):
        async with sem:
            try:
                name, _ = await asyncio.wait_for(loop.getnameinfo((h["ip"], 0), socket.NI_NAMEREQD), 1.5)
                if name and not h["hostname"]:
                    h["hostname"] = name
            except (OSError, asyncio.TimeoutError, socket.gaierror):
                pass
    await asyncio.gather(*(rdns(h) for h in scan.hosts.values() if h["up"]))
    for h in scan.hosts.values():
        h["udp"].sort()


class Scanner(object):
    """Holds the current or last scan; one scan at a time for the whole box."""

    def __init__(self):
        self.current = None

    def running(self):
        return self.current is not None and self.current.state == "running"

    async def start(self, cidr, user, allowed=None, iface=None):
        if self.running():
            raise ScanError("A scan is already running (started by %s)" % self.current.user)
        label, addrs = parse_target(cidr)
        own = set()
        for e in await netctl._ip_json("addr", "show"):
            for a in e.get("addr_info", []):
                own.add(a.get("local"))
        scan = Scan(label, user, iface)
        self.current = scan
        scan.task = asyncio.ensure_future(run(scan, addrs, own))
        return scan

    async def recheck(self, ip, user):
        """Probe one host again and update it in the last scan's results."""
        if self.running():
            raise ScanError("A scan is running; wait for it to finish")
        label, addrs = parse_target(ip)
        if len(addrs) != 1:
            raise ScanError("Re-check takes one address")
        one = Scan(label, user)
        await run(one, addrs, set())
        last = self.current
        ip = str(addrs[0])
        if last is not None:
            if ip in one.hosts and one.hosts[ip]["up"]:
                old = last.hosts.get(ip, {})
                new = one.hosts[ip]
                for k in ("mac", "vendor", "hostname", "netbios"):
                    if not new.get(k) and old.get(k):
                        new[k] = old[k]
                new["rechecked"] = time.time()
                new.pop("noanswer", None)
                last.hosts[ip] = new
            elif ip in last.hosts:
                last.hosts[ip]["noanswer"] = time.time()
        return one.hosts.get(ip)

    def cancel(self):
        if self.running() and self.current.task:
            self.current.task.cancel()


class SavedScans(object):
    """Saved scan settings (name, what to scan, notes), shared by everyone,
    in scans.json. Same rule as saved connections: console users can't
    change or delete the ones an administrator saved."""

    def __init__(self, path):
        self.path = path
        self.items = {}
        try:
            with open(path) as f:
                for s in json.load(f).get("scans", []):
                    if isinstance(s, dict) and s.get("id"):
                        self.items[s["id"]] = s
        except (OSError, ValueError):
            pass

    def _write(self):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"scans": list(self.items.values())}, f, indent=1)
        os.replace(tmp, self.path)

    def list(self):
        return sorted(self.items.values(), key=lambda s: s["name"].lower())

    def upsert(self, data, sid=None, owner=None, owner_admin=False):
        name = " ".join(str(data.get("name") or "").split())[:80]
        if not name:
            raise ScanError("Give the scan a name")
        label, _ = parse_target(data.get("target"))
        notes = str(data.get("notes") or "").strip()[:500]
        old = self.items.get(sid) if sid else None
        s = dict(old) if old else {"id": secrets.token_hex(4), "owner": owner, "owner_admin": bool(owner_admin),
                                   "created": time.time()}
        s.update(name=name, target=label, notes=notes)
        self.items[s["id"]] = s
        self._write()
        return s

    def delete(self, sid):
        if self.items.pop(sid, None) is not None:
            self._write()
