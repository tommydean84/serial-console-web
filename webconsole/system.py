"""Update / reboot / shut down the box from the web page (admins only).

The web service never runs these itself. It starts a fixed systemd unit,
webconsole-system@<action>.service, which runs as root; a polkit rule allows
the webconsole user to start exactly those units and nothing else.
"""

import asyncio
import json
import os
import time

ACTIONS = {
    "check": "Check for updates",
    "update": "Install updates",
    "update-reboot": "Install updates and reboot",
    "update-poweroff": "Install updates and shut down",
    "reboot": "Reboot",
    "poweroff": "Shut down",
    "app-check": "Check for a new webconsole version",
    "app-update": "Update webconsole",
}
# Power button / reboot key (logind), and System Default. Started like the
# others but not polled for the "running" list.
LOGIND_KEYS = {"power": "HandlePowerKey", "reboot": "HandleRebootKey"}
LOGIND_VALUES = ("poweroff", "reboot", "suspend", "ignore")
EXTRA = {"logind-%s-%s" % (k, v): "Set the %s button" % k for k in LOGIND_KEYS for v in LOGIND_VALUES}
EXTRA.update({"factory-reset" + s: "Reset to System Default" for s in ("", "-uplink", "-env", "-uplink-env")})
APP_STATE = "/var/lib/webconsole/app-update.json"
SETTINGS = "/var/lib/webconsole/settings.json"
INSTALLED = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "INSTALLED")
LOG_FILE = "/var/log/webconsole/system.log"



def mdns_name():
    """<hostname>.local while avahi-daemon runs (so the name answers), else None."""
    if not os.path.exists("/run/avahi-daemon/pid"):
        return None
    return os.uname().nodename.split(".")[0] + ".local"

async def _run(*argv, timeout=15):
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    except OSError as e:
        return 127, str(e)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "timed out"
    return proc.returncode, out.decode("utf-8", "replace").strip()


def unit(action):
    return "webconsole-system@%s.service" % action


async def start(action):
    if action not in ACTIONS and action not in EXTRA:
        return False, "unknown action"
    # --no-block: return at once; the unit keeps running after we answer
    rc, out = await _run("systemctl", "start", "--no-block", "--no-ask-password", unit(action))
    if rc != 0:
        if "authentication" in out.lower() or "access denied" in out.lower() or "interactive" in out.lower():
            out += " (the polkit rule for webconsole-system@ units is missing; rerun install.sh)"
        return False, out or "systemctl failed"
    return True, "%s started" % (ACTIONS.get(action) or EXTRA[action])


def app_state():
    try:
        with open(APP_STATE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def settings():
    out = {"auto_check": True}
    try:
        with open(SETTINGS) as f:
            out.update({k: v for k, v in json.load(f).items() if k in out})
    except (OSError, ValueError, AttributeError):
        pass
    return out


def save_settings(changes):
    s = settings()
    s.update({k: bool(v) for k, v in changes.items() if k in s})
    tmp = SETTINGS + ".tmp"
    with open(tmp, "w") as f:
        json.dump(s, f)
    os.replace(tmp, SETTINGS)
    return s


async def logind_state():
    """What the power button and reboot key do now, as logind has loaded it
    (None where this systemd doesn't have the setting)."""
    out = {}
    for k, prop in LOGIND_KEYS.items():
        rc, val = await _run("busctl", "get-property", "org.freedesktop.login1", "/org/freedesktop/login1",
                             "org.freedesktop.login1.Manager", prop, timeout=5)
        # 's "poweroff"'
        out[k] = val.split('"')[1] if rc == 0 and val.count('"') >= 2 else None
    return out


_last_auto = [0.0]


async def auto_check(every=86400):
    """Start a webconsole version check if the last one is older than a day.
    Called when an administrator loads a page; at most one git fetch a day.
    Off when the System page's "Check automatically" is unticked."""
    if not settings()["auto_check"]:
        return
    now = time.time()
    if now - _last_auto[0] < every:
        return
    _last_auto[0] = now
    if now - float(app_state().get("checked") or 0) < every:
        return
    rc, out = await _run("systemctl", "is-active", unit("app-check"), timeout=5)
    if out.strip() not in ("active", "activating"):
        await start("app-check")


def new_kernel_since(booted):
    """True if a kernel other than the running one was installed after boot.

    Ubuntu flags this in /run/reboot-required; Debian, Raspberry Pi OS and
    AlmaLinux don't, so look for a newer /lib/modules/<version> directory.
    """
    running = os.uname().release
    try:
        for d in os.listdir("/lib/modules"):
            if d != running and os.path.getmtime(os.path.join("/lib/modules", d)) > booted + 60:
                return True
    except OSError:
        pass
    return False


async def status(log_lines=300):
    running = []
    for a in ACTIONS:
        rc, out = await _run("systemctl", "is-active", unit(a), timeout=5)
        if out.strip() in ("active", "activating"):
            running.append(a)
    tail = ""
    try:
        with open(LOG_FILE, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - 64 * 1024))
            tail = f.read().decode("utf-8", "replace")
        tail = "\n".join(tail.splitlines()[-log_lines:])
    except OSError:
        pass
    uptime = None
    try:
        with open("/proc/uptime") as f:
            uptime = float(f.read().split()[0])
    except (OSError, ValueError):
        pass
    reboot_needed = (os.path.exists("/run/reboot-required") or os.path.exists("/var/run/reboot-required")
                     or (uptime is not None and new_kernel_since(time.time() - uptime)))
    app = app_state()
    try:
        with open(INSTALLED) as f:
            app["installed"] = f.read().strip()
    except OSError:
        app.setdefault("installed", "")
    return {
        "settings": settings(),
        "logind": await logind_state(),
        "app": app,
        "running": running,
        "actions": ACTIONS,
        "log": tail,
        "uptime": uptime,
        "booted": time.time() - uptime if uptime else None,
        "reboot_required": reboot_needed,
        "hostname": os.uname().nodename,
        "mdns_name": mdns_name(),
    }
