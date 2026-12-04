// Holt den Fortschrittskasten alle 2 Sekunden neu, solange ein Scan läuft.
// Ist der Scan fertig, wird die Seite neu geladen (Button und Zahlen aktualisieren sich).
(function () {
  var box = document.getElementById("scan-progress");
  if (!box || !box.firstElementChild || box.firstElementChild.dataset.running !== "1") return;

  var timer = setInterval(function () {
    fetch("/scan/progress", { credentials: "same-origin" })
      .then(function (response) { return response.text(); })
      .then(function (html) {
        var holder = document.createElement("div");
        holder.innerHTML = html;
        var root = holder.firstElementChild;
        if (!root || root.dataset.running !== "1") {
          clearInterval(timer);
          window.location.reload();
          return;
        }
        box.innerHTML = html;
      })
      .catch(function () { /* nächster Versuch in 2 Sekunden */ });
  }, 2000);
})();
