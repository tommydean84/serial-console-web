"""Small network tools run from the box: ping, traceroute and a TCP port check.

Each run is one short command against one host, started by a person on the
Tools page; output is streamed back line by line. Nothing runs on its own.
"""

import asyncio
import ipaddress
import shutil
import socket
import time

from .targets import TargetError, _clean_host

MAX_RUNTIME = 90           # seconds; the command is killed after this
MAX_RUNNING = 4            # tool runs at once, for the whole box


class ToolError(ValueError):
    pass


def clean_host(value):
    try:
        host = _clean_host(value)
    except TargetError as e:
        raise ToolError(str(e))
    return host.strip("[]")


def _int(value, default, lo, hi, what):
    if value in (None, ""):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ToolError("%s must be a number" % what)
    if not lo <= n <= hi:
        raise ToolError("%s must be %d to %d" % (what, lo, hi))
    return n


def available():
    return {"ping": bool(shutil.which("ping")),
            "traceroute": bool(shutil.which("traceroute") or shutil.which("tracepath"))}


def command(tool, data):
    """argv for ping or traceroute, from the browser's form."""
    host = clean_host(data.get("host"))
    if tool == "ping":
        count = _int(data.get("count"), 4, 1, 20, "Count")
        if not shutil.which("ping"):
            raise ToolError("ping is not installed on this box")
        # -n: numbers only (no reverse lookups slowing it down); -w: overall deadline
        return ["ping", "-n", "-c", str(count), "-w", str(count + 5), "--", host]
    if tool == "traceroute":
        hops = _int(data.get("hops"), 20, 1, 30, "Max hops")
        names = bool(data.get("names"))
        if shutil.which("traceroute"):
            argv = ["traceroute", "-q", "1", "-w", "2", "-m", str(hops)]
            if not names:
                argv.append("-n")
            return argv + ["--", host]
        if shutil.which("tracepath"):
            argv = ["tracepath", "-m", str(hops)]
            if not names:
                argv.append("-n")
            return argv + [host]
        raise ToolError("Neither traceroute nor tracepath is installed on this box")
    raise ToolError("unknown tool")


async def run_command(argv, write):
    """Run argv, passing each chunk of output to write(bytes)."""
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT, env={"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C"})
    deadline = time.monotonic() + MAX_RUNTIME
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                await write(b"\n(stopped after %d seconds)\n" % MAX_RUNTIME)
                break
            try:
                chunk = await asyncio.wait_for(proc.stdout.read(4096), left)
            except asyncio.TimeoutError:
                continue
            if not chunk:
                break
            await write(chunk)
    finally:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        rc = await proc.wait()
    return rc


async def tcp_check(data):
    """Is TCP port X open? Returns a dict for the page."""
    host = clean_host(data.get("host"))
    port = _int(data.get("port"), None, 1, 65535, "Port")
    if port is None:
        raise ToolError("Port is required")
    timeout = _int(data.get("timeout"), 3, 1, 15, "Timeout")
    loop = asyncio.get_event_loop()
    try:
        infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return {"state": "unknown", "message": "%s doesn't resolve to an address" % host}
    addr = infos[0][4][0]
    t0 = time.monotonic()
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(addr, port), timeout)
    except asyncio.TimeoutError:
        return {"state": "filtered", "address": addr,
                "message": "No answer within %d s: a firewall drops it, or nothing is at %s" % (timeout, addr)}
    except ConnectionRefusedError:
        ms = (time.monotonic() - t0) * 1000
        return {"state": "closed", "address": addr, "ms": round(ms, 1),
                "message": "Closed: %s answered but nothing listens on port %d" % (addr, port)}
    except OSError as e:
        return {"state": "error", "address": addr, "message": e.strerror or str(e)}
    ms = (time.monotonic() - t0) * 1000
    banner = b""
    try:
        # Services like SSH, telnet and FTP say something first; others wait.
        banner = await asyncio.wait_for(reader.read(256), 1.5)
    except (asyncio.TimeoutError, OSError):
        pass
    finally:
        writer.close()
    text = banner.decode("utf-8", "replace")
    text = "".join(c if c.isprintable() or c in "\n\t" else "." for c in text.replace("\r", "")).strip()
    return {"state": "open", "address": addr, "ms": round(ms, 1), "banner": text,
            "message": "Open: port %d on %s accepted the connection in %.0f ms" % (port, addr, ms)}


def is_loopback(addr):
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.is_loopback or ip.is_unspecified or ip.is_multicast
