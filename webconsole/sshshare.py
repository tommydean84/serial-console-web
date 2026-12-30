"""SFTP and SCP for the file share, built on asyncssh (optional: without it
the page says SFTP isn't available).

It is its own small SSH server on WEBCONSOLE_SFTP_PORT (2222 by default,
because the box's own sshd has port 22), so it never touches the box's real
accounts: any user name and password log in, the client only sees the
share's one flat folder, and it can upload new files only when "Let devices
upload files" is on. Nothing can be deleted, renamed or replaced.

Old network gear is supported: every key exchange, cipher and MAC asyncssh
knows is offered (newest first), and there are ed25519 and RSA host keys.
"""

import asyncio
import logging
import os

log = logging.getLogger("webconsole.sftp-share")
logging.getLogger("asyncssh").setLevel(logging.WARNING)

try:
    import asyncssh
    from asyncssh import kex as _kex, encryption as _enc, mac as _mac, public_key as _pk
    AVAILABLE = True
except Exception:  # pragma: no cover - depends on the install
    asyncssh = None
    AVAILABLE = False


def _algs(mod_list):
    return [a.decode() for a in mod_list if not a.startswith(b"gss-")]


class _Handle(object):
    def __init__(self, f, info, part=None, final=None):
        self.f, self.info, self.part, self.final = f, info, part, final
        self.failed = None


def _server_classes(share):
    from .share import ShareError, clean_name, safe_name

    class ShareSFTP(asyncssh.SFTPServer):
        def __init__(self, chan):
            super().__init__(chan, chroot=share.dir.encode())
            peer = chan.get_extra_info("peername") or ("?", 0)
            self.peer = peer[0]
            self.handles = set()

        def _name(self, path):
            real = self.map_path(path)
            if os.path.dirname(real.rstrip(b"/")) != share.dir.encode().rstrip(b"/"):
                raise asyncssh.SFTPPermissionDenied("The file share has no folders")
            return os.path.basename(real).decode("utf-8", "replace")

        def open(self, path, pflags, attrs):
            if not share.accepting():
                raise asyncssh.SFTPPermissionDenied("File serving is turned off")
            name = self._name(path)
            writing = pflags & (asyncssh.FXF_WRITE | asyncssh.FXF_APPEND | asyncssh.FXF_CREAT | asyncssh.FXF_TRUNC)
            if not writing:
                try:
                    p = share.path(name)
                except ShareError:
                    raise asyncssh.SFTPNoSuchFile("No such file")
                if not os.path.isfile(p):
                    raise asyncssh.SFTPNoSuchFile("No such file")
                info = share.begin({"name": name, "client": self.peer, "dir": "download (SFTP/SCP)",
                                    "size": os.path.getsize(p)})
                h = _Handle(open(p, "rb"), info)
                self.handles.add(h)
                return h
            if not share.state.get("allow_write"):
                raise asyncssh.SFTPPermissionDenied("Device uploads are turned off on the console server")
            try:
                name = safe_name(name)
            except ShareError as e:
                raise asyncssh.SFTPPermissionDenied(str(e))
            p = os.path.join(share.dir, name)
            if os.path.exists(p) or os.path.exists(p + ".part"):
                raise asyncssh.SFTPFileAlreadyExists("%s already exists in the file share" % name)
            f = open(p + ".part", "xb")
            info = share.begin({"name": name, "client": self.peer, "dir": "upload (SFTP/SCP)", "size": None})
            h = _Handle(f, info, p + ".part", p)
            self.handles.add(h)
            return h

        def read(self, h, offset, size):
            h.f.seek(offset)
            b = h.f.read(size)
            h.info["bytes"] = max(h.info["bytes"], offset + len(b))
            return b

        def write(self, h, offset, data):
            if h.part is None:
                raise asyncssh.SFTPPermissionDenied("Opened for reading")
            h.f.seek(offset)
            h.f.write(data)
            h.info["bytes"] = max(h.info["bytes"], offset + len(data))
            return len(data)

        def close(self, h):
            if not isinstance(h, _Handle):
                return super().close(h)
            self.handles.discard(h)
            h.f.close()
            if h.part and not share.serving():
                # closed because serving was turned off mid-upload
                try:
                    os.unlink(h.part)
                except OSError:
                    pass
                share.end(h.info, "cut off: serving turned off (partial file deleted)")
            elif h.part:
                os.replace(h.part, h.final)
                log.info("sftp %s upload %s (%d bytes)", self.peer, h.info["name"], h.info["bytes"])
                share.end(h.info, None)
            else:
                done = h.info.get("size") is None or h.info["bytes"] >= h.info["size"]
                share.end(h.info, None if done else "stopped early")
                log.info("sftp %s download %s", self.peer, h.info["name"])

        def exit(self):
            # The connection ended with files still open (client gone, or
            # serving turned off): drop partial uploads.
            for h in list(self.handles):
                self.handles.discard(h)
                try:
                    h.f.close()
                except OSError:
                    pass
                if h.part:
                    try:
                        os.unlink(h.part)
                    except OSError:
                        pass
                    share.end(h.info, "cut off (partial file deleted)")
                else:
                    share.end(h.info, "cut off")
            return super().exit()

        def fstat(self, h):
            return asyncssh.SFTPAttrs.from_local(os.fstat(h.f.fileno()))

        def fsetstat(self, h, attrs):
            pass

        def setstat(self, path, attrs):
            pass

        async def scandir(self, path):
            async for e in super().scandir(path):
                n = e.filename if isinstance(e.filename, str) else e.filename.decode("utf-8", "replace")
                if n in (".", "..") or not (n.startswith(".") or n.endswith(".part")):
                    yield e

        def _deny(self, *a, **k):
            raise asyncssh.SFTPPermissionDenied("Files can only be deleted or renamed from the web page")
        remove = rename = posix_rename = mkdir = rmdir = symlink = link = _deny

    class ShareSSHServer(asyncssh.SSHServer):
        def __init__(self, owner):
            self.owner = owner
            self.conn = None

        def connection_made(self, conn):
            self.conn = conn
            self.owner.conns.add(conn)

        def connection_lost(self, exc):
            self.owner.conns.discard(self.conn)

        def begin_auth(self, username):
            return True

        def password_auth_supported(self):
            return True

        def validate_password(self, username, password):
            return share.accepting()

        def kbdint_auth_supported(self):
            return True

        def get_kbdint_challenge(self, username, lang, submethods):
            return "", "", "", [("Password: ", False)]

        def validate_kbdint_response(self, username, responses):
            return share.accepting()

    return ShareSFTP, ShareSSHServer


class SFTPShareServer(object):
    def __init__(self, share, port, key_dir):
        self.share = share
        self.port = port
        self.key_dir = key_dir
        self.acceptor = None
        self.conns = set()

    def _host_keys(self):
        os.makedirs(self.key_dir, mode=0o700, exist_ok=True)
        keys = []
        for name, alg, kw in (("ssh_host_ed25519_key", "ssh-ed25519", {}),
                              ("ssh_host_rsa_key", "ssh-rsa", {"key_size": 3072})):
            p = os.path.join(self.key_dir, name)
            if not os.path.exists(p):
                k = asyncssh.generate_private_key(alg, **kw)
                k.write_private_key(p)
                os.chmod(p, 0o600)
            keys.append(p)
        return keys

    def fingerprints(self):
        out = []
        for name in ("ssh_host_ed25519_key", "ssh_host_rsa_key"):
            try:
                k = asyncssh.read_private_key(os.path.join(self.key_dir, name))
                out.append(k.get_fingerprint())
            except Exception:
                pass
        return out

    async def start(self):
        sftp_cls, server_cls = _server_classes(self.share)
        self.acceptor = await asyncssh.listen(
            "", self.port, server_host_keys=self._host_keys(),
            server_factory=lambda: server_cls(self),
            sftp_factory=sftp_cls, allow_scp=True,
            kex_algs=_algs(_kex.get_kex_algs()),
            encryption_algs=_algs(_enc.get_encryption_algs()),
            mac_algs=_algs(_mac.get_mac_algs()),
            server_host_key_algs=[a for a in _algs(_pk.get_public_key_algs())
                                  if a in ("ssh-ed25519", "rsa-sha2-512", "rsa-sha2-256", "ssh-rsa")],
            login_timeout=60, keepalive_interval=30,
            server_version="webconsole_share")
        log.info("sftp/scp server on (TCP %d)", self.port)

    async def stop(self):
        acc, self.acceptor = self.acceptor, None
        if acc:
            acc.close()
        for c in list(self.conns):   # before wait_closed, which waits for them
            c.close()
        self.conns.clear()
        if acc:
            try:
                await asyncio.wait_for(acc.wait_closed(), 5)
            except Exception:
                pass
        log.info("sftp/scp server off")
