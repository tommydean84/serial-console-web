"""Ethernet ports helper: set up a spare Ethernet port for reaching BMCs.

Uses NetworkManager (nmcli) through a polkit rule that lets the service user
manage connections, so the backend itself stays unprivileged. Each managed
port gets its own NM profile called "webconsole-<iface>". The port carrying
the default route (how people reach this box) is never touched.
"""

import asyncio
import ipaddress
import json
import os
import shutil
import socket
import time

PROFILE_PREFIX = "webconsole-"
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
    return {r.get("dev") for r in await _ip_json("route", "show", "default") if r.get("dev")}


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


async def _nm_profile(name):
    rc, out, _ = await run("nmcli", "-t", "-f", "ipv4.method,ipv4.addresses", "connection", "show",
                           PROFILE_PREFIX + name)
    if rc != 0:
        return None
    info = {}
    for line in out.splitlines():
        k, _, v = line.partition(":")
        info[k] = v
    return info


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


async def list_ifaces(allowed=None):
    ups = await uplinks()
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
            "mode": None,
            "connection": None,
        }
        if have_nm:
            dev = await _nm_device(name)
            info["connection"] = dev.get("GENERAL.CONNECTION") or None
            prof = await _nm_profile(name)
            if prof and info["connection"] == PROFILE_PREFIX + name:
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


async def configure(name, mode, addresses=None, allowed=None):
    if not shutil.which("nmcli"):
        raise NetError("NetworkManager (nmcli) is not installed on this box")
    if name not in physical_ifaces() or (allowed and name not in allowed):
        raise NetError("unknown or disallowed interface: %s" % name)
    if name in await uplinks():
        raise NetError("%s carries the default route (it's how you reach this box), so it is left alone" % name)
    if mode not in MODES:
        raise NetError("mode must be one of: " + ", ".join(MODES))
    prof = PROFILE_PREFIX + name
    await run("nmcli", "connection", "delete", prof)
    if mode == "off":
        await run("nmcli", "device", "disconnect", name)
        return "Turned off %s" % name
    args = ["nmcli", "connection", "add", "type", "ethernet", "ifname", name, "con-name", prof,
            "connection.autoconnect", "yes", "connection.autoconnect-priority", "100",
            "ipv6.method", "disabled"]
    if mode == "dhcp-server":
        args += ["ipv4.method", "shared", "ipv4.addresses", _check_addresses(addresses or "192.168.100.1/24", single=True)]
    elif mode == "static":
        args += ["ipv4.method", "manual", "ipv4.addresses", _check_addresses(addresses),
                 "ipv4.never-default", "yes"]
    else:
        args += ["ipv4.method", "auto", "ipv4.never-default", "yes", "ipv4.ignore-auto-dns", "yes"]
    rc, out, err = await run(*args)
    if rc != 0:
        raise NetError((err or out).strip() or "nmcli failed")
    rc, out, err = await run("nmcli", "connection", "up", prof, timeout=40)
    if rc != 0:
        msg = (err or out).strip()
        if "carrier" in msg.lower() or "no suitable device" in msg.lower():
            return "Saved. %s has no link yet; it will come up when a cable is plugged in." % name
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
