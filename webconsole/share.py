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
import struct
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


class Share(object):
    def __init__(self, folder, state_file):
        self.dir = folder
        self.state_file = state_file
        os.makedirs(folder, mode=0o750, exist_ok=True)
        self.state = {"serving": False, "until": 0, "allow_write": False}
        try:
            with open(state_file) as f:
                self.state.update(json.load(f))
        except (OSError, ValueError):
            pass
        self.tftp = None
        self.tftp_error = None
        self.transfers = []   # newest first, at most 30
        for n in os.listdir(folder):
            if n.endswith(".part"):
                try:
                    os.unlink(os.path.join(folder, n))
                except OSError:
                    pass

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
            json.dump(self.state, f)
        os.replace(tmp, self.state_file)

    def serving(self):
        s = self.state
        if s.get("serving") and s.get("until") and time.time() > s["until"]:
            return False
        return bool(s.get("serving"))

    def note(self, t):
        self.transfers.insert(0, t)
        del self.transfers[30:]

    # ---------------------------------------------------------------- serving on/off
    async def apply(self, host="0.0.0.0", port=69):
        """Start or stop the TFTP server to match the saved state."""
        want = self.serving()
        if want and self.tftp is None:
            loop = asyncio.get_event_loop()
            try:
                _, proto = await loop.create_datagram_endpoint(
                    lambda: TFTPServer(self), local_addr=(host, port))
            except OSError as e:
                self.tftp_error = "Can't listen on UDP port %d: %s" % (port, e.strerror or e)
                log.warning("tftp: %s", self.tftp_error)
                return
            self.tftp = proto
            self.tftp_error = None
            log.info("tftp server on (UDP %d)", port)
        elif not want and self.tftp is not None:
            self.tftp.close()
            self.tftp = None
            log.info("tftp server off")

    async def watch(self):
        """Turn serving off when its time is up."""
        while True:
            await asyncio.sleep(15)
            if self.tftp is not None and not self.serving():
                self.state["serving"] = False
                self.save_state()
                await self.apply()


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
