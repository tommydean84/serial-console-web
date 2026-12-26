// Update / reboot / shut down page (administrators only).
(function () {
  "use strict";
  var $ = function (id) { return document.getElementById(id); };
  var LABEL = {
    "check": "Check for updates", "update": "Install updates",
    "update-reboot": "Install updates and reboot", "update-poweroff": "Install updates and shut down",
    "reboot": "Reboot", "poweroff": "Shut down"
  };
  var CONFIRM = {
    "update": "Install all available updates now? Consoles stay open, but services may restart.",
    "update-reboot": "Install updates, then reboot? All open consoles will be closed.",
    "update-poweroff": "Install updates, then shut down? Someone will need to power it back on.",
    "reboot": "Reboot now? All open consoles will be closed.",
    "poweroff": "Shut down now? Someone will need to power it back on."
  };
  var goingDown = null, wasDown = false, lastLog = "";

  function fmtUptime(s) {
    if (s == null) return "";
    var d = Math.floor(s / 86400), h = Math.floor((s % 86400) / 3600), m = Math.floor((s % 3600) / 60);
    return "up " + (d ? d + "d " : "") + h + "h " + m + "m";
  }
  function setMsg(t, err) { $("msg").textContent = t || ""; $("msg").className = err ? "error" : "hint"; }

  function render(d) {
    $("host").textContent = d.hostname;
    var parts = [fmtUptime(d.uptime)];
    if (d.reboot_required) parts.push("reboot required to finish updates");
    if (d.running.length) parts.push("running: " + d.running.map(function (a) { return LABEL[a] || a; }).join(", "));
    $("state").textContent = parts.filter(Boolean).join(" · ");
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
      if (wasDown) { setMsg("The box is back up."); wasDown = false; goingDown = null; }
      render(d);
    }).catch(function (e) {
      if (goingDown) {
        wasDown = true;
        setMsg(goingDown === "poweroff" ? "The box is shutting down. It will stay off until someone powers it on." :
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
        setTimeout(poll, 800);
      });
    }).catch(function (e) { setMsg(e.message, true); });
  });

  fetch("api/meta", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (m) {
    $("who").textContent = m.user + (m.admin ? " (admin)" : "");
    $("footer").textContent = "webconsole " + m.version;
    if (!m.system) {
      document.querySelector("main").innerHTML = '<section class="panel"><p class="error">Only administrators (members of wheel or sudo) can use this page.</p><p><a href="./">Back to the consoles</a></p></section>';
      return;
    }
    poll();
    setInterval(function () { if (!document.hidden) poll(); }, 2000);
  });
})();
