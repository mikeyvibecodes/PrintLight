// Runs before the page paints: apply the saved light/dark choice (default: system).
(function () {
  var saved = null;
  try { saved = localStorage.getItem("pf-theme"); } catch (e) { /* storage blocked */ }
  if (saved === "light" || saved === "dark") document.documentElement.dataset.theme = saved;
})();
