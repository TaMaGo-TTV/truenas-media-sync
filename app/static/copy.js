// „Kopieren“-Knopf: data-copy="#id-des-feldes". Funktioniert auch ohne HTTPS.
document.addEventListener("click", function (event) {
  var button = event.target.closest("[data-copy]");
  if (!button) return;
  var field = document.querySelector(button.dataset.copy);
  if (!field) return;
  field.focus();
  field.select();
  field.setSelectionRange(0, field.value.length);
  var done = function () {
    var old = button.textContent;
    button.textContent = "Kopiert ✓";
    setTimeout(function () { button.textContent = old; }, 2000);
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(field.value).then(done, function () {
      if (document.execCommand("copy")) done();
    });
  } else if (document.execCommand("copy")) {
    done();
  }
});
