// Pumpera Leads — small progressive enhancements (no framework, CSP-safe).
(function () {
  "use strict";
  const $ = (s, r = document) => r.querySelector(s);
  const $$ = (s, r = document) => Array.from(r.querySelectorAll(s));
  const csrf = () => ($('meta[name="csrf-token"]') || {}).content || "";
  const store = {
    get(k, d) { try { return JSON.parse(localStorage.getItem(k)) ?? d; } catch { return d; } },
    set(k, v) { try { localStorage.setItem(k, JSON.stringify(v)); } catch { /* storage unavailable */ } },
  };

  // Sidebar collapse
  const app = $(".app");
  if (app && store.get("sidebarCollapsed", false)) app.classList.add("collapsed");
  $$(".collapse-btn").forEach((b) => b.addEventListener("click", () => {
    app.classList.toggle("collapsed");
    store.set("sidebarCollapsed", app.classList.contains("collapsed"));
  }));

  // Confirm dialogs: <form data-confirm="...">
  $$("form[data-confirm]").forEach((f) => f.addEventListener("submit", (e) => {
    if (!window.confirm(f.dataset.confirm)) e.preventDefault();
  }));

  // Auto-submit selects: <select data-autosubmit>
  $$("select[data-autosubmit]").forEach((s) => s.addEventListener("change", () => s.form.submit()));

  // Copy buttons: <button data-copy="text">
  $$("[data-copy]").forEach((b) => b.addEventListener("click", async () => {
    const text = b.dataset.copy;
    try { await navigator.clipboard.writeText(text); }
    catch { const t = document.createElement("textarea"); t.value = text; document.body.appendChild(t); t.select(); document.execCommand("copy"); t.remove(); }
    const old = b.textContent; b.textContent = "Copied"; setTimeout(() => (b.textContent = old), 1200);
  }));

  // Lead table: selection + bulk bar
  const table = $("#lead-table");
  if (table) {
    const bulk = $("#bulk-form"), count = $("#bulk-count");
    const boxes = () => $$("input[name=ids]", table);
    const sync = () => {
      const n = boxes().filter((b) => b.checked).length;
      bulk.classList.toggle("show", n > 0); count.textContent = n;
    };
    $("#select-all")?.addEventListener("change", (e) => { boxes().forEach((b) => (b.checked = e.target.checked)); sync(); });
    table.addEventListener("change", (e) => { if (e.target.name === "ids") sync(); });
    $("#bulk-form")?.addEventListener("submit", (e) => {
      const form = e.target;
      $$("input[data-cloned]", form).forEach((x) => x.remove());
      boxes().filter((b) => b.checked).forEach((b) => {
        const h = document.createElement("input"); h.type = "hidden"; h.name = "ids"; h.value = b.value; h.dataset.cloned = "1"; form.appendChild(h);
      });
      const action = form.querySelector("[name=action]").value;
      if (action === "archive" && !confirm("Archive the selected leads?")) e.preventDefault();
    });
    // Column visibility
    const hidden = new Set(store.get("hiddenCols", ["email", "last_contact", "reviews"]));
    const apply = () => $$("[data-col]", table).forEach((c) => (c.style.display = hidden.has(c.dataset.col) ? "none" : ""));
    $$("input[data-colToggle]").forEach((cb) => {
      cb.checked = !hidden.has(cb.dataset.coltoggle);
      cb.addEventListener("change", () => { cb.checked ? hidden.delete(cb.dataset.coltoggle) : hidden.add(cb.dataset.coltoggle); store.set("hiddenCols", [...hidden]); apply(); });
    });
    apply();
  }

  // Search cost estimate
  const findForm = $("#find-form");
  if (findForm) {
    const out = $("#estimate");
    const mode = () => (findForm.querySelector("[name=origin_mode]:checked") || {}).value;
    const showMode = () => $$("[data-mode]").forEach((el) => (el.hidden = el.dataset.mode !== mode()));
    const refresh = async () => {
      showMode();
      const fd = new FormData(findForm);
      try {
        const r = await fetch(findForm.dataset.estimate, { method: "POST", body: fd, headers: { "X-CSRF-Token": csrf() } });
        const j = await r.json();
        out.textContent = j.errors ? j.errors[0] : `Up to ${j.max_requests} paid requests · max ≈ $${j.max_cost.toFixed(2)} (estimate)`;
      } catch { out.textContent = ""; }
    };
    findForm.addEventListener("change", refresh); refresh();
  }

  // Kanban drag & drop
  $$(".kcard").forEach((c) => c.addEventListener("dragstart", (e) => { e.dataTransfer.setData("text/plain", c.dataset.id); }));
  $$(".kcol").forEach((col) => {
    col.addEventListener("dragover", (e) => { e.preventDefault(); col.classList.add("over"); });
    col.addEventListener("dragleave", () => col.classList.remove("over"));
    col.addEventListener("drop", async (e) => {
      e.preventDefault(); col.classList.remove("over");
      const id = e.dataTransfer.getData("text/plain"); const stage = col.dataset.stage;
      const card = $(`.kcard[data-id="${id}"]`); if (!card) return;
      let reason = "";
      if (stage === "closed_lost") { reason = prompt("Reason the deal was lost (optional):") || ""; }
      if (stage === "do_not_contact") { alert("Use the lead profile to add a business to the do-not-contact list."); return; }
      const fd = new FormData(); fd.append("stage", stage); fd.append("lost_reason", reason); fd.append("_csrf", csrf());
      const r = await fetch(`/leads/${id}/stage`, { method: "POST", body: fd, headers: { "X-Requested-With": "fetch" } });
      if (r.ok) { col.querySelector(".list").prepend(card); $$(".kcol").forEach((k) => (k.querySelector(".cnt").textContent = k.querySelectorAll(".kcard").length)); }
      else alert("Could not update the stage.");
    });
  });

  // Auto-refresh pages with running jobs
  const auto = $("[data-autorefresh]");
  if (auto) setTimeout(() => location.reload(), Number(auto.dataset.autorefresh) * 1000);
})();
