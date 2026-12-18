#!/bin/bash
# Install webconsole on Debian 11+/Ubuntu 22.04+ or AlmaLinux/Rocky/RHEL 8+.
# Run from the repository directory:  sudo ./install.sh
# Safe to re-run for upgrades; it keeps your users, certificate and settings.
set -euo pipefail

PREFIX=/opt/webconsole
ETC=/etc/webconsole
SRC=$(cd "$(dirname "$0")" && pwd)

[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo $0)"; exit 1; }
. /etc/os-release
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }

# ---------------------------------------------------------------- packages
say "Installing packages"
if command -v apt-get >/dev/null; then
    FAMILY=debian
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -q
    apt-get install -y -q lighttpd python3 python3-venv openssl
    # Debian 11+ ships mod_openssl as a separate package
    apt-get install -y -q lighttpd-mod-openssl 2>/dev/null || true
    LIGHTTPD_USER=www-data
elif command -v dnf >/dev/null; then
    FAMILY=rhel
    if ! rpm -q epel-release >/dev/null 2>&1; then
        dnf install -y epel-release
    fi
    dnf install -y lighttpd python3 openssl
    dnf install -y lighttpd-mod-openssl 2>/dev/null || true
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
if [ ! -x "$PREFIX/venv/bin/python" ]; then
    python3 -m venv "$PREFIX/venv"
fi
if ! "$PREFIX/venv/bin/pip" install -q --upgrade -r "$PREFIX/requirements.txt"; then
    echo "pip could not download aiohttp (no internet?)."
    echo "Install your distro's python3-aiohttp and recreate the venv with --system-site-packages:"
    echo "  rm -rf $PREFIX/venv && python3 -m venv --system-site-packages $PREFIX/venv"
    exit 1
fi
chown -R root:root "$PREFIX"
chmod -R a+rX "$PREFIX"
install -m 0755 "$SRC/bin/webconsole-passwd" /usr/local/sbin/webconsole-passwd

# ---------------------------------------------------------------- config
say "Writing configuration to $ETC"
mkdir -p "$ETC/tls"
[ -f "$ETC/webconsole.env" ] || install -m 0644 "$SRC/deploy/etc/webconsole.env" "$ETC/webconsole.env"
[ -f "$ETC/aliases.json" ] || echo '{}' > "$ETC/aliases.json"
install -m 0644 "$SRC/deploy/etc/aliases.json.example" "$ETC/aliases.json.example"
touch "$ETC/htpasswd"
chown "root:$LIGHTTPD_USER" "$ETC/htpasswd"
chmod 0640 "$ETC/htpasswd"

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
lighttpd -tt -f /etc/lighttpd/lighttpd.conf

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
systemctl enable --now webconsole
systemctl restart webconsole
systemctl enable lighttpd
systemctl restart lighttpd

if [ ! -s "$ETC/htpasswd" ]; then
    say "Create the first web login"
    if [ -t 0 ]; then
        read -r -p "Username: " u
        /usr/local/sbin/webconsole-passwd "$u"
    else
        echo "No users yet. Add one with:  sudo webconsole-passwd <username>"
    fi
fi

IP=$(hostname -I 2>/dev/null | awk '{print $1}')
say "Done. Open https://${IP:-$(hostname)}/ in a browser."
echo "Add users:   sudo webconsole-passwd <name>"
echo "Settings:    $ETC/webconsole.env  (then: systemctl restart webconsole)"
echo "Logs:        journalctl -u webconsole -f ; session logs in /var/log/webconsole"
