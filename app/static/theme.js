(function () {
  var THEMES = ["dark", "oled", "wald", "violett", "bernstein", "light"];
  var COLORS = { dark: "#0a0f1e", oled: "#000000", wald: "#08130f", violett: "#120a1f", bernstein: "#14100a", light: "#eef2fa" };
  function read() {
    try {
      var t = localStorage.getItem("theme");
      if (THEMES.indexOf(t) >= 0) return t;
    } catch (e) {}
    return "dark";
  }
  function apply(theme) {
    document.documentElement.setAttribute("data-theme", theme);
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", COLORS[theme] || "#4f46e5");
    var buttons = document.querySelectorAll("[data-theme-pick]");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].setAttribute("aria-pressed", buttons[i].getAttribute("data-theme-pick") === theme ? "true" : "false");
    }
  }
  // Das zuletzt gewählte dunkle Schema (alles außer „Hell“) merken wir extra: Der Knopf „Hell/Dunkel“ kehrt dorthin zurück.
  function save(theme) {
    try {
      localStorage.setItem("theme", theme);
      if (theme !== "light") localStorage.setItem("theme-dark", theme);
    } catch (e) {}
  }
  function lastDark() {
    try {
      var t = localStorage.getItem("theme-dark");
      if (THEMES.indexOf(t) >= 0 && t !== "light") return t;
    } catch (e) {}
    return "dark";
  }
  document.documentElement.setAttribute("data-theme", read());
  document.addEventListener("DOMContentLoaded", function () {
    apply(read());
    var toggle = document.getElementById("theme-toggle");
    if (toggle) {
      toggle.addEventListener("click", function () {
        var cur = document.documentElement.getAttribute("data-theme");
        if (cur !== "light") { try { localStorage.setItem("theme-dark", cur); } catch (e) {} }
        var next = cur === "light" ? lastDark() : "light";
        apply(next); save(next);
      });
    }
    var picks = document.querySelectorAll("[data-theme-pick]");
    for (var i = 0; i < picks.length; i++) {
      picks[i].addEventListener("click", function () {
        var t = this.getAttribute("data-theme-pick");
        apply(t); save(t);
      });
    }
  });
})();
