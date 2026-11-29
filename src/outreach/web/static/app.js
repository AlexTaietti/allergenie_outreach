// Small progressive enhancements; every page works without JavaScript.
(function () {
  // Confirm dangerous actions.
  document.addEventListener("submit", function (e) {
    const form = e.target;
    const btn = e.submitter;
    const msg = (btn && btn.dataset.confirm) || form.dataset.confirm;
    if (!msg) return;
    const skipIf = form.dataset.confirmUnlessChecked;
    if (skipIf && form.elements[skipIf] && form.elements[skipIf].checked) return;
    if (!window.confirm(msg)) e.preventDefault();
  });

  // City autocomplete.
  const list = document.getElementById("city-list");
  if (list) {
    let timer;
    document.querySelectorAll("input[data-cities]").forEach(function (input) {
      input.setAttribute("list", "city-list");
      input.addEventListener("input", function () {
        clearTimeout(timer);
        timer = setTimeout(function () {
          fetch("/cities.json?q=" + encodeURIComponent(input.value))
            .then((r) => r.json())
            .then(function (cities) {
              list.replaceChildren(...cities.map((c) => Object.assign(document.createElement("option"), { value: c })));
            });
        }, 150);
      });
    });
  }

  // Live template preview.
  const src = document.getElementById("template-src");
  const preview = document.getElementById("template-preview");
  if (src && preview) {
    src.addEventListener("input", function () { preview.srcdoc = src.value; });
  }

  // Job log tail.
  const log = document.getElementById("log");
  if (log) {
    let offset = 0;
    const follow = document.getElementById("follow");
    const statusEl = document.getElementById("job-status");
    const stopForm = document.getElementById("stop-form");
    const poll = function () {
      fetch(log.dataset.src + "?offset=" + offset)
        .then((r) => r.json())
        .then(function (data) {
          if (data.text) {
            log.append(document.createTextNode(data.text));
            if (follow.checked) log.scrollTop = log.scrollHeight;
          }
          offset = data.offset;
          const pill = document.createElement("span");
          pill.className = "pill " + data.status;
          pill.textContent = data.status;
          statusEl.replaceChildren(pill);
          stopForm.classList.toggle("hidden", data.status !== "running");
          const active = data.status === "running" || data.status === "stopping";
          if (active || data.text) setTimeout(poll, active ? 1000 : 300);
        })
        .catch(function () { setTimeout(poll, 3000); });
    };
    poll();
  }
})();

// Copy buttons (drafts, contact-form messages, briefs for a Claude chat).
document.addEventListener("click", function (e) {
  const btn = e.target.closest("[data-copy]");
  if (!btn) return;
  const el = document.getElementById(btn.dataset.copy);
  const done = function () {
    const label = btn.textContent;
    btn.textContent = "Copied ✓";
    setTimeout(function () { btn.textContent = label; }, 1500);
  };
  if (navigator.clipboard && window.isSecureContext) {
    navigator.clipboard.writeText(el.value).then(done);
  } else {
    el.classList.remove("hidden"); el.select(); document.execCommand("copy"); el.classList.add("hidden"); done();
  }
});

// Character counts (contact forms are limited to ~1,400 characters).
document.querySelectorAll("[data-count-for]").forEach(function (span) {
  const ta = document.getElementById(span.dataset.countFor);
  const update = function () { span.textContent = ta.value.length + " characters"; };
  ta.addEventListener("input", update);
  update();
});
