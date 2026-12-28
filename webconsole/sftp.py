"""File browser for SSH consoles: a small SFTP (version 3) client.

It doesn't log in on its own. The terminal's ssh is started as a connection
master (ControlMaster) on a private socket, and the browser opens an "sftp"
subsystem channel through that already logged-in connection, the way an
OpenSSH "ssh -S <socket>" client does. So there's no second password prompt,
and the browser only works while the terminal is connected.

An ssh master waits for its multiplexed channels before it exits, so the
channel is closed after a few idle seconds: typing "exit" in the terminal then
isn't held up by an open browser.
"""

import asyncio
import os
import posixpath
import stat
import struct

# packet types
INIT, VERSION = 1, 2
OPEN, CLOSE, READ, WRITE, LSTAT, FSTAT, SETSTAT = 3, 4, 5, 6, 7, 8, 9
OPENDIR, READDIR, REMOVE, MKDIR, RMDIR, REALPATH, STAT, RENAME = 11, 12, 13, 14, 15, 16, 17, 18
STATUS, HANDLE, DATA, NAME, ATTRS = 101, 102, 103, 104, 105

# open flags
F_READ, F_WRITE, F_APPEND, F_CREAT, F_TRUNC, F_EXCL = 1, 2, 4, 8, 0x10, 0x20

# attribute flags
A_SIZE, A_UIDGID, A_PERM, A_TIME, A_EXT = 1, 2, 4, 8, 0x80000000

OK, EOF, NO_SUCH_FILE, PERMISSION_DENIED = 0, 1, 2, 3
MESSAGES = {NO_SUCH_FILE: "No such file or folder", PERMISSION_DENIED: "Permission denied",
            4: "Failed", 5: "Bad message", 8: "Not supported by this server"}

CHUNK = 32768
PIPELINE = 16
IDLE_CLOSE = 3.0
MAX_EDIT = 2 * 1024 * 1024


class SFTPError(Exception):
    def __init__(self, message, code=None):
        Exception.__init__(self, message)
        self.code = code


def _s(b):
    return struct.pack(">I", len(b)) + b


def _enc(path):
    return _s(path.encode("utf-8", "surrogateescape"))


class _Reader(object):
    def __init__(self, data):
        self.d, self.i = data, 0

    def u32(self):
        v = struct.unpack_from(">I", self.d, self.i)[0]
        self.i += 4
        return v

    def u64(self):
        v = struct.unpack_from(">Q", self.d, self.i)[0]
        self.i += 8
        return v

    def bytes(self):
        n = self.u32()
        v = self.d[self.i:self.i + n]
        self.i += n
        return v

    def str(self):
        return self.bytes().decode("utf-8", "surrogateescape")

    def attrs(self):
        flags = self.u32()
        a = {}
        if flags & A_SIZE:
            a["size"] = self.u64()
        if flags & A_UIDGID:
            a["uid"], a["gid"] = self.u32(), self.u32()
        if flags & A_PERM:
            a["perm"] = self.u32()
        if flags & A_TIME:
            a["atime"], a["mtime"] = self.u32(), self.u32()
        if flags & A_EXT:
            for _ in range(self.u32()):
                self.bytes()
                self.bytes()
        return a


def _attrs(perm=None):
    if perm is None:
        return struct.pack(">I", 0)
    return struct.pack(">II", A_PERM, perm & 0o7777)


class Client(object):
    """One sftp channel through the terminal's ssh master."""

    def __init__(self, argv, env):
        self.argv, self.env = argv, env
        self.proc = None
        self.next_id = 0
        self.waiting = {}
        self.reader = None
        self.busy = 0
        self.idle_timer = None
        self.lock = asyncio.Lock()

    async def _start(self):
        sock = self.argv[self.argv.index("-S") + 1]
        if not os.path.exists(sock):
            raise SFTPError("The SSH session isn't logged in yet, or has ended. Log in in the terminal, then press Refresh.")
        self.proc = await asyncio.create_subprocess_exec(
            *self.argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, env=self.env, start_new_session=True)
        self.proc.stdin.write(struct.pack(">IBI", 5, INIT, 3))
        try:
            hdr = await asyncio.wait_for(self.proc.stdout.readexactly(4), 15)
            body = await self.proc.stdout.readexactly(struct.unpack(">I", hdr)[0])
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            err = b""
            try:
                err = await asyncio.wait_for(self.proc.stderr.read(2000), 1)
            except asyncio.TimeoutError:
                pass
            await self._kill()
            raise SFTPError(_explain(err.decode("utf-8", "replace")))
        if body[:1] != bytes([VERSION]):
            await self._kill()
            raise SFTPError("The server's file transfer (SFTP) didn't answer properly")
        self.reader = asyncio.ensure_future(self._read_loop())

    async def _read_loop(self):
        proc = self.proc
        try:
            while True:
                hdr = await proc.stdout.readexactly(4)
                body = await proc.stdout.readexactly(struct.unpack(">I", hdr)[0])
                rid = struct.unpack_from(">I", body, 1)[0]
                fut = self.waiting.pop(rid, None)
                if fut and not fut.done():
                    fut.set_result((body[0], _Reader(body[5:])))
        except (asyncio.IncompleteReadError, ConnectionError, asyncio.CancelledError):
            pass
        finally:
            for fut in self.waiting.values():
                if not fut.done():
                    fut.set_exception(SFTPError("The SSH session ended"))
            self.waiting.clear()
            if self.proc is proc:
                self.proc = None

    async def _kill(self):
        proc, self.proc = self.proc, None
        if self.reader:
            self.reader.cancel()
            self.reader = None
        if proc and proc.returncode is None:
            try:
                proc.stdin.close()
            except Exception:
                pass
            try:
                await asyncio.wait_for(proc.wait(), 2)
            except asyncio.TimeoutError:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

    async def close(self):
        if self.idle_timer:
            self.idle_timer.cancel()
            self.idle_timer = None
        await self._kill()

    # Everything that talks to the server runs inside "async with client:",
    # which opens the channel if needed and closes it once idle.
    async def __aenter__(self):
        if self.idle_timer:
            self.idle_timer.cancel()
            self.idle_timer = None
        self.busy += 1
        try:
            async with self.lock:
                if self.proc is None or self.proc.returncode is not None:
                    await self._start()
        except BaseException:
            self.busy -= 1
            raise
        return self

    async def __aexit__(self, *exc):
        self.busy -= 1
        if self.busy == 0:
            loop = asyncio.get_event_loop()
            self.idle_timer = loop.call_later(IDLE_CLOSE, lambda: asyncio.ensure_future(self._idle()))

    async def _idle(self):
        if self.busy == 0:
            await self._kill()

    def _send(self, ptype, payload):
        if self.proc is None:
            raise SFTPError("The SSH session ended")
        self.next_id = (self.next_id + 1) & 0xFFFFFFFF
        rid = self.next_id
        fut = asyncio.get_event_loop().create_future()
        self.waiting[rid] = fut
        self.proc.stdin.write(struct.pack(">IBI", len(payload) + 5, ptype, rid) + payload)
        return fut

    async def _call(self, ptype, payload, want, path=None):
        rtype, r = await self._send(ptype, payload)
        return _check(rtype, r, want, path)

    # ------------------------------------------------------------ operations
    async def realpath(self, path):
        r = await self._call(REALPATH, _enc(path), NAME, path)
        r.u32()
        return r.str()

    async def stat(self, path, follow=True):
        r = await self._call(STAT if follow else LSTAT, _enc(path), ATTRS, path)
        return r.attrs()

    async def listdir(self, path):
        h = (await self._call(OPENDIR, _enc(path), HANDLE, path)).bytes()
        out = []
        try:
            while True:
                rtype, r = await self._send(READDIR, _s(h))
                if rtype == STATUS:
                    code = r.u32()
                    if code == EOF:
                        break
                    _check(rtype, _Reader(struct.pack(">I", code) + r.d[r.i:]), NAME, path)
                for _ in range(r.u32()):
                    name = r.str()
                    r.str()  # long name
                    a = r.attrs()
                    if name not in (".", ".."):
                        out.append((name, a))
                if len(out) > 20000:
                    raise SFTPError("Too many entries in this folder to show (over 20,000)")
        finally:
            await self._send(CLOSE, _s(h))
        return out

    async def open(self, path, flags, perm=None):
        return (await self._call(OPEN, _enc(path) + struct.pack(">I", flags) + _attrs(perm), HANDLE, path)).bytes()

    async def close_handle(self, h):
        try:
            await self._call(CLOSE, _s(h), STATUS)
        except SFTPError:
            pass

    async def read_chunks(self, path, limit=None):
        """Yield the file's bytes in order, several reads in flight at once."""
        h = await self.open(path, F_READ)
        try:
            offset, pending, done = 0, [], False
            while True:
                while not done and len(pending) < PIPELINE:
                    pending.append(self._send(READ, _s(h) + struct.pack(">QI", offset, CHUNK)))
                    offset += CHUNK
                if not pending:
                    break
                rtype, r = await pending.pop(0)
                if rtype == STATUS:
                    code = r.u32()
                    if code == EOF:
                        done = True
                        continue
                    raise SFTPError(MESSAGES.get(code, "Read failed"), code)
                data = r.bytes()
                if len(data) < CHUNK:
                    # short read: the file ends here (or the server sends less); stop asking
                    done = True
                yield data
                if limit is not None:
                    limit -= len(data)
                    if limit < 0:
                        raise SFTPError("too big")
            for fut in pending:
                try:
                    await fut
                except SFTPError:
                    pass
        finally:
            await self.close_handle(h)

    async def write_stream(self, path, chunks, perm=None):
        """Write an async iterable of bytes to path (created or truncated)."""
        h = await self.open(path, F_WRITE | F_CREAT | F_TRUNC, perm)
        total, pending = 0, []
        try:
            async for data in chunks:
                for i in range(0, len(data), CHUNK):
                    part = data[i:i + CHUNK]
                    pending.append(self._send(WRITE, _s(h) + struct.pack(">Q", total) + _s(part)))
                    total += len(part)
                    while len(pending) >= PIPELINE:
                        rtype, r = await pending.pop(0)
                        _check(rtype, r, STATUS, path)
            for fut in pending:
                rtype, r = await fut
                _check(rtype, r, STATUS, path)
        finally:
            await self.close_handle(h)
        return total

    async def remove(self, path):
        await self._call(REMOVE, _enc(path), STATUS, path)

    async def mkdir(self, path):
        await self._call(MKDIR, _enc(path) + _attrs(), STATUS, path)

    async def rmdir(self, path):
        await self._call(RMDIR, _enc(path), STATUS, path)

    async def rename(self, src, dst):
        await self._call(RENAME, _enc(src) + _enc(dst), STATUS, src)

    async def chmod(self, path, perm):
        await self._call(SETSTAT, _enc(path) + _attrs(perm), STATUS, path)

    async def remove_tree(self, path, budget=None):
        """Delete a folder and everything in it. Symlinks are removed, not followed."""
        budget = budget if budget is not None else [20000]
        for name, a in await self.listdir(path):
            budget[0] -= 1
            if budget[0] < 0:
                raise SFTPError("Too many files to delete from here (over 20,000)")
            child = posixpath.join(path, name)
            if stat.S_ISDIR(a.get("perm", 0)):
                await self.remove_tree(child, budget)
            else:
                await self.remove(child)
        await self.rmdir(path)


def _check(rtype, r, want, path=None):
    if rtype == want:
        return r
    if rtype == STATUS:
        code = r.u32()
        if code == OK and want == STATUS:
            return r
        msg = MESSAGES.get(code)
        if not msg:
            try:
                msg = r.str() or "Failed"
            except Exception:
                msg = "Failed"
        raise SFTPError(msg + (": " + path if path else ""), code)
    raise SFTPError("Unexpected reply from the server")


def _explain(err):
    e = err.strip()
    low = e.lower()
    if "control socket" in low or "no such file" in low or "connection refused" in low:
        return "The SSH session isn't logged in yet, or has ended"
    if "subsystem request failed" in low:
        return "This device doesn't offer file transfer (SFTP)"
    if "session open refused" in low or "administratively prohibited" in low:
        return "This device allows only one channel per login, so the file browser can't open alongside the terminal"
    return e.splitlines()[-1] if e else "Couldn't open file transfer (SFTP) on this connection"


def entry(name, a, target_dir=None):
    perm = a.get("perm", 0)
    if stat.S_ISDIR(perm):
        kind = "dir"
    elif stat.S_ISLNK(perm):
        kind = "link"
    elif stat.S_ISREG(perm):
        kind = "file"
    else:
        kind = "other"
    e = {"name": name, "type": kind, "size": a.get("size"), "mtime": a.get("mtime"),
         "perm": stat.filemode(perm) if perm else "", "mode": perm & 0o7777}
    if kind == "link":
        e["target_dir"] = bool(target_dir)
    return e


async def list_entries(client, path):
    async with client:
        real = await client.realpath(path or ".")
        items = await client.listdir(real)
        out = []
        for name, a in items:
            target_dir = None
            if stat.S_ISLNK(a.get("perm", 0)):
                try:
                    target_dir = stat.S_ISDIR((await client.stat(posixpath.join(real, name))).get("perm", 0))
                except SFTPError:
                    target_dir = False
            out.append(entry(name, a, target_dir))
        out.sort(key=lambda e: (not (e["type"] == "dir" or e.get("target_dir")), e["name"].lower()))
        return real, out


def looks_binary(data):
    if b"\0" in data[:8192]:
        return True
    try:
        data.decode("utf-8")
        return False
    except UnicodeDecodeError as e:
        # a multi-byte character cut off at the very end still counts as text
        return e.start < len(data) - 4


def mux_argv(t, control_path):
    """ssh arguments that open the sftp subsystem through the terminal's master."""
    # ProxyCommand=/bin/false: if the master socket is gone, ssh would fall back
    # to a fresh connection of its own; this makes that fail at once instead.
    return ["ssh", "-S", control_path, "-o", "ControlMaster=no", "-o", "BatchMode=yes",
            "-o", "ProxyCommand=/bin/false",
            "-e", "none", "-T", "-s", "-p", str(t["port"]), "-l", t["user"], "--", t["host"], "sftp"]


def clean_stale(state_dir):
    d = os.path.join(state_dir, "mux")
    try:
        for name in os.listdir(d):
            if name.endswith(".sock"):
                os.unlink(os.path.join(d, name))
    except OSError:
        pass


def control_path(state_dir, token):
    d = os.path.join(state_dir, "mux")
    os.makedirs(d, mode=0o700, exist_ok=True)
    return os.path.join(d, token + ".sock")
