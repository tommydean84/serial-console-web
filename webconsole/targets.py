"""Network console targets: IPMI Serial-over-LAN, SSH and telnet.

Saved targets live in a JSON file in the service's state directory, readable
only by the service user (it can hold IPMI passwords). Ad-hoc connections are
kept in memory only.
"""

import asyncio
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import time

from .channels import PtyChannel

KINDS = ("ipmi", "ssh", "telnet")
DEFAULT_PORTS = {"ipmi": 623, "ssh": 22, "telnet": 23}
POWER_ACTIONS = ("status", "on", "off", "cycle", "reset", "soft")

_HOST_RE = re.compile(r"^[A-Za-z0-9_.:\[\]%-]{1,253}$")
_USER_RE = re.compile(r"^[A-Za-z0-9_.@\\-]{1,64}$")


class TargetError(ValueError):
    pass


def _clean_host(h):
    h = str(h or "").strip()
    if not h or h.startswith("-") or not _HOST_RE.match(h):
        raise TargetError("invalid host name or address")
    return h


def _clean_user(u, required=False):
    u = str(u or "").strip()
    if not u:
        if required:
            raise TargetError("user name is required")
        return ""
    if u.startswith("-") or not _USER_RE.match(u):
        raise TargetError("invalid user name")
    return u


def normalize(data, existing=None, actor=None):
    """Validate a target dict from the browser. Keeps the stored password
    when the browser sends none (it never receives stored passwords).
    actor is the user saving it: a newly typed password belongs to them."""
    t = {}
    kind = str(data.get("kind", "")).lower()
    if kind not in KINDS:
        raise TargetError("kind must be one of: " + ", ".join(KINDS))
    t["kind"] = kind
    t["host"] = _clean_host(data.get("host"))
    try:
        t["port"] = int(data.get("port") or DEFAULT_PORTS[kind])
    except (TypeError, ValueError):
        raise TargetError("invalid port")
    if not 1 <= t["port"] <= 65535:
        raise TargetError("invalid port")
    t["user"] = _clean_user(data.get("user"), required=(kind == "ssh"))
    t["name"] = str(data.get("name") or "").strip()[:80] or ("%s %s" % (kind.upper(), t["host"]))
    notes = " ".join(str(data.get("notes") or "").split())[:500]
    if notes:
        t["notes"] = notes
    if kind == "ipmi":
        t["ipmi_iface"] = "lan" if data.get("ipmi_iface") == "lan" else "lanplus"
        c = str(data.get("cipher", "")).strip()
        if c and not (c.isdigit() and 0 <= int(c) <= 17):
            raise TargetError("cipher suite must be 0-17")
        t["cipher"] = c
    # A saved password: IPMI hands it to ipmitool; SSH and telnet type it at
    # the login prompt. Never sent back to the browser. It belongs to whoever
    # typed it and is used only for them, unless they share it.
    pw = data.get("password")
    if pw:
        if len(str(pw)) > 128 or any(ord(ch) < 32 for ch in str(pw)):
            raise TargetError("invalid password")
        t["password"] = str(pw)
        t["password_owner"] = actor or ""
        t["password_shared"] = bool(data.get("password_shared"))
    elif existing and existing.get("password") and not data.get("clear_password") and existing.get("kind") == kind:
        t["password"] = existing["password"]
        if "password_owner" in existing:
            t["password_owner"] = existing["password_owner"]
            shared = bool(existing.get("password_shared"))
            # only the person who saved it can share it or take it back
            if "password_shared" in data and existing["password_owner"] == (actor or ""):
                shared = bool(data.get("password_shared"))
            t["password_shared"] = shared
        else:
            t["password_shared"] = True  # saved before owners were recorded
    if kind == "ssh":
        t["ignore_hostkey"] = bool(data.get("ignore_hostkey"))
        t["legacy"] = bool(data.get("legacy"))
        t["use_key"] = bool(data.get("use_key"))
        jump = str(data.get("jump") or "").strip()
        if jump:
            if not re.match(r"^[0-9a-f]{8}$", jump) or (existing and jump == existing.get("id")):
                raise TargetError("pick a saved SSH connection as the jump host")
            t["jump"] = jump
    return t


def may_change(t, is_admin):
    """Admins may change any saved connection; console users only those not
    added by an administrator. Connections saved before owners were recorded
    count as an administrator's."""
    return bool(is_admin) or not t.get("owner_admin", "owner" not in t)


def password_usable(t, user):
    """May this person's sessions use the saved password? Shared ones (and
    those saved before owners were recorded) yes; personal ones only for
    the person who saved them."""
    if not t.get("password"):
        return False
    if t.get("password_shared", "password_owner" not in t):
        return True
    return t.get("password_owner", "") == (user or "")


def for_user(t, user):
    """The target as this person may use it: without a password that isn't
    theirs, so it's neither typed at the login prompt nor given to ipmitool."""
    if t is None or not t.get("password") or password_usable(t, user):
        return t
    return {k: v for k, v in t.items() if k != "password"}


def public(t, user=None):
    out = {k: v for k, v in t.items() if k != "password"}
    out["has_password"] = bool(t.get("password"))
    if t.get("password"):
        out["password_shared"] = bool(t.get("password_shared", "password_owner" not in t))
        out["password_mine"] = bool(t.get("password_owner")) and t.get("password_owner") == (user or "")
        out["password_usable"] = password_usable(t, user)
    return out


class TargetStore(object):
    def __init__(self, path):
        self.path = path
        self.saved = {}
        self.temp = {}  # id -> (target, created)
        self.load()

    def load(self):
        try:
            with open(self.path) as f:
                data = json.load(f)
            self.saved = {k: v for k, v in data.get("targets", {}).items() if v.get("kind") in KINDS}
        except (OSError, ValueError):
            self.saved = {}

    def save(self):
        d = os.path.dirname(self.path)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = self.path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump({"targets": self.saved}, f, indent=2, sort_keys=True)
        os.replace(tmp, self.path)

    def get(self, tid):
        if tid in self.saved:
            return self.saved[tid]
        if tid in self.temp:
            return self.temp[tid][0]
        return None

    def upsert(self, data, tid=None, owner=None, owner_admin=False):
        existing = self.saved.get(tid) if tid else None
        t = normalize(data, existing, actor=owner)
        self._check_jump(t, tid)
        tid = tid if existing else secrets.token_hex(4)
        t["id"] = tid
        if existing:  # editing never changes who added it
            for k in ("owner", "owner_admin"):
                if k in existing:
                    t[k] = existing[k]
        else:
            t["owner"] = owner or ""
            t["owner_admin"] = bool(owner_admin)
        self.saved[tid] = t
        self.save()
        return t

    def _check_jump(self, t, tid=None):
        j = t.get("jump")
        if not j:
            return
        jt = self.saved.get(j)
        if not jt or jt["kind"] != "ssh":
            raise TargetError("the jump host must be a saved SSH connection")
        if j == tid or jt.get("jump") == tid and tid:
            raise TargetError("a connection can't be its own jump host")

    def delete(self, tid):
        if self.saved.pop(tid, None) is not None:
            self.save()
            return True
        return False

    def add_temp(self, data, owner=None):
        now = time.time()
        for k, (_, created) in list(self.temp.items()):
            if now - created > 12 * 3600:
                del self.temp[k]
        t = normalize(dict(data, password_shared=False), actor=owner)
        self._check_jump(t)
        t["id"] = "tmp-" + secrets.token_hex(4)
        t["temporary"] = True
        self.temp[t["id"]] = (t, now)
        return t


# --------------------------------------------------------------------------
# Building the commands
# --------------------------------------------------------------------------

def child_env(state_dir, extra=None):
    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": state_dir,
        "TERM": "xterm-256color",
        "LANG": "C.UTF-8",
    }
    if extra:
        env.update(extra)
    return env


def session_key(t):
    """Sessions with the same key share one connection (and its lock).
    A BMC allows only one SOL session, so IPMI is keyed by host; SSH and
    telnet sessions are independent."""
    if t["kind"] == "ipmi":
        return "ipmi:%s" % t["host"]
    return None


def _ipmi_base(t, password=None):
    argv = ["ipmitool", "-I", t.get("ipmi_iface", "lanplus"), "-H", t["host"],
            "-p", str(t.get("port", 623))]
    if t.get("user"):
        argv += ["-U", t["user"]]
    if t.get("cipher"):
        argv += ["-C", str(t["cipher"])]
    pw = password if password is not None else t.get("password")
    extra = {}
    if pw:
        argv.append("-E")                # read password from IPMI_PASSWORD, not argv
        extra["IPMI_PASSWORD"] = pw
    return argv, extra


_legacy_cache = {}


def _ssh_supported(query):
    if query not in _legacy_cache:
        try:
            out = subprocess.run(["ssh", "-Q", query], capture_output=True, text=True, timeout=5).stdout
            _legacy_cache[query] = set(out.split())
        except (OSError, subprocess.SubprocessError):
            _legacy_cache[query] = set()
    return _legacy_cache[query]


def _legacy_opts():
    """Re-enable old algorithms that ageing switches need, but only the ones
    this ssh still knows (unknown names make ssh refuse to start)."""
    want = {
        "KexAlgorithms": ("kex", ["diffie-hellman-group14-sha1", "diffie-hellman-group-exchange-sha1",
                                  "diffie-hellman-group1-sha1"]),
        "HostKeyAlgorithms": ("key", ["ssh-rsa", "ssh-dss"]),
        "PubkeyAcceptedAlgorithms": ("key", ["ssh-rsa"]),
        "Ciphers": ("cipher", ["aes128-cbc", "aes256-cbc", "3des-cbc"]),
    }
    opts = []
    for opt, (query, algs) in want.items():
        ok = [a for a in algs if a in _ssh_supported(query)]
        if ok:
            opts += ["-o", "%s=+%s" % (opt, ",".join(ok))]
    return opts


# --------------------------------------------------------------------------
# The box's own SSH keys (for connections with "log in with this box's key")
# --------------------------------------------------------------------------

KEY_TYPES = (("ed25519", ["-t", "ed25519"]), ("rsa", ["-t", "rsa", "-b", "3072"]))


def key_dir(state_dir):
    return os.path.join(state_dir, "ssh-keys")


def ensure_keys(state_dir):
    """Create the box's keys on first use: ed25519, plus RSA for old switches
    that only know ssh-rsa. Returns {type: public key line}."""
    d = key_dir(state_dir)
    os.makedirs(d, mode=0o700, exist_ok=True)
    out = {}
    for name, args in KEY_TYPES:
        path = os.path.join(d, "id_" + name)
        if not os.path.exists(path):
            comment = "webconsole@" + os.uname().nodename
            subprocess.run(["ssh-keygen", "-q", "-N", "", "-C", comment, "-f", path] + args,
                           check=True, capture_output=True, timeout=60)
        try:
            with open(path + ".pub") as f:
                out[name] = f.read().strip()
        except OSError:
            pass
    return out


def _ssh_opts(t, state_dir):
    """ssh options for a connection; shared by the connection itself and by
    the ssh that reaches it through a jump host."""
    argv = ["-p", str(t["port"]), "-o", "ConnectTimeout=15"]
    if t.get("ignore_hostkey"):
        argv += ["-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                 "-o", "LogLevel=ERROR"]
    else:
        argv += ["-o", "StrictHostKeyChecking=accept-new",
                 "-o", "UserKnownHostsFile=%s" % os.path.join(state_dir, "known_hosts")]
    if t.get("legacy"):
        argv += _legacy_opts()
    if t.get("use_key"):
        try:
            ensure_keys(state_dir)
        except (OSError, subprocess.SubprocessError):
            pass
        for name, _ in KEY_TYPES:
            argv += ["-i", os.path.join(key_dir(state_dir), "id_" + name)]
        argv += ["-o", "IdentitiesOnly=yes"]
    return argv


def login_creds(t, jump=None):
    """What the output watcher may type at login prompts."""
    creds = []
    if t.get("password") and t["kind"] in ("ssh", "telnet"):
        creds.append({"user": t.get("user", ""), "host": t["host"], "password": t["password"], "main": True})
    if jump and jump.get("password"):
        creds.append({"user": jump.get("user", ""), "host": jump["host"], "password": jump["password"]})
    return creds


def make_channel(t, state_dir, sftp=False, jump=None):
    kind = t["kind"]
    if kind == "ipmi":
        argv, extra = _ipmi_base(t)
        if not t.get("password"):
            argv.append("-a")            # ipmitool prompts for the password in the terminal
        argv += ["sol", "activate"]

        def brk(last):
            # ipmitool escapes are only recognised at the start of a line
            return [b"~B"] if last in (b"\r", b"\n") else [b"\r", b"~B"]
        return PtyChannel("ipmi", argv, child_env(state_dir, extra), break_seq=brk, quit_seq=b"\r~.")
    if kind == "ssh":
        # -e none: no "~." style escapes, so every key goes to the device
        argv = ["ssh", "-e", "none", "-o", "ServerAliveInterval=30"] + _ssh_opts(t, state_dir)
        if jump:
            # Our own ProxyCommand rather than -J, so the jump host gets its
            # own host key, algorithm and key settings too.
            hop = ["ssh"] + _ssh_opts(jump, state_dir) + ["-W", "[%h]:%p", "-l", jump["user"], "--", jump["host"]]
            argv += ["-o", "ProxyCommand=" + " ".join(shlex.quote(a) for a in hop)]
        cpath = None
        if sftp:
            # The file browser reuses this login through a private master socket.
            # A fresh random name per terminal, so nobody else's session can use it.
            from .sftp import control_path
            try:
                cpath = control_path(state_dir, secrets.token_hex(8))
                argv += ["-o", "ControlMaster=yes", "-o", "ControlPath=" + cpath]
            except OSError:
                cpath = None
        argv += ["-l", t["user"], "--", t["host"]]
        ch = PtyChannel("ssh", argv, child_env(state_dir))
        ch.control_path = cpath
        return ch
    if kind == "telnet":
        # Move the telnet client's escape key from Ctrl-] (which people type at
        # network gear, e.g. to leave a nested telnet) to Ctrl-^, which nobody does.
        argv = ["telnet", "-e", "^^", t["host"], str(t["port"])]

        def brk(last):
            return [b"\x1e", b"send brk\r"]   # escape key, then telnet's "send brk"
        return PtyChannel("telnet", argv, child_env(state_dir), break_seq=brk, quit_seq=b"\x1equit\r")
    raise TargetError("unknown kind")


async def ipmi_command(t, args, password=None, timeout=20):
    """Run a one-shot ipmitool command, e.g. ["chassis", "power", "status"]."""
    if not shutil.which("ipmitool"):
        return 127, "ipmitool is not installed on the console server"
    argv, extra = _ipmi_base(t, password)
    if "-E" not in argv:
        return 1, "No password saved for this BMC. Enter it and try again."
    env = child_env(os.environ.get("HOME", "/tmp"), extra)
    proc = await asyncio.create_subprocess_exec(
        *(argv + list(args)), stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, env=env)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "ipmitool timed out talking to %s" % t["host"]
    return proc.returncode, out.decode("utf-8", "replace").strip()
