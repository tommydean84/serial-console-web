"""Network Connections for administrators: the box's own ports and saved
NetworkManager connections (profiles).

Spare ports keep the quick BMC modes in netctl.configure(), which anyone
logged in can use. This module is for the rest, and only for administrators:
listing, adding, editing, activating and deleting Ethernet profiles, and
changing the port that carries the uplink or someone's web session.

A change to a port someone reaches this box through is guarded: the old
settings are written down first, and unless the change is confirmed (from a
browser that can still reach the box, at its old or new address) within a few
minutes, the old settings are put back. So a typo in an address can't strand
the box.
"""

import asyncio
import ipaddress
import json
import logging
import os
import re
import shutil
import time

from . import netctl
from .netctl import NetError, run

log = logging.getLogger("webconsole.net")

MODES = {"dhcp-client": "auto", "static": "manual", "dhcp-server": "shared", "off": "disabled"}
METHOD_MODE = {v: k for k, v in MODES.items()}
METHOD_MODE["link-local"] = "link-local"
IPV6_MODES = ("auto", "dhcp", "manual", "ignore", "disabled", "link-local")

# What a guarded change may alter, so it can be put back exactly.
SNAP_KEYS = ("connection.id", "connection.interface-name", "connection.autoconnect",
             "connection.autoconnect-priority", "802-3-ethernet.mac-address",
             "ipv4.method", "ipv4.addresses", "ipv4.gateway", "ipv4.dns",
             "ipv4.never-default", "ipv4.ignore-auto-dns", "ipv6.method",
             "802-11-wireless.ssid", "802-11-wireless.hidden", "802-11-wireless-security.key-mgmt",
             "802-1x.eap", "802-1x.phase2-auth", "802-1x.identity")
SECRET_KEYS = ("802-11-wireless-security.psk", "802-1x.password")
# Left out when empty: setting these to nothing is refused or means "remove".
SKIP_BLANK = ("802-11-wireless", "802-1x")
SHOW_KEYS = ("connection.id", "connection.uuid", "connection.type", "connection.interface-name",
             "connection.autoconnect", "connection.autoconnect-priority",
             "802-3-ethernet.mac-address", "ipv4.method", "ipv4.addresses", "ipv4.gateway",
             "ipv4.dns", "ipv4.never-default", "ipv6.method",
             "802-11-wireless.ssid", "802-11-wireless.hidden", "802-11-wireless-security.key-mgmt",
             "802-11-wireless-security.psk", "802-1x.eap", "802-1x.identity", "802-1x.password",
             "GENERAL.DEVICES", "GENERAL.STATE")
WIFI_TYPES = ("802-11-wireless", "wifi")
ETH_TYPES = ("802-3-ethernet", "ethernet")
SECURITY = ("none", "wpa-psk", "sae", "wpa-eap")

CONFIRM_SECONDS = int(os.environ.get("WEBCONSOLE_NET_CONFIRM_SECONDS", "") or 180)

_SPLIT = re.compile(r"(?<!\\):")


def _wait_text():
    n = CONFIRM_SECONDS
    return "%d minutes" % (n // 60) if n >= 120 else "%d seconds" % n


def _unesc(v):
    return v.replace("\\:", ":").replace("\\\\", "\\")


def _blank(v):
    v = (v or "").strip()
    return "" if v in ("--", "<hidden>") else v


async def _nm(*args, timeout=30):
    rc, out, err = await run("nmcli", *args, timeout=timeout)
    if rc != 0:
        raise NetError((err or out).strip() or "nmcli failed")
    return out


async def disconnect(dev):
    """Take dev down. A port that isn't active (no cable, or off already) is fine."""
    rc, out, err = await run("nmcli", "device", "disconnect", dev)
    if rc != 0 and "not active" not in (err + out).lower():
        raise NetError((err or out).strip() or "couldn't turn %s off" % dev)


def have_nm():
    return bool(shutil.which("nmcli"))


async def _show(uuid, keys=SHOW_KEYS, secrets=False):
    rc, out, err = await run("nmcli", *(["--show-secrets"] if secrets else []), "-t", "-f", ",".join(k for k in keys if not k.startswith("GENERAL.")),
                             "connection", "show", uuid)
    if rc != 0:
        raise NetError((err or out).strip() or "no such connection")
    info = {}
    for line in out.splitlines():
        k, _, v = line.partition(":")
        info[k] = _unesc(v)
    if any(k.startswith("GENERAL.") for k in keys):
        rc, out, _ = await run("nmcli", "-t", "-f", "GENERAL.DEVICES,GENERAL.STATE", "connection", "show", uuid)
        if rc == 0:
            for line in out.splitlines():
                k, _, v = line.partition(":")
                info[k] = _unesc(v)
    return info


def _profile_view(info):
    method = _blank(info.get("ipv4.method"))
    wifi = info.get("connection.type") in WIFI_TYPES
    km = _blank(info.get("802-11-wireless-security.key-mgmt"))
    extra = {}
    if wifi:
        eap = _blank(info.get("802-1x.eap")).split(",")[0]
        extra = {
            "ssid": info.get("802-11-wireless.ssid", ""),
            "hidden": info.get("802-11-wireless.hidden") == "yes",
            "security": km if km in SECURITY else ("none" if not km else km),
            "eap": eap or "peap",
            "identity": _blank(info.get("802-1x.identity")),
            "has_password": bool(_blank(info.get("802-11-wireless-security.psk")) or
                                 _blank(info.get("802-1x.password")) or
                                 info.get("802-11-wireless-security.psk") == "<hidden>" or
                                 info.get("802-1x.password") == "<hidden>"),
        }
    v = {
        "type": "wifi" if wifi else "ethernet",
        "uuid": info.get("connection.uuid"),
        "name": info.get("connection.id"),
        "iface": _blank(info.get("connection.interface-name")),
        "mac": _blank(info.get("802-3-ethernet.mac-address")).lower(),
        "autoconnect": info.get("connection.autoconnect") == "yes",
        "priority": int(_blank(info.get("connection.autoconnect-priority")) or 0),
        "mode": METHOD_MODE.get(method, method or "other"),
        "addresses": ", ".join(a.strip() for a in _blank(info.get("ipv4.addresses")).split(",") if a.strip()),
        "gateway": _blank(info.get("ipv4.gateway")),
        "dns": ", ".join(a.strip() for a in _blank(info.get("ipv4.dns")).split(",") if a.strip()),
        "default_route": info.get("ipv4.never-default") != "yes",
        "ipv6": _blank(info.get("ipv6.method")) or "auto",
        "device": _blank(info.get("GENERAL.DEVICES")),
        "active": bool(_blank(info.get("GENERAL.DEVICES"))),
        "ours": (info.get("connection.id") or "").startswith(netctl.PROFILE_PREFIX),
    }
    v.update(extra)
    return v


async def list_profiles():
    """Every Ethernet and Wi-Fi profile, active ones first."""
    if not have_nm():
        return []
    rc, out, _ = await run("nmcli", "-t", "-f", "UUID,TYPE", "connection", "show")
    if rc != 0:
        return []
    out_list = []
    for line in out.splitlines():
        parts = _SPLIT.split(line)
        if len(parts) < 2 or parts[1] not in ETH_TYPES + WIFI_TYPES:
            continue
        try:
            p = _profile_view(await _show(parts[0]))
        except NetError:
            continue
        if p["name"].startswith(netctl.PROBE_PREFIX):
            continue
        out_list.append(p)
    out_list.sort(key=lambda p: (not p["active"], p["name"].lower()))
    return out_list


async def active_uuid(dev):
    rc, out, _ = await run("nmcli", "-t", "-f", "GENERAL.CONNECTION,GENERAL.STATE", "device", "show", dev)
    if rc != 0:
        return None
    name = state = ""
    for line in out.splitlines():
        k, _, v = line.partition(":")
        if k == "GENERAL.CONNECTION":
            name = _unesc(v)
        elif k == "GENERAL.STATE":
            state = v
    if not name or name == "--":
        return None
    rc, out, _ = await run("nmcli", "-t", "-f", "UUID,DEVICE", "connection", "show", "--active")
    for line in out.splitlines():
        parts = _SPLIT.split(line)
        if len(parts) >= 2 and _unesc(parts[1]) == dev:
            return parts[0]
    return None


# ---------------------------------------------------------------- validating input
def _addresses(text, need):
    items = [x.strip() for x in str(text or "").replace(";", ",").split(",") if x.strip()]
    if need and not items:
        raise NetError("Static IP needs at least one address, like 192.168.1.10/24")
    out = []
    for it in items:
        if "/" not in it:
            it += "/24"
        try:
            ifc = ipaddress.IPv4Interface(it)
        except ValueError:
            raise NetError("not a valid IPv4 address: %s" % it)
        if ifc.network.prefixlen < 8 or (ifc.network.prefixlen < 31 and ifc.ip == ifc.network.network_address):
            raise NetError("use a host address, e.g. 192.168.1.10/24, not %s" % it)
        out.append(str(ifc))
    return out


def _ip_list(text, what):
    out = []
    for it in str(text or "").replace(";", ",").replace(" ", ",").split(","):
        it = it.strip()
        if not it:
            continue
        try:
            out.append(str(ipaddress.IPv4Address(it)))
        except ValueError:
            raise NetError("not a valid %s address: %s" % (what, it))
    return out


def clean_fields(data, ifaces):
    """Profile settings from the page, checked. Returns a dict of plain values."""
    mode = data.get("mode")
    if mode not in MODES:
        raise NetError("Mode must be DHCP client, Static IP, DHCP server or Off")
    f = {"mode": mode}
    f["name"] = str(data.get("name") or "").strip()[:80]
    iface = str(data.get("iface") or "").strip()
    if iface and iface not in ifaces:
        raise NetError("unknown port: %s" % iface)
    f["iface"] = iface
    f["addresses"] = _addresses(data.get("addresses"), need=mode == "static") if mode in ("static", "dhcp-server") else []
    if mode == "dhcp-server":
        if not f["addresses"]:
            f["addresses"] = ["192.168.100.1/24"]
        if len(f["addresses"]) > 1:
            raise NetError("DHCP server mode takes one address")
    gws = _ip_list(data.get("gateway"), "gateway") if mode == "static" else []
    if len(gws) > 1:
        raise NetError("Enter one gateway")
    f["gateway"] = gws[0] if gws else ""
    if f["gateway"] and not any(ipaddress.IPv4Address(f["gateway"]) in ipaddress.IPv4Interface(a).network
                                for a in f["addresses"]):
        raise NetError("The gateway %s isn't on the subnet of any address you entered" % f["gateway"])
    f["dns"] = _ip_list(data.get("dns"), "DNS server") if mode in ("static", "dhcp-client") else []
    f["default_route"] = bool(data.get("default_route", True)) and mode in ("static", "dhcp-client")
    f["autoconnect"] = bool(data.get("autoconnect", True))
    ipv6 = str(data.get("ipv6") or "").strip()
    f["ipv6"] = ipv6 if ipv6 in IPV6_MODES else ""
    f["type"] = "wifi" if data.get("type") == "wifi" else "ethernet"
    if f["type"] == "wifi":
        if mode == "dhcp-server":
            raise NetError("DHCP server mode isn't available for Wi-Fi here")
        ssid = str(data.get("ssid") or "")
        if not ssid.strip() or len(ssid.encode("utf-8")) > 32:
            raise NetError("Enter the Wi-Fi network name (SSID), up to 32 characters")
        f["ssid"] = ssid
        f["hidden"] = bool(data.get("hidden"))
        sec = data.get("security") or "wpa-psk"
        if sec not in SECURITY:
            raise NetError("unknown Wi-Fi security: %s" % sec)
        f["security"] = sec
        f["password"] = str(data.get("password") or "")
        if sec in ("wpa-psk", "sae") and f["password"] and not 8 <= len(f["password"]) <= 63:
            raise NetError("A WPA password is 8 to 63 characters")
        f["eap"] = data.get("eap") if data.get("eap") in ("peap", "ttls") else "peap"
        f["identity"] = str(data.get("identity") or "").strip()
        if sec == "wpa-eap" and not f["identity"]:
            raise NetError("WPA-Enterprise needs a user name")
    return f


def nm_args(f):
    """nmcli setting/value pairs for clean_fields() output."""
    if f["mode"] == "off":
        # IPv4 off (NetworkManager wants no addresses or gateway with it);
        # DNS and the default-route flag are left as they were.
        return ["ipv4.method", "disabled", "ipv4.addresses", "", "ipv4.gateway", "", "connection.autoconnect", "yes" if f["autoconnect"] else "no"] + \
            (["ipv6.method", f["ipv6"]] if f.get("ipv6") else [])
    a = ["ipv4.method", MODES[f["mode"]],
         "ipv4.addresses", ",".join(f["addresses"]),
         "ipv4.gateway", f["gateway"],
         "ipv4.dns", ",".join(f["dns"]),
         "ipv4.ignore-auto-dns", "yes" if f["dns"] and f["mode"] == "dhcp-client" else "no",
         "ipv4.never-default", "no" if f["default_route"] else "yes",
         "connection.autoconnect", "yes" if f["autoconnect"] else "no"]
    if f.get("ipv6"):
        a += ["ipv6.method", f["ipv6"]]
    return a


def wifi_args(f, new):
    """nmcli setting/value pairs for a Wi-Fi profile's network and security.
    A password left empty keeps the saved one (on a change)."""
    a = ["802-11-wireless.ssid", f["ssid"], "802-11-wireless.hidden", "yes" if f["hidden"] else "no"]
    sec = f["security"]
    if sec == "none":
        return a
    a += ["802-11-wireless-security.key-mgmt", sec]
    if sec in ("wpa-psk", "sae"):
        if f["password"]:
            a += ["802-11-wireless-security.psk", f["password"]]
        elif new:
            raise NetError("Enter the Wi-Fi password")
    else:
        a += ["802-1x.eap", f["eap"], "802-1x.phase2-auth", "mschapv2", "802-1x.identity", f["identity"]]
        if f["password"]:
            a += ["802-1x.password", f["password"]]
        elif new:
            raise NetError("Enter the WPA-Enterprise password")
    return a


async def wifi_networks(dev):
    """Wi-Fi networks in range of dev: [{ssid, signal, security}], strongest first."""
    rc, out, _ = await run("nmcli", "radio", "wifi")
    if rc == 0 and out.strip() == "disabled":
        raise NetError("Wi-Fi is switched off on this box (turn it on with: nmcli radio wifi on)")
    rc, out, err = await run("nmcli", "-t", "-f", "SSID,SIGNAL,SECURITY", "device", "wifi", "list",
                             "ifname", dev, "--rescan", "auto", timeout=25)
    if rc != 0:
        raise NetError((err or out).strip() or "couldn't list Wi-Fi networks")
    best = {}
    for line in out.splitlines():
        parts = _SPLIT.split(line)
        if len(parts) < 3:
            continue
        ssid = _unesc(parts[0])
        if not ssid:
            continue
        sig = int(parts[1]) if parts[1].isdigit() else 0
        if ssid not in best or best[ssid]["signal"] < sig:
            best[ssid] = {"ssid": ssid, "signal": sig, "security": _unesc(parts[2])}
    return sorted(best.values(), key=lambda n: -n["signal"])


async def saved_for_port(dev, mac):
    """The saved connection a port would use when no connection is active on
    it: our quick-setting profile first, then one tied to its name or MAC."""
    profs = await list_profiles()
    for n in netctl.profile_names(dev):
        for p in profs:
            if p["name"] == n:
                return p
    mine = [p for p in profs if p["iface"] == dev or (mac and p["mac"] == mac.lower())]
    mine.sort(key=lambda p: not p["autoconnect"])
    return mine[0] if mine else None


# ---------------------------------------------------------------- guarded changes
class Pending(object):
    """A change to a port people reach this box through, waiting to be kept."""

    def __init__(self, dev, user, ip, summary, snapshot, created, seconds, new_url=None):
        self.id = "%x" % int(time.time() * 1000)
        self.dev, self.user, self.ip, self.summary = dev, user, ip, summary
        self.snapshot = snapshot      # {"active": uuid or None, "profiles": {uuid: {key: value}}}
        self.created = created        # uuids made by the change (deleted on undo)
        self.started = time.time()
        self.deadline = self.started + seconds
        self.new_url = new_url
        self.task = None
        self.applied = False
        self.result = None

    def view(self):
        return {"id": self.id, "iface": self.dev, "user": self.user, "summary": self.summary,
                "started": self.started, "deadline": self.deadline, "left": max(0, int(self.deadline - time.time())),
                "new_url": self.new_url, "applied": self.applied, "result": self.result}


class Guard(object):
    def __init__(self):
        self.pending = None
        self.last = None   # {"text", "ok", "time"}: how the last guarded change ended
        self.path = None   # file the waiting change is written to, so a restart can undo it

    # A change waiting for Keep is written to disk: if the box (or this
    # service) restarts before anyone keeps it, startup undoes it.
    def save(self):
        if not self.path:
            return
        p = self.pending
        try:
            if p is None:
                if os.path.exists(self.path):
                    os.remove(self.path)
                return
            tmp = self.path + ".tmp"
            with open(tmp, "w") as f:
                json.dump({"dev": p.dev, "user": p.user, "ip": p.ip, "summary": p.summary,
                           "snapshot": p.snapshot, "created": p.created, "started": p.started}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except OSError as e:
            log.warning("couldn't write the waiting network change down: %s", e)

    async def recover(self):
        """At startup: undo a change that was still waiting for Keep when the
        box or the service went down."""
        if not self.path or not os.path.exists(self.path):
            return
        try:
            with open(self.path) as f:
                d = json.load(f)
        except (OSError, ValueError):
            os.remove(self.path)
            return
        for _ in range(30):   # NetworkManager may still be starting
            rc, out, _ = await run("nmcli", "-t", "-f", "RUNNING", "general")
            if rc == 0 and "running" in out:
                break
            await asyncio.sleep(2)
        p = Pending(d["dev"], d.get("user", "?"), d.get("ip", "?"), d.get("summary", ""), d["snapshot"],
                    d.get("created", []), 0)
        await self.undo(p, why="the box restarted before anyone kept it")
        self.save()

    async def snapshot(self, dev, uuids):
        snap = {"active": await active_uuid(dev), "profiles": {}}
        for u in set(filter(None, list(uuids) + [snap["active"]])):
            try:
                snap["profiles"][u] = await _show(u, SNAP_KEYS)
            except NetError:
                continue
            if snap["profiles"][u].get("802-11-wireless.ssid"):
                try:
                    snap["profiles"][u].update(await _show(u, SECRET_KEYS, secrets=True))
                except NetError:
                    pass
        return snap

    def start(self, pending):
        if self.pending:
            raise NetError("Another network change (on %s) is waiting to be kept or undone" % self.pending.dev)
        self.pending = pending
        self.save()
        pending.task = asyncio.ensure_future(self._timer(pending))
        log.warning("%s@%s changed %s (%s); it undoes itself in %d s unless kept",
                    pending.user, pending.ip, pending.dev, pending.summary, int(pending.deadline - time.time()))

    async def _timer(self, p):
        try:
            await asyncio.sleep(max(0, p.deadline - time.time()))
        except asyncio.CancelledError:
            return
        if self.pending is p:
            await self.undo(p, why="nobody kept it within %s" % _wait_text())

    def keep(self, user):
        p = self.pending
        if not p:
            raise NetError("There's no network change waiting")
        if not p.applied:
            raise NetError("The change is still being applied; try again in a moment")
        self.pending = None
        self.save()
        if p.task:
            p.task.cancel()
        self.last = {"text": "%s kept the change to %s (%s)." % (user, p.dev, p.summary), "ok": True, "time": time.time()}
        log.warning("%s kept the network change on %s", user, p.dev)

    async def undo(self, p=None, why="undone by hand"):
        p = p or self.pending
        if not p:
            raise NetError("There's no network change waiting")
        if self.pending is p:
            self.pending = None
            if p.task and p.task is not asyncio.current_task():
                p.task.cancel()
        errors = []
        try:
            return await self._restore(p, why, errors)
        finally:
            self.save()

    async def _restore(self, p, why, errors):
        for uuid, keys in p.snapshot["profiles"].items():
            args = []
            for k in SNAP_KEYS + SECRET_KEYS:
                if k in keys:
                    v = _blank(keys[k])
                    if not v and k.startswith(SKIP_BLANK):
                        continue
                    args += [k, v]
            rc, out, err = await run("nmcli", "connection", "modify", uuid, *args)
            if rc != 0:
                errors.append((err or out).strip())
        for uuid in p.created:
            await run("nmcli", "connection", "delete", uuid)
        old = p.snapshot["active"]
        if old:
            rc, out, err = await run("nmcli", "connection", "up", old, "ifname", p.dev, timeout=60)
        else:
            rc, out, err = await run("nmcli", "device", "disconnect", p.dev)
        if rc != 0:
            errors.append((err or out).strip())
        ok = not errors
        self.last = {"text": "The change to %s (%s) was undone: %s.%s" % (
            p.dev, p.summary, why, (" Problems: " + "; ".join(e for e in errors if e)) if errors else ""),
            "ok": ok, "time": time.time()}
        log.warning("network change on %s undone (%s)%s", p.dev, why, "; " + "; ".join(errors) if errors else "")
        return self.last["text"]


GUARD = Guard()


async def protected_ports(clients):
    """{iface: [reasons]} for the ports this box must not lose casually."""
    out = {}
    for d in await netctl.uplinks():
        out.setdefault(d, []).append("uplink")
    for d, users in (await netctl.in_use(clients)).items():
        out.setdefault(d, []).extend(users)
    return out


async def _dev_addresses(dev):
    out = []
    for entry in await netctl._ip_json("-4", "addr", "show", "dev", dev):
        for a in entry.get("addr_info", []):
            if a.get("family") == "inet":
                out.append(ipaddress.IPv4Interface("%s/%s" % (a["local"], a["prefixlen"])))
    return out


async def assess(dev, new, box_host, client_ip, current_mode=None):
    """How a change to dev looks from the browser asking.

    new: clean_fields() output for the profile that will be active on dev, or
    None when dev will be turned off. box_host: the address the browser uses
    for this box (Host header). Returns {"level": "info"|"warn", "message",
    "new_url"}."""
    have = await _dev_addresses(dev)
    box_ip = await netctl._resolve(box_host) if box_host else None
    cli = None
    try:
        cli = ipaddress.ip_address((client_ip or "").replace("::ffff:", ""))
    except ValueError:
        pass
    on_this = bool(box_ip) and any(box_ip == a.ip for a in have)
    direct = cli is not None and any(cli in a.network for a in have)
    if new is None or new["mode"] == "off":
        return {"level": "warn", "new_url": None,
                "message": "This turns %s off. Everyone who reaches the box through it%s loses the connection%s." % (
                    dev, ", you included," if on_this else "",
                    ", so the old settings come back after %s unless someone keeps it from another port" % _wait_text()
                    if on_this else "")}
    if new["mode"] == "dhcp-server":
        return {"level": "warn", "new_url": None,
                "message": "DHCP server mode on %s hands out addresses to every machine on that network. Only "
                           "use it on a cable to a single device." % dev}
    if not on_this:
        msg = "You don't reach this box through %s, so this page keeps working." % dev
        if have:
            msg += " Anyone who does reach it through %s may lose the connection for a moment." % dev
        return {"level": "info", "message": msg, "new_url": None}
    new_ifs = [ipaddress.IPv4Interface(a) for a in new["addresses"]]
    if new["mode"] == "static":
        keeps = any(n.ip == box_ip for n in new_ifs)
        if not keeps:
            first = new_ifs[0]
            reach = cli is not None and any(cli in n.network for n in new_ifs)
            return {"level": "warn", "new_url": "https://%s/" % first.ip,
                    "message": "This moves the box from %s to %s. This page will stop answering. Open "
                               "https://%s/ (from a computer on that network%s) and press Keep, or the old "
                               "settings come back after %s." % (
                                   box_ip, ", ".join(new["addresses"]), first.ip,
                                   "" if reach else ", which yours isn't", _wait_text())}
        if not direct and not new["gateway"] and cli is not None:
            return {"level": "warn", "new_url": None,
                    "message": "You reach this box through a router, and this leaves %s without a gateway, so "
                               "the box can't answer you. Add the gateway, or the old settings come back after "
                               "%s." % (dev, _wait_text())}
        return {"level": "info", "new_url": None,
                "message": "The box keeps its address %s, so this page keeps working (it may pause for a few "
                           "seconds while %s restarts)." % (box_ip, dev)}
    # DHCP client
    if current_mode == "dhcp-client":
        return {"level": "info", "new_url": None,
                "message": "%s stays a DHCP client, so it should keep %s and this page keeps working (it may "
                           "pause for a few seconds)." % (dev, box_ip)}
    return {"level": "warn", "new_url": None,
            "message": "As a DHCP client, %s takes whatever address the network's DHCP server gives it, which may "
                       "not be %s. If this page stops answering, find the new address (on the DHCP server, or "
                       "the box's screen), open it and press Keep, or the old settings come back after %s."
                       % (dev, box_ip, _wait_text())}


def summary(f):
    if f is None or f["mode"] == "off":
        return "off"
    s = {"dhcp-client": "DHCP client", "static": "static", "dhcp-server": "DHCP server"}[f["mode"]]
    if f["addresses"]:
        s += " " + ", ".join(f["addresses"])
    if f.get("gateway"):
        s += " via " + f["gateway"]
    return s
