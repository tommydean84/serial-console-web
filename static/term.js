// One serial terminal per browser tab.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var params = new URLSearchParams(location.search);
  var targetId = params.get("target");
  var portId = params.get("port") || (targetId ? "connection" : null);
  var mode = params.get("mode") || "control";
  var OPTS = "webconsole.termopts";

  var ws = null, myRole = null, session = null, closedByServer = false, retries = 0, me = null;
  var enc = new TextEncoder();

  // ---------------------------------------------------------------- options
  var opts = { enter: "cr", bs: "del", font: 14, confirmBreak: true, timestamps: false, lineDelay: 300, copyOnSelect: true };
  try { Object.assign(opts, JSON.parse(localStorage.getItem(OPTS)) || {}); } catch (e) {}
  function saveOpts() { try { localStorage.setItem(OPTS, JSON.stringify(opts)); } catch (e) {} }
  $("opt-enter").value = opts.enter;
  $("opt-bs").value = opts.bs;
  $("opt-font").value = String(opts.font);
  $("opt-confirm-break").checked = opts.confirmBreak;
  $("opt-timestamps").checked = opts.timestamps;
  $("opt-linedelay").value = String(opts.lineDelay);
  $("opt-copysel").checked = opts.copyOnSelect;

  // ---------------------------------------------------------------- terminal
  var term = new Terminal({
    fontFamily: '"DejaVu Sans Mono", "Cascadia Mono", Menlo, Consolas, monospace',
    fontSize: opts.font,
    scrollback: 20000,
    cursorBlink: true,
    convertEol: false,
    allowProposedApi: true,   // search highlights use decorations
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

  // The shell's current folder (OSC 7), for the file browser's "Follow".
  if (term.parser && term.parser.registerOscHandler) {
    term.parser.registerOscHandler(7, function (data) {
      var m = /^file:\/\/[^\/]*(\/.*)$/.exec(data);
      if (m && window.WCSftp) {
        var path = m[1];
        try { path = decodeURIComponent(path); } catch (e) {}
        window.WCSftp.onCwd(path);
      }
      return true;
    });
  }

  document.title = portId + " · console";
  $("title").textContent = portId || "(no port)";

  function sendBytes(bytes) {
    if (ws && ws.readyState === 1 && myRole === "control") ws.send(bytes);
  }
  function sendJSON(o) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); }

  term.onData(function (data) {
    if (myRole !== "control") { flash("You are watching read-only. Use \u201c" + $("btn-control").textContent + "\u201d to type."); return; }
    if (data === "\r") data = opts.enter === "crlf" ? "\r\n" : opts.enter === "lf" ? "\n" : "\r";
    else if (data === "\x7f" && opts.bs === "bs") data = "\x08";
    sendBytes(enc.encode(data));
  });
  term.onBinary(function (data) {
    var b = new Uint8Array(data.length);
    for (var i = 0; i < data.length; i++) b[i] = data.charCodeAt(i) & 255;
    sendBytes(b);
  });

  // ---------------------------------------------------------------- Save log, scripts
  var T = window.WCTools;
  var search = T.attachSearch(term, $("terminal"));
  // Copy / paste / select all / find / clear screen, in the Menu and as shortcuts
  var edit = T.attachEdit(term, $("terminal"), {
    search: search,
    copyOnSelect: function () { return opts.copyOnSelect; },
    note: function (text, err) { flash(text, false, err ? "error" : ""); }
  });
  if (!search) document.querySelector('[data-edit="find"]').hidden = true;
  document.querySelector("#opts .edit-menu").addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-edit]");
    if (!b) return;
    $("opts").open = false;
    edit[b.getAttribute("data-edit")]();
    if (b.getAttribute("data-edit") !== "find") term.focus();
  });
  var transcript = new T.Transcript();
  var logKey = targetId ? "t:" + targetId : portId;
  T.bindNameBox($("logname"), logKey);
  function record(bytes) { transcript.record(bytes); }
  function saveLog() {
    T.download(T.cleanName($("logname").value, portId), transcript.text(opts.timestamps));
  }
  function restartLog() {
    if (transcript.len && !confirm("Restart the log? Everything captured so far is dropped, and Save log will only include output from now on.")) return;
    transcript.reset();
    term.writeln("\r\n\x1b[2m--- log restarted " + new Date().toLocaleTimeString() + " ---\x1b[0m");
    term.focus();
  }

  var script = null;
  function scriptUI(running, text) {
    $("btn-script").hidden = running;
    $("btn-script-stop").hidden = !running;
    $("script-progress").textContent = text || "";
  }
  function startScript(file) {
    T.readScript(file).then(function (sc) {
      if (!sc.lines.length) { flash(sc.name + (sc.comments ? " has only comment lines" : " is empty")); return; }
      if (myRole !== "control") { flash("Take control first: this tab is read-only.", false, "error"); return; }
      if (!confirm("Send " + sc.lines.length + " line" + (sc.lines.length === 1 ? "" : "s") + " from " + sc.name +
                   " to " + portId + ", " + opts.lineDelay + " ms apart?" +
                   (sc.comments ? "\n(" + sc.comments + " comment line" + (sc.comments === 1 ? "" : "s") + " starting with # skipped)" : "") +
                   "\n\nFirst line: " + sc.lines[0].slice(0, 80))) return;
      scriptUI(true, sc.name + ": 0/" + sc.lines.length);
      script = T.runLines(sc.lines, opts.lineDelay, function (line) {
        if (!(ws && ws.readyState === 1 && myRole === "control")) return false;
        sendBytes(enc.encode(line + enterSeq()));
      }, function (n, total) {
        $("script-progress").textContent = sc.name + ": " + n + "/" + total;
      }, function (err) {
        script = null;
        scriptUI(false);
        flash(err ? "Script " + err + "." : "Script " + sc.name + " sent (" + sc.lines.length + " lines).", false, err ? "error" : "");
        term.focus();
      });
    }).catch(function (e) { flash(e.message, false, "error"); });
  }
  function enterSeq() { return opts.enter === "crlf" ? "\r\n" : opts.enter === "lf" ? "\n" : "\r"; }

  // Snippets: one line goes out at once, several like a script.
  function sendSnippet(lines, name) {
    if (myRole !== "control") { flash("Take control first: this tab is read-only.", false, "error"); return; }
    if (script) { flash("A script is still running.", false, "error"); return; }
    if (lines.length === 1) { sendBytes(enc.encode(lines[0] + enterSeq())); term.focus(); return; }
    scriptUI(true, name + ": 0/" + lines.length);
    script = T.runLines(lines, opts.lineDelay, function (line) {
      if (!(ws && ws.readyState === 1 && myRole === "control")) return false;
      sendBytes(enc.encode(line + enterSeq()));
    }, function (n, total) {
      $("script-progress").textContent = name + ": " + n + "/" + total;
    }, function (err) {
      script = null;
      scriptUI(false);
      if (err) flash("Snippet " + err + ".", false, "error");
      term.focus();
    });
  }
  if (window.WCSnippets) {
    window.WCSnippets.attach($("snippets-holder"), function (lines, name) { $("opts").open = false; sendSnippet(lines, name); },
      function () { term.focus(); }, true);
    $("btn-autoreply").addEventListener("click", function () {
      if (session && session.console_id) window.WCSnippets.editReplies(session.console_id, portId, function () { term.focus(); });
    });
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

  // Same rule as the server: admins take control from console users, the same
  // person takes it from their other tab, everyone else has to ask.
  function mustAsk() {
    var c = session && session.controller;
    if (!c || !me || c.id === me.id) return false;
    return !(c.user === me.user || (me.admin && !c.admin));
  }

  // Someone asked the person typing here for control: Allow / Deny bar.
  function showRequest(m) {
    var bar = document.createElement("div");
    bar.className = "ctl-request";
    bar.setAttribute("data-id", m.id);
    bar.innerHTML = "<span></span> <button data-allow=\"1\">Allow</button> <button class=\"secondary\" data-allow=\"0\">Deny</button>";
    bar.firstChild.textContent = m.user + " (" + m.ip + ") asks for control of this console. If you allow it, you will watch read-only.";
    bar.addEventListener("click", function (ev) {
      var b = ev.target.closest("button[data-allow]");
      if (!b) return;
      sendJSON({ type: "control_answer", id: m.id, allow: b.getAttribute("data-allow") === "1" });
      bar.remove();
      term.focus();
    });
    $("notice").parentNode.insertBefore(bar, $("notice"));
    setTimeout(function () { bar.remove(); }, (m.timeout || 60) * 1000);
  }

  function updateRole() {
    var r = $("role");
    var ctl = myRole === "control";
    r.textContent = myRole ? (ctl ? "control" : "read-only") : "";
    r.className = "badge " + (ctl ? "free" : "busy");
    ["btn-break", "btn-altbreak", "dtr", "rts", "break-ms", "btn-script", "xfer-send", "xfer-recv", "xfer-upload"].forEach(function (id) { $(id).disabled = !ctl; });
    if (!ctl && script) script.stop();
    var b = $("btn-control");
    b.hidden = !myRole;
    b.textContent = ctl ? "Release control" : mustAsk() ? "Ask for control" : "Take control";
    $("watchers").innerHTML = session ? window.WCWatchers(session.viewers, me && me.id) : "";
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
      $("xfer-group").hidden = !session.xfer_ok;
      $("btn-autoreply").hidden = !session.console_id || !window.WCSnippets;
      $("btn-autoreply").textContent = "Auto-replies" + (session.auto_replies ? " (" + session.auto_replies + ")" : "");
      if (session.kind === "ipmi") $("btn-break").title = "Send BREAK over SOL (ipmitool ~B)";
      if (session.kind === "telnet") $("btn-break").title = "Send a telnet BREAK";
    }
    if (window.WCSftp) window.WCSftp.update();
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
    var sock = ws = new WebSocket(wsUrl(m));
    ws.binaryType = "arraybuffer";
    ws.onopen = function () { if (sock === ws) setConn("connected"); };
    ws.onmessage = function (ev) {
      if (sock !== ws) return;  // an older connection that is closing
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
      if (sock !== ws) return;  // replaced by a newer connection (e.g. after "busy")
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
      case "xfer":
        showXfer(msg.xfer);
        break;
      case "status":
        retries = 0;
        var firstStatus = myRole === null;
        session = msg.session;
        me = msg.you;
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
          if (msg.can_force && msg.allow_view) {
            if (confirm(portId + " is in use by " + who + ".\n\nTake control now? They become read-only.\n(Cancel to just watch.)")) {
              params.set("mode", "takeover"); connect("takeover");
            } else { params.set("mode", "view"); connect("view"); }
          } else if (msg.allow_takeover && msg.allow_view) {
            if (confirm(portId + " is in use by " + who + ".\n\nAsk " + s.controller.user + " for control? You watch read-only until they answer.\n(Cancel to just watch.)")) {
              params.set("mode", "takeover"); connect("takeover");
            } else { params.set("mode", "view"); connect("view"); }
          } else if (msg.allow_view && confirm(portId + " is in use by " + who + ".\n\nWatch the session read-only?")) {
            params.set("mode", "view");
            connect("view");
          }
        }
        break;
      case "control_request":
        showRequest(msg);
        break;
      case "control_request_done":
        Array.prototype.forEach.call(document.querySelectorAll('.ctl-request[data-id="' + msg.id + '"]'), function (el) { el.remove(); });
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
  $("btn-save").addEventListener("click", saveLog);
  $("btn-restart-log").addEventListener("click", restartLog);
  $("logname").addEventListener("keydown", function (e) { if (e.key === "Enter") { e.preventDefault(); saveLog(); } });
  $("btn-script").addEventListener("click", function () { $("script-file").value = ""; $("script-file").click(); });
  // Files, Auto-replies and Upload script close the Menu (Snippets opens in place)
  document.querySelector("#opts .tools-menu").addEventListener("click", function (ev) {
    var b = ev.target.closest("button");
    if (b && !b.closest(".snip-inline")) $("opts").open = false;
  });
  $("script-file").addEventListener("change", function () { if (this.files[0]) startScript(this.files[0]); });
  $("btn-script-stop").addEventListener("click", function () { if (script) script.stop(); });
  $("opt-linedelay").addEventListener("change", function () { opts.lineDelay = parseInt(this.value, 10); saveOpts(); });
  $("opt-enter").addEventListener("change", function () { opts.enter = this.value; saveOpts(); });
  $("opt-bs").addEventListener("change", function () { opts.bs = this.value; saveOpts(); });
  $("opt-font").addEventListener("change", function () {
    opts.font = parseInt(this.value, 10); term.options.fontSize = opts.font; refit(); saveOpts();
  });
  $("opt-confirm-break").addEventListener("change", function () { opts.confirmBreak = this.checked; saveOpts(); });
  $("opt-timestamps").addEventListener("change", function () { opts.timestamps = this.checked; saveOpts(); });
  $("opt-copysel").addEventListener("change", function () { opts.copyOnSelect = this.checked; saveOpts(); });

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

  // ---------------------------------------------------------------- XMODEM / YMODEM / ZMODEM
  var PROTO_LABEL = { xmodem: "XMODEM", xmodem1k: "XMODEM-1K", ymodem: "YMODEM", zmodem: "ZMODEM" };
  function fmtSize(n) {
    if (n == null) return "";
    if (n < 1024) return n + " B";
    if (n < 1048576) return (n / 1024).toFixed(n < 10240 ? 1 : 0) + " KB";
    return (n / 1048576).toFixed(1) + " MB";
  }
  function loadShareFiles(select) {
    return fetch("api/share", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (d) {
      var sel = $("xfer-file"), keep = select || sel.value;
      sel.innerHTML = (d.files || []).map(function (f) {
        return '<option value="' + f.name.replace(/"/g, "&quot;") + '">' + f.name.replace(/</g, "&lt;") + " (" + fmtSize(f.size) + ")</option>";
      }).join("") || '<option value="">(no files yet)</option>';
      if (keep) sel.value = keep;
      $("xfer-proto").value = opts.xferProto || "xmodem";
    });
  }
  $("xfer-menu").addEventListener("toggle", function () { if (this.open) loadShareFiles(); });
  $("xfer-proto").addEventListener("change", function () { opts.xferProto = this.value; saveOpts(); });
  $("xfer-send").addEventListener("click", function () {
    var name = $("xfer-file").value;
    if (!name) { flash("Upload a file first.", false, "error"); return; }
    $("xfer-menu").open = false;
    sendJSON({ type: "xfer_start", proto: $("xfer-proto").value, dir: "send", name: name });
  });
  $("xfer-recv").addEventListener("click", function () {
    var proto = $("xfer-proto").value, name = "";
    if (proto.indexOf("xmodem") === 0) {
      name = prompt("XMODEM doesn't carry a file name. Save the received file in the file share as:", "received-" + new Date().toISOString().slice(0, 10) + ".bin");
      if (!name) return;
    }
    $("xfer-menu").open = false;
    sendJSON({ type: "xfer_start", proto: proto, dir: "receive", name: name });
    flash("Waiting for the device to send. Start the send on the device now.", false);
  });
  $("xfer-upload").addEventListener("click", function () { $("xfer-upload-file").value = ""; $("xfer-upload-file").click(); });
  $("xfer-upload-file").addEventListener("change", function () {
    var f = this.files[0];
    if (!f) return;
    var go = function (overwrite) {
      var xhr = new XMLHttpRequest();
      var q = new URLSearchParams({ name: f.name });
      if (overwrite) q.set("overwrite", "1");
      xhr.open("POST", "api/share/upload?" + q.toString());
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      xhr.upload.onprogress = function (ev) {
        if (ev.lengthComputable) $("xfer-send").textContent = "Uploading " + Math.floor(ev.loaded * 100 / ev.total) + "%";
      };
      xhr.onload = function () {
        $("xfer-send").textContent = "Send to device";
        var d = {};
        try { d = JSON.parse(xhr.responseText); } catch (e) {}
        if (xhr.status === 409 && d.exists) { if (confirm(f.name + " is already in the file share. Replace it?")) go(true); else loadShareFiles(f.name); return; }
        if (xhr.status >= 400) { flash(d.error || "Upload failed", false, "error"); return; }
        loadShareFiles(d.name);
      };
      xhr.send(f);
    };
    go(false);
  });
  function showXfer(x) {
    var bar = $("xfer-bar");
    var what = (x.dir === "send" ? "Sending " : "Receiving ") + (x.name || "") + " by " + (PROTO_LABEL[x.proto] || x.proto);
    if (x.state === "running") {
      var pct = x.size ? Math.min(100, Math.floor(x.bytes * 100 / x.size)) : null;
      var secs = Math.max(1, Date.now() / 1000 - x.started);
      bar.innerHTML = "";
      var t = document.createElement("span");
      t.textContent = what + ": " + fmtSize(x.bytes) + (x.size ? " of " + fmtSize(x.size) + " (" + pct + "%)" : "") +
        (x.bytes ? ", " + fmtSize(x.bytes / secs) + "/s" : ", waiting for the device") + ". The terminal is paused until it's done.";
      bar.appendChild(t);
      if (pct !== null) {
        var p = document.createElement("progress");
        p.max = 100; p.value = pct;
        bar.appendChild(p);
      }
      var c = document.createElement("button");
      c.className = "danger"; c.textContent = "Cancel";
      c.onclick = function () { sendJSON({ type: "xfer_cancel" }); };
      bar.appendChild(c);
      bar.hidden = false;
    } else {
      bar.hidden = true;
      var ok = x.state === "done";
      flash(what + (ok ? ": done, " + fmtSize(x.bytes) + "." : ": " + x.state + (x.error ? " (" + x.error + ")" : "") + "."), !ok, ok ? "" : "error");
      term.writeln("\r\n\x1b[2m--- " + what + ": " + x.state + " ---\x1b[0m");
    }
  }

  if (window.WCSftp) {
    window.WCSftp.init({
      session: function () { return session; },
      inControl: function () { return myRole === "control"; },
      sendLine: function (text) {
        sendBytes(enc.encode(text + (opts.enter === "crlf" ? "\r\n" : opts.enter === "lf" ? "\n" : "\r")));
      },
      refit: function () { setTimeout(refit, 20); },
      focus: function () { term.focus(); }
    });
  }

  if (!portId) { flash("No port given.", true, "error"); return; }
  updateRole();
  connect(mode);
})();
