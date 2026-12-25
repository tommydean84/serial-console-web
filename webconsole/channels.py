"""Byte channels a console session can sit on.

SerialChannel wraps a local serial port. PtyChannel runs a program (ipmitool
SOL, ssh, telnet) in a pseudo-terminal. Both expose the same small interface:

    open(), fd, write(data), send_break(ms), set_lines(), get_lines(),
    resize(cols, rows), close(), exit_reason()
"""

import errno
import fcntl
import os
import pty
import signal
import struct
import termios
import time

from .serialport import SerialError, SerialPort


class ChannelError(Exception):
    pass


class SerialChannel(object):
    kind = "serial"
    supports_break = True
    supports_lines = True

    def __init__(self, device, settings, use_uucp_locks=True):
        self.port = SerialPort(device, settings, use_uucp_locks=use_uucp_locks)
        self.settings = settings

    @property
    def fd(self):
        return self.port.fd

    def open(self):
        self.port.open()

    def write(self, data):
        self.port.write(data)

    def send_break(self, ms):
        self.port.send_break(ms)

    def set_lines(self, dtr=None, rts=None):
        self.port.set_lines(dtr=dtr, rts=rts)

    def get_lines(self):
        return self.port.get_lines()

    def apply(self, settings):
        self.port.apply(settings)
        self.settings = settings

    def resize(self, cols, rows):
        pass  # a serial line has no window size

    def close(self):
        self.port.close()

    def exit_reason(self):
        return "Serial port disconnected (adapter unplugged?)"


class PtyChannel(object):
    """Run argv in a new pseudo-terminal; the master side is our fd."""

    supports_lines = False

    def __init__(self, kind, argv, env, break_seq=None, quit_seq=None):
        self.kind = kind
        self.argv = argv
        self.env = env
        self.break_seq = break_seq      # callable(last_byte) -> bytes, or None
        self.quit_seq = quit_seq        # bytes written before hanging up
        self.supports_break = break_seq is not None
        self.fd = None
        self.pid = None
        self.status = None
        self._last = b"\n"

    def open(self):
        pid, fd = pty.fork()
        if pid == 0:  # child
            try:
                os.execvpe(self.argv[0], self.argv, self.env)
            except OSError as e:
                os.write(2, ("cannot run %s: %s\r\n" % (self.argv[0], e.strerror)).encode())
            os._exit(127)
        self.pid, self.fd = pid, fd
        fl = fcntl.fcntl(fd, fcntl.F_GETFL)
        fcntl.fcntl(fd, fcntl.F_SETFL, fl | os.O_NONBLOCK)
        self.resize(80, 24)

    def write(self, data):
        if not data:
            return
        view = memoryview(data)
        deadline = time.monotonic() + 5
        while view:
            try:
                n = os.write(self.fd, view)
                view = view[n:]
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise ChannelError("write timed out")
                time.sleep(0.005)
        self._last = bytes(data[-1:])

    def send_break(self, ms):
        if not self.break_seq:
            raise ChannelError("BREAK is not supported on %s sessions" % self.kind)
        for chunk in self.break_seq(self._last):
            self.write(chunk)
            time.sleep(0.15)

    def set_lines(self, dtr=None, rts=None):
        raise OSError(errno.ENOTTY, "no modem lines")

    def get_lines(self):
        raise OSError(errno.ENOTTY, "no modem lines")

    def resize(self, cols, rows):
        if self.fd is None:
            return
        cols = max(10, min(int(cols), 500))
        rows = max(2, min(int(rows), 300))
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))

    def _reap(self, wait=0.0):
        if self.pid is None or self.status is not None:
            return self.status is not None
        deadline = time.monotonic() + wait
        while True:
            try:
                pid, status = os.waitpid(self.pid, os.WNOHANG)
            except ChildProcessError:
                self.status = 0
                return True
            if pid:
                self.status = status
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def close(self):
        if self.fd is None:
            return
        if self.quit_seq and not self._reap():
            try:
                os.write(self.fd, self.quit_seq)
            except OSError:
                pass
            self._reap(0.8)
        if not self._reap():
            try:
                os.killpg(self.pid, signal.SIGHUP)
            except OSError:
                pass
            if not self._reap(1.0):
                try:
                    os.killpg(self.pid, signal.SIGKILL)
                except OSError:
                    pass
                self._reap(1.0)
        try:
            os.close(self.fd)
        except OSError:
            pass
        self.fd = None

    def exit_reason(self):
        self._reap(0.3)
        name = os.path.basename(self.argv[0])
        if self.status is None:
            return "%s ended" % name
        if os.WIFEXITED(self.status):
            code = os.WEXITSTATUS(self.status)
            return "%s exited" % name + ("" if code == 0 else " with status %d" % code)
        if os.WIFSIGNALED(self.status):
            return "%s was killed (signal %d)" % (name, os.WTERMSIG(self.status))
        return "%s ended" % name


__all__ = ["ChannelError", "SerialChannel", "PtyChannel", "SerialError"]
