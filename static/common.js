// Shared by every page: send people to the login page when their session
// has expired, and wire up the Logout link.
(function () {
  "use strict";
  var realFetch = window.fetch.bind(window);
  // Set when we navigate away on purpose, so pages skip their "leave page?" prompt.
  window.WCLeaving = false;
  window.WCLogin = function () {
    window.WCLeaving = true;
    var here = location.pathname.replace(/^.*\//, "") + location.search + location.hash;
    location.href = "login.html?next=" + encodeURIComponent(here || "./");
  };
  window.fetch = function (url, opts) {
    return realFetch(url, opts).then(function (r) {
      if (r.status === 401 && !/api\/login/.test(String(url))) window.WCLogin();
      return r;
    });
  };
  window.WCLogout = function () {
    window.WCLeaving = true;
    realFetch("api/logout", { method: "POST", credentials: "same-origin" })
      .catch(function () {}).then(function () { location.href = "login.html"; });
  };
  // Administrators see "Update available" in the header when the daily check
  // found a newer webconsole.
  document.addEventListener("DOMContentLoaded", function () {
    var nav = document.querySelector("nav.who");
    if (!nav || /login\.html$/.test(location.pathname)) return;
    realFetch("api/meta", { credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : null; })
      .then(function (m) {
        if (!m || !m.app_update || document.getElementById("update-notice")) return;
        var a = document.createElement("a");
        a.id = "update-notice";
        a.href = "system.html";
        a.className = "update-notice";
        a.textContent = "Update available" + (m.app_update.available ? " (" + m.app_update.available + ")" : "");
        a.title = m.app_update.behind + " new change(s). Update from the System page.";
        nav.insertBefore(a, nav.firstChild);
      }).catch(function () {});
  });
  // Open a device's web page through this box (a web page slot on its own
  // port). The tab is opened first, so popup blockers allow it.
  window.WCOpenWeb = function (scheme, host, port, label) {
    var w = window.open("about:blank", "_blank");
    if (w) { try { w.opener = null; w.document.title = "Opening " + host + "\u2026"; } catch (e) {} }
    return realFetch("api/webproxy", {
      method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ scheme: scheme, host: host, port: port, label: label || "" })
    }).then(function (r) {
      return r.json().catch(function () { return {}; }).then(function (d) {
        if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
        return d.slot;
      });
    }).then(function (slot) {
      var url = "https://" + location.hostname + ":" + slot.port + "/";
      if (w) w.location.href = url; else window.open(url, "_blank", "noopener");
      return slot;
    }).catch(function (e) {
      if (w) w.close();
      alert("Couldn't open " + host + ": " + e.message);
    });
  };
  document.addEventListener("click", function (ev) {
    var a = ev.target.closest && ev.target.closest("[data-logout]");
    if (a) { ev.preventDefault(); window.WCLogout(); }
  });
})();
