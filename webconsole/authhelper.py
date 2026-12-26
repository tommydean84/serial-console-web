"""Root-side login check for the web console (socket-activated, one process
per connection, stdin/stdout = the connection).

Request (one JSON line):  {"user": "alice", "password": "..."}
Reply   (one JSON line):  {"ok": true, "user": "alice", "groups": [...], "admin": true}

It only answers yes/no for members of the allowed groups, never for root, and
only to the webconsole service user (checked with SO_PEERCRED, on top of the
socket's 0660 root:webconsole permissions).
"""

import grp
import json
import os
import pwd
import re
import socket
import struct
import sys
import time

from .pamauth import authenticate

USER_RE = re.compile(r"^[a-z_][a-z0-9_.@-]{0,63}\$?$", re.I)


def env_list(name, default):
    return (os.environ.get(name) or default).split()


def user_groups(user):
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        return []
    names = {g.gr_name for g in grp.getgrall() if user in g.gr_mem}
    try:
        names.add(grp.getgrgid(pw.pw_gid).gr_name)
    except KeyError:
        pass
    return sorted(names)


def peer_uid(sock):
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def reply(out, **kw):
    out.write((json.dumps(kw) + "\n").encode())
    out.flush()


def main():
    allowed = set(env_list("WEBCONSOLE_LOGIN_GROUPS", "webconsole-users wheel sudo"))
    admins = set(env_list("WEBCONSOLE_ADMIN_GROUPS", "wheel sudo"))
    service_user = os.environ.get("WEBCONSOLE_SERVICE_USER", "webconsole")
    out = sys.stdout.buffer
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

    line = sys.stdin.buffer.readline(8192)
    try:
        req = json.loads(line.decode("utf-8"))
        user, password = str(req["user"]), str(req["password"])
    except (ValueError, KeyError, UnicodeDecodeError):
        return reply(out, ok=False, error="bad request")

    def deny(msg="Wrong user name or password"):
        time.sleep(1.5)  # slow down guessing
        reply(out, ok=False, error=msg)

    if not USER_RE.match(user) or user == "root" or not password:
        return deny()
    groups = user_groups(user)
    if not groups:
        return deny()
    ok, msg = authenticate(user, password)
    if not ok:
        return deny()
    if not allowed.intersection(groups):
        return deny("%s is not in a group allowed to use the console (%s)"
                    % (user, ", ".join(sorted(allowed))))
    reply(out, ok=True, user=user, groups=groups, admin=bool(admins.intersection(groups)))


if __name__ == "__main__":
    main()
