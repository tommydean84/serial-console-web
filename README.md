# serial-console-web

A web-based console server you can carry around. Install it on a mini PC or a
Raspberry Pi running Linux, plug in USB serial adapters, and work on switches,
routers, servers and other gear from any browser: serial consoles, SSH, telnet and IPMI
Serial-over-LAN in browser tabs, shared between people. The box can also show device
web pages, scan for devices, and serve firmware and config files to them. It's an
affordable alternative to a commercial console server, with no software to install on
your laptop.

## Features

* Lists `/dev/ttyUSB*` and `/dev/ttyACM*` with their stable `/dev/serial/by-id` and
  `by-path` names, USB details and optional friendly labels
* Baud 300 to 4M, any data bits / parity / stop bits, RTS-CTS or XON-XOFF flow control
* xterm.js terminal per tab (bundled, works with no internet access)
* **Send BREAK** (250 ms to 2 s) and the Solaris **alternate break** (`Enter ~ Ctrl-B`)
* **Save log**, **Restart log** and a log file name box on every terminal; **Menu** has
  Copy, Paste, Select all, Find in the scrollback and Clear screen, with shortcuts
* **Upload script:** send a text file of commands, one line at a time
* **Snippets:** saved commands grouped by device type, sent from a menu
* **Auto-replies:** the box answers prompts like `Press RETURN to get started` or `--More--`
* **Multi-console view:** open several serial ports and network consoles tiled in one
  tab and type into all of them at once, or send commands from a shared command box
* One person controls a port at a time; others can **watch** or **ask for control**
* **Network consoles:** IPMI Serial-over-LAN (with power control), SSH and telnet, with
  port and link status for each saved connection, a **quick connect** box, saved
  passwords typed at the login prompt, the box's own SSH key and **jump hosts**
* **Device web pages through the box:** open a BMC's or switch's web page (HTML5 virtual
  consoles included) on its own port of the box, from your laptop
* **File browser for SSH consoles:** browse, upload, download and edit files over the
  terminal's own login (SFTP), optionally following the shell's folder
* **Network Connections page:** set up a spare port to reach a BMC on a direct cable;
  administrators also manage the box's own wired and Wi-Fi connections (NetworkManager),
  with an automatic undo for changes that would cut them off, and can set the box up
  for another network before moving it. It answers as `<hostname>.local` (avahi)
* **Network scanner:** find devices on a subnet, with their open ports, MAC vendor,
  host and NetBIOS names, and buttons to connect
* **Tools page:** ping, traceroute and "is this TCP port open?" from the box
* **File share for firmware and configs:** TFTP, HTTP, FTP, SFTP/SCP and NFS for
  devices, and XMODEM / YMODEM / ZMODEM over serial for recovering switches
* **Logins with Linux accounts**, and a **System page** for admins: update, reboot,
  shut down, power button behavior, and **System Default** to start over

```
 browser ──HTTPS──▶ lighttpd :443 ──┬── static UI (/opt/webconsole/static)
                                    └── /api, /ws ──▶ Python backend 127.0.0.1:8080
                                                       ├── /dev/ttyUSB0, ttyUSB1, …
                                                       ├── ipmitool sol / ssh / telnet
                                                       └── nmcli (Ethernet and Wi-Fi ports)
 browser ──HTTPS──▶ lighttpd :8101-8108 ──▶ backend 127.0.0.1:18101-18108 ──▶ device web pages
```

## Install

### Before you start

* **A supported system with systemd:** Debian 11+, Ubuntu 22.04+, Raspberry Pi OS
  (Bookworm or newer), or AlmaLinux / Rocky 8 and 9. Ideally a box dedicated to this,
  with nothing else on ports 80 and 443. Debian (13 on amd64 mini PCs) is where it's
  used and tested most; AlmaLinux and Rocky are supported but less tested, especially
  the newer features (Network Connections changes, Wi-Fi, the file share and
  `<hostname>.local`). Reports welcome.
* **Internet access while installing**, for distro packages (plus EPEL on AlmaLinux)
  and the `aiohttp` Python package from PyPI.
* **git** to fetch the code: `sudo apt install git` or `sudo dnf install git`.
* **A normal user account** to log in to the web page with (root can't), in the `wheel`
  or `sudo` group for admin rights. See [Users](#users).
* **NetworkManager**, only for the Network Connections page. It's standard on AlmaLinux,
  Raspberry Pi OS and Debian desktop installs. On a minimal Debian install run
  `sudo apt install network-manager` first; ports listed in `/etc/network/interfaces`
  stay as they are and the others become available to the page. To let NetworkManager
  manage every port (the uplink and Wi-Fi too), see
  [Debian: hand all ports to NetworkManager](#debian-hand-all-ports-to-networkmanager).
  On Ubuntu Server, also
  set `renderer: NetworkManager` in `/etc/netplan/*.yaml` and run `sudo netplan apply`.
  Install it before webconsole, or re-run `install.sh` afterwards.
* **Hardware:** USB serial adapters (FTDI-based ones handle BREAK best) and, for BMCs,
  a spare Ethernet port or USB Ethernet adapter.

Everything else is installed for you: lighttpd, Python 3.8+ (Python 3.12 is added on
AlmaLinux 8), OpenSSL, ipmitool, the SSH and telnet clients, and dnsmasq when
NetworkManager is present.

### Installing

```bash
git clone https://github.com/tommydean84/serial-console-web.git
cd serial-console-web
sudo ./install.sh
```

**On a box several admins share**, clone into a shared folder instead of your home
folder, so updates from the System page don't depend on one person's account (or
break if it's removed). The clone is then owned by root, and updates pull as root:

```bash
sudo git clone https://github.com/tommydean84/serial-console-web.git /opt/webconsole-src
cd /opt/webconsole-src
sudo ./install.sh
```

To update by hand later: `cd /opt/webconsole-src && sudo git pull && sudo ./install.sh`.
To move an existing install, clone as above and run `install.sh` from the new folder;
it remembers the new location (in `/etc/webconsole/source.conf`), and the old clone
can be deleted.

Before changing anything, the installer checks the box and stops if something would
clash: an unsupported system, another web server on ports 80/443, an existing lighttpd
serving other sites, or a user already called `webconsole`. It moves the backend off
port 8080 if that's taken, and warns about software that grabs USB serial adapters
(brltty, ModemManager). It's meant for a box dedicated to this job; `--force` skips
the stops if you know what you're doing.

The installer sets up lighttpd with a certificate from the box's own small certificate
authority (see [Certificate](#certificate)), the app in
`/opt/webconsole`, settings in `/etc/webconsole/webconsole.env`, the systemd services,
and on AlmaLinux the SELinux rules. Re-run it to upgrade; your settings and certificate
are kept.

#### Certificate

The installer creates a certificate authority for the box (`/etc/webconsole/tls/webconsole-ca.crt`,
its key readable by root only) and uses it to sign the page's certificate, which covers the
hostname, `<hostname>.local`, `localhost` and the box's addresses at install time.
Browsers warn until they trust that CA:

* **Firefox on the box itself** (a desktop, e.g. Xfce, as a local fallback): if Firefox
  is installed when you run `install.sh`, it gets a system policy
  (`/etc/firefox/policies/policies.json`, merged with anything already there) that trusts
  the CA and opens `https://localhost/` on start, for every user. Installed the desktop
  later? Run `install.sh` again. `about:policies` in Firefox shows it.
* **Laptops:** import `webconsole-ca.crt` as a trusted authority to drop the warning
  there too, or accept the warning once per browser.
* **Your own CA:** replace `webconsole.crt` and `webconsole.key`; the installer never
  touches a certificate it didn't make.

Boxes installed before this got a plain self-signed certificate. When `install.sh` finds
one of those and Firefox is installed, it re-issues the certificate under the box's CA
(the old files are kept as `.old`), so laptops that had accepted the old one warn once
more.

Firewall: ports 80 and 443 (plus 8101-8108 for device web pages, and for the file
share UDP 69 and TCP 21, 50100-50119, 2222 and 2049) are opened in **firewalld** or **UFW**, whichever is installed
(UFW rules are added even while it's off, tagged `webconsole`). A hand-written
**nftables** or iptables ruleset is left alone; if it drops incoming traffic the
installer prints the rule to add. Debian's stock nftables setup blocks nothing.

Then browse to `https://<box-ip>/` and log in with a Linux account on the box.

### Uninstall

```bash
sudo ./uninstall.sh                   # keeps settings, certificate, saved connections and logs
sudo ./uninstall.sh --purge           # deletes those too
sudo ./uninstall.sh --purge --remove-lighttpd   # also removes lighttpd and its firewall rules
```

Other packages the installer pulled in (python3, ipmitool, telnet) are left installed.

### Users

| Group | Can do |
|---|---|
| `webconsole-users` | consoles, network consoles, Network Connections page |
| `wheel` (AlmaLinux) or `sudo` (Debian) | all of that, plus the **System** page |

Admins can add, delete and set passwords for console users under **Console users**
on the System page. Each change asks for the admin's own password. Users created there
get a web-only account with no shell and no home folder. Adding an existing Linux
account just puts it in the group. Admins themselves are managed on the box:

```bash
sudo useradd -m -G webconsole-users alice && sudo passwd alice   # console user
sudo usermod -aG wheel carol                                     # admin (sudo on Debian)
```

`root` can't log in to the web page. A login ends on **Log out** or after 12 hours
without activity (an open terminal counts as activity). Group changes made on the box
apply within a minute. Someone taken out of the groups (or deleted) is logged out and
their terminals close, and adding or removing `wheel`/`sudo` changes their admin rights
without logging in again.

### Settings

Edit `/etc/webconsole/webconsole.env`, then `sudo systemctl restart webconsole`.

| Setting | Default | |
|---|---|---|
| `WEBCONSOLE_PORT_GLOBS` | `/dev/ttyUSB* /dev/ttyACM* /dev/ttyS*` | Devices that can be opened. `/dev/ttyS*` lists built-in RS-232 ports that really exist; the empty ttyS slots Linux makes are skipped, and so is a port the box uses as its own console or login prompt (`console=ttyS0`, `serial-getty@ttyS0`) unless you name it exactly, e.g. `/dev/ttyS0` |
| `WEBCONSOLE_LOG_DIR` | `/var/log/webconsole` | Log every session on the box. Empty to disable |
| `WEBCONSOLE_ALLOW_VIEW` / `_TAKEOVER` | `yes` | Others may watch / ask for control of an open port |
| `WEBCONSOLE_DEFAULT_BAUD` | `9600` | |
| `WEBCONSOLE_LOGIN_GROUPS` | `webconsole-users wheel sudo` | Who may log in |
| `WEBCONSOLE_ADMIN_GROUPS` | `wheel sudo` | Who gets the System page |
| `WEBCONSOLE_SESSION_IDLE_HOURS` | `1` | Log out after this long with no visible page and no open terminal (an open page refreshes itself, so it keeps the login alive) |
| `WEBCONSOLE_ENABLE_TARGETS` / `_NET` / `_SYSTEM` / `_SFTP` / `_SHARE` | `yes` | Turn off network consoles, the Network Connections page, the System page, the SSH file browser or the file share |
| `WEBCONSOLE_ENABLE_SCAN` | `yes` | Turn off the network scanner |
| `WEBCONSOLE_SELF_SSH_PORT` | `22` | SSH port of the box itself, for the **This box** preset |
| `WEBCONSOLE_SHARE_DIR` | `/var/lib/webconsole/share` | Where file share files are kept |
| `WEBCONSOLE_TFTP_PORT` | `69` | UDP port for the file share's TFTP server |
| `WEBCONSOLE_FTP_PORT` / `WEBCONSOLE_FTP_PASV_PORTS` | `21` / `50100-50119` | TCP port of the file share's FTP server, and its passive data ports |
| `WEBCONSOLE_NET_CONFIRM_SECONDS` | `180` | How long a change to a port people come in through waits for **Keep** before it undoes itself |
| `WEBCONSOLE_SFTP_PORT` | `2222` | TCP port of the file share's SFTP/SCP server (the box's own sshd keeps 22) |
| `WEBCONSOLE_ENABLE_WEBPROXY` | `yes` | Turn off device web pages through the box |
| `WEBCONSOLE_WEBPROXY_SLOTS` / `_PORT` / `_BACKEND_PORT` | `8` / `8101` / `18101` | How many web page ports, the first one lighttpd serves, and the first backend port. Change the lighttpd config to match |

**Friendly port names:** map a `by-id` name (a specific cable) or `by-path` name (a
specific USB socket) to a label in `/etc/webconsole/aliases.json`. The names are shown
under each port on the page; no restart needed.

```json
{ "usb-FTDI_FT232R_USB_UART_A10KXYZ1-if00-port0": "Blue FTDI cable #3" }
```

## Using it

### Terminals

* **Save log** downloads everything the tab received since it opened. Type a name in
  the "Log name (optional)" box first if you like; `.log` is added, and the name is
  remembered per port in your browser; the **×** in the box (or Esc) clears it.
  **Restart log** drops what's been captured so far, so the next
  **Save log** only has output from that point on (a dim "log restarted" line marks the
  spot on screen). The box's own session logs in `/var/log/webconsole` aren't affected.
* **Menu** (top right) has the editing commands and the terminal options:

  | | Shortcut |
  |---|---|
  | Copy | Ctrl+Shift+C, or Ctrl+C while text is selected |
  | Paste | Ctrl+Shift+V or Shift+Insert |
  | Select all | Ctrl+Shift+A |
  | Find | Ctrl+Shift+F |
  | Clear screen (not the log) | Ctrl+Shift+L |

  **Copy on select** (on by default) copies whatever you select with the mouse. Ctrl+C
  with nothing selected still goes to the device, so a selection left on screen takes
  the first Ctrl+C; press it again to interrupt. Right-click Copy and Paste work too,
  and on a Mac Cmd+C / Cmd+V.
* **Menu** also holds **Files** (SSH), **Snippets**, **Auto-replies** and **Upload
  script**; Snippets opens its list right in the menu.
* **Upload script** sends a text file one line at a time, with a pause between lines
  (Menu, 100 ms to 2 s). Lines starting with `#` are comments and are skipped. You
  confirm first, and **Stop** halts it. It doesn't wait for prompts, so use a longer
  pause for slow commands.
* **Find** searches the scrollback: Enter and Shift+Enter step through
  the matches, **Aa** matches case and **.\*** takes a regular expression. Esc closes it.
* **Snippets** sends a saved command, or a block of them one line at a time with the
  script delay. A new box starts with a few for Cisco IOS, iDRAC racadm, iLO and Linux.
  **Manage snippets…** adds, edits and deletes them; give them a group (e.g. the device
  type) to keep the menu tidy. They're shared by everyone, and console users can't
  change the ones an admin added.
* **Auto-replies** has the box answer prompts for you on this console: "when the output
  shows X, send Y" (and Enter, if ticked). For example `Press RETURN to get started` →
  Enter, `--More--` → a space, or `initial configuration dialog? [yes/no]:` → `no`.
  Matching ignores case. Rules belong to the serial port (by its `by-id` name) or the
  saved connection, run on the box so they work in every tab and the tiled view, and
  only fire while someone has control. A rule that fires more than 30 times in 10
  seconds is paused until the console is opened again. On saved connections an admin
  added, only admins can change them.
* If someone else has a port open you'll see who, and can **Watch** (read-only) or
  **Ask for control**. The person typing gets an **Allow / Deny** bar; with no answer in
  60 seconds the request lapses. If they close their tab, control passes to whoever
  asked. Admins can **Take over** from console users without asking, and anyone can
  take a port back from their own other tab. minicom, screen and picocom on the box
  also see the port as busy.
* A **n watching** badge next to a terminal's status (and on the main page) shows how
  many people are watching; hover over it for their names and addresses.

### Several devices at once

Tick several ports (or **Select all**), and saved network connections too if you like,
and press **Open selected together**. Serial, SSH, telnet and IPMI panes can sit side by
side. Each pane has a **Sync** box:

* **Broadcast typing**: keys typed in any Sync pane go to every Sync pane.
* **Command box**: Enter sends a command to all Sync panes; several lines go out one at
  a time. **Upload script** and **Snippets** work the same way.

Each pane has its own log name, **Save log**, **Restart log** and an **Edit** menu (Copy,
Paste, Select all, Find, Clear screen, with the same shortcuts; Copy on select is under
Options); the toolbar
has **Save all logs**, **Clear log names** (empties every pane's log name and forgets
it), **Restart all logs** and **Clear all**. BREAK is always per pane.
The **×** on a pane closes just that console (releasing control of it) and the others
take its space.

### Special keys

Ctrl+C, Ctrl+], Ctrl+Z, Esc, Alt+key and so on all reach the device. The exceptions:

* The browser keeps Ctrl+W, Ctrl+T and Ctrl+N for itself.
* On IPMI consoles, `~` at the start of a line is ipmitool's escape; type `~~` for `~`.
* The keyboard's Break key doesn't send a serial BREAK; use the **Send BREAK** button.

**Solaris alternate break:** some sites turn real BREAK off on Suns, since a console
cable being unplugged can look like one and halt the server. Solaris then accepts
Enter, `~`, Ctrl+B instead (`KEYBOARD_ABORT=alternate` in `/etc/default/kbd`), which is
what **Alt BREAK** sends. Sun serial management ports are 9600 8N1 with a Cisco-style
RJ-45 pinout. FTDI-based adapters handle BREAK best.

### Network consoles

**New connection** on the start page adds an IPMI, SSH or telnet console. **Connect**
opens it once; **Save** keeps it in the list.

**Quick connect** above the list opens a console without saving it: pick SSH, Telnet or
IPMI SOL and type `host`, `user@host` or `user@host:port` (it asks for a user name if
SSH or IPMI needs one). The last ten are remembered in your browser for the drop-down.

Saved connections are shared by everyone. Console users can edit and delete each
other's. Connections an admin saved are marked **admin**: console users can still open
them (and use Power), but only admins can edit or delete them. Connections saved
before 0.4.20 count as an admin's.

A saved password belongs to whoever typed it. It's used only when they open the
connection; everyone else is asked for a password in the terminal (or by Power). Tick
**Share saved password with everyone** for a shared device account. Only the person who
saved a password can share it or take it back without typing a new one; anyone who
types a new one owns it from then on. Passwords saved before 0.7.11 stay shared until
someone types a new one.

The **This box** preset in New connection fills in SSH to the box itself
(`127.0.0.1`) with the logged-in user's name (`WEBCONSOLE_SELF_SSH_PORT` if sshd isn't
on port 22). Press Connect and type your own password, or save it; a password saved
with it is only for you unless you share it, which would let others log in as you.

* **IPMI SOL** runs `ipmitool sol activate` from the box. **Power** offers status, on,
  soft off, hard off, cycle and reset, plus **Clear stuck SOL session**. The BMC
  password is optional; if saved, it's kept on the box (mode 600) and never sent back
  to the browser. If a BMC won't connect, try cipher suite 3 or 17.
* **SSH** asks for the password in the terminal unless you save one. A saved password is
  kept on the box like a BMC password (mode 600, never sent back to the browser) and
  typed for you at the `user@host's password:` prompt, once per session and only in the
  first 90 seconds, so a wrong one can't lock the account and a later `sudo` or
  `enable` prompt is left to you. Tick **Allow old algorithms** for old switches (on
  AlmaLinux also `update-crypto-policies --set DEFAULT:SHA1`).
* **Log in with this box's SSH key**: the box has its own key pair, made the first time
  it's needed (ed25519, plus RSA for old switches that only know `ssh-rsa`). **Show
  this box's SSH key** in the form shows the public keys with **Copy** buttons; add one
  to the device's `authorized_keys`. Everyone who can use the box can log in with it,
  just like a shared saved password, so don't add it to your own account on the box.
* **Jump host**: reach a device through another saved SSH connection, like `ssh -J`.
  Each hop uses its own settings (host key, old algorithms, box key) and saved password,
  so both logins can be automatic. The list shows "via …" on such connections.
* **Telnet** for older gear. A saved password, and the user name if you fill it in, is
  typed at the `login:` / `Username:` and `Password:` prompts, once per session, in the
  first 5 minutes.

Each saved connection shows two status icons, checked every few seconds:

| Icon | Green | Amber | Red / grey |
|---|---|---|---|
| Wrench (port setting) | A port on this box has an address on the connection's subnet (or a saved setting for an unplugged port) | No port on its subnet; it would go out through the default gateway | No port can reach it, or the name doesn't resolve |
| Network (link) | That port has a link | The gateway's port has a link | Red: cable unplugged or device off. Grey: no port |

The wrench opens the Network Connections page. **Console**, **Connect** and **Power**
are turned off only when no port can reach the address at all. They stay on when the
port's link is down (the setting is there, so plug in the cable) and for addresses
reached through the gateway, since a routed BMC network is normal at some sites. Hover
over an icon to see which port and subnet it means.

**Files** on an SSH terminal opens a file browser on its left (like MobaXterm's SFTP
panel). It goes through the terminal's own login, so there's no second password, and it
works only while the terminal is logged in and you have control of it. Others watching
read-only can't use it.

* Double-click a folder to open it, or a file to edit it (text files up to 2 MB);
  bigger and binary files download instead. Select a file for **Edit**, **Download**,
  **Rename** (or move, with a full path), **Permissions** and **Delete**. Deleting a
  folder deletes everything in it, after you confirm.
* **Upload…**, or drag files onto the list. **New file** and **New folder**.
* **Follow terminal folder** moves the browser to the shell's folder after each command.
  The shell has to report its folder for this: the first time, it offers to send a
  one-line setup to bash or zsh that lasts until you log out.
* The editor saves with Ctrl+S and warns if the file changed on the server since you
  opened it.
* It needs SFTP on the device (standard on Linux; many switches and BMCs don't have it)
  and a device that allows a second channel on one login. Turn it off with
  `WEBCONSOLE_ENABLE_SFTP=no`.

**Presets** fill in the form for common gear, mostly storage service ports. These are Dell
PowerStore (Gen1/2 SOL, Gen3 SSH to iDRAC, service shell), Dell Unity (SOL, service
shell), PowerVault ME4/ME5, HPE MSA, PowerProtect DD through iDRAC, IBM Power host
consoles (Power10 eBMC, POWER9 OpenBMC, HMC 7063-CR1/CR2), and server BMCs (iDRAC, XCC, iLO, Supermicro). Each preset has notes with the password hint, how to
set up this box's Ethernet port, and what to type after login (e.g. `connect com2` at
a racadm prompt). The notes are saved with the connection. Presets never include a
password. SSH presets tick **Ignore host key changes**, because every array answers on
the same service address.

Add your own presets in `/etc/webconsole/presets.json`. They are listed under "This
site" unless you give a `group`:

```json
{"presets": [
  {"group": "Lab", "name": "Core switch", "kind": "ssh", "host": "10.1.1.1", "user": "admin",
   "notes": "Enable password in the vault"}
]}
```

Keys: `group`, `name`, `kind` (`ipmi`, `ssh`, `telnet`), `host`, `port`, `user`,
`ipmi_iface`, `cipher`, `notes`, `ignore_hostkey`, `legacy`, `use_key`.

### Device web pages through the box

A BMC on a spare port is usually unreachable from your laptop. **Web** on a saved IPMI
connection or a scanner result, or **Web page through this box** on the Tools page,
opens the device's own web page in a new tab at `https://<box>:8101/` (8101 to 8108,
one port per device).

**Web** picks the way by itself: a device on the LAN port's subnet, or on your laptop's
own subnet, opens **directly** from your laptop (no extra certificate warning, and Java
consoles work); anything else, mainly devices on spare ports, opens **through the box**.
The **▾** next to it picks the other way when the guess is wrong, e.g. a routed BMC
network your laptop can't reach. The Tools page always goes through the box. It looks and works as if your laptop were plugged in next to the
device, including HTML5 virtual consoles, which run over WebSockets. Java and `.jnlp`
consoles don't work this way.

* Each open device takes one of 8 ports. Opening the same device again reuses its port,
  and a port nobody used for 30 minutes is reused for the next device. The Tools page
  lists what's open, with **Open** and **Close**.
* You need to be logged in to webconsole; the device then asks for its own login as
  usual. The browser warns about the box's certificate once per port unless you've
  installed a real one.
* The box sets the device's own address as Host, Origin and Referer, so BMCs that check
  them (iDRAC's host header check, for one) are happy. Redirects to the device's
  address come back through the box, and an `http://` device that redirects to
  `https://` is followed. Device certificates aren't checked and old TLS versions are
  allowed.
* Each port keeps its device's cookies apart (they get a prefix), so two BMCs can be
  open at once, and webconsole's own login cookie is never sent to a device.
* A page that links to the device's address directly (rare) still goes straight from
  your laptop.

If those ports are blocked on the way to the box, an SSH SOCKS proxy through the box
still works:

```bash
ssh -D 1080 you@consolebox
google-chrome --user-data-dir=$HOME/.bmc-browser --proxy-server="socks5://localhost:1080"
```

### Network Connections

Lists the box's network adapters: built-in and USB Ethernet, and Wi-Fi, with the
connection each one uses. On a spare port pick a mode and press **Apply** (**Reset** puts
the form back). The ports people reach the box through keep their settings behind an
**Edit** button:

| Mode | Use it when |
|---|---|
| Static IP | The BMC has a fixed address, e.g. `192.168.0.1/24` for an iDRAC at 192.168.0.120 |
| DHCP client | The port connects to a device that already has a DHCP server |
| DHCP server | The BMC is set to DHCP. The port gets 192.168.100.1/24 and leases are listed |
| Off | Disconnect the port. Its connection keeps its settings but stops starting by itself; pick a mode again to bring it back |

Safeguards, so the page can't cut anyone off or disturb the LAN:

* A port that carries the default route, or that any logged-in user's browser comes in
  through, can only be changed by an administrator (see below).
* An address that overlaps a subnet already on another port (your LAN, docker, etc.)
  is refused, in every form (quick modes, the full form, **Use** of a saved connection),
  whenever the port has a link. A port with nothing plugged in may reuse a subnet,
  since it's often being set up for another network.
* Giving a spare port a **default route** while someone is logged in through a router
  is treated like a change to the uplink: it could take the box's way out away from
  them, so it gets the warning and the 3-minute undo below.
* Before DHCP server mode starts, the port is tried as a DHCP client for about 8
  seconds. If a DHCP server answers, the port is on a real network, probably the LAN,
  so the change is refused and the port is left off. If the port has no link yet,
  this check can't run: plug it only into a BMC, never into the LAN. The same check runs
  when a saved connection in DHCP server mode is put to use on a port (**Use**, or
  changing an active one to DHCP server); if it fails the port is put back as it was.

**The box's own ports (administrators).** On the uplink, and on any port a web session
comes in through, **Edit** offers DHCP client, Static IP (addresses, gateway, DNS
servers, default route) or Off, and changes the connection that port uses. Before
applying, the page says what the change means for you:

* **Same network** (e.g. DHCP client to a static address the box already has, or new
  DNS servers): you're told the page keeps working, and it confirms the change itself.
* **Changes the network** (a new address, DHCP when the address may change, no gateway
  when you come in through a router, or Off): you're warned, and told the new address
  to open if there is one.

The confirmation also names everyone else logged in through that port, e.g. *Also
logged in through it: alice (10.0.0.7)*.

Either way the old settings are written down first. Every page shows administrators a
bar with **Keep** and **Undo now** and a countdown; unless someone presses **Keep**
within 3 minutes (from the old address or the new one), the old settings come back by
themselves, so a typo can't strand the box. Only one such change can wait at a time.
The waiting change is written to disk too: if the box loses power, is restarted or the
service restarts before anyone presses **Keep**, the old settings are put back as it
starts up.
Ports NetworkManager doesn't manage (set up in `/etc/network/interfaces` or netplan)
can't be changed here.

Administrators get the same full form on spare ports too, plus DHCP server mode and
**Find BMCs**. **Default route** starts unticked there; leave it and the gateway and DNS
empty for a cable to a BMC, or fill them in for a network you'll reach the box through
later.

**Taking the box to another network (headless).** Set it up before you leave, without
cutting yourself off:

* **Wired:** **Edit** the unplugged port and give it DHCP client or a static address
  with gateway and DNS. The settings are saved in the connection NetworkManager uses
  for that port, and they start when a cable goes in. The card shows *Saved for this
  port … starts when a cable is plugged in*.
* **Wi-Fi:** under **Saved connections**, **Add connection** with type Wi-Fi: network
  name (SSID, or **Find networks** and pick one from the **In range** list, which also sets the security), security (open, WPA/WPA2 or
  WPA3 Personal, or WPA/WPA2 Enterprise with PEAP or TTLS, user name and password), and
  the address settings. A new Wi-Fi connection doesn't take over from the one you're
  using; the box joins it by itself wherever it's in range. Passwords are kept by
  NetworkManager and never sent back to the page (leave the box empty to keep the
  saved one).
* **Moving the box:** to make a change that will cut the page off on purpose, tick
  **Moving the box** at the top of the page first. The next change is applied for good,
  with no Keep/undo. If it's wrong, you'll need a screen and keyboard on the box.

At the other end, open `https://<hostname>.local/` (see below) or look the box up in the
DHCP server's leases. If all else fails, a local screen and keyboard and `nmtui` fix
anything.

**`<hostname>.local`.** The installer adds avahi (`avahi-daemon` on Debian, `avahi` on
AlmaLinux) and opens mDNS (UDP 5353) in firewalld/UFW. On any network it joins, the box
answers to `<hostname>.local`, and Bonjour/mDNS browsers list it as *<hostname> web
console*. Windows 10/11, macOS and most Linux desktops resolve `.local` names without
extra software. Set the name you want with `hostnamectl set-hostname <name>`. The new
name works right away; a small watcher (`webconsole-avahi.path`) restarts avahi when
the hostname changes. Use a different hostname on each box; if two match, avahi calls
the second one `<name>-2.local`. It only works on the same subnet (mDNS doesn't cross
routers), and some guest and corporate Wi-Fi blocks it. The box's certificate includes
the `.local` name (certificates made before this don't; see [Certificate](#certificate)).

**Saved connections (administrators)** lists NetworkManager's Ethernet and Wi-Fi
connection profiles: **Add connection**, **Edit** (name, port, mode, addresses, gateway, DNS,
default route, connect automatically, IPv6), **Use** on a port, **Turn off** and delete.
Using, changing or turning off a connection on a port people come in through goes
through the same warning and Keep/undo. A connection that a port people come in through
is using can't be deleted; switch the port to another one first. A new connection set
to connect automatically starts right away on a port that has nothing else running;
with **Any port** that can be any free port, and a static IP starts even without a cable.
The Add connection form starts with Default route and Connect automatically off. A DHCP
client connection can only be used on a port with a cable plugged in.

**Find BMCs** pings every address on the port's subnet for IPMI (UDP 623) and can fill in
a new connection. Needs NetworkManager.

Settings are tied to the adapter's MAC address, not the port name, so they stay with a
USB Ethernet adapter whichever USB port it's in, and two adapters can't swap settings
if their names (`eth1`, `eth2`) change after a reboot. Each one is an nmcli profile
named `webconsole-<MAC>`.

#### Debian: hand all ports to NetworkManager

A minimal Debian install configures its ports with ifupdown in `/etc/network/interfaces`,
and NetworkManager leaves those alone. To let the page manage them all, with a screen
and keyboard on the box (not over the network you're changing):

```
sudo apt install network-manager
sudo mv /etc/network/interfaces /etc/network/interfaces.bak
sudo reboot
```

* Also check `/etc/network/interfaces.d/` for leftover port entries.
* Reboot instead of restarting services, so the old `dhclient` / `wpa_supplicant` that
  ifupdown started don't keep running alongside NetworkManager.
* Wired ports get NetworkManager's automatic *Wired connection* (DHCP). Wi-Fi needs a
  NetworkManager connection of its own: `sudo nmcli device wifi connect <SSID> --ask`,
  `nmtui`, or **Saved connections** on the page once you can reach it.
* If the installer set up Wi-Fi, the backup holds its password in plain text; keep it
  readable by root only (`mv` keeps the original permissions) or delete it once
  everything works.

**dnsmasq:** DHCP server mode is NetworkManager's "shared" mode, which starts its own
private dnsmasq on that one port. The installer adds the dnsmasq program for this
(`dnsmasq-base` on Debian, `dnsmasq` on AlmaLinux) but doesn't enable the standalone
`dnsmasq` service. If you already run that service and it listens on all interfaces,
NetworkManager's copy can't start; set `bind-interfaces` with an `interface=` line in
`/etc/dnsmasq.conf`, or disable the service. If you install NetworkManager after
webconsole, run `install.sh` again so it adds dnsmasq.

### Scanner

The **Scanner** page (header link, or **Scanner** next to a port's addresses on the
Network Connections page) finds what's on one subnet. Pick a port's subnet, or choose "Other" and type
subnets, ranges or addresses separated by commas (`192.168.0.0/24`,
`10.0.0.10-10.0.0.50`, `10.0.0.10-50` for the last number, `192.168.1.252`), and press
**Scan**. It runs once, only when you press it; nothing scans in the background.

**Saved scans** keep a name, what to scan and notes (e.g. which port to plug into), like
saved connections: **Save…** next to Scan, or **New saved scan**, then **Scan** on the
saved one runs it. They're shared by everyone; console users can't edit or delete the
ones an admin saved.

For every address it checks TCP 22, 23, 80, 443, 2200, 3389, 5900, 8080 and 8443, and
sends three UDP probes: an IPMI ping (623), a DHCPINFORM that only DHCP servers answer
(67), and a NetBIOS name query (137). Then it reads the MACs the box learned, looks up
each MAC's vendor, and adds host names from reverse DNS and DHCP leases. A host shows
up if it answered anything, even a refusal. No root or nmap is needed. A /24 takes
about 10 seconds.

Each host gets buttons for what answered: **SSH** (22, or 2200 for IBM), **Telnet**,
**IPMI SOL** (they ask for a user name and open a terminal; the password is asked in
the terminal), **Web** (opens the device's web page, directly or through the box, see above),
**Save...** (opens the New connection form filled in) and **Re-check**, which
probes just that host again. The web port numbers in the Open ports column do the same
as **Web** for that port.

Limits, so a scan stays polite:

* Up to 1022 addresses (a /22), at about 400 connection attempts a second, and one
  scan at a time for the whole box.
* Console users can scan only the subnets of spare ports. Anything else counts as the
  LAN: only admins can scan it, after a warning, because a sweep can set off an
  intrusion detection system that blocks the box or shuts its switch port. Tell the
  network team before scanning a LAN you don't own.

Vendor names come from the IEEE list (`ieee-data` on Debian, `hwdata` on AlmaLinux,
added by `install.sh`), with a short built-in list as a fallback.

### Tools

The **Tools** page (header link) runs a few checks from the box, so they show what the
box can reach rather than your laptop:

* **Ping** (1 to 20 pings) and **Traceroute** (up to 30 hops, numbers only unless you
  tick **Look up names**), with the output shown as it arrives and a **Stop** button.
  Traceroute uses `traceroute` if installed, else `tracepath`.
* **Is a TCP port open?**: open, closed (the host refused), or no answer within 3
  seconds (filtered or nothing there), plus the first thing the service said, if it
  speaks first (SSH and telnet do).
* **Web page through this box** (see above).

`?host=10.0.0.5&port=22` in the address fills in the forms. `install.sh` adds
`traceroute`, and allows unprivileged ping where the system doesn't already.

### File share (firmware, configs, switch recovery)

The **File share** page (header link) keeps firmware images and config files on the box.
Upload them from your laptop with **Upload files…** or by dragging them onto the list.
File names keep letters, digits and `. _ - + @`; anything else becomes `_`.

**Serving to devices.** Tick the ways devices may use (TFTP, HTTP, FTP, SFTP / SCP,
NFS) and press **Turn on**. Serving is always off after the box starts, and turns
itself off when the person who turned it on logs out or their login times out. Then
new logins and transfers are refused, transfers already running are allowed to finish
(for up to 30 minutes), and serving stops; anyone can press **Keep it on** (it then
follows their login) or **Turn off now**. Turning off by hand cuts running transfers
off, and a partly uploaded file is deleted, never kept half-written. A shutdown or
reboot (including the power button) never waits for transfers: they are cut off at
once. Uploads are written to a temporary name (and serial receives to a hidden folder)
until they're complete, and whatever an unfinished one left behind, even after a power
cut, is deleted when the service starts. NFS writes go straight to the file, so an NFS
copy cut off by a power loss can leave a short file. While it's on:

* **TFTP** answers on UDP 69: `copy tftp://<box>/<file> flash:`. Large files work (block
  number rollover, `blksize` and `tsize` are supported).
* **HTTP** serves `http://<box>/dl/<file>` without a login or HTTPS, for devices that
  can't handle a self-signed certificate: `copy http://<box>/dl/<file> flash:`.
* **FTP** on TCP 21 takes any user name and password: `copy ftp://anonymous:x@<box>/<file> flash:`.
  Passive mode uses TCP 50100-50119; active mode (PORT) works too. No TLS.
* **SFTP / SCP** is a small SSH server of its own on TCP 2222 (the box's sshd keeps
  port 22 and its real accounts). Any user name and password log in and only see the
  share: `scp -P 2222 any@<box>:<file> .`. Old SCP clients and old key exchanges,
  ciphers and `ssh-rsa` host keys are accepted. Needs the `asyncssh` Python package,
  which install.sh adds.
* **NFS** exports the share folder (`mount -t nfs <box>:/var/lib/webconsole/share /mnt`),
  read-only unless device uploads are on, with every client mapped to the webconsole
  user. It uses the system's NFS server (nfs-utils / nfs-kernel-server, installed but
  only running while NFS serving is on). The firewall opens NFSv4 (TCP 2049); NFSv3
  clients also need rpcbind and mountd.
* Tick **Let devices upload files** to accept uploads such as
  `copy running-config tftp://<box>/sw1.cfg`. Uploads only create new files; a name
  that exists already is refused, and devices can't delete or rename files.

The page lists the box's addresses (use the one on the device's network), shows how
each way is doing, has buttons that copy each file's TFTP, HTTP and FTP address, and
shows recent transfers with progress.

**Over the serial line.** On a serial terminal, **Transfer** sends a file from the share
to the device, or receives one into the share, with XMODEM (128-byte, CRC), XMODEM-1K,
YMODEM or ZMODEM (via `lrzsz`). Start the receive on the device first (Cisco ROMMON:
`xmodem -c -s 115200 flash:image.bin`; IOS: `copy xmodem: flash:`), then press **Send to
device**. The terminal is paused while a transfer runs and shows progress, with
**Cancel**. You can upload a file from your laptop right from the menu. YMODEM and
ZMODEM carry the file name; for XMODEM you name the received file. XMODEM pads the
last block, so a file received with XMODEM can be up to 1 KB longer than the original.

At 9600 baud XMODEM moves about 1 KB a second (a 16 MB IOS image takes hours), so raise
the device's console speed first if it can (ROMMON `xmodem -s 115200`, then set the
terminal to match), or use TFTP when the device has a working network port.

### System page

Admins can **Check for updates**, **Install updates**, **Update & reboot**, **Update &
shut down**, **Reboot** and **Shut down**, and watch the update log live. Each button
starts a fixed systemd unit allowed by a polkit rule, so the web service itself never
runs as root.

**Install updates** and the update-and-reboot/shut-down buttons also update webconsole
when a new version is out, and **Check for updates** checks it too. When an admin
opens a page, the box checks for a new webconsole version at most once a day (one
`git fetch`). If there is one, admins see **Update available** in the header. Untick
**Check for new versions automatically** to stop that; the buttons still work.

**Power button** (and **Reboot key**, on keyboards and boxes that have one and systemd
247+) sets what the box does when it's pressed: shut down, reboot, suspend or do
nothing. It's written to `/etc/systemd/logind.conf.d/50-webconsole.conf`, which wins
over `/etc/systemd/logind.conf` (the folder is created if it's missing), and logind
picks it up at once. Holding the power button for several seconds still forces the box
off, and most PCs' reset button resets the hardware directly, so it can't be changed.

**System Default** returns webconsole to a fresh install: it deletes saved console
connections, snippets, auto-replies, scans and saved scans, the file share's files, the
box's SSH keys, NetworkManager's Ethernet and Wi-Fi connection profiles, console users
(accounts made on the System page are deleted; other accounts only leave the group)
and the logs, then reboots. NetworkManager makes its automatic "Wired connection"
profiles again at boot. The uplink's profile stays unless you tick **Also delete the
uplink's connection profile** (a static address or Wi-Fi uplink is then gone, so have a
local keyboard and screen handy). **Also reset settings** puts `webconsole.env` back to
the defaults (keeping the backend port) and removes port labels, this site's presets
and the power button setting. Administrator accounts, the HTTPS certificate and
webconsole itself stay. It asks for your own password. Installs from before 0.7.20
need `sudo ./install.sh` once (for the polkit rule) before the power button and System
Default work.

**Update webconsole** updates the app itself from the git clone you installed from
(its path is kept in `/etc/webconsole/source.conf`). It runs `git pull --ff-only` as the
clone's owner, then `install.sh` as root, and the page reloads when the new version is
up. **Check for new version** fetches and lists the new changes first. If the clone has
local edits, it's left alone and the log says so. Open consoles drop for a few seconds
while the service restarts. Installs older than 0.4.17 need one manual
`git pull && sudo ./install.sh` before these buttons work.

## Raspberry Pi

Flash Raspberry Pi OS Lite (64-bit) with Raspberry Pi Imager (set a user and turn on
SSH), then install as above. That user can log in as an admin.

* The Pi has one Ethernet port: for the Network Connections page use Wi-Fi as the uplink or
  add a USB Ethernet adapter.
* After **Shut down**, a Pi 5 restarts from its power button; older Pis need a replug.
* The GPIO UART is 3.3 V, not RS-232: RS-232 gear needs a MAX3232 board in between. To
  use it, enable the serial hardware in `raspi-config` (no login shell). When it's
  `ttyS0` it shows up on its own; if it doesn't, add `/dev/serial0` to
  `WEBCONSOLE_PORT_GLOBS`.

## Security

Anyone who can log in can halt servers and reconfigure switches, so treat access like
any console server.

* Use HTTPS (HTTP redirects to it). Import the box's CA on your laptops, or replace
  `/etc/webconsole/tls/webconsole.crt` and `.key` with a certificate from your own CA, to
  avoid the browser warning (see [Certificate](#certificate)).
* `/etc/webconsole/tls/webconsole-ca.key` can sign certificates any browser that trusts
  the box's CA accepts; it's readable by root only, and the CA is limited to signing
  server certificates directly (`pathlen:0`).
* The backend listens on 127.0.0.1 only; keep it that way.
* Limit who can reach the box with your firewall, e.g. firewalld rich rules or
  `$HTTP["remoteip"]` in the lighttpd config.
* Session logs in `/var/log/webconsole` can contain anything typed or shown on a
  console. Disable `WEBCONSOLE_LOG_DIR` if that matters.
* SSH and IPMI connections are made from the box, so a login reaches whatever the box
  can reach. The same goes for device web pages through the box, the Tools page and
  quick connect.
* Saved passwords (BMC, SSH, telnet) and the box's SSH private keys
  (`/var/lib/webconsole/ssh-keys`) are readable only by the service. A saved password
  is used only for the person who saved it unless they share it; shared passwords and
  the box's keys can be used by anyone who can log in to open those connections, but
  can't be read.
* Device web pages run on their own ports (8101-8108), so a device's pages can't read
  webconsole's pages or its login cookie (which is HttpOnly and never sent to devices).
  Every request on those ports needs a webconsole login. The box doesn't check device
  certificates.
* While file serving is on, anyone who can reach the box can download the share's files
  by TFTP, HTTP, FTP, SFTP/SCP or NFS (and upload new ones if that's ticked), with no
  real login: FTP and SFTP take any user name and password. Keep secrets out of the
  share; serving turns off when you log out. The service gets `CAP_NET_BIND_SERVICE`
  only to listen on UDP 69 and TCP 21. NFS is exported by the root helper
  (`webconsole-system@nfs-ro`, `nfs-rw`, `nfs-off`), which polkit lets the service start.
* The SSH file browser reuses a terminal's login through a private socket in
  `/var/lib/webconsole/mux` with a random name per terminal, and only the person in
  control of that terminal can use it. Uploads, downloads, saves, renames and deletes
  are logged.

## Troubleshooting

| Symptom | Check |
|---|---|
| No ports listed | `ls -l /dev/serial/by-id/`, `dmesg \| tail` after plugging in |
| "cannot open /dev/ttyUSB0: Permission denied" | `ls -l /dev/ttyUSB0` should show group `dialout`; if not, another udev rule changed it: re-run `install.sh` (0.4.10+). Otherwise `sudo systemctl restart webconsole` |
| "in use by another program" | `fuser -v /dev/ttyUSB0`; ModemManager may be probing it (`systemctl disable --now ModemManager`) |
| Terminal says "connection lost" | `journalctl -u webconsole -e`; on AlmaLinux `getsebool httpd_can_network_connect` should be `on` |
| Garbage characters | Baud/parity mismatch. Try 9600 8N1, then 115200 8N1 |
| BREAK does nothing | Try 1 s or 2 s; some cheap adapters can't send BREAK |
| IPMI: "Unable to establish IPMI v2 / RMCP+ session" | Wrong user/password, try cipher suite 3 or 17, or IPMI over LAN is off on the BMC |
| IPMI: "SOL payload already active" | Power > Clear stuck SOL session |
| "login service unavailable" | `systemctl status webconsole-auth.socket`; rerun `install.sh` |
| "not in a group allowed to log in" | `sudo usermod -aG webconsole-users <name>` |
| Right password refused | Locked after failed tries: `faillock --user <name> --reset` |
| System buttons refused | polkit rule missing; rerun `install.sh`, then `systemctl restart polkit` |
| Network Connections page is read-only | NetworkManager isn't installed |
| Device gets a TFTP timeout | Serving is off on the File share page (it turns off when whoever turned it on logs out), the device uses an address on another network, or a firewall blocks UDP 69 (install.sh opens it in firewalld and UFW) |
| Transfer says `sx` isn't installed | Run `install.sh` again (it adds `lrzsz`) |
| Device web page: "This site can't be reached" on :8101 | A firewall between you and the box blocks 8101-8108, or on AlmaLinux SELinux needs `semanage` (install `policycoreutils-python-utils`, rerun `install.sh`) |
| Device web page shows "The device didn't answer" | The box can't reach it: check with **Is a TCP port open?** on the Tools page |
| Ping says "Operation not permitted" | Rerun `install.sh` (it allows unprivileged ping), or `sysctl net.ipv4.ping_group_range` |
| Saved SSH password isn't typed | It's typed once, in the first 90 seconds, at a `user@host's password:` or `Password:` prompt. Keyboard-interactive prompts with other wording aren't recognised |
| DHCP server mode fails to start | `journalctl -u NetworkManager -e`; a standalone dnsmasq service may hold port 53/67 (see dnsmasq above) |

Logs: `journalctl -u webconsole -f` and `/var/log/lighttpd/error.log`.

## Development

```bash
python3 -m venv venv && venv/bin/pip install -r requirements.txt
WEBCONSOLE_AUTH=none WEBCONSOLE_LOG_DIR= venv/bin/python -m webconsole --host 0.0.0.0 --port 8080
# open http://localhost:8080/ (no login in this mode)

venv/bin/python tests/smoke_test.py      # end-to-end test, needs socat
```

The only runtime dependency beyond the Python standard library is `aiohttp`.

## License

MIT. xterm.js is MIT licensed (see `static/vendor/xterm/LICENSE`).
