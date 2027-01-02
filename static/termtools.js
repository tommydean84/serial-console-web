// Shared by term.html and multi.html: session transcript for "Save log",
// log file names, and sending a script file line by line.
(function () {
  "use strict";
  var MAX_TRANSCRIPT = 5 * 1024 * 1024;

  function pad(n, w) { n = String(n); while (n.length < (w || 2)) n = "0" + n; return n; }
  function fmtTs(d) {
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + " " +
      pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds()) + "." + pad(d.getMilliseconds(), 3);
  }
  function stamp(d) {
    return d.getFullYear() + pad(d.getMonth() + 1) + pad(d.getDate()) + "-" +
      pad(d.getHours()) + pad(d.getMinutes()) + pad(d.getSeconds());
  }
  function stripAnsi(s) {
    return s.replace(/\x1b\[[0-9;?]*[ -\/]*[@-~]/g, "").replace(/\x1b[()][0-9A-Za-z]/g, "")
      .replace(/\x1b[@-_]/g, "").replace(/\r/g, "").replace(/[\x00-\x08\x0b-\x1f\x7f]/g, "");
  }

  // Everything received, line by line with arrival times (newest 5 MB).
  function Transcript() {
    this.lines = []; this.len = 0; this.partial = ""; this.partialTs = null;
    this.dec = new TextDecoder("utf-8");
    this.started = null;  // set when the log is restarted
  }
  Transcript.prototype.record = function (bytes) {
    var now = new Date();
    var parts = (this.partial + this.dec.decode(bytes, { stream: true })).split("\n");
    if (this.partialTs === null) this.partialTs = now;
    this.partial = parts.pop();
    for (var i = 0; i < parts.length; i++) {
      this.lines.push([this.partialTs, parts[i]]);
      this.len += parts[i].length + 1;
      this.partialTs = now;
    }
    if (!this.partial) this.partialTs = null;
    while (this.len > MAX_TRANSCRIPT && this.lines.length) this.len -= this.lines.shift()[1].length + 1;
  };
  // Start the log over: Save log then only has what arrives from now on.
  Transcript.prototype.reset = function () {
    this.lines = []; this.len = 0; this.partial = ""; this.partialTs = null;
    this.started = new Date();
  };
  Transcript.prototype.text = function (timestamps) {
    var lines = this.lines.slice();
    if (this.partial) lines.push([this.partialTs || new Date(), this.partial]);
    return lines.map(function (l) {
      return (timestamps ? "[" + fmtTs(l[0]) + "] " : "") + stripAnsi(l[1]);
    }).join("\n") + "\n";
  };

  // Default log name for a port or connection, e.g. ttyUSB0-20261226-153012
  function shortId(id) { return String(id || "console").replace(/^t:/, "").replace(/^.*\//, ""); }
  function defaultName(id) { return shortId(id) + "-" + stamp(new Date()); }
  function cleanName(name, id) {
    name = String(name || "").trim().replace(/[\/\\:*?"<>|\x00-\x1f]+/g, "_").replace(/^\.+/, "");
    if (!name) name = defaultName(id);
    if (!/\.log$/i.test(name)) name += ".log";
    return name;
  }
  // The name typed into a log name box is remembered per port/connection.
  function nameKey(id) { return "webconsole.logname:" + id; }
  function loadName(id) { try { return localStorage.getItem(nameKey(id)) || ""; } catch (e) { return ""; } }
  function storeName(id, v) {
    try { if (v) localStorage.setItem(nameKey(id), v); else localStorage.removeItem(nameKey(id)); } catch (e) {}
  }
  function bindNameBox(input, id) {
    input.value = loadName(id);
    input.placeholder = "Log name (optional)";
    input.title = "Name for Save log; .log is added for you. Leave empty for " + shortId(id) + "-<date>-<time>.log. Remembered for this port.";
    input.addEventListener("change", function () { storeName(id, input.value.trim()); sync(); });
    // A small x inside the box empties it and forgets the saved name.
    var wrap = document.createElement("span");
    wrap.className = "logname-wrap";
    input.parentNode.insertBefore(wrap, input);
    wrap.appendChild(input);
    var x = document.createElement("button");
    x.type = "button";
    x.className = "logname-clear";
    x.textContent = "\u00d7";
    x.title = "Clear the log name (Esc in the box does the same)";
    wrap.appendChild(x);
    function sync() { x.hidden = !input.value; }
    function forget() { input.value = ""; storeName(id, ""); sync(); }
    function clear() { forget(); input.focus(); }
    input.wcClearName = forget;
    x.addEventListener("click", clear);
    input.addEventListener("input", sync);
    input.addEventListener("keydown", function (e) { if (e.key === "Escape" && input.value) { e.preventDefault(); e.stopPropagation(); clear(); } });
    sync();
  }

  function download(name, text) {
    var a = document.createElement("a");
    a.href = URL.createObjectURL(new Blob([text], { type: "text/plain" }));
    a.download = name;
    document.body.appendChild(a);
    a.click();
    setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
  }

  // Read a text file of commands. Returns a promise of {name, lines, comments}.
  // Lines whose first non-blank character is # are comments and are not sent.
  function readScript(file) {
    return new Promise(function (resolve, reject) {
      if (file.size > 1024 * 1024) { reject(new Error("Script is larger than 1 MB")); return; }
      var r = new FileReader();
      r.onload = function () {
        var text = String(r.result).replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n");
        var lines = text.split("\n");
        if (lines.length && lines[lines.length - 1] === "") lines.pop();
        if (/[\x00-\x08\x0e-\x1a\x1c-\x1f]/.test(text)) { reject(new Error(file.name + " doesn't look like a text file")); return; }
        var cmds = lines.filter(function (l) { return !/^\s*#/.test(l); });
        resolve({ name: file.name, lines: cmds, comments: lines.length - cmds.length });
      };
      r.onerror = function () { reject(r.error || new Error("Could not read " + file.name)); };
      r.readAsText(file);
    });
  }

  // Send lines one at a time. send(line) returns false to abort (e.g. lost control).
  function runLines(lines, delayMs, send, onProgress, onDone) {
    var i = 0, stopped = false, timer = null;
    function next() {
      if (stopped) return;
      if (i >= lines.length) { onDone(null); return; }
      if (send(lines[i]) === false) { stopped = true; onDone("stopped after " + i + " of " + lines.length + " lines (console not writable)"); return; }
      i++;
      onProgress(i, lines.length);
      timer = setTimeout(next, i < lines.length ? delayMs : 0);
    }
    next();
    return {
      stop: function () {
        if (stopped) return;
        stopped = true; clearTimeout(timer);
        onDone("stopped after " + i + " of " + lines.length + " lines");
      }
    };
  }


  // Find in the scrollback (xterm search addon): a small bar over the terminal.
  // Ctrl+Shift+F opens it, Enter / Shift+Enter step through matches, Esc closes.
  var FIND_DECO = { matchBackground: "#6b5420", matchBorder: "#6b5420", matchOverviewRuler: "#d9a441",
                    activeMatchBackground: "#d9a441", activeMatchBorder: "#ffffff", activeMatchColorOverviewRuler: "#ffffff" };
  function attachSearch(term, host) {
    if (!window.SearchAddon) return null;
    var addon = new window.SearchAddon.SearchAddon({ highlightLimit: 2000 });
    term.loadAddon(addon);
    var bar = document.createElement("div");
    bar.className = "find-bar";
    bar.hidden = true;
    bar.innerHTML = '<input class="find-q" placeholder="Find in scrollback" spellcheck="false">' +
      '<span class="find-count"></span>' +
      '<button type="button" class="secondary find-prev" title="Previous match (Shift+Enter)">&uarr;</button>' +
      '<button type="button" class="secondary find-next" title="Next match (Enter)">&darr;</button>' +
      '<label class="tb-check" title="Match case"><input type="checkbox" class="find-case"> Aa</label>' +
      '<label class="tb-check" title="Regular expression"><input type="checkbox" class="find-re"> .*</label>' +
      '<button type="button" class="secondary find-close" title="Close (Esc)">&times;</button>';
    host.appendChild(bar);
    var q = bar.querySelector(".find-q"), count = bar.querySelector(".find-count");
    function opts(incremental) {
      return { caseSensitive: bar.querySelector(".find-case").checked, regex: bar.querySelector(".find-re").checked,
               incremental: !!incremental, decorations: FIND_DECO };
    }
    function find(back, incremental) {
      if (!q.value) { addon.clearDecorations(); count.textContent = ""; return; }
      var ok;
      try { ok = back ? addon.findPrevious(q.value, opts()) : addon.findNext(q.value, opts(incremental)); }
      catch (e) { ok = false; }
      if (!ok) count.textContent = "no matches";
    }
    addon.onDidChangeResults(function (e) {
      if (!q.value) { count.textContent = ""; return; }
      count.textContent = !e.resultCount ? "no matches" : e.resultIndex < 0 ? e.resultCount + "+ matches" :
        (e.resultIndex + 1) + " of " + e.resultCount;
    });
    function close() {
      bar.hidden = true;
      addon.clearDecorations();
      term.focus();
    }
    function open() {
      bar.hidden = false;
      var sel = term.getSelection();
      if (sel && sel.indexOf("\n") < 0) q.value = sel;
      q.focus();
      q.select();
      if (q.value) find(false, true);
    }
    q.addEventListener("input", function () { find(false, true); });
    q.addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); find(e.shiftKey); }
      else if (e.key === "Escape") { e.preventDefault(); close(); }
    });
    bar.querySelector(".find-next").addEventListener("click", function () { find(false); });
    bar.querySelector(".find-prev").addEventListener("click", function () { find(true); });
    bar.querySelector(".find-close").addEventListener("click", close);
    Array.prototype.forEach.call(bar.querySelectorAll("input[type=checkbox]"), function (c) {
      c.addEventListener("change", function () { find(false, true); q.focus(); });
    });
    return { open: open, close: close };
  }

  // ------------------------------------------------------------ copy / paste
  function legacyCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    var ok = false;
    try { ok = document.execCommand("copy"); } catch (e) {}
    ta.remove();
    return ok;
  }
  function copyText(text) {
    if (!text) return Promise.resolve(false);
    if (navigator.clipboard && window.isSecureContext) {
      return navigator.clipboard.writeText(text).then(function () { return true; }, function () { return legacyCopy(text); });
    }
    return Promise.resolve(legacyCopy(text));
  }

  // Copy, paste, select all, clear and find for a terminal, with shortcuts:
  // Ctrl+Shift+C copy, Ctrl+C copy when text is selected (otherwise it goes to
  // the device), Ctrl+Shift+V paste (the browser's own), Ctrl+Shift+A select
  // all, Ctrl+Shift+L clear screen, Ctrl+Shift+F find. o: {search,
  // copyOnSelect() -> bool, note(text, isError)}.
  function attachEdit(term, host, o) {
    o = o || {};
    var note = o.note || function () {};
    function copy(quiet) {
      // without the blank rows and trailing spaces a full-screen selection picks up
      var s = term.getSelection().replace(/[ \t]+$/gm, "").replace(/\n+$/, "");
      if (!s) { if (!quiet) note("Nothing selected. Drag over text, or use Select all."); return; }
      copyText(s).then(function (ok) {
        if (!ok) note("The browser didn\u2019t allow copying. Right-click the selection and choose Copy.", true);
        else if (!quiet) note("Copied " + s.length + " character" + (s.length === 1 ? "" : "s") + ".");
      });
    }
    function paste() {
      if (!(navigator.clipboard && navigator.clipboard.readText && window.isSecureContext)) {
        note("This browser doesn\u2019t let pages read the clipboard. Press Ctrl+Shift+V or Shift+Insert in the terminal.", true);
        return;
      }
      navigator.clipboard.readText().then(function (t) {
        if (t) term.paste(t);
        term.focus();
      }, function () { note("The browser didn\u2019t allow it. Press Ctrl+Shift+V or Shift+Insert in the terminal.", true); });
    }
    function selectAll() {
      term.selectAll();
      if (o.copyOnSelect && o.copyOnSelect()) copy(true);
    }
    function clear() { term.clear(); term.focus(); }
    function find() { if (o.search) o.search.open(); }
    // Copy on select: whatever the mouse selects goes to the clipboard.
    host.addEventListener("mouseup", function () {
      setTimeout(function () {
        if (o.copyOnSelect && o.copyOnSelect() && term.hasSelection()) copy(true);
      }, 0);
    });
    term.attachCustomKeyEventHandler(function (e) {
      if (e.type !== "keydown" || !e.ctrlKey || e.altKey || e.metaKey) return true;
      var k = (e.key || "").toLowerCase();
      var act = null;
      if (e.shiftKey) act = { c: copy, a: selectAll, l: clear, f: o.search ? find : null }[k];
      else if (k === "c" && term.hasSelection()) act = function () { copy(); term.clearSelection(); };
      if (!act) return true;
      e.preventDefault();   // e.g. Ctrl+Shift+C would open the browser's developer tools
      act();
      return false;
    });
    return { copy: function () { copy(); }, paste: paste, selectAll: selectAll, clear: clear, find: find };
  }

  window.WCTools = {
    Transcript: Transcript, defaultName: defaultName, cleanName: cleanName, bindNameBox: bindNameBox,
    download: download, readScript: readScript, runLines: runLines, attachSearch: attachSearch,
    attachEdit: attachEdit, copyText: copyText
  };
})();
