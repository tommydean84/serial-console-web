#!/bin/bash
# Remove webconsole from this box. Run from the repository directory:
#
#   sudo ./uninstall.sh                     remove the software, keep settings, saved
#                                           connections, logs and the TLS certificate
#   sudo ./uninstall.sh --purge             also delete those
#   sudo ./uninstall.sh --remove-lighttpd   also remove the lighttpd packages, close
#                                           HTTP/HTTPS in firewalld and UFW, reset SELinux boolean
#   -y                                      don't ask for confirmation
#
# Distro packages installed alongside (python3, ipmitool, telnet, ...) are left alone.
set -uo pipefail

PURGE=0 REMOVE_LIGHTTPD=0 ASSUME_YES=0
for a in "$@"; do
    case "$a" in
        --purge) PURGE=1 ;;
        --remove-lighttpd) REMOVE_LIGHTTPD=1 ;;
        -y|--yes) ASSUME_YES=1 ;;
        -h|--help) sed -n '2,11p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "Unknown option: $a (try --help)"; exit 1 ;;
    esac
done

[ "$(id -u)" -eq 0 ] || { echo "Run as root (sudo $0)"; exit 1; }
say() { printf '\n\033[1m==> %s\033[0m\n' "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }

if have apt-get; then FAMILY=debian; elif have dnf; then FAMILY=rhel; else FAMILY=other; fi

echo "This removes webconsole: the web app in /opt/webconsole, its services, login"
echo "helper, polkit rules, PAM file, lighttpd site config and the 'webconsole' user."
echo "Spare-port settings it made (NetworkManager profiles webconsole-*) are deleted."
if [ "$PURGE" = 1 ]; then
    echo "--purge: also deletes /etc/webconsole (settings, TLS certificate),"
    echo "  /var/lib/webconsole (saved connections), /var/log/webconsole (session logs)"
    echo "  the 'webconsole-users' group, and the accounts created on the System page."
else
    echo "Kept: /etc/webconsole, /var/lib/webconsole, /var/log/webconsole and the"
    echo "  'webconsole-users' group (use --purge to delete them)."
fi
if [ "$REMOVE_LIGHTTPD" = 1 ]; then
    echo "--remove-lighttpd: also removes the lighttpd packages and closes HTTP/HTTPS."
else
    echo "lighttpd stays installed with its stock configuration (--remove-lighttpd removes it)."
fi
if [ "$ASSUME_YES" != 1 ]; then
    if [ ! -t 0 ]; then echo "Not a terminal: re-run with -y to confirm."; exit 1; fi
    read -r -p "Continue? [y/N] " ans
    case "$ans" in y|Y|yes|YES) ;; *) echo "Nothing changed."; exit 0 ;; esac
fi

# ---------------------------------------------------------------- services
say "Stopping services"
if have systemctl; then
    systemctl disable --now webconsole.service webconsole-auth.socket webconsole-users.socket webconsole-avahi.path 2>/dev/null
    for u in $(systemctl list-units --all --plain --no-legend 'webconsole-system@*' 'webconsole-auth@*' 'webconsole-users@*' 2>/dev/null | awk '{print $1}'); do
        systemctl stop "$u" 2>/dev/null
    done
fi
rm -f /etc/systemd/system/webconsole.service \
      /etc/systemd/system/webconsole-auth.socket \
      /etc/systemd/system/webconsole-auth@.service \
      /etc/systemd/system/webconsole-users.socket \
      /etc/systemd/system/webconsole-users@.service \
      /etc/systemd/system/webconsole-system@.service \
      /etc/systemd/system/webconsole-avahi.path \
      /etc/systemd/system/webconsole-avahi.service
# avahi itself stays (other things may use <hostname>.local); only our
# web console announcement goes.
if [ -f /etc/avahi/services/webconsole.service ]; then
    rm -f /etc/avahi/services/webconsole.service
    have systemctl && systemctl try-reload-or-restart avahi-daemon 2>/dev/null
fi
if have systemctl; then
    systemctl daemon-reload 2>/dev/null
    systemctl reset-failed 'webconsole*' 2>/dev/null
fi

# ---------------------------------------------------------------- Firefox policy
# Take out only what install.sh added to Firefox's policies.json.
if [ -f /etc/firefox/policies/policies.json ] && have python3; then
    python3 - <<'EOF'
import json, os
path = "/etc/firefox/policies/policies.json"
try:
    with open(path) as f:
        doc = json.load(f)
except (OSError, ValueError):
    raise SystemExit
pol = doc.get("policies", {})
inst = pol.get("Certificates", {}).get("Install", [])
inst[:] = [c for c in inst if c != "/etc/webconsole/tls/webconsole-ca.crt"]
if not inst:
    pol.get("Certificates", {}).pop("Install", None)
    if not pol.get("Certificates"):
        pol.pop("Certificates", None)
if pol.get("Homepage", {}).get("URL") == "https://localhost/":
    pol.pop("Homepage")
if pol:
    with open(path, "w") as f:
        json.dump(doc, f, indent=2)
        f.write("\n")
else:
    os.remove(path)
EOF
fi

# ---------------------------------------------------------------- TFTP firewall rule
if have firewall-cmd && firewall-cmd --state >/dev/null 2>&1 &&
   firewall-cmd -q --permanent --query-port=69/udp 2>/dev/null; then
    firewall-cmd -q --permanent --remove-port=69/udp
    firewall-cmd -q --reload
fi
if have ufw && ufw show added 2>/dev/null | grep -q "^ufw allow 69/udp comment 'webconsole'\$"; then
    ufw delete allow 69/udp >/dev/null
fi
# device web page ports
if have firewall-cmd && firewall-cmd --state >/dev/null 2>&1 &&
   firewall-cmd -q --permanent --query-port=8101-8108/tcp 2>/dev/null; then
    firewall-cmd -q --permanent --remove-port=8101-8108/tcp
    firewall-cmd -q --reload
fi
if have ufw && ufw show added 2>/dev/null | grep -q "^ufw allow 8101:8108/tcp comment 'webconsole'\$"; then
    ufw delete allow 8101:8108/tcp >/dev/null
fi
# file share FTP / SFTP / NFS ports
for port in 21/tcp 50100-50119/tcp 2222/tcp 2049/tcp 5353/udp; do
    if have firewall-cmd && firewall-cmd --state >/dev/null 2>&1 &&
       firewall-cmd -q --permanent --query-port=$port 2>/dev/null; then
        firewall-cmd -q --permanent --remove-port=$port
        FW_RELOAD=1
    fi
    uport=${port/-/:}
    if have ufw && ufw show added 2>/dev/null | grep -q "^ufw allow $uport comment 'webconsole'\$"; then
        ufw delete allow "$uport" >/dev/null
    fi
done
[ -n "${FW_RELOAD:-}" ] && firewall-cmd -q --reload
# a file share NFS export still in place (it would be gone after a reboot anyway)
if have exportfs; then
    exportfs -u "*:/var/lib/webconsole/share" 2>/dev/null || true
fi
rm -f /etc/sysctl.d/60-webconsole-ping.conf
# power button settings made on the System page
if [ -f /etc/systemd/logind.conf.d/50-webconsole.conf ]; then
    rm -f /etc/systemd/logind.conf.d/50-webconsole.conf
    systemctl kill -s HUP systemd-logind 2>/dev/null || true
fi

# ---------------------------------------------------------------- spare Ethernet ports
if have nmcli; then
    nmcli -t -f NAME connection show 2>/dev/null | grep '^webconsole-' | while read -r c; do
        say "Deleting NetworkManager profile $c"
        nmcli connection delete "$c" >/dev/null 2>&1 || echo "  could not delete $c"
    done
fi

# ---------------------------------------------------------------- lighttpd site
say "Removing the lighttpd site configuration"
if [ "$FAMILY" = debian ]; then
    have lighty-disable-mod && lighty-disable-mod webconsole >/dev/null 2>&1
    rm -f /etc/lighttpd/conf-enabled/50-webconsole.conf /etc/lighttpd/conf-available/50-webconsole.conf
    # install.sh disabled the stock welcome page; put it back if lighttpd stays
    if [ "$REMOVE_LIGHTTPD" != 1 ] && [ -f /etc/lighttpd/conf-available/99-unconfigured.conf ]; then
        have lighty-enable-mod && lighty-enable-mod unconfigured >/dev/null 2>&1
    fi
else
    rm -f /etc/lighttpd/conf.d/webconsole.conf
    if [ -f /etc/lighttpd/lighttpd.conf ]; then
        sed -i '\#^include "/etc/lighttpd/conf.d/webconsole.conf"$#d' /etc/lighttpd/lighttpd.conf
    fi
fi
rm -f /etc/tmpfiles.d/webconsole-lighttpd.conf
rm -f /etc/modules-load.d/webconsole.conf
rm -f /etc/udev/rules.d/99-webconsole-serial.rules
udevadm control --reload 2>/dev/null || true

# ---------------------------------------------------------------- helpers, rules, PAM
say "Removing login helper, system helper, polkit rules and PAM file"
rm -f /usr/local/libexec/webconsole-system \
      /usr/local/sbin/webconsole-passwd \
      /etc/polkit-1/rules.d/50-webconsole-system.rules \
      /etc/polkit-1/rules.d/50-webconsole-networkmanager.rules \
      /etc/polkit-1/localauthority/50-local.d/50-webconsole-networkmanager.pkla \
      /etc/pam.d/webconsole \
      /run/webconsole-auth.sock \
      /run/webconsole-users.sock

# ---------------------------------------------------------------- SELinux labels
if have semanage; then
    semanage fcontext -d "/opt/webconsole/static(/.*)?" 2>/dev/null
    semanage fcontext -d "/etc/webconsole(/.*)?" 2>/dev/null
    semanage port -d -t http_port_t -p tcp 8101-8108 2>/dev/null
fi

# ---------------------------------------------------------------- application, user
say "Removing /opt/webconsole and the webconsole user"
rm -rf /opt/webconsole
if id webconsole >/dev/null 2>&1; then
    userdel webconsole 2>/dev/null || echo "  could not delete user webconsole (still running something?)"
fi
getent group webconsole >/dev/null && groupdel webconsole 2>/dev/null

if [ "$PURGE" = 1 ]; then
    say "Deleting settings, saved connections and logs"
    rm -rf /etc/webconsole /var/lib/webconsole /var/log/webconsole
    # accounts made on the System page (comment "webconsole user", no home)
    for u in $(awk -F: '$5 == "webconsole user" {print $1}' /etc/passwd); do
        userdel "$u" && echo "  deleted account $u"
    done
    getent group webconsole-users >/dev/null && groupdel webconsole-users
fi

# ---------------------------------------------------------------- lighttpd itself
if [ "$REMOVE_LIGHTTPD" = 1 ]; then
    say "Removing lighttpd"
    have systemctl && systemctl disable --now lighttpd 2>/dev/null
    if [ "$FAMILY" = debian ]; then
        DEBIAN_FRONTEND=noninteractive apt-get purge -y -q lighttpd lighttpd-mod-openssl 2>/dev/null ||
            DEBIAN_FRONTEND=noninteractive apt-get purge -y -q lighttpd
    elif [ "$FAMILY" = rhel ]; then
        dnf remove -y lighttpd lighttpd-mod_openssl lighttpd-filesystem
    fi
    if have firewall-cmd && firewall-cmd --state >/dev/null 2>&1; then
        firewall-cmd -q --permanent --remove-service=http --remove-service=https
        firewall-cmd -q --reload
    fi
    if have ufw; then
        # only the rules install.sh added (comment "webconsole"); works with UFW on or off
        for r in $(ufw show added 2>/dev/null | sed -n "s/^ufw allow \([0-9]*\/tcp\) comment 'webconsole'\$/\1/p"); do
            ufw delete allow "$r" >/dev/null
        done
    fi
    if have getsebool && getsebool httpd_can_network_connect 2>/dev/null | grep -q ' on$'; then
        setsebool -P httpd_can_network_connect 0
    fi
elif have systemctl && systemctl is-enabled lighttpd >/dev/null 2>&1; then
    systemctl restart lighttpd 2>/dev/null || echo "  lighttpd did not restart; check: journalctl -u lighttpd"
fi

say "webconsole has been removed."
[ "$PURGE" = 1 ] || echo "Kept /etc/webconsole, /var/lib/webconsole and /var/log/webconsole; delete them with: sudo $0 --purge"
exit 0
