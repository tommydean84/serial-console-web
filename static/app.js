// Port picker page.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var FIELDS = ["baud", "data_bits", "parity", "stop_bits", "flow"];
  var STORE = "webconsole.settings";
  var meta = null;
  var selected = {};

  function updateMulti() {
    var ids = Object.keys(selected);
    var b = $("open-multi");
    b.disabled = ids.length === 0;
    b.textContent = ids.length ? "Open " + ids.length + " selected together" : "Open selected together";
  }

  // Admins take control from console users and anyone from their own other
  // tab; otherwise the owner is asked (same rule as the server).
  function mayForce(c) {
    var m = (window.WC && window.WC.meta) || {};
    return !c || c.user === m.user || (!!m.admin && !c.admin);
  }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }

  function fill(sel, values, labels) {
    sel.innerHTML = values.map(function (v, i) {
      return '<option value="' + esc(v) + '">' + esc(labels ? labels[i] : v) + "</option>";
    }).join("");
  }

  function currentSettings() {
    var s = {};
    FIELDS.forEach(function (f) { s[f] = $(f).value; });
    return s;
  }

  function saveSettings() {
    try { localStorage.setItem(STORE, JSON.stringify(currentSettings())); } catch (e) {}
  }

  function loadSettings() {
    var s = null;
    try { s = JSON.parse(localStorage.getItem(STORE)); } catch (e) {}
    s = s || { baud: meta.default_baud, data_bits: 8, parity: "none", stop_bits: 1, flow: "none" };
    FIELDS.forEach(function (f) { if (s[f] != null) $(f).value = String(s[f]); });
  }

  function openTerminal(port, mode) {
    var p = new URLSearchParams(currentSettings());
    p.set("port", port);
    if (mode && mode !== "control") p.set("mode", mode);
    // one named window per port, so clicking twice re-focuses the same tab
    window.open("term.html?" + p.toString(), "webconsole-" + port + (mode === "view" ? "-view" : ""));
    setTimeout(refresh, 800);
  }

  function ago(ts) {
    var s = Math.max(0, Math.round(Date.now() / 1000 - ts));
    if (s < 60) return s + "s";
    if (s < 3600) return Math.floor(s / 60) + "m";
    return Math.floor(s / 3600) + "h " + Math.floor((s % 3600) / 60) + "m";
  }

  function render(ports) {
    if (!ports.length) {
      $("ports").innerHTML = '<p class="muted">No USB serial adapters found. Plug one in and press Refresh. ' +
        "(Looking for: /dev/ttyUSB*, /dev/ttyACM*)</p>";
      return;
    }
    var rows = ports.map(function (p) {
      var title = p.alias || p.product || p.id;
      var details = [];
      if (p.manufacturer) details.push(esc(p.manufacturer));
      if (p.vid) details.push(esc(p.vid + ":" + p.pid));
      if (p.serial) details.push("S/N " + esc(p.serial));
      if (p.driver) details.push(esc(p.driver));
      var s = p.session, state, actions;
      if (s && s.controller) {
        state = '<span class="badge busy">In use</span> by <b>' + esc(s.controller.user) + "</b> from " +
          esc(s.controller.ip) + " for " + ago(s.controller.since) + " at " + esc(s.summary) +
          (s.viewers.length ? " · " + s.viewers.length + " watching" : "");
        actions = (meta.allow_view ? '<button data-port="' + esc(p.id) + '" data-mode="view" class="secondary">Watch</button>' : "") +
          (meta.allow_takeover ? (mayForce(s.controller) ?
            '<button data-port="' + esc(p.id) + '" data-mode="takeover" class="danger">Take over</button>' :
            '<button data-port="' + esc(p.id) + '" data-mode="takeover" data-ask="1">Ask for control</button>') : "");
      } else if (s) {
        state = '<span class="badge busy">Open</span> (watchers only) at ' + esc(s.summary);
        actions = '<button data-port="' + esc(p.id) + '" data-mode="takeover">Take control</button>';
      } else {
        state = '<span class="badge free">Free</span>';
        actions = '<button data-port="' + esc(p.id) + '" data-mode="control">Open terminal</button>';
      }
      return '<div class="port">' +
        '<div class="port-main">' +
          '<div class="port-title"><input type="checkbox" class="port-select" value="' + esc(p.id) + '"' +
            (selected[p.id] ? " checked" : "") + ' title="Select for Open selected together"> ' + esc(title) + ' <code>' + esc(p.device) + "</code></div>" +
          '<div class="port-sub">' + details.join(" · ") + "</div>" +
          (p.by_id ? '<div class="port-sub"><span class="muted">by-id:</span> <code>' + esc(p.by_id) + "</code></div>" : "") +
          (p.by_path ? '<div class="port-sub"><span class="muted">by-path:</span> <code>' + esc(p.by_path) + "</code></div>" : "") +
          '<div class="port-state">' + state + "</div>" +
        "</div>" +
        '<div class="port-actions">' + actions + "</div>" +
      "</div>";
    });
    $("ports").innerHTML = rows.join("");
    var present = {};
    ports.forEach(function (p) { present[p.id] = true; });
    Object.keys(selected).forEach(function (id) { if (id.indexOf("t:") !== 0 && !present[id]) delete selected[id]; });
    updateMulti();
  }

  function refresh() {
    fetch("api/ports", { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
      .then(function (d) { render(d.ports); })
      .catch(function (e) {
        $("ports").innerHTML = '<p class="error">Could not reach the console server: ' + esc(e.message) + "</p>";
      });
  }

  $("ports").addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-port]");
    if (!b) return;
    var mode = b.getAttribute("data-mode");
    if (mode === "takeover" && !b.hasAttribute("data-ask") && !confirm("Take control of this port? The current user will be switched to read-only.")) return;
    openTerminal(b.getAttribute("data-port"), mode);
  });
  $("ports").addEventListener("change", function (ev) {
    if (!ev.target.classList.contains("port-select")) return;
    if (ev.target.checked) selected[ev.target.value] = true; else delete selected[ev.target.value];
    updateMulti();
  });
  $("open-multi").addEventListener("click", function () {
    var ids = Object.keys(selected).sort(function (a, b) {
      // serial ports first, then network targets
      return (a.indexOf("t:") === 0) - (b.indexOf("t:") === 0) || (a < b ? -1 : a > b ? 1 : 0);
    });
    if (!ids.length) return;
    var p = new URLSearchParams(currentSettings());
    p.set("ports", ids.join(","));
    window.open("multi.html?" + p.toString(), "webconsole-multi-" + ids.join("-"));
    setTimeout(refresh, 1200);
  });
  $("refresh").addEventListener("click", refresh);
  FIELDS.forEach(function (f) {
    $(f).addEventListener("change", saveSettings);
  });
  // Select all / Deselect all: serial ports only (network consoles keep their ticks)
  function selectPorts(on) {
    Array.prototype.forEach.call(document.querySelectorAll("#ports .port-select"), function (cb) {
      cb.checked = on;
      if (on) selected[cb.value] = true; else delete selected[cb.value];
    });
    updateMulti();
  }
  $("select-all").addEventListener("click", function () { selectPorts(true); });
  $("select-none").addEventListener("click", function () { selectPorts(false); });

  fetch("api/meta", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (m) {
    meta = m;
    $("hostname").textContent = "on " + m.hostname;
    window.WC = { meta: m, selected: selected, updateMulti: updateMulti, esc: esc, ago: ago, mayForce: mayForce };
    if (m.net) $("net-link").hidden = false;
    if (m.system) $("system-link").hidden = false;
    if (m.share) $("share-link").hidden = false;
    if (m.scan) $("scan-link").hidden = false;
    if (m.auth_mode === "pam") $("logout-link").hidden = false;
    $("who").textContent = m.user + (m.admin ? " (admin)" : "");
    if (m.targets && window.WCTargets) window.WCTargets.start();
    $("footer").textContent = "webconsole " + m.version;
    fill($("baud"), m.baud_rates);
    fill($("data_bits"), m.data_bits);
    fill($("parity"), m.parities, m.parities.map(function (p) { return p[0].toUpperCase() + p.slice(1); }));
    fill($("stop_bits"), m.stop_bits);
    loadSettings();
    refresh();
    setInterval(function () { if (!document.hidden) refresh(); }, 3000);
  }).catch(function (e) {
    $("ports").innerHTML = '<p class="error">Could not reach the console server: ' + esc(e.message) + "</p>";
  });
})();
