// File share page: files for devices, TFTP/HTTP serving on and off, transfers.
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

  function render() {
    var d = data;
    // serving state
    var st = $("serve-state");
    if (d.serving) {
      var left = d.until ? Math.max(0, Math.round((d.until - d.now) / 60)) : null;
      st.innerHTML = '<p><span class="badge free">Serving</span> TFTP' + (d.tftp_running ? "" : " (not running)") + " and HTTP are on" +
        (left !== null ? ", turning off in " + (left >= 60 ? Math.floor(left / 60) + " h " + (left % 60) + " min" : left + " min") : ", until you turn them off") +
        ". Device uploads: <b>" + (d.allow_write ? "allowed" : "off") + "</b>.</p>" +
        (d.tftp_error ? '<p class="error">' + esc(d.tftp_error) + "</p>" : "");
      $("serve-buttons").innerHTML = '<button data-serve="off" class="danger">Turn off</button>';
    } else {
      st.innerHTML = '<p><span class="badge">Off</span> Devices can\'t fetch files right now. XMODEM, YMODEM and ZMODEM on serial terminals work either way.</p>';
      $("serve-buttons").innerHTML = "Turn on for " +
        '<button data-serve="1" class="secondary">1 hour</button> ' +
        '<button data-serve="4" class="secondary">4 hours</button> ' +
        '<button data-serve="24" class="secondary">1 day</button> ' +
        '<button data-serve="0" class="secondary">until turned off</button>';
    }
    $("allow-write").checked = !!d.allow_write;
    var ips = hosts();
    var ip = ips.length ? ips[0].ip : "<box>";
    var example = (d.files[0] && d.files[0].name) || "file.bin";
    $("serve-how").innerHTML = "This box's addresses: " + (ips.length ? ips.map(function (a) {
      return "<code>" + esc(a.ip) + "</code> (" + esc(a.iface) + ")";
    }).join(", ") : "none") + ". Use the one on the device's network." +
      "<br>Cisco IOS: <code>copy tftp://" + esc(ip) + "/" + esc(example) + " flash:</code> or <code>copy http://" + esc(ip) + "/dl/" + esc(example) + " flash:</code>" +
      (d.tftp_port !== 69 ? "<br>TFTP is on UDP port " + d.tftp_port + "." : "");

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
            '<button class="secondary" data-copy="tftp://' + esc(ip) + "/" + esc(f.name) + '" title="Copy the TFTP address">TFTP</button> ' +
            '<button class="secondary" data-copy="http://' + esc(ip) + "/dl/" + esc(enc) + '" title="Copy the HTTP address">HTTP</button> ' +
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
      var body = s === "off" ? { serving: false } : { serving: true, hours: parseFloat(s) };
      api("POST", "api/share/settings", body).then(function (d) { data = d; render(); }).catch(function (e) { alert(e.message); });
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
