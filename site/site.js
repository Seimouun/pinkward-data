// Sprache der Seite: gespeicherte Wahl, sonst die des Browsers (Deutsch oder Englisch).
(function () {
  var root = document.documentElement;
  var saved = null;
  try {
    saved = localStorage.getItem("pinkward.siteLang");
  } catch (e) {}
  var browser = (navigator.language || "en").toLowerCase().indexOf("de") === 0 ? "de" : "en";
  setLang(saved === "de" || saved === "en" ? saved : browser);

  function setLang(lang) {
    root.lang = lang;
    var title = root.getAttribute("data-title-" + lang);
    if (title) document.title = title;

    // Zahlen in den Kästen: deutsch mit Komma, englisch mit Punkt
    var numbers = document.querySelectorAll("[data-num]");
    for (var n = 0; n < numbers.length; n++) {
      var el = numbers[n];
      if (!el.hasAttribute("data-de")) el.setAttribute("data-de", el.textContent);
      var de = el.getAttribute("data-de");
      el.textContent = lang === "en" ? de.replace(/(\d),(\d)/g, "$1.$2") : de;
    }

    // Datum in der Kopfzeile, wie auf einer Zeitung
    var today = document.querySelectorAll("[data-today]");
    for (var d = 0; d < today.length; d++) {
      today[d].textContent = new Date().toLocaleDateString(lang === "de" ? "de-DE" : "en-GB", {
        weekday: "long",
        day: "numeric",
        month: "long",
        year: "numeric",
      });
    }

    var buttons = document.querySelectorAll("[data-set-lang]");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].setAttribute("aria-pressed", String(buttons[i].getAttribute("data-set-lang") === lang));
    }
  }

  document.addEventListener("click", function (event) {
    var button = event.target.closest && event.target.closest("[data-set-lang]");
    if (!button) return;
    var lang = button.getAttribute("data-set-lang");
    setLang(lang);
    try {
      localStorage.setItem("pinkward.siteLang", lang);
    } catch (e) {}
  });

  document.addEventListener("DOMContentLoaded", function () {
    setLang(root.lang);
    var year = document.querySelectorAll("[data-year]");
    for (var i = 0; i < year.length; i++) year[i].textContent = String(new Date().getFullYear());
  });
})();
