"""Web serial console: aiohttp backend.

Serves a small JSON API and a WebSocket per terminal. Designed to sit behind
lighttpd (which does TLS + basic auth and serves the static files), but it can
also serve the static files itself for testing.
"""

import argparse
import asyncio
import collections
import datetime
import json
import logging
import os
import re
import secrets
import time

from aiohttp import web, WSMsgType

from . import __version__
from .serialport import (
    BAUD_RATES, BAUD_CONST, DATA_BITS, PARITIES, STOP_BITS, FLOW_CONTROLS,
    PortBusy, SerialError, SerialPort, SerialSettings, list_ports, resolve_port,
)

log = logging.getLogger("webconsole")


def env_bool(name, default):
    v = os.environ.get(name)
    if v is None:
        return default
    return v.strip().lower() in ("1", "yes", "true", "on")


class Config(object):
    def __init__(self):
        self.host = os.environ.get("WEBCONSOLE_HOST", "127.0.0.1")
        self.port = int(os.environ.get("WEBCONSOLE_PORT", "8080"))
        self.port_globs = os.environ.get(
            "WEBCONSOLE_PORT_GLOBS", "/dev/ttyUSB* /dev/ttyACM*").split()
        self.aliases_file = os.environ.get("WEBCONSOLE_ALIASES", "/etc/webconsole/aliases.json")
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
    user, ip = None, request.remote
    if cfg.trust_proxy and request.remote in ("127.0.0.1", "::1"):
        fwd = request.headers.get("Forwarded", "")
        # use the last Forwarded element (the one our own proxy appended)
        last = fwd.split(",")[-1] if fwd else ""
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
# A live serial session: one port, one controlling client, N viewers
# --------------------------------------------------------------------------

class Client(object):
    def __init__(self, ws, user, ip, role):
        self.ws = ws
        self.user = user
        self.ip = ip
        self.role = role  # "control" or "view"
        self.since = time.time()
        self.id = secrets.token_hex(4)

    def info(self):
        return {"id": self.id, "user": self.user, "ip": self.ip,
                "role": self.role, "since": self.since}


class Session(object):
    def __init__(self, hub, device, port_id, settings):
        self.hub = hub
        self.cfg = hub.cfg
        self.device = device
        self.port_id = port_id
        self.settings = settings
        self.port = SerialPort(device, settings, use_uucp_locks=self.cfg.uucp_locks)
        self.clients = []
        self.scrollback = collections.deque()
        self.scrollback_len = 0
        self.opened = time.time()
        self.write_lock = asyncio.Lock()
        self.logfile = None
        self.closed = False

    @property
    def controller(self):
        for c in self.clients:
            if c.role == "control":
                return c
        return None

    def open(self):
        self.port.open()
        loop = asyncio.get_event_loop()
        loop.add_reader(self.port.fd, self._on_readable)
        if self.cfg.log_dir:
            try:
                os.makedirs(self.cfg.log_dir, exist_ok=True)
                stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
                path = os.path.join(self.cfg.log_dir, "%s-%s.log" % (self.port_id, stamp))
                self.logfile = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o640), "ab", buffering=0)
            except OSError as e:
                log.warning("cannot open session log: %s", e)

    def _on_readable(self):
        try:
            data = os.read(self.port.fd, 65536)
        except BlockingIOError:
            return
        except OSError as e:
            log.warning("%s read error: %s", self.device, e)
            data = b""
        if not data:
            # EOF/EIO: adapter unplugged
            asyncio.ensure_future(self.close("Serial port disconnected (adapter unplugged?)"))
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
            await loop.run_in_executor(None, self.port.write, data)

    async def send_break(self, ms):
        loop = asyncio.get_event_loop()
        async with self.write_lock:
            await loop.run_in_executor(None, self.port.send_break, ms)

    def status(self):
        ctl = self.controller
        return {
            "port": self.port_id,
            "device": self.device,
            "settings": self.settings.as_dict(),
            "summary": self.settings.short(),
            "opened": self.opened,
            "controller": ctl.info() if ctl else None,
            "viewers": [c.info() for c in self.clients if c.role == "view"],
        }

    async def broadcast_status(self, note=None):
        st = self.status()
        for c in list(self.clients):
            msg = {"type": "status", "you": c.info(), "session": st}
            if note:
                msg["note"] = note
            await self._safe_send(c, json.dumps(msg))

    async def add(self, client):
        self.clients.append(client)
        if self.scrollback:
            await self._safe_send(client, b"".join(self.scrollback))

    async def remove(self, client):
        if client in self.clients:
            self.clients.remove(client)
        if not self.clients:
            await self.close()
        else:
            note = "%s (%s) disconnected" % (client.user, client.role)
            await self.broadcast_status(note)

    async def close(self, reason=None):
        if self.closed:
            return
        self.closed = True
        try:
            asyncio.get_event_loop().remove_reader(self.port.fd)
        except Exception:
            pass
        self.port.close()
        if self.logfile:
            self.logfile.close()
        self.hub.sessions.pop(self.device, None)
        log.info("closed %s%s", self.device, (": " + reason) if reason else "")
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
        self.sessions = {}  # real device path -> Session
        self._lock = None

    @property
    def lock(self):
        # created lazily so it binds to the running loop (Python 3.9 on Alma 9)
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock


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
    return web.json_response({
        "version": __version__,
        "user": user, "ip": ip,
        "hostname": os.uname().nodename,
        "baud_rates": [b for b in BAUD_RATES if b in BAUD_CONST],
        "data_bits": sorted(DATA_BITS), "parities": list(PARITIES),
        "stop_bits": list(STOP_BITS), "flow_controls": list(FLOW_CONTROLS),
        "default_baud": cfg.default_baud,
        "allow_takeover": cfg.allow_takeover, "allow_view": cfg.allow_view,
    })


async def ws_handler(request):
    hub = request.app["hub"]
    cfg = hub.cfg
    q = request.query
    user, ip = client_identity(request, cfg)
    port_id = q.get("port", "")
    mode = q.get("mode", "control")  # control | view | takeover

    ws = web.WebSocketResponse(heartbeat=25, max_msg_size=1 << 20)
    await ws.prepare(request)

    async def fail(msg, code="error", **extra):
        payload = {"type": code, "message": msg}
        payload.update(extra)
        await ws.send_str(json.dumps(payload))
        await ws.close()
        return ws

    device = resolve_port(port_id, cfg.port_globs)
    if not device:
        return await fail("Unknown or disallowed port: %s" % port_id)

    client = None
    async with hub.lock:
        session = hub.sessions.get(device)
        if session is None:
            if mode == "view":
                return await fail("Nobody has %s open, so there is nothing to watch." % port_id)
            try:
                settings = SerialSettings(
                    baud=q.get("baud", cfg.default_baud),
                    data_bits=q.get("data_bits", 8), parity=q.get("parity", "none"),
                    stop_bits=q.get("stop_bits", 1), flow=q.get("flow", "none"))
            except ValueError as e:
                return await fail(str(e))
            session = Session(hub, device, os.path.basename(device), settings)
            try:
                session.open()
            except PortBusy as e:
                return await fail(str(e), code="busy", session=None)
            except (SerialError, OSError) as e:
                return await fail(str(e))
            hub.sessions[device] = session
            client = Client(ws, user, ip, "control")
            log.info("%s@%s opened %s (%s)", user, ip, device, settings.short())
        else:
            ctl = session.controller
            if mode == "control" and ctl is not None:
                return await fail(
                    "%s is in use by %s from %s" % (session.port_id, ctl.user, ctl.ip),
                    code="busy", session=session.status(),
                    allow_view=cfg.allow_view, allow_takeover=cfg.allow_takeover)
            if mode == "view" and not cfg.allow_view:
                return await fail("Watching sessions is disabled on this server.")
            if mode == "takeover":
                if not cfg.allow_takeover:
                    return await fail("Taking over sessions is disabled on this server.")
                if ctl is not None:
                    ctl.role = "view"
                    await session._safe_send(ctl, json.dumps({
                        "type": "notice",
                        "message": "%s (%s) took control. You are now watching read-only." % (user, ip)}))
                    log.info("%s@%s took over %s from %s", user, ip, device, ctl.user)
            role = "view" if mode == "view" else "control"
            client = Client(ws, user, ip, role)
        await session.add(client)

    await session.broadcast_status("%s joined (%s)" % (user, client.role))

    try:
        async for msg in ws:
            if msg.type == WSMsgType.BINARY:
                if client.role == "control" and not session.closed:
                    try:
                        await session.write(msg.data)
                    except (SerialError, OSError) as e:
                        await ws.send_str(json.dumps({"type": "error", "message": str(e)}))
            elif msg.type == WSMsgType.TEXT:
                try:
                    cmd = json.loads(msg.data)
                except ValueError:
                    continue
                await handle_command(session, client, cmd)
            elif msg.type in (WSMsgType.ERROR, WSMsgType.CLOSE):
                break
    finally:
        await session.remove(client)
    return ws


async def handle_command(session, client, cmd):
    t = cmd.get("type")
    ws = client.ws

    async def reply(**kw):
        await session._safe_send(client, json.dumps(kw))

    if t == "ping":
        return await reply(type="pong")
    if t == "take_control":
        if not session.cfg.allow_takeover and session.controller is not None:
            return await reply(type="error", message="Taking over is disabled.")
        ctl = session.controller
        if ctl is not None and ctl is not client:
            ctl.role = "view"
            await session._safe_send(ctl, json.dumps({
                "type": "notice",
                "message": "%s took control. You are now watching read-only." % client.user}))
        client.role = "control"
        return await session.broadcast_status("%s took control" % client.user)
    if t == "release_control":
        if client.role == "control":
            client.role = "view"
            await session.broadcast_status("%s released control" % client.user)
        return
    if client.role != "control":
        return await reply(type="error", message="You are watching read-only. Take control first.")
    try:
        if t == "break":
            await session.send_break(cmd.get("ms", 300))
            log.info("%s sent BREAK on %s", client.user, session.device)
            await session.broadcast_status("%s sent BREAK" % client.user)
        elif t == "lines":
            session.port.set_lines(dtr=cmd.get("dtr"), rts=cmd.get("rts"))
            await reply(type="lines", **session.port.get_lines())
        elif t == "get_lines":
            try:
                await reply(type="lines", supported=True, **session.port.get_lines())
            except OSError:
                # e.g. pseudo-terminals and some adapters without modem lines
                await reply(type="lines", supported=False)
        elif t == "settings":
            s = SerialSettings(**{k: cmd[k] for k in
                                  ("baud", "data_bits", "parity", "stop_bits", "flow") if k in cmd})
            session.port.apply(s)
            session.settings = s
            await session.broadcast_status("%s changed settings to %s" % (client.user, s.short()))
    except (ValueError, TypeError) as e:
        await reply(type="error", message=str(e))
    except (SerialError, OSError) as e:
        await reply(type="error", message=str(e))


@web.middleware
async def no_cache(request, handler):
    resp = await handler(request)
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp


def make_app(cfg=None):
    cfg = cfg or Config()
    app = web.Application(middlewares=[no_cache])
    app["hub"] = Hub(cfg)
    app.router.add_get("/api/meta", api_meta)
    app.router.add_get("/api/ports", api_ports)
    app.router.add_get("/ws", ws_handler)
    if cfg.static_dir and os.path.isdir(cfg.static_dir):
        async def index(request):
            return web.FileResponse(os.path.join(cfg.static_dir, "index.html"))
        app.router.add_get("/", index)
        app.router.add_static("/", cfg.static_dir, show_index=False)

    async def on_shutdown(app):
        for s in list(app["hub"].sessions.values()):
            await s.close("Server shutting down")
    app.on_shutdown.append(on_shutdown)
    return app


def main():
    ap = argparse.ArgumentParser(description="Web serial console backend")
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
    log.info("webconsole %s listening on %s:%d, ports %s",
             __version__, cfg.host, cfg.port, " ".join(cfg.port_globs))
    web.run_app(make_app(cfg), host=cfg.host, port=cfg.port, print=None,
                access_log=None)


if __name__ == "__main__":
    main()
