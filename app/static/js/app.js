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

  // Confirm before dangerous actions
  document.querySelectorAll("form[data-confirm]").forEach(function (form) {
    form.addEventListener("submit", function (e) {
      if (!window.confirm(form.getAttribute("data-confirm"))) { e.preventDefault(); }
    });
  });

  // Prevent double submit
  document.querySelectorAll("form").forEach(function (form) {
    form.addEventListener("submit", function () {
      if (form.method.toLowerCase() !== "post") { return; }
      setTimeout(function () {
        form.querySelectorAll("button[type=submit], button:not([type])").forEach(function (b) { b.disabled = true; });
      }, 0);
    });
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
