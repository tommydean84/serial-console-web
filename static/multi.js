// Several serial consoles tiled in one browser tab, with optional broadcast typing.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var params = new URLSearchParams(location.search);
  var portIds = (params.get("ports") || "").split(",").filter(Boolean);
  var OPTS = "webconsole.multiopts";
  var enc = new TextEncoder();

  var opts = { enter: "cr", bs: "del", font: 13, confirmBreak: true, lineDelay: 300, layout: "auto" };
  try { Object.assign(opts, JSON.parse(localStorage.getItem(OPTS)) || {}); } catch (e) {}
  function saveOpts() { try { localStorage.setItem(OPTS, JSON.stringify(opts)); } catch (e) {} }

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function enterSeq() { return opts.enter === "crlf" ? "\r\n" : opts.enter === "lf" ? "\n" : "\r"; }

  var panes = [];

  // ------------------------------------------------------------------ Pane
  function Pane(portId) {
    var self = this;
    this.portId = portId;
    this.role = null;
    this.session = null;
    this.ws = null;
    this.mode = "control";
    this.closedByServer = false;

    var el = this.el = document.createElement("div");
    el.className = "pane sync";
    el.innerHTML =
      '<div class="pane-head">' +
        '<label class="tb-check pane-sync" title="Include this pane in broadcast typing and the command box"><input type="checkbox" checked> Sync</label>' +
        '<span class="pane-title">' + esc(portId) + '</span>' +
        '<span class="badge pane-role"></span>' +
        '<span class="badge pane-conn"></span>' +
        '<span class="tb-spacer"></span>' +
        '<button class="danger pane-break" title="Send BREAK (500 ms)">BREAK</button>' +
        '<button class="secondary pane-control"></button>' +
        '<button class="secondary pane-reconnect" hidden>Reconnect</button>' +
        '<button class="secondary pane-max" title="Maximize / restore">&#x26F6;</button>' +
      '</div>' +
      '<div class="pane-msg" hidden></div>' +
      '<div class="pane-term"></div>';
    $("grid").appendChild(el);
    this.q = function (sel) { return el.querySelector(sel); };

    this.term = new Terminal({
      fontFamily: '"DejaVu Sans Mono", "Cascadia Mono", Menlo, Consolas, monospace',
      fontSize: opts.font, scrollback: 10000, cursorBlink: true,
      theme: { background: "#0b0e14", foreground: "#d8dee9", cursor: "#88c0d0" }
    });
    this.fit = new FitAddon.FitAddon();
    this.term.loadAddon(this.fit);
    this.term.open(this.q(".pane-term"));
    if (window.ResizeObserver) {
      new ResizeObserver(function () { self.refit(); }).observe(this.q(".pane-term"));
    }

    this.term.onData(function (data) {
      if (data === "\r") data = enterSeq();
      else if (data === "\x7f" && opts.bs === "bs") data = "\x08";
      typed(self, enc.encode(data));
    });
    this.term.textarea.addEventListener("focus", function () { el.classList.add("focused"); });
    this.term.textarea.addEventListener("blur", function () { el.classList.remove("focused"); });

    this.q(".pane-sync input").addEventListener("change", function () {
      el.classList.toggle("sync", this.checked);
      updateCounts();
    });
    this.q(".pane-break").addEventListener("click", function () {
      if (opts.confirmBreak && !confirm("Send BREAK to " + portId + "?\n\nOn a running Sun/Solaris system this halts the OS and drops to the OBP ok prompt.")) return;
      self.json({ type: "break", ms: 500 });
      self.term.focus();
    });
    this.q(".pane-control").addEventListener("click", function () {
      self.json({ type: self.role === "control" ? "release_control" : "take_control" });
    });
    this.q(".pane-reconnect").addEventListener("click", function () { self.retries = 0; self.connect(self.mode); });
    this.q(".pane-max").addEventListener("click", function () {
      var on = !el.classList.contains("maximized");
      panes.forEach(function (p) { p.el.classList.remove("maximized"); });
      $("grid").classList.toggle("has-max", on);
      if (on) el.classList.add("maximized");
      setTimeout(fitAll, 30);
      self.term.focus();
    });
    this.msg = function (html, kind) {
      var m = self.q(".pane-msg");
      if (!html) { m.hidden = true; return; }
      m.innerHTML = html;
      m.className = "pane-msg " + (kind || "");
      m.hidden = false;
    };
  }

  Pane.prototype.refit = function () {
    try { this.fit.fit(); } catch (e) {}
    this.json({ type: "resize", cols: this.term.cols, rows: this.term.rows });
  };
  Pane.prototype.synced = function () { return this.q(".pane-sync input").checked; };
  Pane.prototype.setSync = function (on) {
    this.q(".pane-sync input").checked = on;
    this.el.classList.toggle("sync", on);
  };
  Pane.prototype.send = function (bytes) {
    if (this.ws && this.ws.readyState === 1 && this.role === "control") { this.ws.send(bytes); return true; }
    return false;
  };
  Pane.prototype.json = function (o) { if (this.ws && this.ws.readyState === 1) this.ws.send(JSON.stringify(o)); };

  Pane.prototype.update = function () {
    var ctl = this.role === "control";
    var r = this.q(".pane-role");
    r.textContent = this.role ? (ctl ? "control" : "read-only") : "";
    r.className = "badge pane-role " + (ctl ? "free" : "busy");
    this.q(".pane-break").disabled = !ctl;
    var b = this.q(".pane-control");
    b.hidden = !this.role;
    b.textContent = ctl ? "Release" : "Take control";
    if (this.session) {
      this.q(".pane-title").textContent = this.session.port + "  " + this.session.summary;
      this.q(".pane-break").hidden = !this.session.supports_break;
    }
    this.el.classList.toggle("readonly", !!this.role && !ctl);
    updateCounts();
  };
  Pane.prototype.setConn = function (state) {
    var c = this.q(".pane-conn");
    c.textContent = state === "connected" ? "" : state;
    c.className = "badge pane-conn " + (state === "connecting" ? "" : "busy");
    this.q(".pane-reconnect").hidden = state !== "disconnected";
  };

  Pane.prototype.connect = function (mode) {
    var self = this;
    this.mode = mode || "control";
    this.closedByServer = false;
    this.msg(null);
    this.setConn("connecting");
    var p = new URLSearchParams(params);
    p.delete("ports");
    if (this.portId.indexOf("t:") === 0) p.set("target", this.portId.slice(2));
    else p.set("port", this.portId);
    p.set("mode", this.mode);
    var base = location.pathname.replace(/[^\/]*$/, "");
    var ws = this.ws = new WebSocket((location.protocol === "https:" ? "wss://" : "ws://") + location.host + base + "ws?" + p.toString());
    ws.binaryType = "arraybuffer";
    ws.onopen = function () { self.setConn("connected"); };
    ws.onmessage = function (ev) {
      if (typeof ev.data !== "string") { self.term.write(new Uint8Array(ev.data)); return; }
      var m; try { m = JSON.parse(ev.data); } catch (e) { return; }
      self.handle(m);
    };
    ws.onclose = function () {
      self.setConn("disconnected");
      self.role = null;
      self.update();
      if (self.closedByServer) return;
      if ((self.retries || 0) < 2) {
        self.retries = (self.retries || 0) + 1;
        setTimeout(function () { self.connect(self.mode); }, 600 * self.retries);
        return;
      }
      self.msg("Connection to the console server was lost.", "error");
    };
  };

  Pane.prototype.handle = function (m) {
    var self = this;
    switch (m.type) {
      case "status":
        this.retries = 0;
        var first = this.role === null;
        this.session = m.session;
        this.role = m.you.role;
        this.mode = this.role;
        this.update();
        if (first) {
          this.refit();
          this.term.writeln("\x1b[2m--- " + m.session.port + " " + m.session.summary + " · " +
            (this.role === "control" ? "connected" : "watching read-only") + " ---\x1b[0m");
          this.msg(null);
        } else if (m.note) {
          this.msg(esc(m.note));
          clearTimeout(this.msgTimer);
          this.msgTimer = setTimeout(function () { self.msg(null); }, 5000);
        }
        break;
      case "auth":
        this.closedByServer = true;
        window.WCLogin();
        break;
      case "busy":
        this.closedByServer = true;
        var html = esc(m.message);
        if (m.session && m.session.controller) {
          if (m.allow_view) html += ' <button class="secondary" data-act="view">Watch</button>';
          if (m.allow_takeover) html += ' <button class="danger" data-act="takeover">Take over</button>';
        }
        this.msg(html, "error");
        this.q(".pane-msg").onclick = function (ev) {
          var a = ev.target.getAttribute("data-act");
          if (!a) return;
          if (a === "takeover" && !confirm("Take control of " + self.portId + "? The current user becomes read-only.")) return;
          self.connect(a);
        };
        break;
      case "notice":
        this.msg(esc(m.message));
        break;
      case "error":
        if (this.role === null) this.closedByServer = true;
        this.msg(esc(m.message), "error");
        break;
      case "closed":
        this.closedByServer = true;
        this.msg(esc(m.reason), "error");
        this.term.writeln("\r\n\x1b[31m--- " + m.reason + " ---\x1b[0m");
        break;
    }
  };

  // ------------------------------------------------------------------ broadcast
  function targets() {
    return panes.filter(function (p) { return p.synced() && p.role === "control"; });
  }

  function typed(src, bytes) {
    if ($("broadcast").checked && src.synced()) {
      targets().forEach(function (p) { p.send(bytes); });
    } else if (!src.send(bytes) && src.role !== "control") {
      src.msg("This pane is read-only. Use \u201cTake control\u201d to type.");
    }
  }

  function updateCounts() {
    var n = targets().length;
    $("sync-count").textContent = n;
    $("cmd-send").disabled = n === 0;
    document.body.classList.toggle("broadcasting", $("broadcast").checked);
  }

  var sending = false;
  function sendCommand() {
    if (sending) return;
    var text = $("cmd").value.replace(/\r\n?/g, "\n");
    var lines = text.split("\n");
    if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
    var to = targets();
    if (!to.length) return;
    sending = true;
    $("cmd-send").disabled = true;
    var i = 0;
    (function next() {
      if (i >= lines.length) {
        sending = false;
        $("cmd").value = "";
        autosize();
        updateCounts();
        return;
      }
      var bytes = enc.encode(lines[i++] + enterSeq());
      to.forEach(function (p) { p.send(bytes); });
      setTimeout(next, i < lines.length ? opts.lineDelay : 0);
    })();
  }

  function autosize() {
    var c = $("cmd");
    c.style.height = "auto";
    c.style.height = Math.min(c.scrollHeight, 160) + "px";
  }

  // ------------------------------------------------------------------ layout
  function applyLayout() {
    var g = $("grid"), n = panes.length, cols;
    if (opts.layout === "rows") cols = 1;
    else if (opts.layout === "auto") cols = n <= 1 ? 1 : n <= 4 ? 2 : n <= 9 ? 3 : 4;
    else cols = parseInt(opts.layout, 10);
    g.style.gridTemplateColumns = "repeat(" + cols + ", minmax(0, 1fr))";
    g.style.gridAutoRows = opts.layout === "rows" ? "minmax(260px, 1fr)" : "minmax(180px, 1fr)";
    setTimeout(fitAll, 30);
  }
  function fitAll() { panes.forEach(function (p) { p.refit(); }); }

  // ------------------------------------------------------------------ wiring
  $("opt-enter").value = opts.enter;
  $("opt-bs").value = opts.bs;
  $("opt-font").value = String(opts.font);
  $("opt-linedelay").value = String(opts.lineDelay);
  $("opt-confirm-break").checked = opts.confirmBreak;
  $("layout").value = opts.layout;

  $("opt-enter").addEventListener("change", function () { opts.enter = this.value; saveOpts(); });
  $("opt-bs").addEventListener("change", function () { opts.bs = this.value; saveOpts(); });
  $("opt-linedelay").addEventListener("change", function () { opts.lineDelay = parseInt(this.value, 10); saveOpts(); });
  $("opt-confirm-break").addEventListener("change", function () { opts.confirmBreak = this.checked; saveOpts(); });
  $("opt-font").addEventListener("change", function () {
    opts.font = parseInt(this.value, 10); saveOpts();
    panes.forEach(function (p) { p.term.options.fontSize = opts.font; });
    fitAll();
  });
  $("layout").addEventListener("change", function () { opts.layout = this.value; saveOpts(); applyLayout(); });
  $("broadcast").addEventListener("change", updateCounts);
  $("sync-all").addEventListener("click", function () { panes.forEach(function (p) { p.setSync(true); }); updateCounts(); });
  $("sync-none").addEventListener("click", function () { panes.forEach(function (p) { p.setSync(false); }); updateCounts(); });
  $("cmd-send").addEventListener("click", sendCommand);
  $("cmd").addEventListener("input", autosize);
  $("cmd").addEventListener("keydown", function (e) {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); sendCommand(); }
  });
  window.addEventListener("resize", fitAll);
  window.addEventListener("beforeunload", function (e) {
    if (!window.WCLeaving && panes.some(function (p) { return p.role === "control"; })) { e.preventDefault(); e.returnValue = ""; }
  });

  if (!portIds.length) {
    $("grid").innerHTML = '<p class="error" style="padding:20px">No ports given. Pick ports on the <a href="./">port list</a>.</p>';
    return;
  }
  $("title").textContent = portIds.length + " consoles";
  document.title = portIds.length + " consoles";
  portIds.forEach(function (id) { panes.push(new Pane(id)); });
  applyLayout();
  panes.forEach(function (p) { p.connect(params.get("mode") || "control"); });
  updateCounts();
  panes[0].term.focus();
})();
