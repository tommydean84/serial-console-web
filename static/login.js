(function () {
  "use strict";
  var f = document.getElementById("login");
  var msg = document.getElementById("msg");
  document.getElementById("host").textContent = location.hostname;
  function next() {
    var n = new URLSearchParams(location.search).get("next") || "./";
    // only same-site relative paths
    return /^[A-Za-z0-9._\-\/?=&%#:,+]*$/.test(n) && n.indexOf("//") < 0 ? n : "./";
  }
  fetch("api/auth", { credentials: "same-origin" }).then(function (r) { return r.json(); }).then(function (d) {
    if (d.mode !== "pam" || d.user) location.replace(next());
  }).catch(function () {});
  f.addEventListener("submit", function (ev) {
    ev.preventDefault();
    msg.textContent = "";
    var btn = document.getElementById("go");
    btn.disabled = true;
    btn.textContent = "Checking\u2026";
    fetch("api/login", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user: f.user.value.trim(), password: f.password.value })
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (r.ok) { location.replace(next()); return; }
        msg.textContent = d.error || ("Login failed (HTTP " + r.status + ")");
        f.password.value = "";
        f.password.focus();
      });
    }).catch(function (e) {
      msg.textContent = "Cannot reach the console server: " + e.message;
    }).then(function () {
      btn.disabled = false;
      btn.textContent = "Log in";
    });
  });
})();
