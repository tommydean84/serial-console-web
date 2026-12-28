// File browser (SFTP) beside an SSH terminal. It goes through the terminal's
// own login, so it works only while the terminal is connected and in control.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var OPTS = "webconsole.sftpopts";
  var opts = { width: 380, follow: false, hidden: false };
  try { Object.assign(opts, JSON.parse(localStorage.getItem(OPTS)) || {}); } catch (e) {}
  function saveOpts() { try { localStorage.setItem(OPTS, JSON.stringify(opts)); } catch (e) {} }

  var host = null;       // {session(), inControl(), sendLine(text), refit(), flash(msg, kind)}
  var cwd = null, home = null, entries = [], selected = null, loading = false;
  var termCwd = null, seenOsc7 = false;

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function base() { return "api/sftp/" + encodeURIComponent(host.session().key) + "/"; }
  function join(dir, name) { return (dir === "/" ? "" : dir.replace(/\/+$/, "")) + "/" + name; }
  function parent(p) { var i = p.replace(/\/+$/, "").lastIndexOf("/"); return i <= 0 ? "/" : p.slice(0, i); }
  function size(n) {
    if (n == null) return "";
    if (n < 1024) return n + " B";
    var u = ["KB", "MB", "GB", "TB"], i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
    return (n < 10 ? n.toFixed(1) : Math.round(n)) + " " + u[i];
  }
  function when(t) {
    if (!t) return "";
    var d = new Date(t * 1000), now = new Date();
    var pad = function (x) { return (x < 10 ? "0" : "") + x; };
    var date = d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate());
    return (now - d < 180 * 86400000 ? date.slice(5) + " " + pad(d.getHours()) + ":" + pad(d.getMinutes()) : date);
  }

  function api(method, path, query, body) {
    var url = base() + path + (query ? "?" + new URLSearchParams(query).toString() : "");
    return fetch(url, {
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

  function status(text, kind) {
    var s = $("sftp-status");
    s.textContent = text || "";
    s.className = "sftp-status " + (kind || "");
  }

  // ------------------------------------------------------------------ listing
  function load(path, quiet) {
    if (!host.inControl()) { status("Take control of the terminal to browse files.", "error"); return Promise.resolve(); }
    loading = true;
    if (!quiet) status("Loading\u2026");
    return api("GET", "list", { path: path || "." }).then(function (d) {
      if (cwd !== d.path) selected = null;
      cwd = d.path;
      if (home === null && (!path || path === ".")) home = d.path;
      entries = d.entries;
      $("sftp-path").value = cwd;
      status("");
      render();
    }).catch(function (e) {
      status(e.message, "error");
    }).then(function () { loading = false; });
  }

  function icon(e) {
    if (e.type === "dir" || e.target_dir) return "\uD83D\uDCC1";
    if (e.type === "link") return "\uD83D\uDD17";
    return "\uD83D\uDCC4";
  }

  function render() {
    var list = entries.filter(function (e) { return opts.hidden || e.name.charAt(0) !== "."; });
    var rows = list.map(function (e) {
      var isDir = e.type === "dir" || e.target_dir;
      return '<tr data-name="' + esc(e.name) + '"' + (selected === e.name ? ' class="sel"' : "") +
        ' title="' + esc(e.perm + "  " + e.name) + '">' +
        '<td class="sftp-ico">' + icon(e) + "</td>" +
        '<td class="sftp-name">' + esc(e.name) + (e.type === "link" ? ' <span class="muted">\u2192</span>' : "") + "</td>" +
        '<td class="sftp-size">' + (isDir ? "" : esc(size(e.size))) + "</td>" +
        '<td class="sftp-time">' + esc(when(e.mtime)) + "</td></tr>";
    });
    $("sftp-list").innerHTML = '<table><tbody>' +
      (cwd !== "/" ? '<tr data-up="1"><td class="sftp-ico">\u2B11</td><td class="sftp-name" colspan="3">..</td></tr>' : "") +
      rows.join("") + "</tbody></table>" +
      (list.length ? "" : '<p class="muted sftp-empty">' + (entries.length ? "Only hidden files here." : "Empty folder.") + "</p>");
    selectionBar();
  }

  function current() {
    return entries.filter(function (e) { return e.name === selected; })[0] || null;
  }

  function selectionBar() {
    var e = current();
    var bar = $("sftp-selbar");
    if (!e) { bar.hidden = true; return; }
    var isDir = e.type === "dir" || e.target_dir;
    bar.hidden = false;
    bar.innerHTML = '<span class="sftp-selname" title="' + esc(e.name) + '">' + esc(e.name) + "</span>" +
      (isDir ? '<button data-op="open">Open</button>' :
        '<button data-op="edit">Edit</button><button data-op="download" class="secondary">Download</button>') +
      '<button data-op="rename" class="secondary">Rename</button>' +
      '<button data-op="chmod" class="secondary" title="Permissions: ' + esc(e.perm) + '">Permissions</button>' +
      '<button data-op="delete" class="danger">Delete</button>';
  }

  function open(e) {
    if (e.type === "dir" || e.target_dir) return load(join(cwd, e.name));
    if (e.size != null && e.size <= 2 * 1024 * 1024) return edit(join(cwd, e.name));
    download(join(cwd, e.name));
  }

  function download(path) {
    var a = document.createElement("a");
    a.href = base() + "download?" + new URLSearchParams({ path: path }).toString();
    a.download = path.replace(/^.*\//, "");
    document.body.appendChild(a);
    a.click();
    a.remove();
  }

  function op(body, done) {
    status("Working\u2026");
    return api("POST", "op", null, body).then(function () {
      status("");
      return load(cwd, true).then(done);
    }).catch(function (e) { status(e.message, "error"); });
  }

  function doOp(name) {
    var e = current();
    if (!e) return;
    var path = join(cwd, e.name);
    if (name === "open") return open(e);
    if (name === "edit") return edit(path);
    if (name === "download") return download(path);
    if (name === "rename") {
      var to = prompt("New name (or a full path to move it):", e.name);
      if (!to || to === e.name) return;
      return op({ op: "rename", path: path, to: to.charAt(0) === "/" ? to : join(cwd, to) }, function () { selected = to.replace(/^.*\//, ""); render(); });
    }
    if (name === "chmod") {
      var m = prompt("Permissions for " + e.name + " in octal (now " + e.perm + "):", (e.mode || 0).toString(8));
      if (!m) return;
      return op({ op: "chmod", path: path, mode: m });
    }
    if (name === "delete") {
      var isDir = e.type === "dir";
      if (!confirm(isDir ? "Delete the folder " + path + " and everything in it?" : "Delete " + path + "?")) return;
      return op({ op: "delete", path: path }, function () { selected = null; render(); });
    }
  }

  // ------------------------------------------------------------------ upload
  function upload(files) {
    files = Array.prototype.slice.call(files || []);
    if (!files.length || !cwd) return;
    var dir = cwd, i = 0;
    function next() {
      if (i >= files.length) { $("sftp-progress").hidden = true; return load(dir, true); }
      var f = files[i++];
      send(f, false);
    }
    function send(f, overwrite) {
      var xhr = new XMLHttpRequest();
      var q = { dir: dir, name: f.name };
      if (overwrite) q.overwrite = "1";
      xhr.open("POST", base() + "upload?" + new URLSearchParams(q).toString());
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      var bar = $("sftp-progress");
      bar.hidden = false;
      xhr.upload.onprogress = function (ev) {
        bar.textContent = "Uploading " + f.name + (ev.lengthComputable ? " " + Math.floor(ev.loaded * 100 / ev.total) + "%" : "") +
          (files.length > 1 ? " (" + i + " of " + files.length + ")" : "");
      };
      xhr.onload = function () {
        var d = {};
        try { d = JSON.parse(xhr.responseText); } catch (e) {}
        if (xhr.status === 409 && d.exists) {
          if (confirm(f.name + " already exists in " + dir + ". Replace it?")) return send(f, true);
          return next();
        }
        if (xhr.status >= 400) status(f.name + ": " + (d.error || "upload failed"), "error");
        next();
      };
      xhr.onerror = function () { status(f.name + ": upload failed", "error"); next(); };
      bar.textContent = "Uploading " + f.name + "\u2026";
      xhr.send(f);
    }
    next();
  }

  // ------------------------------------------------------------------ editor
  var ed = { path: null, mtime: null, orig: "" };
  function edit(path) {
    status("Opening\u2026");
    api("GET", "read", { path: path }).then(function (d) {
      status("");
      showEditor(d.path, d.text, d.mtime);
    }).catch(function (e) {
      status(e.message, "error");
      if (/binary|too big/.test(e.message) && confirm(e.message + "\n\nDownload it now?")) download(path);
    });
  }
  function showEditor(path, text, mtime) {
    ed = { path: path, mtime: mtime, orig: text };
    $("sftp-ed-path").textContent = path;
    $("sftp-ed-text").value = text;
    $("sftp-ed-state").textContent = "";
    $("sftp-editor").hidden = false;
    $("sftp-ed-text").focus();
    $("sftp-ed-text").setSelectionRange(0, 0);
    $("sftp-ed-text").scrollTop = 0;
  }
  function dirty() { return !$("sftp-editor").hidden && $("sftp-ed-text").value !== ed.orig; }
  function saveEditor(force) {
    var text = $("sftp-ed-text").value;
    $("sftp-ed-state").textContent = "Saving\u2026";
    api("POST", "write", null, { path: ed.path, text: text, mtime: ed.mtime, force: !!force }).then(function (d) {
      ed.orig = text;
      ed.mtime = d.mtime;
      $("sftp-ed-state").textContent = "Saved " + new Date().toLocaleTimeString();
      if (parent(ed.path) === cwd) load(cwd, true);
    }).catch(function (e) {
      if (e.status === 409 && e.data && e.data.conflict) {
        $("sftp-ed-state").textContent = "";
        if (confirm(e.message + " Save over it anyway?")) saveEditor(true);
        return;
      }
      $("sftp-ed-state").textContent = e.message;
    });
  }
  function closeEditor() {
    if (dirty() && !confirm("Close without saving your changes?")) return;
    $("sftp-editor").hidden = true;
    if (host) host.focus();
  }

  // ------------------------------------------------------------------ follow the terminal's folder
  // The shell reports its folder with OSC 7 (file://host/path). Many shells
  // don't by default; "Follow" offers to send a one-line setup for bash/zsh.
  var SETUP = ' if [ -n "$ZSH_VERSION" ]; then _wc7(){ printf \'\\033]7;file://%s%s\\007\' "$HOST" "$PWD"; }; ' +
    'precmd_functions+=(_wc7); else PROMPT_COMMAND=\'printf "\\033]7;file://%s%s\\007" "$HOSTNAME" "$PWD"\'' +
    '"${PROMPT_COMMAND:+;$PROMPT_COMMAND}"; fi';

  function onCwd(path) {
    seenOsc7 = true;
    termCwd = path;
    if (opts.follow && isOpen() && path !== cwd && !loading) load(path, true);
  }
  function setFollow(on) {
    opts.follow = on;
    saveOpts();
    if (!on) return;
    if (termCwd) { if (termCwd !== cwd) load(termCwd); return; }
    if (seenOsc7) return;
    if (!host.inControl()) { status("Take control of the terminal first.", "error"); return; }
    if (confirm("To follow the terminal's folder, the shell has to report it after each command.\n\n" +
                "Send a one-line setup command to the shell now? It works in bash and zsh, lasts until you log out, " +
                "and starts with a space so it stays out of the shell history (when HISTCONTROL ignores spaces).")) {
      host.sendLine(SETUP);
    } else {
      $("sftp-follow").checked = opts.follow = false;
      saveOpts();
    }
  }

  // ------------------------------------------------------------------ panel
  function isOpen() { return !$("sftp").hidden; }
  function toggle(show) {
    var s = host && host.session();
    if (show === undefined) show = !isOpen();
    if (show && !(s && s.sftp)) return;
    $("sftp").hidden = !show;
    $("sftp").style.width = opts.width + "px";
    $("sftp-resize").hidden = !show;
    $("btn-files").classList.toggle("active", show);
    host.refit();
    if (show) {
      if (opts.follow && termCwd) load(termCwd);
      else if (!cwd) load(".");
      else load(cwd, true);
    }
  }

  function init(h) {
    host = h;
    $("sftp-follow").checked = opts.follow;
    $("sftp-hidden").checked = opts.hidden;
    $("btn-files").addEventListener("click", function () { toggle(); });
    $("sftp-close").addEventListener("click", function () { toggle(false); host.focus(); });
    $("sftp-up").addEventListener("click", function () { if (cwd) load(parent(cwd)); });
    $("sftp-home").addEventListener("click", function () { load(home || "."); });
    $("sftp-refresh").addEventListener("click", function () { load(cwd || "."); });
    $("sftp-path").addEventListener("keydown", function (e) {
      if (e.key === "Enter") { e.preventDefault(); load(this.value.trim() || "."); }
    });
    $("sftp-follow").addEventListener("change", function () { setFollow(this.checked); });
    $("sftp-hidden").addEventListener("change", function () { opts.hidden = this.checked; saveOpts(); render(); });
    $("sftp-upload").addEventListener("click", function () { $("sftp-file").value = ""; $("sftp-file").click(); });
    $("sftp-file").addEventListener("change", function () { upload(this.files); });
    $("sftp-newdir").addEventListener("click", function () {
      var n = prompt("New folder name:");
      if (n) op({ op: "mkdir", path: n.charAt(0) === "/" ? n : join(cwd, n) });
    });
    $("sftp-newfile").addEventListener("click", function () {
      var n = prompt("New file name:");
      if (!n) return;
      var p = n.charAt(0) === "/" ? n : join(cwd, n);
      op({ op: "touch", path: p }, function () { edit(p); });
    });
    var list = $("sftp-list");
    list.addEventListener("click", function (ev) {
      var tr = ev.target.closest("tr");
      if (!tr) return;
      if (tr.getAttribute("data-up")) return;
      selected = tr.getAttribute("data-name");
      // only move the highlight: redrawing the rows would break double-click
      Array.prototype.forEach.call(list.querySelectorAll("tr.sel"), function (r) { r.classList.remove("sel"); });
      tr.classList.add("sel");
      selectionBar();
    });
    list.addEventListener("dblclick", function (ev) {
      var tr = ev.target.closest("tr");
      if (!tr) return;
      if (tr.getAttribute("data-up")) return load(parent(cwd));
      var e = entries.filter(function (x) { return x.name === tr.getAttribute("data-name"); })[0];
      if (e) open(e);
    });
    list.addEventListener("dragover", function (ev) { ev.preventDefault(); list.classList.add("drop"); });
    list.addEventListener("dragleave", function () { list.classList.remove("drop"); });
    list.addEventListener("drop", function (ev) {
      ev.preventDefault();
      list.classList.remove("drop");
      upload(ev.dataTransfer.files);
    });
    $("sftp-selbar").addEventListener("click", function (ev) {
      var b = ev.target.closest("button[data-op]");
      if (b) doOp(b.getAttribute("data-op"));
    });
    // editor
    $("sftp-ed-save").addEventListener("click", function () { saveEditor(false); });
    $("sftp-ed-close").addEventListener("click", closeEditor);
    $("sftp-ed-text").addEventListener("keydown", function (e) {
      if ((e.ctrlKey || e.metaKey) && e.key === "s") { e.preventDefault(); saveEditor(false); }
      else if (e.key === "Escape") { e.preventDefault(); closeEditor(); }
      else if (e.key === "Tab") {
        e.preventDefault();
        var t = this, s = t.selectionStart;
        t.value = t.value.slice(0, s) + "\t" + t.value.slice(t.selectionEnd);
        t.selectionStart = t.selectionEnd = s + 1;
      }
    });
    $("sftp-ed-text").addEventListener("input", function () {
      $("sftp-ed-state").textContent = dirty() ? "Not saved" : "";
    });
    window.addEventListener("beforeunload", function (e) {
      if (dirty()) { e.preventDefault(); e.returnValue = ""; }
    });
    // drag the right edge to resize
    var drag = null;
    $("sftp-resize").addEventListener("mousedown", function (e) {
      drag = { x: e.clientX, w: $("sftp").offsetWidth };
      e.preventDefault();
    });
    window.addEventListener("mousemove", function (e) {
      if (!drag) return;
      var w = Math.max(260, Math.min(window.innerWidth - 300, drag.w + e.clientX - drag.x));
      $("sftp").style.width = w + "px";
    });
    window.addEventListener("mouseup", function () {
      if (!drag) return;
      drag = null;
      opts.width = $("sftp").offsetWidth;
      saveOpts();
      host.refit();
    });
  }

  // Called by the terminal whenever the session or control changes.
  function update() {
    var s = host.session();
    var avail = !!(s && s.sftp);
    $("files-group").hidden = !avail;
    $("btn-files").disabled = !host.inControl();
    $("btn-files").title = host.inControl() ? "Browse, upload, download and edit files over this SSH login (SFTP)" :
      "Take control of the terminal to use the file browser";
    if (!avail && isOpen()) toggle(false);
  }

  window.WCSftp = { init: init, update: update, onCwd: onCwd };
})();
