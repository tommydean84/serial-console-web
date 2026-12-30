"""Device web pages through the box: a reverse proxy, one port per device.

lighttpd listens on a few extra HTTPS ports (8101-8108 by default), one
"slot" each, and hands every request on slot N to this module on
127.0.0.1:18100+N. Opening a device's web page puts it in a free slot, so
https://box:8101/ shows the BMC at 192.168.0.120 as if the browser were next
to it. Each device gets the whole site at its own port, so its pages need no
rewriting: links, scripts and the HTML5 virtual consoles (WebSockets) work
as they are.

What the proxy does change:
* Host, Origin and Referer are set to the device's own, and redirects to the
  device's address come back to the slot (an http -> https redirect moves the
  slot to https).
* Cookies are kept apart: a device's cookies get a per-slot prefix, so two
  BMCs open at once don't overwrite each other's, and webconsole's own login
  cookie is never passed to a device.
* Device certificates aren't checked (BMCs use self-signed ones), and old TLS
  versions are allowed, for older BMCs.

Every request needs a webconsole login (the login cookie is sent to every
port of the box). A slot that nobody used for 30 minutes can be reused.
"""

import asyncio
import ipaddress
import logging
import secrets
import socket
import ssl
import time
import urllib.parse

import aiohttp
from aiohttp import web, WSMsgType

from . import auth
from .targets import TargetError, _clean_host

log = logging.getLogger("webconsole.webproxy")

IDLE = 30 * 60
HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer", "trailers",
       "transfer-encoding", "upgrade", "host", "forwarded", "x-forwarded-for", "x-forwarded-proto",
       "x-forwarded-host", "x-real-ip", "x-remote-user", "cookie", "origin", "referer", "content-length"}
DROP_RESPONSE = {"connection", "keep-alive", "transfer-encoding", "upgrade", "strict-transport-security",
                 "public-key-pins", "alt-svc", "content-length", "set-cookie", "location"}
READ_ALL = 32 * 1024 * 1024   # bodies up to this size are read first (old BMCs dislike chunked uploads)


class ProxyError(ValueError):
    pass


def tls_context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    for ciphers in ("ALL:@SECLEVEL=0", "ALL"):
        try:
            ctx.set_ciphers(ciphers)
            break
        except ssl.SSLError:
            continue
    try:
        ctx.minimum_version = ssl.TLSVersion.TLSv1
    except (ValueError, AttributeError):
        pass
    ctx.options |= getattr(ssl, "OP_LEGACY_SERVER_CONNECT", 0x4)  # BMCs without secure renegotiation
    return ctx


class Slot(object):
    def __init__(self, n, public_port, backend_port):
        self.n = n
        self.public_port = public_port
        self.backend_port = backend_port
        self.clear()

    def clear(self):
        self.scheme = self.host = self.label = self.user = None
        self.port = None
        self.gen = None
        self.created = self.last_used = 0

    @property
    def busy(self):
        return self.host is not None

    def default_port(self):
        return 443 if self.scheme == "https" else 80

    def hostport(self):
        h = "[%s]" % self.host if ":" in self.host else self.host
        return h if self.port == self.default_port() else "%s:%d" % (h, self.port)

    def origin(self):
        return "%s://%s" % (self.scheme, self.hostport())

    def prefix(self):
        return "wc%d%s_" % (self.n, self.gen)

    def info(self):
        if not self.busy:
            return {"slot": self.n, "port": self.public_port, "busy": False}
        return {"slot": self.n, "port": self.public_port, "busy": True, "scheme": self.scheme, "host": self.host,
                "target_port": self.port, "label": self.label, "user": self.user, "created": self.created,
                "last_used": self.last_used, "url": self.origin() + "/"}


class WebProxy(object):
    def __init__(self, cfg, sessions, own_addresses):
        self.cfg = cfg
        self.sessions = sessions
        self.own_addresses = own_addresses   # async () -> [ip strings] of this box
        self.slots = [Slot(i + 1, cfg.webproxy_port + i, cfg.webproxy_backend_port + i)
                      for i in range(cfg.webproxy_slots)]
        self.by_backend = {s.backend_port: s for s in self.slots}
        self.runner = None
        self.client = None
        self.error = None
        self.ssl = tls_context()

    # ------------------------------------------------------------ lifecycle
    async def start(self):
        app = web.Application(client_max_size=0)
        app.router.add_route("*", "/{tail:.*}", self.handle)
        self.runner = web.AppRunner(app, access_log=None, handle_signals=False)
        await self.runner.setup()
        failed = []
        for s in self.slots:
            try:
                await web.TCPSite(self.runner, "127.0.0.1", s.backend_port).start()
            except OSError as e:
                failed.append("%d (%s)" % (s.backend_port, e.strerror))
        if failed:
            self.error = "could not listen on " + ", ".join(failed)
            log.warning("web proxy: %s", self.error)
        self.client = aiohttp.ClientSession(
            auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
            timeout=aiohttp.ClientTimeout(total=None, connect=15, sock_read=600))

    async def stop(self):
        if self.client:
            await self.client.close()
        if self.runner:
            await self.runner.cleanup()

    # ------------------------------------------------------------ slots
    def list(self):
        return [s.info() for s in self.slots]

    async def open(self, scheme, host, port, label, user):
        scheme = "http" if scheme == "http" else "https"
        try:
            host = _clean_host(host).strip("[]")
        except TargetError as e:
            raise ProxyError(str(e))
        try:
            port = int(port or (443 if scheme == "https" else 80))
        except (TypeError, ValueError):
            raise ProxyError("invalid port")
        if not 1 <= port <= 65535:
            raise ProxyError("invalid port")
        try:
            infos = await asyncio.get_event_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except socket.gaierror:
            raise ProxyError("%s doesn't resolve to an address" % host)
        own = set(await self.own_addresses())
        for info in infos:
            ip = ipaddress.ip_address(info[4][0].split("%")[0])
            if ip.is_loopback or ip.is_unspecified or ip.is_multicast or str(ip) in own:
                raise ProxyError("%s is this box itself; open its pages directly" % host)
        now = time.time()
        slot = next((s for s in self.slots if s.busy and (s.host, s.port, s.scheme) == (host, port, scheme)), None)
        if slot is None:
            free = [s for s in self.slots if not s.busy] or \
                sorted([s for s in self.slots if now - s.last_used > IDLE], key=lambda s: s.last_used)
            if not free:
                raise ProxyError("All %d web page slots are in use. Close one on the Tools page and try again."
                                 % len(self.slots))
            slot = free[0]
            slot.clear()
            slot.scheme, slot.host, slot.port = scheme, host, port
            slot.gen = secrets.token_hex(2)
            slot.created = now
        slot.label = (label or "")[:80] or host
        slot.user = user
        slot.last_used = now
        return slot

    def close(self, n):
        for s in self.slots:
            if s.n == n and s.busy:
                s.clear()
                return True
        return False

    # ------------------------------------------------------------ requests
    def _logged_in(self, request):
        mode = self.cfg.auth_mode
        if mode == "none":
            return True
        if mode == "proxy":
            return 'remote_user="' in request.headers.get("Forwarded", "") or "remote_user=" in request.headers.get("Forwarded", "")
        return self.sessions.get(request.cookies.get(auth.COOKIE)) is not None

    def _page(self, request, status, title, text):
        home = "https://%s/" % request.host.rsplit(":", 1)[0] if request.host else "/"
        body = ("<!DOCTYPE html><html><head><meta charset='utf-8'><title>%s</title>"
                "<style>body{font-family:system-ui,sans-serif;background:#11151c;color:#d8dee9;padding:40px}"
                "a{color:#5e9ad6}</style></head><body><h2>%s</h2><p>%s</p><p><a href='%s'>Open webconsole</a></p>"
                "</body></html>") % (title, title, text, home)
        return web.Response(status=status, text=body, content_type="text/html",
                            headers={"Cache-Control": "no-store"})

    def _cookies_for_device(self, request, slot):
        pre = slot.prefix()
        out = []
        for part in request.headers.get("Cookie", "").split(";"):
            name, sep, value = part.strip().partition("=")
            if sep and name.startswith(pre) and len(name) > len(pre):
                out.append("%s=%s" % (name[len(pre):], value))
        return "; ".join(out)

    def _cookie_from_device(self, header, slot):
        name, sep, rest = header.partition("=")
        if not sep:
            return None
        attrs = rest.split(";")
        kept = [attrs[0]] + [a for a in attrs[1:] if not a.strip().lower().startswith("domain=")]
        return slot.prefix() + name.strip() + "=" + ";".join(kept)

    def _rewrite_location(self, value, slot, request):
        u = urllib.parse.urlsplit(value)
        if not u.scheme or not u.netloc:
            return value          # relative: fine as it is
        if (u.hostname or "").lower() != slot.host.lower():
            return value          # somewhere else entirely
        scheme = u.scheme.lower()
        port = u.port or (443 if scheme == "https" else 80)
        if scheme in ("http", "https") and (scheme, port) != (slot.scheme, slot.port):
            log.info("web slot %d: %s moved to %s port %d", slot.n, slot.host, scheme, port)
            slot.scheme, slot.port = scheme, port
        return urllib.parse.urlunsplit(("https", request.host, u.path or "/", u.query, u.fragment))

    def _headers_for_device(self, request, slot):
        h = {}
        for k, v in request.headers.items():
            lk = k.lower()
            if lk in HOP or lk.startswith("sec-websocket-") or lk.startswith("proxy-"):
                continue
            h[k] = v
        h["Host"] = slot.hostport()
        mine = "https://" + request.host
        for k in ("Origin", "Referer"):
            v = request.headers.get(k)
            if v:
                h[k] = slot.origin() + v[len(mine):] if v.startswith(mine) else v
        c = self._cookies_for_device(request, slot)
        if c:
            h["Cookie"] = c
        return h

    async def handle(self, request):
        port = (request.transport.get_extra_info("sockname") or (None, 0))[1] if request.transport else 0
        slot = self.by_backend.get(port)
        if slot is None:
            return self._page(request, 404, "Not a web page slot", "This port isn't one of webconsole's web page slots.")
        if not self._logged_in(request):
            return self._page(request, 401, "Log in first",
                              "Device web pages opened through this box need a webconsole login. "
                              "Log in, then open the device again.")
        if not slot.busy:
            return self._page(request, 404, "Nothing is open here",
                              "No device is open on this port. Open one from webconsole's Tools page, "
                              "the Scanner or a saved BMC connection.")
        slot.last_used = time.time()
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self._websocket(request, slot)
        url = slot.origin() + request.raw_path
        headers = self._headers_for_device(request, slot)
        data = None
        if request.body_exists:
            if request.content_length is not None and request.content_length <= READ_ALL:
                data = await request.read()
            else:
                data = request.content.iter_chunked(65536)
                if request.content_length is not None:
                    headers["Content-Length"] = str(request.content_length)
        try:
            up = await self.client.request(request.method, url, headers=headers, data=data, ssl=self.ssl,
                                           allow_redirects=False)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ssl.SSLError) as e:
            log.info("web slot %d: %s: %s", slot.n, url, e)
            return self._page(request, 502, "The device didn't answer",
                              "Couldn't reach %s: %s" % (slot.origin(), (str(e) or e.__class__.__name__)
                                                        .replace("<", "&lt;")))
        try:
            resp = web.StreamResponse(status=up.status, reason=up.reason)
            for k, v in up.headers.items():
                lk = k.lower()
                if lk == "set-cookie":
                    c = self._cookie_from_device(v, slot)
                    if c:
                        resp.headers.add("Set-Cookie", c)
                elif lk == "location":
                    resp.headers["Location"] = self._rewrite_location(v, slot, request)
                elif lk not in DROP_RESPONSE:
                    resp.headers.add(k, v)
            if up.headers.get("Content-Length") and request.method != "HEAD" and up.status not in (204, 304):
                resp.content_length = int(up.headers["Content-Length"])
            await resp.prepare(request)
            if request.method != "HEAD":
                async for chunk in up.content.iter_any():
                    await resp.write(chunk)
            await resp.write_eof()
            return resp
        except (aiohttp.ClientError, asyncio.TimeoutError, ConnectionResetError) as e:
            log.info("web slot %d: %s cut off: %s", slot.n, url, e)
            raise
        finally:
            up.release()

    async def _websocket(self, request, slot):
        scheme = "wss" if slot.scheme == "https" else "ws"
        url = "%s://%s%s" % (scheme, slot.hostport(), request.raw_path)
        headers = self._headers_for_device(request, slot)
        protocols = [p.strip() for p in request.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
        try:
            up = await self.client.ws_connect(url, headers=headers, protocols=protocols, ssl=self.ssl,
                                              max_msg_size=0, autoping=True)
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ssl.SSLError) as e:
            log.info("web slot %d: websocket %s: %s", slot.n, url, e)
            return web.Response(status=502, text="device websocket failed: %s" % e)
        ws = web.WebSocketResponse(protocols=[up.protocol] if up.protocol else (), max_msg_size=0, autoping=True)
        await ws.prepare(request)

        async def pump(src, dst):
            async for msg in src:
                slot.last_used = time.time()
                if msg.type == WSMsgType.TEXT:
                    await dst.send_str(msg.data)
                elif msg.type == WSMsgType.BINARY:
                    await dst.send_bytes(msg.data)
                elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSING, WSMsgType.CLOSED, WSMsgType.ERROR):
                    break
        a = asyncio.ensure_future(pump(ws, up))
        b = asyncio.ensure_future(pump(up, ws))
        try:
            await asyncio.wait([a, b], return_when=asyncio.FIRST_COMPLETED)
        finally:
            for t in (a, b):
                t.cancel()
            await up.close()
            await ws.close()
        return ws
