// Snippets menu and the auto-replies editor, shared by term.html and multi.html.
(function () {
  "use strict";

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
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

  // A modal box over the page. Returns {box, close}.
  function modal(title, cls) {
    var wrap = document.createElement("div");
    wrap.className = "wc-modal";
    wrap.innerHTML = '<div class="wc-modal-box ' + (cls || "") + '"><div class="wc-modal-head"><b></b><span class="tb-spacer"></span>' +
      '<button type="button" class="secondary wc-modal-close" title="Close (Esc)">&times;</button></div><div class="wc-modal-body"></div></div>';
    wrap.querySelector("b").textContent = title;
    document.body.appendChild(wrap);
    var onKey = function (e) { if (e.key === "Escape") close(); };
    function close() {
      document.removeEventListener("keydown", onKey);
      wrap.remove();
      if (m.onclose) m.onclose();
    }
    document.addEventListener("keydown", onKey);
    wrap.querySelector(".wc-modal-close").addEventListener("click", close);
    wrap.addEventListener("mousedown", function (e) { if (e.target === wrap) close(); });
    var m = { box: wrap.querySelector(".wc-modal-body"), close: close, onclose: null };
    return m;
  }

  // ------------------------------------------------------------------ snippets
  var cache = [];
  function load() {
    return api("GET", "api/snippets").then(function (d) { cache = d.snippets || []; return cache; });
  }
  function groups(list) {
    var order = [], by = {};
    list.forEach(function (s) {
      var g = s.group || "Other";
      if (!by[g]) { by[g] = []; order.push(g); }
      by[g].push(s);
    });
    return order.map(function (g) { return { name: g, items: by[g] }; });
  }

  // Put a "Snippets" drop-down into holder. send(lines, name) types them.
  // inline: open the list in place (inside another menu) instead of as a popover
  function attach(holder, send, onClose, inline) {
    var d = document.createElement("details");
    d.className = inline ? "snip-inline" : "power-menu snip-menu";
    d.innerHTML = '<summary class="btn secondary" title="Send a saved command or block of commands">Snippets</summary><div class="menu snip-list"></div>';
    holder.appendChild(d);
    var list = d.querySelector(".snip-list");
    function render() {
      list.innerHTML = (cache.length ? groups(cache).map(function (g) {
        return '<div class="snip-group">' + esc(g.name) + "</div>" + g.items.map(function (s) {
          var lines = s.text.split("\n").length;
          return '<button type="button" class="secondary" data-sid="' + esc(s.id) + '" title="' + esc(s.text.slice(0, 400)) + '">' +
            esc(s.name) + (lines > 1 ? ' <span class="muted">(' + lines + " lines)</span>" : "") + "</button>";
        }).join("");
      }).join("") : '<p class="hint">No snippets yet.</p>') +
        '<hr><button type="button" class="secondary" data-manage="1">Manage snippets&hellip;</button>';
    }
    d.addEventListener("toggle", function () {
      if (!d.open) return;
      render();
      load().then(render).catch(function (e) { list.innerHTML = '<p class="error">' + esc(e.message) + "</p>"; });
    });
    list.addEventListener("click", function (ev) {
      var b = ev.target.closest("button");
      if (!b) return;
      d.open = false;
      if (b.getAttribute("data-manage")) { manage(onClose); return; }
      var s = cache.filter(function (x) { return x.id === b.getAttribute("data-sid"); })[0];
      if (s) send(s.text.split("\n"), s.name);
    });
    document.addEventListener("click", function (ev) { if (d.open && !d.contains(ev.target)) d.open = false; });
    return d;
  }

  function manage(onClose) {
    var m = modal("Snippets", "snip-manage");
    m.onclose = onClose || null;
    m.box.innerHTML =
      '<p class="hint">Snippets are shared by everyone on this box. Each line is sent with Enter after it, ' +
      "using the delay between lines from Options. Group them by device type.</p>" +
      '<form class="snip-form target-form" autocomplete="off">' +
        '<input type="hidden" name="id">' +
        '<div class="form-row">' +
          '<label>Group <input name="group" list="snip-groups" placeholder="e.g. Cisco IOS" size="18"></label>' +
          '<label>Name <input name="name" required placeholder="Show interfaces" size="28"></label>' +
        "</div>" +
        '<datalist id="snip-groups"></datalist>' +
        '<label class="notes-field">Text to send <textarea name="text" rows="4" spellcheck="false" placeholder="one command per line"></textarea></label>' +
        '<div class="form-actions"><button type="submit">Save snippet</button>' +
        '<button type="button" class="secondary snip-new">New</button><span class="error snip-msg"></span></div>' +
      "</form>" +
      '<div class="snip-rows"></div>';
    var rows = m.box.querySelector(".snip-rows"), form = m.box.querySelector("form"), msg = m.box.querySelector(".snip-msg");
    function reset() { form.reset(); form.id.value = ""; msg.textContent = ""; form.querySelector('[type=submit]').textContent = "Save snippet"; }
    function render() {
      m.box.querySelector("#snip-groups").innerHTML = groups(cache).map(function (g) { return '<option value="' + esc(g.name) + '">'; }).join("");
      rows.innerHTML = groups(cache).map(function (g) {
        return '<div class="snip-group">' + esc(g.name) + "</div>" + g.items.map(function (s) {
          return '<div class="snip-row" data-sid="' + esc(s.id) + '"><div class="snip-main"><b>' + esc(s.name) + "</b>" +
            (s.can_edit ? "" : ' <span class="badge" title="Added by an administrator. Only administrators can edit or delete it.">admin</span>') +
            "<code>" + esc(s.text) + "</code></div>" +
            (s.can_edit ? '<button type="button" class="secondary" data-act="edit">Edit</button><button type="button" class="secondary" data-act="delete" title="Delete">\u2715</button>' : "") +
            "</div>";
        }).join("");
      }).join("") || '<p class="hint">No snippets yet.</p>';
    }
    rows.addEventListener("click", function (ev) {
      var b = ev.target.closest("button[data-act]");
      if (!b) return;
      var s = cache.filter(function (x) { return x.id === b.closest(".snip-row").getAttribute("data-sid"); })[0];
      if (!s) return;
      if (b.getAttribute("data-act") === "edit") {
        form.id.value = s.id; form.group.value = s.group || ""; form.name.value = s.name; form.text.value = s.text;
        form.querySelector('[type=submit]').textContent = "Save changes";
        form.name.focus();
      } else if (confirm("Delete the snippet \u201c" + s.name + "\u201d?")) {
        api("DELETE", "api/snippets/" + encodeURIComponent(s.id)).then(load).then(render).catch(function (e) { alert(e.message); });
      }
    });
    form.addEventListener("submit", function (ev) {
      ev.preventDefault();
      var body = { group: form.group.value, name: form.name.value, text: form.text.value };
      var id = form.id.value;
      (id ? api("PUT", "api/snippets/" + encodeURIComponent(id), body) : api("POST", "api/snippets", body))
        .then(function () { reset(); return load(); }).then(render)
        .catch(function (e) { msg.textContent = e.message; });
    });
    m.box.querySelector(".snip-new").addEventListener("click", reset);
    render();
    load().then(render);
  }

  // ------------------------------------------------------------------ auto-replies
  // consoleId: "t:<id>" for a saved connection, "port:<name>" for a serial port.
  function editReplies(consoleId, label, onClose) {
    var m = modal("Auto-replies \u00b7 " + label, "ar-manage");
    m.onclose = onClose || null;
    m.box.innerHTML = '<p class="hint">When the console shows the text on the left, this box types the reply. ' +
      "It works in every tab and the tiled view, only while someone has control. Matching ignores upper/lower case. " +
      "A rule that fires more than 30 times in 10 seconds is paused until the console is reopened.</p>" +
      '<table class="ar-table"><thead><tr><th>When the output shows</th><th>Send</th><th title="Press Enter after the reply">then Enter</th><th title="Turn the rule on or off">On</th><th></th></tr></thead><tbody></tbody></table>' +
      '<div class="form-actions"><button type="button" class="secondary ar-add">Add a rule</button>' +
      '<button type="button" class="ar-save">Save</button><span class="ar-msg error"></span></div>' +
      '<p class="hint">Examples: <code>Press RETURN to get started</code> with an empty reply and Enter; ' +
      "<code>--More--</code> with a single space and no Enter; " +
      "<code>initial configuration dialog? [yes/no]:</code> with <code>no</code> and Enter.</p>";
    var tbody = m.box.querySelector("tbody"), msg = m.box.querySelector(".ar-msg"), canEdit = false;
    function row(r) {
      var tr = document.createElement("tr");
      tr.innerHTML = '<td><input class="ar-when" maxlength="200" spellcheck="false"></td>' +
        '<td><input class="ar-send" maxlength="200" spellcheck="false" placeholder="(nothing)"></td>' +
        '<td><input type="checkbox" class="ar-enter"></td><td><input type="checkbox" class="ar-on"></td>' +
        '<td><button type="button" class="secondary ar-del" title="Remove">\u2715</button></td>';
      tr.querySelector(".ar-when").value = r.when || "";
      tr.querySelector(".ar-send").value = r.send || "";
      tr.querySelector(".ar-enter").checked = r.enter !== false;
      tr.querySelector(".ar-on").checked = r.on !== false;
      tbody.appendChild(tr);
      return tr;
    }
    tbody.addEventListener("click", function (ev) { if (ev.target.closest(".ar-del")) ev.target.closest("tr").remove(); });
    m.box.querySelector(".ar-add").addEventListener("click", function () { row({}).querySelector(".ar-when").focus(); });
    m.box.querySelector(".ar-save").addEventListener("click", function () {
      var rules = Array.prototype.map.call(tbody.querySelectorAll("tr"), function (tr) {
        return { when: tr.querySelector(".ar-when").value, send: tr.querySelector(".ar-send").value,
                 enter: tr.querySelector(".ar-enter").checked, on: tr.querySelector(".ar-on").checked };
      }).filter(function (r) { return r.when.trim() || r.send; });
      msg.textContent = "";
      api("PUT", "api/autoreplies?console=" + encodeURIComponent(consoleId), { rules: rules })
        .then(function () { m.close(); }).catch(function (e) { msg.textContent = e.message; });
    });
    api("GET", "api/autoreplies?console=" + encodeURIComponent(consoleId)).then(function (d) {
      canEdit = d.can_edit;
      (d.rules || []).forEach(row);
      if (!d.rules || !d.rules.length) row({});
      if (!canEdit) {
        Array.prototype.forEach.call(m.box.querySelectorAll("input, .ar-add, .ar-save, .ar-del"), function (el) { el.disabled = true; });
        msg.textContent = d.reason || "You can't change these.";
      }
    }).catch(function (e) { msg.textContent = e.message; });
  }

  window.WCSnippets = { attach: attach, manage: manage, editReplies: editReplies };
})();
