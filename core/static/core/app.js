// PostQueue UI helpers — vanilla JS, no dependencies.
(function () {
  "use strict";
  var root = document.documentElement;

  // Theme: persisted choice wins, else OS preference (set pre-paint in base).
  function syncToggle() {
    var dark = root.getAttribute("data-theme") === "dark";
    document.querySelectorAll("[data-theme-toggle]").forEach(function (b) {
      b.innerHTML = '<svg class="icon"><use href="#' + (dark ? "i-sun" : "i-moon") + '"></use></svg>';
      b.setAttribute("aria-label", dark ? "Switch to light mode" : "Switch to dark mode");
    });
  }
  document.querySelectorAll("[data-theme-toggle]").forEach(function (b) {
    b.addEventListener("click", function () {
      var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
      root.setAttribute("data-theme", next);
      try { localStorage.setItem("pq-theme", next); } catch (e) {}
      syncToggle();
    });
  });
  syncToggle();

  // Mobile sidebar.
  var menuBtn = document.querySelector("[data-menu-btn]");
  var scrim = document.querySelector(".scrim");
  function closeNav() { document.body.classList.remove("nav-open"); }
  if (menuBtn) menuBtn.addEventListener("click", function () {
    var open = document.body.classList.toggle("nav-open");
    menuBtn.setAttribute("aria-expanded", open ? "true" : "false");
  });
  document.querySelectorAll(".side a.nav").forEach(function (link) {
    link.addEventListener("click", closeNav);
  });
  if (scrim) scrim.addEventListener("click", closeNav);
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeNav(); });

  // Dismissible flash messages.
  document.querySelectorAll(".msg .x").forEach(function (b) {
    b.addEventListener("click", function () { b.closest(".msg").remove(); });
  });

  // Confirm before destructive submits: <form data-confirm="...">
  document.querySelectorAll("form[data-confirm]").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (!window.confirm(f.getAttribute("data-confirm"))) e.preventDefault();
    });
  });

  // Select-all checkbox for bulk tables: <input data-select-all="draft_ids">
  document.querySelectorAll("[data-select-all]").forEach(function (master) {
    master.addEventListener("change", function () {
      document.querySelectorAll('input[name="' + master.getAttribute("data-select-all") + '"]')
        .forEach(function (cb) { cb.checked = master.checked; });
    });
  });
})();
