"""Web logins: a login page backed by local Linux accounts, session cookies.

Modes (WEBCONSOLE_AUTH):
  pam    - default. Passwords are checked by the root auth helper
           (webconsole-auth.socket) against PAM; sessions are cookies.
  proxy  - trust the user name lighttpd sends (old basic-auth setups).
  none   - no login at all (development only).
"""

import asyncio
import os
import json
import secrets
import time

from aiohttp import web

COOKIE = "wc_session"
PUBLIC_API = ("/api/login", "/api/logout", "/api/auth")


class Sessions(object):
    def __init__(self, idle_seconds):
        self.idle = idle_seconds
        self.items = {}  # token -> dict(user, admin, ip, created, seen)
        self.failures = {}  # ip -> [count, first_time]
        self.on_drop = []   # callbacks(token, session) after a logout

    def create(self, user, admin, ip):
        token = secrets.token_urlsafe(32)
        now = time.time()
        self.items[token] = {"user": user, "admin": admin, "ip": ip, "created": now, "seen": now}
        return token

    def get(self, token, touch=True):
        s = self.items.get(token or "")
        if not s:
            return None
        now = time.time()
        if now - s["seen"] > self.idle:
            self.items.pop(token, None)
            return None
        if touch:
            s["seen"] = now
        return s

    def drop(self, token):
        s = self.items.pop(token or "", None)
        if s:
            for cb in self.on_drop:
                try:
                    cb(token, s)
                except Exception:
                    pass

    # crude per-IP brake on password guessing, on top of the helper's delay
    def blocked(self, ip):
        f = self.failures.get(ip)
        if not f:
            return 0
        count, first = f
        if time.time() - first > 300:
            self.failures.pop(ip, None)
            return 0
        return 60 if count >= 5 else 0

    def failed(self, ip):
        f = self.failures.setdefault(ip, [0, time.time()])
        f[0] += 1

    def succeeded(self, ip):
        self.failures.pop(ip, None)


async def helper_check(path, user, password, timeout=15):
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_unix_connection(path), 5)
    except (OSError, asyncio.TimeoutError) as e:
        return {"ok": False, "error": "login service unavailable (%s). Is webconsole-auth.socket running?" % e}
    try:
        writer.write((json.dumps({"user": user, "password": password}) + "\n").encode())
        await writer.drain()
        line = await asyncio.wait_for(reader.readline(), timeout)
        return json.loads(line.decode() or "{}") or {"ok": False, "error": "no answer from login service"}
    except (OSError, ValueError, asyncio.TimeoutError) as e:
        return {"ok": False, "error": "login service error: %s" % e}
    finally:
        writer.close()


def same_origin(request):
    """Reject cross-site state changes. Browsers always send Origin on
    WebSocket handshakes and on POST/PUT/DELETE from scripts."""
    origin = request.headers.get("Origin")
    if not origin:
        return True
    host = request.headers.get("X-Forwarded-Host") or request.headers.get("Host", "")
    return origin.split("://", 1)[-1].rstrip("/") == host


def session_of(request):
    return request.get("wc_session")


def make_middleware(cfg, sessions, identity):
    @web.middleware
    async def auth_mw(request, handler):
        path = request.path
        protected = path.startswith("/api/") or path == "/ws"
        if not protected:
            return await handler(request)
        if request.method in ("POST", "PUT", "DELETE") or path == "/ws":
            if not same_origin(request):
                return web.json_response({"error": "cross-site request refused"}, status=403)
        user, ip = identity(request)
        if cfg.auth_mode == "none":
            request["wc_session"] = {"user": "anonymous", "admin": True, "ip": ip}
        elif cfg.auth_mode == "proxy":
            request["wc_session"] = {"user": user, "admin": user in cfg.proxy_admins, "ip": ip}
        else:
            s = sessions.get(request.cookies.get(COOKIE))
            if s is not None:
                request["wc_session"] = s
            elif not any(path.startswith(p) for p in PUBLIC_API):
                if path == "/ws":
                    # tell the terminal page to go to the login page
                    ws = web.WebSocketResponse()
                    await ws.prepare(request)
                    await ws.send_str(json.dumps({"type": "auth", "message": "Please log in again."}))
                    await ws.close()
                    return ws
                return web.json_response({"error": "login required"}, status=401)
        return await handler(request)
    return auth_mw


def routes(app, cfg, sessions, identity, log):
    async def login(request):
        if cfg.auth_mode != "pam":
            return web.json_response({"ok": True, "mode": cfg.auth_mode})
        _, ip = identity(request)
        wait = sessions.blocked(ip)
        if wait:
            return web.json_response({"error": "Too many failed logins. Try again in a minute."}, status=429)
        try:
            data = await request.json()
        except Exception:
            data = {}
        user = str(data.get("user", "")).strip()
        password = str(data.get("password", ""))
        if not user or not password:
            return web.json_response({"error": "Enter your user name and password"}, status=400)
        res = await helper_check(cfg.auth_socket, user, password)
        if not res.get("ok"):
            sessions.failed(ip)
            log.warning("failed login for %s from %s: %s", user, ip, res.get("error"))
            return web.json_response({"error": res.get("error") or "Login failed"}, status=401)
        sessions.succeeded(ip)
        token = sessions.create(res.get("user", user), bool(res.get("admin")), ip)
        log.info("%s logged in from %s%s", user, ip, " (admin)" if res.get("admin") else "")
        resp = web.json_response({"ok": True, "user": user, "admin": bool(res.get("admin"))})
        secure = request.headers.get("X-Forwarded-Proto", "") == "https" or "proto=https" in request.headers.get("Forwarded", "")
        resp.set_cookie(COOKIE, token, httponly=True, samesite="Strict", secure=secure, path="/")
        return resp

    async def logout(request):
        token = request.cookies.get(COOKIE)
        s = sessions.get(token, touch=False)
        if s:
            log.info("%s logged out", s["user"])
        sessions.drop(token)
        resp = web.json_response({"ok": True})
        resp.del_cookie(COOKIE, path="/")
        return resp

    async def whoami(request):
        s = sessions.get(request.cookies.get(COOKIE), touch=False) if cfg.auth_mode == "pam" else None
        return web.json_response({"mode": cfg.auth_mode, "user": s["user"] if s else None})

    app.router.add_post("/api/login", login)
    app.router.add_post("/api/logout", logout)
    app.router.add_get("/api/auth", whoami)


def current_groups(user):
    """Group names of a Linux user right now (None if the account is gone).
    os.getgrouplist goes through NSS, so it is cheap and works with sssd/LDAP."""
    import grp
    import pwd
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return None
    names = set()
    for gid in os.getgrouplist(user, pw.pw_gid):
        try:
            names.add(grp.getgrgid(gid).gr_name)
        except KeyError:
            pass
    return names


def recheck_memberships(sessions, login_groups, admin_groups):
    """End logins whose account left the login groups (or was deleted) on the
    box, and follow admin group changes. Runs about once a minute."""
    cache = {}
    for tok, s in list(sessions.items.items()):
        user = s.get("user")
        if user not in cache:
            try:
                cache[user] = current_groups(user)
            except Exception:
                cache[user] = False  # lookup trouble: leave this login alone
        groups = cache[user]
        if groups is False:
            continue
        if groups is None or not login_groups.intersection(groups):
            sessions.drop(tok)
            continue
        s["admin"] = bool(admin_groups.intersection(groups))


def kick_idle_sockets_task(hub, sessions, interval=3, recheck_every=20):
    """Cut off terminals whose login ended (logout, idle timeout, or the
    account was taken out of the login groups on the box).

    An open terminal counts as activity: every check touches its session.
    """
    cfg = hub.cfg
    login_groups = set((os.environ.get("WEBCONSOLE_LOGIN_GROUPS") or "webconsole-users wheel sudo").split())
    admin_groups = set(getattr(cfg, "admin_groups", None) or ["wheel", "sudo"])

    async def run():
        n = 0
        while True:
            await asyncio.sleep(interval)
            n += 1
            if cfg.auth_mode == "pam" and n % recheck_every == 0:
                recheck_memberships(sessions, login_groups, admin_groups)
            for s in list(hub.sessions.values()):
                for c in list(s.clients):
                    tok = getattr(c, "token", None)
                    if not tok:
                        continue
                    if sessions.get(tok, touch=(n % 20 == 0)) is None:
                        try:
                            await c.ws.send_json({"type": "auth", "message": "Your login has ended."})
                            await c.ws.close()
                        except Exception:
                            pass
    return run


__all__ = ["Sessions", "make_middleware", "routes", "session_of", "COOKIE"]
