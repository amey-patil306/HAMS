// Small, dependency-free behaviours. No inline scripts (Content-Security-Policy).
(function () {
  "use strict";

  // Mobile menu: slide-in sidebar
  document.querySelectorAll("[data-nav-toggle]").forEach(function (btn) {
    btn.addEventListener("click", function () { document.body.classList.toggle("nav-open"); });
  });
  document.querySelectorAll("[data-nav-close]").forEach(function (el) {
    el.addEventListener("click", function () { document.body.classList.remove("nav-open"); });
  });

  // "/" focuses the global search; Escape closes menus
  document.addEventListener("keydown", function (e) {
    var tag = (e.target.tagName || "").toLowerCase();
    if (e.key === "/" && tag !== "input" && tag !== "textarea" && tag !== "select") {
      var box = document.querySelector("[data-hotkey='/']");
      if (box) { e.preventDefault(); box.focus(); }
    }
    if (e.key === "Escape") {
      document.body.classList.remove("nav-open");
      document.querySelectorAll("details.user-menu[open]").forEach(function (d) { d.removeAttribute("open"); });
    }
  });
  // Close the user menu when clicking elsewhere
  document.addEventListener("click", function (e) {
    document.querySelectorAll("details.user-menu[open]").forEach(function (d) {
      if (!d.contains(e.target)) { d.removeAttribute("open"); }
    });
  });

  // Show / hide password
  document.querySelectorAll("[data-show-password]").forEach(function (box) {
    box.addEventListener("change", function () {
      document.querySelectorAll(box.getAttribute("data-show-password")).forEach(function (el) {
        el.type = box.checked ? "text" : "password";
      });
    });
  });

  // Confirm before dangerous actions: an accessible in-page dialog (falls back to window.confirm).
  var DANGER = /delete|dispose|condemn|revoke|reject|remove|cancel|discard|merge|close year|erase|purge/i;
  function svgIcon(name) {
    var ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg"), use = document.createElementNS(ns, "use");
    svg.setAttribute("class", "ico"); svg.setAttribute("aria-hidden", "true");
    use.setAttribute("href", "#i-" + name); svg.appendChild(use);
    return svg;
  }
  function askConfirm(message, submitter, onYes) {
    if (typeof HTMLDialogElement !== "function") { if (window.confirm(message)) { onYes(); } return; }
    var label = (submitter && submitter.textContent.trim()) || "Continue";
    var danger = (submitter && submitter.classList.contains("danger")) || DANGER.test(label + " " + message);
    var dlg = document.createElement("dialog");
    dlg.className = "confirm";
    dlg.setAttribute("aria-labelledby", "dlg-title");
    dlg.setAttribute("aria-describedby", "dlg-text");
    var body = document.createElement("div"); body.className = "dlg-body";
    var ico = document.createElement("div"); ico.className = "dlg-ico" + (danger ? " danger" : ""); ico.appendChild(svgIcon("alert"));
    var txt = document.createElement("div");
    var h = document.createElement("h2"); h.id = "dlg-title"; h.textContent = "Please confirm";
    var p = document.createElement("p"); p.id = "dlg-text"; p.textContent = message;
    txt.appendChild(h); txt.appendChild(p); body.appendChild(ico); body.appendChild(txt);
    var actions = document.createElement("div"); actions.className = "dlg-actions";
    var no = document.createElement("button"); no.type = "button"; no.className = "secondary"; no.textContent = "Cancel";
    var yes = document.createElement("button"); yes.type = "button"; yes.className = danger ? "danger" : ""; yes.textContent = label;
    actions.appendChild(no); actions.appendChild(yes);
    dlg.appendChild(body); dlg.appendChild(actions);
    document.body.appendChild(dlg);
    var done = function () { dlg.close(); dlg.remove(); if (submitter) { submitter.focus(); } };
    no.addEventListener("click", done);
    dlg.addEventListener("cancel", function (e) { e.preventDefault(); done(); });
    dlg.addEventListener("click", function (e) { if (e.target === dlg) { done(); } });
    yes.addEventListener("click", function () { dlg.close(); dlg.remove(); onYes(); });
    dlg.showModal();
    no.focus();
  }
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (form.dataset.confirmed === "1") { return; }
      e.preventDefault();
      e.stopImmediatePropagation();
      var submitter = e.submitter || form.querySelector("button[type=submit], button:not([type])");
      askConfirm(form.getAttribute("data-confirm"), submitter, function () {
        form.dataset.confirmed = "1";
        if (form.requestSubmit) { form.requestSubmit(submitter && submitter.form === form ? submitter : undefined); }
        else { form.submit(); }
      });
    });
  });

  // Prevent double submit, and show which button is working
  document.querySelectorAll("form").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (e.defaultPrevented || form.method.toLowerCase() !== "post") { return; }
      var submitter = e.submitter;
      setTimeout(function () {
        form.querySelectorAll("button[type=submit], button:not([type])").forEach(function (b) { b.disabled = true; });
        if (submitter && submitter.tagName === "BUTTON" && !submitter.classList.contains("linklike")) {
          submitter.classList.add("is-loading");
          submitter.setAttribute("aria-busy", "true");
        }
      }, 0);
    });
  });
  // Coming back with the browser's Back button must not leave buttons stuck in "working".
  window.addEventListener("pageshow", function (e) {
    if (!e.persisted) { return; }
    document.querySelectorAll("button.is-loading, button[disabled]").forEach(function (b) {
      b.classList.remove("is-loading"); b.removeAttribute("aria-busy"); b.disabled = false;
    });
    document.querySelectorAll("form[data-confirmed]").forEach(function (f) { delete f.dataset.confirmed; });
  });

  // Notifications: dismissible; success messages fade after a few seconds.
  document.querySelectorAll(".flash[role=\"alert\"]").forEach(function (flash) {   // page notifications only, not inline warnings
    if (flash.classList.contains("password")) { return; }   // one-time secrets stay until dismissed by navigation
    var close = document.createElement("button");
    close.type = "button"; close.className = "flash-close"; close.setAttribute("aria-label", "Dismiss"); close.textContent = "×";
    var dismiss = function () { flash.classList.add("leaving"); setTimeout(function () { flash.remove(); }, 260); };
    close.addEventListener("click", dismiss);
    flash.appendChild(close);
    if (flash.classList.contains("success")) {
      var t = setTimeout(dismiss, 8000);
      flash.addEventListener("mouseenter", function () { clearTimeout(t); });
    }
  });

  // Filters: auto-submit when a select changes
  document.querySelectorAll("form[data-autosubmit] select").forEach(function (sel) {
    sel.addEventListener("change", function () { sel.form.submit(); });
  });

  // Print buttons
  document.querySelectorAll("[data-print]").forEach(function (b) {
    b.addEventListener("click", function () { window.print(); });
  });

  // Department-scoped roles need departments: show the hint
  var roleSel = document.querySelector("[data-role-select]");
  if (roleSel) {
    var deptRoles = (roleSel.getAttribute("data-dept-roles") || "").split(",");
    var hint = document.querySelector("[data-dept-hint]");
    var update = function () { if (hint) { hint.classList.toggle("hidden", deptRoles.indexOf(roleSel.value) < 0); } };
    roleSel.addEventListener("change", update); update();
  }

  // Type-ahead asset search (FR-07): any input[data-asset-search]
  document.querySelectorAll("input[data-asset-search]").forEach(function (input) {
    var list = document.createElement("div");
    list.className = "typeahead hidden";
    input.parentNode.style.position = "relative";
    input.parentNode.appendChild(list);
    var timer = null, lastQ = "";
    input.addEventListener("input", function () {
      clearTimeout(timer);
      var q = input.value.trim();
      if (q.length < 2) { list.classList.add("hidden"); return; }
      timer = setTimeout(function () {
        if (q === lastQ) { return; }
        lastQ = q;
        fetch(input.getAttribute("data-asset-search") + "?q=" + encodeURIComponent(q), { credentials: "same-origin" })
          .then(function (r) { return r.ok ? r.json() : []; })
          .then(function (rows) {
            list.innerHTML = "";
            rows.forEach(function (row) {
              var a = document.createElement("a");
              a.href = row.url;
              a.textContent = row.tag + " — " + row.name + " (" + row.status + ")";
              list.appendChild(a);
            });
            list.classList.toggle("hidden", rows.length === 0);
          });
      }, 200);
    });
    document.addEventListener("click", function (e) { if (!list.contains(e.target) && e.target !== input) { list.classList.add("hidden"); } });
  });

  // Scan page: USB scanners type the code and press Enter; keep focus in the box.
  var scanBox = document.querySelector("[data-scan-box]");
  if (scanBox) { scanBox.focus(); scanBox.select(); }

  // Recall form: preview how many units the make / model / serial range selects.
  var recallForm = document.querySelector("form[data-recall-form]");
  if (recallForm) {
    var btn = recallForm.querySelector("[data-recall-preview]");
    var out = recallForm.querySelector("[data-recall-result]");
    btn.addEventListener("click", function () {
      var p = new URLSearchParams();
      ["make_id", "model_id", "serial_from", "serial_to"].forEach(function (n) {
        var el = recallForm.elements[n];
        if (el && el.value) { p.set(n, el.value); }
      });
      fetch(recallForm.getAttribute("data-recall-form") + "?" + p.toString(), { credentials: "same-origin" })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          out.textContent = d.error ? d.error : (d.count + " unit(s): " + d.tags.join(", ") + (d.count > d.tags.length ? " …" : ""));
        });
    });
  }

  // Verification: keep the scan box focused for continuous scanning.
  var verifyBox = document.querySelector("[data-verify-box]");
  if (verifyBox) { verifyBox.focus(); }

  // Alerts: select all
  var selAll = document.querySelector("[data-select-all]");
  if (selAll) {
    selAll.addEventListener("change", function () {
      document.querySelectorAll("input[name=key]").forEach(function (c) { c.checked = selAll.checked; });
    });
  }
})();
