// Network consoles on the start page: saved IPMI / SSH / telnet targets.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var DEFAULT_PORT = { ipmi: 623, ssh: 22, telnet: 23 };
  var KIND_LABEL = { ipmi: "IPMI", ssh: "SSH", telnet: "Telnet" };
  var targets = [];
  var selfSsh = null; // {user, port} when "This box" can be opened
  var results = {};   // target id -> {text, ok} from the last power/SOL action

  function WC() { return window.WC; }
  // Own copy: this also runs before the start page has loaded window.WC.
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

  function openTerminal(id, mode) {
    var p = new URLSearchParams({ target: id });
    if (mode && mode !== "control") p.set("mode", mode);
    window.open("term.html?" + p.toString(), "webconsole-t-" + id + (mode === "view" ? "-view" : ""));
    setTimeout(refresh, 1000);
  }

  // ------------------------------------------------------------- port / link status
  var ICON_WRENCH = '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path fill="currentColor" d="M14.7 2.2a6 6 0 0 0-6.1 7.7l-6 6a2.4 2.4 0 0 0 3.4 3.4l6-6a6 6 0 0 0 7.8-6.1l-3.3 3.3-3.1-.6-.6-3.1z"/></svg>';
  var ICON_LINK = '<svg viewBox="0 0 24 24" width="16" height="16" aria-hidden="true"><path d="M3.5 5.5h17v11h-4v3h-9v-3h-4z" fill="none" stroke="currentColor" stroke-width="2" stroke-linejoin="round"/><path d="M8 9v3.5M11 9v3.5M13 9v3.5M16 9v3.5" stroke="currentColor" stroke-width="1.6"/></svg>';

  // Can this box reach the connection's address, and through which port?
  function reachInfo(t) {
    var r = t.reach;
    if (!r) return null;
    var port = r.iface ? "port " + r.iface : "";
    var cfg, link;
    if (r.state === "direct") {
      cfg = { cls: "good", text: port + (r.subnet ? " is set up for " + r.subnet : " reaches " + t.host) +
        (r.link ? "" : " (saved setting, waiting for a cable)") };
      link = r.link ? { cls: "good", text: "Link up on " + r.iface } :
        { cls: "bad", text: "No link on " + r.iface + ": cable unplugged or the device is off" };
    } else if (r.state === "routed") {
      cfg = { cls: "warn", text: "No port is set up on " + t.host + "'s subnet. It would go through the gateway " +
        r.gateway + " on " + r.iface + ", which only works if your network routes to it." };
      link = r.link ? { cls: "warn", text: "Link up on " + r.iface + " (via the gateway)" } :
        { cls: "bad", text: "No link on " + r.iface };
    } else {
      cfg = { cls: "bad", text: r.state === "unknown" ? t.host + " doesn't resolve to an address" :
        "No port can reach " + t.host + ". Set one up on its subnet on the Network Connections page." };
      link = { cls: "off", text: "No port for this connection" };
    }
    return { usable: r.state === "direct" || r.state === "routed", cfg: cfg, link: link };
  }
  function reachIcons(info) {
    if (!info) return "";
    var net = WC().meta.net;
    var tip = esc(info.cfg.text) + (net ? " Click to open Network Connections." : "");
    var wrench = net ? '<a class="reach-icon ' + info.cfg.cls + '" href="net.html" title="' + tip + '">' + ICON_WRENCH + "</a>" :
      '<span class="reach-icon ' + info.cfg.cls + '" title="' + tip + '">' + ICON_WRENCH + "</span>";
    return '<span class="reach">' + wrench +
      '<span class="reach-icon ' + info.link.cls + '" title="' + esc(info.link.text) + '">' + ICON_LINK + "</span></span>";
  }

  // ------------------------------------------------------------- list
  // "This box": SSH to the box itself as whoever is logged in, with their own password.
  function selfRow() {
    if (!selfSsh) return "";
    return '<div class="port target" data-id="self">' +
      '<div class="port-main">' +
        '<div class="port-title"><span class="badge kind-ssh">SSH</span> This box <code>' +
          esc(selfSsh.user + "@127.0.0.1" + (selfSsh.port !== 22 ? ":" + selfSsh.port : "")) + "</code></div>" +
        '<div class="port-sub target-notes">A shell on this box as you. It asks for your own password; nothing is saved.</div>' +
      "</div>" +
      '<div class="port-actions"><button data-act="open">Connect</button></div>' +
    "</div>";
  }

  function render() {
    var box = $("targets");
    if (!targets.length) {
      box.innerHTML = selfRow() + '<p class="muted">No saved connections yet. Use \u201cNew connection\u201d to add a BMC or SSH host.</p>';
      return;
    }
    var meta = WC().meta;
    box.innerHTML = selfRow() + targets.map(function (t) {
      var addr = (t.user ? t.user + "@" : "") + t.host + (t.port !== DEFAULT_PORT[t.kind] ? ":" + t.port : "");
      var via = t.jump ? targets.filter(function (x) { return x.id === t.jump; })[0] : null;
      var sessions = t.sessions || [];
      var state, actions = "";
      var ri = reachInfo(t);
      var off = ri && !ri.usable ? ' disabled title="' + esc(ri.cfg.text) + '"' : "";
      var busy = sessions.filter(function (s) { return s.controller; })[0];
      if (t.kind === "ipmi" && busy) {
        state = '<span class="badge busy">In use</span> by <b>' + esc(busy.controller.user) + "</b> from " +
          esc(busy.controller.ip) + " for " + WC().ago(busy.controller.since) +
          (busy.viewers && busy.viewers.length ? " " + window.WCWatchers(busy.viewers) : "");
        actions += (meta.allow_view ? '<button data-act="view" class="secondary">Watch</button>' : "") +
          (meta.allow_takeover ? (WC().mayForce(busy.controller) ? '<button data-act="takeover" class="danger">Take over</button>' :
            '<button data-act="takeover" data-ask="1">Ask for control</button>') : "");
      } else if (sessions.length) {
        state = '<span class="badge busy">' + sessions.length + " open</span> " + sessions.map(function (s) {
          return s.controller ? esc(s.controller.user) : "";
        }).filter(Boolean).join(", ");
        actions += '<button data-act="open"' + off + '>' + (t.kind === "ipmi" ? "Console" : "Connect") + "</button>";
      } else {
        state = "";
        actions += '<button data-act="open"' + off + '>' + (t.kind === "ipmi" ? "Console" : "Connect") + "</button>";
      }
      if (t.kind === "ipmi" && meta.webproxy) {
        actions += window.WCWebButton('data-act="web"' + off);
      }
      if (t.kind === "ipmi") {
        actions += off ? '<button class="secondary"' + off + '>Power</button>' :
          '<details class="power-menu"><summary class="btn secondary">Power</summary><div class="menu">' +
          '<button data-act="power" data-arg="status" class="secondary">Status</button>' +
          '<button data-act="power" data-arg="on" class="secondary">Power on</button>' +
          '<button data-act="power" data-arg="soft" class="secondary">Soft off (ACPI)</button>' +
          '<button data-act="power" data-arg="off" class="danger">Power off (hard)</button>' +
          '<button data-act="power" data-arg="cycle" class="danger">Power cycle</button>' +
          '<button data-act="power" data-arg="reset" class="danger">Reset</button>' +
          '<hr><button data-act="sol-deactivate" class="secondary" title="Use when the BMC says SOL is already active">Clear stuck SOL session</button>' +
          "</div></details>";
      }
      if (t.can_edit !== false) {
        actions += '<button data-act="edit" class="secondary" title="Edit">Edit</button>' +
          '<button data-act="delete" class="secondary" title="Delete">\u2715</button>';
      }
      var res = results[t.id];
      var key = "t:" + t.id;
      return '<div class="port target" data-id="' + esc(t.id) + '">' +
        '<div class="port-main">' +
          '<div class="port-title"><input type="checkbox" class="port-select" value="' + esc(key) + '"' +
            (WC().selected[key] ? " checked" : "") + ' title="Select for Open selected together"> ' +
            '<span class="badge kind-' + t.kind + '">' + KIND_LABEL[t.kind] + "</span> " + esc(t.name) +
            " <code>" + esc(addr) + "</code>" +
            (t.jump ? ' <span class="muted via">via ' + esc(via ? via.name : "a deleted jump host") + "</span>" : "") +
            (t.password_usable && t.kind !== "ipmi" ? ' <span class="badge" title="' +
              (t.password_shared ? "A shared saved password is typed at the login prompt for everyone" :
                "Your saved password is typed at the login prompt, only for you") + '">auto-login</span>' : "") +
            (t.use_key ? ' <span class="badge" title="Logs in with this box\u2019s SSH key">key</span>' : "") +
            (t.can_edit === false ? ' <span class="badge" title="Added by an administrator. Only administrators can edit or delete it.">admin</span>' : "") +
            "</div>" +
          (t.notes ? '<div class="port-sub target-notes">' + esc(t.notes) + "</div>" : "") +
          (state ? '<div class="port-state">' + state + "</div>" : "") +
          (res ? '<div class="port-state ' + (res.ok ? "" : "error") + '"><code>' + esc(res.text) + "</code></div>" : "") +
        "</div>" +
        '<div class="port-actions">' + reachIcons(ri) + actions + "</div>" +
      "</div>";
    }).join("");
  }

  function refresh() {
    api("GET", "api/targets").then(function (d) {
      targets = d.targets || [];
      selfSsh = d.self || null;
      var present = {};
      targets.forEach(function (t) { present["t:" + t.id] = true; });
      Object.keys(WC().selected).forEach(function (k) { if (k.indexOf("t:") === 0 && !present[k]) delete WC().selected[k]; });
      WC().updateMulti();
      // don't redraw while a power menu is open
      if (!document.querySelector("#targets details[open]")) render();
    }).catch(function (e) {
      $("targets").innerHTML = '<p class="error">' + esc(e.message) + "</p>";
    });
  }

  function ipmiAction(t, op, arg) {
    var body = op === "power" ? { action: arg } : {};
    var run = function (pw) {
      if (pw) body.password = pw;
      results[t.id] = { text: "Working\u2026", ok: true };
      render();
      return api("POST", "api/targets/" + encodeURIComponent(t.id) + "/" + op, body).then(function (d) {
        if (!d.ok && /No password saved/.test(d.output) && !pw) {
          var p = prompt("Password for " + (t.user || "the BMC") + " on " + t.host + " (not saved):");
          if (p) return run(p);
        }
        results[t.id] = { text: d.output || (d.ok ? "Done" : "Failed"), ok: d.ok };
        render();
      }).catch(function (e) { results[t.id] = { text: e.message, ok: false }; render(); });
    };
    run(null);
  }

  $("targets").addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-act]");
    if (!b) return;
    var row = b.closest(".target");
    if (row.getAttribute("data-id") === "self") { openTerminal("self", "control"); return; }
    var t = targets.filter(function (x) { return x.id === row.getAttribute("data-id"); })[0];
    if (!t) return;
    var act = b.getAttribute("data-act"), arg = b.getAttribute("data-arg");
    var menu = b.closest("details");
    if (menu) menu.open = false;
    if (act === "open") openTerminal(t.id, "control");
    else if (act === "view") openTerminal(t.id, "view");
    else if (act === "web") window.WCOpenWeb("https", t.host, 443, t.name, b.getAttribute("data-web-how") || "auto");
    else if (act === "takeover") {
      if (ev.target.closest("[data-ask]") || confirm("Take control of " + t.name + "? The current user becomes read-only.")) openTerminal(t.id, "takeover");
    } else if (act === "power") {
      if (arg !== "status" && arg !== "on" &&
          !confirm("Power " + arg + " " + t.name + " (" + t.host + ")?\n\nThis affects the real machine.")) return;
      ipmiAction(t, "power", arg);
    } else if (act === "sol-deactivate") ipmiAction(t, "sol-deactivate");
    else if (act === "edit") showForm(t);
    else if (act === "delete") {
      if (!confirm("Delete the saved connection \u201c" + t.name + "\u201d?")) return;
      api("DELETE", "api/targets/" + encodeURIComponent(t.id)).then(refresh);
    }
  });

  $("targets").addEventListener("change", function (ev) {
    if (!ev.target.classList.contains("port-select")) return;
    if (ev.target.checked) WC().selected[ev.target.value] = true; else delete WC().selected[ev.target.value];
    WC().updateMulti();
  });

  // ------------------------------------------------------------- form
  var form = $("target-form");

  function syncKind() {
    var kind = form.kind.value;
    form.port.placeholder = DEFAULT_PORT[kind];
    form.user.placeholder = kind === "ipmi" ? "ADMIN" : kind === "ssh" ? "admin" : "(optional)";
    Array.prototype.forEach.call(form.querySelectorAll("[data-kind]"), function (el) {
      el.hidden = el.getAttribute("data-kind").split(" ").indexOf(kind) < 0;
    });
  }

  // Jump host: any other saved SSH connection.
  function fillJump(t) {
    var opts = targets.filter(function (x) { return x.kind === "ssh" && (!t || x.id !== t.id); });
    form.jump.innerHTML = '<option value="">None: connect straight from this box</option>' + opts.map(function (x) {
      return '<option value="' + esc(x.id) + '">' + esc(x.name) + " (" + esc(x.user + "@" + x.host) + ")</option>";
    }).join("");
    form.jump.value = t && t.jump ? t.jump : "";
    if (t && t.jump && form.jump.value !== t.jump) form.jump.value = "";
  }

  // The box's public SSH keys, to add to a device's authorized_keys.
  if ($("show-sshkey")) $("show-sshkey").addEventListener("click", function (ev) {
    ev.preventDefault();
    var box = $("sshkey-box");
    if (!box.hidden) { box.hidden = true; return; }
    box.hidden = false;
    box.textContent = "Loading\u2026";
    api("GET", "api/sshkey").then(function (d) {
      var k = d.keys || {};
      box.innerHTML = '<p class="hint">Add one of these lines to the device\u2019s <code>~/.ssh/authorized_keys</code> (or its SSH user settings), then tick \u201cLog in with this box\u2019s SSH key\u201d. Old switches that only know ssh-rsa need the RSA one. Everyone who can use this box can log in with it.</p>' +
        ["ed25519", "rsa"].filter(function (n) { return k[n]; }).map(function (n) {
          return '<div class="sshkey"><b>' + n.toUpperCase() + '</b> <button type="button" class="secondary" data-copy="' + esc(k[n]) + '">Copy</button><code>' + esc(k[n]) + "</code></div>";
        }).join("");
    }).catch(function (e) { box.innerHTML = '<span class="error">' + esc(e.message) + "</span>"; });
  });
  if ($("sshkey-box")) $("sshkey-box").addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-copy]");
    if (!b) return;
    var text = b.getAttribute("data-copy");
    var done = function () { b.textContent = "Copied"; setTimeout(function () { b.textContent = "Copy"; }, 1500); };
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, function () {});
    else { var ta = document.createElement("textarea"); ta.value = text; document.body.appendChild(ta); ta.select(); try { document.execCommand("copy"); done(); } catch (e) {} ta.remove(); }
  });

  // Notes box grows to fit its text, so long preset notes are readable without scrolling.
  function growNotes() {
    var n = form.notes;
    if (form.hidden) return;
    n.style.height = "auto";
    n.style.height = n.scrollHeight + 2 + "px";
  }

  function showForm(t) {
    form.reset();
    $("target-form-msg").textContent = "";
    form.id.value = t ? t.id : "";
    if (t) {
      ["kind", "host", "user", "name", "ipmi_iface", "cipher", "notes"].forEach(function (k) {
        if (t[k] != null && form[k]) form[k].value = t[k];
      });
      form.port.value = t.port !== DEFAULT_PORT[t.kind] ? t.port : "";
      form.ignore_hostkey.checked = !!t.ignore_hostkey;
      form.legacy.checked = !!t.legacy;
      if (form.use_key) form.use_key.checked = !!t.use_key;
      form.password.placeholder = t.has_password ? "(saved; leave empty to keep)" : "ask each time";
      form.password_shared.checked = !!t.password_shared;
    } else {
      form.password.placeholder = "ask each time";
    }
    editing = t;
    syncShare();
    if (form.jump) fillJump(t);
    if ($("sshkey-box")) $("sshkey-box").hidden = true;
    syncKind();
    $("preset-row").hidden = !!t || !presets.length;
    form.querySelector('[data-act="connect"]').hidden = !!t;
    form.hidden = false;
    growNotes();
    form.host.focus();
  }

  // "Share it": a saved password is typed only for the person who saved it
  // unless they share it. Only they can change that without typing a new one.
  var editing = null;
  function syncShare() {
    var t = editing, typed = !!form.password.value;
    var lab = $("pw-share");
    lab.hidden = !typed && !(t && t.has_password);
    var locked = !typed && t && t.has_password && !t.password_mine;
    form.password_shared.disabled = !!locked;
    if (locked) form.password_shared.checked = !!t.password_shared;
    $("pw-share-note").textContent = locked ? (t.password_owner ? " (saved by " + t.password_owner + ")" : " (saved before owners were recorded)") : "";
  }
  form.password.addEventListener("input", syncShare);

  function formData() {
    var d = {};
    ["id", "kind", "host", "port", "user", "password", "name", "ipmi_iface", "cipher", "notes"].forEach(function (k) {
      d[k] = form[k].value.trim();
    });
    d.ignore_hostkey = form.ignore_hostkey.checked;
    d.legacy = form.legacy.checked;
    d.use_key = !!(form.use_key && form.use_key.checked);
    if (!form.password_shared.disabled) d.password_shared = form.password_shared.checked;
    d.jump = d.kind === "ssh" && form.jump ? form.jump.value : "";
    return d;
  }

  var lastAct = "connect";
  form.addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-act]");
    if (b) lastAct = b.getAttribute("data-act");
  });
  form.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var d = formData();
    var msg = $("target-form-msg");
    msg.textContent = "";
    var req;
    if (lastAct === "connect") req = api("POST", "api/connect", d);
    else if (d.id) req = api("PUT", "api/targets/" + encodeURIComponent(d.id), d);
    else req = api("POST", "api/targets", d);
    req.then(function (r) {
      form.hidden = true;
      refresh();
      if (lastAct !== "save") openTerminal(r.target.id, "control");
    }).catch(function (e) { msg.textContent = e.message; });
  });
  form.kind.addEventListener("change", syncKind);
  form.notes.addEventListener("input", growNotes);
  window.addEventListener("resize", growNotes);

  // ------------------------------------------------------------- presets
  var presets = [];
  function loadPresets() {
    api("GET", "api/presets").then(function (d) {
      presets = d.presets || [];
      var groups = [], byGroup = {};
      presets.forEach(function (p, i) {
        if (!byGroup[p.group]) { byGroup[p.group] = []; groups.push(p.group); }
        byGroup[p.group].push('<option value="' + i + '">' + esc(p.name) + "</option>");
      });
      $("preset-select").innerHTML = '<option value="">None (fill in below)</option>' + groups.map(function (g) {
        return '<optgroup label="' + esc(g) + '">' + byGroup[g].join("") + "</optgroup>";
      }).join("");
      if (!form.hidden && !form.id.value) $("preset-row").hidden = !presets.length;
    }).catch(function () { presets = []; });
  }
  $("preset-select").addEventListener("change", function () {
    var p = presets[this.value];
    if (!p) return;
    form.kind.value = p.kind;
    form.host.value = p.host || "";
    form.port.value = p.port && p.port !== DEFAULT_PORT[p.kind] ? p.port : "";
    form.user.value = p.user || "";
    form.name.value = p.name || "";
    form.ipmi_iface.value = p.ipmi_iface === "lan" ? "lan" : "lanplus";
    form.cipher.value = p.cipher != null ? p.cipher : "";
    form.notes.value = p.notes || "";
    form.ignore_hostkey.checked = !!p.ignore_hostkey;
    form.legacy.checked = !!p.legacy;
    if (form.use_key) form.use_key.checked = !!p.use_key;
    syncKind();
    growNotes();
    (p.host ? form.password : form.host).focus();
  });
  $("target-cancel").addEventListener("click", function () { form.hidden = true; });
  $("new-target").addEventListener("click", function () { showForm(null); });

  // ------------------------------------------------------------- quick connect
  // "user@host", "host:port" or "user@host:port", not saved (recent ones are
  // remembered in this browser for the drop-down).
  var QUICK = "webconsole.quick";
  function quickRecent() { try { return JSON.parse(localStorage.getItem(QUICK)) || []; } catch (e) { return []; } }
  function fillRecent() {
    $("quick-recent").innerHTML = quickRecent().map(function (r) { return '<option value="' + esc(r.addr) + '">' + esc(KIND_LABEL[r.kind] || r.kind) + "</option>"; }).join("");
  }
  function parseQuick(text) {
    var m = /^\s*(?:([^@\s]+)@)?(\[[0-9a-fA-F:.]+\]|[^@:\s]+)(?::(\d+))?\s*$/.exec(text || "");
    if (!m) return null;
    return { user: m[1] || "", host: m[2].replace(/^\[|\]$/g, ""), port: m[3] || "" };
  }
  if ($("quick-form")) {
    $("quick-form").addEventListener("submit", function (ev) {
      ev.preventDefault();
      var f = this, kind = f.kind.value, msg = $("quick-msg");
      msg.textContent = "";
      var a = parseQuick(f.addr.value);
      if (!a) { msg.textContent = "Type host, user@host or user@host:port"; return; }
      if (!a.user && kind !== "telnet") {
        var u = prompt((kind === "ipmi" ? "BMC user" : "User") + " for " + a.host + ":", kind === "ipmi" ? "ADMIN" : "");
        if (!u) return;
        a.user = u.trim();
      }
      api("POST", "api/connect", { kind: kind, host: a.host, port: a.port, user: a.user }).then(function (r) {
        var addr = (a.user ? a.user + "@" : "") + a.host + (a.port ? ":" + a.port : "");
        var list = quickRecent().filter(function (x) { return !(x.addr === addr && x.kind === kind); });
        list.unshift({ addr: addr, kind: kind });
        try { localStorage.setItem(QUICK, JSON.stringify(list.slice(0, 10))); localStorage.setItem(QUICK + ".kind", kind); } catch (e) {}
        fillRecent();
        openTerminal(r.target.id, "control");
      }).catch(function (e) { msg.textContent = e.message; });
    });
    $("quick-form").addr.addEventListener("input", function () {
      // picking a recent entry also picks its type
      var v = this.value, hit = quickRecent().filter(function (x) { return x.addr === v; })[0];
      if (hit) $("quick-form").kind.value = hit.kind;
    });
    try { if (localStorage.getItem(QUICK + ".kind")) $("quick-form").kind.value = localStorage.getItem(QUICK + ".kind"); } catch (e) {}
    fillRecent();
  }

  window.WCTargets = {
    start: function () {
      $("targets-panel").hidden = false;
      loadPresets();
      var tools = WC().meta.tools || {};
      var missing = ["ipmitool", "ssh", "telnet"].filter(function (t) { return !tools[t]; });
      if (missing.length) {
        var p = document.createElement("p");
        p.className = "hint";
        p.textContent = "Not installed on this box: " + missing.join(", ") + ". Rerun install.sh to add them.";
        $("targets-panel").insertBefore(p, $("targets"));
      }
      refresh();
      setInterval(function () { if (!document.hidden) refresh(); }, 4000);
      // net.html links here as #new=ipmi:10.0.0.5 to pre-fill the form
      // (the scanner adds a port: #new=ssh:10.0.0.5:2200)
      var m = /^#new=(ipmi|ssh|telnet):([^:]+)(?::(\d+))?$/.exec(location.hash);
      if (m) {
        showForm(null);
        form.kind.value = m[1];
        form.host.value = decodeURIComponent(m[2]);
        if (m[3] && +m[3] !== DEFAULT_PORT[m[1]]) form.port.value = m[3];
        syncKind();
        form.user.focus();
        history.replaceState(null, "", location.pathname);
        $("targets-panel").scrollIntoView();
      }
    }
  };
})();
