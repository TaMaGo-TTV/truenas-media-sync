// Macht die Seite als App installierbar („Zum Startbildschirm hinzufügen“). Der Service Worker speichert nichts zwischen.
if ("serviceWorker" in navigator) {
  window.addEventListener("load", function () {
    navigator.serviceWorker.register("/sw.js", { scope: "/" }).catch(function () {});
  });
}
