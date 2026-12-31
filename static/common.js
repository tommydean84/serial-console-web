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
        if (!m) return;
        if (m.net_pending) showNetPending(m.net_pending);
        // The same page links on every page, in the same order.
        var here = location.pathname.replace(/^.*\//, "");
        var who = document.getElementById("who");
        [["net.html", "Network Connections", m.net], ["scan.html", "Scanner", m.scan],
         ["share.html", "File share", m.share], ["tools.html", "Tools", true],
         ["system.html", "System", m.system]].forEach(function (l) {
          if (!l[2] || nav.querySelector('a.page-link[href="' + l[0] + '"]')) return;
          var a = document.createElement("a");
          a.href = l[0];
          a.className = "page-link";
          a.textContent = l[1];
          if (here === l[0]) a.setAttribute("aria-current", "page");
          nav.insertBefore(a, who && who.parentNode === nav ? who : nav.firstChild);
          nav.insertBefore(document.createTextNode(" "), a.nextSibling);
        });
        if (!m.app_update || document.getElementById("update-notice")) return;
        var a = document.createElement("a");
        a.id = "update-notice";
        a.href = "system.html";
        a.className = "update-notice";
        a.textContent = "Update available" + (m.app_update.available ? " (" + m.app_update.available + ")" : "");
        a.title = m.app_update.behind + " new change(s). Update from the System page.";
        nav.insertBefore(a, nav.firstChild);
      }).catch(function () {});
  });
  // A change to a port people reach this box through waits to be kept;
  // administrators see it on every page, with Keep and Undo.
  var pendTimer = null, pendPoll = null;
  function showNetPending(p) {
    var bar = document.getElementById("net-pending");
    if (!p) {
      if (bar) bar.remove();
      clearInterval(pendTimer); clearInterval(pendPoll); pendTimer = pendPoll = null;
      return;
    }
    if (!bar) {
      bar = document.createElement("div");
      bar.id = "net-pending";
      bar.className = "net-pending";
      document.body.insertBefore(bar, document.body.firstChild);
      bar.addEventListener("click", function (ev) {
        var b = ev.target.closest("button[data-np]");
        if (!b) return;
        b.disabled = true;
        realFetch("api/netpending/" + b.getAttribute("data-np"), { method: "POST", credentials: "same-origin" })
          .then(function (r) { return r.json(); }).then(function (d) {
            showNetPending(d.pending);
            if (d.last_change) alert(d.last_change.text);
            if (window.WCNetChanged) window.WCNetChanged();
          }).catch(function (e) { alert(e.message); b.disabled = false; });
      });
    }
    var deadline = Date.now() + p.left * 1000;
    var draw = function () {
      var left = Math.max(0, Math.round((deadline - Date.now()) / 1000));
      bar.innerHTML = "<b>Network change on " + p.iface + ":</b> " + escHtml(p.summary) + " (by " + escHtml(p.user) + "). " +
        "Keep it if everything still works, or it undoes itself in <b>" + Math.floor(left / 60) + ":" + ("0" + left % 60).slice(-2) + "</b>. " +
        '<button data-np="keep">Keep</button> <button data-np="undo" class="secondary">Undo now</button>';
    };
    draw();
    clearInterval(pendTimer);
    pendTimer = setInterval(draw, 1000);
    if (!pendPoll) pendPoll = setInterval(window.WCNetPending, 5000);
  }
  function escHtml(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  window.WCNetPending = function () {
    return realFetch("api/netpending", { credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        var had = !!document.getElementById("net-pending");
        showNetPending(d.pending);
        if (had && !d.pending && window.WCNetChanged) window.WCNetChanged();
      }).catch(function () {});
  };
  // Open a device's web page. how: "proxy" (through this box, on one of its
  // web page ports), "direct" (from this computer), or "auto": direct when the
  // device is on the LAN or this computer's subnet, else through the box.
  // The tab is opened first, so popup blockers allow it.
  function directUrl(scheme, host, port) {
    var def = scheme === "https" ? 443 : 80;
    return scheme + "://" + (host.indexOf(":") >= 0 ? "[" + host + "]" : host) + (port && +port !== def ? ":" + port : "") + "/";
  }
  window.WCOpenWeb = function (scheme, host, port, label, how) {
    var w = window.open("about:blank", "_blank");
    if (w) { try { w.opener = null; w.document.title = "Opening " + host + "\u2026"; } catch (e) {} }
    var go = function (url) { if (w) w.location.href = url; else window.open(url, "_blank", "noopener"); };
    var decide = how === "auto" ?
      realFetch("api/webproxy/route?host=" + encodeURIComponent(host), { credentials: "same-origin" })
        .then(function (r) { return r.ok ? r.json() : { direct: false }; })
        .then(function (d) { return d.direct ? "direct" : "proxy"; }, function () { return "proxy"; }) :
      Promise.resolve(how === "direct" ? "direct" : "proxy");
    return decide.then(function (way) {
      if (way === "direct") { go(directUrl(scheme, host, port)); return { direct: true }; }
      return realFetch("api/webproxy", {
        method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ scheme: scheme, host: host, port: port, label: label || "" })
      }).then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (d) {
          if (!r.ok) throw new Error(d.error || ("HTTP " + r.status));
          return d.slot;
        });
      }).then(function (slot) {
        go("https://" + location.hostname + ":" + slot.port + "/");
        return slot;
      });
    }).catch(function (e) {
      if (w) w.close();
      alert("Couldn't open " + host + ": " + e.message);
    });
  };
  // "Web" plus a small menu to pick the other way. data-* on the button and
  // menu items: data-web-how="auto|direct|proxy".
  window.WCWebButton = function (extraAttrs, title) {
    return '<span class="web-split"><button class="secondary" data-web-how="auto" ' + (extraAttrs || "") +
      ' title="' + (title || "Opens directly if your computer is on the device\u2019s network (the LAN), otherwise through this box") + '">Web</button>' +
      '<details class="power-menu web-menu"><summary class="btn secondary" title="Choose how to open it">\u25be</summary><div class="menu">' +
      '<button class="secondary" data-web-how="direct" ' + (extraAttrs || "") + '>Open directly from this computer</button>' +
      '<button class="secondary" data-web-how="proxy" ' + (extraAttrs || "") + '>Open through this box</button>' +
      "</div></details></span>";
  };
  document.addEventListener("click", function (ev) {
    var a = ev.target.closest && ev.target.closest("[data-logout]");
    if (a) { ev.preventDefault(); window.WCLogout(); }
  });

  // "n watching" badge with the watchers' names on hover. viewers: the
  // session's viewer list; meId: leave out this browser's own connection.
  window.WCWatchers = function (viewers, meId) {
    var esc = function (s) { return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) { return "&#" + c.charCodeAt(0) + ";"; }); };
    var list = (viewers || []).filter(function (v) { return v.id !== meId; });
    if (!list.length) return "";
    var count = {}, order = [];
    list.forEach(function (v) {
      var k = v.user + " (" + v.ip + ")";
      if (!count[k]) { count[k] = 0; order.push(k); }
      count[k]++;
    });
    var names = order.map(function (k) { return count[k] > 1 ? k + " \u00d7" + count[k] : k; });
    return '<span class="badge watchers" tabindex="0" title="Watching: ' + esc(names.join(", ")) + '">' + list.length + " watching</span>";
  };

  // Keep popovers (Transfer, Options, Power, Web ...) on screen at any zoom:
  // slide them sideways back inside the window, and let a tall one scroll
  // instead of running off the bottom.
  function fitPopover(d) {
    var m = d.querySelector(":scope > .menu");
    if (!m) return;
    m.style.transform = ""; m.style.maxHeight = ""; m.style.overflowY = "";
    var r = m.getBoundingClientRect(), pad = 8, w = document.documentElement.clientWidth, h = window.innerHeight;
    var dx = 0;
    if (r.width > w - 2 * pad) dx = pad - r.left;
    else if (r.left < pad) dx = pad - r.left;
    else if (r.right > w - pad) dx = w - pad - r.right;
    if (dx) m.style.transform = "translateX(" + Math.round(dx) + "px)";
    var room = h - r.top - pad;
    if (r.height > room) { m.style.maxHeight = Math.max(120, room) + "px"; m.style.overflowY = "auto"; }
  }
  document.addEventListener("toggle", function (ev) {
    var d = ev.target;
    if (d && d.tagName === "DETAILS" && d.open) fitPopover(d);
  }, true);
  window.addEventListener("resize", function () {
    Array.prototype.forEach.call(document.querySelectorAll("details[open]"), fitPopover);
  });
  // A click anywhere outside an open popover, or Esc, closes it. (Pointer
  // down, captured, so a click into a terminal counts too.)
  function openPopovers() {
    return Array.prototype.filter.call(document.querySelectorAll("details[open]"), function (d) {
      return !!d.querySelector(":scope > .menu");
    });
  }
  document.addEventListener("pointerdown", function (ev) {
    openPopovers().forEach(function (d) { if (!d.contains(ev.target)) d.open = false; });
  }, true);
  document.addEventListener("keydown", function (ev) {
    if (ev.key !== "Escape") return;
    var open = openPopovers(), f = document.activeElement;
    // Esc typed into a terminal belongs to the device
    if (!open.length || (f && f !== document.body && !open.some(function (d) { return d.contains(f); }))) return;
    open.forEach(function (d) { d.open = false; });
    var s = open[0].querySelector("summary");
    if (s) s.focus();
  }, true);
})();
