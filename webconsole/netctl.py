"""Network Connections helper: set up a spare Ethernet port for reaching BMCs.

Uses NetworkManager (nmcli) through a polkit rule that lets the service user
manage connections, so the backend itself stays unprivileged. Each managed
port gets its own NM profile, tied to the adapter's MAC address rather than
its name (so settings stay with a USB Ethernet adapter even if eth1/eth2 swap
names after a reboot) and called "webconsole-<mac without colons>". Profiles
from before 0.4.12 are called "webconsole-<iface>" and are still recognised.

Safeguards, so the page can't cut people off or disturb the LAN:
  * the port carrying the default route is never touched;
  * nor is any port that a logged-in user's browser reaches this box through
    (found with "ip route get <their address>");
  * a static or DHCP-server address may not overlap a subnet that is already
    on another port;
  * before DHCP server mode, the port is briefly tried as a DHCP client; if a
    DHCP server answers, the port is on a real network and the change is refused.
"""

import asyncio
import ipaddress
import json
import os
import shutil
import socket
import time

PROFILE_PREFIX = "webconsole-"
PROBE_PREFIX = "webconsole-probe-"
PROBE_SECONDS = 8
MODES = ("dhcp-server", "static", "dhcp-client", "off")
RMCP_PING = bytes([0x06, 0x00, 0xFF, 0x06, 0x00, 0x00, 0x11, 0xBE, 0x80, 0x57, 0x00, 0x00])


class NetError(Exception):
    pass


async def run(*argv, timeout=20):
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    except OSError as e:
        return 127, "", str(e)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "", "timed out"
    return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return None


async def _ip_json(*args):
    rc, out, _ = await run("ip", "-j", *args)
    if rc != 0:
        return []
    try:
        return json.loads(out or "[]")
    except ValueError:
        return []


async def uplinks():
    """Ports with a default route. A route on a port with no cable ("linkdown",
    e.g. a static IP with a gateway waiting for a cable) carries nothing, so
    that port isn't how anyone reaches the box."""
    return {r.get("dev") for r in await _ip_json("route", "show", "default")
            if r.get("dev") and "linkdown" not in (r.get("flags") or [])}


async def route_dev(ip):
    """The port this box would use to reach ip, or None for local addresses."""
    ip = str(ip or "")
    if ip.startswith("::ffff:"):
        ip = ip[7:]
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return None
    if addr.is_loopback:
        return None
    for r in await _ip_json("route", "get", str(addr)):
        dev = r.get("dev")
        if dev and dev != "lo" and "local" not in (r.get("type") or ""):
            return dev
    return None


async def in_use(clients):
    """clients: [(user, ip, is_me)] -> {iface: ["you (bob, 10.0.0.5)", ...]}"""
    out = {}
    cache = {}
    for user, ip, me in clients:
        if ip not in cache:
            cache[ip] = await route_dev(ip)
        dev = cache[ip]
        if not dev:
            continue
        label = ("you (%s, %s)" if me else "%s (%s)") % (user, ip)
        if label not in out.setdefault(dev, []):
            out[dev].insert(0, label) if me else out[dev].append(label)
    return out


async def routed_clients(clients):
    """Labels of the clients ([(user, ip, is_me)]) this box reaches through a
    router (a gateway), not on a directly connected subnet."""
    out = []
    for user, ip, me in clients:
        ip = str(ip or "")
        if ip.startswith("::ffff:"):
            ip = ip[7:]
        try:
            if ipaddress.ip_address(ip).is_loopback:
                continue
        except ValueError:
            continue
        for r in await _ip_json("route", "get", ip):
            if r.get("gateway"):
                out.append(("you (%s, %s)" if me else "%s (%s)") % (user, ip))
            break
    return out


async def _subnets_elsewhere(name):
    """[(network, iface)] for every IPv4 subnet configured on or routed to a
    port other than name."""
    found = []
    for r in await _ip_json("-4", "route", "show"):
        dst, dev = r.get("dst"), r.get("dev")
        if not dst or dst == "default" or not dev or dev == name:
            continue
        try:
            found.append((ipaddress.IPv4Network(dst, strict=False), dev))
        except ValueError:
            pass
    for entry in await _ip_json("-4", "addr", "show"):
        dev = entry.get("ifname")
        if not dev or dev == name or dev == "lo":
            continue
        for a in entry.get("addr_info", []):
            if a.get("family") == "inet":
                found.append((ipaddress.IPv4Network("%s/%s" % (a["local"], a["prefixlen"]), strict=False), dev))
    return found


async def check_overlap(name, addresses):
    taken = await _subnets_elsewhere(name)
    for item in addresses.split(","):
        net = ipaddress.IPv4Interface(item).network
        for other, dev in taken:
            if net.overlaps(other):
                raise NetError("%s overlaps %s, which is already on %s. Pick a subnet that isn't used "
                               "anywhere else on this box, e.g. %s" % (item, other, dev, _suggest(taken)))


def _suggest(taken):
    for third in (100, 200, 250, 77):
        cand = ipaddress.IPv4Network("192.168.%d.0/24" % third)
        if not any(cand.overlaps(o) for o, _ in taken):
            return "192.168.%d.1/24" % third
    return "10.254.254.1/24"


async def add_profile(name, conname, *settings):
    """nmcli connection add, bound to the port's MAC address. Older nmcli
    insists on an interface name; "*" means "any interface" there."""
    mac = mac_of(name)
    if not mac:
        return await run("nmcli", "connection", "add", "type", "ethernet", "ifname", name,
                         "con-name", conname, *settings)
    base = ("nmcli", "connection", "add", "type", "ethernet", "con-name", conname,
            "ethernet.mac-address", mac)
    rc, out, err = await run(*(base + settings))
    if rc != 0 and "ifname" in (err + out).lower():
        rc, out, err = await run(*(base[:5] + ("ifname", "*") + base[5:] + settings))
    return rc, out, err


async def dhcp_server_on(name):
    """Try the port as a DHCP client for a few seconds. Returns the address
    offered if some DHCP server answered, else None."""
    prof = PROBE_PREFIX + name
    await run("nmcli", "connection", "delete", prof)
    rc, out, err = await add_profile(name, prof, "connection.autoconnect", "no",
                             "ipv4.method", "auto", "ipv4.may-fail", "no",
                             "ipv4.dhcp-timeout", str(PROBE_SECONDS),
                             "ipv4.never-default", "yes", "ipv4.ignore-auto-dns", "yes",
                             "ipv6.method", "disabled")
    if rc != 0:
        raise NetError("couldn't check the port for another DHCP server: " + ((err or out).strip() or "nmcli failed"))
    try:
        rc, _, _ = await run("nmcli", "--wait", str(PROBE_SECONDS + 7), "connection", "up", prof, "ifname", name,
                             timeout=PROBE_SECONDS + 12)
        if rc != 0:
            return None
        for entry in await _ip_json("-4", "addr", "show", "dev", name):
            for a in entry.get("addr_info", []):
                if a.get("family") == "inet":
                    return "%s/%s" % (a["local"], a["prefixlen"])
        return "an address"
    finally:
        await run("nmcli", "connection", "delete", prof)


def physical_ifaces():
    out = []
    for name in sorted(os.listdir("/sys/class/net")):
        base = "/sys/class/net/" + name
        if name == "lo" or not os.path.exists(base + "/device"):
            continue
        if _read(base + "/type") != "1":  # Ethernet-like only
            continue
        out.append(name)
    return out


async def _nm_device(name):
    rc, out, _ = await run("nmcli", "-t", "-f", "GENERAL.STATE,GENERAL.CONNECTION", "device", "show", name)
    info = {}
    if rc == 0:
        for line in out.splitlines():
            k, _, v = line.partition(":")
            info[k] = v
    return info


def mac_of(name):
    return (_read("/sys/class/net/%s/address" % name) or "").lower()


def profile_names(name):
    """Our profile for this port (by MAC) first, then the pre-0.4.12 name."""
    mac = mac_of(name).replace(":", "")
    return ([PROFILE_PREFIX + mac] if mac else []) + [PROFILE_PREFIX + name]


async def _nm_profile(conname):
    rc, out, _ = await run("nmcli", "-t", "-f", "ipv4.method,ipv4.addresses", "connection", "show",
                           conname)
    if rc != 0:
        return None
    info = {}
    for line in out.splitlines():
        k, _, v = line.partition(":")
        info[k] = v
    return info


_resolved = {}  # name -> (time, address or None)


async def _resolve(host):
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    hit = _resolved.get(host)
    if hit and time.monotonic() - hit[0] < 60:
        return hit[1]
    addr = None
    try:
        infos = await asyncio.wait_for(asyncio.get_event_loop().getaddrinfo(
            host, None, type=socket.SOCK_STREAM), 2)
        if infos:
            addr = ipaddress.ip_address(infos[0][4][0])
    except (OSError, asyncio.TimeoutError, ValueError):
        addr = None
    _resolved[host] = (time.monotonic(), addr)
    return addr


def _link_up(name):
    if _read("/sys/class/net/%s/carrier" % name) == "1":
        return True
    # virtual devices without a carrier file (bridges, VPNs)
    return _read("/sys/class/net/%s/operstate" % name) in ("up", "unknown") and \
        not os.path.exists("/sys/class/net/%s/device" % name)


async def _port_networks():
    """[(network, iface)] for every address on this box, plus the saved
    static/DHCP-server address of physical ports that are unplugged (their
    setting isn't active without a cable, but it's ready)."""
    nets = []
    have = set()
    for entry in await _ip_json("addr", "show"):
        name = entry.get("ifname")
        if not name or name == "lo":
            continue
        for a in entry.get("addr_info", []):
            if a.get("scope") == "host":
                continue
            try:
                net = ipaddress.ip_interface("%s/%s" % (a["local"], a["prefixlen"])).network
            except (KeyError, ValueError):
                continue
            if net.is_link_local:
                continue
            nets.append((net, name))
            have.add(name)
    if shutil.which("nmcli"):
        for name in physical_ifaces():
            if name in have or _link_up(name):
                continue
            for cand in profile_names(name):
                prof = await _nm_profile(cand)
                if not prof:
                    continue
                for item in (prof.get("ipv4.addresses") or "").split(","):
                    try:
                        nets.append((ipaddress.ip_interface(item.strip()).network, name))
                    except ValueError:
                        pass
                break
    return nets


async def reach(hosts):
    """Which port each host would be reached through.

    state "direct": a port has an address (or a saved setting, if unplugged)
                    on the host's subnet
          "routed": no port on its subnet; it would go through a gateway
          "none":   no route to it
          "unknown": the name doesn't resolve
    Also iface (the port) and link (cable plugged in / link up)."""
    nets = await _port_networks()
    out = {}
    for host in set(h for h in hosts if h):
        addr = await _resolve(host)
        if addr is None:
            out[host] = {"state": "unknown", "iface": None, "link": False}
            continue
        best = None
        for net, name in nets:
            if net.version == addr.version and addr in net and (best is None or net.prefixlen > best[0].prefixlen):
                best = (net, name)
        if best:
            out[host] = {"state": "direct", "iface": best[1], "subnet": str(best[0]),
                         "link": _link_up(best[1])}
            continue
        info = {"state": "none", "iface": None, "link": False}
        for r in await _ip_json("route", "get", str(addr)):
            dev = r.get("dev")
            if not dev or "unreachable" in (r.get("type") or ""):
                continue
            info = {"state": "routed" if r.get("gateway") else "direct", "iface": dev,
                    "gateway": r.get("gateway"), "link": _link_up(dev)}
            break
        out[host] = info
    return out


def leases(name):
    out = []
    for path in ("/var/lib/NetworkManager/dnsmasq-%s.leases" % name,
                 "/var/lib/misc/dnsmasq.leases"):
        try:
            with open(path) as f:
                for line in f:
                    p = line.split()
                    if len(p) >= 4:
                        out.append({"expires": int(p[0]) if p[0].isdigit() else 0, "mac": p[1],
                                    "ip": p[2], "hostname": "" if p[3] == "*" else p[3]})
            break
        except OSError:
            continue
    return out


async def neighbors(name):
    out = []
    for n in await _ip_json("neigh", "show", "dev", name):
        if n.get("dst") and n.get("lladdr") and "FAILED" not in n.get("state", []):
            if ":" in n["dst"]:
                continue  # skip IPv6 link-local chatter
            out.append({"ip": n["dst"], "mac": n["lladdr"], "state": ",".join(n.get("state", []))})
    return out


async def list_ifaces(allowed=None, clients=()):
    ups = await uplinks()
    users = await in_use(clients)
    have_nm = bool(shutil.which("nmcli"))
    result = []
    for name in physical_ifaces():
        if allowed and name not in allowed:
            continue
        base = "/sys/class/net/" + name
        addrs = []
        for entry in await _ip_json("addr", "show", "dev", name):
            for a in entry.get("addr_info", []):
                if a.get("family") == "inet":
                    addrs.append("%s/%s" % (a["local"], a["prefixlen"]))
        info = {
            "name": name,
            "mac": _read(base + "/address"),
            "carrier": _read(base + "/carrier") == "1",
            "speed": _read(base + "/speed"),
            "wireless": os.path.exists(base + "/wireless"),
            "addresses": addrs,
            "uplink": name in ups,
            "in_use": users.get(name, []),
            "mode": None,
            "connection": None,
        }
        if have_nm:
            dev = await _nm_device(name)
            info["connection"] = dev.get("GENERAL.CONNECTION") or None
            info["nm_managed"] = not (dev.get("GENERAL.STATE") or "").startswith("10 ")
            conn = info["connection"]
            ours = [conn] if conn and conn.startswith(PROFILE_PREFIX) and not conn.startswith(PROBE_PREFIX) else []
            if not conn:
                ours = profile_names(name)  # saved, waiting for a cable
            prof = None
            for cand in ours:
                prof = await _nm_profile(cand)
                if prof:
                    break
            if prof:
                method = prof.get("ipv4.method")
                info["mode"] = {"shared": "dhcp-server", "manual": "static", "auto": "dhcp-client"}.get(method, method)
                info["profile_addresses"] = prof.get("ipv4.addresses", "")
            elif info["connection"]:
                info["mode"] = "other"
            else:
                info["mode"] = "off"
        info["leases"] = leases(name) if info["mode"] == "dhcp-server" else []
        info["neighbors"] = await neighbors(name)
        result.append(info)
    return {"nmcli": have_nm, "interfaces": result}


def _check_addresses(text, single=False):
    items = [x.strip() for x in str(text or "").replace(";", ",").split(",") if x.strip()]
    if not items:
        raise NetError("enter an address like 192.168.0.1/24")
    if single and len(items) > 1:
        raise NetError("DHCP server mode takes one address")
    out = []
    for it in items:
        if "/" not in it:
            it += "/24"
        try:
            ifc = ipaddress.IPv4Interface(it)
        except ValueError:
            raise NetError("not a valid IPv4 address: %s" % it)
        if ifc.network.prefixlen < 8 or ifc.ip == ifc.network.network_address:
            raise NetError("use a host address, e.g. 192.168.0.1/24, not %s" % it)
        out.append(str(ifc))
    return ",".join(out)


async def configure(name, mode, addresses=None, allowed=None, clients=()):
    if not shutil.which("nmcli"):
        raise NetError("NetworkManager (nmcli) is not installed on this box")
    if name not in physical_ifaces() or (allowed and name not in allowed):
        raise NetError("unknown or disallowed interface: %s" % name)
    if name in await uplinks():
        raise NetError("%s carries the default route (it's how you reach this box), so it is left alone" % name)
    users = (await in_use(clients)).get(name)
    if users:
        raise NetError("%s is left alone because web sessions come in through it: %s. Changing it "
                       "would cut them off." % (name, ", ".join(users)))
    if mode not in MODES:
        raise NetError("mode must be one of: " + ", ".join(MODES))
    if mode == "dhcp-server":
        addresses = _check_addresses(addresses or "192.168.100.1/24", single=True)
    elif mode == "static":
        addresses = _check_addresses(addresses)
    if mode in ("dhcp-server", "static"):
        await check_overlap(name, addresses)
    names = profile_names(name)
    prof = names[0]
    for old in names:
        await run("nmcli", "connection", "delete", old)
    if mode == "off":
        await run("nmcli", "device", "disconnect", name)
        return "Turned off %s" % name
    unplugged = _read("/sys/class/net/%s/carrier" % name) != "1"
    if mode == "dhcp-server" and not unplugged:
        offered = await dhcp_server_on(name)
        if offered:
            await run("nmcli", "device", "disconnect", name)
            raise NetError("Refused: a DHCP server already answers on %s (it offered %s), so the port is on a "
                           "network that has one, probably the LAN. Serving DHCP there would hand out wrong "
                           "addresses to other machines. Use DHCP client mode, or plug the port straight "
                           "into the BMC. %s is left off." % (name, offered, name))
    args = ["connection.autoconnect", "yes", "connection.autoconnect-priority", "100",
            "ipv6.method", "disabled"]
    if mode == "dhcp-server":
        args += ["ipv4.method", "shared", "ipv4.addresses", addresses]
    elif mode == "static":
        args += ["ipv4.method", "manual", "ipv4.addresses", addresses,
                 "ipv4.never-default", "yes"]
    else:
        args += ["ipv4.method", "auto", "ipv4.never-default", "yes", "ipv4.ignore-auto-dns", "yes"]
    rc, out, err = await add_profile(name, prof, *args)
    if rc != 0:
        raise NetError((err or out).strip() or "nmcli failed")
    rc, out, err = await run("nmcli", "connection", "up", prof, "ifname", name, timeout=40)
    if rc != 0:
        msg = (err or out).strip()
        if "carrier" in msg.lower() or "no suitable device" in msg.lower():
            extra = (" Plug it only into a BMC or other device, never into the LAN: it would hand out "
                     "addresses there.") if mode == "dhcp-server" else ""
            return "Saved. %s has no link yet; it will come up when a cable is plugged in.%s" % (name, extra)
        raise NetError(msg or "could not bring the connection up")
    return "%s is now in %s mode" % (name, mode)


def _scan_blocking(sources, wait=2.5):
    """Send an RMCP/ASF presence ping (UDP 623) to every host on each source
    subnet. Anything that answers is a BMC. The pings also fill the ARP table."""
    found = {}
    socks = []
    for local, net in sources:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.bind((local, 0))
        except OSError:
            s.close()
            continue
        s.setblocking(False)
        socks.append(s)
        for host in net.hosts():
            if str(host) == local:
                continue
            try:
                s.sendto(RMCP_PING, (str(host), 623))
            except OSError:
                pass
            time.sleep(0.0005)
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline and socks:
        for s in socks:
            while True:
                try:
                    data, addr = s.recvfrom(512)
                except (BlockingIOError, OSError):
                    break
                if len(data) >= 9 and data[0] == 0x06 and data[8] == 0x40:
                    found[addr[0]] = True
        time.sleep(0.05)
    for s in socks:
        s.close()
    return sorted(found, key=lambda ip: tuple(int(x) for x in ip.split(".")))


async def scan(name, allowed=None):
    if name not in physical_ifaces() or (allowed and name not in allowed):
        raise NetError("unknown or disallowed interface: %s" % name)
    sources = []
    for entry in await _ip_json("addr", "show", "dev", name):
        for a in entry.get("addr_info", []):
            if a.get("family") == "inet":
                net = ipaddress.IPv4Network("%s/%s" % (a["local"], a["prefixlen"]), strict=False)
                if net.prefixlen < 22:
                    net = ipaddress.IPv4Network("%s/24" % a["local"], strict=False)
                sources.append((a["local"], net))
    if not sources:
        raise NetError("%s has no IPv4 address yet. Pick a mode first." % name)
    loop = asyncio.get_event_loop()
    bmcs = await loop.run_in_executor(None, _scan_blocking, sources)
    await asyncio.sleep(0.5)
    return {"bmcs": bmcs, "neighbors": await neighbors(name),
            "scanned": [str(n) for _, n in sources]}
