// Macht aus Abschnitten mit class="tabpane" (data-label) Tabs. Ohne Skript bleiben alle Abschnitte untereinander sichtbar.
(function () {
  document.addEventListener("DOMContentLoaded", function () {
    var panes = document.querySelectorAll(".tabpane");
    if (panes.length < 2) return;
    var key = "tab:" + location.pathname;
    var bar = document.createElement("div");
    bar.className = "tabbar"; bar.setAttribute("role", "tablist");
    var buttons = {};
    function show(id) {
      for (var i = 0; i < panes.length; i++) {
        var on = panes[i].id === id;
        panes[i].hidden = !on;
        buttons[panes[i].id].setAttribute("aria-selected", on ? "true" : "false");
      }
      try { sessionStorage.setItem(key, id); } catch (e) {}
    }
    function paneFor(hash) {
      if (!hash || hash.length < 2) return null;
      var el = document.getElementById(hash.slice(1));
      while (el && !(el.classList && el.classList.contains("tabpane"))) el = el.parentElement;
      return el;
    }
    Array.prototype.forEach.call(panes, function (pane) {
      var b = document.createElement("button");
      b.type = "button"; b.className = "tabbtn"; b.setAttribute("role", "tab");
      b.textContent = pane.getAttribute("data-label") || pane.id;
      b.addEventListener("click", function () { show(pane.id); });
      buttons[pane.id] = b; bar.appendChild(b);
    });
    panes[0].parentNode.insertBefore(bar, panes[0]);
    var start = paneFor(location.hash);
    var saved = null;
    try { saved = sessionStorage.getItem(key); } catch (e) {}
    show(start ? start.id : (saved && buttons[saved] ? saved : panes[0].id));
    window.addEventListener("hashchange", function () {
      var p = paneFor(location.hash);
      if (p) { show(p.id); var t = document.getElementById(location.hash.slice(1)); if (t) t.scrollIntoView(); }
    });
    if (start) { var t = document.getElementById(location.hash.slice(1)); if (t) t.scrollIntoView(); }
  });
})();
