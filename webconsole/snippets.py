"""Snippets: named bits of text to send to a console from a menu.

Shared by everyone on the box, grouped by device type ("Cisco IOS", "Dell
iDRAC", ...), in snippets.json. Same rule as saved connections: console users
can't change or delete the ones an administrator added. A new box starts with
a few common ones, which administrators can edit or delete.
"""

import json
import os
import secrets
import time

MAX_SNIPPETS = 300
MAX_TEXT = 4000

STARTER = [
    ("Cisco IOS", "No paging", "terminal length 0"),
    ("Cisco IOS", "Version and uptime", "show version"),
    ("Cisco IOS", "Interfaces, brief", "show ip interface brief"),
    ("Cisco IOS", "Save the config", "copy running-config startup-config"),
    ("Dell iDRAC (racadm)", "System info", "racadm getsysinfo"),
    ("Dell iDRAC (racadm)", "Network settings", "racadm getniccfg"),
    ("HPE iLO", "Server power", "power"),
    ("HPE iLO", "Virtual serial port", "vsp"),
    ("Linux", "Disk space and uptime", "df -h; uptime"),
    ("Linux", "Network addresses", "ip -br addr"),
]


class SnippetError(ValueError):
    pass


class SnippetStore(object):
    def __init__(self, path):
        self.path = path
        self.items = {}
        try:
            with open(path) as f:
                for s in json.load(f).get("snippets", []):
                    if isinstance(s, dict) and s.get("id") and s.get("text"):
                        self.items[s["id"]] = s
        except FileNotFoundError:
            now = time.time()
            for i, (group, name, text) in enumerate(STARTER):
                sid = secrets.token_hex(4)
                self.items[sid] = {"id": sid, "group": group, "name": name, "text": text,
                                   "owner": "", "owner_admin": True, "created": now + i * 1e-3}
        except (OSError, ValueError, AttributeError):
            pass

    def _write(self):
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"snippets": list(self.items.values())}, f, indent=1)
        os.replace(tmp, self.path)

    def list(self):
        return sorted(self.items.values(), key=lambda s: ((s.get("group") or "").lower(), s.get("created", 0)))

    def upsert(self, data, sid=None, owner=None, owner_admin=False):
        name = " ".join(str(data.get("name") or "").split())[:80]
        group = " ".join(str(data.get("group") or "").split())[:40]
        text = str(data.get("text") or "").replace("\r\n", "\n").replace("\r", "\n").rstrip("\n")
        if not name:
            raise SnippetError("Give the snippet a name")
        if not text.strip():
            raise SnippetError("The snippet has no text to send")
        if len(text) > MAX_TEXT:
            raise SnippetError("Snippets are limited to %d characters" % MAX_TEXT)
        if any(ord(c) < 32 and c not in "\n\t" for c in text):
            raise SnippetError("Snippets can't contain control characters")
        old = self.items.get(sid) if sid else None
        if not old and len(self.items) >= MAX_SNIPPETS:
            raise SnippetError("Too many snippets (%d)" % MAX_SNIPPETS)
        s = dict(old) if old else {"id": secrets.token_hex(4), "owner": owner or "",
                                   "owner_admin": bool(owner_admin), "created": time.time()}
        s.update(name=name, group=group, text=text)
        self.items[s["id"]] = s
        self._write()
        return s

    def delete(self, sid):
        if self.items.pop(sid, None) is not None:
            self._write()
            return True
        return False
