// File share page: files for devices, serving them (TFTP, HTTP, FTP, SFTP/SCP, NFS) on and off, transfers.
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var data = null;

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function size(n) {
    if (n == null) return "";
    if (n < 1024) return n + " B";
    var u = ["KB", "MB", "GB", "TB"], i = -1;
    do { n /= 1024; i++; } while (n >= 1024 && i < u.length - 1);
    return (n < 10 ? n.toFixed(1) : Math.round(n)) + " " + u[i];
  }
  function when(t) { return t ? new Date(t * 1000).toLocaleString() : ""; }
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

  // Addresses devices can use: one per port, LAN first.
  function hosts() {
    return (data.addresses || []).map(function (a) { return a; });
  }

  var PROTOS = [
    ["tftp", "TFTP", "UDP 69. Most switches and routers; no login."],
    ["http", "HTTP", "http://<box>/dl/<file>. No login."],
    ["ftp", "FTP", "Any user name and password work (e.g. anonymous)."],
    ["sftp", "SFTP / SCP", "Its own SSH server on port 2222 (the box's sshd keeps 22). Any user name and password work."],
    ["nfs", "NFS", "The share folder, read-only unless device uploads are on."]
  ];
  function clock(t) { return new Date(t * 1000).toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" }); }

  function render() {
    var d = data;
    var on = d.serving, run = d.running || {}, err = d.errors || {}, ports = d.ports || {};
    var ips = hosts();
    var ip = ips.length ? ips[0].ip : "<box>";
    // serving state
    var st = $("serve-state");
    if (on && d.draining) {
      var n = d.running_transfers || 0;
      st.innerHTML = '<p><span class="badge busy">Turning off</span> ' + esc(d.draining) + ". " +
        (n ? "Waiting for " + n + " transfer" + (n === 1 ? "" : "s") + " to finish; new ones are refused." : "Stopping now.") + "</p>";
      $("serve-buttons").innerHTML = '<button data-serve="on" class="secondary" title="Keep serving; it then turns off when you log out">Keep it on</button> ' +
        '<button data-serve="off" class="danger" title="Cut off the transfers that are still running (partly uploaded files are deleted)">Turn off now</button>';
    } else if (on) {
      var who = d.owner && d.owner.user;
      st.innerHTML = '<p><span class="badge free">Serving</span> since ' + esc(clock(d.owner && d.owner.since || d.now)) +
        (who ? ", turned on by <b>" + esc(who) + "</b>. Turns off when " + esc(who) + " logs out or the box restarts." :
          ". Turns off when the box restarts.") +
        " Device uploads: <b>" + (d.allow_write ? "allowed" : "off") + "</b>.</p>";
      $("serve-buttons").innerHTML = '<button data-serve="off" class="danger">Turn off</button>';
    } else {
      st.innerHTML = '<p><span class="badge">Off</span> Devices can\'t fetch files right now. XMODEM, YMODEM and ZMODEM on serial terminals work either way.</p>';
      $("serve-buttons").innerHTML = '<button data-serve="on">Turn on</button>';
    }
    // protocol choices, with how each one is doing while serving is on
    var focus = document.activeElement && document.activeElement.getAttribute("data-proto");
    $("protocols").innerHTML = PROTOS.map(function (p) {
      var k = p[0], checked = d.protocols && d.protocols[k];
      var na = (k === "sftp" && !d.sftp_available) ? "asyncssh isn't installed; rerun install.sh" :
        (k === "nfs" && !d.nfs_installed) ? "the NFS server isn't installed; rerun install.sh" : "";
      var state = "";
      if (on && checked) {
        if (err[k]) state = '<span class="error" title="' + esc(err[k]) + '">\u26a0 not running</span>';
        else if (k === "nfs") state = run.nfs ? '<span class="ok">\u25cf ' + (run.nfs === "rw" ? "read-write" : "read-only") + "</span>" : '<span class="muted">starting\u2026</span>';
        else state = run[k] ? '<span class="ok">\u25cf on</span>' : '<span class="muted">off</span>';
      }
      return '<label class="tb-check proto" title="' + esc(na || p[2]) + '"><input type="checkbox" data-proto="' + k + '"' +
        (checked ? " checked" : "") + (na && !checked ? " disabled" : "") + "> " + esc(p[1]) + (state ? " " + state : "") +
        (na ? ' <span class="muted">(not installed)</span>' : "") + "</label>";
    }).join("");
    if (focus) { var f = document.querySelector('[data-proto="' + focus + '"]'); if (f) f.focus(); }
    $("allow-write").checked = !!d.allow_write;
    var errs = PROTOS.filter(function (p) { return on && d.protocols[p[0]] && err[p[0]]; })
      .map(function (p) { return '<p class="error">' + esc(p[1]) + ": " + esc(err[p[0]]) + "</p>"; }).join("");

    var example = (d.files[0] && d.files[0].name) || "file.bin";
    var ex = esc(example), eip = esc(ip), P = d.protocols || {};
    var how = [];
    if (P.tftp) how.push("<b>TFTP</b>: <code>copy tftp://" + eip + "/" + ex + " flash:</code>" + (ports.tftp !== 69 ? " (UDP port " + ports.tftp + ")" : ""));
    if (P.http) how.push("<b>HTTP</b>: <code>copy http://" + eip + "/dl/" + esc(encodeURIComponent(example)) + " flash:</code>");
    if (P.ftp) how.push("<b>FTP</b>: <code>copy ftp://anonymous:x@" + eip + (ports.ftp !== 21 ? ":" + ports.ftp : "") + "/" + ex + " flash:</code>, any user name and password." +
      " Passive mode uses TCP " + ports.ftp_pasv[0] + "-" + ports.ftp_pasv[1] + ".");
    if (P.sftp) how.push("<b>SFTP / SCP</b> on port " + ports.sftp + ": <code>scp -P " + ports.sftp + " any@" + eip + ":" + ex + " .</code> or <code>sftp -P " + ports.sftp + " any@" + eip + "</code>, any user name and password." +
      (d.sftp_fingerprints && d.sftp_fingerprints.length ? ' <span class="muted">Host keys: ' + d.sftp_fingerprints.map(esc).join(", ") + "</span>" : ""));
    if (P.nfs) how.push("<b>NFS</b>: <code>mount -t nfs " + eip + ":" + esc(d.dir) + " /mnt</code> (NFSv4, TCP 2049)");
    $("serve-how").innerHTML = errs + "This box's addresses: " + (ips.length ? ips.map(function (a) {
      return "<code>" + esc(a.ip) + "</code> (" + esc(a.iface) + ")";
    }).join(", ") : "none") + ". Use the one on the device's network." +
      (how.length ? '<ul class="share-how">' + how.map(function (h) { return "<li>" + h + "</li>"; }).join("") + "</ul>" : "");

    // files
    $("free").textContent = d.free != null ? size(d.free) + " free" : "";
    if (!d.files.length) {
      $("files").innerHTML = '<p class="muted">No files yet. Upload firmware or config files, or drag them here.</p>';
    } else {
      $("files").innerHTML = '<table class="hosts"><thead><tr><th>Name</th><th>Size</th><th>Modified</th><th></th></tr></thead><tbody>' +
        d.files.map(function (f) {
          var enc = encodeURIComponent(f.name);
          return "<tr><td><code>" + esc(f.name) + "</code></td><td>" + esc(size(f.size)) + "</td><td>" + esc(when(f.mtime)) +
            '</td><td class="row-actions">' +
            (P.tftp ? '<button class="secondary" data-copy="tftp://' + esc(ip) + "/" + esc(f.name) + '" title="Copy the TFTP address">TFTP</button> ' : "") +
            (P.http ? '<button class="secondary" data-copy="http://' + esc(ip) + "/dl/" + esc(enc) + '" title="Copy the HTTP address">HTTP</button> ' : "") +
            (P.ftp ? '<button class="secondary" data-copy="ftp://' + esc(ip) + (ports.ftp !== 21 ? ":" + ports.ftp : "") + "/" + esc(enc) + '" title="Copy the FTP address">FTP</button> ' : "") +
            '<a class="btn secondary" href="api/share/files/' + esc(enc) + '" download>Download</a> ' +
            '<button class="secondary" data-del="' + esc(f.name) + '">\u2715</button></td></tr>';
        }).join("") + "</tbody></table>";
    }

    // transfers
    var tr = d.transfers || [];
    $("transfers").innerHTML = tr.length ? '<table class="hosts"><thead><tr><th>File</th><th>Who / where</th><th>What</th><th>Progress</th><th>Started</th></tr></thead><tbody>' +
      tr.map(function (t) {
        var pct = t.size ? " (" + Math.min(100, Math.floor(t.bytes * 100 / t.size)) + "%)" : "";
        return "<tr><td><code>" + esc(t.name) + "</code></td><td>" + esc(t.client) + "</td><td>" + esc(t.dir) + "</td><td>" +
          esc(size(t.bytes)) + (t.state === "running" ? pct : "") + " · " +
          '<span class="' + (/fail|timed|cancel/.test(t.state) ? "error" : "") + '">' + esc(t.state) + "</span></td><td>" +
          esc(when(t.started)) + "</td></tr>";
      }).join("") + "</tbody></table>" : '<p class="muted">None yet.</p>';
  }

  function load() {
    return api("GET", "api/share").then(function (d) { data = d; render(); })
      .catch(function (e) { $("files").innerHTML = '<p class="error">' + esc(e.message) + "</p>"; });
  }

  function upload(files) {
    files = Array.prototype.slice.call(files || []);
    var i = 0;
    function next() {
      if (i >= files.length) { $("upload-progress").hidden = true; return load(); }
      send(files[i++], false);
    }
    function send(f, overwrite) {
      var xhr = new XMLHttpRequest();
      var q = new URLSearchParams({ name: f.name });
      if (overwrite) q.set("overwrite", "1");
      xhr.open("POST", "api/share/upload?" + q.toString());
      xhr.setRequestHeader("Content-Type", "application/octet-stream");
      var bar = $("upload-progress");
      bar.hidden = false;
      bar.className = "hint";
      bar.textContent = "Uploading " + f.name + "\u2026";
      xhr.upload.onprogress = function (ev) {
        if (ev.lengthComputable) bar.textContent = "Uploading " + f.name + " " + Math.floor(ev.loaded * 100 / ev.total) + "%" +
          (files.length > 1 ? " (" + i + " of " + files.length + ")" : "");
      };
      xhr.onload = function () {
        var d = {};
        try { d = JSON.parse(xhr.responseText); } catch (e) {}
        if (xhr.status === 409 && d.exists) {
          if (confirm(f.name + " is already in the share. Replace it?")) return send(f, true);
          return next();
        }
        if (xhr.status >= 400) { alert(f.name + ": " + (d.error || "upload failed")); }
        next();
      };
      xhr.onerror = function () { alert(f.name + ": upload failed"); next(); };
      xhr.send(f);
    }
    next();
  }

  document.addEventListener("click", function (ev) {
    var b = ev.target.closest("button");
    if (!b) return;
    var s = b.getAttribute("data-serve");
    if (s !== null) {
      b.disabled = true;
      api("POST", "api/share/settings", { serving: s === "on" }).then(function (d) { data = d; render(); })
        .catch(function (e) { alert(e.message); b.disabled = false; });
      return;
    }
    var del = b.getAttribute("data-del");
    if (del) {
      if (!confirm("Delete " + del + " from the file share?")) return;
      api("DELETE", "api/share/files/" + encodeURIComponent(del)).then(load).catch(function (e) { alert(e.message); });
      return;
    }
    var cp = b.getAttribute("data-copy");
    if (cp) {
      var done = function () { var t = b.textContent; b.textContent = "Copied"; setTimeout(function () { b.textContent = t; }, 1200); };
      if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(cp).then(done, function () { prompt("Copy:", cp); });
      else prompt("Copy:", cp);
    }
  });
  $("protocols").addEventListener("change", function (ev) {
    var k = ev.target.getAttribute("data-proto");
    if (!k) return;
    var p = {};
    p[k] = ev.target.checked;
    api("POST", "api/share/settings", { protocols: p }).then(function (d) { data = d; render(); }).catch(function (e) { alert(e.message); load(); });
  });
  $("allow-write").addEventListener("change", function () {
    api("POST", "api/share/settings", { allow_write: this.checked }).then(function (d) { data = d; render(); });
  });
  $("upload").addEventListener("click", function () { $("upload-file").value = ""; $("upload-file").click(); });
  $("upload-file").addEventListener("change", function () { upload(this.files); });
  var drop = $("files");
  drop.addEventListener("dragover", function (ev) { ev.preventDefault(); drop.classList.add("drop"); });
  drop.addEventListener("dragleave", function () { drop.classList.remove("drop"); });
  drop.addEventListener("drop", function (ev) { ev.preventDefault(); drop.classList.remove("drop"); upload(ev.dataTransfer.files); });

  fetch("api/meta", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (m) {
    $("who").textContent = m.user + (m.admin ? " (admin)" : "");
    $("footer").textContent = "webconsole " + m.version;
  });
  load();
  setInterval(function () { if (!document.hidden) load(); }, 3000);
})();
