// Network scanner page: scan one subnet on demand and act on what answered.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var info = null, last = null, poll = null, rechecking = {}, proxyOn = false;
  var PORT_NAME = { 22: "SSH", 23: "Telnet", 80: "HTTP", 443: "HTTPS", 2200: "SSH (IBM)", 3389: "RDP", 5900: "VNC",
                    8080: "HTTP", 8443: "HTTPS" };
  var UDP_NAME = { 623: "IPMI", 67: "DHCP server", 137: "NetBIOS" };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  // Date and time, e.g. "Dec 30, 2026, 4:41:58 PM" in the browser's own format.
  function stamp(t) {
    return new Date(t * 1000).toLocaleString(undefined, { year: "numeric", month: "short", day: "numeric", hour: "numeric", minute: "2-digit", second: "2-digit" });
  }
  function api(method, path, body) {
    return fetch(path, {
      method: method, credentials: "same-origin",
      headers: body ? { "Content-Type": "application/json" } : {},
      body: body ? JSON.stringify(body) : undefined
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) { var e = new Error(d.error || ("HTTP " + r.status)); e.status = r.status; e.data = d; throw e; }
        return d;
      });
    });
  }
  function msg(text, error) {
    var m = $("scan-msg");
    m.hidden = !text;
    m.textContent = text || "";
    m.className = error ? "error" : "hint";
  }

  // ------------------------------------------------------------------ subnet picker
  function fillSubnets() {
    var sel = $("scan-subnet");
    var opts = info.subnets.map(function (s, i) {
      var off = s.lan && !info.admin;
      return '<option value="' + i + '"' + (off ? " disabled" : "") + ">" + esc(s.iface + " \u00b7 " + s.scan) +
        (s.lan ? " (LAN" + (info.admin ? "" : ", administrators only") + ")" : " (spare port)") + "</option>";
    });
    opts.push('<option value="custom">Other subnet or address\u2026</option>');
    sel.innerHTML = opts.join("");
    var first = info.subnets.findIndex(function (s) { return !s.lan; });
    var want = new URLSearchParams(location.search).get("iface");
    if (want) info.subnets.forEach(function (s, i) { if (s.iface === want && (!s.lan || info.admin)) first = i; });
    sel.value = first >= 0 ? String(first) : "custom";
    syncPicker();
    $("scan-help").innerHTML = "Checks TCP " + info.tcp_ports.join(", ") + " and UDP 623 (IPMI), 67 (DHCP) and 137 (NetBIOS name) on every address, " +
      "then reads MACs, vendors and names. Up to /" + info.max_prefix + " (1022 addresses); \u201cOther\u201d also takes ranges like 192.168.0.10-50 and lists separated by commas. It runs once, only when you press Scan." +
      (info.admin ? " Scanning the LAN can set off an intrusion detection system: tell the network team first." :
        " Console users can scan the subnets of spare ports; LAN scans are for administrators.");
  }
  function syncPicker() {
    $("cidr-field").hidden = $("scan-subnet").value !== "custom";
  }
  function chosen() {
    var v = $("scan-subnet").value;
    if (v === "custom") return { cidr: $("scan-cidr").value.trim() };
    var s = info.subnets[+v];
    return { cidr: s.scan, iface: s.iface };
  }

  // ------------------------------------------------------------------ results
  function actions(h) {
    var b = [];
    var ports = h.ports, udp = h.udp;
    if (ports.indexOf(22) >= 0) b.push('<button data-do="ssh" data-port="22">SSH</button>');
    if (ports.indexOf(2200) >= 0) b.push('<button data-do="ssh" data-port="2200" class="secondary">SSH :2200</button>');
    if (ports.indexOf(23) >= 0) b.push('<button data-do="telnet" class="secondary">Telnet</button>');
    if (udp.indexOf(623) >= 0) b.push('<button data-do="ipmi">IPMI SOL</button>');
    var web = [443, 8443, 80, 8080].filter(function (p) { return ports.indexOf(p) >= 0; })[0];
    if (web && proxyOn) b.push(window.WCWebButton('data-port="' + web + '"'));
    else if (web) b.push('<a class="btn secondary" target="_blank" rel="noopener" href="' + esc(webUrl(h.ip, web)) +
      '" title="Opens from your computer, so it only works if your computer can reach this address">Web</a>');
    b.push('<button data-do="save" class="secondary" title="Open the New connection form filled in with this host">Save\u2026</button>');
    b.push('<button data-do="recheck" class="secondary" title="Probe this host again"' + (rechecking[h.ip] ? " disabled" : "") + ">" +
      (rechecking[h.ip] ? "Checking\u2026" : "Re-check") + "</button>");
    return b.join(" ");
  }
  function webUrl(ip, port) {
    var https = port === 443 || port === 8443;
    return (https ? "https://" : "http://") + ip + ((port === 443 || port === 80) ? "" : ":" + port) + "/";
  }
  function portBadges(h) {
    var out = h.ports.map(function (p) {
      var label = p + (PORT_NAME[p] ? " " + PORT_NAME[p] : "");
      if ([80, 443, 8080, 8443].indexOf(p) >= 0) {
        return proxyOn ? '<a class="badge port-badge" href="#" data-web="' + p + '" title="Open this port (directly if your computer is on its network, otherwise through this box)">' + esc(label) + "</a>" :
          '<a class="badge port-badge" target="_blank" rel="noopener" href="' + esc(webUrl(h.ip, p)) + '" title="Opens from your computer">' + esc(label) + "</a>";
      }
      return '<span class="badge port-badge">' + esc(label) + "</span>";
    });
    h.udp.forEach(function (p) {
      out.push('<span class="badge port-badge ' + (p === 623 ? "kind-ipmi" : "") + '">' + esc(p + "/udp " + (UDP_NAME[p] || "")) + "</span>");
    });
    return out.join(" ") || '<span class="muted">none (but it answered)</span>';
  }

  function render() {
    var s = last;
    if (!s) { $("results-panel").hidden = true; return; }
    $("results-panel").hidden = false;
    var running = s.state === "running";
    $("results-sub").textContent = s.cidr + " \u00b7 " + (running ? "scanning" : s.state) + " \u00b7 " + s.hosts.length + " host" +
      (s.hosts.length === 1 ? "" : "s") + " \u00b7 by " + s.user + " at " + stamp(s.started);
    if (!s.hosts.length) {
      $("results").innerHTML = '<p class="muted">' + (running ? "Nothing yet\u2026" : "Nothing answered. Check the cable, the port's mode and address on the Network Connections page, or the subnet.") + "</p>";
    } else {
      $("results").innerHTML = '<table class="hosts scan-table"><thead><tr><th>Address</th><th>MAC</th><th>Vendor</th><th>Hostname</th><th>NetBIOS</th><th>Open ports</th><th></th></tr></thead><tbody>' +
        s.hosts.map(function (h) {
          return '<tr data-ip="' + esc(h.ip) + '"><td><code>' + esc(h.ip) + "</code>" +
            (h.noanswer ? '<br><span class="error">no answer at ' + esc(stamp(h.noanswer)) + "</span>" :
              h.rechecked ? '<br><span class="muted">checked ' + esc(stamp(h.rechecked)) + "</span>" : "") +
            "</td><td><code>" + esc(h.mac) + "</code></td><td>" + esc(h.vendor) + "</td><td>" + esc(h.hostname) + "</td><td>" +
            esc(h.netbios) + "</td><td>" + portBadges(h) + '</td><td class="row-actions">' + (running ? "" : actions(h)) + "</td></tr>";
        }).join("") + "</tbody></table>";
    }
    if (s.notes && s.notes.length) $("results").innerHTML += '<p class="hint">' + s.notes.map(esc).join("<br>") + "</p>";
    if (s.error) $("results").innerHTML += '<p class="error">' + esc(s.error) + "</p>";
  }

  function showProgress(s) {
    var running = s && s.state === "running";
    $("scan-progress").hidden = !running;
    $("scan-go").disabled = running;
    $("scan-stop").hidden = !running;
    if (running) {
      var pct = s.total ? Math.floor(s.done * 100 / s.total) : 0;
      $("scan-bar").value = pct;
      $("scan-text").textContent = "Scanning " + s.cidr + "\u2026 " + pct + "% (" + s.hosts.length + " found so far)";
    }
  }

  function watch() {
    clearTimeout(poll);
    api("GET", "api/scan").then(function (d) {
      last = d.scan;
      showProgress(last);
      render();
      if (last && last.state === "running") poll = setTimeout(watch, 700);
    }).catch(function (e) { msg(e.message, true); });
  }

  function start(confirmLan) {
    var body = chosen();
    if (!body.cidr) { msg("Enter a subnet (192.168.0.0/24), a range (192.168.0.10-50) or an address.", true); return; }
    if (confirmLan) body.confirm_lan = true;
    msg("");
    api("POST", "api/scan", body).then(function (d) {
      last = d.scan;
      showProgress(last);
      render();
      poll = setTimeout(watch, 500);
    }).catch(function (e) {
      if (e.status === 409 && e.data && e.data.confirm_lan) {
        if (confirm("Scan " + body.cidr + "?\n\nThis reaches the LAN, not just a spare port. A sweep of many addresses can set off an " +
                    "intrusion detection system, which may block this box or shut its switch port. Tell the network team first if you're not sure.")) {
          start(true);
        }
        return;
      }
      msg(e.message, true);
    });
  }

  function connect(kind, ip, port) {
    var body = { kind: kind, host: ip };
    if (port) body.port = port;
    if (kind !== "telnet") {
      var u = prompt((kind === "ipmi" ? "BMC user name for " : "User name for ") + ip + " (the password is asked in the terminal):",
                     kind === "ipmi" ? "admin" : "root");
      if (!u) return;
      body.user = u;
    }
    api("POST", "api/connect", body).then(function (d) {
      window.open("term.html?target=" + encodeURIComponent(d.target.id), "webconsole-t-" + d.target.id);
    }).catch(function (e) { msg(e.message, true); });
  }

  function openWeb(ip, port, how) {
    var h = last && last.hosts ? last.hosts.filter(function (x) { return x.ip === ip; })[0] : null;
    window.WCOpenWeb(port === 443 || port === 8443 ? "https" : "http", ip, port,
                     (h && (h.hostname || h.netbios)) || ip, how || "auto");
  }
  $("results").addEventListener("click", function (ev) {
    var a = ev.target.closest("a[data-web]");
    if (a) {
      ev.preventDefault();
      openWeb(a.closest("[data-ip]").getAttribute("data-ip"), +a.getAttribute("data-web"));
      return;
    }
    var wb = ev.target.closest("button[data-web-how]");
    if (wb) {
      var menu = wb.closest("details");
      if (menu) menu.open = false;
      openWeb(wb.closest("[data-ip]").getAttribute("data-ip"), +wb.getAttribute("data-port"), wb.getAttribute("data-web-how"));
      return;
    }
    var b = ev.target.closest("button[data-do]");
    if (!b) return;
    var ip = b.closest("tr").getAttribute("data-ip");
    var h = last.hosts.filter(function (x) { return x.ip === ip; })[0];
    var what = b.getAttribute("data-do");
    if (what === "ssh") return connect("ssh", ip, +b.getAttribute("data-port"));
    if (what === "telnet") return connect("telnet", ip);
    if (what === "ipmi") return connect("ipmi", ip);
    if (what === "save") {
      var kind = h.udp.indexOf(623) >= 0 ? "ipmi" : h.ports.indexOf(22) >= 0 ? "ssh" : h.ports.indexOf(2200) >= 0 ? "ssh:2200" :
        h.ports.indexOf(23) >= 0 ? "telnet" : "ssh";
      var parts = kind.split(":");
      location.href = "./#new=" + parts[0] + ":" + encodeURIComponent(ip) + (parts[1] ? ":" + parts[1] : "");
      return;
    }
    if (what === "recheck") {
      rechecking[ip] = true;
      render();
      api("POST", "api/scan/recheck", { ip: ip }).then(function (d) {
        if (d.scan) last = d.scan;
      }).catch(function (e) { msg(e.message, true); }).then(function () {
        delete rechecking[ip];
        render();
      });
    }
  });
  // ------------------------------------------------------------------ saved scans
  var saved = [];
  var sform = $("saved-form");
  function growNotes() {
    var n = sform.notes;
    n.style.height = "auto";
    n.style.height = n.scrollHeight + 2 + "px";
  }
  function showSaved(s, target) {
    sform.reset();
    $("saved-msg").textContent = "";
    sform.id.value = s ? s.id : "";
    sform.name.value = s ? s.name : "";
    sform.target.value = s ? s.target : (target || "");
    sform.notes.value = s ? s.notes : "";
    sform.hidden = false;
    growNotes();
    (sform.name.value ? sform.notes : sform.name).focus();
    $("saved-panel").scrollIntoView({ block: "nearest" });
  }
  function loadSaved() {
    return api("GET", "api/scans").then(function (d) {
      saved = d.scans || [];
      $("saved").innerHTML = saved.length ? saved.map(function (s) {
        return '<div class="port target" data-sid="' + esc(s.id) + '"><div class="port-main">' +
          '<div class="port-title">' + esc(s.name) + " <code>" + esc(s.target) + "</code>" +
          (s.can_edit ? "" : ' <span class="badge" title="Saved by an administrator. Only administrators can edit or delete it.">admin</span>') +
          "</div>" + (s.notes ? '<div class="port-sub target-notes">' + esc(s.notes) + "</div>" : "") + "</div>" +
          '<div class="port-actions"><button data-sact="scan">Scan</button>' +
          (s.can_edit ? '<button data-sact="edit" class="secondary">Edit</button><button data-sact="delete" class="secondary">\u2715</button>' : "") +
          "</div></div>";
      }).join("") : '<p class="muted">None yet. Use \u201cSave\u2026\u201d next to Scan, or \u201cNew saved scan\u201d.</p>';
    }).catch(function (e) { $("saved").innerHTML = '<p class="error">' + esc(e.message) + "</p>"; });
  }
  $("saved").addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-sact]");
    if (!b) return;
    var s = saved.filter(function (x) { return x.id === b.closest("[data-sid]").getAttribute("data-sid"); })[0];
    if (!s) return;
    var act = b.getAttribute("data-sact");
    if (act === "scan") {
      $("scan-subnet").value = "custom";
      syncPicker();
      $("scan-cidr").value = s.target;
      start(false);
      window.scrollTo({ top: 0, behavior: "smooth" });
    } else if (act === "edit") {
      showSaved(s);
    } else if (act === "delete" && confirm("Delete the saved scan \u201c" + s.name + "\u201d?")) {
      api("DELETE", "api/scans/" + encodeURIComponent(s.id)).then(loadSaved).catch(function (e) { alert(e.message); });
    }
  });
  sform.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var id = sform.id.value;
    api(id ? "PUT" : "POST", "api/scans" + (id ? "/" + encodeURIComponent(id) : ""),
        { name: sform.name.value, target: sform.target.value, notes: sform.notes.value }).then(function () {
      sform.hidden = true;
      return loadSaved();
    }).catch(function (e) { $("saved-msg").textContent = e.message; });
  });
  sform.notes.addEventListener("input", growNotes);
  $("saved-cancel").addEventListener("click", function () { sform.hidden = true; });
  $("saved-new").addEventListener("click", function () { showSaved(null); });
  $("scan-save").addEventListener("click", function () { showSaved(null, chosen().cidr); });
  loadSaved();

  $("scan-form").addEventListener("submit", function (ev) { ev.preventDefault(); start(false); });
  $("scan-stop").addEventListener("click", function () { api("POST", "api/scan/cancel").then(watch); });
  $("scan-subnet").addEventListener("change", syncPicker);

  fetch("api/meta", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (m) {
    $("who").textContent = m.user + (m.admin ? " (admin)" : "");
    $("footer").textContent = "webconsole " + m.version;
    if (m.webproxy && !proxyOn) { proxyOn = true; render(); }
  });
  api("GET", "api/scan").then(function (d) {
    info = d;
    fillSubnets();
    last = d.scan;
    showProgress(last);
    render();
    if (last && last.state === "running") poll = setTimeout(watch, 700);
  }).catch(function (e) { msg(e.message, true); });
})();
