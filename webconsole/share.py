"""File share on the box, for firmware and config files.

Files live in one flat folder (WEBCONSOLE_SHARE_DIR, /var/lib/webconsole/share).
People put files there from the web page; devices get them with TFTP or plain
HTTP (http://<box>/dl/<name>) while serving is turned on, and serial
terminals can send them with XMODEM/YMODEM/ZMODEM.

The TFTP server is built in (RFC 1350, with the blksize / tsize / timeout
options of RFCs 2347-2349) so it can be turned on and off from the page and
show transfers as they happen. It answers from port 69 itself rather than a
random port, so a stateful firewall only needs UDP 69 open, without the
conntrack TFTP helper.
"""

import asyncio
import json
import logging
import os
import re
import shutil
import struct
import tempfile
import time

log = logging.getLogger("webconsole.share")

RRQ, WRQ, DATA, ACK, ERROR, OACK = 1, 2, 3, 4, 5, 6
E_UNDEF, E_NOTFOUND, E_ACCESS, E_DISKFULL, E_ILLEGAL, E_TID, E_EXISTS, E_USER, E_OPTION = range(9)

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+@-]{0,199}$")


class ShareError(Exception):
    pass


def clean_name(name):
    """A plain file name in the share folder, or ShareError. Leading slashes
    and folders some devices put in front ("/c2960.bin", "tftpboot/x") are
    dropped; anything else odd is refused."""
    name = str(name or "").replace("\\", "/").strip().rsplit("/", 1)[-1]
    if not NAME_RE.match(name) or name.endswith(".part"):
        raise ShareError("File names may use letters, digits and . _ - + @ (no spaces), and can't start with a dot")
    return name


def safe_name(name):
    """An uploaded file's name made acceptable: odd characters become _."""
    name = str(name or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = re.sub(r"[^A-Za-z0-9._+@-]", "_", name).lstrip("._-+@")[:200]
    if name.endswith(".part"):
        name += "_"
    return clean_name(name or "file")


PROTOCOLS = ("tftp", "http", "ftp", "sftp", "nfs")
DEFAULT_PROTOCOLS = {"tftp": True, "http": True, "ftp": True, "sftp": True, "nfs": False}


class Share(object):
    """The share folder and its servers. Serving is always off when the
    service starts (so after a reboot), and turns itself off when the person
    who turned it on logs out or their login times out."""

    def __init__(self, folder, state_file, cfg=None):
        self.dir = folder
        self.state_file = state_file
        self.cfg = cfg
        os.makedirs(folder, mode=0o750, exist_ok=True)
        self.state = {"serving": False, "allow_write": False, "protocols": dict(DEFAULT_PROTOCOLS)}
        try:
            with open(state_file) as f:
                saved = json.load(f)
            self.state["allow_write"] = bool(saved.get("allow_write"))
            for k, v in (saved.get("protocols") or {}).items():
                if k in PROTOCOLS:
                    self.state["protocols"][k] = bool(v)
        except (OSError, ValueError, AttributeError):
            pass
        self.state["serving"] = False      # off by default after every start
        self.owner = None                  # {"user", "ip", "token", "since"} of whoever turned it on
        self.draining = None               # why serving is winding down, while transfers finish
        self.sessions = None               # auth.Sessions, to notice logouts
        self.tftp = None
        self.ftp = None
        self.sftp = None
        self.nfs = None                    # "ro" / "rw" while exported
        self.errors = {}
        self.transfers = []   # newest first, at most 30
        self.clean_partial()
        try:
            self.save_state()
        except OSError:
            pass

    def clean_partial(self):
        """Delete what unfinished uploads left behind, e.g. after the power
        button or a power cut: *.part files and serial receive folders."""
        for n in os.listdir(self.dir):
            p = os.path.join(self.dir, n)
            try:
                if n.endswith(".part") and os.path.isfile(p):
                    os.unlink(p)
                    log.info("deleted unfinished upload %s", n)
                elif n.startswith(".incoming-") and os.path.isdir(p):
                    shutil.rmtree(p, ignore_errors=True)
                    log.info("deleted unfinished serial transfer folder %s", n)
            except OSError:
                pass

    def incoming_dir(self):
        """A private folder for one serial (XMODEM/YMODEM/ZMODEM) receive."""
        return tempfile.mkdtemp(prefix=".incoming-", dir=self.dir)

    def path(self, name):
        return os.path.join(self.dir, clean_name(name))

    def list(self):
        out = []
        for n in sorted(os.listdir(self.dir), key=str.lower):
            if n.startswith(".") or n.endswith(".part"):
                continue
            p = os.path.join(self.dir, n)
            try:
                st = os.stat(p)
            except OSError:
                continue
            if os.path.isfile(p):
                out.append({"name": n, "size": st.st_size, "mtime": int(st.st_mtime)})
        return out

    def free(self):
        try:
            st = os.statvfs(self.dir)
            return st.f_bavail * st.f_frsize
        except OSError:
            return None

    def save_state(self):
        tmp = self.state_file + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"allow_write": self.state["allow_write"], "protocols": self.state["protocols"]}, f)
        os.replace(tmp, self.state_file)

    def serving(self, proto=None):
        if not self.state.get("serving"):
            return False
        return True if proto is None else bool(self.state["protocols"].get(proto))

    def accepting(self, proto=None):
        """Serving and taking new logins and transfers (not winding down)."""
        return self.serving(proto) and not self.draining

    def running(self):
        return [t for t in self.transfers if t.get("state") == "running"]

    def note(self, t):
        self.transfers.insert(0, t)
        del self.transfers[30:]

    def begin(self, info):
        info.setdefault("bytes", 0)
        info.update(started=time.time(), state="running")
        self.note(info)
        return info

    def end(self, info, error=None):
        info.update(state=("failed: " + error) if error else "done", ended=time.time())

    def _cfg(self, name, default):
        return getattr(self.cfg, name, default) if self.cfg is not None else default

    # ---------------------------------------------------------------- serving on/off
    def turn_on(self, user=None, ip=None, token=None):
        self.state["serving"] = True
        self.owner = {"user": user, "ip": ip, "token": token, "since": time.time()}
        self.draining = None

    def turn_off(self):
        """Off at once: transfers still running are cut off, and partly
        uploaded files are deleted."""
        self.state["serving"] = False
        self.owner = None
        self.draining = None

    async def apply(self):
        """Start or stop each server to match the state."""
        await self._apply_tftp()
        await self._apply_ftp()
        await self._apply_sftp()
        await self._apply_nfs()

    async def _apply_tftp(self, host="0.0.0.0"):
        port = self._cfg("tftp_port", 69)
        want = self.serving("tftp")
        if want and self.tftp is None:
            loop = asyncio.get_event_loop()
            try:
                _, proto = await loop.create_datagram_endpoint(
                    lambda: TFTPServer(self), local_addr=(host, port))
            except OSError as e:
                self.errors["tftp"] = "Can't listen on UDP port %d: %s" % (port, e.strerror or e)
                log.warning("tftp: %s", self.errors["tftp"])
                return
            self.tftp = proto
            self.errors.pop("tftp", None)
            log.info("tftp server on (UDP %d)", port)
        elif not want and self.tftp is not None:
            self.tftp.close()
            self.tftp = None
            log.info("tftp server off")

    async def _apply_ftp(self):
        from . import ftpserver
        want = self.serving("ftp")
        if want and self.ftp is None:
            port = self._cfg("ftp_port", 21)
            srv = ftpserver.FTPServer(self, port, self._cfg("ftp_pasv_ports", (50100, 50119)))
            try:
                await srv.start()
            except OSError as e:
                self.errors["ftp"] = "Can't listen on TCP port %d: %s" % (port, e.strerror or e)
                log.warning("ftp: %s", self.errors["ftp"])
                return
            self.ftp = srv
            self.errors.pop("ftp", None)
        elif not want and self.ftp is not None:
            srv, self.ftp = self.ftp, None
            await srv.stop()

    async def _apply_sftp(self):
        from . import sshshare
        want = self.serving("sftp")
        if want and self.sftp is None:
            if not sshshare.AVAILABLE:
                self.errors["sftp"] = "SFTP needs the asyncssh Python package; rerun install.sh to add it"
                return
            port = self._cfg("sftp_port", 2222)
            srv = sshshare.SFTPShareServer(self, port, os.path.join(os.path.dirname(self.state_file), "share-ssh"))
            try:
                await srv.start()
            except (OSError, Exception) as e:
                self.errors["sftp"] = "Can't start SFTP on TCP port %d: %s" % (port, getattr(e, "strerror", None) or e)
                log.warning("sftp: %s", self.errors["sftp"])
                return
            self.sftp = srv
            self.errors.pop("sftp", None)
        elif not want and self.sftp is not None:
            srv, self.sftp = self.sftp, None
            await srv.stop()

    async def _apply_nfs(self):
        want = ("rw" if self.state.get("allow_write") else "ro") if self.serving("nfs") else None
        current = nfs_exported(self.dir)
        if want == current:
            self.nfs = current
            if want:
                self.errors.pop("nfs", None)
            return
        if want is None and current is None:
            return
        ok, msg = await nfs_set(want or "off")
        self.nfs = nfs_exported(self.dir)
        if want and self.nfs != want:
            self.errors["nfs"] = msg or "NFS didn't start"
        elif ok:
            self.errors.pop("nfs", None)
        log.info("nfs export %s: %s", want or "off", msg if not ok else "ok")

    async def stop_now(self, limit=3):
        """Service stopping (shutdown, reboot, power button): servers off at
        once, transfers cut off, partial files deleted."""
        self.turn_off()
        if self.tftp is not None:
            self.tftp.close()
            self.tftp = None
        for attr in ("ftp", "sftp"):
            srv = getattr(self, attr)
            setattr(self, attr, None)
            if srv is not None:
                try:
                    await asyncio.wait_for(srv.stop(), limit)
                except Exception:
                    pass
        self.clean_partial()

    def status(self):
        s = {"tftp": self.tftp is not None, "http": self.serving("http"), "ftp": self.ftp is not None,
             "sftp": self.sftp is not None, "nfs": self.nfs}
        return s

    async def watch(self):
        """Turn serving off when whoever turned it on is no longer logged in."""
        while True:
            await asyncio.sleep(5)
            await self.check_owner()

    async def check_owner(self):
        o = self.owner
        if not self.serving() or not o or not o.get("token") or self.sessions is None:
            return
        if self.draining or self.sessions.get(o["token"], touch=False) is not None:
            return
        self.draining = "%s logged out or their login timed out" % (o.get("user") or "Whoever turned it on")
        asyncio.ensure_future(self._wind_down(o))

    async def _wind_down(self, owner, limit=1800):
        """Refuse new logins and transfers, let the ones running finish (for at
        most half an hour), then turn serving off."""
        n = len(self.running())
        log.warning("file serving turning off: %s%s", self.draining,
                    "; waiting for %d transfer(s) to finish" % n if n else "")
        until = time.time() + limit
        while self.running() and time.time() < until:
            await asyncio.sleep(2)
            if not self.draining or self.owner is not owner:
                return   # turned off by hand, or turned on again meanwhile
        if not self.draining or self.owner is not owner:
            return
        if self.running():
            log.warning("file serving: transfers still running after %d min are cut off", limit // 60)
        self.turn_off()
        await self.apply()
        log.warning("file serving turned off")


# ---------------------------------------------------------------- NFS (kernel server, via the root helper)
ETAB = "/var/lib/nfs/etab"


def nfs_installed():
    return any(os.path.exists(p) for p in ("/usr/sbin/exportfs", "/sbin/exportfs"))


def nfs_exported(folder):
    """"ro" / "rw" if folder is exported to everyone right now, else None."""
    try:
        with open(ETAB) as f:
            for line in f:
                path, _, rest = line.strip().partition("\t")
                if path == folder and rest.startswith("*("):
                    return "rw" if "(rw," in rest or rest.startswith("*(rw") else "ro"
    except OSError:
        pass
    return None


async def nfs_set(mode):
    """Export the share read-only / read-write, or stop exporting it. Runs
    webconsole-system@nfs-<mode>.service (root), allowed by the polkit rule."""
    if mode != "off" and not nfs_installed():
        return False, "The NFS server isn't installed (nfs-utils or nfs-kernel-server); rerun install.sh"
    from . import system
    rc, out = await system._run("systemctl", "start", "--no-ask-password",
                                system.unit("nfs-" + mode), timeout=90)
    if rc != 0:
        if "authentication" in out.lower() or "access denied" in out.lower() or "interactive" in out.lower():
            out = "the polkit rule for the NFS actions is missing; rerun install.sh"
        else:
            out = (out or "failed") + " (details in /var/log/webconsole/system.log)"
        return False, out
    return True, ""


class Transfer(object):
    def __init__(self, server, addr, name, write, path, blksize, timeout, size=None):
        self.server, self.addr, self.name, self.write = server, addr, name, write
        self.path, self.blksize, self.timeout = path, blksize, timeout
        self.size = size
        self.block = 0          # last block sent (read) / acknowledged (write)
        self.done_bytes = 0
        self.f = None
        self.last = None        # last packet sent, for retransmit
        self.tries = 0
        self.timer = None
        self.finished = False
        self.info = {"name": name, "client": addr[0], "dir": "upload" if write else "download",
                     "bytes": 0, "size": size, "started": time.time(), "state": "running"}

    def send(self, pkt):
        self.last = pkt
        self.tries = 0
        self.server.transport.sendto(pkt, self.addr)
        self.arm()

    def arm(self):
        if self.timer:
            self.timer.cancel()
        self.timer = asyncio.get_event_loop().call_later(self.timeout, self.on_timeout)

    def on_timeout(self):
        if self.finished:
            return
        self.tries += 1
        if self.tries > 5:
            self.finish("timed out")
            return
        self.server.transport.sendto(self.last, self.addr)
        self.arm()

    def finish(self, error=None):
        if self.finished:
            return
        self.finished = True
        if self.timer:
            self.timer.cancel()
        if self.f:
            self.f.close()
        if self.write:
            part = self.path + ".part"
            if error:
                try:
                    os.unlink(part)
                except OSError:
                    pass
            else:
                os.replace(part, self.path)
        self.info.update(bytes=self.done_bytes, state=("failed: " + error) if error else "done",
                         ended=time.time())
        self.server.transfers.pop(self.addr, None)
        log.info("tftp %s %s %s: %s (%d bytes)", self.addr[0], self.info["dir"], self.name,
                 error or "done", self.done_bytes)

    # read: send DATA blocks, advance on ACK
    def next_block(self):
        data = self.f.read(self.blksize)
        self.block = (self.block + 1) & 0xFFFF
        self.chunk_len = len(data)
        self.send(struct.pack(">HH", DATA, self.block) + data)

    def on_ack(self, block):
        if self.write or block != self.block:
            return  # duplicate ACK: ignore (no "sorcerer's apprentice" resend)
        if getattr(self, "chunk_len", None) is not None:
            self.done_bytes += self.chunk_len
            self.info["bytes"] = self.done_bytes
            if self.chunk_len < self.blksize:
                self.finish()
                return
        self.next_block()

    # write: receive DATA, ACK each
    def on_data(self, block, data):
        if not self.write:
            return
        expect = (self.block + 1) & 0xFFFF
        if block == self.block:
            self.server.transport.sendto(struct.pack(">HH", ACK, block), self.addr)  # our ACK was lost
            return
        if block != expect:
            return
        free = self.server.share.free()
        if free is not None and free < len(data) + (1 << 20):
            self.server.error(self.addr, E_DISKFULL, "Disk full on the console server")
            self.finish("disk full")
            return
        self.f.write(data)
        self.done_bytes += len(data)
        self.info["bytes"] = self.done_bytes
        self.block = block
        ack = struct.pack(">HH", ACK, block)
        if len(data) < self.blksize:
            self.server.transport.sendto(ack, self.addr)
            self.finish()
        else:
            self.send(ack)


class TFTPServer(asyncio.DatagramProtocol):
    def __init__(self, share):
        self.share = share
        self.transfers = {}
        self.transport = None

    def connection_made(self, transport):
        self.transport = transport

    def close(self):
        for t in list(self.transfers.values()):
            t.finish("server turned off")
        if self.transport:
            self.transport.close()

    def error(self, addr, code, msg):
        self.transport.sendto(struct.pack(">HH", ERROR, code) + msg.encode()[:200] + b"\0", addr)

    def datagram_received(self, pkt, addr):
        if len(pkt) < 4:
            return
        op = struct.unpack(">H", pkt[:2])[0]
        t = self.transfers.get(addr)
        try:
            if op in (RRQ, WRQ):
                if t:
                    t.finish("restarted by the client")
                self.request(op, pkt[2:], addr)
            elif t is None:
                if op not in (ERROR, ACK):
                    self.error(addr, E_TID, "Unknown transfer")
            elif op == ACK:
                t.on_ack(struct.unpack(">H", pkt[2:4])[0])
            elif op == DATA:
                t.on_data(struct.unpack(">H", pkt[2:4])[0], pkt[4:])
            elif op == ERROR:
                t.finish("client sent an error: %s" % pkt[4:].split(b"\0")[0].decode("ascii", "replace"))
        except Exception as e:  # never let one bad packet stop the server
            log.warning("tftp %s: %s", addr[0], e)
            if t:
                t.finish(str(e))

    def request(self, op, body, addr):
        parts = body.split(b"\0")
        if len(parts) < 2:
            return self.error(addr, E_ILLEGAL, "Bad request")
        raw = parts[0].decode("latin-1")
        opts = {}
        for i in range(2, len(parts) - 1, 2):
            opts[parts[i].decode("latin-1").lower()] = parts[i + 1].decode("latin-1")
        write = op == WRQ
        if self.share.draining:
            return self.error(addr, E_ACCESS, "File serving is turning off")
        try:
            name = clean_name(raw)
        except ShareError:
            return self.error(addr, E_ACCESS, "Bad file name")
        path = os.path.join(self.share.dir, name)
        if write:
            if not self.share.state.get("allow_write"):
                return self.error(addr, E_ACCESS, "Uploads to this server are turned off")
            if os.path.exists(path) or os.path.exists(path + ".part"):
                return self.error(addr, E_EXISTS, "File already exists")
        elif not os.path.isfile(path):
            return self.error(addr, E_NOTFOUND, "File not found")
        blksize, timeout = 512, 2.0
        reply = {}
        if "blksize" in opts:
            try:
                blksize = max(8, min(int(opts["blksize"]), 1428))  # stay under a 1500-byte MTU
                reply["blksize"] = str(blksize)
            except ValueError:
                pass
        if "timeout" in opts:
            try:
                timeout = float(max(1, min(int(opts["timeout"]), 255)))
                reply["timeout"] = str(int(timeout))
            except ValueError:
                pass
        size = None if write else os.path.getsize(path)
        if "tsize" in opts:
            if write:
                try:
                    want = int(opts["tsize"])
                    free = self.share.free()
                    if free is not None and want > free - (16 << 20):
                        return self.error(addr, E_DISKFULL, "Not enough disk space")
                    size = want
                except ValueError:
                    pass
                reply["tsize"] = opts["tsize"]
            else:
                reply["tsize"] = str(size)
        t = Transfer(self, addr, name, write, path, blksize, timeout, size)
        try:
            t.f = open(path + ".part", "xb") if write else open(path, "rb")
        except OSError as e:
            return self.error(addr, E_ACCESS, e.strerror or "Can't open the file")
        self.transfers[addr] = t
        self.share.note(t.info)
        log.info("tftp %s %s %s", addr[0], "upload" if write else "download", name)
        if reply:
            # option acknowledgement; the client answers with ACK 0 (read) or DATA 1 (write)
            t.chunk_len = None
            t.send(struct.pack(">H", OACK) + b"".join(k.encode() + b"\0" + v.encode() + b"\0"
                                                      for k, v in reply.items()))
        elif write:
            t.send(struct.pack(">HH", ACK, 0))
        else:
            t.next_block()
