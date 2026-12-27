"""Root-side user management for the System page (socket-activated, one
process per connection, stdin/stdout = the connection).

Manages console users: members of the webconsole-users group who are not
administrators. Every request carries the acting administrator's own
password, which is checked here with PAM, so the web service alone can't
change accounts.

Request (one JSON line):
  {"admin": "tommy", "admin_password": "...", "op": "add|delete|passwd",
   "user": "alice", "password": "..."}
Reply (one JSON line): {"ok": true, "message": "..."} or {"ok": false, "error": "..."}

Accounts created here are marked with the comment "webconsole user", have no
home directory and no shell (web logins only). Deleting one removes the
account; deleting any other member only takes them out of the group.
"""

import grp
import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import time

from .authhelper import env_list, peer_uid, reply, user_groups
from .pamauth import authenticate

MARK = "webconsole user"
NAME_RE = re.compile(r"^[a-z_][a-z0-9_-]{0,31}$")
MIN_PASSWORD = 8


def uid_min():
    try:
        with open("/etc/login.defs") as f:
            for line in f:
                p = line.split()
                if len(p) >= 2 and p[0] == "UID_MIN" and p[1].isdigit():
                    return int(p[1])
    except OSError:
        pass
    return 1000


def run(*argv, stdin=None):
    p = subprocess.run(argv, input=stdin, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                       universal_newlines=True, timeout=60)
    return p.returncode, p.stdout.strip()


def set_password(user, password):
    if "\n" in password or ":" in user:
        return 1, "invalid password"
    rc, out = run("chpasswd", stdin="%s:%s\n" % (user, password))
    if rc == 0 and shutil.which("faillock"):
        run("faillock", "--user", user, "--reset")
    return rc, out


def handle(req, users_group, admins):
    op = req.get("op")
    user = str(req.get("user") or "").strip()
    password = str(req.get("password") or "")
    actor = str(req.get("admin") or "")
    if op not in ("add", "delete", "passwd"):
        return {"ok": False, "error": "unknown operation"}
    if not NAME_RE.match(user) or user == "root":
        return {"ok": False, "error": "user names are lower case letters, digits, - and _ (up to 32)"}
    if user == actor:
        return {"ok": False, "error": "you can't change your own account here"}
    if op in ("add", "passwd") and password and len(password) < MIN_PASSWORD:
        return {"ok": False, "error": "passwords need at least %d characters" % MIN_PASSWORD}
    try:
        grp.getgrnam(users_group)
    except KeyError:
        return {"ok": False, "error": "group %s doesn't exist; rerun install.sh" % users_group}

    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        pw = None
    groups = user_groups(user) if pw else []
    if pw and (pw.pw_uid < uid_min() or admins.intersection(groups)):
        return {"ok": False, "error": "%s is a system or administrator account; manage it on the box itself" % user}
    managed = bool(pw) and pw.pw_gecos.split(",")[0] == MARK

    if op == "add":
        if pw is None:
            if not password:
                return {"ok": False, "error": "a new user needs a password"}
            shell = shutil.which("nologin") or "/usr/sbin/nologin"
            rc, out = run("useradd", "-M", "-s", shell, "-c", MARK, "-G", users_group, user)
            if rc != 0:
                return {"ok": False, "error": out or "useradd failed"}
            rc, out = set_password(user, password)
            if rc != 0:
                run("userdel", user)
                return {"ok": False, "error": out or "could not set the password"}
            return {"ok": True, "message": "Created %s" % user}
        if users_group in groups:
            return {"ok": False, "error": "%s is already a console user" % user}
        rc, out = run("gpasswd", "-a", user, users_group)
        if rc != 0:
            return {"ok": False, "error": out or "gpasswd failed"}
        msg = "Added the existing account %s; it logs in with its own Linux password" % user
        if password:
            if set_password(user, password)[0] == 0:
                msg = "Added the existing account %s and set its password" % user
        return {"ok": True, "message": msg}

    if pw is None or users_group not in groups:
        return {"ok": False, "error": "%s is not a console user" % user}
    if op == "passwd":
        if not password:
            return {"ok": False, "error": "enter the new password"}
        rc, out = set_password(user, password)
        return {"ok": rc == 0, "message": "Password changed for %s" % user} if rc == 0 else \
            {"ok": False, "error": out or "chpasswd failed"}
    # delete
    if managed:
        rc, out = run("userdel", user)
        msg = "Deleted %s" % user
    else:
        rc, out = run("gpasswd", "-d", user, users_group)
        msg = "Removed %s from %s (the Linux account itself was kept)" % (user, users_group)
    return {"ok": True, "message": msg} if rc == 0 else {"ok": False, "error": out or "failed"}


def main():
    admins = set(env_list("WEBCONSOLE_ADMIN_GROUPS", "wheel sudo"))
    users_group = os.environ.get("WEBCONSOLE_USERS_GROUP", "webconsole-users")
    service_user = os.environ.get("WEBCONSOLE_SERVICE_USER", "webconsole")
    out = sys.stdout.buffer
    import socket
    try:
        sock = socket.socket(fileno=os.dup(0))
        uid = peer_uid(sock)
        ok_uids = {0}
        try:
            ok_uids.add(pwd.getpwnam(service_user).pw_uid)
        except KeyError:
            pass
        if uid not in ok_uids:
            return reply(out, ok=False, error="caller not allowed")
    except OSError:
        pass  # not a socket (manual testing from a shell)

    try:
        req = json.loads(sys.stdin.buffer.readline(16384).decode("utf-8"))
        actor, actor_pw = str(req["admin"]), str(req["admin_password"])
    except (ValueError, KeyError, UnicodeDecodeError):
        return reply(out, ok=False, error="bad request")
    if not NAME_RE.match(actor) and not re.match(r"^[a-z_][a-z0-9_.@-]{0,63}$", actor, re.I):
        return reply(out, ok=False, error="bad request")
    ok, _ = authenticate(actor, actor_pw) if actor != "root" and actor_pw else (False, "")
    if not ok or not admins.intersection(user_groups(actor)):
        time.sleep(1.5)
        return reply(out, ok=False, error="Your password is wrong, or you're not an administrator")
    res = handle(req, users_group, admins)
    sys.stderr.write("webconsole user admin: %s %s %s -> %s\n" % (
        actor, req.get("op"), req.get("user"), res.get("message") or res.get("error")))
    reply(out, **res)


if __name__ == "__main__":
    main()
