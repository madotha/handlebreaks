// Status page. Every few seconds a small JSON snapshot (/status/live) updates the block of the
// running encode, the tab counts and the scan. The list of the open tab (Queue, Awaiting review,
// History, Kept originals; it can be long) is only fetched again when it changed: another file is
// encoded, the tab's count or the queue's order changed, or after an action here.
//
// A fetched list is compared with the rows on the page by their data-id: rows that are still there
// stay the same elements (so focus, ticks and open menus survive) and only changed cells are
// replaced; rows that moved glide, new ones appear and gone ones leave (static/motion.js).
//
// Buttons work in place: every form[data-json] is sent in the background and answered by a message
// (webui.answer()); without this script they are ordinary forms.
//
// The tabs switch in place: the tab's section ([data-status-tab]) of the chosen page is
// fetched and swapped in, the address follows (Back and reload work as before). Other tabs
// are fetched ahead while the page is idle and when a tab is pointed at, and kept for a
// short time, so a switch usually shows at once; a kept copy's list is reloaded right after.
(function () {
  const script = document.currentScript;
  const liveUrl = script.dataset.liveUrl, queueUrl = script.dataset.queueUrl, moveUrl = script.dataset.moveUrl;
  const keysUrl = script.dataset.keysUrl;
  const PAGE = 100;                             // rows per page (webui.QUEUE_PAGE)
  const SMALL = window.matchMedia("(max-width: 1119px)");   // selection bar and More menu (style.css)
  const $ = (sel) => document.querySelector(sel);
  const panel = $("[data-current-panel]");
  const liveBox = $("[data-live]");
  let currentKey = panel.dataset.currentKey;
  let running = false, again = false;          // again: a forced refresh came in while one was running
  let T = null;                                 // the open tab (initTab)

  function setText(el, value) {
    if (typeof el === "string") el = $(el);
    if (el && el.textContent !== String(value)) el.textContent = value;
  }
  const plural = (n, one, many) => (n === 1 ? one : many);

  // ─── Requests ──────────────────────────────────────────────────────────────
  // Leaving the page cancels running requests (session.js pollFetch; WebKit: "Load failed"). That and a server that can't
  // be reached are the only failures handled here (NoConnection); everything else is a real error.
  class NoConnection extends Error {}
  let leaving = false, failed = 0;
  const leave = () => { leaving = true; setTimeout(() => { leaving = false; }, 5000); };   // (the user may stay after all)
  window.addEventListener("beforeunload", leave);
  window.addEventListener("pagehide", leave);
  window.addEventListener("pageshow", () => { leaving = false; });
  function connection(ok) {                     // one lost request is normal, e.g. on a phone waking up
    failed = ok ? 0 : failed + (leaving ? 0 : 1);
    $("[data-live-lost]").hidden = failed < 2;
  }
  // {ok, status, headers, text}; throws NoConnection
  async function request(url, options) {
    try {
      const r = await (options && options.method ? fetch : window.pollFetch)(url, options);
      const text = await r.text();
      connection(true);
      return { ok: r.ok, status: r.status, redirected: r.redirected, headers: r.headers, text };
    } catch (e) {
      connection(false);
      throw new NoConnection(e.message);
    }
  }
  // For work in the background: a lost connection is shown next to "Live updates", not an error
  const quietly = (promise) => promise.catch((e) => { if (!(e instanceof NoConnection)) throw e; });

  // A button's request: {ok, kind, message}
  async function post(url, body) {
    body.set("json", "1");
    let r;
    try {
      r = await request(url, { method: "POST", body, headers: { Accept: "application/json" } });
    } catch (e) {
      if (!(e instanceof NoConnection)) throw e;
      return { ok: false, kind: "error", message: leaving ? "" : "Couldn't reach the server. Try again." };
    }
    try { return JSON.parse(r.text); } catch (e) {
      return { ok: false, kind: "error", message: `That didn't work (error ${r.status}). Reload the page and try again.` };
    }
  }

  // ─── Messages ──────────────────────────────────────────────────────────────
  const msg = $("[data-replace-msg]");
  let sayTimer = null;
  function say(text, kind) {
    clearTimeout(sayTimer);
    msg.hidden = !text;
    msg.className = `scan-msg page-msg ${kind || "ok"}`;
    if (!text) return;
    const close = document.createElement("button");
    close.type = "button";
    close.className = "icon-btn";
    close.setAttribute("aria-label", "Close");
    close.innerHTML = '<svg class="i" aria-hidden="true"><use href="#i-close"/></svg>';
    close.addEventListener("click", () => { msg.hidden = true; });
    const span = document.createElement("span");
    span.textContent = text;
    msg.replaceChildren(span, close);
    if (!kind || kind === "ok") sayTimer = setTimeout(() => { msg.hidden = true; }, 8000);   // others stay until closed
  }

  // Permanent deletes (Kept originals tab) ask first: how many files and how much space
  const gb = (n) => {                              // the same units as the size filter of the pages
    for (const unit of ["B", "KB", "MB", "GB"]) { if (n < 1024) return unit === "B" ? `${n} B` : `${n.toFixed(1)} ${unit}`; n /= 1024; }
    return `${n.toFixed(2)} TB`;
  };

  // ─── Rows ──────────────────────────────────────────────────────────────────
  // [id, row] of the rows; a repeated data-id (never expected) gets a number
  function withIds(trs) {
    const seen = new Map();
    return [...trs].map((tr) => {
      const id = tr.dataset.id, n = (seen.get(id) || 0) + 1;
      seen.set(id, n);
      return [n > 1 ? `${id}#${n}` : id, tr];
    });
  }
  const boxIn = (el) => el.querySelector('input[type=checkbox][name="key"]');

  // Take over what changed in a row, cell by cell, so the row and its other cells stay
  function updateRow(old, fresh) {
    for (const a of ["class", "data-key", "data-waiting", "data-blocked"]) {
      if (fresh.hasAttribute(a)) old.setAttribute(a, fresh.getAttribute(a)); else old.removeAttribute(a);
    }
    const cells = [...fresh.cells];
    if (cells.length !== old.cells.length) { old.replaceChildren(...cells); return; }
    cells.forEach((cell, i) => {
      const was = old.cells[i];
      if (was.tagName === "TD" && was.colSpan > 1) cell.colSpan = was.colSpan;
      if (was.isEqualNode(cell)) return;
      const a = boxIn(was), b = boxIn(cell);
      if (a && b) b.checked = a.checked;
      was.replaceWith(cell);
    });
  }

  // How to find a focused control again, in its row or the one that took its place
  const CONTROLS = ['[data-move="up"]', '[data-move="down"]', "[data-remove]", "[data-row-menu]", 'input[name="key"][type=checkbox]',
    "[data-replace]", "[data-delete-encode]", "button", "a"];
  const controlOf = (el) => CONTROLS.find((c) => el.matches(c)) || null;
  const usable = (el) => el && !el.disabled && el.offsetParent !== null;

  // Everything that belongs to one tab's section; called again for every section swapped in.
  // Listeners sit on elements inside the section, so they go with it.
  function initTab(section) {
    const q = (sel) => section.querySelector(sel);
    const rows = q("[data-queue-rows]");
    const filterForm = q("[data-queue-filter]");
    const filter = q("select[name=state]");             // only in the Queue and History tabs
    const search = q("[data-queue-search]");
    const view = filterForm.dataset.view;
    const tabCount = q(`.view-tabs [data-count="${view}"]`);   // count of the open tab as rendered: a change
    const t = { section, view, viewCount: tabCount ? Number(tabCount.textContent.replace(/\D/g, "")) : null };
    const currentTab = q(".view-tabs [aria-current]");        // narrow screens: the tab strip scrolls, so show the open tab
    if (currentTab) currentTab.parentElement.scrollLeft = Math.max(0, currentTab.offsetLeft + currentTab.offsetWidth - currentTab.parentElement.clientWidth);
    const boxes = () => [...rows.querySelectorAll('input[type=checkbox][name="key"]')];
    const entryCount = () => rows.querySelectorAll("tr:not(.run-divider)").length;
    const listParams = () => ({ view, state: filter ? filter.value : "", q: search.value.trim() });

    // The divider "Next run" spans the columns that are shown
    function fitDivider() {
      const cell = rows.querySelector(".run-divider > td");
      if (cell) cell.colSpan = [...section.querySelectorAll("thead th")].filter((th) => getComputedStyle(th).display !== "none").length || 1;
    }

    // Run change() while the first row in view that stays keeps its place on the screen, so rows that
    // leave or arrive above it don't shift what is being read (style.css turns the browser's own way off)
    function keepPlace(change, others) {
      const inView = rows.getBoundingClientRect().top < 0
        ? [...rows.children].find((tr) => !others.has(tr) && tr.getBoundingClientRect().top >= 0) : null;
      const top = inView ? inView.getBoundingClientRect().top : 0;
      change();
      if (inView) window.scrollBy({ top: inView.getBoundingClientRect().top - top, behavior: "instant" });
    }

    // Show the rows of this HTML instead of the present ones. moved: keys the user just moved
    function showRows(html, { append = false, moved = [], plain = false } = {}) {
      const tpl = document.createElement("template");
      tpl.innerHTML = html;
      if (window.localizeTimes) window.localizeTimes(tpl.content);
      const fresh = withIds(tpl.content.querySelectorAll("tr")), have = new Map(withIds(rows.children));
      const want = new Set(fresh.map(([id]) => id));
      const gone = append ? [] : [...have].filter(([id]) => !want.has(id)).map(([, tr]) => tr);
      if (!append && !gone.length && fresh.length === have.size && fresh.every(([id, tr], i) => {
        const old = rows.children[i];             // nothing changed (apart from the divider's width)
        return have.get(id) === old && (old.isEqualNode(tr) || old.classList.contains("run-divider"));
      })) return;

      const focused = rows.contains(document.activeElement) ? document.activeElement : null;
      const focusRow = focused && focused.closest("tr"), focusAt = focusRow ? [...rows.children].indexOf(focusRow) : 0;
      const control = focused && controlOf(focused);
      const movedRows = [...rows.children].filter((tr) => moved.includes(tr.dataset.key));

      const change = () => keepPlace(() => {
        gone.forEach((tr) => tr.remove());
        let at = append ? null : rows.firstElementChild;
        fresh.forEach(([id, tr]) => {
          const old = have.get(id);
          if (old) updateRow(old, tr);
          if (append) { if (!old) rows.append(tr); return; }
          const el = old || tr;
          if (el === at) at = at.nextElementSibling; else rows.insertBefore(el, at);
        });
        fitDivider();
      }, new Set([...gone, ...movedRows]));
      if (plain) change(); else window.Motion.move(rows, change, { leaving: gone, moved: movedRows });

      if (focused && document.activeElement !== focused) {      // moving an element drops its focus
        let el = usable(focused) && focused.isConnected ? focused : control && focusRow.isConnected ? focusRow.querySelector(control) : null;
        for (let i = Math.min(focusAt, rows.children.length - 1); !usable(el) && control && i >= 0; i--) el = rows.children[i].querySelector(control);
        if (!usable(el)) el = currentTab;
        if (el) el.focus({ preventScroll: true });
      }
      if (focusRow && focusRow.isConnected && movedRows.includes(focusRow)) focusRow.scrollIntoView({ block: "nearest", behavior: "instant" });
    }

    // Requests for the list run one after the other; a changed filter makes the ones before it void
    let asked = 0, line = Promise.resolve(), drag = null;
    function reload(options = {}) {
      const mine = asked;
      const job = line.then(() => fetchRows(options, mine));
      line = job.catch(() => {});
      return job;
    }
    async function fetchRows({ append, moved, plain }, mine) {
      if (drag) await drag.over;                  // the rows stay put under a dragged one
      if (mine !== asked || !section.isConnected) return;
      const open = Math.max(PAGE, Math.ceil(entryCount() / PAGE) * PAGE);    // as many rows as are open now
      const params = { ...listParams(), offset: append ? entryCount() : 0, limit: append || plain ? PAGE : open };
      if (filterForm.dataset.sort) { params.sort = filterForm.dataset.sort; params.dir = filterForm.dataset.dir; }   // keep the column sort
      const r = await request(`${queueUrl}?${new URLSearchParams(params)}`);
      if (drag) await drag.over;
      if (!r.ok || mine !== asked || !section.isConnected) return;
      showRows(r.text, { append, moved, plain });
      shownTotal = Number(r.headers.get("X-Shown-Total") || 0);
      setText(q("[data-view-summary]"), decodeURIComponent(r.headers.get("X-Summary") || ""));
      q("[data-summary-line]").hidden = !r.headers.get("X-Summary");
      const empty = q("[data-queue-empty]");
      empty.hidden = rows.children.length > 0;
      setText(empty, params.q || params.state ? "No entry matches." : empty.dataset.empty);
      q("[data-queue-shown]").hidden = !r.headers.get("X-Next");      // "Show more", "Showing 100 of 250"
      setText(q("[data-shown]"), entryCount().toLocaleString());
      setText(q("[data-queue-shown] [data-total]"), shownTotal.toLocaleString());
      if (matching && !append && !plain) await refreshMatching();
      boxes().forEach((c) => { if (hiddenKeys.delete(c.value)) c.checked = true; });
      updateSelection();
      if (plain) window.Motion.swap(q("[data-list]"));
    }
    t.reload = reload;
    q("[data-queue-more]").addEventListener("click", () => quietly(reload({ append: true })));

    // ── Selection ──
    // Ticked rows, plus hiddenKeys: entries chosen with "Select all N matching" that have no row yet
    // (sent as hidden inputs). matching: every entry of the list, with its filter and search, is chosen.
    const bulkForm = q("#bulk"), selBar = q("[data-bulk-sel]");
    const hiddenKeys = new Set();
    let matching = false, sizes = null, shownTotal = Number(rows.dataset.total || 0);
    const matchBox = q("[data-select-matching]"), matchInputs = q("[data-matching-keys]");
    const force = q("[data-force]");
    const selObs = new ResizeObserver(() => {             // toasts sit above the floating bar (--sel-h)
      document.documentElement.style.setProperty("--sel-h", `${selBar.getBoundingClientRect().height}px`);
    });
    selObs.observe(selBar);
    // Below 1120 px: the list's filter, sorting and buttons are in the More menu (closed by the page's listeners)
    t.moreBtn = q("[data-more-toggle]");
    t.moreMenu = q("[data-more-menu]");
    t.setMore = (open) => { t.moreMenu.classList.toggle("open", open); t.moreBtn.setAttribute("aria-expanded", String(open)); };
    t.moreBtn.addEventListener("click", () => t.setMore(!t.moreMenu.classList.contains("open")));
    const selectAlls = [...section.querySelectorAll("[data-select-all]")];   // table header, and a separate one on phones
    const needSelection = [...section.querySelectorAll("[data-needs-selection]")];
    needSelection.forEach((b) => { b.dataset.label = b.textContent; });

    const selected = () => [...boxes().filter((c) => c.checked).map((c) => c.value), ...hiddenKeys];
    t.selected = selected;
    window.selectedStatusKeys = selected;
    async function allKeys() {
      const r = await request(`${keysUrl}?${new URLSearchParams(listParams())}`);
      return r.ok ? JSON.parse(r.text) : null;
    }
    async function selectMatching() {
      const j = await allKeys();
      if (!j) return;
      matching = true;
      sizes = j.sizes && new Map(j.keys.map((k, i) => [k, j.sizes[i]]));
      const shown = new Set(boxes().map((c) => { c.checked = true; return c.value; }));
      hiddenKeys.clear();
      j.keys.forEach((k) => { if (!shown.has(k)) hiddenKeys.add(k); });
      updateSelection();
    }
    async function refreshMatching() {                  // the list changed: drop chosen entries that are gone
      const j = await allKeys();
      const now = new Set(j ? j.keys : []);
      if (j) hiddenKeys.forEach((k) => { if (!now.has(k)) hiddenKeys.delete(k); });
    }
    t.clearSelection = () => {
      matching = false;
      hiddenKeys.clear();
      boxes().forEach((c) => { c.checked = false; });
      updateSelection();
    };
    function renderMatching(ticked, all) {
      const button = (text, onClick) => {
        const b = document.createElement("button");
        b.type = "button";
        b.className = "secondary";
        b.textContent = text;
        b.addEventListener("click", onClick);
        return b;
      };
      const offer = !hiddenKeys.size && !matching && ticked && ticked === all && shownTotal > entryCount();
      matchBox.hidden = !matching && !hiddenKeys.size && !offer;
      if (matchBox.hidden) return;
      const n = ticked + hiddenKeys.size;
      if (offer) matchBox.replaceChildren(`All ${ticked.toLocaleString()} entries shown are selected.`,
        button(view === "queue" ? "Select all matching entries" : `Select all ${shownTotal.toLocaleString()} matching`, () => quietly(selectMatching())));
      else matchBox.replaceChildren(matching && ticked === all ? `All ${n.toLocaleString()} matching entries are selected.`
        : `${n.toLocaleString()} entries are selected, ${hiddenKeys.size.toLocaleString()} of them not shown.`, button("Clear selection", t.clearSelection));
    }

    // The buttons for ticked entries: always there on wide screens, below 1120 px a floating bar
    // that comes with the first tick
    function showBar(n) {
      const small = SMALL.matches;
      const M = window.Motion;                          // not loaded yet when the page starts
      selBar.classList.toggle("float-bar", small);
      bulkForm.classList.toggle("has-selection", n > 0);
      if (!M) { selBar.hidden = small && !n; return; }
      if (small && !n) M.hide(selBar); else M.show(selBar);
      if (!small) M.stop(selBar);
    }
    function updateSelection() {
      const all = boxes(), ticked = all.filter((c) => c.checked).length, n = ticked + hiddenKeys.size;
      renderMatching(ticked, all.length);
      matchInputs.replaceChildren(...[...hiddenKeys].map((k) => {
        const input = document.createElement("input");
        input.type = "hidden";
        input.name = "key";
        input.value = k;
        return input;
      }));
      needSelection.forEach((b) => {
        b.disabled = n === 0;
        setText(b, n && !SMALL.matches ? `${b.dataset.label.replace("…", "")} (${n.toLocaleString()})${b.dataset.label.endsWith("…") ? "…" : ""}` : b.dataset.label);
      });
      if (n) setText(q("[data-sel-count]"), `${n.toLocaleString()} selected`);
      if (force) force.hidden = !rows.querySelector("[data-blocked]");
      selectAlls.forEach((s) => {
        s.disabled = !all.length;
        s.checked = ticked > 0 && ticked === all.length;
        s.indeterminate = ticked > 0 && ticked < all.length;
      });
      showBar(n);
    }
    rows.addEventListener("change", (e) => {
      if (e.target.name !== "key") return;
      if (!boxes().every((c) => c.checked)) matching = false;       // (the ones not shown stay chosen)
      updateSelection();
    });
    selectAlls.forEach((selectAll) => selectAll.addEventListener("change", () => {
      if (!selectAll.checked) { t.clearSelection(); return; }
      boxes().forEach((c) => { c.checked = true; });
      updateSelection();
    }));
    SMALL.addEventListener("change", updateSelection);
    document.addEventListener("columnschange", fitDivider);

    // What a "Delete selected…" of kept originals asks
    t.deleteQuestion = () => {
      const keys = selected();
      const known = new Map(boxes().map((c) => [c.value, Number(c.dataset.size || 0)]));
      const bytes = keys.reduce((sum, k) => sum + (known.has(k) ? known.get(k) : (sizes && sizes.get(k)) || 0), 0);
      return `Delete ${keys.length.toLocaleString()} original${plural(keys.length, "", "s")} (${gb(bytes)}) permanently? This cannot be undone.`;
    };

    // ── Order of the queue ──
    // The arrow buttons, "Move to top / bottom" and dragging a row's handle. Ticked rows move together
    // when the row you grab is ticked. Moves are sent one after the other; the list follows after the last.
    const csrf = () => bulkForm.querySelector("input[name=csrf]").value;
    const formBody = (values, keys) => {
      const body = new URLSearchParams({ csrf: csrf(), ...values });
      keys.forEach((k) => body.append("key", k));
      return body;
    };
    let moves = Promise.resolve();
    t.move = (op, keys, target) => {
      const mine = moves = moves.then(async () => {
        const a = await post(moveUrl, formBody({ op, target: target || "" }, keys));
        if (!a.ok) say(a.message, "error");
      });
      return mine.then(() => (mine === moves ? quietly(reload({ moved: keys })) : null));
    };
    async function removeEntry(key) {
      const a = await post(bulkForm.action, formBody({}, [key]));
      say(a.message, a.kind);
      await poll(true);
    }
    const keysOf = (tr) => (boxIn(tr) && boxIn(tr).checked ? selected() : [tr.dataset.key]);
    rows.addEventListener("click", (e) => {
      const b = e.target.closest("[data-move], [data-remove], [data-row-menu]");
      if (!b) return;
      const tr = b.closest("tr");
      if (b.dataset.move) t.move(b.dataset.move, keysOf(tr));
      else if ("remove" in b.dataset) removeEntry(tr.dataset.key);
      else openRowMenu(b, tr);
    });
    t.rowOp = (op, tr) => (op === "remove" ? removeEntry(tr.dataset.key) : t.move(op, keysOf(tr)));

    const clearDrop = () => rows.querySelectorAll(".drop-before, .drop-after, .dragging")
      .forEach((r) => r.classList.remove("drop-before", "drop-after", "dragging"));
    const endDrag = () => { clearDrop(); if (drag) { drag.end(); drag = null; } };
    // Where a drop on this row lands: the key to insert before ("" = the end), or null if
    // that place isn't known (the end of a list with more rows to load)
    function dropTarget(tr, after) {
      if (!after) return tr.dataset.key;
      let next = tr.nextElementSibling;
      while (next && !next.matches("[data-waiting]")) next = next.nextElementSibling;
      if (next) return next.dataset.key;
      return q("[data-queue-shown]").hidden ? "" : null;
    }
    const lowerHalf = (e, tr) => e.clientY > tr.getBoundingClientRect().top + tr.offsetHeight / 2;
    rows.addEventListener("dragstart", (e) => {
      const grip = e.target.closest && e.target.closest("[data-grip]");
      if (!grip) return;
      const tr = grip.closest("tr");
      drag = { keys: keysOf(tr) };
      drag.over = new Promise((done) => { drag.end = done; });      // live updates wait for the drop
      e.dataTransfer.effectAllowed = "move";
      e.dataTransfer.setData("text/plain", drag.keys.join("\n"));
      e.dataTransfer.setDragImage(tr, 12, 12);
      rows.querySelectorAll("tr[data-waiting]").forEach((r) => r.classList.toggle("dragging", drag.keys.includes(r.dataset.key)));
    });
    rows.addEventListener("dragover", (e) => {
      const tr = drag && e.target.closest("tr[data-waiting]");
      if (!tr) return;
      const after = lowerHalf(e, tr), target = dropTarget(tr, after);
      rows.querySelectorAll(".drop-before, .drop-after").forEach((r) => r.classList.remove("drop-before", "drop-after"));
      if (target === null || drag.keys.includes(tr.dataset.key)) return;
      e.preventDefault();
      tr.classList.add(after ? "drop-after" : "drop-before");
    });
    rows.addEventListener("drop", (e) => {
      const tr = drag && e.target.closest("tr[data-waiting]");
      if (!tr) return;
      e.preventDefault();
      const target = dropTarget(tr, lowerHalf(e, tr)), keys = drag.keys;
      endDrag();
      if (target !== null && !keys.includes(tr.dataset.key)) t.move("before", keys, target);
    });
    rows.addEventListener("dragend", endDrag);

    // "Replace all finished…" and "Replace selected…" in the Awaiting review tab (static/bulkreplace.js)
    const replaceAll = q("[data-bulk-replace-all]"), replaceSelected = q("[data-bulk-replace-selected]");
    if (replaceAll) replaceAll.addEventListener("click", () => {
      const all = new FormData();
      all.append("all", "1");
      window.BulkReplace.open(all, bulk);
    });
    if (replaceSelected) replaceSelected.addEventListener("click", () => {
      const picked = new FormData();
      selected().forEach((k) => picked.append("key", k));
      window.BulkReplace.open(picked, bulk);
    });

    // The result filter and the search reload the list; the page address keeps them for reloads,
    // and the column sort links carry them on
    function filtersChanged() {
      const now = listParams();
      asked++;
      t.clearSelection();
      section.querySelectorAll("[data-state]").forEach((i) => { i.value = now.state; });   // "Dismiss" applies to what is shown
      section.querySelectorAll("[data-q]").forEach((i) => { i.value = now.q; });
      const apply = (u) => {
        for (const k of ["state", "q"]) if (now[k]) u.searchParams.set(k, now[k]); else u.searchParams.delete(k);
        return u;
      };
      const url = apply(new URL(location.href));
      history.replaceState(history.state, "", url);
      shownUrl = keyOf(url);
      section.querySelectorAll("a.sort-link, a.sort-chip").forEach((a) => { a.href = apply(new URL(a.href)); });
      q("[data-more-dot]").hidden = !now.state && !filterForm.dataset.sort;
      quietly(reload({ plain: true }));
    }
    if (filter) filter.addEventListener("change", filtersChanged);
    let searchTimer = null;
    search.addEventListener("input", () => { clearTimeout(searchTimer); searchTimer = setTimeout(filtersChanged, 300); });
    filterForm.addEventListener("submit", (e) => { e.preventDefault(); clearTimeout(searchTimer); filtersChanged(); });

    t.destroy = () => {
      selObs.disconnect();
      clearTimeout(searchTimer);
      endDrag();
      SMALL.removeEventListener("change", updateSelection);
      document.removeEventListener("columnschange", fitDivider);
    };
    fitDivider();
    updateSelection();
    bulkForm.dataset.ready = "1";
    return t;
  }

  // ─── Buttons (form[data-json]) ─────────────────────────────────────────────
  const busyForms = new WeakSet();
  document.addEventListener("submit", async (e) => {
    const form = e.target, button = e.submitter;
    if (e.defaultPrevented || !form.matches("form[data-json]")) return;
    e.preventDefault();
    if (busyForms.has(form)) return;
    const question = button && button.hasAttribute("data-confirm-delete") ? T.deleteQuestion()
      : (button && button.dataset.confirm) || form.dataset.confirm;
    if (question && !confirm(question)) return;
    if (form.id === "bulk" && button && button.name === "op") { T.move(button.value, T.selected()); return; }
    const body = new URLSearchParams(new FormData(form));
    if (button && button.name) body.append(button.name, button.value);
    busyForms.add(form);
    try {
      const a = await post(button && button.hasAttribute("formaction") ? button.formAction : form.action, body);
      if (!a.ok || !("quiet" in form.dataset)) say(a.message, a.kind || (a.ok ? "ok" : "error"));
      if (a.ok && form.id === "bulk") T.clearSelection();
      await poll(true);
    } finally {
      busyForms.delete(form);
    }
  });
  // "Delete the encode" (static/deleteencode.js) sends its dialog itself
  window.onEncodeDeleted = (result) => {
    say(result.message, result.kind);
    if (result.ok) T.clearSelection();
    poll(true);
  };

  // The More menu closes on a click outside it, after choosing an action, and with Esc
  document.addEventListener("click", (e) => {
    if (!T || !T.moreMenu.classList.contains("open") || T.moreBtn.contains(e.target)) return;
    if (!T.moreMenu.contains(e.target) || e.target.closest("button")) T.setMore(false);   // outside, or an action was chosen
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && T && T.moreMenu.classList.contains("open")) { T.setMore(false); T.moreBtn.focus(); }
  });

  // The ⋯ of a waiting entry (tablet widths): one menu for all rows, opened by the button's popovertarget
  const rowMenu = $("#row-menu");
  let menuRow = null;
  function openRowMenu(button, tr) {
    menuRow = tr;
    rowMenu.openedBy = button;                   // static/info.js places it there
    const canMove = !!tr.querySelector("[data-move]");
    rowMenu.querySelectorAll("[data-row-op]").forEach((b) => { b.hidden = b.dataset.rowOp !== "remove" && !canMove; });
  }
  rowMenu.addEventListener("click", (e) => {
    const b = e.target.closest("[data-row-op]");
    if (!b) return;
    if (rowMenu.hidePopover) rowMenu.hidePopover(); else rowMenu.classList.remove("open");
    if (menuRow && menuRow.dataset.key) T.rowOp(b.dataset.rowOp, menuRow);
    else say("That entry isn't waiting any more.", "error");
  });

  // ─── The running encode ────────────────────────────────────────────────────
  // Encodes in several steps (2-pass, subtitle scan): one bar per step, same markup as _status_macros.html
  function stepRow(s) {
    const row = document.createElement("div");
    row.className = "now-step " + s.state;
    row.innerHTML = '<span class="step-label"></span><span class="meter"><span></span></span><span class="step-info"></span>';
    return row;
  }
  function renderSteps(cur) {
    const box = $("[data-cur-steps]"), steps = (cur && cur.steps) || [];
    box.hidden = !steps.length;
    $("[data-cur-overall]").hidden = !steps.length;
    const active = steps.find((s) => s.state === "active"), short = $("[data-cur-step-short]");
    short.hidden = !active;
    setText(short, active ? `${cur.step_short} · ${Math.round(active.pct)} % · ` : "");
    if (box.children.length !== steps.length) box.replaceChildren(...steps.map(stepRow));
    steps.forEach((s, i) => {
      const row = box.children[i];
      row.className = "now-step " + s.state;
      setText(row.children[0], s.label);
      row.children[1].firstElementChild.style.width = s.pct + "%";
      setText(row.children[2], s.state === "done" ? "done" + (s.took ? " · " + s.took : "")
        : s.state === "active" ? `${Math.round(s.pct)} %` + (s.eta ? ` · ${etaText(s.eta)} left` : "") : "next");
    });
  }

  // HandBrake's "00h07m12s" as "7 min" or "1 h 5 min" (the eta filter in webui.py does the same)
  function etaText(eta) {
    const m = /^(\d+)h(\d+)m(\d+)s$/.exec(eta || "");
    if (!m) return eta || "–";
    const mins = Math.round((+m[1] * 3600 + +m[2] * 60 + +m[3]) / 60);
    if (mins < 1) return "under 1 min";
    return mins >= 60 ? `${Math.floor(mins / 60)} h ${mins % 60} min` : `${mins} min`;
  }

  // When the encode was paused (epoch seconds): today only the time
  function heldSince(epoch) {
    const d = new Date(epoch * 1000);
    if (d.toDateString() !== new Date().toDateString()) return window.formatLocalTime(d.toISOString());
    return `${String(d.getHours()).padStart(2, "0")}:${String(d.getMinutes()).padStart(2, "0")}`;
  }
  const heldEl = $("[data-held-since]");
  if (heldEl) heldEl.textContent = heldSince(Number(heldEl.dataset.heldSince));

  // Pause / Continue: the button shows what the web UI asked for, the note what the worker did
  function renderHold(cur, s) {
    const want = !!(cur && cur.hold), held = !!(cur && cur.held_since);
    $("[data-hold-form]").hidden = !cur || !!s.stopping || !s.can_hold;
    $("[data-hold-key]").value = cur ? cur.key : "";
    $("[data-hold-value]").value = want ? "0" : "1";
    $(".btn-pause").hidden = want;
    $(".btn-continue").hidden = !want;
    $("[data-held]").hidden = !cur || !!s.stopping || !(want || held);
    const text = $("[data-held-text]");
    if (held && want) {
      const strong = document.createElement("strong");
      strong.textContent = "Paused";
      const rest = ` since ${heldSince(cur.held_since)}. The worker keeps it in memory: Continue goes on where it stopped.`;
      if (text.textContent !== "Paused" + rest) text.replaceChildren(strong, rest);
    } else {
      setText(text, held ? "Continuing…" : want ? "Pausing… the worker holds the encode within a few seconds." : "");
    }
  }

  // Nothing encodes: why, and what to do (the same texts as status.html)
  function renderIdle(s) {
    const n = s.counts.waiting || 0, files = (k) => `${k.toLocaleString()} file${plural(k, "", "s")} wait${plural(k, "s", "")}`;
    const state = s.paused ? "paused" : s.waits && n ? "worker" : n ? "soon" : "empty";
    $("[data-idle]").dataset.idle = state;
    setText("[data-idle-title]", { paused: "The queue is paused", worker: "The worker is waiting", soon: "Starting soon", empty: "Nothing is encoding" }[state]);
    setText("[data-idle-text]", {
      paused: `${s.paused_held.toLocaleString()} stopped file${plural(s.paused_held, "", "s")} wait${plural(s.paused_held, "s", "")} after “Stop all”, and so does anything queued now.`,
      worker: `${files(n)}. The message above says what the worker needs; it goes on by itself.`,
      soon: `${files(n)}. The worker takes them within a minute.`,
      empty: "The queue is empty. Tick files on the Files page and queue them, and the worker starts by itself.",
    }[state]);
    $("[data-resume-form]").hidden = state !== "paused";
    $("[data-idle-files]").hidden = state !== "empty";
  }

  function renderCurrent(s) {
    const cur = s.current, other = (cur ? cur.key : "") !== currentKey;
    const held = !!(cur && cur.held_since);
    panel.dataset.state = !cur ? "idle" : held ? "held" : "run";
    $("[data-current]").hidden = !cur;
    $("[data-idle]").hidden = !!cur;
    $("[data-stop-form]").hidden = !cur || !!s.stopping || !s.can_stop;
    $("[data-no-stop]").hidden = !cur || s.can_stop;
    $("[data-stop-key]").value = cur ? cur.key : "";        // stop exactly the file shown
    renderHold(cur, s);
    $("[data-stopping]").hidden = !cur || !s.stopping;
    if (s.stopping) {
      setText("[data-stopping-text]", s.stopping === "all" ? "Stopping all… the worker ends the encode within a few seconds, then the queue is paused."
        : "Stopping… the worker ends the encode within a few seconds and goes on with the next file.");
    }
    if (cur) {
      setText("[data-cur-label]", s.stopping ? "Stopping" : held ? "Paused" : cur.starting ? "Starting" : "Now encoding");
      setText("[data-cur-i]", cur.i);
      setText("[data-cur-n]", cur.n);
      setText("[data-cur-where]", cur.where);
      setText("[data-cur-name]", cur.file);
      setText("[data-cur-pct]", cur.pct);
      setText("[data-cur-fps]", cur.fps ? `${cur.fps} fps` : "–");
      setText("[data-cur-eta]", etaText(cur.eta));
      $("[data-cur-about]").hidden = !cur.eta_about;
      setText("[data-cur-sub]", held || cur.starting ? "" : `${cur.eta_about ? "about " : ""}${etaText(cur.eta)} left · ${cur.fps || "–"} fps`);
      setText("[data-cur-preset]", cur.preset);
      $("[data-cur-preset]").title = cur.preset_note;
      setText("[data-cur-source]", cur.source);
      $("[data-cur-source-box]").hidden = !cur.source;
      const bar = $("[data-cur-bar]");
      $("[data-cur-meter]").classList.toggle("indeterminate", cur.starting);
      if (other) bar.style.transition = "none";                // the next file starts at 0, its bar doesn't run back
      bar.style.width = `${cur.pct}%`;
      if (other) { bar.getBoundingClientRect(); bar.style.transition = ""; }
      renderSteps(cur);
    } else {
      renderIdle(s);
    }
    if (other && window.Motion) window.Motion.swap(cur ? $("[data-current]") : $("[data-idle]"));
  }

  const waitBox = $("[data-worker-wait]");       // base.html: why the worker waits
  let waitHtml = null;
  function renderWorkerWait(html) {
    html = html.trim();
    if (waitHtml !== null && html !== waitHtml) waitBox.innerHTML = html;
    waitHtml = html;
  }

  // ─── Live updates ──────────────────────────────────────────────────────────
  let lastCounts = null, lastRev = null;        // of the previous poll: a kept tab whose list changed is dropped
  async function poll(force) {
    if (running) { if (force) again = true; return; }
    running = true;
    try {
      await quietly(update(force));
    } finally {
      running = false;
      if (again) { again = false; poll(true); }
    }
  }
  async function update(force) {
    const r = await request(liveUrl);
    if (!r.ok) return;
    const s = JSON.parse(r.text);
    const cur = s.current, key = cur ? cur.key : "";
    renderWorkerWait(s.worker_wait);
    renderCurrent(s);
    document.querySelectorAll("[data-count]").forEach((el) => setText(el, (s.counts[el.dataset.count] || 0).toLocaleString()));
    if (s.side) document.querySelectorAll("[data-row-pct]").forEach((el) => setText(el, s.side.pct_text));
    if (lastCounts) Object.keys(s.counts).forEach((v) => { if (s.counts[v] !== lastCounts[v]) forget(v); });
    lastCounts = s.counts;
    const order = lastRev !== null && s.queue_rev !== lastRev;
    lastRev = s.queue_rev;
    if (order) forget("queue");
    const removeAll = $("[data-remove-all]");
    if (removeAll) removeAll.disabled = !s.counts.waiting;
    window.renderScanProgress(s.scan, !!s.scan, s.scan_result);
    document.querySelectorAll("[data-scan-now]").forEach((b) => { b.disabled = !!s.scan; });
    window.renderEncode(s.side);
    const next = key !== currentKey;            // the next file started
    currentKey = key;
    if (next) forget("queue");
    const count = s.counts[T.view] || 0;
    const changed = T.viewCount !== null && count !== T.viewCount;
    T.viewCount = count;
    if (force || next || changed || (order && T.view === "queue")) await T.reload();
  }

  // ─── Switching tabs in place ───────────────────────────────────────────────
  const KEEP_MS = 120000;                       // how long a fetched tab may be shown without asking again
  const kept = new Map();                       // URL -> { html, at, view } of a tab's section
  const loading = new Map();                    // URL -> promise of a fetch that's running
  // A page address as a key: "/status" alone is the Queue tab
  const keyOf = (href) => {
    const u = new URL(href, location.href);
    if (!u.searchParams.has("view")) u.searchParams.set("view", "queue");
    return u.pathname + u.search;
  };
  let shownUrl = keyOf(location.href), navToken = 0;
  function forget(view) {
    for (const [k, e] of kept) if (e.view === view) kept.delete(k);
  }

  // The section of the page at url, as HTML (null: not a Status page, e.g. the sign-in page)
  function fetchTab(url) {
    if (loading.has(url)) return loading.get(url);
    const p = (async () => {
      const r = await request(url, { headers: { Accept: "text/html" } });
      if (!r.ok || r.redirected) return null;
      const doc = new DOMParser().parseFromString(r.text, "text/html");
      const sec = doc.querySelector("[data-status-tab]");
      const form = sec && sec.querySelector("[data-queue-filter]");
      if (!form) return null;
      const entry = { html: sec.outerHTML, at: Date.now(), view: form.dataset.view };
      kept.set(url, entry);
      return entry;
    })().catch((e) => { if (e instanceof NoConnection) return null; throw e; }).finally(() => loading.delete(url));
    loading.set(url, p);
    return p;
  }
  function fresh(url) {
    const e = kept.get(url);
    return e && Date.now() - e.at < KEEP_MS ? e : null;
  }
  const tabUrls = () => [...document.querySelectorAll(".view-tabs a")].map((a) => keyOf(a.href));
  function prefetch(url) {
    if (url !== shownUrl && !fresh(url) && !document.hidden) fetchTab(url);
  }

  function swap(html, focusSel) {
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    const sec = tpl.content.querySelector("[data-status-tab]");
    T.destroy();
    T.section.replaceWith(sec);
    if (window.localizeTimes) window.localizeTimes(sec);
    T = initTab(sec);
    if (window.Motion) window.Motion.swap(sec.querySelector("[data-list]"));
    const el = focusSel && sec.querySelector(focusSel);   // keyboard: stay on the tab strip, or the column's link
    if (el) el.focus({ preventScroll: true });
  }

  // Show the page at href in place. cache: a kept copy may be used (tab links; not for sorting)
  async function go(href, { push = true, cache = true, focus = null } = {}) {
    const url = keyOf(href);
    const token = ++navToken;
    const clicked = [...T.section.querySelectorAll(".view-tabs a")].find((a) => keyOf(a.href) === url);
    let entry = cache ? fresh(url) : null;
    const fromKept = !!entry;
    if (!entry) {
      if (clicked) {                             // at once: the chosen tab is marked, the list dims
        T.section.querySelectorAll(".view-tabs a").forEach((a) => {
          if (a === clicked) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
        });
      }
      const dim = setTimeout(() => T.section.classList.add("tab-loading"), 120);
      if (!cache) forget(T.view);                // sorting: the server remembers it, kept copies of this tab are outdated
      entry = await fetchTab(url);
      clearTimeout(dim);
      if (token !== navToken) return;            // another tab was chosen meanwhile
      if (!entry) { location.href = href; return; }
    }
    if (push && url !== shownUrl) history.pushState({ statusTab: url }, "", url);
    shownUrl = url;
    swap(entry.html, focus);
    if (fromKept) quietly(T.reload());           // a kept copy: its list may be a little old
    const left = tabUrls().filter((u) => u !== url);   // the tab just left, and the others, ready for next time
    setTimeout(() => left.forEach(prefetch), 300);
  }

  document.addEventListener("click", (e) => {
    if (e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const a = e.target.closest && e.target.closest("[data-status-tab] .view-tabs a, [data-status-tab] a.sort-link, [data-status-tab] a.sort-chip");
    if (!a || new URL(a.href).origin !== location.origin) return;
    e.preventDefault();
    const tab = !!a.closest(".view-tabs");
    const th = a.closest("th[data-col]");
    go(a.href, { cache: tab, focus: e.detail !== 0 ? null : tab ? ".view-tabs [aria-current]" : th ? `th[data-col="${th.dataset.col}"] a` : "[data-more-toggle]" });   // detail 0: Enter on the keyboard
  });
  // Pointing at a tab (or touching it) fetches it ahead
  const ahead = (e) => {
    const a = e.target.closest && e.target.closest("[data-status-tab] .view-tabs a");
    if (a) prefetch(keyOf(a.href));
  };
  document.addEventListener("pointerover", ahead);
  document.addEventListener("touchstart", ahead, { passive: true });
  document.addEventListener("focusin", ahead);
  window.addEventListener("popstate", () => {
    const url = keyOf(location.href);
    if (url !== shownUrl) go(url, { push: false });      // (a change of the #hash alone keeps the tab)
  });
  history.replaceState({ statusTab: shownUrl }, "", location.href);

  // "Replace…" on finished encodes (static/replace.js). The lists refresh whenever a replace
  // moves on (event of static/replaceprogress.js), up to Plex's check, and when all are done.
  window.ReplaceDialog.attach(document, { say, done: () => poll(true) });
  document.addEventListener("replaceprogress", () => poll(true));
  const bulk = { say, done: () => { T.clearSelection(); poll(true); } };   // "Replace … selected / all finished" (initTab)

  T = initTab($("[data-status-tab]"));
  window.pullRefresh = () => poll(true);       // installed app: pull down at the top (static/phone.js)
  // Phones: the block shows the most important; tapping the chevron shows everything
  const curToggle = $("[data-cur-toggle]");
  curToggle.addEventListener("click", () => {
    const open = panel.classList.toggle("open");
    curToggle.setAttribute("aria-expanded", String(open));
  });
  setInterval(() => { if (liveBox.checked && !document.hidden) poll(false); }, 3000);
  document.addEventListener("visibilitychange", () => { if (!document.hidden && liveBox.checked) poll(false); });
  $("[data-refresh]").addEventListener("click", () => poll(true));
  // The other tabs, fetched once the page has settled
  const idle = window.requestIdleCallback || ((f) => setTimeout(f, 1500));
  setTimeout(() => idle(() => tabUrls().forEach(prefetch)), 1000);
})();
