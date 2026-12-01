// Light, dark or system theme. Loaded synchronously in <head>, before the stylesheet, so a
// saved choice is on <html> before anything paints. The header control is wired once the
// document has parsed. No inline script: the Content-Security-Policy forbids one.
(function () {
  "use strict";
  var KEY = "atlas-theme";
  var CHOICES = ["system", "light", "dark"];

  function saved() {
    try {
      var value = window.localStorage.getItem(KEY);
      return CHOICES.indexOf(value) >= 0 ? value : "system";
    } catch (e) {
      return "system"; // storage blocked (private window, site data cleared)
    }
  }

  function remember(choice) {
    try {
      window.localStorage.setItem(KEY, choice);
    } catch (e) {
      // Not stored: the choice still applies to this page.
    }
  }

  function apply(choice) {
    var root = document.documentElement;
    if (choice === "light" || choice === "dark") {
      root.setAttribute("data-theme", choice);
    } else {
      root.removeAttribute("data-theme"); // follow prefers-color-scheme
    }
  }

  var current = saved();
  apply(current);

  document.addEventListener("DOMContentLoaded", function () {
    var radios = document.querySelectorAll('input[name="theme"]');
    for (var i = 0; i < radios.length; i++) {
      radios[i].checked = radios[i].value === current;
      radios[i].addEventListener("change", function (event) {
        var choice = event.target.value;
        if (CHOICES.indexOf(choice) < 0) {
          return;
        }
        current = choice;
        apply(choice);
        remember(choice);
      });
    }
  });
})();
