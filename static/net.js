// Network Connections helper page.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var MODE_LABEL = { "dhcp-server": "DHCP server", "static": "Static IP", "dhcp-client": "DHCP client", "off": "Off", "other": "Other (set up outside this page)" };
  var scans = {};   // iface -> scan result
  var scanOn = false; // the Scanner page is enabled
  var notes = {};   // iface -> {text, ok}
  var busy = {};
  var proxyOn = false;
  var nmcli = true;

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function api(method, path, body) {
    return fetch(path, {
      method: method, credentials: "same-origin",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
        return d;
      });
    });
  }
  function hostRow(ip, mac, extra, isBmc) {
    return "<tr><td><code>" + esc(ip) + "</code></td><td><code>" + esc(mac || "") + "</code></td><td>" + (extra || "") +
      "</td><td class=\"row-actions\">" +
      '<a class="btn ' + (isBmc ? "" : "secondary") + '" href="./#new=ipmi:' + encodeURIComponent(ip) + '">Add IPMI</a> ' +
      '<a class="btn secondary" href="./#new=ssh:' + encodeURIComponent(ip) + '">SSH</a> ' +
      (proxyOn && window.WCWebButton ? window.WCWebButton('data-ip="' + esc(ip) + '"') :
        '<a class="btn secondary" href="https://' + esc(ip) + '/" target="_blank" rel="noopener" title="Opens from your computer, so it only works if your computer can reach this address">Web</a>') +
      "</td></tr>";
  }

  function card(i) {
    var users = i.in_use || [];
    var editable = nmcli && !i.uplink && !users.length;
    var h = '<section class="panel iface" data-iface="' + esc(i.name) + '">';
    h += '<div class="panel-head"><h2>' + esc(i.name) + ' <span class="muted">' + esc(i.mac || "") + "</span></h2>" +
      '<span><span class="badge ' + (i.carrier ? "free" : "busy") + '">' + (i.carrier ? "link up" + (i.speed && i.speed > 0 ? " " + i.speed + " Mb/s" : "") : "no link") + "</span>" +
      (i.uplink ? ' <span class="badge">uplink: how you reach this box</span>' : "") +
      (!i.uplink && users.length ? ' <span class="badge">in use by the web page</span>' : "") +
      (i.wireless ? ' <span class="badge">wireless</span>' : "") + "</span></div>";
    h += '<div class="port-sub">Addresses: ' + (i.addresses.length ? i.addresses.map(function (a) { return "<code>" + esc(a) + "</code>"; }).join(" ") : "none") +
      (i.mode ? " · Mode: " + esc(MODE_LABEL[i.mode] || i.mode) + (i.mode === "other" && i.connection ? " (<code>" + esc(i.connection) + "</code>)" : "") : "") +
      (i.addresses.length && scanOn ? ' <a class="btn secondary scan-link" href="scan.html?iface=' + encodeURIComponent(i.name) + '" title="Open the scanner on this port\u2019s subnet">Scanner</a>' : "") + "</div>";
    if (editable) {
      var mode = ["dhcp-server", "static", "dhcp-client", "off"].indexOf(i.mode) >= 0 ? i.mode : "dhcp-server";
      var addr = i.profile_addresses || (mode === "dhcp-server" ? "192.168.100.1/24" : "");
      h += '<form class="form-row iface-form" style="margin-top:12px;align-items:flex-end">' +
        '<label>Mode <select name="mode">' +
          ["static", "dhcp-client", "dhcp-server", "off"].map(function (m) {
            return '<option value="' + m + '"' + (m === mode ? " selected" : "") + ">" + MODE_LABEL[m] + "</option>";
          }).join("") + "</select></label>" +
        '<label class="addr-field">This box\u2019s address on the port <input name="addresses" size="28" value="' + esc(addr) + '" placeholder="192.168.0.1/24"></label>' +
        '<button type="submit"' + (busy[i.name] ? " disabled" : "") + ">Apply</button>" +
        '<button type="button" class="secondary" data-act="scan"' + (busy[i.name] || !i.addresses.length ? " disabled" : "") + ">Find BMCs</button>" +
        "</form>";
    } else if (i.uplink) {
      h += '<p class="hint">Left alone on purpose. Changing it could cut you off from this box.</p>';
    } else if (users.length) {
      h += '<p class="hint">Left alone. Web sessions come in through this port: ' + esc(users.join(", ")) + '. Changing it would cut them off.</p>';
    }
    var n = notes[i.name];
    if (n) h += '<p class="' + (n.ok ? "hint" : "error") + '">' + esc(n.text) + "</p>";

    var rows = "";
    var seen = {};
    var scan = scans[i.name];
    if (scan) {
      scan.bmcs.forEach(function (ip) {
        var nb = (scan.neighbors || []).filter(function (x) { return x.ip === ip; })[0];
        rows += hostRow(ip, nb && nb.mac, '<span class="badge kind-ipmi">BMC (answers IPMI)</span>', true);
        seen[ip] = true;
      });
    }
    (i.leases || []).forEach(function (l) {
      if (seen[l.ip]) return;
      rows += hostRow(l.ip, l.mac, "DHCP lease" + (l.hostname ? " · " + esc(l.hostname) : ""));
      seen[l.ip] = true;
    });
    ((scan && scan.neighbors) || i.neighbors || []).forEach(function (nb) {
      if (seen[nb.ip]) return;
      rows += hostRow(nb.ip, nb.mac, "");
      seen[nb.ip] = true;
    });
    if (rows) {
      h += '<table class="hosts"><thead><tr><th>Address</th><th>MAC</th><th></th><th></th></tr></thead><tbody>' + rows + "</tbody></table>";
    } else if (scan) {
      h += '<p class="hint">Nothing answered on ' + esc(scan.scanned.join(", ")) + ". Check the cable and the BMC's network settings, or try another mode.</p>";
    }
    return h + "</section>";
  }

  var data = null;
  function render() {
    if (!data) return;
    if (!data.interfaces.length) {
      $("ifaces").innerHTML = '<section class="panel"><p class="muted">No network adapters found.</p></section>';
      return;
    }
    var pre = data.nmcli ? "" : '<section class="panel"><p class="error">NetworkManager (nmcli) isn\u2019t installed, so ports can only be viewed here, not changed. AlmaLinux has it by default; on Debian install network-manager and let it manage the spare ports.</p></section>';
    $("ifaces").innerHTML = pre + data.interfaces.map(card).join("");
    Array.prototype.forEach.call(document.querySelectorAll(".iface-form"), function (f) {
      var sync = function () { f.querySelector(".addr-field").hidden = ["dhcp-client", "off"].indexOf(f.mode.value) >= 0; };
      f.mode.addEventListener("change", function () {
        if (f.mode.value === "dhcp-server" && !f.addresses.value) f.addresses.value = "192.168.100.1/24";
        sync();
      });
      sync();
    });
  }

  function load() {
    return api("GET", "api/net").then(function (d) {
      data = d;
      nmcli = d.nmcli;
      var editing = document.activeElement && document.activeElement.closest && document.activeElement.closest(".iface-form");
      if (!editing && !document.querySelector("#ifaces details[open]")) render();
    }).catch(function (e) {
      $("ifaces").innerHTML = '<section class="panel"><p class="error">' + esc(e.message) + "</p></section>";
    });
  }

  $("ifaces").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var f = ev.target, name = f.closest(".iface").getAttribute("data-iface");
    var body = { mode: f.mode.value, addresses: f.addresses.value.trim() };
    if (!confirm("Set " + name + " to " + MODE_LABEL[body.mode] + (body.addresses && ["static", "dhcp-server"].indexOf(body.mode) >= 0 ? " with " + body.addresses : "") + "?")) return;
    busy[name] = true;
    notes[name] = { text: body.mode === "dhcp-server" ? "Checking the port for another DHCP server, then applying\u2026 (about 15 s)" : "Applying\u2026", ok: true };
    delete scans[name];
    render();
    api("POST", "api/net/" + encodeURIComponent(name), body).then(function (d) {
      notes[name] = { text: d.message, ok: true };
    }).catch(function (e) {
      notes[name] = { text: e.message, ok: false };
    }).then(function () { busy[name] = false; return load(); });
  });
  $("ifaces").addEventListener("click", function (ev) {
    var w = ev.target.closest("button[data-web-how]");
    if (w) {
      var menu = w.closest("details");
      if (menu) menu.open = false;
      window.WCOpenWeb("https", w.getAttribute("data-ip"), 443, "", w.getAttribute("data-web-how"));
      return;
    }
    var b = ev.target.closest("button[data-act=scan]");
    if (!b) return;
    var name = b.closest(".iface").getAttribute("data-iface");
    busy[name] = true;
    notes[name] = { text: "Looking for BMCs\u2026 (a few seconds)", ok: true };
    render();
    api("POST", "api/net/" + encodeURIComponent(name) + "/scan").then(function (d) {
      scans[name] = d;
      notes[name] = { text: d.bmcs.length ? "Found " + d.bmcs.length + " BMC(s)." : "No BMC answered IPMI.", ok: true };
    }).catch(function (e) {
      notes[name] = { text: e.message, ok: false };
    }).then(function () { busy[name] = false; return load(); });
  });

  fetch("api/meta", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (m) {
    $("who").textContent = m.user + (m.admin ? " (admin)" : "");
    $("footer").textContent = "webconsole " + m.version;
    if (m.webproxy && !proxyOn) { proxyOn = true; if (data) render(); }
    if (m.scan && !scanOn) { scanOn = true; if (data) render(); }
  });
  load();
  setInterval(function () { if (!document.hidden && !Object.keys(busy).some(function (k) { return busy[k]; })) load(); }, 5000);
})();
