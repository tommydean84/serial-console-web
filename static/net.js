// Network Connections helper page.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var MODE_LABEL = { "dhcp-server": "DHCP server", "static": "Static IP", "dhcp-client": "DHCP client", "off": "Off", "other": "Other (set up outside this page)" };
  var MODE_ORDER = ["static", "dhcp-client", "dhcp-server", "off"]; // the order the Mode menus list them
  var scans = {};   // iface -> scan result
  var scanOn = false; // the Scanner page is enabled
  var notes = {};   // iface -> {text, ok}
  var busy = {};
  var proxyOn = false;
  var nmcli = true;
  var editing = {};  // iface -> true while its settings form is open
  var profEdit = null; // uuid being edited in Saved connections, or "new"
  // A new Ethernet connection for "Any port" starts with Connect automatically
  // off: NetworkManager would start it on the first free port, and a static IP
  // starts even with no cable. Ticking it by hand keeps it ticked.
  var newAcTouched = false;
  var noUndo = false;  // "Moving the box": the next change that would cut this page off stays
  var wifiScan = { state: "", networks: [], error: "" }; // Find networks: "", "busy" or "done"
  var SEC_LABEL = { "none": "Open (no password)", "wpa-psk": "WPA/WPA2 Personal", "sae": "WPA3 Personal", "wpa-eap": "WPA/WPA2 Enterprise" };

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

  function activeProfile(name) {
    return (data && data.profiles || []).filter(function (p) { return p.active && p.device.split(",").indexOf(name) >= 0; })[0] || null;
  }
  function profSummary(p) {
    var s = (p.type === "wifi" ? "Wi-Fi \u201c" + p.ssid + "\u201d (" + (SEC_LABEL[p.security] || p.security) + ") \u00b7 " : "") + (MODE_LABEL[p.mode] || p.mode);
    if (p.addresses && (p.mode === "static" || p.mode === "dhcp-server")) s += " " + p.addresses;
    if (p.gateway) s += " via " + p.gateway;
    if (p.dns) s += ", DNS " + p.dns;
    return s;
  }
  // The full settings form: a port's active connection (admins) or a saved connection.
  function fieldsHtml(p, opts) {
    p = p || { mode: "dhcp-client", addresses: "", gateway: "", dns: "", default_route: true, autoconnect: !opts.profile, ipv6: "" };
    var modes = opts.modes || MODE_ORDER;
    var h = "";
    if (opts.profile) {
      var type = p.type || "ethernet";
      h += (p.uuid ? '<input type="hidden" name="type" value="' + esc(type) + '">' :
          '<label>Type <select name="type"><option value="ethernet"' + (type === "ethernet" ? " selected" : "") + '>Ethernet</option><option value="wifi"' + (type === "wifi" ? " selected" : "") + ">Wi-Fi</option></select></label>") +
        '<label>Name <input name="name" size="22" value="' + esc(p.name || "") + '" required></label>' +
        '<label>Port <select name="iface"><option value="">Any port</option>' + (data.interfaces || []).map(function (i) {
          return '<option value="' + esc(i.name) + '" data-wireless="' + (i.wireless ? 1 : 0) + '"' + (p.iface === i.name ? " selected" : "") + ">" + esc(i.name) + "</option>";
        }).join("") + "</select></label>" +
        '<span class="f-wifi" style="display:contents">' +
        '<label>Network (SSID) <input name="ssid" size="20" value="' + esc(p.ssid || "") + '" autocomplete="off"></label>' +
        (wifiScan.state === "done" && wifiScan.networks.length ?
          '<label>In range <select name="pick"><option value="">pick one\u2026</option>' + wifiScan.networks.map(function (n, k) {
            return '<option value="' + k + '">' + esc(n.ssid + " \u2014 " + n.signal + "%, " + (n.security || "open")) + "</option>";
          }).join("") + "</select></label>" : "") +
        '<button type="button" class="secondary" data-act="wifi-scan" title="List the Wi-Fi networks a wireless port can see"' + (wifiScan.state === "busy" ? " disabled" : "") + ">" +
          (wifiScan.state === "busy" ? "Looking\u2026 (up to 20 s)" : wifiScan.state === "done" ? (wifiScan.networks.length ? "Look again" : "None found; look again") : "Find networks") + "</button>" +
        (wifiScan.error ? '<span class="error">' + esc(wifiScan.error) + "</span>" : "") +
        '<label class="tb-check" title="The network doesn\u2019t broadcast its name"><input type="checkbox" name="hidden"' + (p.hidden ? " checked" : "") + "> Hidden</label>" +
        '<label>Security <select name="security">' + ["wpa-psk", "sae", "wpa-eap", "none"].map(function (k) {
          return '<option value="' + k + '"' + ((p.security || "wpa-psk") === k ? " selected" : "") + ">" + SEC_LABEL[k] + "</option>";
        }).join("") + "</select></label>" +
        '<label class="f-eap">Method <select name="eap">' + [["peap", "PEAP"], ["ttls", "TTLS"]].map(function (o) {
          return '<option value="' + o[0] + '"' + ((p.eap || "peap") === o[0] ? " selected" : "") + ">" + o[1] + "</option>";
        }).join("") + "</select></label>" +
        '<label class="f-eap">User name <input name="identity" size="16" value="' + esc(p.identity || "") + '" autocomplete="off"></label>' +
        '<label class="f-pw">Password <input name="password" type="password" size="16" autocomplete="new-password" placeholder="' + (p.has_password ? "saved; blank keeps it" : "") + '"></label>' +
        "</span>";
    }
    h += '<label>Mode <select name="mode">' + modes.map(function (m) {
      return '<option value="' + m + '"' + (m === p.mode ? " selected" : "") + ">" + MODE_LABEL[m] + "</option>";
    }).join("") + "</select></label>" +
      '<label class="f-addr">Addresses <input name="addresses" size="24" value="' + esc(p.addresses || "") + '" placeholder="192.168.1.10/24"></label>' +
      '<label class="f-gw">Gateway <input name="gateway" size="14" value="' + esc(p.gateway || "") + '" placeholder="192.168.1.1"></label>' +
      '<label class="f-dns">DNS servers <input name="dns" size="20" value="' + esc(p.dns || "") + '" placeholder="automatic"></label>' +
      '<label class="tb-check f-def" title="Send traffic for other networks out of this port (via its gateway)"><input type="checkbox" name="default_route"' + (p.default_route ? " checked" : "") + "> Default route</label>";
    if (opts.profile) {
      h += '<label class="tb-check"><input type="checkbox" name="autoconnect"' + (p.autoconnect !== false ? " checked" : "") + "> Connect automatically</label>" +
        '<label>IPv6 <select name="ipv6">' + [["", "leave as is"], ["auto", "automatic"], ["disabled", "off"], ["ignore", "ignore"]].map(function (o) {
          return '<option value="' + o[0] + '"' + (o[0] && o[0] === p.ipv6 ? " selected" : "") + ">" + o[1] + "</option>";
        }).join("") + "</select></label>";
    }
    return h;
  }
  function readFields(f) {
    var b = { mode: f.mode.value, addresses: f.addresses.value.trim(), gateway: f.gateway.value.trim(), dns: f.dns.value.trim(),
      default_route: f.default_route.checked };
    var nm = f.elements.namedItem("name");
    if (nm) b.name = nm.value.trim();
    if (f.iface) b.iface = f.iface.value;
    if (f.autoconnect) b.autoconnect = f.autoconnect.checked;
    if (f.ipv6) b.ipv6 = f.ipv6.value;
    var t = f.elements.namedItem("type");
    if (t) b.type = t.value;
    if (b.type === "wifi") {
      b.ssid = f.ssid.value; b.hidden = f.hidden.checked; b.security = f.security.value;
      b.eap = f.eap.value; b.identity = f.identity.value.trim(); b.password = f.password.value;
    }
    return b;
  }
  function syncFields(f) {
    var m = f.mode.value;
    var show = function (cls, on) { Array.prototype.forEach.call(f.querySelectorAll(cls), function (el) { el.hidden = !on; }); };
    var t = f.elements.namedItem("type");
    var wifi = t && t.value === "wifi";
    var wf = f.querySelector(".f-wifi");
    if (wf) wf.style.display = wifi ? "contents" : "none";
    if (wifi) {
      show(".f-eap", f.security.value === "wpa-eap");
      show(".f-pw", f.security.value !== "none");
      var ds = f.querySelector('option[value="dhcp-server"]');
      if (ds) { ds.hidden = true; if (m === "dhcp-server") { f.mode.value = m = "dhcp-client"; } }
    } else {
      var d2 = f.querySelector('option[value="dhcp-server"]');
      if (d2) d2.hidden = false;
    }
    if (f.iface) Array.prototype.forEach.call(f.iface.options, function (o) {
      if (o.value) o.hidden = t ? (o.getAttribute("data-wireless") === "1") !== !!wifi : false;
      if (o.hidden && o.selected) f.iface.value = "";
    });
    show(".f-addr", m === "static" || m === "dhcp-server");
    show(".f-gw", m === "static");
    show(".f-dns", m === "static" || m === "dhcp-client");
    show(".f-def", m === "static" || m === "dhcp-client");
  }
  function portForm(i, prof, guardedPort) {
    var src = prof || i.saved;
    var p = src ? { mode: src.mode, addresses: src.addresses, gateway: src.gateway, dns: src.dns, default_route: src.default_route } : null;
    if (p && !prof && !src.autoconnect) p.mode = "off"; // turned off here: settings kept for when a mode is picked again
    var modes = guardedPort || i.wireless ? ["static", "dhcp-client", "off"] : MODE_ORDER;
    if (!p) p = { mode: guardedPort || i.wireless ? "dhcp-client" : (MODE_ORDER.indexOf(i.mode) >= 0 ? i.mode : "dhcp-server"),
      addresses: i.profile_addresses || "", gateway: "", dns: "", default_route: false };
    if (modes.indexOf(p.mode) < 0) p.mode = "dhcp-client";
    // A spare port is usually a BMC cable: it must not become the box's way out
    // unless you mean it, so Default route starts unticked there.
    if (!guardedPort) p.default_route = false;
    var why = guardedPort ? "People reach this box through this port, so a change that could cut them off undoes itself after 3 minutes unless someone presses Keep." :
      !i.carrier && !i.wireless ? "Nothing is plugged in, so the settings are saved and start when a cable is. Use Gateway, DNS and Default route for a network you\u2019ll reach the box through later; leave them empty for a cable to a BMC." :
      "Use Gateway, DNS and Default route for a network you\u2019ll reach the box through; leave them empty for a cable to a BMC.";
    return '<form class="form-row port-form" data-guarded="' + (guardedPort ? 1 : 0) + '" style="margin-top:12px;align-items:flex-end;flex-wrap:wrap">' +
      fieldsHtml(p, { modes: modes }) +
      '<button type="submit"' + (busy[i.name] ? " disabled" : "") + ">Apply</button>" +
      '<button type="button" class="secondary" data-act="cancel-edit">' + (guardedPort ? "Cancel" : "Reset") + "</button>" +
      (!guardedPort ? '<button type="button" class="secondary" data-act="scan"' + (busy[i.name] || !i.addresses.length ? " disabled" : "") + ">Find BMCs</button>" : "") + "</form>" +
      '<p class="hint">' + (src ? "Changes the connection <b>" + esc(src.name) + "</b>. " : "") + why + "</p>";
  }

  // Saved connections (NetworkManager profiles), for administrators.
  function profilesPanel() {
    if (!data.admin || !nmcli) return "";
    var ps = data.profiles || [];
    var h = '<section class="panel" id="profiles"><div class="panel-head"><h2>Saved connections</h2><span class="tb-spacer"></span>' +
      '<button type="button" data-pact="new"' + (profEdit ? " disabled" : "") + ">Add connection</button></div>" +
      '<p class="hint" style="margin-top:0">NetworkManager\u2019s connection profiles. A port uses one at a time; <b>Use</b> switches a port to another.' +
      " Profiles called webconsole-\u2026 are the quick BMC settings above.</p>";
    var pn = notes._profiles;
    if (pn) h += '<p class="' + (pn.ok ? "hint" : "error") + '">' + esc(pn.text) + "</p>";
    if (profEdit === "new") h += profileForm(null);
    h += ps.length ? '<table class="hosts"><thead><tr><th>Name</th><th>Port</th><th>Settings</th><th>Status</th><th></th></tr></thead><tbody>' + ps.map(function (p) {
      var row = "<tr><td>" + profBadge(p.name) + "</td><td>" + (p.iface ? "<code>" + esc(p.iface) + "</code>" : p.mac ? '<span class="muted" title="Tied to this adapter">' + esc(p.mac) + "</span>" : '<span class="muted">any</span>') +
        "</td><td>" + esc(profSummary(p)) + (p.autoconnect ? "" : ' <span class="muted">(manual)</span>') + "</td><td>" +
        (p.active ? '<span class="badge free">active on ' + esc(p.device) + "</span>" : '<span class="muted">not active</span>') +
        '</td><td class="row-actions">' +
        '<button class="secondary" data-pact="edit" data-uuid="' + esc(p.uuid) + '"' + (profEdit ? " disabled" : "") + ">Edit</button> " +
        (p.active ? '<button class="secondary" data-pact="down" data-uuid="' + esc(p.uuid) + '">Turn off</button> ' :
          !(data.interfaces || []).some(function (i) { return !!i.wireless === (p.type === "wifi"); }) ? '<span class="muted">no ' + (p.type === "wifi" ? "Wi-Fi" : "Ethernet") + " port</span> " :
          '<span class="use-pick"><select data-use="' + esc(p.uuid) + '">' + (data.interfaces || []).filter(function (i) { return !!i.wireless === (p.type === "wifi"); }).map(function (i) {
            return '<option value="' + esc(i.name) + '"' + (p.iface === i.name ? " selected" : "") + ">" + esc(i.name) + "</option>";
          }).join("") + '</select><button class="secondary" data-pact="up" data-uuid="' + esc(p.uuid) + '">Use</button></span> ') +
        '<button class="secondary" data-pact="delete" data-uuid="' + esc(p.uuid) + '" title="Delete this connection">\u2715</button></td></tr>';
      if (profEdit === p.uuid) row += '<tr><td colspan="5">' + profileForm(p) + "</td></tr>";
      return row;
    }).join("") + "</tbody></table>" : '<p class="muted">No connections saved.</p>';
    return h + "</section>";
  }
  function profileForm(p) {
    return '<form class="form-row profile-form" data-uuid="' + esc(p ? p.uuid : "") + '" style="margin:8px 0 12px;align-items:flex-end;flex-wrap:wrap">' +
      fieldsHtml(p, { profile: true }) +
      '<button type="submit">' + (p ? "Save" : "Add") + "</button>" +
      '<button type="button" class="secondary" data-pact="cancel">Cancel</button></form>';
  }

  // Ask the box how a change looks from here, confirm, apply, and handle a
  // change that cuts this page off.
  function guarded(url, body, label, done) {
    var q = Object.assign({}, body, { dry_run: true });
    return api("POST", url, q).then(function (v) {
      var forGood = noUndo && v.guarded;
      // Name the other people this can cut off (the box knows who comes in where).
      var others = (v.protected || []).filter(function (x) { return x !== "uplink" && x !== "default route" && x.indexOf("you ") !== 0; });
      if (others.length) v.message += "\n\nAlso logged in through it: " + others.join(", ") + ".";
      var text = label + "\n\n" + v.message;
      if (forGood) text = "\u26a0 " + label + "\n\n" + v.message.replace(/,? ?(or|and press Keep, or) the old settings come back after [^.]*\./, ".") +
        "\n\nMoving the box is ticked: this change stays even if this page loses the box. If it\u2019s wrong, you\u2019ll need a screen and keyboard on the box to fix it.\n\nApply it for good?";
      else if (v.guarded && v.level === "warn") text = "\u26a0 " + text + "\n\nApply it?";
      else text += "\n\nApply it?";
      if (!confirm(text)) return null;
      if (forGood) { body = Object.assign({}, body, { no_undo: true }); noUndo = false; }
      return api("POST", url, body).then(function (d) {
        if (d.pending && d.level === "info") autoKeep(d.pending.id);
        else if (d.pending && window.WCNetPending) window.WCNetPending();
        return d;
      }, function (e) {
        if (forGood && /fetch|network|Failed/i.test(e.message)) throw new Error("This page lost the box, as expected. The change stays; reach the box on its new network.");
        if (v.guarded && /fetch|network|Failed/i.test(e.message)) {
          throw new Error("This page lost the box, as expected for this change." + (v.new_url ? " Open " + v.new_url + " within 3 minutes and press Keep." :
            " Reach it at its new address within 3 minutes and press Keep.") + " Otherwise the old settings come back.");
        }
        throw e;
      });
    });
  }
  function autoKeep(id) {
    var tries = 0;
    (function again() {
      setTimeout(function () {
        api("POST", "api/netpending/keep").then(function () { load(); if (window.WCNetPending) window.WCNetPending(); },
          function () { if (++tries < 10) again(); else if (window.WCNetPending) window.WCNetPending(); });
      }, 3000);
    })();
  }

  function profBadge(name) { return '<span class="badge profile-name" title="Saved connection (NetworkManager profile)">' + esc(name) + "</span>"; }

  function card(i) {
    var users = i.in_use || [];
    var editable = nmcli && !i.uplink && !users.length && i.nm_managed !== false;
    var h = '<section class="panel iface" data-iface="' + esc(i.name) + '">';
    h += '<div class="panel-head"><h2>' + esc(i.name) + ' <span class="muted">' + esc(i.mac || "") + "</span></h2>" +
      '<span><span class="badge ' + (i.carrier ? "free" : "busy") + '">' + (i.carrier ? "link up" + (i.speed && i.speed > 0 ? " " + i.speed + " Mb/s" : "") : "no link") + "</span>" +
      (i.uplink ? ' <span class="badge">uplink: how you reach this box</span>' : "") +
      (!i.uplink && users.length ? ' <span class="badge">in use by the web page</span>' : "") +
      (i.wireless ? ' <span class="badge">wireless</span>' : "") + "</span></div>";
    h += '<div class="port-sub">Addresses: ' + (i.addresses.length ? i.addresses.map(function (a) { return "<code>" + esc(a) + "</code>"; }).join(" ") : "none") +
      (i.mode && !(i.mode === "other" && activeProfile(i.name)) ? " · Mode: " + esc(MODE_LABEL[i.mode] || i.mode) + (i.mode === "other" && i.connection ? " (<code>" + esc(i.connection) + "</code>)" : "") : "") +
      (i.addresses.length && scanOn ? ' <a class="btn secondary scan-link" href="scan.html?iface=' + encodeURIComponent(i.name) + '" title="Open the scanner on this port\u2019s subnet">Scanner</a>' : "") + "</div>";
    var prof = activeProfile(i.name);
    var prot = data.protected && data.protected[i.name];
    var guardedPort = !!(i.uplink || users.length || prot);
    var adminEdit = data.admin && nmcli && i.nm_managed !== false;
    if (prof) h += '<div class="port-sub">Connection: ' + profBadge(prof.name) + " " + esc(profSummary(prof)) + "</div>";
    else if (i.saved && i.saved.autoconnect) h += '<div class="port-sub">Saved for this port: ' + profBadge(i.saved.name) + " " + esc(profSummary(i.saved)) +
      ' <span class="muted">(' + (i.wireless ? "joins when the network is in range" : i.carrier ? "not active" : "starts when a cable is plugged in") + ")</span></div>";
    else if (i.saved) h += '<div class="port-sub muted">Off. ' + profBadge(i.saved.name) + " keeps its settings (" + esc(profSummary(i.saved)) + ") for when you pick a mode.</div>";
    // Only the ports people reach the box through hide their settings behind Edit.
    if (adminEdit && guardedPort && !editing[i.name]) {
      h += '<div class="form-row" style="margin-top:10px"><button type="button" class="secondary" data-act="edit"' + (busy[i.name] ? " disabled" : "") + ">Edit</button>" +
        (editable ? ' <button type="button" class="secondary" data-act="scan"' + (busy[i.name] || !i.addresses.length ? " disabled" : "") + ">Find BMCs</button>" : "") + "</div>";
    } else if (adminEdit) {
      h += portForm(i, prof, guardedPort);
    } else if (editable) {
      var mode = ["dhcp-server", "static", "dhcp-client", "off"].indexOf(i.mode) >= 0 ? i.mode : "dhcp-server";
      var addr = i.profile_addresses || (mode === "dhcp-server" ? "192.168.100.1/24" : "");
      h += '<form class="form-row iface-form" style="margin-top:12px;align-items:flex-end">' +
        '<label>Mode <select name="mode">' +
          MODE_ORDER.map(function (m) {
            return '<option value="' + m + '"' + (m === mode ? " selected" : "") + ">" + MODE_LABEL[m] + "</option>";
          }).join("") + "</select></label>" +
        '<label class="addr-field">This box\u2019s address on the port <input name="addresses" size="28" value="' + esc(addr) + '" placeholder="192.168.0.1/24"></label>' +
        '<button type="submit"' + (busy[i.name] ? " disabled" : "") + ">Apply</button>" +
        '<button type="button" class="secondary" data-act="cancel-edit">Reset</button>' +
        '<button type="button" class="secondary" data-act="scan"' + (busy[i.name] || !i.addresses.length ? " disabled" : "") + ">Find BMCs</button>" +
        "</form>";
    } else if (i.nm_managed === false) {
      h += '<p class="hint">NetworkManager doesn\u2019t manage this port (it\u2019s set up elsewhere, e.g. /etc/network/interfaces or netplan), so it can\u2019t be changed here.</p>';
    } else if (i.uplink) {
      h += '<p class="hint">Left alone on purpose. Changing it could cut you off from this box' + (data.admin ? "" : " (administrators can change it)") + ".</p>";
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
  // A changed form on a port holds off the page's refresh until it's applied or reset.
  function markEdited(f) {
    var card = f.closest(".iface");
    if (!card) return;
    var mark = function () { editing[card.getAttribute("data-iface")] = true; };
    f.addEventListener("change", mark);
    f.addEventListener("input", mark);
  }
  // What's typed in open forms survives a redraw (the page refreshes every few seconds).
  function formKey(f) {
    var card = f.closest(".iface");
    if (card) return editing[card.getAttribute("data-iface")] ? "port:" + card.getAttribute("data-iface") : null;
    return f.classList.contains("profile-form") ? "prof:" + f.getAttribute("data-uuid") : null;
  }
  function keepForms() {
    var out = {};
    Array.prototype.forEach.call(document.querySelectorAll("#ifaces form"), function (f) {
      var k = formKey(f);
      if (!k) return;
      out[k] = Array.prototype.map.call(f.elements, function (el) {
        return [el.name, el.type === "checkbox" ? el.checked : el.value];
      }).filter(function (x) { return x[0]; });
    });
    return out;
  }
  function restoreForms(kept) {
    Array.prototype.forEach.call(document.querySelectorAll("#ifaces form"), function (f) {
      var vals = kept[formKey(f)];
      if (!vals) return;
      vals.forEach(function (x) {
        var el = f.elements.namedItem(x[0]);
        if (!el || el.type === "password" && !x[1]) return;
        if (el.type === "checkbox") el.checked = x[1]; else el.value = x[1];
      });
    });
  }
  function render() {
    if (!data) return;
    if (!data.interfaces.length) {
      $("ifaces").innerHTML = '<section class="panel"><p class="muted">No network adapters found.</p></section>';
      return;
    }
    var pre = data.nmcli ? "" : '<section class="panel"><p class="error">NetworkManager (nmcli) isn\u2019t installed, so ports can only be viewed here, not changed. AlmaLinux has it by default; on Debian install network-manager and let it manage the spare ports.</p></section>';
    var mdns = data.mdns_name ? '<p class="hint" style="margin:0 0 6px">On a new network, open <b>https://' + esc(data.mdns_name) + '/</b> from a computer on the same network to find this box without knowing its address (where the network allows mDNS).</p>' : "";
    var moving = data.admin && nmcli ? '<section class="panel">' + mdns + '<label class="tb-check" title="For when you are about to take the box to another network">' +
      '<input type="checkbox" id="no-undo"' + (noUndo ? " checked" : "") + "> <b>Moving the box:</b> apply the next change for good, even if it cuts this page off (no 3-minute undo)</label></section>" : "";
    var kept = keepForms();
    // Saved connections sit just above the uplink port (at the end when there's none).
    var cards = data.interfaces.map(card);
    var up = data.interfaces.findIndex(function (i) { return i.uplink; });
    cards.splice(up < 0 ? cards.length : up, 0, profilesPanel());
    $("ifaces").innerHTML = pre + moving + cards.join("");
    restoreForms(kept);
    Array.prototype.forEach.call(document.querySelectorAll(".port-form, .profile-form"), function (f) {
      f.addEventListener("change", function (ev) {
        if (ev.target.name === "pick" && ev.target.value !== "") {
          var n = wifiScan.networks[+ev.target.value];
          if (n) { f.ssid.value = n.ssid; f.security.value = secOf(n.security); f.hidden.checked = false; }
          ev.target.value = "";
        }
        if (ev.target === f.mode && f.mode.value === "dhcp-server" && !f.addresses.value) f.addresses.value = "192.168.100.1/24";
        if (f.classList.contains("profile-form") && !f.getAttribute("data-uuid") && f.autoconnect) {
          if (ev.target === f.autoconnect) newAcTouched = true;
          else if (!newAcTouched && (ev.target === f.iface || ev.target.name === "type")) {
            var t = f.elements.namedItem("type");
            f.autoconnect.checked = !(t && t.value === "ethernet" && !f.iface.value);
          }
        }
        syncFields(f);
      });
      markEdited(f);
      syncFields(f);
    });
    var nu = $("no-undo");
    if (nu) nu.addEventListener("change", function () { noUndo = nu.checked; });
    var last = data.last_change;
    if (last && Date.now() / 1000 - last.time < 600 && !data.pending) {
      $("ifaces").insertAdjacentHTML("afterbegin", '<section class="panel"><p class="' + (last.ok ? "hint" : "error") + '" style="margin:0">' + esc(last.text) + "</p></section>");
    }
    Array.prototype.forEach.call(document.querySelectorAll(".iface-form"), function (f) {
      var sync = function () { f.querySelector(".addr-field").hidden = ["dhcp-client", "off"].indexOf(f.mode.value) >= 0; };
      f.mode.addEventListener("change", function () {
        if (f.mode.value === "dhcp-server" && !f.addresses.value) f.addresses.value = "192.168.100.1/24";
        sync();
      });
      markEdited(f);
      sync();
    });
  }

  function load() {
    return api("GET", "api/net").then(function (d) {
      data = d;
      nmcli = d.nmcli;
      // Redraw unless someone is typing in a form or has a menu open; open
      // forms keep what's in them (keepForms).
      var typing = document.activeElement && document.activeElement.closest && document.activeElement.closest("form");
      if (!typing && !document.querySelector("#ifaces details[open]")) render();
    }).catch(function (e) {
      $("ifaces").innerHTML = '<section class="panel"><p class="error">' + esc(e.message) + "</p></section>";
    });
  }

  $("ifaces").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var f = ev.target;
    var quickServer = f.classList.contains("port-form") && f.getAttribute("data-guarded") !== "1" && f.mode.value === "dhcp-server";
    if (!quickServer && (f.classList.contains("port-form") || f.classList.contains("profile-form"))) return submitFull(f);
    var name = f.closest(".iface").getAttribute("data-iface");
    var body = { mode: f.mode.value, addresses: f.addresses.value.trim() };
    if (!confirm("Set " + name + " to " + MODE_LABEL[body.mode] + (body.addresses && ["static", "dhcp-server"].indexOf(body.mode) >= 0 ? " with " + body.addresses : "") + "?")) return;
    busy[name] = true;
    notes[name] = { text: body.mode === "dhcp-server" ? "Checking the port for another DHCP server, then applying\u2026 (about 15 s)" : "Applying\u2026", ok: true };
    delete scans[name];
    render();
    api("POST", "api/net/" + encodeURIComponent(name), body).then(function (d) {
      notes[name] = { text: d.message, ok: true };
      editing[name] = false;
    }).catch(function (e) {
      notes[name] = { text: e.message, ok: false };
    }).then(function () { busy[name] = false; return load(); });
  });
  function submitFull(f) {
    var body = readFields(f);
    var port = f.classList.contains("port-form") ? f.closest(".iface").getAttribute("data-iface") : null;
    var uuid = f.getAttribute("data-uuid");
    var url = port ? "api/netport/" + encodeURIComponent(port) : "api/netprofiles" + (uuid ? "/" + encodeURIComponent(uuid) : "");
    var label = port ? "Set " + port + " to " + MODE_LABEL[body.mode] + (body.addresses && body.mode !== "dhcp-client" && body.mode !== "off" ? " " + body.addresses : "") +
      (body.gateway ? " via " + body.gateway : "") + "?" : (uuid ? "Save " : "Add ") + (body.name || "the connection") + "?";
    var key = port || "profiles";
    busy[key] = true;
    guarded(url, body, label).then(function (d) {
      if (!d) return;
      var text = d.pending ? (d.level === "warn" ? "Applying. " + d.assessment : "Applying; this page keeps the change once it can still reach the box.") : d.message;
      if (port) { notes[port] = { text: text, ok: true }; editing[port] = false; }
      else { profEdit = null; flash(text, true); }
    }).catch(function (e) {
      if (port) notes[port] = { text: e.message, ok: false }; else flash(e.message, false);
    }).then(function () {
      busy[key] = false;
      if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
      return load();
    });
  }
  // The result lives in wifiScan and is drawn by fieldsHtml, so the page's
  // refresh can't wipe it.
  function findNetworks(b) {
    var f = b.closest("form");
    var dev = f.iface.value || ((data.interfaces || []).filter(function (i) { return i.wireless; })[0] || {}).name;
    wifiScan = { state: "busy", networks: [], error: "" };
    if (!dev) wifiScan = { state: "", networks: [], error: "This box has no Wi-Fi port." };
    render();
    if (!dev) return;
    api("GET", "api/netwifi/" + encodeURIComponent(dev)).then(function (d) {
      wifiScan = { state: "done", networks: d.networks || [], error: "" };
    }, function (e) {
      wifiScan = { state: "", networks: [], error: e.message };
    }).then(render);
  }
  function secOf(text) {
    text = text || "";
    if (/802\.1X/i.test(text)) return "wpa-eap";
    if (/WPA3/i.test(text) && !/WPA2|WPA1/i.test(text)) return "sae";
    if (/WPA|WEP/i.test(text)) return "wpa-psk";
    return "none";
  }
  function flash(text, ok) { notes._profiles = { text: text, ok: ok }; }
  function profAction(b) {
    var act = b.getAttribute("data-pact"), uuid = b.getAttribute("data-uuid");
    var p = (data.profiles || []).filter(function (x) { return x.uuid === uuid; })[0];
    if (act === "new" || act === "cancel" || act === "edit") wifiScan = { state: "", networks: [], error: "" };
    if (act === "new") { profEdit = "new"; newAcTouched = false; render(); return; }
    if (act === "cancel") { profEdit = null; render(); return; }
    if (act === "edit") { profEdit = uuid; render(); return; }
    if (!p) return;
    var req;
    if (act === "delete") {
      if (!confirm("Delete the saved connection " + p.name + "?")) return;
      req = api("DELETE", "api/netprofiles/" + encodeURIComponent(uuid) + "/delete");
    } else if (act === "up") {
      var port = document.querySelector('select[data-use="' + uuid + '"]').value;
      req = guarded("api/netprofiles/" + encodeURIComponent(uuid) + "/up", { iface: port }, "Use " + p.name + " on " + port + "?");
    } else if (act === "down") {
      req = guarded("api/netprofiles/" + encodeURIComponent(uuid) + "/down", {}, "Turn off " + p.name + " on " + p.device + "?");
    }
    if (!req) return;
    delete notes._profiles;
    b.disabled = true;
    req.then(function (d) {
      if (d) flash(d.pending ? (d.level === "warn" ? "Applying. " + d.assessment : "Applying; this page keeps the change once it can still reach the box.") : d.message, true);
    }).catch(function (e) { flash(e.message, false); }).then(load);
  }

  $("ifaces").addEventListener("click", function (ev) {
    var pb = ev.target.closest("button[data-pact]");
    if (pb) { profAction(pb); return; }
    var ws = ev.target.closest("button[data-act=wifi-scan]");
    if (ws) { findNetworks(ws); return; }
    var eb = ev.target.closest("button[data-act=edit], button[data-act=cancel-edit]");
    if (eb) {
      var nm = eb.closest(".iface").getAttribute("data-iface");
      editing[nm] = eb.getAttribute("data-act") === "edit";
      render();
      return;
    }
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
  window.WCNetChanged = function () { load(); };
  load();
  setInterval(function () { if (!document.hidden && !Object.keys(busy).some(function (k) { return busy[k]; })) load(); }, 5000);
})();
