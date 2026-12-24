// Files page: folder tree at the left, the shown folder at the right, filters above, and the bar for
// ticked files and folders.
//
// The page changes in place: a folder, a filter, a search or a sort column is an address of this page
// (/files?folder=…&codec=…). go() asks /files/view for what that address shows and puts its parts in
// place, the browser's address follows, so Back, reload and bookmarks work. The links on the page are
// ordinary links; without this script they load the page.
//
// Ticks are kept here (picked), not in the boxes: they stay while other folders, filters or pages of the
// list are shown, and in this tab over a reload (sessionStorage). paint() draws the boxes from them. A
// ticked folder stands for every file in it that passes the filters, worked out by the server for each
// request, so everything below it is ticked and locked. What a selection holds (numbers in the bar, the
// tree and Review) comes from /files/selection.
//
// On tablets the folder pane is a drawer, on phones the list itself goes through the folders step by step
// and the filters are a sheet (the same elements, moved by placeParts()).
(function () {
  const urls = document.currentScript.dataset;
  const $ = (sel) => document.querySelector(sel);
  const form = $("#queue-form");
  if (!form) return;
  const PHONE = window.matchMedia("(max-width: 720px)");
  const SMALL = window.matchMedia("(max-width: 1000px)");       // the folder pane is a drawer (style.css)
  const content = $("[data-content]"), tree = $("[data-tree]"), panes = $("[data-files-panes]");
  const filterForm = $("[data-filter-form]"), search = $("[data-files-search]");
  const csrf = form.querySelector('input[name="csrf"]').value;
  let state = JSON.parse($("#files-state").textContent);        // webui.files_page() "state"
  const say = window.pageSay = window.Rows.message($("[data-page-msg]"));
  const num = (n) => n.toLocaleString();
  const files = (n) => `${num(n)} file${n === 1 ? "" : "s"}`;
  const above = (path) => path.slice(0, Math.max(path.lastIndexOf("/"), 0));
  const setText = (el, text) => { if (el && el.textContent !== text) el.textContent = text; };
  const store = {
    get(key) { try { return localStorage.getItem(key); } catch (e) { return null; } },
    set(key, value) { try { value === null ? localStorage.removeItem(key) : localStorage.setItem(key, value); } catch (e) { /* storage blocked */ } },
  };

  // ─── Requests ──────────────────────────────────────────────────────────────
  class NoConnection extends Error {}
  let leaving = false;                          // leaving the page cancels requests: no error to show
  window.addEventListener("beforeunload", () => { leaving = true; setTimeout(() => { leaving = false; }, 5000); });
  async function ask(url, body, wants) {
    let r;
    try {
      r = await window.pollFetch(url, body ? { method: "POST", body, headers: { Accept: "application/json" } } : undefined);
      const text = await r.text();
      const answer = { ok: r.ok, status: r.status, headers: r.headers, text };
      if (wants === "json") { try { answer.json = JSON.parse(text); } catch (e) { answer.ok = false; } }
      return answer;
    } catch (e) {
      throw new NoConnection(e.message);
    }
  }
  const FAILED = "Couldn't reach the server. Check the connection and try again.";
  const failed = (e) => { if (!(e instanceof NoConnection)) throw e; if (!leaving) say(FAILED, "error"); };

  // ─── Selection ─────────────────────────────────────────────────────────────
  const picked = { keys: new Set(), folders: new Set() };
  let holding = new Set();                      // folders with something ticked further down (a dash in their box)
  let withOptimized = false;                    // Review: "Also encode the N already optimized"
  let sum = null, stamp = 0;                    // the last answer of /files/selection, and what it has to match
  let counting = Promise.resolve();

  // The ticked folder that holds this path, or null. Folders are never ticked inside a ticked one
  function holder(path) {
    for (; path; path = above(path)) if (picked.folders.has(path)) return path;
    return null;
  }
  const inside = (path, folder) => path.startsWith(folder + "/");
  // A box shows everything below it: unticking also takes out what was ticked in there one by one
  function tickFolder(path, on) {
    picked.folders.forEach((f) => { if (f === path || inside(f, path)) picked.folders.delete(f); });
    if (on) picked.folders.add(path);
    else picked.keys.forEach((k) => { if (inside(k, path)) picked.keys.delete(k); });
  }
  const shares = () => [...tree.querySelectorAll(":scope > .ft-level > .ft-item > .ft-row > input")]
    .filter((b) => !("locked" in b.dataset) || picked.folders.has(b.value));

  // Draw the boxes of root from the selection (only what differs is written: long lists have thousands).
  // onlyFolders: the counts have arrived, the files' boxes are drawn already
  const setTitle = (el, text) => { if (el.title !== text) el.title = text; };
  function paint(root, onlyFolders) {
    if (!onlyFolders) root.querySelectorAll('input[name="key"]').forEach((box) => {
      const by = holder(above(box.value)), own = picked.keys.has(box.value), locked = "locked" in box.dataset && !own;
      box.checked = !locked && (!!by || own);
      box.disabled = locked || !!by;
      if (!locked) setTitle(box, by ? `Part of the ticked folder ${nameOf(by)}` : "");
    });
    root.querySelectorAll('input[name="folder"]').forEach((box) => {
      const path = box.value, by = holder(above(path)), own = picked.folders.has(path), some = !own && !by && holding.has(path);
      const locked = "locked" in box.dataset && !own;
      box.checked = own || (!!by && !locked);
      box.indeterminate = some;
      box.disabled = !!by || (locked && !some);
      setTitle(box, by && !locked ? `Part of the ticked folder ${nameOf(by)}` : "");
      const li = box.closest("li");
      if (!li) return;
      if (li.matches(".ft-item")) li.setAttribute("aria-checked", some ? "mixed" : String(box.checked));
      const badge = box.parentElement.querySelector("[data-picked]"), n = some && sum && sum.below[path];
      badge.hidden = !n;
      if (n) { setText(badge, num(n)); badge.title = `${files(n)} selected in this folder`; }
    });
    root.querySelectorAll("[data-select-library]").forEach((box) => {
      const all = shares(), on = all.filter((b) => picked.folders.has(b.value)).length;
      box.checked = on > 0 && on === all.length;
      box.indeterminate = !box.checked && (picked.folders.size > 0 || picked.keys.size > 0);
    });
  }
  const paintAll = (onlyFolders) => { paint(tree, onlyFolders); paint(content, onlyFolders); };
  const nameOf = (path) => {
    const li = tree.querySelector(`.ft-item[data-path="${CSS.escape(path)}"] .ft-name`);
    return `“${li ? li.textContent : path.slice(path.lastIndexOf("/") + 1)}”`;
  };

  // The selection for a request, always with the filters that say what a ticked folder means
  function selectionBody(extra) {
    const body = new URLSearchParams({ csrf, ...extra });
    Object.entries(state.filters).forEach(([k, v]) => [].concat(v).forEach((x) => body.append(k, x)));
    if (!withOptimized) body.append("skip_optimized", "1");
    picked.folders.forEach((f) => body.append("folder", f));
    picked.keys.forEach((k) => body.append("key", k));
    return body;
  }

  // Something was ticked, or a ticked folder may hold other files now
  function changed() {
    stamp++;
    holding = new Set();
    [...picked.keys, ...picked.folders].forEach((path) => {
      for (let f = above(path); f && !holding.has(f); f = above(f)) holding.add(f);
    });
    const any = picked.keys.size + picked.folders.size > 0;
    if (!any) { sum = null; withOptimized = false; }
    try {
      if (any) sessionStorage.setItem("files:picked", JSON.stringify({ keys: [...picked.keys], folders: [...picked.folders] }));
      else sessionStorage.removeItem("files:picked");
    } catch (e) { /* too large or storage blocked: the ticks last until the page is left */ }
    paintAll();
    renderBar();
    counting = any ? count(stamp) : Promise.resolve();
  }
  async function count(mine) {
    await new Promise((done) => setTimeout(done, 40));           // several changes at once are one request
    if (mine !== stamp) return counting;
    let r;
    try {
      r = await ask(urls.selectionUrl, selectionBody(), "json");
    } catch (e) {
      if (!(e instanceof NoConnection)) throw e;
      r = { ok: false };
    }
    if (mine !== stamp) return counting;
    if (!r.ok) { sum = { failed: true, below: {}, entries: [] }; renderBar(); return null; }
    const res = r.json;
    // A ticked folder takes over the ticked files it holds. What is gone from the list can't be used
    const missing = res.entries.filter((e) => e.missing).map((e) => e.path);
    res.covered.concat(res.unknown_keys).forEach((k) => picked.keys.delete(k));
    missing.forEach((f) => picked.folders.delete(f));
    sum = res;
    if (missing.length || res.unknown_keys.length) {
      const n = missing.length + res.unknown_keys.length;
      say(`${num(n)} ticked ${n === 1 ? "item isn't" : "items aren't"} in the list any more and ${n === 1 ? "was" : "were"} taken out of the selection.`, "warn");
      changed();
      return counting;
    }
    if (withOptimized && !res.optimized) withOptimized = false;  // its box is gone
    paintAll(true);
    renderBar();
    return res;
  }
  function clearSelection() {
    picked.keys.clear();
    picked.folders.clear();
    changed();
  }
  // An action used this selection: its ticks go, those made meanwhile stay
  const snapshot = () => ({ keys: [...picked.keys], folders: [...picked.folders] });
  function used(what) {
    what.keys.forEach((k) => picked.keys.delete(k));
    what.folders.forEach((f) => picked.folders.delete(f));
    changed();
  }

  // Ticks in the tree and the list. A range (static/rangeselect.js) sends one event for all its boxes,
  // so the whole list of the changed box is read
  document.addEventListener("change", (e) => {
    const box = e.target;
    if (!box.matches || !(tree.contains(box) || content.contains(box))) return;
    if (box.matches("[data-select-library]")) shares().forEach((b) => tickFolder(b.value, box.checked));
    else {
      const list = box.closest(".ft-level, .fr-list, tbody, .fv-head");
      const boxes = list.matches(".ft-level") ? list.querySelectorAll(":scope > li > .ft-row > input") : list.querySelectorAll('input[name="key"], input[name="folder"]');
      boxes.forEach((b) => {
        if (b.disabled) return;
        if (b.name === "folder") { if (b.checked !== picked.folders.has(b.value)) tickFolder(b.value, b.checked); }
        else if (b.checked) picked.keys.add(b.value); else picked.keys.delete(b.value);
      });
    }
    changed();
  });

  // ─── Bar for the selection, Review ─────────────────────────────────────────
  const review = $("[data-review]"), reviewBtn = $("[data-review-toggle]"), queueBtn = $("[data-queue-button]");
  const preset = form.querySelector("select[name=preset]");
  const plural = (n, word) => `${num(n)} ${word}${n === 1 ? "" : "s"}`;
  let reviewShown = 50;
  const unfolded = new Set();                   // entries whose file names are open

  // Files that won't be queued, in words
  const leftOut = (e) => [e.skipped && `${num(e.skipped)} already optimized`, e.queued && `${num(e.queued)} already in the queue`].filter(Boolean).join(", ");
  function sumText() {
    if (!sum) return "Counting…";
    if (sum.failed) return "Couldn't count the files";
    if (!sum.files) return "No file in it passes the filters";
    if (sum.to_queue === sum.files) return `${files(sum.files)} to queue · ${window.Rows.size(sum.size)}`;
    if (sum.to_queue) return `${num(sum.to_queue)} of ${files(sum.files)} to queue`;
    return sum.queued ? "Nothing to queue: " + leftOut(sum) : `Nothing to queue: ${sum.files === 1 ? "it is" : `all ${num(sum.files)} are`} already optimized`;
  }
  function renderBar() {
    const nk = picked.keys.size, nf = picked.folders.size, any = nk + nf > 0;
    if (any) {
      setText($("[data-sel-count]"), [nk && plural(nk, "file"), nf && plural(nf, "folder")].filter(Boolean).join(" · ") + (PHONE.matches ? "" : " selected"));
      setText($("[data-sel-sum]"), sumText());
      $("[data-sel-sum]").classList.toggle("warn", !!sum && !sum.failed && !sum.to_queue);
      if (window.sharePresetFor) window.sharePresetFor(preset, [...picked.folders, ...picked.keys]);
    }
    const paneBadge = $("[data-pane-picked]");
    paneBadge.hidden = !(sum && sum.files);
    if (sum && sum.files) setText(paneBadge, num(sum.files));
    // With nothing to queue but optimized files, the button explains it (see submit)
    queueBtn.disabled = !!sum && !sum.failed && !sum.to_queue && !sum.skipped;
    if (window.Motion) (any ? window.Motion.show : window.Motion.hide)(form); else form.hidden = !any;
    if (!any) toggleReview(false);
    if (!review.hidden) renderReview();
  }
  new ResizeObserver(() => document.documentElement.style.setProperty("--sel-h", `${form.offsetHeight}px`)).observe(form);

  const make = (tag, cls, text) => {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined) el.textContent = text;
    return el;
  };
  function removeButton(label, onClick) {
    const b = make("button", "icon-btn");
    b.type = "button";
    b.innerHTML = '<svg class="i" aria-hidden="true"><use href="#i-close"/></svg>';
    b.setAttribute("aria-label", label);
    b.addEventListener("click", onClick);
    return b;
  }
  function reviewEntry(e) {
    const li = make("li"), text = make("div", "rv-text"), id = e.kind + ":" + e.path;
    const size = `${files(e.files)} · ${window.Rows.size(e.size)}`;
    const own = e.kind === "files" ? [...picked.keys].filter((k) => above(k) === e.path) : [];
    if (e.kind === "folder") {
      if (e.where) text.append(make("span", "rv-where", e.where));
      const line = make("span", "rv-name");
      line.append(e.name, " ", make("span", "badge", "whole folder"), " ", make("span", "rv-size", size));
      text.append(line);
    } else {
      text.append(make("span", "rv-where", (e.where ? e.where + " › " : "") + e.name));
      if (own.length === 1) {
        const line = make("span", "rv-name", own[0].slice(own[0].lastIndexOf("/") + 1) + " ");
        line.append(make("span", "rv-size muted", window.Rows.size(e.size)));
        text.append(line);
      }
      const names = make("ul", "rv-files");
      own.forEach((k) => {
        const file = make("li"), name = k.slice(k.lastIndexOf("/") + 1);
        file.append(make("span", "", name), removeButton(`Remove ${name}`, () => { picked.keys.delete(k); changed(); }));
        names.append(file);
      });
      const details = make("details");
      details.open = unfolded.has(id);
      details.addEventListener("toggle", () => { if (details.open) unfolded.add(id); else unfolded.delete(id); });
      details.append(make("summary", "rv-name", size), names);
      if (own.length > 1) text.append(details);
    }
    const notes = [!e.files && "no file in it passes the filters now", e.hidden && `${num(e.hidden)} not shown by the filters`,
      leftOut(e) && `left out when queueing: ${leftOut(e)}`, e.encoded && `${num(e.encoded)} encoded already (the worker skips ${e.encoded === 1 ? "it" : "them"})`].filter(Boolean);
    if (notes.length) text.append(make("span", "rv-note", notes.join(" · ")));
    const b = make("button", "secondary", "Remove");
    b.type = "button";
    b.setAttribute("aria-label", `Remove ${e.kind === "folder" ? "the folder " + e.name : `${files(e.files)} in ${e.name}`}`);
    b.addEventListener("click", () => {
      if (e.kind === "folder") picked.folders.delete(e.path); else own.forEach((k) => picked.keys.delete(k));
      changed();
    });
    li.dataset.id = id;
    li.append(text, b);
    return li;
  }
  function renderReview() {
    const list = $("[data-review-list]");
    if (!sum || sum.failed) {
      list.replaceChildren(make("li", "muted", sum ? FAILED : "Counting…"));
      $("[data-review-more]").hidden = $("[data-optimized-box]").hidden = true;
      return;
    }
    const focusAt = list.contains(document.activeElement) ? [...list.querySelectorAll("button")].indexOf(document.activeElement) : -1;
    list.replaceChildren(...sum.entries.slice(0, reviewShown).map(reviewEntry));
    const more = $("[data-review-more]"), rest = sum.entries.length - reviewShown;
    more.hidden = rest <= 0;
    setText(more, `Show more (${num(rest)} left)`);
    setText($("[data-review-total]"), `${files(sum.files)} · ${window.Rows.size(sum.size)}`);
    $("[data-optimized-box]").hidden = !(sum.skipped || withOptimized);
    $("[data-with-optimized]").checked = withOptimized;
    const n = withOptimized ? sum.optimized : sum.skipped;
    setText($("[data-optimized-text]"), `Also encode the ${num(n)} already optimized`);
    const only = sum.skipped && !sum.to_queue && !sum.queued;
    setText($("[data-review-note]"), only ? "Everything selected is optimized already, so queueing would leave it all out. Tick the box above to encode it anyway."
      : `${files(sum.to_queue)} will be queued. A ticked folder means every file in it that passes the filters.`);
    if (focusAt >= 0) {
      const buttons = list.querySelectorAll("button");
      (buttons[Math.min(focusAt, buttons.length - 1)] || reviewBtn).focus({ preventScroll: true });
    }
  }
  function toggleReview(open) {
    if (review.hidden === !open) return;
    review.hidden = !open;
    reviewBtn.setAttribute("aria-expanded", String(open));
    if (open) { reviewShown = 50; unfolded.clear(); renderReview(); } else if (review.contains(document.activeElement)) reviewBtn.focus();
  }
  reviewBtn.addEventListener("click", () => toggleReview(review.hidden));
  $("[data-review-close]").addEventListener("click", () => { toggleReview(false); reviewBtn.focus(); });
  $("[data-review-more]").addEventListener("click", () => { reviewShown += 100; renderReview(); });
  $("[data-with-optimized]").addEventListener("change", (e) => { withOptimized = e.target.checked; changed(); });
  $("[data-sel-clear]").addEventListener("click", clearSelection);
  document.addEventListener("pointerdown", (e) => {      // a click beside it closes it, but not a tick: Review follows
    if (!review.hidden && !form.contains(e.target) && !e.target.closest("input[type=checkbox], .toasts")) toggleReview(false);
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !review.hidden && !document.querySelector("dialog[open]")) { toggleReview(false); reviewBtn.focus(); }
  });

  // Queue for encoding
  form.addEventListener("submit", async (e) => {
    e.preventDefault();
    if (queueBtn.dataset.busy) return;
    queueBtn.dataset.busy = "1";
    try {
      const res = await counting.then(() => sum);
      if (!res || res.failed) { say(FAILED, "error"); if (res) changed(); return; }
      if (!res.to_queue) {                    // only optimized files: say so where it can be changed
        toggleReview(true);
        $("[data-with-optimized]").focus();
        return;
      }
      if (res.to_queue > 200 && !confirm(`Queue ${files(res.to_queue)} for encoding?`)) return;
      const what = snapshot(), body = selectionBody({ json: "1", preset: preset.value });
      say("Queueing…", "busy");
      const r = await ask(form.action, body, "json");
      const a = r.json || { ok: false, kind: "error", message: `That didn't work (error ${r.status}). Reload the page and try again.` };
      if (a.ok) used(what);
      say(a.message, a.kind);
      if (a.ok) await refresh();
    } catch (err) {
      failed(err);
    } finally {
      delete queueBtn.dataset.busy;
    }
  });
  // "Replace selected…" and "Fix language tags…" (both static/replacepanel.js) get the same selection
  const bulk = (action) => () => {
    const what = snapshot();
    window.ReplacePanel[action](selectionBody(), { say, done: () => { used(what); return refresh(); } });
  };
  $("[data-bulk-replace]").addEventListener("click", bulk("open"));
  if ($("[data-bulk-rename]")) $("[data-bulk-rename]").addEventListener("click", bulk("rename"));

  // ─── Showing an address ────────────────────────────────────────────────────
  const shownUrl = () => location.pathname + location.search;
  let shown = shownUrl(), token = 0;
  const lastHtml = {};                          // part -> its HTML, so unchanged parts stay as they are
  const rowsShown = () => content.querySelectorAll("[data-file-rows] > tr").length;
  const dirsShown = () => content.querySelectorAll(".fr-list > .fr-row").length;

  // The place in the list belongs to the history entry: Back and a reload return to it
  history.scrollRestoration = "manual";
  const remember = () => history.replaceState({ ...history.state, files: 1, y: window.scrollY, rows: rowsShown(), dirs: dirsShown() }, "");
  let rememberTimer = null;
  window.addEventListener("scroll", () => { clearTimeout(rememberTimer); rememberTimer = setTimeout(remember, 400); }, { passive: true });
  window.addEventListener("pagehide", remember);

  // The folders open in the tree, with the part of their subfolders that is loaded
  function openFolders() {
    const open = {};
    tree.querySelectorAll('.ft-item[aria-expanded="true"]').forEach((li) => {
      const level = li.querySelector(":scope > .fold > .ft-level");
      if (!level) return;
      const first = Number(level.dataset.first);
      open[li.dataset.path] = [first, first + level.querySelectorAll(":scope > .ft-item").length];
    });
    return open;
  }

  // push: a new history entry (false: this address is open already); y: where to scroll; rows, dirs: load as
  // many as were shown; fresh: the same address again (after queueing, ↻ …): what stays on the page keeps its place
  async function go(href, { push = true, replace = false, y = null, rows = 0, dirs = 0, fresh = false } = {}) {
    const url = new URL(href, location.href);
    url.hash = "";
    const mine = ++token, folder = (url.searchParams.get("folder") || "").replace(/^\/+|\/+$/g, "");
    const other = folder !== state.folder;
    clearTimeout(rememberTimer);
    if (push || replace) remember();
    if (other) markCurrent(folder);
    const wait = setTimeout(() => { if (other) skeleton(folder); else if (!fresh) panes.classList.add("soft-loading"); }, 180);
    let r;
    try {
      r = await ask(urls.viewUrl + url.search, new URLSearchParams({ csrf, open: JSON.stringify(openFolders()), rows, dirs }), "json");
    } catch (e) {
      if (!(e instanceof NoConnection)) throw e;
      clearTimeout(wait);
      if (mine !== token || leaving) return;
      panes.classList.remove("soft-loading");
      if (other) unreachable(() => go(href, { push, replace, y, rows, dirs })); else say(FAILED, "error");
      return;
    }
    clearTimeout(wait);
    if (mine !== token) return;                 // something else was chosen meanwhile
    panes.classList.remove("soft-loading");
    if (!r.ok) { location.href = url; return; } // settings missing, an error: the page says what
    const from = { folder: state.folder, links: state.links };
    if (push && url.pathname + url.search !== shown) history.pushState({ files: 1, from }, "", url);
    else if (replace) history.replaceState({ ...history.state }, "", url);
    shown = shownUrl();
    apply(r.json, { other, fresh });
    if (y !== null) window.scrollTo({ top: y, behavior: "instant" });
    else if (other) toListTop();
    remember();
  }
  const refresh = () => go(location.href, { push: false, fresh: true, rows: rowsShown(), dirs: dirsShown() });
  window.pullRefresh = refresh;                 // installed app, pulled down at the top (static/phone.js)

  function toListTop() {
    const top = PHONE.matches ? 0 : panes.getBoundingClientRect().top + window.scrollY - 12;
    if (window.scrollY > top) window.scrollTo({ top, behavior: "instant" });
  }

  function apply(view, { other, fresh }) {
    const before = state, html = view.html;
    delete view.html;
    state = view;
    const focused = document.activeElement;
    for (const part of ["numbers", "chips", "sort"]) {
      if (lastHtml[part] === html[part]) continue;
      const box = $(`[data-part="${part}"]`);
      box.innerHTML = lastHtml[part] = html[part];
      if (window.localizeTimes) window.localizeTimes(box);
    }
    if (lastHtml.filters !== html.filters) { lastHtml.filters = html.filters; showFilters(); }
    if (document.activeElement !== search) search.value = state.filters.q || "";
    search.placeholder = `Search in ${state.folder ? state.name : "the library"}`;
    const badge = $("[data-filter-count]");
    badge.hidden = !state.filter_count;
    setText(badge, String(state.filter_count));
    $("[data-sub-box]").hidden = !(state.folders || state.sub);
    $("[data-sub-toggle]").checked = state.sub;
    setText($("[data-pane-what]"), Object.keys(state.filters).length ? " · matches" : " · optimized");
    $("[data-next]").value = shown;
    const missing = $("[data-missing]");
    missing.hidden = !state.missing;
    setText(missing, state.missing ? state.missing.message : "");
    renderTitle();

    showTree(html.tree);
    if (!fresh || !refreshContent(html.content)) {
      content.innerHTML = html.content;
      if (window.localizeTimes) window.localizeTimes(content);
      if (!fresh) window.Motion.swap(content.firstElementChild);
    }
    panes.classList.toggle("no-rows", !rowsShown());
    paint(content);
    if (picked.keys.size + picked.folders.size && (view.version !== before.version || JSON.stringify(view.filters) !== JSON.stringify(before.filters))) changed();
    if (focused && !focused.isConnected && document.activeElement === document.body) {     // the clicked link is gone
      const title = PHONE.matches ? $("[data-folder-back]") : content.querySelector("[data-folder-title]");
      if (title && !title.hidden) title.focus({ preventScroll: true });
    }
  }

  // Phones: the folder's name is the page's title, with the way back above it
  function renderTitle() {
    document.title = `${state.folder ? state.name + " · " : ""}Files · Handlebreaks`;
    document.body.dataset.depth = state.crumbs.length;
    setText($("[data-phone-title]"), state.folder ? state.name : "Files");
    const back = $("[data-folder-back]"), up = state.crumbs[state.crumbs.length - 2];
    back.hidden = !state.folder;
    back.href = address(up ? up[1] : "");
    setText($("[data-back-name]"), up ? up[0] : "Files");
    document.querySelectorAll(".side-shares a").forEach((a) => {
      const on = state.folder && new URL(a.href).searchParams.get("folder") === state.folder.split("/")[0];
      if (on) a.setAttribute("aria-current", "true"); else a.removeAttribute("aria-current");
    });
  }
  // The address of a folder with the filters and the sort shown now
  const address = (folder) => {
    const p = new URLSearchParams(state.links);
    if (folder) p.set("folder", folder);
    return `${filterForm.getAttribute("action")}?${p}`;
  };

  // The same list again: only what changed is replaced. False if it looks different now
  function refreshContent(html) {
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    if (window.localizeTimes) window.localizeTimes(tpl.content);
    const was = content.querySelector(".folder-view"), now = tpl.content.querySelector(".folder-view");
    const rows = (el) => el.querySelector("[data-file-rows]"), kids = (el) => [...el.children].map((c) => c.className.replace(/ scroll-x/, "")).join();
    if (!was || was.dataset.folder !== now.dataset.folder || was.dataset.sub !== now.dataset.sub || kids(was) !== kids(now)) return false;
    paint(now);
    const parts = [...now.children];
    [...was.children].forEach((el, i) => {
      const next = parts[i];
      if (!rows(el)) {
        if (el.isEqualNode(next)) return;
        const at = el.contains(document.activeElement) ? [...el.querySelectorAll("a, button, input")].indexOf(document.activeElement) : -1;
        el.replaceWith(next);
        const again = at >= 0 && next.querySelectorAll("a, button, input")[at];
        if (again) again.focus({ preventScroll: true });
        return;
      }
      const cells = window.Rows.show(rows(el), rows(next).innerHTML, { prepare: (part) => paint(part), focusElse: was.querySelector("[data-folder-title]") });
      cells.filter((c) => c.matches(".c-status, .c-codec")).slice(0, 60).forEach((c) => {      // what changed shows it
        if (window.Motion.ms("--dur-flash")) window.Motion.flash(c.parentElement); else window.Motion.swap(c);
      });
      const a = el.querySelector("[data-more]"), b = next.querySelector("[data-more]");
      if (a && b) a.replaceWith(b); else if (a) a.remove(); else if (b) el.append(b);
    });
    return true;
  }

  // While another folder takes a moment to load, or can't be loaded
  const folderInfo = (path) => tree.querySelector(`.ft-item[data-path="${CSS.escape(path)}"]`) || content.querySelector(`.fr-row[data-path="${CSS.escape(path)}"]`);
  function placeholder(path, text) {
    const box = make("section", "folder-view"), head = make("header", "fv-head"), title = make("div", "fv-title");
    const li = folderInfo(path), name = path ? (li ? li.querySelector(".ft-name, .fr-name").textContent : path.slice(path.lastIndexOf("/") + 1)) : "Library";
    title.append(make("h2", "", name), make("p", "fv-info", text(li)));
    head.append(title);
    box.append(head);
    if (PHONE.matches) setText($("[data-phone-title]"), path ? name : "Files");
    content.replaceChildren(box);
    return box;
  }
  function skeleton(path) {
    const box = placeholder(path, (li) => (li ? `Loading ${files(Number(li.dataset.files))}…` : "Loading…"));
    box.setAttribute("aria-busy", "true");
    for (let i = 0; i < 5; i++) {
      const row = make("div", "sk-row");
      row.append(make("span"), make("span"), make("span"), make("span"));
      box.append(row);
    }
  }
  function unreachable(again) {
    const url = new URL(location.href), box = placeholder(url.searchParams.get("folder") || "", () => ""), note = make("div", "fv-empty");
    const b = make("button", "", "Try again");
    b.type = "button";
    b.addEventListener("click", again);
    note.append(make("h2", "", "No connection to the server"), make("p", "", "The folder couldn't be loaded. Your ticks are kept."), b);
    box.replaceChildren(note);
    if (document.activeElement === document.body) b.focus({ preventScroll: true });
  }

  // Links to this page change it in place
  document.addEventListener("click", (e) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.target.closest && e.target.closest("a[href]");
    if (!a || a.target || a.hasAttribute("download")) return;
    const u = new URL(a.href, location.href);
    if (u.origin !== location.origin || u.pathname !== location.pathname || (u.hash && u.search === location.search)) return;
    e.preventDefault();
    const menu = a.closest("[popover]"), drawer = a.closest("dialog"), done = a.closest("[data-scan-progress]");
    if (menu && menu.hidePopover) menu.hidePopover();
    if (drawer) window.SidePanel.close(drawer);
    if (done) { done.hidden = true; refresh(); return; }         // "Scan finished. Reload …"
    const from = (history.state || {}).from;
    // Phones: the way back is Back, if that is where the user came from (so the list is where it was)
    if (a.matches("[data-folder-back]") && from && from.folder === (u.searchParams.get("folder") || "") && from.links === state.links) { history.back(); return; }
    go(u.href);
  });
  window.addEventListener("popstate", (e) => {
    if (shownUrl() === shown) return;
    const s = e.state || {};
    go(location.href, { push: false, y: s.y || 0, rows: s.rows || 0, dirs: s.dirs || 0 });
  });

  // ─── Folder tree ───────────────────────────────────────────────────────────
  // One place in the tree has the focus (roving tabindex): arrow keys, Home and End move it, → opens and
  // ← closes a folder, Space ticks, Enter shows it at the right, letters jump to a name.
  const items = () => [...tree.querySelectorAll('[role="treeitem"]')].filter((li) => !li.parentElement.closest('[aria-expanded="false"]'));
  function setStop(li) {
    tree.querySelectorAll('[role="treeitem"][tabindex="0"]').forEach((x) => { if (x !== li) x.tabIndex = -1; });
    if (li) li.tabIndex = 0;
  }
  function focusItem(li) {
    if (!li) return;
    setStop(li);
    li.focus({ preventScroll: true });
    (li.querySelector(".ft-row") || li).scrollIntoView({ block: "nearest" });
  }
  const itemOf = (path) => tree.querySelector(`.ft-item[data-path="${CSS.escape(path)}"]`);
  // The nearest folder on the way to this one that is in the tree and visible
  function visibleItem(path) {
    for (; path; path = above(path)) {
      const li = itemOf(path);
      if (li && !li.parentElement.closest('[aria-expanded="false"]')) return li;
    }
    return tree.querySelector('[role="treeitem"]');
  }
  function markCurrent(folder) {
    tree.querySelectorAll('[aria-current="true"]').forEach((li) => li.removeAttribute("aria-current"));
    const li = folder && itemOf(folder);
    if (li) li.setAttribute("aria-current", "true");
  }
  function inPane(li) {                         // scroll the pane (not the page) to it
    const box = tree.closest(".folder-pane, .sp-body"), row = li && li.querySelector(".ft-row");
    if (!box || !row || !box.clientHeight) return;
    const r = row.getBoundingClientRect(), b = box.getBoundingClientRect();
    if (r.top < b.top + 48) box.scrollTop += r.top - b.top - 48; else if (r.bottom > b.bottom - 8) box.scrollTop += r.bottom - b.bottom + 48;
  }
  function showTree(html) {
    if (html !== undefined && html !== lastHtml.tree) {
      const focus = tree.contains(document.activeElement) ? document.activeElement.closest('[role="treeitem"]') : null;
      const path = focus && focus.dataset.path, box = tree.closest(".folder-pane, .sp-body"), top = box ? box.scrollTop : 0;
      tree.innerHTML = lastHtml.tree = html;
      if (box) box.scrollTop = top;
      if (focus) { const li = visibleItem(path || state.folder); setStop(li); if (li) li.focus({ preventScroll: true }); }
    }
    markCurrent(state.folder);
    if (!tree.contains(document.activeElement)) setStop(visibleItem(state.folder));
    inPane(itemOf(state.folder));
    paint(tree);
  }
  async function toggleFolder(li, open) {
    if (!li.hasAttribute("aria-expanded") || (li.getAttribute("aria-expanded") === "true") === open) return;
    li.setAttribute("aria-expanded", String(open));
    let sub = li.querySelector(":scope > .fold");
    if (!open) {
      if (sub && sub.contains(document.activeElement)) focusItem(li);
      if (sub) window.Rows.fold(sub, false);
      delete lastHtml.tree;
      return;
    }
    delete lastHtml.tree;                       // the tree differs from what the server sent
    if (!sub) {
      li.classList.add("busy");
      const level = await loadLevel(`${urls.treeUrl}?${new URLSearchParams(state.links)}&path=${encodeURIComponent(li.dataset.path)}`);
      li.classList.remove("busy");
      if (!li.isConnected || li.querySelector(":scope > .fold")) return;
      sub = make("div", "fold");
      sub.setAttribute("role", "none");
      sub.innerHTML = level;
      li.append(sub);
      paint(sub);
      if (li.getAttribute("aria-expanded") !== "true") return;   // closed again meanwhile
    }
    window.Rows.fold(sub, true);
  }
  async function loadLevel(url) {
    try {
      const r = await ask(url);
      if (r.ok || r.status === 404) return r.text;
    } catch (e) { if (!(e instanceof NoConnection)) throw e; }
    return `<ul class="ft-level" role="group" data-first="0"><li class="ft-more" role="treeitem" tabindex="-1"><button type="button" tabindex="-1" class="secondary" data-tree-more="${url.replace(/&/g, "&amp;").replace(/"/g, "&quot;")}" data-where="all">Couldn't load. Try again</button></li></ul>`;
  }
  // "Show more folders" (after or before the ones shown)
  async function moreFolders(btn) {
    if (btn.disabled) return;
    btn.disabled = true;
    const li = btn.closest("li"), had = li === document.activeElement || li.contains(document.activeElement);
    const tpl = document.createElement("template"), where = btn.dataset.where, list = li.parentElement;
    tpl.innerHTML = await loadLevel(btn.dataset.treeMore);
    if (!li.isConnected) return;
    const level = tpl.content.querySelector(".ft-level");
    if (!level) { li.textContent = "This folder isn't in the list any more."; return; }
    const added = [...level.children].filter((x) => where === "all" || !x.querySelector("[data-tree-more]") || x.querySelector(`[data-where="${where}"]`) || x.querySelector('[data-where="all"]'));
    if (where !== "after") list.dataset.first = level.dataset.first;
    li.replaceWith(...added);
    delete lastHtml.tree;
    paint(list);
    if (had) focusItem(where === "before" ? added[added.length - 1] : added[0]);
  }
  tree.addEventListener("click", (e) => {
    const li = e.target.closest('[role="treeitem"]');
    if (!li) return;
    setStop(li);
    const more = e.target.closest("[data-tree-more]");
    if (more) moreFolders(more);
    else if (e.target.closest("[data-tree-toggle]")) { li.focus({ preventScroll: true }); toggleFolder(li, li.getAttribute("aria-expanded") !== "true"); }
  });
  let typed = "", typedAt = 0;
  tree.addEventListener("keydown", (e) => {
    const li = e.target.closest('[role="treeitem"]');
    if (!li || e.ctrlKey || e.metaKey || e.altKey) return;
    const all = items(), i = all.indexOf(li), open = li.getAttribute("aria-expanded");
    const more = li.querySelector(":scope > [data-tree-more]");
    const act = {
      ArrowDown: () => focusItem(all[i + 1]),
      ArrowUp: () => focusItem(all[i - 1]),
      Home: () => focusItem(all[0]),
      End: () => focusItem(all[all.length - 1]),
      ArrowRight: () => { if (open === "false") toggleFolder(li, true); else if (open === "true") focusItem(li.querySelector('[role="treeitem"]')); },
      ArrowLeft: () => { if (open === "true") toggleFolder(li, false); else focusItem(li.parentElement.closest('[role="treeitem"]')); },
      " ": () => { if (more) moreFolders(more); else li.querySelector(".ft-row > input").click(); },
      Enter: () => { if (more) moreFolders(more); else li.querySelector(".ft-name").click(); },
    }[e.key];
    if (act) { e.preventDefault(); act(); setStopFrom(li); return; }
    if (e.key.length !== 1 || e.shiftKey && !/\S/.test(e.key)) return;
    if (Date.now() - typedAt > 700) typed = "";
    typed += e.key.toLowerCase();
    typedAt = Date.now();
    const from = typed.length > 1 ? i : i + 1;
    focusItem([...all.slice(from), ...all.slice(0, from)].find((x) => x.dataset.path && x.querySelector(".ft-name").textContent.trim().toLowerCase().startsWith(typed)));
  });
  // Space and Enter click what is inside the row: the focus stays on the row
  const setStopFrom = (li) => { if (li.isConnected && document.activeElement !== li && li.querySelector(".ft-row") && li.querySelector(".ft-row").contains(document.activeElement)) li.focus({ preventScroll: true }); };

  // ─── Folder pane: width, hidden, drawer ────────────────────────────────────
  const split = $("[data-pane-split]"), showBtn = $("[data-pane-show]"), paneDrawer = $("#folder-drawer"), filterDrawer = $("#filter-drawer");
  const NORMAL = 284, LEAST = 200;
  const most = () => Math.max(LEAST, Math.min(600, Math.round(panes.clientWidth / 2)));
  const width = () => Math.round($("[data-folder-pane]").getBoundingClientRect().width);
  function setWidth(w, keep) {
    if (w === null) { panes.style.removeProperty("--pane-w"); store.set("files:pane-width", null); } else {
      w = Math.round(Math.min(most(), Math.max(LEAST, w)));
      panes.style.setProperty("--pane-w", `${w}px`);
      if (keep) store.set("files:pane-width", String(w));
    }
    tellWidth();
  }
  function tellWidth() {
    split.setAttribute("aria-valuemin", LEAST);
    split.setAttribute("aria-valuemax", most());
    split.setAttribute("aria-valuenow", Math.min(most(), Math.max(LEAST, width() || NORMAL)));
    split.setAttribute("aria-valuetext", `${width()} pixels`);
  }
  split.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    split.focus({ preventScroll: true });
    split.setPointerCapture(e.pointerId);
    document.documentElement.classList.add("col-resizing");
    const x0 = e.clientX, w0 = width();
    const move = (ev) => setWidth(w0 + ev.clientX - x0, false);
    const up = (ev) => {
      split.removeEventListener("pointermove", move);
      ["pointerup", "pointercancel"].forEach((t) => split.removeEventListener(t, up));
      document.documentElement.classList.remove("col-resizing");
      if (Math.abs(ev.clientX - x0) > 2) setWidth(width(), true);
    };
    split.addEventListener("pointermove", move);
    ["pointerup", "pointercancel"].forEach((t) => split.addEventListener(t, up));
  });
  split.addEventListener("dblclick", () => setWidth(null));
  split.addEventListener("keydown", (e) => {
    const step = e.shiftKey ? 64 : 16;
    const w = { ArrowLeft: width() - step, ArrowRight: width() + step, Home: LEAST, End: most() }[e.key];
    if (w === undefined) return;
    e.preventDefault();
    setWidth(w, true);
  });

  const paneShown = () => !panes.classList.contains("no-pane");
  function showPane(on) {
    panes.classList.add("pane-moving");
    panes.getBoundingClientRect();
    panes.classList.toggle("no-pane", !on);
    setTimeout(() => panes.classList.remove("pane-moving"), window.Motion.ms("--dur-fold") + 30);
    store.set("files:pane", on ? null : "hidden");
    syncButtons();
    if (on) { inPane(itemOf(state.folder)); visibleItem(state.folder).focus({ preventScroll: true }); } else showBtn.focus({ preventScroll: true });
  }
  showBtn.addEventListener("click", () => {
    if (!SMALL.matches) { showPane(true); return; }
    window.SidePanel.open(paneDrawer, { focus: visibleItem(state.folder) });
    inPane(itemOf(state.folder));
  });
  $("[data-pane-hide]").addEventListener("click", () => showPane(false));

  // ─── Filters ───────────────────────────────────────────────────────────────
  // Wide screens: a panel above the list, every click applies. Phones: a sheet, "Show files" applies all
  const fold = $("[data-filter-fold]");
  const filtersOpen = () => (PHONE.matches ? filterDrawer.open : fold.classList.contains("open"));
  function syncButtons() {
    document.querySelectorAll("[data-filter-toggle]").forEach((b) => b.setAttribute("aria-expanded", String(filtersOpen())));
    const keep = $("[data-filter-keep]");
    if (keep) keep.setAttribute("aria-pressed", String(store.get("files:filters") === "shown"));
    fold.inert = !PHONE.matches && !filtersOpen();
    showBtn.setAttribute("aria-expanded", String(SMALL.matches ? paneDrawer.open : paneShown()));
    tellWidth();
  }
  function openFilters(on) {
    if (PHONE.matches) { if (on) window.SidePanel.open(filterDrawer); else window.SidePanel.close(filterDrawer); }
    else window.Rows.fold(fold, on);
    syncButtons();
  }
  document.addEventListener("click", (e) => {
    const b = e.target.closest && e.target.closest("[data-filter-toggle]");
    if (!b) return;
    const inList = content.contains(b);         // "Change the filters" where nothing matches
    openFilters(inList || !filtersOpen());
    if (inList && !PHONE.matches) { filterForm.querySelector("input:checked, input:not([type=hidden])").focus({ preventScroll: true }); fold.scrollIntoView({ block: "nearest" }); }
  });
  filterDrawer.addEventListener("close", () => { showFilters(); syncButtons(); });      // closed without "Show files": the choices of the list
  paneDrawer.addEventListener("close", syncButtons);

  // The form's content for the shown address; the focused field keeps the focus
  function showFilters() {
    if (lastHtml.filters === undefined) lastHtml.filters = filterForm.innerHTML;
    const active = filterForm.contains(document.activeElement) ? document.activeElement : null;
    const sel = active && (active.name ? `[name="${CSS.escape(active.name)}"]${active.type === "date" ? "" : `[value="${CSS.escape(active.value)}"]`}` : active.matches("[data-filter-keep]") ? "[data-filter-keep]" : null);
    filterForm.classList.remove("fp-pending");
    filterForm.innerHTML = lastHtml.filters;
    setupRange();
    syncButtons();
    const again = sel && filterForm.querySelector(sel);
    if (again) again.focus({ preventScroll: true });
  }
  // The date pickers: no future dates, "from" never after "to"; a click anywhere in a field opens its picker
  function setupRange() {
    const [from, to] = filterForm.querySelectorAll('input[type="date"]');
    const now = new Date();
    const today = new Date(now.getTime() - now.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
    const limits = () => { to.min = from.value; from.max = to.value || today; to.max = today; };
    [from, to].forEach((input) => {
      input.addEventListener("change", limits);
      input.addEventListener("click", () => { try { input.showPicker(); } catch (e) { /* already open or unsupported */ } });
    });
    limits();
  }
  filterForm.addEventListener("click", (e) => {
    if (e.target.closest("[data-filter-close]")) { openFilters(false); $(".files-tools [data-filter-toggle]").focus({ preventScroll: true }); }
    else if (e.target.closest("[data-filter-keep]")) { store.set("files:filters", store.get("files:filters") === "shown" ? null : "shown"); syncButtons(); }
  });
  filterForm.addEventListener("change", (e) => {
    const t = e.target, range = filterForm.querySelector("[data-date-range]");
    if (t.name === "added") range.hidden = t.value !== "custom";
    if (PHONE.matches || t.type === "search") return;
    if (t.type === "date" || (t.name === "added" && t.value === "custom")) {
      // a custom range applies once both dates are set, or with "Show files" for an open end
      const dates = [...range.querySelectorAll('input[type="date"]')];
      if (dates.every((i) => i.value)) filterForm.requestSubmit();
      else { filterForm.classList.add("fp-pending"); if (t.name === "added") dates[0].focus(); }
      return;
    }
    filterForm.requestSubmit();
  });
  // Leave empty fields out of the address, and the dates unless the custom range is chosen
  filterForm.addEventListener("formdata", (e) => {
    const data = e.formData, custom = data.get("added") === "custom";
    ["q", "added", "from", "to"].forEach((name) => {
      if (!data.get(name) || !data.get(name).trim() || (!custom && (name === "from" || name === "to"))) data.delete(name);
    });
  });
  let searchTimer = null, searching = false;    // searching: this search has its history entry already
  const formAddress = () => `${filterForm.action}?${new URLSearchParams(new FormData(filterForm))}`;
  filterForm.addEventListener("submit", (e) => {
    e.preventDefault();
    clearTimeout(searchTimer);
    searching = false;
    const href = formAddress();
    if (filterDrawer.open) window.SidePanel.close(filterDrawer);
    go(href);
  });
  search.addEventListener("input", () => {
    clearTimeout(searchTimer);
    searchTimer = setTimeout(() => {
      if (search.value.trim() === (state.filters.q || "")) return;
      go(formAddress(), { push: !searching, replace: searching });
      searching = true;
    }, 300);
  });
  search.addEventListener("blur", () => { searching = false; });
  $("[data-sub-toggle]").addEventListener("change", (e) => {
    const u = new URL(address(state.folder), location.href);
    u.searchParams.set("sub", e.target.checked ? "1" : "0");
    go(u.href);
  });

  // ─── The list ──────────────────────────────────────────────────────────────
  content.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-more], [data-more-dirs], [data-scan-path], [data-cancel-replace]");
    if (!btn) {
      const cell = e.target.closest("td.name");  // phones: a tap on the name shows duration, date added and ↻
      if (cell && PHONE.matches) cell.parentElement.classList.toggle("expanded");
      return;
    }
    if (btn.disabled) return;
    btn.disabled = true;
    try {
      if (btn.dataset.more) await moreRows(btn);
      else if (btn.dataset.moreDirs) await moreRowsOfFolders(btn);
      else if (btn.dataset.cancelReplace) await cancelReplace(btn);
      else await scanPath(btn);
    } catch (err) {
      failed(err);
    } finally {
      btn.disabled = false;
    }
  });
  async function moreRows(btn) {
    const r = await ask(btn.dataset.more), rows = content.querySelector("[data-file-rows]");
    if (!btn.isConnected) return;
    if (!r.ok) { say(`That didn't work (error ${r.status}). Reload the page and try again.`, "error"); return; }
    const at = rows.children.length, focused = document.activeElement === btn;
    window.Rows.show(rows, r.text, { append: true, plain: true, prepare: (part) => paint(part) });
    const next = r.headers.get("X-Next"), label = btn.querySelector("[data-more-label]");
    if (next) {
      btn.dataset.more = next;
      label.textContent = label.textContent.replace(/^\(\S+/, "(" + num(rows.children.length));
    } else {
      btn.remove();
      const box = focused && rows.children[at] && rows.children[at].querySelector("input:not(:disabled), button");
      if (box) box.focus({ preventScroll: true });
    }
    remember();
  }
  async function moreRowsOfFolders(btn) {
    const r = await ask(btn.dataset.moreDirs), li = btn.closest("li");
    if (!li.isConnected) return;
    if (!r.ok) { say(`That didn't work (error ${r.status}). Reload the page and try again.`, "error"); return; }
    const tpl = document.createElement("template"), focused = li.contains(document.activeElement);
    tpl.innerHTML = r.text;
    const added = [...tpl.content.children];
    li.replaceWith(...added);
    paint(content);
    if (focused && added[0]) added[0].querySelector("a").focus({ preventScroll: true });
    remember();
  }
  // ↻: read one file or folder again with ffprobe
  async function scanPath(btn) {
    const n = Number(btn.dataset.files || 1);
    if (n > 300 && !confirm(`Re-read all ${files(n)} of this folder with ffprobe? This takes about ${Math.ceil(n * 0.035 / 60)} min or more.`)) return;
    btn.classList.add("busy");
    say("Scanning …", "busy");
    try {
      const r = await ask(urls.scanUrl, new URLSearchParams({ csrf, path: btn.value }), "json"), a = r.json || {};
      if (!r.ok || a.error) { say(a.error || `The scan didn't start (error ${r.status}). Reload the page and try again.`, "error"); return; }
      say(a.message, "ok");
      if (a.done) await refresh();
    } finally {
      btn.classList.remove("busy");
    }
  }
  async function cancelReplace(btn) {
    const a = (await ask(urls.cancelUrl, new URLSearchParams({ csrf, id: btn.dataset.cancelReplace, json: "1" }), "json")).json;
    if (!a) { say("The replace could not be cancelled. Reload the page and try again.", "error"); return; }
    say(a.message, a.ok ? "ok" : "error");
    if (window.ReplaceProgress) window.ReplaceProgress.kick();
    await refresh();
  }
  // "Replace…" in a row (static/replacepanel.js) and "Delete encode" (static/deleteencode.js). The rows of
  // files being replaced follow the progress bar (static/replaceprogress.js) once a file was moved, failed …
  window.ReplacePanel.attach(content, { say, done: refresh });
  document.addEventListener("replaceprogress", (e) => { if (e.detail.moved) refresh(); });
  window.onEncodeDeleted = (res) => { say(res.message, res.kind); refresh(); };

  // ─── Start ─────────────────────────────────────────────────────────────────
  // Where the folder pane and the filter form are at this width
  function placeParts() {
    if (paneDrawer.open && !SMALL.matches) window.SidePanel.close(paneDrawer);
    if (filterDrawer.open && !PHONE.matches) window.SidePanel.close(filterDrawer);
    const put = (el, box) => { if (el.parentElement !== box) box.append(el); };
    put($("[data-pane-inner]"), SMALL.matches ? paneDrawer.querySelector(".sp-body") : $("[data-folder-pane]"));
    put(filterForm, PHONE.matches ? filterDrawer.querySelector(".sp-body") : $("#filter-panel"));
    syncButtons();
  }
  [PHONE, SMALL].forEach((m) => m.addEventListener("change", () => { placeParts(); renderBar(); }));
  window.addEventListener("resize", tellWidth);
  paneDrawer.classList.add("from-left");
  lastHtml.filters = filterForm.innerHTML;
  setupRange();
  placeParts();
  renderTitle();
  try {
    const kept = JSON.parse(sessionStorage.getItem("files:picked") || "null");
    if (kept) { kept.keys.forEach((k) => picked.keys.add(k)); kept.folders.forEach((f) => picked.folders.add(f)); }
  } catch (e) { /* nothing kept */ }
  try { Object.keys(sessionStorage).filter((k) => k.startsWith("files-folder:")).forEach((k) => sessionStorage.removeItem(k)); } catch (e) { /* folders kept by version 4.13 and older: they could take all the room */ }
  showTree();
  changed();
  const was = history.state || {};
  history.replaceState({ ...was, files: 1 }, "");
  if (was.y && (was.rows > rowsShown() || was.dirs > dirsShown())) go(location.href, { push: false, y: was.y, rows: was.rows, dirs: was.dirs });
  else if (was.y) window.scrollTo({ top: was.y, behavior: "instant" });
  document.documentElement.dataset.filesReady = "1";
})();
