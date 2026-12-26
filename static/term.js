// One serial terminal per browser tab.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var params = new URLSearchParams(location.search);
  var targetId = params.get("target");
  var portId = params.get("port") || (targetId ? "connection" : null);
  var mode = params.get("mode") || "control";
  var OPTS = "webconsole.termopts";
  var MAX_TRANSCRIPT = 5 * 1024 * 1024;

  var ws = null, myRole = null, session = null, closedByServer = false, retries = 0;
  var enc = new TextEncoder();
  var dec = new TextDecoder("utf-8");
  var transcript = [], transcriptLen = 0, partial = "", partialTs = null;

  // ---------------------------------------------------------------- options
  var opts = { enter: "cr", bs: "del", font: 14, confirmBreak: true, timestamps: false };
  try { Object.assign(opts, JSON.parse(localStorage.getItem(OPTS)) || {}); } catch (e) {}
  function saveOpts() { try { localStorage.setItem(OPTS, JSON.stringify(opts)); } catch (e) {} }
  $("opt-enter").value = opts.enter;
  $("opt-bs").value = opts.bs;
  $("opt-font").value = String(opts.font);
  $("opt-confirm-break").checked = opts.confirmBreak;
  $("opt-timestamps").checked = opts.timestamps;

  // ---------------------------------------------------------------- terminal
  var term = new Terminal({
    fontFamily: '"DejaVu Sans Mono", "Cascadia Mono", Menlo, Consolas, monospace',
    fontSize: opts.font,
    scrollback: 20000,
    cursorBlink: true,
    convertEol: false,
    theme: { background: "#0b0e14", foreground: "#d8dee9", cursor: "#88c0d0" }
  });
  var fit = new FitAddon.FitAddon();
  term.loadAddon(fit);
  term.open($("terminal"));
  function refit() {
    try { fit.fit(); } catch (e) {}
    sendJSON({ type: "resize", cols: term.cols, rows: term.rows });
  }
  fit.fit();
  window.addEventListener("resize", refit);
  term.focus();

  document.title = portId + " · console";
  $("title").textContent = portId || "(no port)";

  function sendBytes(bytes) {
    if (ws && ws.readyState === 1 && myRole === "control") ws.send(bytes);
  }
  function sendJSON(o) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); }

  term.onData(function (data) {
    if (myRole !== "control") { flash("You are watching read-only. Use \u201cTake control\u201d to type."); return; }
    if (data === "\r") data = opts.enter === "crlf" ? "\r\n" : opts.enter === "lf" ? "\n" : "\r";
    else if (data === "\x7f" && opts.bs === "bs") data = "\x08";
    sendBytes(enc.encode(data));
  });
  term.onBinary(function (data) {
    var b = new Uint8Array(data.length);
    for (var i = 0; i < data.length; i++) b[i] = data.charCodeAt(i) & 255;
    sendBytes(b);
  });

  // ---------------------------------------------------------------- transcript (for Save log)
  function record(bytes) {
    var text = dec.decode(bytes, { stream: true });
    var now = new Date();
    var parts = (partial + text).split("\n");
    if (partialTs === null) partialTs = now;
    partial = parts.pop();
    for (var i = 0; i < parts.length; i++) {
      pushLine(partialTs, parts[i]);
      partialTs = now;
    }
    if (!partial) partialTs = null;
  }
  function pushLine(ts, line) {
    transcript.push([ts, line]);
    transcriptLen += line.length + 1;
    while (transcriptLen > MAX_TRANSCRIPT && transcript.length) transcriptLen -= transcript.shift()[1].length + 1;
  }
  function stripAnsi(s) {
    return s.replace(/\x1b\[[0-9;?]*[ -\/]*[@-~]/g, "").replace(/\x1b[()][0-9A-Za-z]/g, "")
      .replace(/\x1b[@-_]/g, "").replace(/\r/g, "").replace(/[\x00-\x08\x0b-\x1f\x7f]/g, "");
  }
  function pad(n, w) { n = String(n); while (n.length < (w || 2)) n = "0" + n; return n; }
  function fmtTs(d) {
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " +
      pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds()) + "." + pad(d.getMilliseconds(), 3);
  }
  function saveLog() {
    var lines = transcript.slice();
    if (partial) lines.push([partialTs || new Date(), partial]);
    var out = lines.map(function (l) {
      return (opts.timestamps ? "[" + fmtTs(l[0]) + "] " : "") + stripAnsi(l[1]);
    }).join("\n") + "\n";
    var d = new Date();
    var name = portId + "-" + d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate()) + "-" +
      pad(d.getHours()) + pad(d.getMinutes()) + pad(d.getSeconds()) + ".log";
    var a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([out], { type: "text/plain" }));
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  }

  // ---------------------------------------------------------------- UI state
  var noticeTimer = null;
  function flash(msg, sticky, kind) {
    var n = $("notice");
    n.textContent = msg;
    n.className = kind || "";
    n.hidden = false;
    clearTimeout(noticeTimer);
    if (!sticky) noticeTimer = setTimeout(function () { n.hidden = true; }, 6000);
  }

  function setConn(state) {
    var c = $("conn");
    c.textContent = state;
    c.className = "badge " + (state === "connected" ? "free" : state === "connecting" ? "" : "busy");
    $("btn-reconnect").hidden = state !== "disconnected";
  }

  function updateRole() {
    var r = $("role");
    var ctl = myRole === "control";
    r.textContent = myRole ? (ctl ? "control" : "read-only") : "";
    r.className = "badge " + (ctl ? "free" : "busy");
    ["btn-break", "btn-altbreak", "dtr", "rts", "break-ms"].forEach(function (id) { $(id).disabled = !ctl; });
    var b = $("btn-control");
    b.hidden = !myRole;
    b.textContent = ctl ? "Release control" : "Take control";
    if (session) {
      portId = session.port;
      $("title").textContent = portId + "  " + session.summary;
      document.title = (ctl ? "" : "[view] ") + portId + " · " + session.summary;
      var brk = session.supports_break, serial = session.kind === "serial";
      $("btn-break").hidden = !brk;
      $("break-ms").hidden = !serial;
      $("btn-altbreak").hidden = !serial;
      if (!session.supports_lines) $("lines-group").hidden = true;
      $("power-group").hidden = session.kind !== "ipmi";
      if (session.kind === "ipmi") $("btn-break").title = "Send BREAK over SOL (ipmitool ~B)";
      if (session.kind === "telnet") $("btn-break").title = "Send a telnet BREAK";
    }
  }

  // ---------------------------------------------------------------- websocket
  function wsUrl(m) {
    var p = new URLSearchParams(params);
    p.set("mode", m);
    var base = location.pathname.replace(/[^\/]*$/, "");
    return (location.protocol === "https:" ? "wss://" : "ws://") + location.host + base + "ws?" + p.toString();
  }

  function connect(m) {
    closedByServer = false;
    setConn("connecting");
    ws = new WebSocket(wsUrl(m));
    ws.binaryType = "arraybuffer";
    ws.onopen = function () { setConn("connected"); };
    ws.onmessage = function (ev) {
      if (typeof ev.data !== "string") {
        var bytes = new Uint8Array(ev.data);
        term.write(bytes);
        record(bytes);
        return;
      }
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      handle(msg);
    };
    ws.onclose = function () {
      var hadSession = myRole !== null;
      setConn("disconnected");
      myRole = null;
      updateRole();
      if (closedByServer) return;
      // Retry quietly a couple of times (proxy hiccups, a stale connection
      // after the laptop slept) before asking the user to press Reconnect.
      if (retries < 2) {
        retries++;
        setTimeout(function () { connect(hadSession ? mode : (mode === "view" ? "view" : "control")); }, 600 * retries);
        return;
      }
      flash("Connection to the console server was lost. Press Reconnect.", true, "error");
    };
  }

  function handle(msg) {
    switch (msg.type) {
      case "status":
        retries = 0;
        var firstStatus = myRole === null;
        session = msg.session;
        myRole = msg.you.role;
        mode = myRole;
        updateRole();
        if (msg.note && !firstStatus) flash(msg.note);
        if (firstStatus) {
          term.writeln("\x1b[2m--- " + portId + " (" + session.device + ") " + session.summary + " · " +
            (myRole === "control" ? "connected" : "watching read-only") + " ---\x1b[0m");
          if (myRole === "control") { sendJSON({ type: "get_lines" }); refit(); }
        }
        break;
      case "auth":
        closedByServer = true;
        window.WCLogin();
        break;
      case "busy":
        closedByServer = true;
        var s = msg.session;
        var who = s && s.controller ? s.controller.user + " from " + s.controller.ip : "another program";
        flash(msg.message, true, "error");
        term.writeln("\x1b[31m" + msg.message + "\x1b[0m");
        if (s && s.controller) {
          if (msg.allow_view && confirm(portId + " is in use by " + who + ".\n\nWatch the session read-only?\n(You can take control from the toolbar afterwards" +
              (msg.allow_takeover ? ")" : ", if the admin allows it)"))) {
            params.set("mode", "view");
            connect("view");
          }
        }
        break;
      case "notice":
        flash(msg.message, true);
        break;
      case "error":
        if (myRole === null) closedByServer = true;
        flash(msg.message, myRole === null, "error");
        if (myRole === null) term.writeln("\x1b[31m" + msg.message + "\x1b[0m");
        break;
      case "closed":
        closedByServer = true;
        flash(msg.reason, true, "error");
        term.writeln("\r\n\x1b[31m--- " + msg.reason + " ---\x1b[0m");
        break;
      case "lines":
        if (msg.supported === false) { $("lines-group").hidden = true; break; }
        $("dtr").checked = !!msg.dtr;
        $("rts").checked = !!msg.rts;
        break;
    }
  }

  // ---------------------------------------------------------------- toolbar
  $("btn-break").addEventListener("click", function () {
    if (opts.confirmBreak && !confirm("Send BREAK to " + portId + "?\n\nOn a running Sun/Solaris system this halts the OS and drops to the OBP ok prompt (type 'go' to resume).")) return;
    sendJSON({ type: "break", ms: parseInt($("break-ms").value, 10) });
    term.focus();
  });
  $("btn-altbreak").addEventListener("click", function () {
    if (opts.confirmBreak && !confirm("Send the Solaris alternate break sequence (Enter ~ Ctrl-B) to " + portId + "?")) return;
    // Solaris needs a short pause between the characters of the sequence.
    sendBytes(enc.encode("\r"));
    setTimeout(function () { sendBytes(enc.encode("~")); }, 200);
    setTimeout(function () { sendBytes(new Uint8Array([2])); }, 400);
    term.focus();
  });
  $("dtr").addEventListener("change", function () { sendJSON({ type: "lines", dtr: this.checked }); });
  $("rts").addEventListener("change", function () { sendJSON({ type: "lines", rts: this.checked }); });
  $("btn-control").addEventListener("click", function () {
    if (myRole === "control") sendJSON({ type: "release_control" });
    else sendJSON({ type: "take_control" });
    term.focus();
  });
  $("btn-reconnect").addEventListener("click", function () {
    $("notice").hidden = true;
    retries = 0;
    connect(mode === "view" ? "view" : "control");
  });
  $("btn-clear").addEventListener("click", function () { term.clear(); $("opts").open = false; term.focus(); });
  $("btn-save").addEventListener("click", function () { saveLog(); $("opts").open = false; });
  $("opt-enter").addEventListener("change", function () { opts.enter = this.value; saveOpts(); });
  $("opt-bs").addEventListener("change", function () { opts.bs = this.value; saveOpts(); });
  $("opt-font").addEventListener("change", function () {
    opts.font = parseInt(this.value, 10); term.options.fontSize = opts.font; refit(); saveOpts();
  });
  $("opt-confirm-break").addEventListener("change", function () { opts.confirmBreak = this.checked; saveOpts(); });
  $("opt-timestamps").addEventListener("change", function () { opts.timestamps = this.checked; saveOpts(); });

  window.addEventListener("beforeunload", function (e) {
    if (!window.WCLeaving && ws && ws.readyState === 1 && myRole === "control") { e.preventDefault(); e.returnValue = ""; }
  });

  // IPMI power menu (only shown for IPMI SOL sessions)
  $("power-group").addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-power]");
    if (!b || !session || !session.target_id) return;
    var action = b.getAttribute("data-power");
    $("power-menu").open = false;
    if (action !== "status" && action !== "on" &&
        !confirm("Power " + action + " " + portId + "?\n\nThis affects the real machine.")) return;
    var body = { action: action };
    var go = function () {
      flash("Power " + action + "\u2026", true);
      fetch("api/targets/" + encodeURIComponent(session.target_id) + "/power", {
        method: "POST", credentials: "same-origin",
        headers: { "Content-Type": "application/json" }, body: JSON.stringify(body)
      }).then(function (r) { return r.json(); }).then(function (d) {
        if (!d.ok && /No password saved/.test(d.output || "") && !body.password) {
          var p = prompt("BMC password (not saved):");
          if (p) { body.password = p; return go(); }
        }
        flash(d.output || d.error || (d.ok ? "Done" : "Failed"), false, d.ok ? "" : "error");
      }).catch(function (e) { flash(e.message, false, "error"); });
    };
    go();
    term.focus();
  });

  if (!portId) { flash("No port given.", true, "error"); return; }
  updateRole();
  connect(mode);
})();
