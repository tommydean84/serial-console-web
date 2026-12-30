// Tools page: ping, traceroute and a TCP port check run from the box, plus
// device web pages opened through the box.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var params = new URLSearchParams(location.search);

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
  function formData(form) {
    var d = {};
    Array.prototype.forEach.call(form.elements, function (el) {
      if (!el.name) return;
      d[el.name] = el.type === "checkbox" ? el.checked : el.value.trim();
    });
    return d;
  }

  // ------------------------------------------------------------------ ping / traceroute (streamed)
  Array.prototype.forEach.call(document.querySelectorAll("form[data-tool]"), function (form) {
    var out = form.parentNode.querySelector(".tool-out");
    var stop = form.querySelector(".tool-stop");
    var go = form.querySelector('button[type="submit"]');
    var note = form.querySelector(".tool-msg");
    var ctl = null;
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      note.textContent = "";
      out.textContent = "";
      out.hidden = false;
      ctl = window.AbortController ? new AbortController() : null;
      go.disabled = true;
      stop.hidden = false;
      var done = function () { go.disabled = false; stop.hidden = true; ctl = null; };
      fetch("api/tools/" + form.getAttribute("data-tool"), {
        method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
        body: JSON.stringify(formData(form)), signal: ctl ? ctl.signal : undefined
      }).then(function (r) {
        if (!r.ok) return r.json().catch(function () { return {}; }).then(function (d) { throw new Error(d.error || "HTTP " + r.status); });
        if (!r.body || !r.body.getReader) return r.text().then(function (t) { out.textContent = t; });
        var reader = r.body.getReader(), dec = new TextDecoder();
        var pump = function () {
          return reader.read().then(function (res) {
            if (res.done) return;
            out.textContent += dec.decode(res.value, { stream: true });
            out.scrollTop = out.scrollHeight;
            return pump();
          });
        };
        return pump();
      }).catch(function (e) {
        if (e.name === "AbortError") out.textContent += "\n(stopped)\n";
        else note.textContent = e.message;
      }).then(done);
    });
    stop.addEventListener("click", function () { if (ctl) ctl.abort(); });
  });

  // ------------------------------------------------------------------ TCP port check
  $("tcp-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var form = this, note = form.querySelector(".tool-msg"), box = $("tcp-result");
    var go = form.querySelector('button[type="submit"]');
    note.textContent = "";
    box.hidden = false;
    box.className = "tool-result";
    box.textContent = "Checking\u2026";
    go.disabled = true;
    api("POST", "api/tools/tcp", formData(form)).then(function (r) {
      box.className = "tool-result " + (r.state === "open" ? "good" : r.state === "closed" ? "warn" : "bad");
      box.innerHTML = "<b>" + esc(r.message) + "</b>" +
        (r.banner ? '<div class="hint">It said first:</div><pre class="tool-out">' + esc(r.banner) + "</pre>" : "");
    }).catch(function (e) { box.hidden = true; note.textContent = e.message; })
      .then(function () { go.disabled = false; });
  });

  // ------------------------------------------------------------------ web pages through the box
  function ago(t) {
    var s = Math.max(0, Math.round(Date.now() / 1000 - t));
    return s < 60 ? "just now" : s < 3600 ? Math.round(s / 60) + " min ago" : Math.round(s / 3600) + " h ago";
  }
  function loadSlots() {
    api("GET", "api/webproxy").then(function (d) {
      var busy = d.slots.filter(function (s) { return s.busy; });
      $("web-help").textContent = "Opens the device\u2019s own web page in a new tab, on one of this box\u2019s " + d.slots.length +
        " web page ports (" + d.slots[0].port + "\u2013" + d.slots[d.slots.length - 1].port + "), as if your computer were plugged in next to it. " +
        "Virtual consoles that run in the browser (HTML5) work too; Java and .jnlp consoles don't. A port nobody used for " +
        d.idle_minutes + " minutes is reused." + (d.error ? " Problem: " + d.error : "");
      $("web-slots").innerHTML = busy.length ? '<table class="hosts scan-table web-table"><thead><tr><th>Port</th><th>Device</th><th>Opened by</th><th>Last used</th><th></th></tr></thead><tbody>' +
        busy.map(function (s) {
          return '<tr data-slot="' + s.slot + '"><td><code>' + s.port + "</code></td><td>" + esc(s.label) + " <code>" + esc(s.url) + "</code></td><td>" +
            esc(s.user || "") + "</td><td>" + ago(s.last_used) + '</td><td class="row-actions"><button class="secondary" data-act="open">Open</button> ' +
            '<button class="secondary" data-act="close" title="Free this port">Close</button></td></tr>';
        }).join("") + "</tbody></table>" : '<p class="hint">Nothing open right now.</p>';
      window.WCSlots = d.slots;
    }).catch(function (e) { $("web-slots").innerHTML = '<p class="error">' + esc(e.message) + "</p>"; });
  }
  $("web-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var f = this;
    window.WCOpenWeb(f.scheme.value, f.host.value.trim(), f.port.value.trim(), "").then(loadSlots);
  });
  $("web-form").scheme.addEventListener("change", function () { this.form.port.placeholder = this.value === "http" ? "80" : "443"; });
  $("web-slots").addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-act]");
    if (!b) return;
    var n = +b.closest("tr").getAttribute("data-slot");
    var s = (window.WCSlots || []).filter(function (x) { return x.slot === n; })[0];
    if (!s) return;
    if (b.getAttribute("data-act") === "open") window.open("https://" + location.hostname + ":" + s.port + "/", "_blank", "noopener");
    else api("DELETE", "api/webproxy/" + n).then(loadSlots);
  });

  // ------------------------------------------------------------------ start
  fetch("api/meta", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (m) {
    $("who").textContent = m.user + (m.admin ? " (admin)" : "");
    $("footer").textContent = "webconsole " + m.version;
    if (m.webproxy) {
      $("web-panel").hidden = false;
      loadSlots();
      setInterval(function () { if (!document.hidden) loadSlots(); }, 10000);
    }
  });
  var host = params.get("host");
  if (host) {
    Array.prototype.forEach.call(document.querySelectorAll("form"), function (f) { if (f.host) f.host.value = host; });
    if (params.get("port")) $("tcp-form").port.value = params.get("port");
  }
})();
