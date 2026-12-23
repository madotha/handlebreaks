// Preset editor: tabs, dots on the tabs and fields that aren't saved yet (their count and the tabs' names are in
// the save bar, static/savebar.js), choices that depend on
// another field (e.g. tunes per encoder), fields shown only for some values (custom filter
// parameters, …), descriptions (the (i) buttons and the text under a chosen option), quick
// size buttons, and audio tracks that can be added and removed.
(function () {
  const form = document.querySelector("[data-preset-editor]");
  if (!form) return;

  // Tabs; the open tab is kept in the URL (#Video), so reloads and saves come back to it
  const tabs = [...form.querySelectorAll("[data-tab]")];
  const panels = [...form.querySelectorAll("[data-tab-panel]")];
  function openTab(name) {
    if (!panels.some((p) => p.dataset.tabPanel === name)) name = panels[0].dataset.tabPanel;
    panels.forEach((p) => { p.hidden = p.dataset.tabPanel !== name; });
    tabs.forEach((t) => {
      const on = t.dataset.tab === name;
      t.classList.toggle("active", on);
      t.setAttribute("aria-selected", String(on));
      t.tabIndex = on ? 0 : -1;
      const strip = t.parentElement, r = t.getBoundingClientRect(), box = strip.getBoundingClientRect();
      if (on && (r.left < box.left || r.right > box.right)) strip.scrollLeft += r.left - box.left - 40;   // phones: the tabs scroll sideways
    });
    history.replaceState(null, "", "#" + encodeURIComponent(name));
    form.action = location.pathname + location.hash;
  }
  tabs.forEach((t, n) => {
    t.addEventListener("click", () => openTab(t.dataset.tab));
    t.addEventListener("keydown", (e) => {            // arrow keys, Home and End go through the tabs
      const to = { ArrowRight: n + 1, ArrowLeft: n - 1, Home: 0, End: tabs.length - 1 }[e.key];
      if (to === undefined) return;
      e.preventDefault();
      const next = tabs[(to + tabs.length) % tabs.length];
      openTab(next.dataset.tab);
      next.focus();
    });
  });
  form.addEventListener("invalid", (e) => {           // a wrong value in a tab that isn't open: show it
    const panel = e.target.closest("[data-tab-panel]");
    if (panel && panel.hidden) openTab(panel.dataset.tabPanel);
  }, true);
  const fromAddress = () => openTab(decodeURIComponent(location.hash.slice(1)));
  window.addEventListener("hashchange", fromAddress);
  fromAddress();

  // The value of the field with data-field=key, looked up in the same audio track first
  function valueOf(scope, key) {
    const el = (scope.closest("[data-track]") || form).querySelector(`[data-field="${key}"]`) || form.querySelector(`[data-field="${key}"]`);
    if (!el) return "";
    return el.type === "checkbox" ? (el.checked ? "1" : "") : el.value;
  }

  function refillDependent(sel) {
    const map = JSON.parse(sel.dataset.map);
    const list = map[valueOf(sel, sel.dataset.depends)] || [];
    const current = sel.value || sel.dataset.current;
    sel.innerHTML = "";
    const values = list.map((o) => o[0]);
    if (current && !values.includes(current) && !list.length) sel.add(new Option(current, current, true, true));
    list.forEach(([v, l]) => sel.add(new Option(l, v, false, v === current)));
    if (list.length && !values.includes(current)) {   // e.g. another encoder: pick its default
      sel.value = values.includes("medium") ? "medium" : values.includes("auto") ? "auto" : values.includes("") ? "" : values[Math.floor(values.length / 2)];
    }
    showOptionTip(sel);
  }

  // The description of the chosen option under a dropdown (and as the hover text of each option)
  function showOptionTip(sel) {
    if (!sel.dataset.optionTips) return;
    const tips = JSON.parse(sel.dataset.optionTips);
    const p = sel.closest(".field").querySelector("[data-option-tip]");
    const text = tips[sel.value] || "";
    p.textContent = text;
    p.hidden = !text;
    [...sel.options].forEach((o) => { if (tips[o.value]) o.title = tips[o.value]; else o.removeAttribute("title"); });
  }

  function syncShown() {
    form.querySelectorAll("[data-show]").forEach((box) => {
      const rules = JSON.parse(box.dataset.show);
      box.hidden = !Object.entries(rules).every(([key, wanted]) => {
        const v = valueOf(box, key);
        const yes = wanted.filter((w) => !w.startsWith("!")), no = wanted.filter((w) => w.startsWith("!")).map((w) => w.slice(1));
        return (!yes.length || yes.includes(v)) && !no.includes(v);
      });
    });
    form.querySelectorAll("[data-section]").forEach((sec) => {        // a heading only shows while one of its fields does
      sec.hidden = ![...sec.querySelectorAll(".field")].some((f) => !f.hidden);
    });
  }

  function init(root) {
    root.querySelectorAll("select[data-depends]").forEach(refillDependent);
    root.querySelectorAll("select[data-option-tips]").forEach(showOptionTip);
    root.querySelectorAll("[data-size]").forEach((b) => b.addEventListener("click", () => {
      const [w, h] = b.dataset.size.split("x");
      form.querySelector('[data-field="PictureWidth"]').value = w;
      form.querySelector('[data-field="PictureHeight"]').value = h;
      markChanges();
    }));
  }
  form.addEventListener("change", (e) => {
    const key = e.target.dataset && e.target.dataset.field;
    if (key) {
      const scope = e.target.closest("[data-track]") || form;
      scope.querySelectorAll(`select[data-depends="${key}"]`).forEach(refillDependent);
    }
    if (e.target.matches("select[data-option-tips]")) showOptionTip(e.target);
    syncShown();
  });

  // The (i) button shows the description of a setting below it (the only way on phones)
  form.addEventListener("click", (e) => {
    const b = e.target.closest("[data-info]");
    if (!b) return;
    const text = b.closest(".field").querySelector("[data-tip-text]");
    text.hidden = !text.hidden;
    b.setAttribute("aria-expanded", String(!text.hidden));
  });

  // Audio tracks
  const list = form.querySelector("[data-tracks]");
  const tpl = form.querySelector("[data-track-template]");
  function renumber() {
    [...list.children].forEach((t, n) => {
      t.querySelector("[data-track-no]").textContent = n + 1;
      t.querySelectorAll("[name]").forEach((el) => { el.name = el.name.replace(/^a(\d+|__)-/, `a${n}-`); });
      t.querySelectorAll("[id]").forEach((el) => { el.id = el.id.replace(/^f-a(\d+|__)-/, `f-a${n}-`); });
      t.querySelectorAll("label[for]").forEach((el) => { el.htmlFor = el.htmlFor.replace(/^f-a(\d+|__)-/, `f-a${n}-`); });
    });
    form.querySelector("[data-track-count]").value = list.children.length;
  }
  if (list) {
    form.querySelector("[data-track-add]").addEventListener("click", () => {
      list.append(tpl.content.cloneNode(true));
      init(list.lastElementChild);
      renumber();
      syncShown();
      markChanges();
    });
    list.addEventListener("click", (e) => {
      const btn = e.target.closest("[data-track-remove]");
      if (btn) { btn.closest("[data-track]").remove(); renumber(); markChanges(); }
    });
    form.addEventListener("submit", renumber);
  }

  // Changes against the saved preset, field by field. A choice this HandBrakeCLI doesn't have (init() picks
  // another one) counts as a change too: that is what Save would store.
  const inputs = (box) => [...box.querySelectorAll("input, select, textarea")].filter((el) => el.type !== "hidden");
  const value = (el) => (el.type === "checkbox" ? String(el.checked) : el.value);
  const state = (box) => inputs(box).map(value).join("\n");
  const fields = () => [...form.querySelectorAll(".ed-field")];
  const loaded = new Map(fields().map((f) => [f, state(f)]));   // before init()
  const loadedTracks = list ? [...list.children] : [];
  fields().forEach((f) => {                         // no value stored: the first choice, whichever it is, is no change
    const sel = f.querySelector("select[data-depends]");
    if (sel && !sel.dataset.current) loaded.set(f, null);
  });
  init(form);
  syncShown();
  loaded.forEach((v, f) => { if (v === null) loaded.set(f, state(f)); });
  let shown = false;
  function markChanges() {
    const now = fields(), gone = loadedTracks.filter((t) => !t.isConnected).length;
    const tracks = list ? [...list.children].filter((t) => !loadedTracks.includes(t)) : [];
    const differs = now.filter((f) => loaded.has(f) && state(f) !== loaded.get(f));
    now.forEach((f) => f.classList.toggle("changed", differs.includes(f)));
    const where = [];
    panels.forEach((p, n) => {
      const yes = differs.some((f) => p.contains(f)) || (list && p.contains(list) && gone + tracks.length > 0);
      tabs[n].querySelector("[data-tab-dot]").hidden = !yes;
      if (yes) where.push(tabs[n].dataset.tab);
    });
    changes = { n: differs.length + gone + tracks.length, where };
    if (shown) bar.update();
  }
  let changes = { n: 0, where: [] };
  markChanges();
  const failed = "unsaved" in form.dataset;          // a failed save shown again: what was typed isn't saved
  const bar = window.SaveBar.init(form, { changed: () => (failed ? { n: null } : changes), saveWhenClean: true });
  shown = true;
  form.addEventListener("input", markChanges);
  form.addEventListener("change", markChanges);
  // Each form saves only its own part: with changes above, saving the JSON asks first (SaveBar), and the other way round
  const json = document.querySelector("[data-json-form]"), text = json.elements.json;
  let sent = false;
  json.addEventListener("submit", () => { sent = true; });
  window.addEventListener("beforeunload", (e) => {
    if (!sent && text.value !== text.defaultValue) { e.preventDefault(); e.returnValue = ""; }
  });
})();
