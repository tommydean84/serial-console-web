# serial-console-web

A browser front end for USB serial adapters, BMC consoles and SSH. Plug adapters
(and a cable to a BMC) into a small Linux box on the lab network, browse to it, pick
a port or device, and each connection opens as a full terminal in its own browser tab.

Built for testing data-center gear: switches, routers, PDUs and Sun SPARC servers
(including sending a real serial **BREAK** to get to the OBP `ok` prompt).

* Lists `/dev/ttyUSB*` and `/dev/ttyACM*` with their stable `/dev/serial/by-id` and
  `by-path` names, USB vendor/product/serial number and optional friendly labels
* Baud 300 to 4M, 5-8 data bits, none/even/odd/mark/space parity, 1 or 2 stop bits,
  no / RTS-CTS / XON-XOFF flow control
* xterm.js terminal per tab (bundled, works with no internet access)
* **Send BREAK** (250 ms to 2 s) and the Solaris **alternate break** (`Enter ~ Ctrl-B`)
* DTR / RTS toggles, Enter = CR/CRLF/LF, Backspace = DEL/^H
* **Save log** and **Clear screen** on the toolbar, with a log file name box per port
* **Upload script:** send a text file of commands, one line at a time, with a Stop button
* **Multi-console view:** tick several ports and open them tiled in one tab, then
  type into all of them at once (broadcast) or send commands from a shared command box
* Port locking: one person controls a port at a time; others see who has it and can
  **watch read-only** or **take over**. minicom, screen and picocom on the box also
  see the port as busy
* Recent output is replayed when someone joins or reconnects, and every session can be
  logged to `/var/log/webconsole`
* Unplugging an adapter closes the session cleanly and tells the browser
* **Network consoles:** IPMI Serial-over-LAN (with power on/off/cycle/reset), SSH and
  telnet sessions run from the box and open in the same terminal tabs and tiled view
* **Ethernet ports page:** turn a spare Ethernet port into a DHCP server or give it a
  static address on a BMC's factory subnet, then **Find BMCs** (IPMI discovery on UDP 623)
* **Logins with Linux accounts** on the box, a **Log out** button and an idle timeout
* **System page** for admins, for headless boxes: Update & reboot, Update & shut down,
  Reboot, Shut down, Check for updates, with the update log in the browser

```
 browser ──────HTTPS──────────▶ lighttpd :443 ──┬── static UI (/opt/webconsole/static)
                                                 └── /api, /ws ──▶ Python backend 127.0.0.1:8080
                                                                    ├── /dev/ttyUSB0, ttyUSB1, …
                                                                    ├── ipmitool sol / ssh / telnet
                                                                    └── nmcli (spare Ethernet ports)
```

## Should I use ser2net?

**Not for this.** The backend talks to the serial ports directly, and that is the
recommended setup. ser2net is an excellent tool, but putting it in the middle makes
this harder rather than easier:

* **Per-connection settings.** Here, the person opening the port picks baud, parity
  and so on. With ser2net those live in `ser2net.yaml` per port, so changing them from
  the browser would mean speaking RFC 2217 to ser2net.
* **BREAK, DTR and RTS** are a single `ioctl` on a local port. Through ser2net they
  need telnet/RFC 2217 control commands.
* **USB adapters move around.** `ttyUSB0` today can be `ttyUSB1` after a replug. The
  backend rescans every time the page refreshes; ser2net needs every adapter written
  into its config.
* **Locking and "who has it"** come for free when one program owns the port.
* **One less service** to install, secure and debug.

Where ser2net *is* useful is plain telnet/SSH access from PuTTY or SecureCRT without a
browser. You can run both, but not on the same port at the same time: whichever opens
a port first holds it. If you only want occasional CLI access, `ssh` into the box and
run `picocom -b 9600 /dev/ttyUSB0`; it respects this app's locks.

## Install

Works on Debian 11+ / Ubuntu 22.04+, Raspberry Pi OS (Bookworm or newer, 32- or 64-bit)
and AlmaLinux / Rocky 8 and 9 (lighttpd comes from EPEL there; on AlmaLinux 8 the
installer adds Python 3.12 from AppStream alongside the stock 3.6, which is too old for
aiohttp). Uses only distro packages plus `aiohttp` from PyPI (if pip can't get it, the
installer falls back to the distro's `python3-aiohttp` on Debian-family systems). It has
been run on AlmaLinux 8/9 and Ubuntu 24.04; see [Raspberry Pi](#raspberry-pi) for the Pi.

```bash
git clone https://github.com/<you>/serial-console-web.git
cd serial-console-web
sudo ./install.sh
```

The installer:

1. installs `lighttpd`, `python3`, `openssl` (and EPEL on AlmaLinux)
2. creates a `webconsole` system user in the `dialout` group (that group owns the serial devices)
3. copies the app to `/opt/webconsole` with a Python venv
4. writes `/etc/webconsole/webconsole.env` and a self-signed TLS certificate
5. sets up logins (group `webconsole-users`, `/etc/pam.d/webconsole`, the login helper)
   and the System page (helper script, systemd units, a polkit rule)
6. enables the lighttpd config and the `webconsole` systemd service
7. on AlmaLinux: sets SELinux labels/booleans and opens http/https in firewalld

Then browse to `https://<box-ip>/` and log in with a Linux account on the box.

Re-running `install.sh` upgrades the app and keeps your certificate and settings.

### Logins and users

You log in with an ordinary Linux account on the box, with its normal password:

| Group | Can do |
|---|---|
| `webconsole-users` | use consoles, network consoles and the Ethernet ports page |
| `wheel` (AlmaLinux) or `sudo` (Debian) | all of that, plus the **System** page (update, reboot, shut down) |

```bash
sudo useradd -m -G webconsole-users alice && sudo passwd alice   # console user
sudo usermod -aG webconsole-users bob                            # existing account
sudo usermod -aG wheel carol                                     # admin (sudo on Debian)
sudo userdel alice                                               # leaver
```

`root` can never log in to the web page, so on a fresh install with only a root
account, create a normal user first. A user name shows up in the port list
("in use by alice") and in the logs. **Log out** is at the top right of each page; a
login also ends after `WEBCONSOLE_SESSION_IDLE_HOURS` (default 12) without activity
(an open terminal counts as activity). Logging out closes that login's terminals.
Restarting the `webconsole` service logs everyone out.

#### Why not HTTP basic auth?

Versions before 0.4 used lighttpd's basic auth with its own password file. Basic auth
is only the browser's built-in password popup: the browser remembers the password and
resends it with every request, so there is no real way to log out, and lighttpd can't
check Linux passwords because that needs root (`/etc/shadow`) and lighttpd runs
unprivileged. Now the backend shows a login page and asks a tiny root helper
(`webconsole-auth.socket`, started on demand) to check the password through PAM, the same
way `login` and `sshd` do. The helper only answers yes or no for members of the groups
above, never for root, and only to the webconsole service. Because it goes through PAM,
account lockout (`pam_faillock` on AlmaLinux), expired accounts and LDAP/SSSD users
work as they do for SSH. Upgrading from 0.3 renames the old password file to
`/etc/webconsole/htpasswd.retired`.

### System page (update, reboot, shut down)

Admins get a **System** link on the start page. The buttons are:

* **Check for updates**: `dnf check-update` or `apt-get update` plus a dry run
* **Install updates**: `dnf -y upgrade --refresh` or `apt-get -y full-upgrade`
* **Update & reboot**, **Update & shut down**: install updates, then reboot or power off
* **Reboot**, **Shut down**

Each button starts a fixed systemd unit, `webconsole-system@<action>.service`, which
runs `/usr/local/libexec/webconsole-system` as root. A polkit rule
(`/etc/polkit-1/rules.d/50-webconsole-system.rules`) lets the service start exactly
those units and nothing else, so the web service never runs as root. Output goes to
`/var/log/webconsole/system.log`, which the page shows live. People with open consoles
get a "going down" note first. The page also shows uptime and whether a reboot is
needed to finish earlier updates. After **Shut down**, the box stays off until someone
presses its power button (or you set the BIOS to power on after power loss, or use
wake-on-LAN). Debian 11's older polkit has no rules.d, so the buttons are refused there.
Turn the page off with `WEBCONSOLE_ENABLE_SYSTEM=no`.

### Settings

Edit `/etc/webconsole/webconsole.env`, then `sudo systemctl restart webconsole`.

| Setting | Default | |
|---|---|---|
| `WEBCONSOLE_PORT_GLOBS` | `/dev/ttyUSB* /dev/ttyACM*` | Devices that can be listed and opened. Add `/dev/ttyS*` for built-in RS-232 (and `DeviceAllow=char-ttyS rw` in the unit) |
| `WEBCONSOLE_LOG_DIR` | `/var/log/webconsole` | One log file per session. Empty to disable |
| `WEBCONSOLE_ALLOW_VIEW` | `yes` | Others may watch an open port read-only |
| `WEBCONSOLE_ALLOW_TAKEOVER` | `yes` | Others may take control; the current user drops to read-only |
| `WEBCONSOLE_UUCP_LOCKS` | `yes` | Create `/run/lock/LCK..ttyUSB0` for minicom/screen |
| `WEBCONSOLE_SCROLLBACK_BYTES` | `65536` | Output replayed to someone joining |
| `WEBCONSOLE_DEFAULT_BAUD` | `9600` | |
| `WEBCONSOLE_ALIASES` | `/etc/webconsole/aliases.json` | Friendly port names, see below |

### Friendly port names

USB numbering isn't stable, but `/dev/serial/by-path` names are tied to the physical
USB socket, and `by-id` names to the specific cable (FTDI cables have a unique serial).
Map either to a label in `/etc/webconsole/aliases.json`:

```json
{
  "usb-FTDI_FT232R_USB_UART_A10KXYZ1-if00-port0": "Blue FTDI cable #3",
  "pci-0000:00:14.0-usb-0:2:1.0-port0": "Front-left USB socket"
}
```

The names to use are shown under each port on the web page. The file is reread on
every refresh, no restart needed.

## Working on several devices at once

Tick the boxes next to several ports and press **Open N selected together**. They open
tiled in one browser tab (Auto, 1-4 columns or stacked rows; the &#x26F6; button maximizes
one pane). Each pane is a normal console with its own BREAK and take-control buttons.

Every pane has a **Sync** box. Two ways to send the same thing to all Sync panes:

* **Broadcast typing** (toolbar checkbox): keys typed in any Sync pane go to every Sync
  pane, live. Sync panes get a red border while it is on so it's obvious. Typing in a
  pane without Sync still only goes to that pane, so you can fix one switch mid-way.
* **Command box** (above the panes): type a command and press Enter to send it to all
  Sync panes. Paste several lines (or use Shift+Enter) to send a block of config; lines
  go out one at a time with a pause between them (Options > Delay between lines, default
  300 ms) so slow consoles don't drop characters. **Upload script…** next to it sends
  a text file the same way, and **Stop** halts either one.

Each pane also has its own log file name box, **Save log** and **Clear**; the toolbar has
**Save all logs** (one file per pane) and **Clear all**. BREAK is never broadcast; it's
always per pane.

## Special keys

Every key goes to the device as is: Ctrl+C, Ctrl+Z, Ctrl+], Ctrl+\\, Esc, Tab,
arrows, Alt+key. Over telnet, the console server's own telnet client uses Ctrl+^ as its
escape key instead of Ctrl+], so Ctrl+] reaches the device; SSH consoles have escapes
turned off. Exceptions:

* **Keys the browser keeps for itself**, such as Ctrl+W (close tab), Ctrl+T and Ctrl+N,
  never reach the page. Ctrl+W is "delete word" on Cisco and Linux shells, so use
  Ctrl+Backspace or Esc then Backspace instead. If you press it by mistake while in
  control, the browser asks before closing the tab.
* **IPMI consoles:** ipmitool treats `~` at the start of a line as its escape (`~.`
  disconnects, `~B` is BREAK). Type `~~` to send a single `~` there.
* The keyboard's Break key doesn't send a serial BREAK; use the **Send BREAK** button.

**Why a separate Solaris alternate break?** A real BREAK is a line condition, not a
character, and some paths can't carry it (some USB adapters, terminal servers, SSH).
Many Sun sites also turn real BREAK off because a console cable being unplugged or a
terminal server rebooting can look like a BREAK and halt a production server. Solaris
offers an alternate break instead: Enter, `~`, Ctrl+B typed less than half a second
apart, and only if enabled (`KEYBOARD_ABORT=alternate` in `/etc/default/kbd`, then
`kbd -i`). The **Alt BREAK** button sends that sequence with the right timing. On a Sun
with ILOM/ALOM, `#.` at the start of a line goes from the host console back to the
service processor.

## Logs and scripts

* **Save log** downloads everything the tab received since it opened (newest 5 MB),
  with ANSI colour codes removed. Options > Timestamps adds the arrival time to each
  line. **Clear screen** only clears the screen; the saved log still has everything.
* **Log file name:** type a name in the box next to Save log, e.g. `core-sw1 upgrade`.
  `.log` is always added for you, and the name is remembered for that port in
  that browser. Leave it empty for `<port>-<date>-<time>.log`. Press Enter in the box
  to save straight away.
* **Upload script…** sends a plain text file (up to 1 MB) one line at a time, each line
  followed by your Enter setting, with Options > Delay between lines in between (100 ms
  to 2 s). You confirm first, progress shows on the toolbar, and **Stop** halts it. It
  doesn't wait for prompts, so give slow commands a longer delay. Lines are sent as they
  are, including blank lines (which just press Enter), except **comment lines**: a line
  whose first non-blank character is `#` is skipped, e.g. `# set the hostname`. Comments
  must be on their own line; a `#` later in a line is sent. You need control of the console; in the
  tiled view the script goes to every Sync pane you control.
* Separately from these browser downloads, the box itself can log every session to
  `/var/log/webconsole` (`WEBCONSOLE_LOG_DIR`).

## Network consoles: IPMI, SSH, telnet

The start page has a **Network consoles** section. **New connection** asks for the
type, host and user, and then:

* **Connect** opens it once without saving. **Save** / **Save & connect** keep it in the list.
* **IPMI SOL** runs `ipmitool -I lanplus ... sol activate` on the box. The BMC's
  serial console appears in a terminal tab; **Send BREAK** sends `~B` over SOL.
  A BMC allows one SOL session at a
  time, so IPMI targets use the same lock / watch / take-over rules as serial ports.
  * **Power** (in the list and the terminal toolbar): status, on, soft off, hard off,
    cycle, reset. Hard actions ask first.
  * **Clear stuck SOL session** runs `sol deactivate` when the BMC says SOL is already
    in use (someone's laptop went to sleep mid-session, etc.).
  * The password is optional. Saved passwords live in `/var/lib/webconsole/targets.json`,
    readable only by the service user, and are never sent back to the browser. Without
    a saved password, ipmitool asks in the terminal and the power buttons ask in a popup.
  * If a BMC refuses to connect, try **Cipher suite** 3 or 17, or **Interface** `lan`
    for very old IPMI 1.5 BMCs.
* **SSH** asks for the password in the terminal, so nothing is stored. Known host keys
  are kept per box; tick **Ignore host key changes** for gear that gets re-imaged
  often, and **Allow old algorithms** for old switches that only speak SHA-1 / CBC.
  On AlmaLinux the system crypto policy can still block those; if so, run
  `update-crypto-policies --set DEFAULT:SHA1` on the box.
* **Telnet** for older terminal servers and switches. BREAK sends telnet's `send brk`.

Tick saved connections together with serial ports and use **Open selected together**
to get them all in one tiled tab, with broadcast typing.

### BMC web interfaces (iDRAC, iLO, XClarity, ILOM)

These aren't proxied through this app, because BMC web UIs and their HTML5 remote
consoles break in subtle ways behind a reverse proxy. Use an SSH SOCKS proxy through
the box instead, which works for any web UI and remote console:

```bash
ssh -D 1080 you@consolebox        # from your laptop, leave it running
```

Then start a browser that uses it, e.g. a separate Chrome profile:

```bash
google-chrome --user-data-dir=$HOME/.bmc-browser --proxy-server="socks5://localhost:1080"
```

and browse to `https://<bmc-ip>/`. Everything the BMC page loads goes through the box.
On Windows, PuTTY's Connection > SSH > Tunnels (dynamic port 1080) does the same.
Old Java-only KVM viewers are the exception; for those a remote desktop on a machine
with Java is still the easiest route.

## Ethernet ports: reaching a BMC on a direct cable

**Ethernet ports** (top right of the start page) lists the box's wired Ethernet ports.
The port with the default route, which is how you reach the box, is shown but never
changed. For each spare port pick a mode and press **Apply**:

| Mode | Use it when | What it does |
|---|---|---|
| DHCP server | The BMC is set to DHCP (iLO, Supermicro and most others by default) | NetworkManager "shared" mode: the port gets e.g. 192.168.100.1/24 and hands out addresses. Leases are listed on the page |
| Static IP | The BMC has a fixed address, e.g. iDRAC 192.168.0.120 | Puts the port on that subnet (e.g. `192.168.0.1/24`). Several addresses can be listed |
| DHCP client | The port goes into a management switch with its own DHCP | Ordinary DHCP, never used as the default route |
| Off | | Disconnects the port |

**Find BMCs** sends an IPMI presence ping (RMCP, UDP 623) to every address on the
port's subnet and lists the ones that answer, plus anything else seen on the wire.
Each result has **Add IPMI** / **SSH** buttons that fill in the New connection form.

This needs NetworkManager (standard on AlmaLinux). The installer adds a polkit rule
(`/etc/polkit-1/rules.d/50-webconsole-networkmanager.rules`) that lets the
`webconsole` service user manage NetworkManager connections; the backend itself stays
unprivileged. Each spare port gets a profile named `webconsole-<port>`, so
`nmcli connection delete webconsole-enp2s0` undoes it by hand. To restrict which ports
the page may touch, set `WEBCONSOLE_NET_IFACES` in the settings. On Debian without
NetworkManager the page is read-only.

## Port locking: how collisions are prevented

When someone opens a port the backend:

1. checks and creates a UUCP lock file `/run/lock/LCK..ttyUSB0` (what minicom, screen,
   cu and picocom check),
2. takes an exclusive `flock()` on the device,
3. sets the kernel's exclusive mode (`TIOCEXCL`), so any other non-root program
   that tries to open the port gets "Device or resource busy".

Inside the web app, a port has one **controller** and any number of **watchers**. A
second person who clicks the port sees "In use by alice from 10.1.2.3 for 12m" and can
**Watch** (read-only, sees the last 64 KB and everything after) or **Take over**
(confirmed; alice is told and switched to read-only). The controller can also
**Release control**. When the last tab closes, the port is closed and unlocked.
Turn watching or takeover off in the settings if you'd rather have a hard lock.

## Raspberry Pi

A Raspberry Pi 4 or 5 (or a 3 or Zero 2 W for light use) makes a fine pocket console
server. USB serial adapters, IPMI, SSH, the login page and the System page work exactly
as on a mini PC.

1. Flash **Raspberry Pi OS Lite (64-bit)** with Raspberry Pi Imager. In its settings, set
   a hostname, a user name and password, and turn on SSH. That user is in the `sudo`
   group, so it can log in to the web page as an admin.
2. `sudo apt install -y git`, clone the repository and run `sudo ./install.sh` as above.

Pi-specific notes:

* **One Ethernet port.** For the Ethernet ports page you need a second port: either use
  Wi-Fi as the uplink and the built-in port for the BMC, or add a USB Ethernet adapter
  (it shows up as `eth1` or `enx…`). Raspberry Pi OS uses NetworkManager since Bookworm,
  so the page works out of the box.
* **Shut down vs. power.** After **Shut down**, a Pi 5 starts again when you press its
  power button; a Pi 4 or older needs its power unplugged and plugged back in. Still use
  Shut down rather than pulling the plug, to protect the SD card.
* **Storage and power.** Use a good SD card (A1/A2) or boot from a USB SSD, and the
  official power supply. With more than three or four adapters, use a powered USB hub.
  If the card worries you, turn off session logs (`WEBCONSOLE_LOG_DIR=`).
* **The GPIO UART is 3.3 V, not RS-232.** Pins 8 (TX) and 10 (RX) can talk to 3.3 V
  TTL consoles directly. RS-232 console ports (Sun, Cisco and most switches) use up to
  ±12 V, which destroys the Pi, so you need a MAX3232 level-shifter board in between. A
  USB serial adapter is simpler. To use the UART anyway:
  1. `sudo raspi-config` > Interface Options > Serial Port: login shell **No**, serial
     hardware **Yes**, then reboot.
  2. Add `/dev/serial0` to `WEBCONSOLE_PORT_GLOBS` in `/etc/webconsole/webconsole.env`
     and `sudo systemctl restart webconsole`. `serial0` always points at the GPIO UART,
     whichever device it is on that model. On a Pi 3, 4 or Zero W that is the "mini UART",
     which has no parity support and whose speed depends on the CPU clock; adding `dtoverlay=disable-bt`
     to `/boot/firmware/config.txt` swaps in the full UART.
* **32-bit or older Pis.** 32-bit Raspberry Pi OS on a Pi 2 or newer works the same.
  On a Pi Zero or Pi 1 the installer uses piwheels.org or the distro's aiohttp package.

So far this has been tested on emulated 64-bit and 32-bit ARM (end-to-end serial test
and Linux-account login), not yet on a real Pi.

## Sun SPARC notes

* **Send BREAK** holds the TX line in the break state for the chosen time (500 ms is
  a good default; some USB adapters need 1 s). On a running Solaris system this stops
  the OS and drops to the OBP `ok` prompt. Type `go` to resume. The button asks first.
* **Alt BREAK (~^B)** sends `Enter`, `~`, `Ctrl-B` with short pauses, which Solaris
  accepts when `KEYBOARD_ABORT=alternate` is set in `/etc/default/kbd`.
* Consider setting `KEYBOARD_ABORT=alternate` on production Solaris hosts. Plugging,
  unplugging or power-cycling a USB adapter can glitch the line and look like a
  BREAK, which halts the server. With the alternate sequence, only the deliberate
  `~^B` does that.
* Sun SER MGT / TTYA ports default to 9600 8N1. The RJ-45 serial management port uses
  the same pinout as a Cisco console, so a standard USB-to-RJ45 rollover cable works.
* Prefer FTDI-based adapters. Some PL2303 clones send BREAK unreliably or not at all.

## Security notes for the lab VLAN

Anyone who can log in here can halt servers and reconfigure switches, so treat it like
console-server access.

* **Always use HTTPS.** The login page sends the password once, and the session
  cookie is sent with every request, so both need TLS. HTTP redirects to HTTPS. The
  cookie is `HttpOnly`, `Secure` and `SameSite=Strict`, and requests from other sites
  are refused. To get rid of the browser warning,
  replace `/etc/webconsole/tls/webconsole.crt` and `.key` with a certificate from your
  internal CA, then `systemctl restart lighttpd`.
* **The backend listens on 127.0.0.1 only.** It trusts lighttpd for the client
  address and for knowing the page came over HTTPS. Don't change `WEBCONSOLE_HOST`
  to `0.0.0.0`.
* **Password guessing** is slowed down: each wrong password takes a few seconds, five
  wrong ones from one address block that address for a minute, and PAM's own lockout
  rules apply on top.
* **Limit who can reach it.** On the box (firewalld, AlmaLinux):
  ```bash
  firewall-cmd --permanent --remove-service=http --remove-service=https
  firewall-cmd --permanent --add-rich-rule='rule family=ipv4 source address=10.20.30.0/24 service name=https accept'
  firewall-cmd --reload
  ```
  or in lighttpd (append to the webconsole config):
  ```
  $HTTP["remoteip"] != "10.20.30.0/24" { url.access-deny = ( "" ) }
  ```
* **SSH:** use keys, disable password login, and keep the box patched
  (`unattended-upgrades` on Debian, `dnf-automatic` on AlmaLinux).
* **Accounts:** give each person their own Linux account so "in use by" and the logs are
  meaningful. Only make admins of people who may reboot or update the box. Login
  attempts are in `journalctl -u webconsole`.
* **Session logs** in `/var/log/webconsole` can contain passwords typed at login
  prompts (not usually, since devices don't echo them, but some do). Disable
  `WEBCONSOLE_LOG_DIR` if that matters, or rotate and restrict them.
* The systemd unit runs the backend as an unprivileged user with a read-only
  filesystem and access to serial devices and pseudo-terminals only.
* **Saved BMC passwords** are stored in plain text in `/var/lib/webconsole/targets.json`
  (mode 600, owned by the service user), because ipmitool needs them. Leave the password
  empty if that's not acceptable; you'll be asked each time instead.
* SSH and IPMI connections are made **from the box**, so anyone with a web login can
  reach whatever the box can reach. The polkit rule lets the service reconfigure spare
  Ethernet ports (never the uplink). Turn either off with `WEBCONSOLE_ENABLE_TARGETS=no`
  or `WEBCONSOLE_ENABLE_NET=no`.

## Troubleshooting

| Symptom | Check |
|---|---|
| No ports listed | `ls -l /dev/serial/by-id/`, `dmesg \| tail` after plugging in. CH340/CP210x/FTDI/PL2303 drivers are in every stock kernel |
| "Permission denied" opening a port | `id webconsole` should include `dialout`; `ls -l /dev/ttyUSB0` should show group `dialout` |
| "in use by another program" | Something else has it: `fuser -v /dev/ttyUSB0`, or `ModemManager` is probing it (`systemctl disable --now ModemManager`) |
| Page loads, terminal says "connection lost" | `journalctl -u webconsole -e`; on AlmaLinux check `getsebool httpd_can_network_connect` is `on` |
| Garbage characters | Baud/parity mismatch. Try 9600 8N1, then 115200 8N1 |
| BREAK does nothing | Try 1 s or 2 s. Some cheap adapters don't support BREAK; FTDI ones do |
| IPMI: "Error: Unable to establish IPMI v2 / RMCP+ session" | Wrong user/password, or try Cipher suite 3 or 17. Check the BMC has IPMI over LAN enabled (often off by default on newer iDRAC/iLO) |
| IPMI: "SOL payload already active" | Use Power > Clear stuck SOL session, then open the console again |
| SSH: "no matching key exchange method" | Tick Allow old algorithms; on AlmaLinux also `update-crypto-policies --set DEFAULT:SHA1` |
| "login service unavailable" | `systemctl status webconsole-auth.socket`; rerun `install.sh` |
| "not in a group allowed to log in" | `sudo usermod -aG webconsole-users <name>` (takes effect at the next login) |
| Right password still refused | Account locked by faillock after failed tries: `faillock --user <name>`, `faillock --user <name> --reset` |
| System buttons say "Access denied" / "Interactive authentication required" | polkit rule missing: `ls /etc/polkit-1/rules.d/50-webconsole-system.rules`, then `systemctl restart polkit` |
| Ethernet ports page is read-only | NetworkManager isn't installed or the polkit rule is missing; rerun `install.sh` |

Logs: `journalctl -u webconsole -f` and `/var/log/lighttpd/error.log`.

## Development

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
WEBCONSOLE_AUTH=none WEBCONSOLE_LOG_DIR= venv/bin/python -m webconsole --host 0.0.0.0 --port 8080
# open http://localhost:8080/ (no login in this mode; the backend serves the UI itself)

sudo apt install socat
venv/bin/python tests/smoke_test.py      # end-to-end test with a virtual serial cable
```

Layout:

```
webconsole/        Python backend (aiohttp). serialport.py = termios, locking, BREAK;
                   channels.py = serial + pseudo-terminal sessions; targets.py = IPMI/SSH/telnet;
                   netctl.py = Ethernet ports helper (nmcli, RMCP discovery);
                   auth.py = logins and sessions; authhelper.py + pamauth.py = root PAM
                   check; system.py = update/reboot/shut down
static/            Web UI. index.html = port list + network consoles, term.html = one
                   terminal, multi.html = tiled consoles with broadcast, net.html = Ethernet ports,
                   login.html, system.html = update/reboot/shut down
static/vendor/     xterm.js 6.0 + fit addon (MIT), bundled for offline use
deploy/            lighttpd config, systemd units, polkit rules, PAM files, default settings
bin/               webconsole-system (root update/reboot script run by systemd)
install.sh         installer for Debian/Ubuntu and AlmaLinux/Rocky
```

The only runtime dependency beyond the Python standard library is `aiohttp`.

## License

MIT. xterm.js is MIT licensed (see `static/vendor/xterm/LICENSE`).
