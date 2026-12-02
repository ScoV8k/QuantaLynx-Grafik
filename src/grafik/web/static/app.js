// Drobne zachowania panelu. Delegacja zdarzeń, więc działa też dla fragmentów wstawionych przez HTMX.
// Bez JS panel nadal zapisuje poprawne dane: preferencje ręczne mają zwykłe listy wyboru, a okna HTMX po prostu się nie otwierają.
(function () {
  "use strict";

  const PREF_ORDER = ["CAN", "PREFER_NOT", "CANNOT"];
  let opener = null; // element, który otworzył okno – tam wraca fokus

  function overlay() { return document.getElementById("overlay"); }
  function closeOverlay() {
    const el = overlay();
    if (el) el.innerHTML = "";
    if (opener && document.contains(opener)) opener.focus();
    opener = null;
  }

  // Preferencje ręczne: lista wyboru -> przycisk przełączany kliknięciem (mogę -> wolę nie -> nie mogę).
  function enhancePrefs(root) {
    root.querySelectorAll("select[data-pref-select]").forEach(function (select) {
      if (select.hidden) return;
      const btn = document.createElement("button");
      btn.type = "button";
      btn.dataset.pref = "";
      const label = select.getAttribute("aria-label");
      function paint() {
        const opt = select.options[select.selectedIndex];
        btn.className = "pref pref--" + select.value;
        btn.textContent = opt.text;
        btn.setAttribute("aria-label", label + ": " + opt.text);
      }
      btn.addEventListener("click", function () {
        select.value = PREF_ORDER[(PREF_ORDER.indexOf(select.value) + 1) % PREF_ORDER.length];
        paint();
      });
      paint();
      select.hidden = true;
      select.after(btn);
    });
  }

  document.addEventListener("DOMContentLoaded", function () { enhancePrefs(document); });

  document.addEventListener("click", function (ev) {
    if (ev.target.closest("[data-close]")) { ev.preventDefault(); closeOverlay(); }
  });

  document.addEventListener("keydown", function (ev) {
    const el = overlay();
    if (!el || !el.children.length) return;
    if (ev.key === "Escape") { closeOverlay(); return; }
    if (ev.key === "Tab") { // fokus zostaje w otwartym oknie
      const items = el.querySelectorAll("input:not([type=hidden]):not([disabled]), button:not([disabled]), [href], textarea, select");
      if (!items.length) return;
      const first = items[0], last = items[items.length - 1];
      if (ev.shiftKey && document.activeElement === first) { ev.preventDefault(); last.focus(); }
      else if (!ev.shiftKey && document.activeElement === last) { ev.preventDefault(); first.focus(); }
    }
  });

  // Potwierdzenia w okienku panelu (zamiast window.confirm). Bez JS formularz wysyła się od razu.
  function askConfirm(form) {
    const el = overlay();
    if (!el) return;
    opener = document.activeElement;
    el.innerHTML =
      '<div class="backdrop" data-close></div>' +
      '<div class="modal modal--confirm" role="alertdialog" aria-modal="true" aria-labelledby="cf-title" aria-describedby="cf-msg">' +
      '<div class="modal__head"><h2 id="cf-title"></h2><p id="cf-msg" class="muted"></p></div>' +
      '<div class="modal__foot"><button type="button" class="btn" data-close>Anuluj</button>' +
      '<button type="button" class="btn btn--primary" data-confirm-ok></button></div></div>';
    // treść przez textContent: nazwiska i komunikaty nie są interpretowane jako HTML
    el.querySelector("#cf-title").textContent = form.getAttribute("data-confirm-title") || "Na pewno?";
    el.querySelector("#cf-msg").textContent = form.getAttribute("data-confirm");
    const ok = el.querySelector("[data-confirm-ok]");
    ok.textContent = form.getAttribute("data-confirm-ok") || "Potwierdź";
    ok.addEventListener("click", function () {
      el.innerHTML = "";
      opener = null;
      form.dataset.confirmed = "1";
      if (form.requestSubmit) form.requestSubmit(); else form.submit();
    });
    ok.focus();
  }

  document.addEventListener("submit", function (ev) {
    const form = ev.target;
    if (!form.hasAttribute("data-confirm")) return;
    if (form.dataset.confirmed === "1") { delete form.dataset.confirmed; return; }
    ev.preventDefault();
    askConfirm(form);
  }, true);

  document.addEventListener("change", function (ev) {
    const t = ev.target;
    const editForm = t.closest("[data-edit-form]");
    if (editForm && t.name === "employee") {
      const n = editForm.querySelectorAll('input[name="employee"]:checked').length;
      const out = editForm.querySelector("[data-count]");
      if (out) out.textContent = n;
    }
    if (t.matches("[data-ack]")) {
      const btn = t.form.querySelector("[data-needs-ack]");
      if (btn) btn.disabled = !t.checked;
    }
  });

  document.addEventListener("htmx:beforeRequest", function (ev) {
    const trigger = ev.detail.elt;
    if (trigger && trigger.getAttribute("hx-target") === "#overlay" && !trigger.closest("#overlay")) opener = trigger;
  });

  document.addEventListener("htmx:afterSwap", function (ev) {
    if (ev.detail.target && ev.detail.target.id === "overlay") {
      const first = ev.detail.target.querySelector("input:not([type=hidden]), button, [href]");
      if (first) first.focus();
    }
  });
})();
