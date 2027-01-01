#!/bin/bash
# Install webconsole on Debian 11+/Ubuntu 22.04+/Raspberry Pi OS or AlmaLinux/Rocky/RHEL 8+.
# Run from the repository directory:  sudo ./install.sh
# Safe to re-run for upgrades; it keeps your users, certificate and settings.
# Checks the box first and stops before changing anything if it finds a
# conflict (another web server, an existing lighttpd site, ...); --force overrides.
set -euo pipefail

PREFIX=/opt/webconsole
ETC=/etc/webconsole
SRC=$(cd "$(dirname "$0")" && pwd)

FORCE=0
for a in "$@"; do
    case "$a" in
        --force) FORCE=1 ;;
        -h|--help) echo "Usage: sudo $0 [--force]"
                   echo "  --force  install even if the pre-flight checks find a problem"; exit 0 ;;
        *) echo "Unknown option: $a (try --help)"; exit 1 ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo $0)"; exit 1; }
. /etc/os-release
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

PI_MODEL=
if [ -r /proc/device-tree/model ] && grep -qa "Raspberry Pi" /proc/device-tree/model; then
    PI_MODEL=$(tr -d '\0' < /proc/device-tree/model)
fi
echo "Installing on ${PRETTY_NAME:-$ID} ($(uname -m))${PI_MODEL:+, $PI_MODEL}"

# ---------------------------------------------------------------- pre-flight checks
# Nothing has been changed yet. Problems that would break this box or another
# service stop the install (override with --force); others are warnings.
say "Checking this box"
PROBLEMS=0
problem() { echo "  PROBLEM: $*"; PROBLEMS=$((PROBLEMS + 1)); }
warn() { echo "  warning: $*"; }
svc_on() { systemctl is-enabled "$1" >/dev/null 2>&1 || systemctl is-active "$1" >/dev/null 2>&1; }
# Name of the program listening on a TCP port ("?" if it can't be told), or empty.
listener() {
    command -v ss >/dev/null || return 0
    local out name
    out=$(ss -ltnpH "sport = :$1" 2>/dev/null || true)
    [ -n "$out" ] || return 0
    name=$(printf '%s\n' "$out" | grep -o 'users:(("[^"]*"' | head -1 | cut -d'"' -f2 || true)
    echo "${name:-?}"
}

# Supported systems
VMAJ=${VERSION_ID%%.*}
case " ${ID:-} ${ID_LIKE:-} " in
    *" ubuntu "*)  [ "${ID}" != ubuntu ] || [ "${VMAJ:-0}" -ge 22 ] || problem "Ubuntu ${VERSION_ID} is too old (need 22.04 or newer)" ;;
    *" debian "*|*" raspbian "*) [ "${VMAJ:-99}" -ge 11 ] || problem "${PRETTY_NAME} is too old (need Debian 11 or newer)" ;;
    *" rhel "*|*" fedora "*|*" centos "*) [ "${ID}" = fedora ] || [ "${VMAJ:-0}" -ge 8 ] || problem "${PRETTY_NAME} is too old (need version 8 or newer)" ;;
    *) problem "${PRETTY_NAME:-this system} is not a supported distribution (Debian, Ubuntu, Raspberry Pi OS, AlmaLinux/Rocky/RHEL)" ;;
esac
[ -d /run/systemd/system ] || problem "systemd is not running (containers and WSL without systemd are not supported)"

# Other web servers would fight lighttpd for ports 80 and 443
for ws in apache2 httpd nginx caddy; do
    if svc_on "$ws"; then problem "$ws is installed and enabled; it uses ports 80/443 too. Stop and disable it, or use a dedicated box"; fi
done
for port in 80 443; do
    who=$(listener "$port")
    if [ "$who" = "?" ] && svc_on lighttpd; then who=lighttpd; fi
    if [ -n "$who" ] && [ "$who" != lighttpd ]; then
        problem "port $port is already used by another program ($who)"
    fi
done

# An existing lighttpd that serves other sites would be taken over
OURS=
[ -f /etc/lighttpd/conf-available/50-webconsole.conf ] || [ -f /etc/lighttpd/conf.d/webconsole.conf ] && OURS=1
if [ -z "$OURS" ] && command -v lighttpd >/dev/null && svc_on lighttpd; then
    problem "lighttpd is already installed and running here. webconsole takes over its ports 80/443 and document root, which would replace any site it serves. Use a dedicated box, or --force if lighttpd serves nothing else"
fi

# The service account
if id webconsole >/dev/null 2>&1 && [ "$(id -u webconsole)" -ge 1000 ]; then
    problem "a regular user account named 'webconsole' already exists; the installer needs that name for its service account"
fi

# Backend port (127.0.0.1 only). Keep the configured one; on a first install
# move off 8080 if something else already uses it.
BACKEND_PORT=$(sed -n 's/^WEBCONSOLE_PORT=\([0-9]*\).*/\1/p' /etc/webconsole/webconsole.env 2>/dev/null | tail -1 || true)
BACKEND_PORT=${BACKEND_PORT:-8080}
who=$(listener "$BACKEND_PORT")
if [ -n "$who" ] && ! systemctl is-active webconsole >/dev/null 2>&1; then
    for p in $(seq 8081 8099); do
        if [ -z "$(listener "$p")" ]; then
            warn "port $BACKEND_PORT is used by another program ($who); the backend will use 127.0.0.1:$p instead"
            BACKEND_PORT=$p; break
        fi
    done
fi

# Things that commonly grab USB serial adapters (not fatal)
if command -v brltty >/dev/null || dpkg -s brltty >/dev/null 2>&1; then
    warn "brltty (braille display support) is installed and can claim CH340/FTDI adapters so they never show up. Remove the brltty package unless you use a braille display"
fi
if svc_on ModemManager; then
    warn "ModemManager is running and may probe /dev/ttyACM* ports. If a port is 'in use by another program': systemctl disable --now ModemManager"
fi
if svc_on dnsmasq; then
    warn "the standalone dnsmasq service is enabled. If it listens on all interfaces, the Network Connections page's DHCP server mode can't start; see 'dnsmasq' in the README"
fi
if systemctl list-units --plain --no-legend 'serial-getty@tty[UA]*' 2>/dev/null | grep -q .; then
    warn "a login prompt (serial-getty) is running on a USB serial port: $(systemctl list-units --plain --no-legend 'serial-getty@tty[UA]*' | awk '{print $1}' | xargs)"
fi

if [ "$PROBLEMS" -gt 0 ]; then
    if [ "$FORCE" = 1 ]; then
        echo "  Continuing anyway (--force)."
    else
        echo
        echo "Stopped before changing anything: $PROBLEMS problem(s) above."
        echo "Fix them and run the installer again, or use --force if you are sure."
        exit 1
    fi
else
    echo "  OK"
fi

# ---------------------------------------------------------------- packages
say "Installing packages"
if command -v apt-get >/dev/null; then
    FAMILY=debian
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    apt-get install -y -q lighttpd python3 python3-venv openssl
    # Network consoles: IPMI SOL, SSH, telnet; ip(8) for the Network Connections page
    # (ipmitool only talks to BMCs over the network here; its recommended
    # openipmi service is for a BMC inside this box and fails on boxes without one)
    apt-get install -y -q --no-install-recommends ipmitool
    apt-get install -y -q openssh-client iproute2
    # XMODEM/YMODEM/ZMODEM for sending firmware over serial lines
    apt-get install -y -q lrzsz || true
    # MAC address vendor names for the scanner
    apt-get install -y -q ieee-data || true
    # ping and traceroute for the Tools page
    apt-get install -y -q iputils-ping traceroute || true
    # NFS for the file share. The package starts its server; it is stopped
    # again below and only runs while NFS serving is on in the page.
    if ! dpkg -s nfs-kernel-server >/dev/null 2>&1; then
        apt-get install -y -q nfs-kernel-server && NFS_NEW=1 || true
    fi
    # avahi: reach the box as <hostname>.local on any network it joins
    apt-get install -y -q avahi-daemon || true
    apt-get install -y -q telnet 2>/dev/null || apt-get install -y -q inetutils-telnet || true
    # NetworkManager's DHCP-server ("shared") mode needs dnsmasq's binary only
    if command -v nmcli >/dev/null; then apt-get install -y -q dnsmasq-base || true; fi
    # Debian 11+ ships mod_openssl as a separate package
    apt-get install -y -q lighttpd-mod-openssl 2>/dev/null || true
    LIGHTTPD_USER=www-data
elif command -v dnf >/dev/null; then
    FAMILY=rhel
    if ! rpm -q epel-release >/dev/null 2>&1; then
        dnf install -y epel-release
    fi
    dnf install -y lighttpd python3 openssl
    # AlmaLinux 8's default python3 is 3.6, too old for current aiohttp.
    # Pull in a newer side-by-side Python from AppStream (does not replace python3).
    if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
        dnf install -y python3.12 || dnf install -y python3.11 || dnf install -y python39
    fi
    # EL packages use an underscore; lighttpd-filesystem owns /var/log/lighttpd
    dnf install -y lighttpd-mod_openssl lighttpd-filesystem
    dnf install -y ipmitool openssh-clients telnet iproute
    dnf install -y lrzsz || true
    dnf install -y hwdata || true
    dnf install -y iputils traceroute || true
    # NFS for the file share (only runs while NFS serving is on in the page)
    dnf install -y nfs-utils || true
    # avahi: reach the box as <hostname>.local on any network it joins
    dnf install -y avahi || true
    # NetworkManager's DHCP-server ("shared") mode runs dnsmasq; the package
    # does not enable the standalone dnsmasq service.
    if command -v nmcli >/dev/null; then dnf install -y dnsmasq || true; fi
    dnf install -y policycoreutils-python-utils 2>/dev/null || true
    LIGHTTPD_USER=lighttpd
else
    echo "Unsupported distribution: need apt-get or dnf"; exit 1
fi

# ---------------------------------------------------------------- service user
say "Creating service user 'webconsole'"
getent group dialout >/dev/null || groupadd -r dialout
if ! id webconsole >/dev/null 2>&1; then
    useradd --system --home-dir "$PREFIX" --no-create-home --shell /usr/sbin/nologin \
            --groups dialout webconsole
else
    usermod -a -G dialout webconsole
fi

# ---------------------------------------------------------------- application
say "Installing application to $PREFIX"
mkdir -p "$PREFIX"
rm -rf "$PREFIX/webconsole" "$PREFIX/static"
cp -r "$SRC/webconsole" "$SRC/static" "$PREFIX/"
cp "$SRC/requirements.txt" "$SRC/README.md" "$PREFIX/"
find "$PREFIX/webconsole" -name '__pycache__' -prune -exec rm -rf {} +
# Remember where this was installed from, so the System page can update it.
mkdir -p "$ETC"
echo "SRC=$SRC" > "$ETC/source.conf"
git -c safe.directory="$SRC" -C "$SRC" rev-parse HEAD > "$PREFIX/INSTALLED" 2>/dev/null || rm -f "$PREFIX/INSTALLED"
# Pick the newest Python >= 3.8 on the box.
PY=
for c in python3.13 python3.12 python3.11 python3.10 python3.9 python3.8 python3; do
    if command -v "$c" >/dev/null && "$c" -c 'import sys; sys.exit(sys.version_info < (3, 8))' 2>/dev/null; then
        PY=$(command -v "$c"); break
    fi
done
[ -n "$PY" ] || { echo "Need Python 3.8 or newer (found: $(python3 -V 2>&1))"; exit 1; }
echo "Using $PY ($("$PY" -V 2>&1))"
# Rebuild the venv if it is missing or was made with an older/different Python.
if [ ! -x "$PREFIX/venv/bin/python" ] || \
   [ "$("$PREFIX/venv/bin/python" -V 2>&1)" != "$("$PY" -V 2>&1)" ]; then
    rm -rf "$PREFIX/venv"
    "$PY" -m venv "$PREFIX/venv"
fi
# Old bundled pip can't install prebuilt wheels and falls back to compiling.
"$PREFIX/venv/bin/python" -m pip install -q --upgrade pip || true
# PyPI has ready-made aiohttp packages for x86-64, 64-bit ARM and 32-bit ARMv7
# (Pi 2 and newer); Raspberry Pi OS also points pip at piwheels.org.
if ! "$PREFIX/venv/bin/python" -m pip install -q --upgrade --prefer-binary -r "$PREFIX/requirements.txt"; then
    if [ "$FAMILY" = debian ] && apt-get install -y -q python3-aiohttp; then
        # Fall back to the distro's aiohttp (e.g. Pi Zero/Pi 1, or no PyPI access)
        echo "pip failed; using the distribution's python3-aiohttp instead."
        rm -rf "$PREFIX/venv"
        /usr/bin/python3 -m venv --system-site-packages "$PREFIX/venv"
        "$PREFIX/venv/bin/python" -c 'import aiohttp' || exit 1
    else
        echo "pip could not install aiohttp. Check internet/proxy access to pypi.org and"
        echo "files.pythonhosted.org (pip honours https_proxy=http://proxy:port)."
        exit 1
    fi
fi
# SFTP/SCP for the file share. Optional: without it the page says SFTP isn't
# available and everything else works.
"$PREFIX/venv/bin/python" -m pip install -q --upgrade --prefer-binary asyncssh || \
    echo "  warning: pip could not install asyncssh, so the file share can't offer SFTP/SCP."
chown -R root:root "$PREFIX"
chmod -R a+rX "$PREFIX"
# Root-owned helpers: update/reboot/shutdown runner (started via systemd).
install -d -m 0755 /usr/local/libexec
install -m 0755 "$SRC/bin/webconsole-system" /usr/local/libexec/webconsole-system
# Retired in 0.4.0 (logins now use Linux accounts).
rm -f /usr/local/sbin/webconsole-passwd

# ---------------------------------------------------------------- config
say "Writing configuration to $ETC"
mkdir -p "$ETC/tls"
[ -f "$ETC/webconsole.env" ] || install -m 0644 "$SRC/deploy/etc/webconsole.env" "$ETC/webconsole.env"
[ -f "$ETC/aliases.json" ] || echo '{}' > "$ETC/aliases.json"
install -m 0644 "$SRC/deploy/etc/aliases.json.example" "$ETC/aliases.json.example"
if [ -f "$ETC/htpasswd" ]; then
    mv -f "$ETC/htpasswd" "$ETC/htpasswd.retired"   # basic auth is gone since 0.4.0
fi
sed -i "s/^WEBCONSOLE_PORT=.*/WEBCONSOLE_PORT=$BACKEND_PORT/" "$ETC/webconsole.env"
# 0.7.12: built-in ports that really exist are listed too; only an unchanged
# old default is updated.
sed -i 's|^WEBCONSOLE_PORT_GLOBS="/dev/ttyUSB\* /dev/ttyACM\*"$|WEBCONSOLE_PORT_GLOBS="/dev/ttyUSB* /dev/ttyACM* /dev/ttyS*"|' "$ETC/webconsole.env"
# Settings added in 0.4.0, appended to an existing env file.
grep -q '^WEBCONSOLE_AUTH=' "$ETC/webconsole.env" || \
    sed -n '/^# ---- Logins/,$p' "$SRC/deploy/etc/webconsole.env" >> "$ETC/webconsole.env"

# ---------------------------------------------------------------- logins (PAM)
say "Setting up logins with local Linux accounts"
getent group webconsole-users >/dev/null || groupadd --system webconsole-users
install -m 0644 "$SRC/deploy/pam/webconsole.$FAMILY" /etc/pam.d/webconsole
install -m 0644 "$SRC/deploy/systemd/webconsole-auth.socket" /etc/systemd/system/webconsole-auth.socket
install -m 0644 "$SRC/deploy/systemd/webconsole-auth@.service" /etc/systemd/system/webconsole-auth@.service
install -m 0644 "$SRC/deploy/systemd/webconsole-users.socket" /etc/systemd/system/webconsole-users.socket
install -m 0644 "$SRC/deploy/systemd/webconsole-users@.service" /etc/systemd/system/webconsole-users@.service
install -m 0644 "$SRC/deploy/systemd/webconsole-system@.service" /etc/systemd/system/webconsole-system@.service
mkdir -p /var/log/webconsole
# Let the service user start exactly these units (update / reboot / shut down).
if [ -d /etc/polkit-1/rules.d ] || [ -d /usr/share/polkit-1/rules.d ]; then
    mkdir -p /etc/polkit-1/rules.d
    install -m 0644 "$SRC/deploy/polkit/50-webconsole-system.rules" /etc/polkit-1/rules.d/
else
    echo "polkit rules.d not found (old polkit): the System page buttons will be refused."
fi

# TLS: a small certificate authority of this box's own signs the page's
# certificate. Browsers that trust the CA (Firefox on the box itself, below;
# laptops that import webconsole-ca.crt) open the page without a warning.
# Replace webconsole.crt/.key with your own CA's certificate any time; a
# certificate that isn't ours is never touched.
CA_CRT="$ETC/tls/webconsole-ca.crt"
CA_KEY="$ETC/tls/webconsole-ca.key"
HAVE_FIREFOX=
command -v firefox-esr >/dev/null 2>&1 || command -v firefox >/dev/null 2>&1 && HAVE_FIREFOX=1
make_cert() {
    FQDN=$(hostname -f 2>/dev/null || hostname)
    SAN="DNS:$FQDN,DNS:$(hostname -s),DNS:$(hostname -s).local,DNS:localhost,IP:127.0.0.1"
    for ip in $(hostname -I 2>/dev/null); do SAN="$SAN,IP:$ip"; done
    if [ ! -f "$CA_CRT" ] || [ ! -f "$CA_KEY" ]; then
        openssl req -x509 -newkey rsa:2048 -nodes -days 7300 -sha256 \
            -subj "/CN=webconsole CA $(hostname -s)" \
            -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
            -addext "keyUsage=critical,keyCertSign,cRLSign" \
            -keyout "$CA_KEY" -out "$CA_CRT" 2>/dev/null
        chmod 0600 "$CA_KEY"
        chmod 0644 "$CA_CRT"
    fi
    tmp=$(mktemp -d)
    printf 'subjectAltName=%s\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\n' "$SAN" > "$tmp/ext"
    openssl req -new -newkey rsa:2048 -nodes -subj "/CN=$FQDN" \
        -keyout "$tmp/key" -out "$tmp/csr" 2>/dev/null
    openssl x509 -req -in "$tmp/csr" -CA "$CA_CRT" -CAkey "$CA_KEY" -set_serial "0x$(openssl rand -hex 8)" \
        -days 3650 -sha256 -extfile "$tmp/ext" -out "$tmp/crt" 2>/dev/null
    install -m 0640 "$tmp/key" "$ETC/tls/webconsole.key"
    install -m 0644 "$tmp/crt" "$ETC/tls/webconsole.crt"
    rm -rf "$tmp"
}
ours_ca() { [ -f "$CA_CRT" ] && openssl verify -CAfile "$CA_CRT" "$ETC/tls/webconsole.crt" >/dev/null 2>&1; }
self_signed() {
    [ "$(openssl x509 -in "$ETC/tls/webconsole.crt" -noout -issuer 2>/dev/null | sed 's/^issuer=//')" = \
      "$(openssl x509 -in "$ETC/tls/webconsole.crt" -noout -subject 2>/dev/null | sed 's/^subject=//')" ]
}
if [ ! -f "$ETC/tls/webconsole.crt" ]; then
    say "Creating the TLS certificate (signed by this box's own CA; replace with your own CA's later)"
    make_cert
elif [ -n "$HAVE_FIREFOX" ] && self_signed && ! ours_ca; then
    # Made by an older install. Firefox on the box can only be told to trust a
    # CA, so re-issue it under one. Laptops that accepted the old certificate
    # warn once more.
    say "Re-issuing the self-signed TLS certificate under this box's own CA (for Firefox on this box)"
    cp -p "$ETC/tls/webconsole.crt" "$ETC/tls/webconsole.crt.old"
    cp -p "$ETC/tls/webconsole.key" "$ETC/tls/webconsole.key.old"
    make_cert
fi
chown "root:$LIGHTTPD_USER" "$ETC/tls/webconsole.key"
chmod 0640 "$ETC/tls/webconsole.key"

# Firefox on the box itself (a desktop as a local fallback): trust this box's
# CA and open the page on start. Merged into any policies.json already there.
if [ -n "$HAVE_FIREFOX" ] && ours_ca; then
    say "Setting up Firefox on this box to open https://localhost/ without a certificate warning"
    mkdir -p /etc/firefox/policies
    python3 - "$CA_CRT" <<'EOF'
import json, os, sys
path = "/etc/firefox/policies/policies.json"
try:
    with open(path) as f:
        doc = json.load(f)
except (OSError, ValueError):
    doc = {}
pol = doc.setdefault("policies", {})
certs = pol.setdefault("Certificates", {}).setdefault("Install", [])
if sys.argv[1] not in certs:
    certs.append(sys.argv[1])
pol.setdefault("Homepage", {"URL": "https://localhost/", "StartPage": "homepage"})
tmp = path + ".tmp"
with open(tmp, "w") as f:
    json.dump(doc, f, indent=2)
    f.write("\n")
os.chmod(tmp, 0o644)
os.replace(tmp, path)
EOF
fi

# ---------------------------------------------------------------- lighttpd
say "Configuring lighttpd"
if [ "$FAMILY" = debian ]; then
    sed "s/\"port\" => 8080/\"port\" => $BACKEND_PORT/" "$SRC/deploy/lighttpd/webconsole.conf" > /etc/lighttpd/conf-available/50-webconsole.conf
    chmod 0644 /etc/lighttpd/conf-available/50-webconsole.conf
    lighty-enable-mod webconsole >/dev/null 2>&1 || true
    # The stock "unconfigured" page config would fight over the docroot
    lighty-disable-mod unconfigured >/dev/null 2>&1 || true
else
    mkdir -p /etc/lighttpd/conf.d
    sed "s/\"port\" => 8080/\"port\" => $BACKEND_PORT/" "$SRC/deploy/lighttpd/webconsole.conf" > /etc/lighttpd/conf.d/webconsole.conf
    chmod 0644 /etc/lighttpd/conf.d/webconsole.conf
    grep -q 'conf.d/webconsole.conf' /etc/lighttpd/lighttpd.conf || \
        echo 'include "/etc/lighttpd/conf.d/webconsole.conf"' >> /etc/lighttpd/lighttpd.conf
fi
# lighttpd refuses to start if its log directory is missing. Packages create it,
# but diskless/PXE images and tmpfs /var/log may not have it, so recreate it on
# every boot via tmpfiles.d.
mkdir -p /etc/tmpfiles.d
cat > /etc/tmpfiles.d/webconsole-lighttpd.conf <<TMPF
d /var/log/lighttpd   0750 $LIGHTTPD_USER $LIGHTTPD_USER -
d /var/cache/lighttpd 0750 $LIGHTTPD_USER $LIGHTTPD_USER -
TMPF
systemd-tmpfiles --create /etc/tmpfiles.d/webconsole-lighttpd.conf
command -v restorecon >/dev/null && restorecon -R /var/log/lighttpd /var/cache/lighttpd 2>/dev/null || true
lighttpd -tt -f /etc/lighttpd/lighttpd.conf

# ---------------------------------------------------------------- Network Connections helper
# Let the unprivileged service user manage NetworkManager connections (used
# only for the spare ports; the backend refuses to touch the default-route port).
if command -v nmcli >/dev/null; then
    say "Allowing the webconsole service to configure spare network ports"
    if [ -d /etc/polkit-1/rules.d ] || [ -d /usr/share/polkit-1/rules.d ]; then
        mkdir -p /etc/polkit-1/rules.d
        install -m 0644 "$SRC/deploy/polkit/50-webconsole-networkmanager.rules" /etc/polkit-1/rules.d/
    fi
    if [ -d /etc/polkit-1/localauthority ]; then   # older polkit (Debian 11)
        mkdir -p /etc/polkit-1/localauthority/50-local.d
        install -m 0644 "$SRC/deploy/polkit/50-webconsole-networkmanager.pkla" /etc/polkit-1/localauthority/50-local.d/
    fi
else
    echo "NetworkManager not found: the Network Connections page will be read-only."
fi

# ---------------------------------------------------------------- SELinux (RHEL family)
if command -v getenforce >/dev/null && [ "$(getenforce)" != "Disabled" ]; then
    say "Configuring SELinux"
    setsebool -P httpd_can_network_connect 1          # lighttpd -> backend on 127.0.0.1:8080
    if command -v semanage >/dev/null; then
        semanage fcontext -a -t httpd_sys_content_t "$PREFIX/static(/.*)?" 2>/dev/null || \
        semanage fcontext -m -t httpd_sys_content_t "$PREFIX/static(/.*)?"
        semanage fcontext -a -t httpd_config_t "$ETC(/.*)?" 2>/dev/null || \
        semanage fcontext -m -t httpd_config_t "$ETC(/.*)?"
        restorecon -R "$PREFIX/static" "$ETC"
        # lighttpd listens on 8101-8108 for device web pages through the box
        semanage port -a -t http_port_t -p tcp 8101-8108 2>/dev/null || \
            semanage port -m -t http_port_t -p tcp 8101-8108 2>/dev/null || true
    else
        chcon -R -t httpd_sys_content_t "$PREFIX/static"
        chcon -R -t httpd_config_t "$ETC"
    fi
fi
# Without SELinux's OK for ports 8101-8108 lighttpd wouldn't start at all, so
# leave the web page slots out of its config then (the rest works as before).
WEBPROXY_NOTE=
if command -v getenforce >/dev/null && [ "$(getenforce)" != "Disabled" ] &&
   ! { command -v semanage >/dev/null && semanage port -l 2>/dev/null | grep -E '^http_port_t' | grep -q '8101-8108'; }; then
    for f in /etc/lighttpd/conf.d/webconsole.conf /etc/lighttpd/conf-available/50-webconsole.conf; do
        [ -f "$f" ] && sed -i '/web page slots) ---- begin/,/through the box ---- end/d' "$f"
    done
    WEBPROXY_NOTE="Device web pages through the box are off: SELinux needs semanage (policycoreutils-python-utils) to allow ports 8101-8108. Install it and rerun install.sh."
    echo "  warning: $WEBPROXY_NOTE"
fi
# The Tools page's ping uses unprivileged ICMP sockets (the service has no
# raw-socket rights). systemd allows them for everyone by default; some older
# systems don't, so allow them here.
if [ "$(sysctl -n net.ipv4.ping_group_range 2>/dev/null | awk '{print $2}')" = "0" ]; then
    echo 'net.ipv4.ping_group_range = 0 2147483647' > /etc/sysctl.d/60-webconsole-ping.conf
    sysctl -q -p /etc/sysctl.d/60-webconsole-ping.conf 2>/dev/null || true
fi

# ---------------------------------------------------------------- firewall
# firewalld (AlmaLinux default) and UFW (common on Ubuntu/Debian) are opened
# for 80/443. A hand-written nftables/iptables ruleset is left alone; if it
# drops incoming traffic we say what to add.
FW_DONE=
if command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
    say "Opening HTTP/HTTPS in firewalld"
    firewall-cmd -q --permanent --add-service=http --add-service=https
    # TFTP for the file share. Only answered while serving is turned on in the
    # page; replies come from port 69 itself, so no conntrack helper is needed.
    firewall-cmd -q --permanent --add-port=69/udp
    # FTP (21 plus its passive data ports), SFTP/SCP (2222) and NFSv4 (2049)
    # for the file share; also only answered while serving is on.
    firewall-cmd -q --permanent --add-port=21/tcp --add-port=50100-50119/tcp \
        --add-port=2222/tcp --add-port=2049/tcp
    # Device web pages through the box, one HTTPS port per slot
    firewall-cmd -q --permanent --add-port=8101-8108/tcp
    # mDNS, so <hostname>.local answers
    firewall-cmd -q --permanent --add-service=mdns
    firewall-cmd -q --reload
    FW_DONE=firewalld
fi
if command -v ufw >/dev/null; then
    # Added even while UFW is inactive, so turning it on later doesn't block the page.
    say "Allowing HTTP/HTTPS in UFW"
    ufw allow 80/tcp comment webconsole >/dev/null
    ufw allow 443/tcp comment webconsole >/dev/null
    ufw allow 69/udp comment webconsole >/dev/null
    ufw allow 21/tcp comment webconsole >/dev/null
    ufw allow 50100:50119/tcp comment webconsole >/dev/null
    ufw allow 2222/tcp comment webconsole >/dev/null
    ufw allow 2049/tcp comment webconsole >/dev/null
    ufw allow 8101:8108/tcp comment webconsole >/dev/null
    ufw allow 5353/udp comment webconsole >/dev/null
    ufw status 2>/dev/null | grep -q '^Status: active' && FW_DONE=ufw
fi
FW_NOTE=
if [ -z "$FW_DONE" ] && command -v nft >/dev/null &&
   nft list ruleset 2>/dev/null | grep -Eq 'hook input .*policy drop|hook input .*policy reject'; then
    FW_NOTE="nftables drops incoming traffic and isn't managed by firewalld or UFW, so ports 80/443 (plus 8101-8108 for device web pages, UDP 69 and TCP 21, 50100-50119, 2222 and 2049 for the file share, and UDP 5353 for <hostname>.local) may be blocked. Add 'tcp dport { 80, 443, 8101-8108, 21, 50100-50119, 2222, 2049 } accept' and 'udp dport { 69, 5353 } accept' to the input chain in /etc/nftables.conf, then: systemctl reload nftables"
elif [ -z "$FW_DONE" ] && command -v iptables >/dev/null &&
   iptables -S INPUT 2>/dev/null | grep -Eq '^-P INPUT (DROP|REJECT)'; then
    FW_NOTE="iptables drops incoming traffic, so ports 80/443 (plus 8101-8108 for device web pages, UDP 69 and TCP 21, 50100-50119, 2222 and 2049 for the file share, and UDP 5353 for <hostname>.local) may be blocked. Allow them, e.g.: iptables -I INPUT -p tcp -m multiport --dports 80,443,8101:8108,21,50100:50119,2222,2049 -j ACCEPT; iptables -I INPUT -p udp -m multiport --dports 69,5353 -j ACCEPT (and save them the way your system saves rules)"
fi
[ -n "$FW_NOTE" ] && echo "  warning: $FW_NOTE"

# ---------------------------------------------------------------- services
say "Starting services"
# USB serial drivers must be loaded before the service starts; see the file.
mkdir -p /etc/modules-load.d
install -m 0644 "$SRC/deploy/modules-load/webconsole.conf" /etc/modules-load.d/webconsole.conf
modprobe -a usbserial cdc_acm 2>/dev/null || true
# Keep /dev/ttyUSB* and /dev/ttyACM* in dialout even if another package's udev
# rule moves them to plugdev (seen on Raspberry Pi OS); applies to plugged-in ports now.
mkdir -p /etc/udev/rules.d
install -m 0644 "$SRC/deploy/udev/99-webconsole-serial.rules" /etc/udev/rules.d/99-webconsole-serial.rules
if command -v udevadm >/dev/null; then
    udevadm control --reload 2>/dev/null || true
    udevadm trigger --subsystem-match=tty --action=change 2>/dev/null || true
fi
install -m 0644 "$SRC/deploy/systemd/webconsole.service" /etc/systemd/system/webconsole.service
systemctl daemon-reload
systemctl enable --now webconsole-auth.socket
systemctl enable --now webconsole-users.socket
systemctl enable --now webconsole
systemctl restart webconsole
# <hostname>.local: announce the box and the page, and follow hostname changes
if [ -d /etc/avahi ] && systemctl cat avahi-daemon.service >/dev/null 2>&1; then
    mkdir -p /etc/avahi/services
    install -m 0644 "$SRC/deploy/avahi/webconsole.service" /etc/avahi/services/webconsole.service
    install -m 0644 "$SRC/deploy/systemd/webconsole-avahi.path" /etc/systemd/system/webconsole-avahi.path
    install -m 0644 "$SRC/deploy/systemd/webconsole-avahi.service" /etc/systemd/system/webconsole-avahi.service
    systemctl daemon-reload
    systemctl enable --now avahi-daemon 2>/dev/null || true
    systemctl enable --now webconsole-avahi.path 2>/dev/null || true
fi
# The NFS server only runs while the file share's NFS serving is on. Stop the
# one Debian's package just started, unless the box exports something itself.
if [ "${NFS_NEW:-}" = 1 ] && ! grep -qE '^[[:space:]]*/' /etc/exports 2>/dev/null; then
    systemctl disable --now nfs-server 2>/dev/null || systemctl disable --now nfs-kernel-server 2>/dev/null || true
fi
systemctl enable lighttpd
systemctl reset-failed lighttpd 2>/dev/null || true
if ! systemctl restart lighttpd; then
    echo "lighttpd failed to start. Last log lines:"
    journalctl -u lighttpd -n 15 --no-pager || true
    exit 1
fi

# Who can log in: members of webconsole-users (consoles) and wheel/sudo (also
# the System page). Root can't log in to the web page.
ADMINS=$( (getent group wheel sudo || true) | cut -d: -f4 | tr ',' ' ' | xargs)
USERS=$( (getent group webconsole-users || true) | cut -d: -f4 | tr ',' ' ' | xargs)
say "Logins"
echo "Log in with a Linux account on this box."
echo "  Administrators (wheel/sudo): ${ADMINS:-none yet}"
echo "  Console users (webconsole-users): ${USERS:-none yet}"
if [ -z "$ADMINS$USERS" ]; then
    echo "  Nobody can log in yet. Add someone with:  sudo usermod -aG webconsole-users <name>"
fi

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
say "Done. Open https://${IP:-$(hostname)}/ in a browser."
if systemctl is-active --quiet avahi-daemon 2>/dev/null; then
    echo "  or https://$(hostname -s).local/ from a computer on the same network"
fi
if [ -n "${HAVE_FIREFOX:-}" ]; then
    echo "  or https://localhost/ in Firefox on this box"
fi
echo "Add users:   sudo usermod -aG webconsole-users <name>   (admins: wheel or sudo group)"
echo "Settings:    $ETC/webconsole.env  (then: systemctl restart webconsole)"
echo "Logs:        journalctl -u webconsole -f ; session logs in /var/log/webconsole"
if [ -n "$FW_NOTE" ]; then echo "Firewall:    $FW_NOTE"; fi
if [ -n "$WEBPROXY_NOTE" ]; then echo "Web pages:   $WEBPROXY_NOTE"; fi
if [ -n "$PI_MODEL" ]; then
    echo "Raspberry Pi: USB serial adapters work as on any PC. To also use the GPIO UART"
    echo "(3.3 V only), see 'Raspberry Pi' in $PREFIX/README.md."
fi
