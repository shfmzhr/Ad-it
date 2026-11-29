(function () {
  function pad(n) { return String(n).padStart(2, "0"); }
  function toLocalInput(d) {
    return d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) + "T" + pad(d.getHours()) + ":" + pad(d.getMinutes());
  }

  // Show UTC timestamps in the visitor's local time zone.
  document.querySelectorAll("time.local-time").forEach(function (el) {
    var d = new Date(el.getAttribute("datetime"));
    if (!isNaN(d)) el.textContent = d.toLocaleString([], { dateStyle: "medium", timeStyle: "short" });
  });

  // Schedule form: local datetime input <-> hidden UTC field.
  var when = document.getElementById("when");
  var whenUtc = document.getElementById("when-utc");
  if (when && whenUtc) {
    var existing = when.getAttribute("data-utc");
    var d = existing ? new Date(existing) : null;
    if (d && !isNaN(d)) {
      when.value = toLocalInput(d);
    } else {
      when.value = toLocalInput(new Date(Date.now() + 10 * 60 * 1000));
    }
    var form = document.getElementById("schedule-form");
    form.addEventListener("submit", function () {
      var chosen = new Date(when.value);
      if (!isNaN(chosen)) whenUtc.value = chosen.toISOString().replace(/\.\d+Z$/, "Z");
    });
  }

  // Confirm dialogs.
  document.querySelectorAll("form[data-confirm]").forEach(function (f) {
    f.addEventListener("submit", function (e) {
      if (!window.confirm(f.getAttribute("data-confirm"))) e.preventDefault();
    });
  });

  // Disable upload buttons after click so big uploads aren't doubled.
  document.querySelectorAll("form[enctype='multipart/form-data']").forEach(function (f) {
    f.addEventListener("submit", function () {
      var b = f.querySelector("button.btn-primary");
      if (b) setTimeout(function () { b.disabled = true; b.textContent = "Working..."; }, 0);
    });
  });

  // Auto-refresh pages that show live statuses.
  if (document.body.dataset.autorefresh) {
    setTimeout(function () { window.location.reload(); }, 30000);
  }
})();
