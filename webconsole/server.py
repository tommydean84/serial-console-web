"""Web console server: aiohttp backend.

Serves a small JSON API and a WebSocket per terminal. A terminal can be a
local serial port, an IPMI Serial-over-LAN session, SSH or telnet. Designed to
sit behind lighttpd (TLS + basic auth + static files), but it can also serve
the static files itself for testing.
"""

import argparse
import asyncio
import collections
import datetime
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import time
import urllib.parse

from aiohttp import web, WSMsgType

from . import __version__, auth, autoreply, netctl, nettools, nmprofiles, scanner, sftp, share, snippets, system, webproxy
from .channels import ChannelError, SerialChannel
from .serialport import (
    BAUD_RATES, BAUD_CONST, DATA_BITS, PARITIES, STOP_BITS, FLOW_CONTROLS,
    PortBusy, SerialError, SerialSettings, list_ports, resolve_port,
)
from .targets import (
    POWER_ACTIONS, TargetError, TargetStore, ensure_keys, ipmi_command, login_creds, make_channel,
    for_user, may_change, public, session_key,
)

log = logging.getLogger("webconsole")


def env_bool(name, default):
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "yes", "true", "on")


def default_state_dir():
    # systemd's StateDirectory= sets STATE_DIRECTORY
    d = os.environ.get("WEBCONSOLE_STATE_DIR") or os.environ.get("STATE_DIRECTORY")
    if d:
        return d.split(":")[0]
    if os.access("/var/lib/webconsole", os.W_OK):
        return "/var/lib/webconsole"
    return os.path.join(os.path.expanduser("~"), ".local", "state", "webconsole")


class Config(object):
    def __init__(self):
        self.host = os.environ.get("WEBCONSOLE_HOST", "127.0.0.1")
        self.port = int(os.environ.get("WEBCONSOLE_PORT", "8080"))
        self.port_globs = os.environ.get(
            "WEBCONSOLE_PORT_GLOBS", "/dev/ttyUSB* /dev/ttyACM* /dev/ttyS*").split()
        self.aliases_file = os.environ.get("WEBCONSOLE_ALIASES", "/etc/webconsole/aliases.json")
        self.presets_file = os.environ.get("WEBCONSOLE_PRESETS", "/etc/webconsole/presets.json")
        self.log_dir = os.environ.get("WEBCONSOLE_LOG_DIR", "")
        self.scrollback = int(os.environ.get("WEBCONSOLE_SCROLLBACK_BYTES", "65536"))
        self.allow_takeover = env_bool("WEBCONSOLE_ALLOW_TAKEOVER", True)
        self.allow_view = env_bool("WEBCONSOLE_ALLOW_VIEW", True)
        self.uucp_locks = env_bool("WEBCONSOLE_UUCP_LOCKS", True)
        self.trust_proxy = env_bool("WEBCONSOLE_TRUST_PROXY", True)
        self.static_dir = os.environ.get(
            "WEBCONSOLE_STATIC_DIR",
            os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "static"))
        self.default_baud = int(os.environ.get("WEBCONSOLE_DEFAULT_BAUD", "9600"))
        self.state_dir = default_state_dir()
        self.enable_targets = env_bool("WEBCONSOLE_ENABLE_TARGETS", True)
        # the "This box" preset: SSH to the box itself as the logged-in user
        self.self_ssh_port = int(os.environ.get("WEBCONSOLE_SELF_SSH_PORT", "22"))
        self.enable_net = env_bool("WEBCONSOLE_ENABLE_NET", True)
        self.net_ifaces = os.environ.get("WEBCONSOLE_NET_IFACES", "").split() or None
        self.auth_mode = os.environ.get("WEBCONSOLE_AUTH", "pam").strip().lower()
        if self.auth_mode not in ("pam", "proxy", "none"):
            self.auth_mode = "pam"
        self.auth_socket = os.environ.get("WEBCONSOLE_AUTH_SOCKET", "/run/webconsole-auth.sock")
        self.users_socket = os.environ.get("WEBCONSOLE_USERS_SOCKET", "/run/webconsole-users.sock")
        self.users_group = os.environ.get("WEBCONSOLE_USERS_GROUP", "webconsole-users")
        self.admin_groups = os.environ.get("WEBCONSOLE_ADMIN_GROUPS", "wheel sudo").split()
        self.session_idle = float(os.environ.get("WEBCONSOLE_SESSION_IDLE_HOURS", "1")) * 3600
        self.proxy_admins = os.environ.get("WEBCONSOLE_PROXY_ADMINS", "").split()
        self.enable_system = env_bool("WEBCONSOLE_ENABLE_SYSTEM", True)
        self.enable_sftp = env_bool("WEBCONSOLE_ENABLE_SFTP", True)
        self.enable_share = env_bool("WEBCONSOLE_ENABLE_SHARE", True)
        self.enable_scan = env_bool("WEBCONSOLE_ENABLE_SCAN", True)
        self.share_dir = os.environ.get("WEBCONSOLE_SHARE_DIR", "") or os.path.join(self.state_dir, "share")
        self.tftp_port = int(os.environ.get("WEBCONSOLE_TFTP_PORT", "69"))
        self.ftp_port = int(os.environ.get("WEBCONSOLE_FTP_PORT", "21"))
        pasv = (os.environ.get("WEBCONSOLE_FTP_PASV_PORTS", "") or "50100-50119").replace(":", "-").split("-")
        self.ftp_pasv_ports = (int(pasv[0]), int(pasv[-1]))
        self.sftp_port = int(os.environ.get("WEBCONSOLE_SFTP_PORT", "2222"))
        # Device web pages through the box: lighttpd serves HTTPS on
        # WEBPROXY_PORT.. (one port per slot) and passes them to the backend
        # on WEBPROXY_BACKEND_PORT.. (see the lighttpd config).
        self.enable_webproxy = env_bool("WEBCONSOLE_ENABLE_WEBPROXY", True)
        self.webproxy_slots = max(1, min(32, int(os.environ.get("WEBCONSOLE_WEBPROXY_SLOTS", "8"))))
        self.webproxy_port = int(os.environ.get("WEBCONSOLE_WEBPROXY_PORT", "8101"))
        self.webproxy_backend_port = int(os.environ.get("WEBCONSOLE_WEBPROXY_BACKEND_PORT", "18101"))

    def aliases(self):
        try:
            with open(self.aliases_file) as f:
                data = json.load(f)
            return {str(k): str(v) for k, v in data.items()}
        except (OSError, ValueError):
            return {}


# --------------------------------------------------------------------------
# Who is asking? lighttpd adds: Forwarded: for=1.2.3.4;proto=https;remote_user="bob"
# --------------------------------------------------------------------------

_FWD_RE = re.compile(r'(for|remote_user|proto)=("([^"]*)"|[^;,\s]*)', re.I)


def client_identity(request, cfg):
    sess = request.get("wc_session")
    if sess and cfg.auth_mode == "pam":
        return sess["user"], proxy_ip(request, cfg)
    return proxy_identity(request, cfg)


def proxy_ip(request, cfg):
    return proxy_identity(request, cfg)[1]


def proxy_identity(request, cfg):
    user, ip = None, request.remote
    if cfg.trust_proxy and request.remote in ("127.0.0.1", "::1"):
        fwd = request.headers.get("Forwarded", "")
        last = fwd.split(",")[-1] if fwd else ""  # the element our own proxy appended
        for m in _FWD_RE.finditer(last):
            key, val = m.group(1).lower(), m.group(3) if m.group(3) is not None else m.group(2)
            if key == "for" and val:
                ip = val.strip("[]")
            elif key == "remote_user" and val:
                user = val
        if not fwd:
            xff = request.headers.get("X-Forwarded-For")
            if xff:
                ip = xff.split(",")[-1].strip()
        user = user or request.headers.get("X-Remote-User") or None
    return user or "anonymous", ip


# --------------------------------------------------------------------------
# A live console session: one channel, one controlling client, N viewers
# --------------------------------------------------------------------------

class Client(object):
    def __init__(self, ws, user, ip, role, admin=False):
        self.ws = ws
        self.user = user
        self.ip = ip
        self.role = role  # "control" or "view"
        self.admin = admin
        self.since = time.time()
        self.id = secrets.token_hex(4)
        self.token = None  # login session that opened this terminal

    def info(self):
        return {"id": self.id, "user": self.user, "ip": self.ip,
                "role": self.role, "since": self.since, "admin": self.admin}


def can_force(req, ctl):
    """May req take control from ctl without asking? Yes if nobody has it, if
    it's the same person (another tab), or if an administrator takes it from
    a console user. Everyone else has to ask."""
    return ctl is None or req.user == ctl.user or (req.admin and not ctl.admin)


REQUEST_TIMEOUT = 60


class Session(object):
    def __init__(self, hub, key, label, channel, device=None, settings=None, target=None,
                 console_id=None, creds=None):
        self.hub = hub
        self.cfg = hub.cfg
        self.key = key
        self.label = label
        self.channel = channel
        self.kind = channel.kind
        self.device = device
        self.settings = settings
        self.target = target
        self.clients = []
        self.scrollback = collections.deque()
        self.scrollback_len = 0
        self.opened = time.time()
        self.write_lock = asyncio.Lock()
        self.logfile = None
        self.closed = False
        self.pending = collections.OrderedDict()  # request id -> requesting Client
        self.sftp = None  # file browser channel, opened on first use
        self.xfer = None  # XMODEM/YMODEM/ZMODEM transfer in progress
        # auto-replies (and the saved-password login) for this console
        self.console_id = console_id
        rules = hub.autoreplies.get(console_id) if console_id else []
        self.watcher = autoreply.Watcher(self.kind, creds=creds, rules=rules) if (rules or creds) else None

    @property
    def controller(self):
        for c in self.clients:
            if c.role == "control":
                return c
        return None

    def summary(self):
        if self.kind == "serial":
            return self.settings.short()
        t = self.target
        if self.kind == "ipmi":
            return "IPMI SOL %s" % t["host"]
        who = ("%s@" % t["user"]) if t.get("user") else ""
        port = "" if t["port"] in (22, 23) else ":%d" % t["port"]
        return "%s %s%s%s" % (self.kind, who, t["host"], port)

    def open(self):
        self.channel.open()
        asyncio.get_event_loop().add_reader(self.channel.fd, self._on_readable)
        if self.cfg.log_dir:
            try:
                os.makedirs(self.cfg.log_dir, exist_ok=True)
                stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
                safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", self.label)[:60]
                path = os.path.join(self.cfg.log_dir, "%s-%s.log" % (safe, stamp))
                self.logfile = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640),
                                         "ab", buffering=0)
            except OSError as e:
                log.warning("cannot open session log: %s", e)

    def _on_readable(self):
        try:
            data = os.read(self.channel.fd, 65536)
        except BlockingIOError:
            return
        except OSError as e:
            if self.kind == "serial":
                log.warning("%s read error: %s", self.label, e)
            data = b""
        if not data:
            # serial: adapter unplugged; pty: the program exited
            asyncio.get_event_loop().remove_reader(self.channel.fd)
            asyncio.ensure_future(self.close(self.channel.exit_reason()))
            return
        if self.xfer is not None:
            # the line belongs to the transfer program until it's done
            proc = self.xfer["proc"]
            if proc.returncode is None:
                try:
                    proc.stdin.write(data)
                except (BrokenPipeError, ConnectionResetError, RuntimeError):
                    pass
            return
        self.scrollback.append(data)
        self.scrollback_len += len(data)
        while self.scrollback_len > self.cfg.scrollback and len(self.scrollback) > 1:
            self.scrollback_len -= len(self.scrollback.popleft())
        if self.logfile:
            try:
                self.logfile.write(data)
            except OSError:
                pass
        for c in list(self.clients):
            if not c.ws.closed:
                asyncio.ensure_future(self._safe_send(c, data))
        if self.watcher is not None:
            try:
                replies = self.watcher.feed(data, self.controller is not None)
            except Exception as e:  # never let a rule break the console
                log.warning("auto-reply on %s: %s", self.label, e)
                replies = []
            for reply, note in replies:
                asyncio.get_event_loop().call_later(0.15, lambda r=reply, n=note: asyncio.ensure_future(self._auto_send(r, n)))

    def set_rules(self, rules):
        if self.watcher is None:
            if not rules:
                return
            self.watcher = autoreply.Watcher(self.kind, rules=rules)
        else:
            self.watcher.set_rules(rules)

    async def _auto_send(self, data, note):
        if self.closed:
            return
        if data and self.xfer is None:
            try:
                await self.write(data)
            except (SerialError, ChannelError, OSError) as e:
                log.warning("auto-reply on %s: %s", self.label, e)
                return
        if note:
            log.info("%s: %s", self.label, note)
            await self.broadcast_status(note)

    async def _safe_send(self, c, data):
        try:
            if isinstance(data, bytes):
                await c.ws.send_bytes(data)
            else:
                await c.ws.send_str(data)
        except Exception:
            pass

    async def write(self, data):
        loop = asyncio.get_event_loop()
        async with self.write_lock:
            await loop.run_in_executor(None, self.channel.write, data)

    # ------------------------------------------------------------ file transfer
    XFER_PROTOCOLS = {
        # protocol: (send argv, receive argv); receive runs in a hidden folder
        # in the share, and files move into the share only once they arrived whole
        "xmodem": (["sx", "-vv"], ["rx", "-vv", "-c"]),
        "xmodem1k": (["sx", "-vv", "-k"], ["rx", "-vv", "-c"]),
        "ymodem": (["sb", "-vv"], ["rb", "-vv", "-E"]),
        "zmodem": (["sz", "-vv", "-b"], ["rz", "-vv", "-b", "-E"]),
    }

    async def start_transfer(self, client, proto, direction, name):
        sh = self.hub.share
        if self.kind != "serial":
            raise ValueError("File transfer is for serial ports")
        if sh is None:
            raise ValueError("The file share is turned off on this server")
        if self.xfer is not None:
            raise ValueError("A transfer is already running")
        if proto not in self.XFER_PROTOCOLS:
            raise ValueError("Unknown protocol")
        send_argv, recv_argv = self.XFER_PROTOCOLS[proto]
        size = None
        if direction == "send":
            path = sh.path(name)
            if not os.path.isfile(path):
                raise ValueError("%s isn't in the file share" % name)
            size = os.path.getsize(path)
            argv = send_argv + [path]
        else:
            if proto.startswith("xmodem"):
                # XMODEM carries no file name, so we pick it
                name = share.safe_name(name or "xmodem-%s.bin" % time.strftime("%Y%m%d-%H%M%S"))
                if os.path.exists(os.path.join(sh.dir, name)):
                    raise ValueError("%s already exists in the file share" % name)
                argv = recv_argv + [name]
            else:
                name = ""  # YMODEM/ZMODEM: the sender names the file
                argv = list(recv_argv)
        if not shutil.which(argv[0]):
            raise ValueError("%s isn't installed (package lrzsz). Run install.sh again." % argv[0])
        cwd = sh.dir
        if direction != "send":
            cwd = sh.incoming_dir()
        try:
            proc = await asyncio.create_subprocess_exec(
                *argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, cwd=cwd, start_new_session=True)
        except OSError:
            if cwd != sh.dir:
                shutil.rmtree(cwd, ignore_errors=True)
            raise
        info = {"proto": proto, "dir": direction, "name": name or "", "size": size, "bytes": 0,
                "user": client.user, "state": "running", "started": time.time()}
        self.xfer = {"proc": proc, "info": info, "incoming": cwd if cwd != sh.dir else None}
        log.info("%s started %s %s of %s on %s", client.user, proto, direction, name or "(sender names it)", self.label)
        await self.broadcast_xfer()
        asyncio.ensure_future(self._xfer_pump(proc))
        asyncio.ensure_future(self._xfer_progress(proc, info))
        asyncio.ensure_future(self._xfer_wait(proc, info, client.user))

    async def _xfer_pump(self, proc):
        """Program output goes out on the serial line."""
        while True:
            data = await proc.stdout.read(4096)
            if not data:
                return
            try:
                await self.write(data)
            except (SerialError, ChannelError, OSError):
                return

    async def _xfer_progress(self, proc, info):
        last = 0
        buf = b""
        while True:
            chunk = await proc.stderr.read(512)
            if not chunk:
                return
            buf = (buf + chunk)[-2000:]
            text = buf.decode("latin-1")
            for line in re.split(r"[\r\n]+", text):
                m = re.search(r"(?:sectors/kbytes sent|Blocks received):\s*(\d+)", line)
                if m:
                    info["bytes"] = int(m.group(1)) * 128
                m = re.search(r"Bytes (?:Sent|received):\s*(\d+)(?:/\s*(\d+))?", line)
                if m:
                    info["bytes"] = int(m.group(1))
                    if m.group(2):
                        info["size"] = int(m.group(2))
                m = re.search(r"(?:Receiving|Sending):?\s+(\S+)", line)
                if m and not info["name"]:
                    info["name"] = os.path.basename(m.group(1))
            info["last_message"] = [l for l in re.split(r"[\r\n]+", text) if l.strip()][-1:]
            if time.monotonic() - last > 0.7:
                last = time.monotonic()
                await self.broadcast_xfer()

    async def _xfer_wait(self, proc, info, user):
        rc = await proc.wait()
        await asyncio.sleep(0.2)
        if info["state"] == "running":
            info["state"] = "done" if rc == 0 else "failed"
        info["ended"] = time.time()
        msg = (info.get("last_message") or [""])[0].strip()
        if info["state"] == "failed" and msg:
            info["error"] = msg
        inc = self.xfer.get("incoming")
        if info["dir"] == "receive" and self.hub.share and inc:
            share_dir = self.hub.share.dir
            names = []
            if info["state"] == "done":
                # a sender can name files anything: give them names the share accepts
                for n in sorted(os.listdir(inc)):
                    if not os.path.isfile(os.path.join(inc, n)):
                        continue
                    safe = re.sub(r"[^A-Za-z0-9._+@-]", "_", n).lstrip("._-+@") or "received"
                    if safe.endswith(".part"):
                        safe += "_"
                    while os.path.exists(os.path.join(share_dir, safe)):
                        root, ext = os.path.splitext(safe)
                        safe = root + "_" + ext
                    try:
                        os.rename(os.path.join(inc, n), os.path.join(share_dir, safe))
                        names.append(safe)
                    except OSError as e:
                        log.warning("couldn't move received %s into the share: %s", n, e)
            elif os.listdir(inc):
                info["error"] = (info.get("error") or info["state"]) + "; the partly received file was deleted"
            shutil.rmtree(inc, ignore_errors=True)
            if names:
                info["name"] = ", ".join(names)
        log.info("%s %s %s of %s on %s: %s (%d bytes)", user, info["proto"], info["dir"], info["name"],
                 self.label, info["state"], info["bytes"])
        self.xfer = None
        if self.hub.share:
            self.hub.share.note({"name": info["name"], "client": self.label,
                                 "dir": "%s (%s)" % ("sent to device" if info["dir"] == "send" else "received from device",
                                                     info["proto"]),
                                 "bytes": info["bytes"], "size": info["size"], "started": info["started"],
                                 "state": info["state"]})
        await self.broadcast_xfer(info)

    async def cancel_transfer(self, client):
        x = self.xfer
        if not x:
            return
        x["info"]["state"] = "cancelled"
        try:
            os.killpg(x["proc"].pid, signal.SIGTERM)
        except OSError:
            pass
        try:
            await self.write(b"\x18" * 8 + b"\x08" * 8)  # CAN CAN ...: tells the device to give up
        except (SerialError, ChannelError, OSError):
            pass
        log.info("%s cancelled the transfer on %s", client.user, self.label)

    async def broadcast_xfer(self, info=None):
        info = info or (self.xfer or {}).get("info")
        if not info:
            return
        payload = json.dumps({"type": "xfer", "xfer": {k: v for k, v in info.items() if k != "last_message"}})
        for c in list(self.clients):
            await self._safe_send(c, payload)

    async def send_break(self, ms):
        loop = asyncio.get_event_loop()
        async with self.write_lock:
            await loop.run_in_executor(None, self.channel.send_break, ms)

    def status(self):
        ctl = self.controller
        st = {
            "port": self.label,
            "kind": self.kind,
            "device": self.device or (self.target or {}).get("host"),
            "summary": self.summary(),
            "opened": self.opened,
            "supports_break": self.channel.supports_break,
            "supports_lines": self.channel.supports_lines,
            "controller": ctl.info() if ctl else None,
            "viewers": [c.info() for c in self.clients if c.role == "view"],
            "key": self.key,
            "xfer_ok": self.kind == "serial" and self.hub.share is not None,
            "sftp": bool(getattr(self.channel, "control_path", None)),
            "console_id": self.console_id,
            "auto_replies": len(self.watcher.rules) if self.watcher else 0,
        }
        if self.settings is not None:
            st["settings"] = self.settings.as_dict()
        if self.target is not None:
            st["target_id"] = self.target["id"]
        return st

    async def broadcast_status(self, note=None):
        st = self.status()
        for c in list(self.clients):
            msg = {"type": "status", "you": c.info(), "session": st}
            if note:
                msg["note"] = note
            await self._safe_send(c, json.dumps(msg))

    async def _notice(self, c, message):
        await self._safe_send(c, json.dumps({"type": "notice", "message": message}))

    async def _cancel_requests(self, note):
        """Control changed hands: drop open requests (the old owner can't answer them)."""
        old = list(self.pending.items())
        self.pending.clear()
        for rid, req in old:
            for c in self.clients:
                await self._safe_send(c, json.dumps({"type": "control_request_done", "id": rid}))
            if req in self.clients and req.role != "control":
                await self._notice(req, note)

    async def give_control(self, req, note):
        ctl = self.controller
        if ctl is not None and ctl is not req:
            ctl.role = "view"
            await self._notice(ctl, "%s (%s) has control now. You are watching read-only." % (req.user, req.ip))
        req.role = "control"
        self.pending = collections.OrderedDict((k, v) for k, v in self.pending.items() if v is not req)
        await self._cancel_requests("Control changed hands to %s; ask again if you still need it." % req.user)
        log.info("%s@%s has control of %s", req.user, req.ip, self.label)
        await self.broadcast_status(note)

    async def request_control(self, req):
        """req wants to type. Grant, force or ask the current owner."""
        ctl = self.controller
        if ctl is req:
            return
        if can_force(req, ctl):
            note = "%s took control" % req.user if ctl is None or ctl.user == req.user else \
                "%s (admin) took control from %s" % (req.user, ctl.user)
            return await self.give_control(req, note)
        if not self.cfg.allow_takeover:
            return await self._notice(req, "Asking for control is turned off on this server.")
        if req in self.pending.values():
            return await self._notice(req, "Still waiting for %s to answer." % ctl.user)
        rid = secrets.token_hex(4)
        self.pending[rid] = req
        await self._safe_send(ctl, json.dumps({
            "type": "control_request", "id": rid, "user": req.user, "ip": req.ip,
            "timeout": REQUEST_TIMEOUT}))
        await self._notice(req, "Asked %s for control. You are watching read-only until they answer." % ctl.user)
        log.info("%s@%s asked %s for control of %s", req.user, req.ip, ctl.user, self.label)
        asyncio.get_event_loop().call_later(
            REQUEST_TIMEOUT, lambda: asyncio.ensure_future(self._expire(rid, ctl)))

    async def _expire(self, rid, ctl):
        req = self.pending.pop(rid, None)
        if req is None:
            return
        await self._safe_send(ctl, json.dumps({"type": "control_request_done", "id": rid}))
        if req in self.clients:
            await self._notice(req, "%s didn't answer. Ask again, or ask an administrator." % ctl.user)

    async def answer_request(self, ctl, rid, allow):
        if ctl is not self.controller:
            return
        req = self.pending.pop(rid, None)
        await self._safe_send(ctl, json.dumps({"type": "control_request_done", "id": rid}))
        if req is None or req not in self.clients:
            return
        if allow:
            await self.give_control(req, "%s handed control to %s" % (ctl.user, req.user))
        else:
            log.info("%s declined %s's request for %s", ctl.user, req.user, self.label)
            await self._notice(req, "%s declined your request for control." % ctl.user)

    async def control_freed(self):
        """Nobody has control any more: hand it to the longest-waiting asker."""
        for rid, req in list(self.pending.items()):
            if req in self.clients:
                return await self.give_control(req, "%s has control now (the previous owner left)" % req.user)
        self.pending.clear()

    async def add(self, client):
        self.clients.append(client)
        if self.scrollback:
            await self._safe_send(client, b"".join(self.scrollback))

    async def remove(self, client):
        if client in self.clients:
            self.clients.remove(client)
        self.pending = collections.OrderedDict((k, v) for k, v in self.pending.items() if v is not client)
        if not self.clients:
            await self.close()
        else:
            await self.broadcast_status("%s (%s) disconnected" % (client.user, client.role))
            if client.role == "control" and self.controller is None and self.pending:
                await self.control_freed()

    async def close(self, reason=None):
        if self.closed:
            return
        self.closed = True
        self.hub.sessions.pop(self.key, None)
        try:
            asyncio.get_event_loop().remove_reader(self.channel.fd)
        except Exception:
            pass
        await asyncio.get_event_loop().run_in_executor(None, self.channel.close)
        if self.xfer:
            try:
                os.killpg(self.xfer["proc"].pid, signal.SIGTERM)
            except OSError:
                pass
        if self.sftp:
            await self.sftp.close()
        cpath = getattr(self.channel, "control_path", None)
        if cpath:
            try:
                os.unlink(cpath)  # left behind if ssh was killed
            except OSError:
                pass
        if self.logfile:
            self.logfile.close()
        log.info("closed %s%s", self.label, (": " + reason) if reason else "")
        for c in list(self.clients):
            if reason:
                await self._safe_send(c, json.dumps({"type": "closed", "reason": reason}))
            try:
                await c.ws.close()
            except Exception:
                pass
        self.clients = []


class Hub(object):
    def __init__(self, cfg):
        self.cfg = cfg
        self.sessions = {}  # key -> Session (serial: real device path)
        self.targets = TargetStore(os.path.join(cfg.state_dir, "targets.json"))
        self.scanner = scanner.Scanner()
        self.saved_scans = scanner.SavedScans(os.path.join(cfg.state_dir, "scans.json"))
        self.autoreplies = autoreply.AutoReplyStore(os.path.join(cfg.state_dir, "autoreplies.json"))
        self.snippets = snippets.SnippetStore(os.path.join(cfg.state_dir, "snippets.json"))
        self.share = None
        if cfg.enable_share:
            try:
                self.share = share.Share(cfg.share_dir, os.path.join(cfg.state_dir, "share.json"), cfg)
            except OSError as e:
                log.warning("file share disabled: %s", e)
        self._lock = None

    @property
    def lock(self):
        # created lazily so it binds to the running loop (Python 3.9 on Alma 9)
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    def sessions_for_target(self, tid):
        return [s for s in self.sessions.values() if s.target and s.target.get("id") == tid]


# --------------------------------------------------------------------------
# HTTP handlers
# --------------------------------------------------------------------------

async def api_ports(request):
    hub = request.app["hub"]
    cfg = hub.cfg
    ports = list_ports(cfg.port_globs, cfg.aliases())
    for p in ports:
        s = hub.sessions.get(p["device"])
        p["session"] = s.status() if s else None
    return web.json_response({"ports": ports})


async def api_meta(request):
    cfg = request.app["hub"].cfg
    user, ip = client_identity(request, cfg)
    sess = auth.session_of(request) or {}
    app_update = None
    if cfg.enable_system and sess.get("admin"):
        try:
            await system.auto_check()
        except Exception as e:  # never break page loads over this
            log.warning("update check: %s", e)
        st = system.app_state()
        if st.get("behind"):
            app_update = {"behind": st["behind"], "available": st.get("available") or ""}
    return web.json_response({
        "version": __version__,
        "app_update": app_update,
        "user": user, "ip": ip,
        "admin": bool(sess.get("admin")),
        "auth_mode": cfg.auth_mode,
        "system": cfg.enable_system and bool(sess.get("admin")),
        "net_pending": nmprofiles.GUARD.pending.view() if nmprofiles.GUARD.pending and sess.get("admin") else None,
        "share": cfg.enable_share,
        "scan": cfg.enable_scan,
        "hostname": os.uname().nodename,
        "mdns_name": system.mdns_name(),
        "baud_rates": [b for b in BAUD_RATES if b in BAUD_CONST],
        "data_bits": sorted(DATA_BITS), "parities": list(PARITIES),
        "stop_bits": list(STOP_BITS), "flow_controls": list(FLOW_CONTROLS),
        "default_baud": cfg.default_baud,
        "allow_takeover": cfg.allow_takeover, "allow_view": cfg.allow_view,
        "targets": cfg.enable_targets,
        "net": cfg.enable_net,
        "webproxy": bool(request.app.get("webproxy")),
        "tools": {t: bool(shutil.which(t)) for t in ("ipmitool", "ssh", "telnet", "nmcli")},
    })


def _json_error(msg, status=400):
    return web.json_response({"error": msg}, status=status)


async def _body(request):
    try:
        data = await request.json()
    except Exception:
        data = None
    return data if isinstance(data, dict) else {}


PRESET_KEYS = ("group", "name", "kind", "host", "port", "user", "ipmi_iface", "cipher", "notes",
               "ignore_hostkey", "legacy", "use_key")


def load_presets(cfg):
    """Built-in presets, then the site's own from /etc/webconsole/presets.json."""
    out = []
    builtin = os.path.join(os.path.dirname(os.path.abspath(__file__)), "presets.json")
    for path, default_group in ((builtin, "Other"), (cfg.presets_file, "This site")):
        try:
            with open(path) as f:
                items = json.load(f).get("presets", [])
        except (OSError, ValueError, AttributeError) as e:
            if path == builtin or not isinstance(e, FileNotFoundError):
                log.warning("presets %s: %s", path, e)
            continue
        for p in items if isinstance(items, list) else []:
            if not isinstance(p, dict) or p.get("kind") not in ("ipmi", "ssh", "telnet") or not p.get("name"):
                continue
            q = {k: p[k] for k in PRESET_KEYS if k in p}
            q.setdefault("group", default_group)
            out.append(q)
    return out


async def api_presets(request):
    cfg = request.app["hub"].cfg
    # "This box": SSH to the box itself, as whoever is logged in
    user, _ = client_identity(request, cfg)
    mine = {"group": "This box", "name": "This box", "kind": "ssh", "host": "127.0.0.1",
            "port": cfg.self_ssh_port, "user": user if cfg.auth_mode == "pam" and user else "",
            "ignore_hostkey": True,
            "notes": "A shell on this box. Log in with your own password; don't save it unless the connection is only for you."}
    return web.json_response({"presets": [mine] + load_presets(cfg)})


async def api_targets(request):
    hub = request.app["hub"]
    if not hub.cfg.enable_targets:
        return web.json_response({"targets": []})
    out = []
    saved = sorted(hub.targets.saved.values(), key=lambda x: (x.get("name") or "").lower())
    reach = await _reach(hub, [t["host"] for t in saved])
    user, _ = client_identity(request, hub.cfg)
    for t in saved:
        p = public(t, user)
        p["can_edit"] = may_change(t, (auth.session_of(request) or {}).get("admin"))
        p["sessions"] = [s.status() for s in hub.sessions_for_target(t["id"])]
        p["reach"] = reach.get(t["host"])
        out.append(p)
    return web.json_response({"targets": out})


_reach_cache = {"at": 0, "hosts": None, "data": {}, "lock": None}


async def _reach(hub, hosts):
    """Port / link status for saved connections; shared by every open start
    page and refreshed at most every 5 seconds."""
    c = _reach_cache
    if c["lock"] is None:
        c["lock"] = asyncio.Lock()
    key = tuple(sorted(set(hosts)))
    async with c["lock"]:
        if c["hosts"] != key or time.monotonic() - c["at"] > 5:
            try:
                c["data"] = await netctl.reach(key)
            except Exception as e:  # never break the list over this
                log.warning("reach check: %s", e)
                c["data"] = {}
            c["hosts"], c["at"] = key, time.monotonic()
        return c["data"]


async def api_target_save(request):
    hub = request.app["hub"]
    if not hub.cfg.enable_targets:
        return _json_error("network targets are disabled", 403)
    data = await _body(request)
    tid = request.match_info.get("tid") or data.get("id")
    is_admin = bool((auth.session_of(request) or {}).get("admin"))
    user, ip = client_identity(request, hub.cfg)
    existing = hub.targets.saved.get(tid) if tid else None
    if existing and not may_change(existing, is_admin):
        return _json_error("Only administrators can change connections an administrator added.", 403)
    try:
        t = hub.targets.upsert(data, tid, owner=user, owner_admin=is_admin)
    except TargetError as e:
        return _json_error(str(e))
    except OSError as e:
        return _json_error("cannot save targets: %s" % e, 500)
    log.info("%s@%s saved target %s (%s %s)", user, ip, t["name"], t["kind"], t["host"])
    return web.json_response({"target": public(t, user)})


async def api_target_delete(request):
    hub = request.app["hub"]
    t = hub.targets.saved.get(request.match_info["tid"])
    if t and not may_change(t, (auth.session_of(request) or {}).get("admin")):
        return _json_error("Only administrators can delete connections an administrator added.", 403)
    try:
        ok = hub.targets.delete(request.match_info["tid"])
    except OSError as e:
        return _json_error("cannot save targets: %s" % e, 500)
    return web.json_response({"deleted": ok})


async def api_connect(request):
    """Ad-hoc connection from the 'Connect to' form. Returns a target id for
    the terminal page; saves the target too if asked."""
    hub = request.app["hub"]
    if not hub.cfg.enable_targets:
        return _json_error("network targets are disabled", 403)
    data = await _body(request)
    try:
        user, _ = client_identity(request, hub.cfg)
        is_admin = bool((auth.session_of(request) or {}).get("admin"))
        t = hub.targets.upsert(data, owner=user, owner_admin=is_admin) if data.get("save") \
            else hub.targets.add_temp(data, owner=user)
    except TargetError as e:
        return _json_error(str(e))
    except OSError as e:
        return _json_error("cannot save targets: %s" % e, 500)
    return web.json_response({"target": public(t, user)})


async def api_target_ipmi(request):
    hub = request.app["hub"]
    t = for_user(hub.targets.get(request.match_info["tid"]), client_identity(request, hub.cfg)[0])
    if not t or t["kind"] != "ipmi":
        return _json_error("no such IPMI target", 404)
    data = await _body(request)
    op = request.match_info["op"]
    if op == "power":
        action = data.get("action", "status")
        if action not in POWER_ACTIONS:
            return _json_error("unknown power action")
        args = ["chassis", "power", action]
    elif op == "sol-deactivate":
        args = ["sol", "deactivate"]
    else:
        return _json_error("unknown operation", 404)
    rc, out = await ipmi_command(t, args, password=data.get("password") or None)
    user, ip = client_identity(request, hub.cfg)
    log.info("%s@%s ipmi %s %s -> %s", user, ip, t["host"], " ".join(args), rc)
    return web.json_response({"ok": rc == 0, "output": out})


async def api_sshkey(request):
    """The box's public SSH keys (made on first use), to paste into a device's
    authorized_keys."""
    hub = request.app["hub"]
    try:
        keys = await asyncio.get_event_loop().run_in_executor(None, ensure_keys, hub.cfg.state_dir)
    except Exception as e:
        return _json_error("cannot create the box's SSH key: %s" % e, 500)
    return web.json_response({"keys": keys})


def _console_rules_access(request, cid):
    """(can_edit, error) for the auto-replies of console cid."""
    hub = request.app["hub"]
    if cid.startswith("t:"):
        t = hub.targets.saved.get(cid[2:])
        if not t:
            return False, "Save the connection first: auto-replies belong to a saved connection."
        if not may_change(t, (auth.session_of(request) or {}).get("admin")):
            return False, "Only administrators can change auto-replies on connections an administrator added."
        return True, None
    if cid.startswith("port:") and 5 < len(cid) <= 200 and "/" not in cid:
        return True, None
    return False, "unknown console"


async def api_autoreplies(request):
    hub = request.app["hub"]
    cid = request.query.get("console", "")
    can_edit, err = _console_rules_access(request, cid)
    if request.method == "GET":
        return web.json_response({"rules": hub.autoreplies.get(cid), "can_edit": can_edit, "reason": err})
    if not can_edit:
        return _json_error(err, 403)
    data = await _body(request)
    try:
        rules = hub.autoreplies.set(cid, data.get("rules") or [])
    except ValueError as e:
        return _json_error(str(e))
    except OSError as e:
        return _json_error("cannot save: %s" % e, 500)
    for sess in list(hub.sessions.values()):
        if sess.console_id == cid:
            sess.set_rules(rules)
            await sess.broadcast_status()
    user, ip = client_identity(request, hub.cfg)
    log.info("%s@%s saved %d auto-replies for %s", user, ip, len(rules), cid)
    return web.json_response({"rules": rules})


async def api_snippets(request):
    hub = request.app["hub"]
    is_admin = bool((auth.session_of(request) or {}).get("admin"))
    return web.json_response({"snippets": [dict(x, can_edit=may_change(x, is_admin)) for x in hub.snippets.list()]})


async def api_snippet_save(request):
    hub = request.app["hub"]
    data = await _body(request)
    sid = request.match_info.get("sid")
    is_admin = bool((auth.session_of(request) or {}).get("admin"))
    user, ip = client_identity(request, hub.cfg)
    old = hub.snippets.items.get(sid) if sid else None
    if sid and not old:
        return _json_error("That snippet no longer exists.", 404)
    if old and not may_change(old, is_admin):
        return _json_error("Only administrators can change snippets an administrator added.", 403)
    try:
        sn = hub.snippets.upsert(data, sid, owner=user, owner_admin=is_admin)
    except snippets.SnippetError as e:
        return _json_error(str(e))
    except OSError as e:
        return _json_error("cannot save: %s" % e, 500)
    log.info("%s@%s saved snippet %s", user, ip, sn["name"])
    return web.json_response({"snippet": dict(sn, can_edit=True)})


async def api_snippet_delete(request):
    hub = request.app["hub"]
    sn = hub.snippets.items.get(request.match_info["sid"])
    if not sn:
        return _json_error("That snippet no longer exists.", 404)
    if not may_change(sn, bool((auth.session_of(request) or {}).get("admin"))):
        return _json_error("Only administrators can delete snippets an administrator added.", 403)
    hub.snippets.delete(sn["id"])
    return web.json_response({"ok": True})


def _connected_clients(request):
    """Everyone who is using this box through the web page right now:
    [(user, ip, is_me)]. Their ports are protected on the Network Connections page."""
    hub = request.app["hub"]
    me_user, me_ip = client_identity(request, hub.cfg)
    out = [(me_user, me_ip, True)]
    sessions = request.app.get("sessions")
    if sessions is not None:
        now = time.time()
        for s in list(sessions.items.values()):
            if now - s["seen"] <= sessions.idle:
                out.append((s["user"], s["ip"], False))
    for sess in list(hub.sessions.values()):
        for c in list(sess.clients):
            out.append((c.user, c.ip, False))
    seen, uniq = set(), []
    for user, ip, me in out:
        if (user, ip) in seen or not ip:
            continue
        seen.add((user, ip))
        uniq.append((user, ip, me))
    return uniq


async def api_net(request):
    cfg = request.app["hub"].cfg
    if not cfg.enable_net:
        return _json_error("network helper is disabled", 403)
    clients = _connected_clients(request)
    d = await netctl.list_ifaces(cfg.net_ifaces, clients)
    admin = bool((auth.session_of(request) or {}).get("admin"))
    d["admin"] = admin
    d["mdns_name"] = system.mdns_name()
    if admin and d.get("nmcli"):
        d["profiles"] = await nmprofiles.list_profiles()
        d["protected"] = await nmprofiles.protected_ports(clients)
        for i in d["interfaces"]:
            if not i.get("connection") and i.get("nm_managed") is not False:
                sp = await nmprofiles.saved_for_port(i["name"], i.get("mac"))
                if sp:
                    i["saved"] = sp
    d["pending"] = nmprofiles.GUARD.pending.view() if nmprofiles.GUARD.pending else None
    d["last_change"] = nmprofiles.GUARD.last
    return web.json_response(d)


async def api_net_set(request):
    cfg = request.app["hub"].cfg
    if not cfg.enable_net:
        return _json_error("network helper is disabled", 403)
    data = await _body(request)
    iface = request.match_info["iface"]
    user, ip = client_identity(request, cfg)
    try:
        msg = await netctl.configure(iface, data.get("mode"), data.get("addresses"), cfg.net_ifaces,
                                     _connected_clients(request))
    except netctl.NetError as e:
        return _json_error(str(e))
    log.info("%s@%s set %s to %s %s", user, ip, iface, data.get("mode"), data.get("addresses") or "")
    return web.json_response({"message": msg})


# ---------------------------------------------------------------- the box's own ports / saved connections (admins)
def _net_admin(request):
    cfg = request.app["hub"].cfg
    if not cfg.enable_net:
        return _json_error("network helper is disabled", 403)
    if not (auth.session_of(request) or {}).get("admin"):
        return _json_error("only administrators (wheel/sudo) can do this", 403)
    if not nmprofiles.have_nm():
        return _json_error("NetworkManager (nmcli) is not installed on this box")
    return None


def _box_host(request):
    host = request.headers.get("X-Forwarded-Host") or request.host or ""
    host = host.split(",")[0].strip()
    if host.startswith("["):
        return host[1:].split("]")[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def _ports(cfg):
    return [n for n in netctl.physical_ifaces() if not cfg.net_ifaces or n in cfg.net_ifaces]


async def _guarded(request, dev, new_fields, apply, summary_text, current_mode=None):
    """Run apply() (an async function returning (message, created uuids)) on
    dev. When people reach the box through dev, write the old settings down
    first and start the keep-or-undo timer. Returns the JSON reply."""
    cfg = request.app["hub"].cfg
    user, ip = client_identity(request, cfg)
    clients = _connected_clients(request)
    protected = (await nmprofiles.protected_ports(clients)).get(dev) if dev else None
    data = request["net_body"]
    route_risk = []
    if dev and not protected and new_fields and new_fields.get("default_route") and \
            new_fields.get("mode") in ("static", "dhcp-client") and \
            netctl._read("/sys/class/net/%s/carrier" % dev) == "1":
        # A default route on a port that had none can take the box's way out
        # away from the uplink: people who come in through a router would
        # lose it. Guard the change like one on the uplink.
        route_risk = await netctl.routed_clients(clients)
        if route_risk:
            protected = ["default route"] + route_risk
    verdict = await nmprofiles.assess(dev, new_fields, _box_host(request), ip, current_mode) if dev else \
        {"level": "info", "message": "Not active on any port, so nothing changes until it's used.", "new_url": None}
    if dev and not protected and not (new_fields and new_fields.get("mode") == "dhcp-server"):
        verdict = {"level": "info", "new_url": None,
                   "message": "Nobody reaches this box through %s, so nothing else is affected." % dev}
    elif route_risk:
        verdict = {"level": "warn", "new_url": None,
                   "message": "This gives %s a default route, so the box may start sending its traffic out of %s "
                              "instead of the uplink. People who reach it through a router (%s) could lose the "
                              "connection, so the old settings come back after %s unless someone keeps it."
                              % (dev, dev, ", ".join(route_risk), nmprofiles._wait_text())}
    if data.get("dry_run"):
        verdict["protected"] = protected or []
        verdict["guarded"] = bool(protected)
        return web.json_response(verdict)
    if protected and nmprofiles.GUARD.pending:
        return _json_error("Another network change (on %s) is waiting to be kept or undone first"
                           % nmprofiles.GUARD.pending.dev, 409)
    if protected and data.get("no_undo"):
        # The admin is moving the box to another network: apply for good.
        async def for_good():
            await asyncio.sleep(1.0)
            try:
                msg, _ = await apply()
                log.warning("%s@%s network (no undo): %s on %s: %s", user, ip, summary_text, dev, msg)
                nmprofiles.GUARD.last = {"text": "%s changed %s for good (%s): %s" % (user, dev, summary_text, msg),
                                         "ok": True, "time": time.time()}
            except Exception as e:
                log.warning("%s@%s network (no undo): %s on %s failed: %s", user, ip, summary_text, dev, e)
                nmprofiles.GUARD.last = {"text": "Changing %s (%s) failed: %s" % (dev, summary_text, e),
                                         "ok": False, "time": time.time()}
        asyncio.ensure_future(for_good())
        return web.json_response({"message": "Applying for good, with no undo. If this page stops answering, "
                                             "reach the box on its new network.", "level": verdict["level"],
                                  "assessment": verdict["message"], "no_undo": True})
    if not protected:
        try:
            msg, _ = await apply()
        except netctl.NetError as e:
            return _json_error(str(e))
        log.warning("%s@%s network: %s on %s: %s", user, ip, summary_text, dev or "-", msg)
        return web.json_response({"message": msg, "level": verdict["level"], "assessment": verdict["message"]})
    # People reach the box through dev: write the old settings down, answer
    # first (the change may cut this very request off), then apply.
    snap = await nmprofiles.GUARD.snapshot(dev, request.get("net_touch", []))
    p = nmprofiles.Pending(dev, user, ip, summary_text, snap, [], nmprofiles.CONFIRM_SECONDS, verdict.get("new_url"))
    try:
        nmprofiles.GUARD.start(p)
    except netctl.NetError as e:
        return _json_error(str(e), 409)

    async def later():
        await asyncio.sleep(1.0)
        try:
            msg, created = await apply()
        except netctl.NetError as e:
            p.created = request.get("net_created", [])
            await nmprofiles.GUARD.undo(p, why="it failed: %s" % e)
            return
        except Exception as e:
            log.exception("network change failed")
            p.created = request.get("net_created", [])
            await nmprofiles.GUARD.undo(p, why="it failed: %s" % e)
            return
        p.created = created
        p.applied = True
        nmprofiles.GUARD.save()
        p.result = msg
        log.warning("%s@%s network: %s on %s: %s", user, ip, summary_text, dev, msg)
    asyncio.ensure_future(later())
    return web.json_response({"message": "Applying\u2026", "level": verdict["level"], "assessment": verdict["message"],
                              "pending": p.view()})


async def _overlap_now(dev, f):
    """Refuse addresses on dev that overlap a subnet on another port, when the
    change takes effect now (dev has a link). A port with nothing plugged in
    may be set up for another network, which can reuse a subnet in use here."""
    if not dev or not f or f.get("mode") not in ("static", "dhcp-server") or not f.get("addresses"):
        return
    wireless = os.path.exists("/sys/class/net/%s/wireless" % dev)
    if not wireless and netctl._read("/sys/class/net/%s/carrier" % dev) != "1":
        return
    if wireless and not await nmprofiles.active_uuid(dev):
        return
    await netctl.check_overlap(dev, ",".join(f["addresses"]))


async def _no_other_dhcp_server(dev, old_uuid):
    """Before a saved connection in DHCP server mode starts on dev: the same
    check as the quick mode. If a DHCP server already answers there, put the
    port back as it was and refuse."""
    if netctl._read("/sys/class/net/%s/carrier" % dev) != "1":
        return
    offered = await netctl.dhcp_server_on(dev)
    if not offered:
        return
    if old_uuid:
        await netctl.run("nmcli", "connection", "up", old_uuid, "ifname", dev, timeout=60)
    else:
        await netctl.run("nmcli", "device", "disconnect", dev)
    raise netctl.NetError("Refused: a DHCP server already answers on %s (it offered %s), so the port is on a network "
                          "that has one, probably the LAN. Serving DHCP there would hand out wrong addresses to "
                          "other machines. %s was left as it was." % (dev, offered, dev))


async def api_net_port(request):
    """Change the settings of the connection active on a port (admins)."""
    err = _net_admin(request)
    if err is not None:
        return err
    cfg = request.app["hub"].cfg
    dev = request.match_info["iface"]
    if dev not in _ports(cfg):
        return _json_error("unknown port: %s" % dev)
    data = request["net_body"] = await _body(request)
    try:
        f = nmprofiles.clean_fields(data, _ports(cfg))
    except netctl.NetError as e:
        return _json_error(str(e))
    uuid = await nmprofiles.active_uuid(dev)
    wireless = os.path.exists("/sys/class/net/%s/wireless" % dev)
    if wireless and f["mode"] == "dhcp-server":
        return _json_error("DHCP server mode isn't available on a Wi-Fi port here")
    saved = None
    if not uuid:
        saved = await nmprofiles.saved_for_port(dev, netctl.mac_of(dev))
        if wireless and not saved:
            return _json_error("%s isn't connected to a Wi-Fi network. Add one under Saved connections." % dev)
    try:
        await _overlap_now(dev, f)
    except netctl.NetError as e:
        return _json_error(str(e))
    current_mode = None
    if uuid:
        request["net_touch"] = [uuid]
        try:
            current_mode = nmprofiles._profile_view(await nmprofiles._show(uuid))["mode"]
        except netctl.NetError:
            pass

    async def apply():
        created = []
        if f["mode"] == "off":
            # Keep the connection's settings; just take the port down and stop
            # the connection starting by itself. Picking a mode again (or
            # Saved connections > Use) brings it back.
            target = uuid or (saved and saved["uuid"])
            tname = (saved["name"] if saved and not uuid else None)
            if target:
                await nmprofiles._nm("connection", "modify", target, "connection.autoconnect", "no")
                if not tname:
                    try:
                        tname = nmprofiles._profile_view(await nmprofiles._show(target))["name"]
                    except netctl.NetError:
                        tname = None
            await nmprofiles.disconnect(dev)
            return "%s is off.%s" % (dev, " %s keeps its settings but won't start by itself; pick a mode here or "
                                          "use Saved connections > Use to bring it back." % tname if tname else ""), created
        u = uuid or (saved and saved["uuid"])
        if u:
            await nmprofiles._nm("connection", "modify", u, *nmprofiles.nm_args(f))
        else:
            name = f["name"] or dev
            out = await nmprofiles._nm("connection", "add", "type", "ethernet", "ifname", dev, "con-name", name,
                                       *nmprofiles.nm_args(f))
            m = re.search(r"\(([0-9a-f-]{36})\)", out)
            u = m.group(1) if m else name
            created.append(u)
            request["net_created"] = created
        name = saved["name"] if saved and not uuid else None
        if not uuid:
            # A port turned off by hand stays blocked from connecting by
            # itself (until a reboot); this lifts that.
            await netctl.run("nmcli", "device", "set", dev, "autoconnect", "yes")
        if not wireless and netctl._read("/sys/class/net/%s/carrier" % dev) != "1":
            # Nothing plugged in: saved now, started by NetworkManager when a cable is.
            return "Saved%s. %s has no cable plugged in, so it starts as %s when one is." % (
                " in " + name if name else "", dev, nmprofiles.summary(f)), created
        rc, out, e = await netctl.run("nmcli", "connection", "up", u, "ifname", dev, timeout=60)
        if rc != 0:
            if name and wireless:
                return "Saved in %s. It isn't in range now; %s joins it when it is." % (name, dev), created
            raise netctl.NetError((e or out).strip() or "couldn't bring %s up" % dev)
        return "%s is now %s." % (dev, nmprofiles.summary(f)), created
    return await _guarded(request, dev, f, apply, "%s set to %s" % (dev, nmprofiles.summary(f)), current_mode)


async def api_net_profile_save(request):
    """Add (no uuid) or change a saved connection (admins)."""
    err = _net_admin(request)
    if err is not None:
        return err
    cfg = request.app["hub"].cfg
    data = request["net_body"] = await _body(request)
    uuid = request.match_info.get("uuid")
    try:
        f = nmprofiles.clean_fields(data, _ports(cfg))
        if not f["name"]:
            raise netctl.NetError("Give the connection a name")
        cur = nmprofiles._profile_view(await nmprofiles._show(uuid)) if uuid else None
        if cur and cur["type"] != f["type"]:
            raise netctl.NetError("A saved connection can't change between Ethernet and Wi-Fi; add a new one")
        wifi = f["type"] == "wifi"
        if wifi:
            # A new security type needs its password, not the old one's.
            wargs = nmprofiles.wifi_args(f, new=not cur or cur["security"] != f["security"])
            if f["iface"] and not os.path.exists("/sys/class/net/%s/wireless" % f["iface"]):
                raise netctl.NetError("%s isn't a Wi-Fi port" % f["iface"])
        elif f["iface"] and os.path.exists("/sys/class/net/%s/wireless" % f["iface"]):
            raise netctl.NetError("%s is a Wi-Fi port; choose Wi-Fi as the type" % f["iface"])
        if any(p["name"] == f["name"] and p["uuid"] != uuid for p in await nmprofiles.list_profiles()):
            raise netctl.NetError("A connection called %s exists already" % f["name"])
    except netctl.NetError as e:
        return _json_error(str(e))
    dev = cur["device"] if cur and cur["active"] else None
    if dev:
        request["net_touch"] = [uuid]
        try:
            await _overlap_now(dev, f)
        except netctl.NetError as e:
            return _json_error(str(e))

    async def apply():
        base = ["connection.id", f["name"], "connection.interface-name", f["iface"]]
        if uuid and dev and f["mode"] == "dhcp-server" and cur["mode"] != "dhcp-server":
            await _no_other_dhcp_server(dev, uuid)
        if uuid:
            if wifi:
                base += wargs
                if f["security"] == "none":
                    base += ["remove", "802-11-wireless-security"]
            await nmprofiles._nm("connection", "modify", uuid, *(base + nmprofiles.nm_args(f)))
            if wifi and f["security"] != "wpa-eap" and cur["security"] == "wpa-eap":
                await nmprofiles._nm("connection", "modify", uuid, "remove", "802-1x")
            if dev:
                rc, out, e = await netctl.run("nmcli", "connection", "up", uuid, "ifname", dev, timeout=60)
                if rc != 0:
                    raise netctl.NetError((e or out).strip() or "couldn't bring it up again")
                return "Saved %s and applied it on %s." % (f["name"], dev), []
            return "Saved %s." % f["name"], []
        args = ["connection", "add", "type", "wifi" if wifi else "ethernet", "con-name", f["name"]]
        args += ["ifname", f["iface"]] if f["iface"] else []
        tail = (["ssid", f["ssid"]] + wargs if wifi else []) + nmprofiles.nm_args(f)
        rc, out, e = await netctl.run("nmcli", *(args + tail))
        if rc != 0 and not f["iface"] and "ifname" in (e + out).lower():
            rc, out, e = await netctl.run("nmcli", *(args + ["ifname", "*"] + tail))
        if rc != 0:
            raise netctl.NetError((e or out).strip() or "nmcli failed")
        m = re.search(r"\(([0-9a-f-]{36})\)", out)
        if f["iface"] and f["autoconnect"] and not await nmprofiles.active_uuid(f["iface"]):
            await netctl.run("nmcli", "device", "set", f["iface"], "autoconnect", "yes")
        if m and f["autoconnect"]:
            await asyncio.sleep(2)
            try:
                now = nmprofiles._profile_view(await nmprofiles._show(m.group(1)))
            except netctl.NetError:
                now = {}
            if now.get("active"):
                return ("Added %s. NetworkManager started it on %s right away, because that port was free and "
                        "Connect automatically is on." % (f["name"], now["device"])), []
        if wifi and f["autoconnect"]:
            return "Added %s. The box joins %s by itself whenever it's in range and Wi-Fi isn't already connected." % (
                f["name"], f["ssid"]), []
        return "Added %s." % f["name"], []
    return await _guarded(request, dev, f, apply, "%s saved as %s" % (f["name"], nmprofiles.summary(f)),
                          cur["mode"] if cur else None)


async def api_net_profile_action(request):
    """Activate (up), deactivate (down) or delete a saved connection (admins)."""
    err = _net_admin(request)
    if err is not None:
        return err
    cfg = request.app["hub"].cfg
    uuid, action = request.match_info["uuid"], request.match_info["action"]
    data = request["net_body"] = await _body(request) if request.method == "POST" else {}
    try:
        cur = nmprofiles._profile_view(await nmprofiles._show(uuid))
    except netctl.NetError as e:
        return _json_error(str(e))
    fields = {"mode": cur["mode"] if cur["mode"] in nmprofiles.MODES else "dhcp-client",
              "addresses": [a.strip() for a in cur["addresses"].split(",") if a.strip()],
              "gateway": cur["gateway"], "dns": [], "default_route": cur["default_route"]}
    if action == "delete":
        if cur["active"]:
            prot = (await nmprofiles.protected_ports(_connected_clients(request))).get(cur["device"])
            if prot:
                return _json_error("%s is in use on %s, which people reach this box through. Switch %s to another "
                                   "connection first." % (cur["name"], cur["device"], cur["device"]))
        try:
            await nmprofiles._nm("connection", "delete", uuid)
        except netctl.NetError as e:
            return _json_error(str(e))
        user, ip = client_identity(request, cfg)
        log.warning("%s@%s deleted network connection %s", user, ip, cur["name"])
        return web.json_response({"message": "Deleted %s." % cur["name"]})
    if action == "up":
        dev = str(data.get("iface") or cur["iface"] or "")
        if dev not in _ports(cfg):
            return _json_error("Pick the port to use %s on" % cur["name"])
        if fields["mode"] in ("static", "dhcp-server") and fields["addresses"]:
            try:
                await netctl.check_overlap(dev, ",".join(fields["addresses"]))
            except netctl.NetError as e:
                return _json_error(str(e))
        if cur["mode"] == "dhcp-client" and cur["type"] != "wifi" and \
                netctl._read("/sys/class/net/%s/carrier" % dev) != "1":
            return _json_error("%s has no cable, and %s gets its address by DHCP, so NetworkManager can only start it "
                               "once a cable is plugged in. Plug one in and press Use again. (A static-IP connection "
                               "can start without a cable.)" % (dev, cur["name"]))
        cm = None
        old = await nmprofiles.active_uuid(dev)
        if old:
            try:
                cm = nmprofiles._profile_view(await nmprofiles._show(old))["mode"]
            except netctl.NetError:
                pass

        async def apply():
            if cur["mode"] == "dhcp-server" and old != uuid:
                await _no_other_dhcp_server(dev, old)
            rc, out, e = await netctl.run("nmcli", "connection", "up", uuid, "ifname", dev, timeout=60)
            if rc != 0:
                raise netctl.NetError((e or out).strip() or "couldn't bring it up")
            return "%s is active on %s." % (cur["name"], dev), []
        same = cm if (old == uuid) else None
        return await _guarded(request, dev, fields, apply, "%s activated on %s" % (cur["name"], dev), same)
    if action == "down":
        if not cur["active"]:
            return _json_error("%s isn't active" % cur["name"])
        dev = cur["device"]

        async def apply():
            # disconnect, not "connection down": that would let another saved
            # connection start on the port by itself
            await nmprofiles.disconnect(dev)
            return "%s is off (%s was disconnected)." % (dev, cur["name"]), []
        return await _guarded(request, dev, None, apply, "%s turned off on %s" % (cur["name"], dev))
    return _json_error("unknown action", 404)


async def api_net_wifi(request):
    """Wi-Fi networks a wireless port can see (admins)."""
    err = _net_admin(request)
    if err is not None:
        return err
    dev = request.match_info["iface"]
    if dev not in _ports(request.app["hub"].cfg) or not os.path.exists("/sys/class/net/%s/wireless" % dev):
        return _json_error("%s isn't a Wi-Fi port" % dev)
    try:
        return web.json_response({"networks": await nmprofiles.wifi_networks(dev)})
    except netctl.NetError as e:
        return _json_error(str(e))


async def api_net_pending(request):
    err = _net_admin(request)
    if err is not None:
        return err
    g = nmprofiles.GUARD
    if request.method == "POST":
        user, ip = client_identity(request, request.app["hub"].cfg)
        what = request.match_info.get("what")
        try:
            if what == "keep":
                g.keep(user)
            elif what == "undo":
                await g.undo(why="%s undid it" % user)
            else:
                return _json_error("unknown action", 404)
        except netctl.NetError as e:
            return _json_error(str(e))
    return web.json_response({"pending": g.pending.view() if g.pending else None, "last_change": g.last})


async def api_net_scan(request):
    cfg = request.app["hub"].cfg
    if not cfg.enable_net:
        return _json_error("network helper is disabled", 403)
    try:
        return web.json_response(await netctl.scan(request.match_info["iface"], cfg.net_ifaces))
    except netctl.NetError as e:
        return _json_error(str(e))


def _admin_only(request):
    cfg = request.app["hub"].cfg
    sess = auth.session_of(request) or {}
    if not cfg.enable_system:
        return _json_error("system controls are disabled on this server", 403)
    if not sess.get("admin"):
        return _json_error("only administrators (wheel/sudo) can do this", 403)
    return None


async def api_system(request):
    err = _admin_only(request)
    if err is not None:
        return err
    return web.json_response(await system.status())


async def api_system_action(request):
    err = _admin_only(request)
    if err is not None:
        return err
    action = request.match_info["action"]
    cfg = request.app["hub"].cfg
    user, ip = client_identity(request, cfg)
    data = await _body(request)
    if action == "settings":
        try:
            s = system.save_settings(data)
        except OSError as e:
            return _json_error("couldn't save: %s" % e, 500)
        log.info("%s@%s changed system settings: %s", user, ip, s)
        return web.json_response({"ok": True, "settings": s})
    if action == "logind":
        key, val = str(data.get("key") or ""), str(data.get("value") or "")
        if key not in system.LOGIND_KEYS or val not in system.LOGIND_VALUES:
            return _json_error("unknown button setting")
        action = "logind-%s-%s" % (key, val)
    elif action == "factory-reset":
        pw = str(data.get("admin_password") or "")
        if cfg.auth_mode == "pam":
            if not pw:
                return _json_error("enter your own password to confirm")
            res = await auth.helper_check(cfg.auth_socket, user, pw)
            if not res.get("ok"):
                log.warning("%s@%s System Default refused: wrong password", user, ip)
                return _json_error("that password isn't right", 403)
        action = "factory-reset" + ("-uplink" if data.get("uplink") else "") + ("-env" if data.get("env") else "")
    elif action not in system.ACTIONS:
        return _json_error("unknown action", 404)
    ok, msg = await system.start(action)
    log.warning("%s@%s requested system action %s: %s", user, ip, action, msg)
    if ok and action.startswith("factory-reset"):
        for s in list(request.app["hub"].sessions.values()):
            await s.broadcast_status("%s is resetting the console server to System Default; it will reboot" % user)
    if ok and action in ("reboot", "poweroff", "update-reboot", "update-poweroff"):
        for s in list(request.app["hub"].sessions.values()):
            note = "The console server is going down (%s by %s)" % (system.ACTIONS[action].lower(), user)
            if action.startswith("update"):
                note += " after installing updates"
            await s.broadcast_status(note)
    if ok and action == "app-update":
        for s in list(request.app["hub"].sessions.values()):
            await s.broadcast_status("webconsole is being updated by %s; it will restart in a moment" % user)
    return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 500)


def _console_users(cfg):
    """Members of the console users group, with whether each can be managed."""
    import grp
    import pwd
    try:
        g = grp.getgrnam(cfg.users_group)
    except KeyError:
        return None
    names = set(g.gr_mem) | {p.pw_name for p in pwd.getpwall() if p.pw_gid == g.gr_gid}
    admin_members = set()
    for a in cfg.admin_groups:
        try:
            ag = grp.getgrnam(a)
        except KeyError:
            continue
        admin_members |= set(ag.gr_mem) | {p.pw_name for p in pwd.getpwall() if p.pw_gid == ag.gr_gid}
    out = []
    for n in sorted(names):
        try:
            p = pwd.getpwnam(n)
        except KeyError:
            continue
        out.append({"user": n, "created_here": p.pw_gecos.split(",")[0] == "webconsole user",
                    "admin": n in admin_members})
    return out


async def api_users(request):
    err = _admin_only(request)
    if err is not None:
        return err
    cfg = request.app["hub"].cfg
    users = _console_users(cfg)
    if users is None:
        return _json_error("group %s doesn't exist; rerun install.sh" % cfg.users_group, 500)
    return web.json_response({"group": cfg.users_group, "users": users})


async def api_users_change(request):
    err = _admin_only(request)
    if err is not None:
        return err
    cfg = request.app["hub"].cfg
    sess = auth.session_of(request) or {}
    actor = sess.get("user")
    if not actor or cfg.auth_mode != "pam":
        return _json_error("user management needs PAM logins", 403)
    data = await _body(request)
    req = {"admin": actor, "admin_password": str(data.get("admin_password") or ""),
           "op": data.get("op"), "user": str(data.get("user") or "").strip(),
           "password": str(data.get("password") or "")}
    if not req["admin_password"]:
        return _json_error("enter your own password to confirm")
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(cfg.users_socket), 5)
    except (OSError, asyncio.TimeoutError) as e:
        return _json_error("user management service unavailable (%s); rerun install.sh" % e, 500)
    try:
        writer.write((json.dumps(req) + "\n").encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), 60)
        res = json.loads(line.decode() or "{}")
    except (OSError, ValueError, asyncio.TimeoutError) as e:
        return _json_error("user management service error: %s" % e, 500)
    finally:
        writer.close()
    user, ip = client_identity(request, cfg)
    log.warning("%s@%s users %s %s -> %s", user, ip, req["op"], req["user"],
                res.get("message") or res.get("error"))
    if not res.get("ok"):
        return _json_error(res.get("error") or "failed")
    if req["op"] in ("delete", "passwd"):
        # log that person out everywhere; open terminals are closed by the kicker
        sessions = request.app["sessions"]
        for tok, s in list(sessions.items.items()):
            if s.get("user") == req["user"]:
                sessions.drop(tok)
    return web.json_response({"ok": True, "message": res.get("message", "")})


async def ws_handler(request):
    hub = request.app["hub"]
    cfg = hub.cfg
    q = request.query
    user, ip = client_identity(request, cfg)
    mode = q.get("mode", "control")  # control | view | takeover
    is_admin = bool((auth.session_of(request) or {}).get("admin"))

    ws = web.WebSocketResponse(heartbeat=25, max_msg_size=1 << 20)
    await ws.prepare(request)

    async def fail(msg, code="error", **extra):
        payload = {"type": code, "message": msg}
        payload.update(extra)
        await ws.send_str(json.dumps(payload))
        await ws.close()
        return ws

    # Work out what to open: a session key plus a factory for a new Session.
    if q.get("target"):
        if not cfg.enable_targets:
            return await fail("Network targets are disabled on this server.")
        t = for_user(hub.targets.get(q["target"]), user)
        if not t:
            return await fail("That saved connection no longer exists.")
        key = session_key(t) or "conn:" + secrets.token_hex(6)
        name = t.get("name") or t["host"]
        jump = None
        if t.get("jump"):
            jump = for_user(hub.targets.get(t["jump"]), user)
            if not jump or jump.get("kind") != "ssh":
                return await fail("The jump host saved with %s no longer exists. Edit the connection and pick another." % name)

        def factory():
            return Session(hub, key, name, make_channel(t, cfg.state_dir, sftp=cfg.enable_sftp, jump=jump), target=t,
                           console_id=None if t.get("temporary") else "t:" + t["id"], creds=login_creds(t, jump))
        desc = "%s %s" % (t["kind"], t["host"])
    else:
        port_id = q.get("port", "")
        device = resolve_port(port_id, cfg.port_globs)
        if not device:
            return await fail("Unknown or disallowed port: %s" % port_id)
        key, name = device, os.path.basename(device)
        try:
            settings = SerialSettings(
                baud=q.get("baud", cfg.default_baud),
                data_bits=q.get("data_bits", 8), parity=q.get("parity", "none"),
                stop_bits=q.get("stop_bits", 1), flow=q.get("flow", "none"))
        except ValueError as e:
            return await fail(str(e))

        def factory():
            return Session(hub, key, name,
                           SerialChannel(device, settings, use_uucp_locks=cfg.uucp_locks),
                           device=device, settings=settings, console_id=autoreply.serial_console_id(device))
        desc = "%s (%s)" % (device, settings.short())

    async with hub.lock:
        session = hub.sessions.get(key)
        if session is None:
            if mode == "view":
                return await fail("Nobody has %s open, so there is nothing to watch." % name)
            session = factory()
            try:
                session.open()
            except PortBusy as e:
                return await fail(str(e), code="busy", session=None)
            except (SerialError, ChannelError, OSError) as e:
                return await fail(str(e))
            hub.sessions[key] = session
            client = Client(ws, user, ip, "control", admin=is_admin)
            log.info("%s@%s opened %s", user, ip, desc)
        else:
            ctl = session.controller
            if mode == "control" and ctl is not None:
                me = Client(None, user, ip, "view", admin=is_admin)
                return await fail(
                    "%s is in use by %s from %s" % (session.label, ctl.user, ctl.ip),
                    code="busy", session=session.status(),
                    allow_view=cfg.allow_view, allow_takeover=cfg.allow_takeover,
                    can_force=can_force(me, ctl))
            if mode == "view" and not cfg.allow_view:
                return await fail("Watching sessions is disabled on this server.")
            # "takeover" joins as a watcher, then takes control (admin over a
            # console user, or the same person) or asks the owner for it.
            client = Client(ws, user, ip, "control" if mode == "control" else "view", admin=is_admin)
        client.token = request.cookies.get(auth.COOKIE)
        await session.add(client)

    await session.broadcast_status("%s joined (%s)" % (user, client.role))
    if mode == "takeover" and client.role != "control":
        await session.request_control(client)

    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                if session.xfer is not None:
                    await ws.send_str(json.dumps({"type": "error", "message": "A file transfer is running. Wait for it or press Cancel."}))
                elif client.role == "control" and not session.closed:
                    try:
                        await session.write(msg.data)
                    except (SerialError, ChannelError, OSError) as e:
                        await ws.send_str(json.dumps({"type": "error", "message": str(e)}))
            elif msg.type == WSMsgType.TEXT:
                try:
                    cmd = json.loads(msg.data)
                except ValueError:
                    continue
                if isinstance(cmd, dict):
                    await handle_command(session, client, cmd)
            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                break
    finally:
        await session.remove(client)
    return ws


async def handle_command(session, client, cmd):
    t = cmd.get("type")
    ch = session.channel

    async def reply(**kw):
        await session._safe_send(client, json.dumps(kw))

    if t == "ping":
        return await reply(type="pong")
    if t == "take_control":
        return await session.request_control(client)
    if t == "control_answer":
        return await session.answer_request(client, str(cmd.get("id", "")), bool(cmd.get("allow")))
    if t == "release_control":
        if client.role == "control":
            client.role = "view"
            await session.broadcast_status("%s released control" % client.user)
            if session.pending:
                await session.control_freed()
        return
    if t in ("xfer_start", "xfer_cancel"):
        if client.role != "control":
            return await reply(type="error", message="Take control first.")
        try:
            if t == "xfer_start":
                await session.start_transfer(client, str(cmd.get("proto")), "receive" if cmd.get("dir") == "receive" else "send",
                                             str(cmd.get("name") or ""))
            else:
                await session.cancel_transfer(client)
        except (ValueError, share.ShareError, OSError) as e:
            await reply(type="error", message=str(e))
        return
    if client.role != "control":
        if t in ("resize", "get_lines"):
            return
        return await reply(type="error", message="You are watching read-only. Take control first.")
    try:
        if t == "break":
            await session.send_break(cmd.get("ms", 300))
            log.info("%s sent BREAK on %s", client.user, session.label)
            await session.broadcast_status("%s sent BREAK" % client.user)
        elif t == "resize":
            ch.resize(cmd.get("cols", 80), cmd.get("rows", 24))
        elif t == "lines":
            ch.set_lines(dtr=cmd.get("dtr"), rts=cmd.get("rts"))
            await reply(type="lines", supported=True, **ch.get_lines())
        elif t == "get_lines":
            try:
                await reply(type="lines", supported=True, **ch.get_lines())
            except OSError:
                # pseudo-terminals, network sessions, adapters without modem lines
                await reply(type="lines", supported=False)
        elif t == "settings" and session.kind == "serial":
            s = SerialSettings(**{k: cmd[k] for k in
                                  ("baud", "data_bits", "parity", "stop_bits", "flow") if k in cmd})
            ch.apply(s)
            session.settings = s
            await session.broadcast_status("%s changed settings to %s" % (client.user, s.short()))
    except (ValueError, TypeError) as e:
        await reply(type="error", message=str(e))
    except (SerialError, ChannelError, OSError) as e:
        await reply(type="error", message=str(e))


# ---------------------------------------------------------------- network scanner
def _scan_guard(request):
    cfg = request.app["hub"].cfg
    if not cfg.enable_scan:
        raise web.HTTPForbidden(text=json.dumps({"error": "The network scanner is turned off on this server."}),
                                content_type="application/json")
    return cfg, request.app["hub"].scanner


async def _scan_allowed(request, cfg, addrs, data):
    """Console users may scan only the subnets of spare ports; a scan that
    reaches the LAN is for administrators, after a warning."""
    if not await scanner.is_lan(addrs, cfg.net_ifaces):
        return None
    if not (auth.session_of(request) or {}).get("admin"):
        return _json_error("Only administrators can scan the LAN (anything outside the spare ports' subnets).", 403)
    if not data.get("confirm_lan"):
        return web.json_response({"confirm_lan": True, "error": "This scan reaches the LAN."}, status=409)
    return None


async def api_scan(request):
    cfg, sc = _scan_guard(request)
    cur = sc.current
    return web.json_response({"subnets": await scanner.subnets(cfg.net_ifaces),
                              "admin": bool((auth.session_of(request) or {}).get("admin")),
                              "tcp_ports": scanner.TCP_PORTS, "max_prefix": scanner.MAX_PREFIX,
                              "scan": cur.summary() if cur else None})


async def api_scan_start(request):
    cfg, sc = _scan_guard(request)
    data = await _body(request)
    user, ip = client_identity(request, cfg)
    try:
        label, addrs = scanner.parse_target(data.get("cidr"))
        refused = await _scan_allowed(request, cfg, addrs, data)
        if refused is not None:
            return refused
        scan = await sc.start(label, user, cfg.net_ifaces, data.get("iface"))
    except scanner.ScanError as e:
        return _json_error(str(e))
    log.warning("%s@%s started a network scan of %s", user, ip, scan.cidr)
    return web.json_response({"scan": scan.summary()})


async def api_scan_recheck(request):
    cfg, sc = _scan_guard(request)
    data = await _body(request)
    user, ip = client_identity(request, cfg)
    try:
        _, addrs = scanner.parse_target(data.get("ip"))
        if len(addrs) != 1:
            raise scanner.ScanError("Re-check takes one address")
        refused = await _scan_allowed(request, cfg, addrs, dict(data, confirm_lan=True))
        if refused is not None:
            return refused
        host = await sc.recheck(str(addrs[0]), user)
    except scanner.ScanError as e:
        return _json_error(str(e))
    log.info("%s@%s re-checked %s", user, ip, data.get("ip"))
    return web.json_response({"host": host, "scan": sc.current.summary() if sc.current else None})


async def api_saved_scans(request):
    _scan_guard(request)
    hub = request.app["hub"]
    is_admin = bool((auth.session_of(request) or {}).get("admin"))
    out = []
    for s in hub.saved_scans.list():
        p = dict(s)
        p["can_edit"] = may_change(s, is_admin)
        out.append(p)
    return web.json_response({"scans": out})


async def api_saved_scan_save(request):
    cfg, _ = _scan_guard(request)
    hub = request.app["hub"]
    data = await _body(request)
    sid = request.match_info.get("sid")
    is_admin = bool((auth.session_of(request) or {}).get("admin"))
    user, ip = client_identity(request, cfg)
    old = hub.saved_scans.items.get(sid) if sid else None
    if sid and not old:
        return _json_error("That saved scan no longer exists.", 404)
    if old and not may_change(old, is_admin):
        return _json_error("Only administrators can change scans an administrator saved.", 403)
    try:
        s = hub.saved_scans.upsert(data, sid, owner=user, owner_admin=is_admin)
    except scanner.ScanError as e:
        return _json_error(str(e))
    except OSError as e:
        return _json_error("cannot save: %s" % e, 500)
    log.info("%s@%s saved scan %s (%s)", user, ip, s["name"], s["target"])
    return web.json_response({"scan": s})


async def api_saved_scan_delete(request):
    cfg, _ = _scan_guard(request)
    hub = request.app["hub"]
    s = hub.saved_scans.items.get(request.match_info["sid"])
    if not s:
        return _json_error("That saved scan no longer exists.", 404)
    if not may_change(s, bool((auth.session_of(request) or {}).get("admin"))):
        return _json_error("Only administrators can delete scans an administrator saved.", 403)
    hub.saved_scans.delete(s["id"])
    user, ip = client_identity(request, cfg)
    log.info("%s@%s deleted saved scan %s", user, ip, s["name"])
    return web.json_response({"ok": True})


async def api_scan_cancel(request):
    _, sc = _scan_guard(request)
    sc.cancel()
    return web.json_response({"ok": True})


# ---------------------------------------------------------------- tools: ping, traceroute, port check
_tools_running = collections.Counter()


async def api_tool_run(request):
    """ping / traceroute, streamed back as plain text while it runs."""
    hub = request.app["hub"]
    tool = request.match_info["tool"]
    data = await _body(request)
    user, ip = client_identity(request, hub.cfg)
    try:
        argv = nettools.command(tool, data)
    except nettools.ToolError as e:
        return _json_error(str(e))
    if _tools_running[user] >= 2 or sum(_tools_running.values()) >= nettools.MAX_RUNNING:
        return _json_error("Too many tools running at once. Wait for one to finish.", 429)
    log.info("%s@%s ran %s", user, ip, " ".join(argv))
    resp = web.StreamResponse(headers={"Content-Type": "text/plain; charset=utf-8", "X-Accel-Buffering": "no"})
    await resp.prepare(request)

    async def write(chunk):
        await resp.write(chunk)
    _tools_running[user] += 1
    try:
        await write(("$ %s\n" % " ".join(argv)).encode())
        rc = await nettools.run_command(argv, write)
        if rc and tool == "ping":
            await write(b"\n(no reply)\n" if rc == 1 else b"")
    except (ConnectionResetError, asyncio.CancelledError):
        raise
    except OSError as e:
        await write(("cannot run %s: %s\n" % (argv[0], e.strerror or e)).encode())
    finally:
        _tools_running[user] -= 1
        if _tools_running[user] <= 0:
            del _tools_running[user]
    await resp.write_eof()
    return resp


async def api_tool_tcp(request):
    hub = request.app["hub"]
    data = await _body(request)
    user, ip = client_identity(request, hub.cfg)
    try:
        res = await nettools.tcp_check(data)
    except nettools.ToolError as e:
        return _json_error(str(e))
    log.info("%s@%s port check %s:%s -> %s", user, ip, data.get("host"), data.get("port"), res["state"])
    return web.json_response(res)


# ---------------------------------------------------------------- device web pages through the box
def _webproxy(request):
    wp = request.app.get("webproxy")
    if wp is None:
        raise web.HTTPNotFound(text=json.dumps({"error": "Web pages through the box are turned off on this server."}),
                               content_type="application/json")
    return wp


async def api_webproxy(request):
    wp = _webproxy(request)
    return web.json_response({"slots": wp.list(), "error": wp.error, "idle_minutes": webproxy.IDLE // 60})


async def api_webproxy_route(request):
    """Should the browser open this device directly, or through the box?
    Directly when the device is on the uplink (LAN) port's subnet or on the
    browser's own subnet; through the box for spare ports and anything else."""
    cfg = request.app["hub"].cfg
    host = request.query.get("host", "")
    _, client_ip = client_identity(request, cfg)
    try:
        infos = await asyncio.get_event_loop().getaddrinfo(host, None, family=socket.AF_INET)
        ip = ipaddress.ip_address(infos[0][4][0])
    except (socket.gaierror, ValueError, IndexError, UnicodeError):
        return web.json_response({"direct": False, "why": "doesn't resolve on this box"})
    try:
        client = ipaddress.ip_address((client_ip or "").split("%")[0])
    except ValueError:
        client = None
    ups = set(await netctl.uplinks())
    for sn in await scanner.subnets(cfg.net_ifaces):
        net = ipaddress.ip_network(sn["subnet"])
        if ip not in net:
            continue
        if client is not None and client in net:
            return web.json_response({"direct": True, "why": "your computer is on the same subnet"})
        if sn["iface"] in ups:
            return web.json_response({"direct": True, "why": "it's on the LAN (%s)" % sn["iface"]})
        return web.json_response({"direct": False, "why": "it's on spare port %s" % sn["iface"]})
    return web.json_response({"direct": False, "why": "no port of this box is on its subnet"})


async def api_webproxy_open(request):
    wp = _webproxy(request)
    data = await _body(request)
    user, ip = client_identity(request, request.app["hub"].cfg)
    try:
        slot = await wp.open(data.get("scheme"), data.get("host"), data.get("port"), str(data.get("label") or ""), user)
    except webproxy.ProxyError as e:
        return _json_error(str(e))
    log.info("%s@%s opened the web page of %s on slot %d (port %d)", user, ip, slot.origin(), slot.n, slot.public_port)
    return web.json_response({"slot": slot.info()})


async def api_webproxy_close(request):
    wp = _webproxy(request)
    try:
        n = int(request.match_info["n"])
    except ValueError:
        return _json_error("bad slot")
    return web.json_response({"closed": wp.close(n)})


# ---------------------------------------------------------------- file share (TFTP / HTTP / XMODEM)
def _share(request):
    sh = request.app["hub"].share
    if sh is None:
        raise web.HTTPNotFound(text=json.dumps({"error": "The file share is turned off on this server."}),
                               content_type="application/json")
    return sh


async def _box_addresses():
    out = []
    for e in await netctl._ip_json("addr", "show"):
        if e.get("ifname") in (None, "lo"):
            continue
        for a in e.get("addr_info", []):
            if a.get("family") == "inet":
                out.append({"iface": e["ifname"], "ip": a["local"]})
    return out


async def api_share(request):
    sh = _share(request)
    cfg = request.app["hub"].cfg
    from . import sshshare
    o = sh.owner or {}
    return web.json_response({
        "files": sh.list(), "free": sh.free(), "serving": sh.serving(),
        "owner": {"user": o.get("user"), "since": o.get("since")} if sh.serving() else None,
        "draining": sh.draining if sh.serving() else None, "running_transfers": len(sh.running()),
        "allow_write": bool(sh.state.get("allow_write")),
        "protocols": sh.state["protocols"], "running": sh.status(), "errors": sh.errors,
        "ports": {"tftp": cfg.tftp_port, "ftp": cfg.ftp_port, "ftp_pasv": list(cfg.ftp_pasv_ports),
                  "sftp": cfg.sftp_port},
        "sftp_available": sshshare.AVAILABLE, "nfs_installed": share.nfs_installed(),
        "sftp_fingerprints": sh.sftp.fingerprints() if sh.sftp else [],
        "dir": sh.dir, "auth_mode": cfg.auth_mode,
        "transfers": sh.transfers[:15], "addresses": await _box_addresses(), "now": time.time()})


async def api_share_settings(request):
    sh = _share(request)
    data = await _body(request)
    user, ip = client_identity(request, request.app["hub"].cfg)
    if isinstance(data.get("protocols"), dict):
        for k, v in data["protocols"].items():
            if k in share.PROTOCOLS:
                sh.state["protocols"][k] = bool(v)
    if "allow_write" in data:
        sh.state["allow_write"] = bool(data["allow_write"])
    if "serving" in data:
        if data["serving"]:
            sh.turn_on(user, ip, request.cookies.get(auth.COOKIE))
        else:
            sh.turn_off()
    sh.save_state()
    await sh.apply()
    log.warning("%s@%s set file serving %s (%s), device uploads %s", user, ip,
                "on" if sh.serving() else "off",
                " ".join(k for k in share.PROTOCOLS if sh.state["protocols"].get(k)),
                "on" if sh.state.get("allow_write") else "off")
    return await api_share(request)


async def api_share_upload(request):
    sh = _share(request)
    user, ip = client_identity(request, request.app["hub"].cfg)
    try:
        name = share.safe_name(request.query.get("name"))
    except share.ShareError as e:
        return _json_error(str(e))
    path = os.path.join(sh.dir, name)
    if os.path.exists(path) and request.query.get("overwrite") != "1":
        return web.json_response({"exists": True, "error": name + " already exists"}, status=409)
    part = path + ".part"
    n = 0
    try:
        with open(part, "wb") as f:
            async for chunk in request.content.iter_chunked(256 * 1024):
                f.write(chunk)
                n += len(chunk)
        os.replace(part, path)
    except (OSError, asyncio.CancelledError) as e:
        try:
            os.unlink(part)
        except OSError:
            pass
        if isinstance(e, asyncio.CancelledError):
            raise
        return _json_error("Couldn't save %s: %s" % (name, e.strerror or e))
    log.info("%s@%s put %s in the file share (%d bytes)", user, ip, name, n)
    return web.json_response({"ok": True, "name": name, "size": n})


async def api_share_file(request):
    sh = _share(request)
    try:
        path = sh.path(request.match_info["name"])
    except share.ShareError as e:
        return _json_error(str(e))
    if not os.path.isfile(path):
        return _json_error("No such file", 404)
    if request.method == "DELETE":
        user, ip = client_identity(request, request.app["hub"].cfg)
        os.unlink(path)
        log.info("%s@%s deleted %s from the file share", user, ip, os.path.basename(path))
        return web.json_response({"ok": True})
    return web.FileResponse(path, headers={
        "Content-Disposition": 'attachment; filename="%s"' % os.path.basename(path)})


async def device_download(request):
    """http://<box>/dl/<name>: plain HTTP for devices, only while serving is on."""
    sh = request.app["hub"].share
    if sh is None or not sh.accepting("http"):
        return web.Response(status=404, text="File serving over HTTP is turned off on the console server.\n")
    try:
        path = sh.path(request.match_info["name"])
    except share.ShareError:
        return web.Response(status=404, text="Not found\n")
    if not os.path.isfile(path):
        return web.Response(status=404, text="Not found\n")
    user, ip = client_identity(request, request.app["hub"].cfg)
    info = {"name": os.path.basename(path), "client": ip, "dir": "download (HTTP)",
            "bytes": os.path.getsize(path), "size": os.path.getsize(path), "started": time.time(), "state": "sent"}
    sh.note(info)
    log.info("http %s download %s", ip, info["name"])
    return web.FileResponse(path)


# ---------------------------------------------------------------- file browser (SFTP)
def _sftp_session(request):
    """The SSH session in the URL, if the person asking has control of it in
    some browser tab: only whoever is typing in the terminal may browse its files."""
    hub = request.app["hub"]
    s = hub.sessions.get(request.match_info["key"])
    if not hub.cfg.enable_sftp or s is None or s.closed or not getattr(s.channel, "control_path", None):
        raise web.HTTPNotFound(text=json.dumps({"error": "That SSH session isn't open any more."}),
                               content_type="application/json")
    user, ip = client_identity(request, hub.cfg)
    token = request.cookies.get(auth.COOKIE)
    ctl = s.controller
    if not ctl or ctl.user != user or (ctl.token and token and ctl.token != token):
        raise web.HTTPForbidden(text=json.dumps({"error": "Take control of the terminal to use its file browser."}),
                                content_type="application/json")
    if s.sftp is None:
        s.sftp = sftp.Client(sftp.mux_argv(s.target, s.channel.control_path), s.channel.env)
    return s, user, ip


def _sftp_path(value):
    p = str(value or "")
    if not p or "\0" in p:
        raise sftp.SFTPError("no path given")
    return p


async def api_sftp_list(request):
    s, _, _ = _sftp_session(request)
    try:
        path, entries = await sftp.list_entries(s.sftp, request.query.get("path") or ".")
    except sftp.SFTPError as e:
        return _json_error(str(e))
    return web.json_response({"path": path, "entries": entries})


async def api_sftp_read(request):
    """A text file for the editor."""
    s, _, _ = _sftp_session(request)
    try:
        path = _sftp_path(request.query.get("path"))
        async with s.sftp as c:
            a = await c.stat(path)
            if not (a.get("perm", 0) & 0o170000 == 0o100000):
                raise sftp.SFTPError("Only regular files can be edited")
            if a.get("size", 0) > sftp.MAX_EDIT:
                raise sftp.SFTPError("This file is too big to edit here (over 2 MB). Download it instead.")
            data = b"".join([chunk async for chunk in c.read_chunks(path, limit=sftp.MAX_EDIT)])
    except sftp.SFTPError as e:
        return _json_error(str(e))
    if sftp.looks_binary(data):
        return _json_error("This looks like a binary file, so it can't be edited here. Download it instead.")
    return web.json_response({"path": path, "text": data.decode("utf-8", "replace"), "size": len(data),
                              "mode": a.get("perm", 0) & 0o7777, "mtime": a.get("mtime")})


async def api_sftp_write(request):
    s, user, ip = _sftp_session(request)
    data = await _body(request)
    try:
        path = _sftp_path(data.get("path"))
        text = data.get("text")
        if not isinstance(text, str):
            raise sftp.SFTPError("nothing to save")
        raw = text.encode("utf-8")

        async def one():
            yield raw
        async with s.sftp as c:
            mode = None
            try:
                a = await c.stat(path)
                if data.get("mtime") and a.get("mtime") and int(data["mtime"]) != a["mtime"] and not data.get("force"):
                    return web.json_response({"conflict": True, "error": "The file changed on the server since you opened it."}, status=409)
                mode = a.get("perm", 0) & 0o7777
            except sftp.SFTPError as e:
                if e.code != sftp.NO_SUCH_FILE:
                    raise
            await c.write_stream(path, one(), mode)
            a = await c.stat(path)
    except sftp.SFTPError as e:
        return _json_error(str(e))
    log.info("%s@%s saved %s on %s (%d bytes)", user, ip, path, s.label, len(raw))
    return web.json_response({"ok": True, "size": len(raw), "mtime": a.get("mtime")})


async def api_sftp_download(request):
    s, user, ip = _sftp_session(request)
    resp = web.StreamResponse()
    try:
        path = _sftp_path(request.query.get("path"))
        name = path.rstrip("/").rsplit("/", 1)[-1] or "download"
        async with s.sftp as c:
            a = await c.stat(path)
            if not (a.get("perm", 0) & 0o170000 == 0o100000):
                raise sftp.SFTPError("Only files can be downloaded")
            chunks = c.read_chunks(path)
            first = await chunks.__anext__() if a.get("size") else b""
            resp.content_type = "application/octet-stream"
            safe = re.sub(r'[^A-Za-z0-9._ -]', "_", name)
            resp.headers["Content-Disposition"] = "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
                safe, urllib.parse.quote(name))
            if a.get("size") is not None:
                resp.content_length = a["size"]
            await resp.prepare(request)
            log.info("%s@%s downloaded %s from %s", user, ip, path, s.label)
            if first:
                await resp.write(first)
                async for chunk in chunks:
                    await resp.write(chunk)
        await resp.write_eof()
        return resp
    except StopAsyncIteration:
        return _json_error("empty read")
    except sftp.SFTPError as e:
        if resp.prepared:
            raise
        return _json_error(str(e))


async def api_sftp_upload(request):
    s, user, ip = _sftp_session(request)
    try:
        folder = _sftp_path(request.query.get("dir"))
        name = str(request.query.get("name") or "")
        if not name or "/" in name or name in (".", ".."):
            raise sftp.SFTPError("bad file name")
        path = folder.rstrip("/") + "/" + name
        async with s.sftp as c:
            if request.query.get("overwrite") != "1":
                try:
                    await c.stat(path, follow=False)
                    return web.json_response({"exists": True, "error": name + " already exists"}, status=409)
                except sftp.SFTPError as e:
                    if e.code != sftp.NO_SUCH_FILE:
                        raise

            async def body():
                async for chunk in request.content.iter_chunked(256 * 1024):
                    yield chunk
            n = await c.write_stream(path, body())
    except sftp.SFTPError as e:
        return _json_error(str(e))
    log.info("%s@%s uploaded %s to %s (%d bytes)", user, ip, path, s.label, n)
    return web.json_response({"ok": True, "size": n})


async def api_sftp_op(request):
    s, user, ip = _sftp_session(request)
    data = await _body(request)
    op = data.get("op")
    try:
        path = _sftp_path(data.get("path"))
        async with s.sftp as c:
            if op == "mkdir":
                await c.mkdir(path)
            elif op == "touch":
                try:
                    await c.stat(path, follow=False)
                    raise sftp.SFTPError("%s already exists" % path)
                except sftp.SFTPError as e:
                    if e.code != sftp.NO_SUCH_FILE:
                        raise

                async def empty():
                    if False:
                        yield b""
                await c.write_stream(path, empty())
            elif op == "rename":
                await c.rename(path, _sftp_path(data.get("to")))
            elif op == "chmod":
                mode = int(str(data.get("mode")), 8)
                if not 0 <= mode <= 0o7777:
                    raise ValueError
                await c.chmod(path, mode)
            elif op == "delete":
                a = await c.stat(path, follow=False)
                if a.get("perm", 0) & 0o170000 == 0o040000:
                    await c.remove_tree(path)
                else:
                    await c.remove(path)
            else:
                return _json_error("unknown operation")
    except ValueError:
        return _json_error("permissions must be octal, like 644")
    except sftp.SFTPError as e:
        return _json_error(str(e))
    log.info("%s@%s sftp %s %s%s on %s", user, ip, op, path, (" -> " + str(data.get("to"))) if op == "rename" else "", s.label)
    return web.json_response({"ok": True})


@web.middleware
async def no_cache(request, handler):
    resp = await handler(request)
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def make_app(cfg=None):
    cfg = cfg or Config()
    sessions = auth.Sessions(cfg.session_idle)
    sftp.clean_stale(cfg.state_dir)  # master sockets from before a restart

    def identity(request):
        return client_identity(request, cfg)
    app = web.Application(middlewares=[auth.make_middleware(cfg, sessions, identity), no_cache])
    app["hub"] = Hub(cfg)
    app["sessions"] = sessions
    r = app.router
    auth.routes(app, cfg, sessions, identity, log)
    r.add_get("/api/system", api_system)
    r.add_post("/api/system/{action}", api_system_action)
    r.add_get("/api/meta", api_meta)
    r.add_get("/api/users", api_users)
    r.add_post("/api/users", api_users_change)
    r.add_get("/api/ports", api_ports)
    r.add_get("/api/targets", api_targets)
    r.add_get("/api/presets", api_presets)
    r.add_post("/api/targets", api_target_save)
    r.add_put("/api/targets/{tid}", api_target_save)
    r.add_delete("/api/targets/{tid}", api_target_delete)
    r.add_post("/api/targets/{tid}/{op}", api_target_ipmi)
    r.add_post("/api/connect", api_connect)
    r.add_get("/api/sshkey", api_sshkey)
    r.add_get("/api/autoreplies", api_autoreplies)
    r.add_get("/api/snippets", api_snippets)
    r.add_post("/api/snippets", api_snippet_save)
    r.add_put("/api/snippets/{sid}", api_snippet_save)
    r.add_delete("/api/snippets/{sid}", api_snippet_delete)
    r.add_put("/api/autoreplies", api_autoreplies)
    r.add_get("/api/net", api_net)
    r.add_post("/api/net/{iface}", api_net_set)
    r.add_post("/api/net/{iface}/scan", api_net_scan)
    r.add_post("/api/netport/{iface}", api_net_port)
    r.add_post("/api/netprofiles", api_net_profile_save)
    r.add_post("/api/netprofiles/{uuid}", api_net_profile_save)
    r.add_post("/api/netprofiles/{uuid}/{action}", api_net_profile_action)
    r.add_delete("/api/netprofiles/{uuid}/{action}", api_net_profile_action)
    r.add_get("/api/netpending", api_net_pending)
    r.add_get("/api/netwifi/{iface}", api_net_wifi)
    r.add_post("/api/netpending/{what}", api_net_pending)
    r.add_get("/api/sftp/{key}/list", api_sftp_list)
    r.add_get("/api/sftp/{key}/read", api_sftp_read)
    r.add_get("/api/sftp/{key}/download", api_sftp_download)
    r.add_post("/api/sftp/{key}/write", api_sftp_write)
    r.add_post("/api/sftp/{key}/upload", api_sftp_upload)
    r.add_post("/api/sftp/{key}/op", api_sftp_op)
    r.add_get("/api/scan", api_scan)
    r.add_post("/api/scan", api_scan_start)
    r.add_post("/api/scan/recheck", api_scan_recheck)
    r.add_post("/api/scan/cancel", api_scan_cancel)
    r.add_get("/api/scans", api_saved_scans)
    r.add_post("/api/scans", api_saved_scan_save)
    r.add_put("/api/scans/{sid}", api_saved_scan_save)
    r.add_delete("/api/scans/{sid}", api_saved_scan_delete)
    r.add_post("/api/tools/tcp", api_tool_tcp)
    r.add_post("/api/tools/{tool:ping|traceroute}", api_tool_run)
    r.add_get("/api/webproxy", api_webproxy)
    r.add_post("/api/webproxy", api_webproxy_open)
    r.add_get("/api/webproxy/route", api_webproxy_route)
    r.add_delete("/api/webproxy/{n}", api_webproxy_close)
    r.add_get("/api/share", api_share)
    r.add_post("/api/share/settings", api_share_settings)
    r.add_post("/api/share/upload", api_share_upload)
    r.add_get("/api/share/files/{name}", api_share_file)
    r.add_delete("/api/share/files/{name}", api_share_file)
    r.add_get("/dl/{name}", device_download)
    r.add_get("/ws", ws_handler)
    if cfg.static_dir and os.path.isdir(cfg.static_dir):
        async def index(request):
            return web.FileResponse(os.path.join(cfg.static_dir, "index.html"))
        r.add_get("/", index)
        r.add_static("/", cfg.static_dir, show_index=False)

    async def on_startup(app):
        app["kicker"] = asyncio.ensure_future(auth.kick_idle_sockets_task(app["hub"], sessions)())
        if cfg.enable_net and nmprofiles.have_nm():
            nmprofiles.GUARD.path = os.path.join(cfg.state_dir, "net-pending.json")
            app["net_recover"] = asyncio.ensure_future(nmprofiles.GUARD.recover())
        sh = app["hub"].share
        if sh:
            sh.sessions = sessions
            sessions.on_drop.append(lambda tok, s: asyncio.ensure_future(sh.check_owner()))
            await sh.apply()   # serving is always off at start: stops a leftover NFS export too
            app["share_watch"] = asyncio.ensure_future(sh.watch())
        if cfg.enable_webproxy:
            async def own():
                return [a["ip"] for a in await _box_addresses()]
            wp = webproxy.WebProxy(cfg, sessions, own)
            try:
                await wp.start()
                app["webproxy"] = wp
            except Exception as e:
                log.warning("web pages through the box disabled: %s", e)
    app.on_startup.append(on_startup)

    async def on_shutdown(app):
        app["kicker"].cancel()
        sh = app["hub"].share
        if sh:
            # Never hold up a shutdown for a transfer: cut them off and delete
            # partial files. NFS is left to the system (an export made with
            # exportfs is gone after a reboot, and startup removes it otherwise).
            await sh.stop_now()
        if app.get("webproxy"):
            await app["webproxy"].stop()
        for s in list(app["hub"].sessions.values()):
            await s.close("Server shutting down")
    app.on_shutdown.append(on_shutdown)
    return app


def main():
    ap = argparse.ArgumentParser(description="Web console server backend")
    ap.add_argument("--host")
    ap.add_argument("--port", type=int)
    ap.add_argument("--debug", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.debug else logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    cfg = Config()
    if args.host:
        cfg.host = args.host
    if args.port:
        cfg.port = args.port
    log.info("webconsole %s listening on %s:%d, ports %s, state in %s",
             __version__, cfg.host, cfg.port, " ".join(cfg.port_globs), cfg.state_dir)
    # shutdown_timeout: don't wait long for unfinished requests (uploads) at shutdown
    web.run_app(make_app(cfg), host=cfg.host, port=cfg.port, print=None, access_log=None,
                shutdown_timeout=2)


if __name__ == "__main__":
    main()
