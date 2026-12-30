"""A small FTP server for the file share (RFC 959, with EPSV/EPRT from RFC
2428 and SIZE/MDTM/REST from RFC 3659).

It serves the share's one flat folder while serving is on. Any user name and
password log in, like TFTP and HTTP, which need none: the share is meant for
firmware and config files on a LAN, for the time it's turned on. Devices can
upload new files only when "Let devices upload files" is on, and can't
replace, delete or rename files.

Passive mode listens on a small fixed port range (WEBCONSOLE_FTP_PASV_PORTS),
so a firewall only needs TCP 21 and that range open. Active mode (PORT) is
supported for old clients that only know it.
"""

import asyncio
import errno
import logging
import os
import socket
import time

log = logging.getLogger("webconsole.ftp")

DATA_TIMEOUT = 30      # seconds to wait for the data connection
IDLE_TIMEOUT = 600     # control connection idle limit
CHUNK = 256 * 1024


class FTPServer(object):
    def __init__(self, share, port=21, pasv_ports=(50100, 50119)):
        self.share = share
        self.port = port
        self.pasv_ports = pasv_ports
        self.server = None
        self.clients = set()
        self._next_pasv = pasv_ports[0]

    async def start(self, host=None):
        self.server = await asyncio.start_server(self._client, host=host, port=self.port,
                                                 reuse_address=True)
        log.info("ftp server on (TCP %d, passive %d-%d)", self.port, *self.pasv_ports)

    async def stop(self):
        srv, self.server = self.server, None
        if srv:
            srv.close()
        # cancel sessions first: wait_closed() waits for open connections (3.12+)
        for c in list(self.clients):
            c.cancel()
        if srv:
            try:
                await asyncio.wait_for(srv.wait_closed(), 5)
            except asyncio.TimeoutError:
                pass
        log.info("ftp server off")

    async def _client(self, reader, writer):
        task = asyncio.current_task() if hasattr(asyncio, "current_task") else asyncio.Task.current_task()
        self.clients.add(task)
        try:
            await Session(self, reader, writer).run()
        except asyncio.CancelledError:
            pass
        except Exception:
            log.exception("ftp session failed")
        finally:
            self.clients.discard(task)
            try:
                writer.close()
            except Exception:
                pass

    def pasv_port_order(self):
        lo, hi = self.pasv_ports
        n = hi - lo + 1
        start = self._next_pasv
        self._next_pasv = lo + ((start - lo + 1) % n)
        return [lo + ((start - lo + i) % n) for i in range(n)]


class Session(object):
    def __init__(self, server, reader, writer):
        self.srv = server
        self.share = server.share
        self.r, self.w = reader, writer
        peer = writer.get_extra_info("peername") or ("?", 0)
        sock = writer.get_extra_info("sockname") or ("0.0.0.0", 0)
        self.peer = peer[0]
        self.local = sock[0]
        self.family = socket.AF_INET6 if ":" in self.local else socket.AF_INET
        self.user = None
        self.logged_in = False
        self.rest = 0
        self.pasv = None          # (server, future of (reader, writer))
        self.active = None        # (host, port) for PORT/EPRT
        self.rename_from = None

    async def reply(self, code, text):
        lines = str(text).split("\n")
        out = ""
        for i, l in enumerate(lines):
            out += "%d%s%s\r\n" % (code, "-" if i < len(lines) - 1 else " ", l)
        self.w.write(out.encode("utf-8", "replace"))
        await self.w.drain()

    async def run(self):
        await self.reply(220, "webconsole file share (FTP) ready")
        while True:
            try:
                line = await asyncio.wait_for(self.r.readline(), IDLE_TIMEOUT)
            except asyncio.TimeoutError:
                await self.reply(421, "Idle too long, closing")
                return
            if not line:
                return
            line = line.decode("utf-8", "replace").rstrip("\r\n")
            cmd, _, arg = line.partition(" ")
            cmd = cmd.upper()
            if not self.share.accepting() and cmd != "QUIT":
                await self.reply(421, "File serving was turned off on the console server")
                return
            h = getattr(self, "c_" + cmd, None)
            if h is None:
                await self.reply(502, "%s not implemented" % cmd)
                continue
            if not self.logged_in and cmd not in ("USER", "PASS", "QUIT", "FEAT", "SYST", "OPTS", "NOOP", "AUTH", "HELP"):
                await self.reply(530, "Log in with USER and PASS first (any user name and password work)")
                continue
            if await h(arg.strip()) == "quit":
                return

    # ------------------------------------------------------------ login and info
    async def c_USER(self, arg):
        self.user = arg or "anonymous"
        await self.reply(331, "Any password works")

    async def c_PASS(self, arg):
        self.logged_in = True
        await self.reply(230, "Logged in to the file share" + ("" if self.share.state.get("allow_write") else " (download only)"))

    async def c_AUTH(self, arg):
        await self.reply(534, "TLS isn't offered; use plain FTP, or SFTP")

    async def c_QUIT(self, arg):
        await self.reply(221, "Bye")
        return "quit"

    async def c_NOOP(self, arg):
        await self.reply(200, "OK")

    async def c_SYST(self, arg):
        await self.reply(215, "UNIX Type: L8")

    async def c_FEAT(self, arg):
        await self.reply(211, "Features:\n EPRT\n EPSV\n PASV\n SIZE\n MDTM\n REST STREAM\n UTF8\nEnd")

    async def c_OPTS(self, arg):
        await self.reply(200, "OK")

    async def c_HELP(self, arg):
        await self.reply(214, "USER PASS TYPE PASV EPSV PORT EPRT LIST NLST RETR STOR SIZE MDTM REST QUIT")

    async def c_TYPE(self, arg):
        await self.reply(200, "Type set to " + (arg or "I"))

    async def c_MODE(self, arg):
        await self.reply(200 if arg.upper() == "S" else 504, "Mode " + arg)

    async def c_STRU(self, arg):
        await self.reply(200 if arg.upper() == "F" else 504, "Structure " + arg)

    async def c_ALLO(self, arg):
        await self.reply(202, "No storage allocation necessary")

    async def c_PWD(self, arg):
        await self.reply(257, '"/" is the file share')
    c_XPWD = c_PWD

    async def c_CWD(self, arg):
        a = arg.replace("\\", "/").strip()
        if a in ("", "/", ".", "..", "~") or set(a) <= set("/."):
            await self.reply(250, "OK")
        else:
            await self.reply(550, "The file share has no folders")
    c_XCWD = c_CWD

    async def c_CDUP(self, arg):
        await self.reply(250, "OK")

    async def c_MKD(self, arg):
        await self.reply(550, "The file share has no folders")
    c_RMD = c_MKD

    async def c_DELE(self, arg):
        await self.reply(550, "Files can only be deleted from the web page")

    async def c_RNFR(self, arg):
        await self.reply(550, "Files can only be renamed from the web page")
    c_RNTO = c_RNFR

    async def c_SITE(self, arg):
        await self.reply(200, "OK")

    def _path(self, arg):
        from .share import ShareError
        try:
            return self.share.path(arg)
        except ShareError:
            return None

    async def c_SIZE(self, arg):
        p = self._path(arg)
        if not p or not os.path.isfile(p):
            await self.reply(550, "No such file")
        else:
            await self.reply(213, str(os.path.getsize(p)))

    async def c_MDTM(self, arg):
        p = self._path(arg)
        if not p or not os.path.isfile(p):
            await self.reply(550, "No such file")
        else:
            await self.reply(213, time.strftime("%Y%m%d%H%M%S", time.gmtime(os.path.getmtime(p))))

    async def c_REST(self, arg):
        try:
            self.rest = max(0, int(arg))
        except ValueError:
            await self.reply(501, "REST needs a number")
            return
        await self.reply(350, "Restarting at %d" % self.rest)

    async def c_ABOR(self, arg):
        self._drop_pasv()
        await self.reply(226, "Nothing to abort")

    # ------------------------------------------------------------ data connections
    def _drop_pasv(self):
        if self.pasv:
            srv, fut = self.pasv
            srv.close()
            if not fut.done():
                fut.cancel()
            elif not fut.cancelled() and fut.exception() is None:
                try:
                    fut.result()[1].close()
                except Exception:
                    pass
            self.pasv = None

    async def _listen(self):
        self._drop_pasv()
        self.active = None
        loop = asyncio.get_event_loop()
        fut = loop.create_future()

        def accept(r, w):
            if fut.done():
                w.close()
            else:
                fut.set_result((r, w))
        for port in self.srv.pasv_port_order():
            try:
                srv = await asyncio.start_server(accept, host=self.local, port=port, reuse_address=True)
            except OSError as e:
                if e.errno in (errno.EADDRINUSE, errno.EACCES):
                    continue
                raise
            self.pasv = (srv, fut)
            return port
        return None

    async def c_PASV(self, arg):
        if self.family == socket.AF_INET6 and not self.local.startswith("::ffff:"):
            await self.reply(522, "Use EPSV over IPv6")
            return
        port = await self._listen()
        if port is None:
            await self.reply(425, "No free passive port")
            return
        ip = self.local.replace("::ffff:", "").split(".")
        await self.reply(227, "Entering Passive Mode (%s,%d,%d)" % (",".join(ip), port >> 8, port & 255))

    async def c_EPSV(self, arg):
        if arg.upper() == "ALL":
            await self.reply(200, "OK")
            return
        port = await self._listen()
        if port is None:
            await self.reply(425, "No free passive port")
            return
        await self.reply(229, "Entering Extended Passive Mode (|||%d|)" % port)

    async def c_PORT(self, arg):
        try:
            p = [int(x) for x in arg.split(",")]
            assert len(p) == 6 and all(0 <= x <= 255 for x in p)
        except (ValueError, AssertionError):
            await self.reply(501, "Bad PORT")
            return
        host = ".".join(str(x) for x in p[:4])
        if host != self.peer.replace("::ffff:", ""):
            await self.reply(504, "PORT must point back at the client")
            return
        self._drop_pasv()
        self.active = (host, p[4] * 256 + p[5])
        await self.reply(200, "PORT OK")

    async def c_EPRT(self, arg):
        try:
            d = arg[0]
            _, proto, host, port, _ = arg.split(d)
            port = int(port)
        except (ValueError, IndexError):
            await self.reply(501, "Bad EPRT")
            return
        if host != self.peer.replace("::ffff:", "") and host != self.peer:
            await self.reply(504, "EPRT must point back at the client")
            return
        self._drop_pasv()
        self.active = (host, port)
        await self.reply(200, "EPRT OK")

    async def _data(self):
        """Open the data connection set up by PASV/EPSV or PORT/EPRT."""
        if self.pasv:
            srv, fut = self.pasv
            try:
                r, w = await asyncio.wait_for(asyncio.shield(fut), DATA_TIMEOUT)
            except asyncio.TimeoutError:
                self._drop_pasv()
                return None
            srv.close()
            self.pasv = None
            return r, w
        if self.active:
            host, port = self.active
            self.active = None
            try:
                return await asyncio.wait_for(asyncio.open_connection(host, port), DATA_TIMEOUT)
            except (OSError, asyncio.TimeoutError):
                return None
        return None

    async def _open_data(self, what):
        if not self.pasv and not self.active:
            await self.reply(425, "Use PASV, EPSV or PORT first")
            return None
        await self.reply(150, "Opening data connection for " + what)
        c = await self._data()
        if c is None:
            await self.reply(425, "Couldn't open the data connection")
        return c

    # ------------------------------------------------------------ listings and files
    def _listing(self, names_only, arg):
        files = self.share.list()
        a = arg.strip()
        if a.startswith("-"):
            a = " ".join(x for x in a.split() if not x.startswith("-"))
        if a and a not in ("/", ".", "*"):
            try:
                from .share import clean_name
                n = clean_name(a)
                files = [f for f in files if f["name"] == n]
            except Exception:
                files = []
        if names_only:
            return "".join(f["name"] + "\r\n" for f in files)
        now = time.time()
        out = []
        for f in files:
            t = time.localtime(f["mtime"])
            stamp = time.strftime("%b %d %H:%M", t) if now - f["mtime"] < 180 * 86400 else time.strftime("%b %d  %Y", t)
            out.append("-rw-r--r--    1 share    share    %12d %s %s\r\n" % (f["size"], stamp, f["name"]))
        return "".join(out)

    async def _send_text(self, text, what):
        c = await self._open_data(what)
        if c is None:
            return
        r, w = c
        try:
            w.write(text.encode("utf-8", "replace"))
            await w.drain()
        finally:
            w.close()
        await self.reply(226, "Done")

    async def c_LIST(self, arg):
        await self._send_text(self._listing(False, arg), "file list")

    async def c_NLST(self, arg):
        await self._send_text(self._listing(True, arg), "file list")

    async def c_MLSD(self, arg):
        lines = []
        for f in self.share.list():
            lines.append("type=file;size=%d;modify=%s; %s\r\n" % (
                f["size"], time.strftime("%Y%m%d%H%M%S", time.gmtime(f["mtime"])), f["name"]))
        await self._send_text("".join(lines), "file list")

    async def c_RETR(self, arg):
        p = self._path(arg)
        if not p or not os.path.isfile(p):
            self.rest = 0
            await self.reply(550, "%s isn't in the file share" % arg)
            return
        name = os.path.basename(p)
        size = os.path.getsize(p)
        start, self.rest = self.rest, 0
        c = await self._open_data(name)
        if c is None:
            return
        r, w = c
        info = self.share.begin({"name": name, "client": self.peer, "dir": "download (FTP)", "size": size})
        err = None
        try:
            with open(p, "rb") as f:
                f.seek(start)
                while True:
                    b = f.read(CHUNK)
                    if not b:
                        break
                    w.write(b)
                    await w.drain()
                    info["bytes"] += len(b)
        except (OSError, ConnectionError) as e:
            err = str(getattr(e, "strerror", None) or e)
        except asyncio.CancelledError:
            self.share.end(info, "cut off: serving turned off")
            raise
        finally:
            try:
                w.close()
            except Exception:
                pass
        self.share.end(info, err)
        if err:
            await self.reply(426, "Transfer failed: " + err)
        else:
            log.info("ftp %s download %s", self.peer, name)
            await self.reply(226, "Sent %s" % name)

    async def c_STOR(self, arg):
        from .share import ShareError, safe_name
        self.rest = 0
        if not self.share.state.get("allow_write"):
            await self.reply(550, "Device uploads are turned off on the console server")
            return
        try:
            name = safe_name(arg)
        except ShareError as e:
            await self.reply(553, str(e))
            return
        p = os.path.join(self.share.dir, name)
        if os.path.exists(p) or os.path.exists(p + ".part"):
            await self.reply(553, "%s already exists in the file share" % name)
            return
        try:
            f = open(p + ".part", "xb")
        except OSError as e:
            await self.reply(553, "Can't save %s: %s" % (name, e.strerror or e))
            return
        c = await self._open_data(name)
        if c is None:
            f.close()
            os.unlink(p + ".part")
            return
        r, w = c
        info = self.share.begin({"name": name, "client": self.peer, "dir": "upload (FTP)", "size": None})
        err = None
        try:
            while True:
                b = await asyncio.wait_for(r.read(CHUNK), IDLE_TIMEOUT)
                if not b:
                    break
                f.write(b)
                info["bytes"] += len(b)
        except (OSError, ConnectionError, asyncio.TimeoutError) as e:
            err = str(getattr(e, "strerror", None) or e or "timed out")
        except asyncio.CancelledError:
            f.close()
            try:
                os.unlink(p + ".part")
            except OSError:
                pass
            self.share.end(info, "cut off: serving turned off (partial file deleted)")
            raise
        finally:
            f.close()
            try:
                w.close()
            except Exception:
                pass
        if err:
            try:
                os.unlink(p + ".part")
            except OSError:
                pass
            self.share.end(info, err)
            await self.reply(426, "Transfer failed: " + err)
            return
        os.replace(p + ".part", p)
        self.share.end(info, None)
        log.info("ftp %s upload %s (%d bytes)", self.peer, name, info["bytes"])
        await self.reply(226, "Saved %s" % name)

    async def c_STOU(self, arg):
        await self.c_STOR(arg or "upload-%s.bin" % time.strftime("%Y%m%d-%H%M%S"))

    async def c_APPE(self, arg):
        await self.reply(550, "Appending isn't allowed; upload a new file")
