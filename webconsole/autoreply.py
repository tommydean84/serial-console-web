"""Watching console output: saved-password logins and auto-replies.

Auto-login: for SSH and telnet connections with a saved password, the box
types the password when the login prompt shows up (and the user name at a
telnet "login:" prompt). Each saved password is typed once per session, only
in the first minutes after connecting, so a wrong one can't lock the account
out and a later "Password:" (sudo, enable) is left to the person.

Auto-replies: per console rules, "when the output shows X, send Y", for things
like "Press RETURN to get started" or "--More--". They run on the box, so they
work in every tab and in the tiled view, and only while someone has control.
A rule that fires too often in a short time is paused for the session.
"""

import codecs
import collections
import json
import os
import re
import time

MAX_RULES = 20
LOGIN_WINDOW = {"ssh": 90, "telnet": 300}
BURST = (30, 10.0)  # at most 30 fires in 10 seconds per rule, then it's paused

_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[()][0-9A-Za-z]|\x1b[@-_]")
_SSH_PROMPT = re.compile(r"(?:([^\s@'()]+)@([^\s']+)'s password:|\(([^\s@()]+)@([^\s)]+)\) [Pp]assword:)\s*$")
_PW_PROMPT = re.compile(r"(?i)(?:^|\n)[^\n]{0,40}password\s*:\s*$")
_LOGIN_PROMPT = re.compile(r"(?i)(?:^|\n)[^\n]{0,40}(?:login|username|user name)\s*:\s*$")


def serial_console_id(device):
    """A name for a serial port that survives re-plugging: its by-id link if
    it has one, else the device name (ttyUSB0)."""
    d = "/dev/serial/by-id"
    try:
        for name in sorted(os.listdir(d)):
            if os.path.realpath(os.path.join(d, name)) == device:
                return "port:" + name
    except OSError:
        pass
    return "port:" + os.path.basename(device)


def clean_rules(rules):
    if not isinstance(rules, list):
        raise ValueError("rules must be a list")
    if len(rules) > MAX_RULES:
        raise ValueError("at most %d auto-replies per console" % MAX_RULES)
    out = []
    for r in rules:
        if not isinstance(r, dict):
            raise ValueError("bad rule")
        when = str(r.get("when") or "")
        send = str(r.get("send") or "")
        if not when.strip():
            raise ValueError("Each auto-reply needs the text to wait for")
        if len(when) > 200 or len(send) > 200:
            raise ValueError("Auto-reply text is limited to 200 characters")
        if any(c in when for c in "\r\n"):
            raise ValueError("The text to wait for must be on one line")
        if any(ord(c) < 32 and c not in "\t" for c in send):
            raise ValueError("The reply can't contain control characters; tick \u201cthen Enter\u201d for Enter")
        enter = bool(r.get("enter", True))
        if not send and not enter:
            raise ValueError("Auto-reply for \u201c%s\u201d sends nothing" % when[:40])
        out.append({"when": when, "send": send, "enter": enter, "on": bool(r.get("on", True))})
    return out


class AutoReplyStore(object):
    """{console id: [rules]} in autoreplies.json."""

    def __init__(self, path):
        self.path = path
        self.data = {}
        try:
            with open(path) as f:
                d = json.load(f)
            if isinstance(d, dict):
                self.data = {k: clean_rules(v.get("rules", [])) for k, v in d.get("consoles", {}).items()}
        except (OSError, ValueError, AttributeError):
            self.data = {}

    def get(self, cid):
        return list(self.data.get(cid, []))

    def set(self, cid, rules):
        rules = clean_rules(rules)
        if rules:
            self.data[cid] = rules
        else:
            self.data.pop(cid, None)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"consoles": {k: {"rules": v} for k, v in self.data.items()}}, f, indent=2, sort_keys=True)
        os.replace(tmp, self.path)
        return rules


class Watcher(object):
    """Fed every chunk of console output; returns what to type back.

    feed(bytes, has_controller) -> list of (bytes, note or None)
    """

    def __init__(self, kind, creds=None, rules=None, enter=b"\r"):
        self.kind = kind
        self.enter = enter
        self.dec = codecs.getincrementaldecoder("utf-8")("replace")
        self.buf = ""
        # login: [{"user", "host", "password", "main"}], each typed once
        self.creds = [dict(c, used=False) for c in (creds or []) if c.get("password")]
        self.user_sent = False
        self.login_until = time.monotonic() + LOGIN_WINDOW.get(kind, 0)
        self.set_rules(rules or [])

    def set_rules(self, rules):
        self.rules = [dict(r, fired=collections.deque(), paused=False) for r in rules if r.get("on", True)]

    def _login_open(self):
        return time.monotonic() < self.login_until and any(not c["used"] for c in self.creds)

    def feed(self, data, has_controller=True):
        text = _ANSI.sub("", self.dec.decode(data)).replace("\r", "")
        if not text:
            return []
        before = len(self.buf)
        self.buf += text
        out = []
        if self._login_open():
            out += self._login()
        if self.rules and has_controller:
            out += self._rules(before)
        if len(self.buf) > 2000:
            self.buf = self.buf[-1000:]
        return out

    def _login(self):
        tail = self.buf[-300:]
        last = tail.rsplit("\n", 1)[-1]
        if last.lstrip().startswith("[sudo]"):
            return []
        main = next((c for c in self.creds if c.get("main")), None)
        if self.kind == "ssh":
            m = _SSH_PROMPT.search(tail)
            if m:
                user, host = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
                for c in self.creds:
                    if not c["used"] and c["user"] == user and c["host"].lower() == host.lower():
                        return self._type(c)
                return []
            if main and not main["used"] and _PW_PROMPT.search(tail):
                return self._type(main)
            return []
        # telnet: user name at "login:", then the password
        if main and not self.user_sent and main.get("user") and _LOGIN_PROMPT.search(tail):
            self.user_sent = True
            self.buf += "\n"   # so the same prompt doesn't match again
            return [(main["user"].encode() + self.enter, None)]
        if main and not main["used"] and _PW_PROMPT.search(tail):
            return self._type(main)
        return []

    def _type(self, c):
        c["used"] = True
        self.buf += "\n"
        return [(c["password"].encode() + self.enter,
                 "Typed the saved password for %s@%s" % (c["user"], c["host"]) if c.get("user") else
                 "Typed the saved password")]

    def _rules(self, before):
        out = []
        now = time.monotonic()
        low = self.buf.lower()
        for r in self.rules:
            if r["paused"]:
                continue
            w = r["when"].lower()
            start = max(0, before - len(w) + 1)
            if low.find(w, start) < 0:
                continue
            f = r["fired"]
            while f and now - f[0] > BURST[1]:
                f.popleft()
            if len(f) >= BURST[0]:
                r["paused"] = True
                out.append((b"", "Auto-reply for \u201c%s\u201d paused: it fired %d times in %d seconds"
                            % (r["when"][:40], BURST[0], BURST[1])))
                continue
            f.append(now)
            out.append((r["send"].encode() + (self.enter if r["enter"] else b""), None))
        return out
