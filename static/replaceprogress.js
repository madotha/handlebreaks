// Progress bar of all ongoing replaces and renames at the top of the Status and Files pages
// (templates/_replace_progress.html). Polls /replace/progress: every 3 s while there are any,
// every 15 s otherwise, only while the page is visible.
//   ReplaceProgress.kick()      jobs were just created or cancelled: ask at once
//   ReplaceProgress.hold(on)    the Replace panel shows the progress itself: the bar stays closed meanwhile
// When a job moves on (moved, synced, checked by Plex, failed) or the wave ends, it fires a
// "replaceprogress" event on document, so a page can refresh its lists (detail: the answer, plus
// moved = files left a stage that changes their row, not only Plex's check).
// Jobs the worker hasn't started yet can be cancelled here, one by one in the details or all at
// once ("Cancel waiting"); POST /replace/cancel. What the server answers goes to window.pageSay().
(() => {
  const box = document.querySelector("[data-rp]");
  if (!box) return;
  const $ = (name) => box.querySelector(`[data-rp-${name}]`);
  const fold = document.querySelector("[data-rp-fold]"), list = $("list"), toggle = $("toggle"), cancelAll = $("cancel-all");
  const FAST = 3000, SLOW = 15000;
  let timer = null, busy = false, again = false, fast = false, last = null, lastMoved = "", held = false, shown = null;

  const num = (n) => n.toLocaleString();
  const setText = (el, text) => { if (el.textContent !== text) el.textContent = text; };
  const join = (parts) => parts.filter(Boolean).join(" · ");

  function label(p) {
    const n = p.finished ? p.done : p.total, some = p.renames && p.renames < p.total;
    const files = `${num(n)} ${p.renames ? "file" : "original"}${n === 1 ? "" : "s"}`;
    if (!p.finished) return `${some ? "Replacing and renaming" : p.renames ? "Renaming" : "Replacing"} ${files}`;
    const done = some ? "replaced or renamed" : p.renames ? "renamed" : "replaced";
    return n ? `${files} ${done}` : `Nothing was ${done}`;
  }

  function render(p) {
    shown = p;
    const show = p.total > 0 && (p.active || p.finished) && !held;
    if (show || !held) window.Rows.fold(fold, show);
    if (!show) { if (!p.total) openDetails(false); return; }      // (its content stays while it closes)
    box.classList.toggle("is-finished", p.finished);
    box.classList.toggle("has-failed", p.failed > 0);
    setText($("label"), label(p));
    setText($("counts"), join([!p.finished && p.done + p.checking && `${num(p.done + p.checking)} done`, p.moving && `${num(p.moving)} moving`,
      p.waiting && `${num(p.waiting)} waiting`, p.failed && `${num(p.failed)} failed`, p.cancelled && `${num(p.cancelled)} cancelled`]));
    if (!p.waiting && document.activeElement === cancelAll) toggle.focus({ preventScroll: true });
    cancelAll.hidden = !p.waiting;
    const width = { done: p.done + p.checking, now: p.moving, failed: p.failed };
    for (const k in width) box.querySelector(`[data-rp-seg="${k}"]`).style.width = `${100 * width[k] / p.total}%`;
    const plex = p.plex;
    setText($("plex"), plex ? "Plex: " + [plex.ok && `${num(plex.ok)} confirmed`, plex.open && `${num(plex.open)} being checked`,
      plex.failed && `${num(plex.failed)} not found`].filter(Boolean).join(", ") : "");
    renderItems(p.items);
  }

  // One line per file; lines stay the same elements, so the focus and the place in the list survive a poll
  function renderItems(items) {
    if (toggle.getAttribute("aria-expanded") !== "true") return;
    const have = new Map([...list.children].map((li) => [li.dataset.id, li]));
    const focused = list.contains(document.activeElement) ? document.activeElement.closest("li") : null;
    let at = list.firstElementChild;
    items.forEach((it) => {
      const li = have.get(it.id) || line(it);
      have.delete(it.id);
      if (li === at) at = at.nextElementSibling; else list.insertBefore(li, at);
      if (li.dataset.state === it.label) return;
      li.dataset.state = it.label;
      const failed = it.stage === "failed", state = li.querySelector(".badge"), note = li.querySelector(".rp-note");
      setText(state, failed ? "failed" : it.label);
      state.className = "badge " + (failed ? "badge-err" : it.stage === "moving" ? "badge-warn" : it.stage === "done" || it.stage === "checking"
        ? (["failed", "skipped"].includes(it.plex) ? "badge-warn" : "badge-ok") : "rp-idle");
      note.hidden = !failed;
      setText(note, failed ? it.label : "");
      li.querySelector("button").hidden = it.stage !== "waiting";
    });
    have.forEach((li) => li.remove());
    if (focused && (!focused.isConnected || focused.querySelector("button").hidden)) toggle.focus({ preventScroll: true });
  }
  function line(it) {
    const li = document.createElement("li"), b = document.createElement("button"), name = document.createElement("span");
    li.className = "rp-item";
    li.dataset.id = it.id;
    name.className = "rp-name";
    it.name.split(/(?<=[._-])(?=\S)/).forEach((part, i) => { if (i) name.append(document.createElement("wbr")); name.append(part); });
    li.append(name, document.createElement("span"), b, document.createElement("p"));
    li.children[1].className = "badge";
    li.lastElementChild.className = "rp-note small";
    b.type = "button";
    b.className = "secondary rp-cancel";
    b.textContent = "Cancel";
    b.setAttribute("aria-label", `Cancel: ${it.name}`);
    b.title = "Nothing has been moved yet";
    b.addEventListener("click", () => cancel([it.id], b));
    return li;
  }
  function openDetails(open) {
    toggle.setAttribute("aria-expanded", String(open));
    if (open && shown) renderItems(shown.items);
    window.Rows.fold($("details"), open);
  }

  async function poll() {
    if (busy) { again = true; return; }
    if (document.hidden) { schedule(); return; }
    busy = true;
    try {
      const r = await window.backgroundFetch(box.dataset.url, { headers: { Accept: "application/json" } });
      if (r.ok) {
        const p = await r.json();
        render(p);
        fast = p.active || p.finished;
        const plex = p.plex || {};
        const sig = [p.total, p.waiting, p.moving, p.checking, p.done, p.failed, p.cancelled, plex.ok, plex.open, plex.failed].join("/");
        const moved = [p.checking + p.done, p.done, p.failed, p.cancelled].join("/");
        if (last !== null && sig !== last && p.total) {
          document.dispatchEvent(new CustomEvent("replaceprogress", { detail: { ...p, moved: moved !== lastMoved } }));
        }
        last = sig;
        lastMoved = moved;
      }
    } catch (e) { /* offline for a moment: try again later */ }
    busy = false;
    if (again) { again = false; poll(); } else schedule();
  }

  async function cancel(ids, btn) {
    const body = new URLSearchParams({ csrf: box.dataset.csrf, json: "1" });
    if (ids) ids.forEach((i) => body.append("id", i)); else body.append("all", "1");
    if (btn.dataset.busy) return;                   // (not disabled: that would drop the keyboard focus)
    btn.dataset.busy = "1";
    let answer = null;
    try {
      const r = await fetch(box.dataset.cancelUrl, { method: "POST", body, headers: { Accept: "application/json" } });
      answer = await r.json();
    } catch (e) { /* said below */ }
    delete btn.dataset.busy;
    const failed = !answer || !answer.message;
    window.pageSay(failed ? "That could not be cancelled. Try again." : answer.message, failed || !answer.ok ? "error" : answer.late ? "warn" : "ok");
    poll();
  }

  function schedule() {
    clearTimeout(timer);
    timer = setTimeout(poll, fast ? FAST : SLOW);
  }

  cancelAll.addEventListener("click", () => {
    if (confirm("Cancel everything the worker hasn't started yet? No file is moved or renamed; encodes stay in the output folder.")) cancel(null, cancelAll);
  });
  toggle.addEventListener("click", () => openDetails(toggle.getAttribute("aria-expanded") !== "true"));
  document.addEventListener("visibilitychange", () => { if (!document.hidden) poll(); });
  window.ReplaceProgress = {
    kick() { fast = true; poll(); },
    hold(on) {
      if (held === on) return;
      held = on;
      if (on) window.Rows.fold(fold, false);
      else { if (shown) render(shown); poll(); }
    },
  };
  document.addEventListener("DOMContentLoaded", poll);          // (rows.js and motion.js are loaded after this file)
})();
