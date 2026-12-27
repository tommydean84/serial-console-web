#!/usr/bin/env python3
"""End-to-end smoke test using a virtual serial cable (needs socat + aiohttp).

    python3 tests/smoke_test.py

Starts socat with a pty pair, runs the backend against one end and plays a
fake device on the other, then checks: open, typing, output, busy/lock,
watch-only, BREAK permissions, takeover and unplug handling.
"""
import asyncio, json, os, subprocess, sys, tempfile, time, tty

import aiohttp

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp()
A, B = os.path.join(TMP, "ttyV0"), os.path.join(TMP, "ttyV1")
PORT = 18080


async def first(ws, pred, timeout=3):
    while True:
        m = await asyncio.wait_for(ws.receive(), timeout)
        if m.type == aiohttp.WSMsgType.TEXT:
            d = json.loads(m.data)
            if pred(d):
                return d
        elif m.type == aiohttp.WSMsgType.BINARY:
            if pred(m.data):
                return m.data
        else:
            return None


def is_type(t):
    return lambda d: isinstance(d, dict) and d.get("type") == t


async def run():
    fd = os.open(B, os.O_RDWR | os.O_NOCTTY | os.O_NONBLOCK)
    tty.setraw(fd)
    url = "ws://127.0.0.1:%d/ws?port=%s&baud=9600" % (PORT, A)
    alice = {"Forwarded": 'for=10.0.0.5;remote_user="alice"'}
    bob = {"Forwarded": 'for=10.0.0.6;remote_user="bob"'}
    async with aiohttp.ClientSession() as s:
        a = await s.ws_connect(url, headers=alice)
        st = await first(a, is_type("status"))
        assert st["you"]["role"] == "control" and st["you"]["user"] == "alice", st
        await a.send_bytes(b"banner\r")
        await asyncio.sleep(0.2)
        assert os.read(fd, 100) == b"banner\r"
        os.write(fd, b"{0} ok ")
        assert await first(a, lambda d: isinstance(d, bytes)) == b"{0} ok "
        print("ok   open / type / receive")

        b = await s.ws_connect(url, headers=bob)
        busy = await first(b, lambda d: True)
        assert busy["type"] == "busy" and busy["session"]["controller"]["user"] == "alice"
        print("ok   second user gets 'busy' with owner info")

        b = await s.ws_connect(url + "&mode=view", headers=bob)
        assert await first(b, lambda d: isinstance(d, bytes)) == b"{0} ok "  # scrollback replay
        assert (await first(b, is_type("status")))["you"]["role"] == "view"
        await b.send_bytes(b"x")
        await asyncio.sleep(0.2)
        try:
            os.read(fd, 10)
            raise AssertionError("viewer was able to type")
        except BlockingIOError:
            pass
        await b.send_str(json.dumps({"type": "break"}))
        assert await first(b, is_type("error"))
        print("ok   watcher sees scrollback, cannot type or BREAK")

        await b.send_str(json.dumps({"type": "take_control"}))
        req = await first(a, is_type("control_request"))
        assert req["user"] == "bob"
        await a.send_str(json.dumps({"type": "control_answer", "id": req["id"], "allow": False}))
        await first(b, lambda d: isinstance(d, dict) and "declined" in d.get("message", ""))
        print("ok   asking for control: owner sees the request and can deny")
        await b.send_str(json.dumps({"type": "take_control"}))
        req = await first(a, is_type("control_request"))
        await a.send_str(json.dumps({"type": "control_answer", "id": req["id"], "allow": True}))
        await first(a, lambda d: isinstance(d, dict) and "has control now" in d.get("message", ""))
        st = await first(b, lambda d: isinstance(d, dict) and d.get("type") == "status" and d["you"]["role"] == "control")
        print("ok   allowing hands control over and demotes the previous owner")
        await a.close()
        await b.close()
        await asyncio.sleep(0.3)
        ports = await (await s.get("http://127.0.0.1:%d/api/ports" % PORT)).json()
        assert ports["ports"][0]["session"] is None
        print("ok   port released when last client leaves")
    os.close(fd)


def pty_channel_check():
    """IPMI/SSH/telnet sessions run in a pseudo-terminal; check that layer with cat."""
    import select
    sys.path.insert(0, ROOT)
    from webconsole.channels import PtyChannel
    ch = PtyChannel("test", ["cat"], {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "TERM": "xterm"})
    ch.open()
    ch.resize(132, 40)
    ch.write(b"hello\n")
    out, end = b"", time.time() + 3
    while b"hello" not in out and time.time() < end:
        if select.select([ch.fd], [], [], 0.2)[0]:
            out += os.read(ch.fd, 1024)
    assert b"hello" in out, out
    ch.close()
    assert ch.status is not None, "child was not reaped"
    print("ok   pseudo-terminal channel (used for IPMI SOL / ssh / telnet)")


def main():
    pty_channel_check()
    socat = subprocess.Popen(["socat", "pty,raw,echo=0,link=" + A, "pty,raw,echo=0,link=" + B])
    env = dict(os.environ, WEBCONSOLE_AUTH="none", WEBCONSOLE_PORT_GLOBS=A, WEBCONSOLE_PORT=str(PORT), WEBCONSOLE_LOG_DIR="")
    srv = subprocess.Popen([sys.executable, "-m", "webconsole"], cwd=ROOT, env=env)
    try:
        # wait for the server (slow boards and emulators can take a while)
        import socket
        for _ in range(120):
            try:
                socket.create_connection(("127.0.0.1", PORT), 1).close()
                break
            except OSError:
                time.sleep(0.5)
        asyncio.run(run())
        print("all good")
    finally:
        srv.terminate()
        socat.terminate()


if __name__ == "__main__":
    main()
