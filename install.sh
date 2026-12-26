#!/bin/bash
# Install webconsole on Debian 11+/Ubuntu 22.04+/Raspberry Pi OS or AlmaLinux/Rocky/RHEL 8+.
# Run from the repository directory:  sudo ./install.sh
# Safe to re-run for upgrades; it keeps your users, certificate and settings.
set -euo pipefail

PREFIX=/opt/webconsole
ETC=/etc/webconsole
SRC=$(cd "$(dirname "$0")" && pwd)

[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo $0)"; exit 1; }
. /etc/os-release
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

PI_MODEL=
if [ -r /proc/device-tree/model ] && grep -qa "Raspberry Pi" /proc/device-tree/model; then
    PI_MODEL=$(tr -d '\0' < /proc/device-tree/model)
fi
echo "Installing on ${PRETTY_NAME:-$ID} ($(uname -m))${PI_MODEL:+, $PI_MODEL}"

# ---------------------------------------------------------------- packages
say "Installing packages"
if command -v apt-get >/dev/null; then
    FAMILY=debian
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    apt-get install -y -q lighttpd python3 python3-venv openssl
    # Network consoles: IPMI SOL, SSH, telnet; ip(8) for the Ethernet ports page
    apt-get install -y -q ipmitool openssh-client iproute2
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
# Settings added in 0.4.0, appended to an existing env file.
grep -q '^WEBCONSOLE_AUTH=' "$ETC/webconsole.env" || \
    sed -n '/^# ---- Logins/,$p' "$SRC/deploy/etc/webconsole.env" >> "$ETC/webconsole.env"

# ---------------------------------------------------------------- logins (PAM)
say "Setting up logins with local Linux accounts"
getent group webconsole-users >/dev/null || groupadd --system webconsole-users
install -m 0644 "$SRC/deploy/pam/webconsole.$FAMILY" /etc/pam.d/webconsole
install -m 0644 "$SRC/deploy/systemd/webconsole-auth.socket" /etc/systemd/system/webconsole-auth.socket
install -m 0644 "$SRC/deploy/systemd/webconsole-auth@.service" /etc/systemd/system/webconsole-auth@.service
install -m 0644 "$SRC/deploy/systemd/webconsole-system@.service" /etc/systemd/system/webconsole-system@.service
mkdir -p /var/log/webconsole
# Let the service user start exactly these units (update / reboot / shut down).
if [ -d /etc/polkit-1/rules.d ] || [ -d /usr/share/polkit-1/rules.d ]; then
    mkdir -p /etc/polkit-1/rules.d
    install -m 0644 "$SRC/deploy/polkit/50-webconsole-system.rules" /etc/polkit-1/rules.d/
else
    echo "polkit rules.d not found (old polkit): the System page buttons will be refused."
fi

if [ ! -f "$ETC/tls/webconsole.crt" ]; then
    say "Creating self-signed TLS certificate (replace with your own CA's later)"
    FQDN=$(hostname -f 2>/dev/null || hostname)
    SAN="DNS:$FQDN,DNS:$(hostname -s)"
    for ip in $(hostname -I 2>/dev/null); do SAN="$SAN,IP:$ip"; done
    openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -sha256 \
        -subj "/CN=$FQDN" -addext "subjectAltName=$SAN" \
        -keyout "$ETC/tls/webconsole.key" -out "$ETC/tls/webconsole.crt" 2>/dev/null
fi
chown "root:$LIGHTTPD_USER" "$ETC/tls/webconsole.key"
chmod 0640 "$ETC/tls/webconsole.key"

# ---------------------------------------------------------------- lighttpd
say "Configuring lighttpd"
if [ "$FAMILY" = debian ]; then
    install -m 0644 "$SRC/deploy/lighttpd/webconsole.conf" /etc/lighttpd/conf-available/50-webconsole.conf
    lighty-enable-mod webconsole >/dev/null 2>&1 || true
    # The stock "unconfigured" page config would fight over the docroot
    lighty-disable-mod unconfigured >/dev/null 2>&1 || true
else
    mkdir -p /etc/lighttpd/conf.d
    install -m 0644 "$SRC/deploy/lighttpd/webconsole.conf" /etc/lighttpd/conf.d/webconsole.conf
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

# ---------------------------------------------------------------- Ethernet ports helper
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
    echo "NetworkManager not found: the Ethernet ports page will be read-only."
fi

# ---------------------------------------------------------------- SELinux / firewall (RHEL family)
if command -v getenforce >/dev/null && [ "$(getenforce)" != "Disabled" ]; then
    say "Configuring SELinux"
    setsebool -P httpd_can_network_connect 1          # lighttpd -> backend on 127.0.0.1:8080
    if command -v semanage >/dev/null; then
        semanage fcontext -a -t httpd_sys_content_t "$PREFIX/static(/.*)?" 2>/dev/null || \
        semanage fcontext -m -t httpd_sys_content_t "$PREFIX/static(/.*)?"
        semanage fcontext -a -t httpd_config_t "$ETC(/.*)?" 2>/dev/null || \
        semanage fcontext -m -t httpd_config_t "$ETC(/.*)?"
        restorecon -R "$PREFIX/static" "$ETC"
    else
        chcon -R -t httpd_sys_content_t "$PREFIX/static"
        chcon -R -t httpd_config_t "$ETC"
    fi
fi
if command -v firewall-cmd >/dev/null && firewall-cmd --state >/dev/null 2>&1; then
    say "Opening HTTP/HTTPS in firewalld"
    firewall-cmd -q --permanent --add-service=http --add-service=https
    firewall-cmd -q --reload
fi

# ---------------------------------------------------------------- services
say "Starting services"
install -m 0644 "$SRC/deploy/systemd/webconsole.service" /etc/systemd/system/webconsole.service
systemctl daemon-reload
systemctl enable --now webconsole-auth.socket
systemctl enable --now webconsole
systemctl restart webconsole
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
echo "Add users:   sudo usermod -aG webconsole-users <name>   (admins: wheel or sudo group)"
echo "Settings:    $ETC/webconsole.env  (then: systemctl restart webconsole)"
echo "Logs:        journalctl -u webconsole -f ; session logs in /var/log/webconsole"
if [ -n "$PI_MODEL" ]; then
    echo "Raspberry Pi: USB serial adapters work as on any PC. To also use the GPIO UART"
    echo "(3.3 V only), see 'Raspberry Pi' in $PREFIX/README.md."
fi
