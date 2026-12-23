// Shared by the pages with long live lists (Status, Files), loaded before their own scripts:
//
//   Rows.show(body, html, opts)   show these rows (<tr data-id>) instead of the present ones, without
//       replacing what stays: rows are compared by data-id, a row that is still there stays the same
//       element (focus, ticks and open menus survive) and only its changed cells are replaced. Rows
//       that moved glide, new ones appear, gone ones leave (static/motion.js), and the first row in
//       view keeps its place on the screen. Returns the changed cells. opts:
//         append   add them at the end; plain  no motion
//         moved    function (row) -> true for rows the user just moved
//         prepare  function (fragment): change the new rows before they are compared
//         after    function (): called when the rows are in place, before anything is measured
//         same     function (row) -> true for a row that never counts as changed
//         focusElse  what gets the focus if the focused control is gone
//   Rows.message(element)         -> say(text, kind): the answer to a button (.page-msg)
//   Rows.size(bytes)              the same units as the size filter of the pages
//   Rows.fold(element, open)      opens or closes a .fold (style.css)
(function () {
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
    const expanded = old.classList.contains("expanded");      // Files on phones: details unfolded by a tap
    for (const a of ["class", "data-key", "data-waiting", "data-blocked"]) {
      if (fresh.hasAttribute(a)) old.setAttribute(a, fresh.getAttribute(a)); else old.removeAttribute(a);
    }
    if (expanded) old.classList.add("expanded");
    const cells = [...fresh.cells], changed = [];
    if (cells.length !== old.cells.length) { old.replaceChildren(...cells); return cells; }
    cells.forEach((cell, i) => {
      const was = old.cells[i];
      if (was.tagName === "TD" && was.colSpan > 1) cell.colSpan = was.colSpan;
      if (was.isEqualNode(cell)) return;
      const a = boxIn(was), b = boxIn(cell);
      if (a && b) b.checked = a.checked;
      was.replaceWith(cell);
      changed.push(cell);
    });
    return changed;
  }

  // How to find a focused control again, in its row or the one that took its place
  const CONTROLS = ['[data-move="up"]', '[data-move="down"]', "[data-remove]", "[data-row-menu]", 'input[name="key"][type=checkbox]',
    "[data-replace]", "[data-delete-encode]", "[data-cancel-replace]", "[data-scan-path]", "button", "a"];
  const controlOf = (el) => CONTROLS.find((c) => el.matches(c)) || null;
  const usable = (el) => el && !el.disabled && el.offsetParent !== null;

  // Run change() while the first row in view that stays keeps its place on the screen, so rows that
  // leave or arrive above it don't shift what is being read (style.css turns the browser's own way off)
  function keepPlace(rows, change, others) {
    const inView = rows.getBoundingClientRect().top < 0
      ? [...rows.children].find((tr) => !others.has(tr) && tr.getBoundingClientRect().top >= 0) : null;
    const top = inView ? inView.getBoundingClientRect().top : 0;
    change();
    if (inView) window.scrollBy({ top: inView.getBoundingClientRect().top - top, behavior: "instant" });
  }

  function show(rows, html, { append = false, plain = false, moved = () => false, prepare, after, same = () => false, focusElse } = {}) {
    const tpl = document.createElement("template");
    tpl.innerHTML = html;
    if (window.localizeTimes) window.localizeTimes(tpl.content);
    if (prepare) prepare(tpl.content);
    const fresh = withIds(tpl.content.querySelectorAll("tr")), have = new Map(withIds(rows.children));
    const want = new Set(fresh.map(([id]) => id)), changed = [];
    const gone = append ? [] : [...have].filter(([id]) => !want.has(id)).map(([, tr]) => tr);
    if (!append && !gone.length && fresh.length === have.size && fresh.every(([id, tr], i) => {
      const old = rows.children[i];
      return have.get(id) === old && (old.isEqualNode(tr) || same(old));
    })) return changed;

    const focused = rows.contains(document.activeElement) ? document.activeElement : null;
    const focusRow = focused && focused.closest("tr"), focusAt = focusRow ? [...rows.children].indexOf(focusRow) : 0;
    const control = focused && controlOf(focused);
    const movedRows = [...rows.children].filter(moved);

    const change = () => keepPlace(rows, () => {
      gone.forEach((tr) => tr.remove());
      let at = append ? null : rows.firstElementChild;
      fresh.forEach(([id, tr]) => {
        const old = have.get(id);
        if (old) changed.push(...updateRow(old, tr));
        if (append) { if (!old) rows.append(tr); return; }
        const el = old || tr;
        if (el === at) at = at.nextElementSibling; else rows.insertBefore(el, at);
      });
      if (after) after();
    }, new Set([...gone, ...movedRows]));
    if (plain) change(); else window.Motion.move(rows, change, { leaving: gone, moved: movedRows });

    if (focused && document.activeElement !== focused) {      // moving an element drops its focus
      let el = usable(focused) && focused.isConnected ? focused : control && focusRow.isConnected ? focusRow.querySelector(control) : null;
      for (let i = Math.min(focusAt, rows.children.length - 1); !usable(el) && control && i >= 0; i--) el = rows.children[i].querySelector(control);
      if (!usable(el)) el = focusElse;
      if (el) el.focus({ preventScroll: true });
    }
    if (focusRow && focusRow.isConnected && movedRows.includes(focusRow)) focusRow.scrollIntoView({ block: "nearest", behavior: "instant" });
    return changed;
  }

  // ─── Messages ──────────────────────────────────────────────────────────────
  function message(msg) {
    let timer = null;
    return function say(text, kind) {
      clearTimeout(timer);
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
      if (!kind || kind === "ok") timer = setTimeout(() => { msg.hidden = true; }, 8000);   // others stay until closed
    };
  }

  const size = (n) => {
    for (const unit of ["B", "KB", "MB", "GB"]) { if (n < 1024) return unit === "B" ? `${n} B` : `${n.toFixed(1)} ${unit}`; n /= 1024; }
    return `${n.toFixed(2)} TB`;
  };

  // A part that folds open: its height moves by CSS; while it moves (.moving) its content is cut off
  const folding = new WeakMap();
  function fold(el, open) {
    if (el.classList.contains("open") === open) return;
    clearTimeout(folding.get(el));
    el.classList.add("moving");
    el.getBoundingClientRect();                     // (an element added just now has to be painted closed first)
    el.classList.toggle("open", open);
    folding.set(el, setTimeout(() => el.classList.remove("moving"), (window.Motion ? window.Motion.ms("--dur-fold") : 0) + 20));
  }

  window.Rows = { show, message, size, fold, boxIn };
})();
