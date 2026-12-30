// Update / reboot / shut down page (administrators only).
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var LABEL = {
    "check": "Check for updates", "update": "Install updates",
    "update-reboot": "Install updates and reboot", "update-poweroff": "Install updates and shut down",
    "reboot": "Reboot", "poweroff": "Shut down",
    "app-check": "Check for a new webconsole version", "app-update": "Update webconsole"
  };
  var CONFIRM = {
    "update": "Install all available updates now? Consoles stay open, but services may restart.",
    "update-reboot": "Install updates, then reboot? All open consoles will be closed.",
    "update-poweroff": "Install updates, then shut down? Someone will need to power it back on.",
    "reboot": "Reboot now? All open consoles will be closed.",
    "poweroff": "Shut down now? Someone will need to power it back on.",
    "app-update": "Pull the latest webconsole from its git repository and re-run install.sh? Open consoles are disconnected for a few seconds while the service restarts."
  };
  var version = null;
  var goingDown = null, wasDown = false, lastLog = "";

  function fmtUptime(s) {
    if (s == null) return "";
    var d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    return "up " + (d ? d + "d " : "") + h + "h " + m + "m";
  }
  function setMsg(t, err) { $("msg").textContent = t || ""; $("msg").className = err ? "error" : "hint"; }

  function render(d) {
    $("host").textContent = d.hostname + (d.mdns_name ? " (" + d.mdns_name + ")" : "");
    var parts = [fmtUptime(d.uptime)];
    if (d.reboot_required) parts.push("reboot required to finish updates");
    if (d.running.length) parts.push("running: " + d.running.map(function (a) { return LABEL[a] || a; }).join(", "));
    $("state").textContent = parts.filter(Boolean).join(" · ");
    var app = d.app || {}, t = "Installed: " + (version || "?") + (app.installed ? " (" + app.installed.slice(0, 7) + ")" : "");
    if (app.error) t += ". Last check failed: " + app.error;
    else if (app.behind === 0) t += ". Up to date as of " + new Date(app.checked * 1000).toLocaleString();
    else if (app.behind > 0) t += ". " + app.behind + " new change(s) available" + (app.available ? ", version " + app.available : "") + ".";
    else t += ". Not checked yet.";
    $("app-state").textContent = t;
    Array.prototype.forEach.call(document.querySelectorAll("button[data-action]"), function (b) {
      b.disabled = d.running.length > 0 || !!goingDown;
    });
    if (d.log !== lastLog) {
      var pre = $("log");
      var atBottom = pre.scrollTop + pre.clientHeight >= pre.scrollHeight - 20;
      pre.textContent = d.log || "(nothing yet)";
      if (atBottom || !lastLog) pre.scrollTop = pre.scrollHeight;
      lastLog = d.log;
    }
  }

  function poll() {
    fetch("api/system", { credentials: "same-origin" }).then(function (r) {
      return r.json().then(function (d) { if (!r.ok) throw new Error(d.error || "HTTP " + r.status); return d; });
    }).then(function (d) {
      if (wasDown && goingDown === "restart") { location.reload(); return; }
      if (wasDown) { setMsg("The box is back up."); wasDown = false; goingDown = null; }
      if (goingDown === "restart" && d.running.indexOf("app-update") < 0) { goingDown = null; location.reload(); return; }
      render(d);
    }).catch(function (e) {
      if (goingDown) {
        wasDown = true;
        setMsg(goingDown === "poweroff" ? "The box is shutting down. It will stay off until someone powers it on." :
          goingDown === "restart" ? "webconsole is restarting with the new version\u2026 (this page reloads by itself)" :
          "Waiting for the box to come back\u2026 (this page reconnects by itself)");
      } else {
        setMsg(e.message, true);
      }
    });
  }

  document.querySelector(".sys-actions").addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-action]");
    if (!b) return;
    var a = b.getAttribute("data-action");
    if (CONFIRM[a] && !confirm(CONFIRM[a])) return;
    setMsg(LABEL[a] + "\u2026");
    fetch("api/system/" + a, { method: "POST", credentials: "same-origin" }).then(function (r) {
      return r.json().then(function (d) {
        setMsg(d.message || d.error, !r.ok || !d.ok);
        if (r.ok && d.ok && /reboot|poweroff/.test(a)) goingDown = /poweroff/.test(a) ? "poweroff" : "reboot";
        if (r.ok && d.ok && a === "app-update") goingDown = "restart";
        setTimeout(poll, 800);
      });
    }).catch(function (e) { setMsg(e.message, true); });
  });

  // ------------------------------------------------------------- console users
  function esc(t) {
    return String(t == null ? "" : t).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function userMsg(t, err) { $("user-msg").textContent = t || ""; $("user-msg").className = err ? "error" : "hint"; }
  function loadUsers() {
    fetch("api/users", { credentials: "same-origin" }).then(function (r) {
      return r.json().then(function (d) { if (!r.ok) throw new Error(d.error || "HTTP " + r.status); return d; });
    }).then(function (d) {
      $("users-group").textContent = d.group;
      var rows = d.users.filter(function (u) { return !u.admin; }).map(function (u) {
        return '<tr data-user="' + esc(u.user) + '"><td><b>' + esc(u.user) + "</b></td><td class=\"muted\">" +
          (u.created_here ? "web-only account" : "existing Linux account") + '</td><td class="row-actions">' +
          '<button class="secondary" data-pick="passwd">Set password</button> ' +
          '<button class="secondary" data-pick="delete">' + (u.created_here ? "Delete" : "Remove") + "</button></td></tr>";
      });
      var admins = d.users.filter(function (u) { return u.admin; }).map(function (u) { return esc(u.user); });
      $("users-table").innerHTML = "<tbody>" + (rows.join("") || '<tr><td class="muted">No console users yet.</td></tr>') +
        (admins.length ? '<tr><td colspan="3" class="muted">Also in the group, but administrators: ' + admins.join(", ") + "</td></tr>" : "") +
        "</tbody>";
    }).catch(function (e) { $("users-table").innerHTML = '<tbody><tr><td class="error">' + esc(e.message) + "</td></tr></tbody>"; });
  }
  var userOp = "add";
  $("users-table").addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-pick]");
    if (!b) return;
    var f = $("user-form");
    f.user.value = b.closest("tr").getAttribute("data-user");
    userMsg(b.getAttribute("data-pick") === "passwd" ? "Type the new password and your own password, then press Set password." :
      "Type your own password, then press Delete.");
    (b.getAttribute("data-pick") === "passwd" ? f.password : f.admin_password).focus();
  });
  $("user-form").addEventListener("click", function (ev) {
    var b = ev.target.closest("button[data-op]");
    if (b) userOp = b.getAttribute("data-op");
  });
  $("user-form").addEventListener("submit", function (ev) {
    ev.preventDefault();
    var f = ev.target, body = { op: userOp, user: f.user.value.trim(), password: f.password.value, admin_password: f.admin_password.value };
    if (!body.user) { userMsg("Enter a user name.", true); return; }
    if (!body.admin_password) { userMsg("Enter your own password to confirm.", true); f.admin_password.focus(); return; }
    if (userOp === "delete" && !confirm("Delete or remove " + body.user + "? They are logged out at once.")) return;
    if (userOp !== "delete" && body.password && body.password.length < 8) { userMsg("Passwords need at least 8 characters.", true); return; }
    userMsg("Working\u2026");
    Array.prototype.forEach.call(f.querySelectorAll("button"), function (x) { x.disabled = true; });
    fetch("api/users", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })
      .then(function (r) { return r.json().then(function (d) { if (!r.ok) throw new Error(d.error || "HTTP " + r.status); return d; }); })
      .then(function (d) { userMsg(d.message); f.password.value = ""; f.admin_password.value = ""; if (userOp !== "passwd") f.user.value = ""; loadUsers(); })
      .catch(function (e) { userMsg(e.message, true); })
      .then(function () { Array.prototype.forEach.call(f.querySelectorAll("button"), function (x) { x.disabled = false; }); });
  });

  fetch("api/meta", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (m) {
    $("who").textContent = m.user + (m.admin ? " (admin)" : "");
    $("footer").textContent = "webconsole " + m.version;
    version = m.version;
    if (!m.system) {
      document.querySelector("main").innerHTML = '<section class="panel"><p class="error">Only administrators (members of wheel or sudo) can use this page.</p><p><a href="./">Back to the consoles</a></p></section>';
      return;
    }
    poll();
    if (m.auth_mode === "pam") loadUsers(); else $("users-panel").hidden = true;
    setInterval(function () { if (!document.hidden) poll(); }, 2000);
  });
})();
