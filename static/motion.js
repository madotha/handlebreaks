// Motion that CSS can't do: list rows that move, arrive and leave, bars that come and go, and
// Retro's window outline. All durations, curves and distances are variables of the theme
// (--dur-*, --ease-*, --*-away in style.css and theme-*.css); html[data-reduce] (Settings →
// Appearance → Animations, or the system's setting) turns everything off. The page's state is always
// changed at once, only its picture catches up: nothing waits for an animation, and a new one
// takes over from a running one. Without the Web Animations API things simply jump.
//
//   Motion.move(list, change, {moved, leaving, item}) runs change() (sync), then its rows glide to their new
//       places; rows that are new appear. moved = the row(s) the user acted on (Millennium highlights them),
//       leaving = rows change() takes out (a copy of each leaves on top).
//   Motion.remove(rows, {list, item})  removes rows: a copy fades out on top, the others close the gap.
//   Motion.show(el) / Motion.hide(el)  a floating bar (.float-bar) comes in / leaves (hidden attribute).
//   Motion.swap(el)   the new content of a list or folder fades in after it was replaced.
//   Motion.run(el, frames, "--dur-x", "--ease-x", done), Motion.ms("--dur-x"), Motion.reduced()
(function () {
  const root = document.documentElement;
  const css = (name) => getComputedStyle(root).getPropertyValue(name).trim();
  const reduced = () => root.hasAttribute("data-reduce");
  const style = () => root.dataset.style || "modern";
  const time = (v) => (parseFloat(v) || 0) * (/[\d.]\s*s$/.test(v) ? 1000 : 1);
  const ms = (name) => (reduced() ? 0 : time(css(name)));
  const running = new WeakMap();                    // element -> its animation made here

  function stop(el) {
    const a = running.get(el);
    if (a) { running.delete(el); a.cancel(); }
  }
  function run(el, frames, dur, ease, done) {
    stop(el);
    const d = ms(dur);
    if (!d || !el.animate) { if (done) done(); return null; }
    const a = el.animate(frames, { duration: d, easing: css(ease) || "linear" });
    running.set(el, a);
    a.onfinish = () => { if (running.get(el) === a) running.delete(el); if (done) done(); };
    return a;
  }

  // ── Rows ──
  const near = (r) => r.bottom > -200 && r.top < innerHeight + 200;   // long lists: only what is in view moves
  const rowsOf = (list, item) => (item ? [...list.querySelectorAll(item)] : [...list.children]);

  function move(list, change, opts = {}) {
    if (!ms("--dur-row") || !list.animate) { change(); return; }
    (opts.leaving || []).filter((el) => near(el.getBoundingClientRect())).slice(0, 30).forEach(ghost);
    const first = new Map();
    rowsOf(list, opts.item).forEach((el) => first.set(el, el.getBoundingClientRect()));   // where it is seen now, also mid-way
    change();
    const now = rowsOf(list, opts.item);
    now.forEach((el) => { stop(el); el.classList.remove("motion-over"); });
    const moved = new Set([].concat(opts.moved || []));
    now.map((el) => [el, first.get(el), el.getBoundingClientRect()]).forEach(([el, was, is]) => {
      if (!was) {
        if (first.size && near(is)) run(el, [{ opacity: style() === "retro" ? 1 : 0 }, { opacity: 1 }], "--dur-swap", "--ease-swap");
        return;
      }
      const dx = was.left - is.left, dy = was.top - is.top;
      if ((dx || dy) && (near(was) || near(is))) {
        if (moved.has(el)) el.classList.add("motion-over");      // Modern: it passes over its neighbours
        run(el, [{ transform: `translate(${dx}px, ${dy}px)` }, { transform: "none" }], "--dur-row", "--ease-row", () => el.classList.remove("motion-over"));
      }
    });
    [].concat(opts.moved || []).filter((el) => el.isConnected).slice(0, 30).forEach(flash);
  }

  // A short highlight (Millennium: --dur-flash)
  function flash(el) {
    const d = ms("--dur-flash"), color = css("--flash");
    if (!d || !color) return;
    (el.tagName === "TR" ? [...el.cells] : [el]).forEach((c) =>
      c.animate([{ backgroundColor: color }, { backgroundColor: color, offset: 0.4 }, {}], { duration: d, easing: "ease-out" }));
  }

  // The leaving row as a copy on top of the page: the real one is gone at once
  function ghost(el) {
    const r = el.getBoundingClientRect(), d = ms("--dur-leave");
    if (!d || !el.animate || !near(r)) return;
    let g = el.cloneNode(true), box = g;
    if (el.tagName === "TR") {                      // a row needs its table, with the widths it had
      const table = el.closest("table");
      if (getComputedStyle(el).display === "table-row") {
        [...g.cells].forEach((c, i) => {             // (hidden columns: static/columns.js hides them by the table's name)
          if (getComputedStyle(el.cells[i]).display === "none") c.style.display = "none";
          else c.style.width = `${el.cells[i].getBoundingClientRect().width}px`;
        });
      }
      box = table.cloneNode(false);
      box.style.tableLayout = "fixed";
      const body = document.createElement("tbody");
      body.append(g);
      box.append(body);
    }
    box.querySelectorAll("*").forEach((n) => ["id", "name", "form"].forEach((a) => n.removeAttribute(a)));
    ["id", "name", "form", "data-resizable"].forEach((a) => box.removeAttribute(a));
    box.classList.add("motion-ghost");
    box.setAttribute("aria-hidden", "true");
    box.inert = true;
    Object.assign(box.style, { left: `${r.left}px`, top: `${r.top}px`, width: `${r.width}px`, height: `${r.height}px` });
    (el.closest("dialog") || document.body).append(box);
    const a = box.animate([{ opacity: 1, transform: "none" }, { opacity: 0, transform: css("--row-away") || "none" }],
      { duration: d, easing: css("--ease-leave") || "linear", fill: "forwards" });
    a.onfinish = a.oncancel = () => box.remove();
  }

  function remove(rows, opts = {}) {
    rows = (rows instanceof Element ? [rows] : [...rows]).filter((r) => r.isConnected);
    if (!rows.length) return;
    const list = opts.list || rows[0].parentElement;
    move(list, () => rows.forEach((r) => r.remove()), { ...opts, leaving: rows });
  }

  // ── Bars and lists ──
  const wanted = new WeakMap();                     // bar -> shown?
  function bar(el, show) {
    if ((wanted.has(el) ? wanted.get(el) : !el.hidden) === show) return;
    wanted.set(el, show);
    const away = { opacity: style() === "retro" ? 1 : 0, translate: css("--bar-away") || "0 24px" }, here = { opacity: 1, translate: "0 0" };
    const mid = running.has(el) ? (({ opacity, translate }) => ({ opacity, translate: translate === "none" ? "0 0" : translate }))(getComputedStyle(el)) : null;
    if (show) el.hidden = false;
    run(el, show ? [mid || away, here] : [mid || here, away], "--dur-bar", "--ease-bar", () => { if (!wanted.get(el)) el.hidden = true; });
  }
  const swap = (el) => run(el, [{ opacity: 0, transform: css("--swap-away") || "none" }, { opacity: 1, transform: "none" }], "--dur-swap", "--ease-swap");

  // ── Retro: the outline of a window grows in steps from the button to the dialog ──
  // It follows the open attribute, so it works for every <dialog> without calls from the pages. The
  // dialog is only transparent meanwhile: it has the focus and takes keys from the first moment.
  let trigger = null;
  document.addEventListener("click", (e) => { trigger = e.target.closest ? e.target.closest("button, a, summary, label") : null; }, true);
  function outline(dlg) {
    const d = ms("--dur-panel");
    if (style() !== "retro" || !d || !dlg.animate || !HTMLElement.prototype.showPopover) return;
    const to = dlg.getBoundingClientRect();
    const t = trigger && trigger.isConnected ? trigger.getBoundingClientRect() : null;
    const from = t && t.width ? t : { left: to.left + to.width / 2, top: to.top + to.height / 2, width: 0, height: 0 };
    const o = document.createElement("div");
    o.className = "motion-outline";
    o.popover = "manual";                           // above the dialog, which is in the top layer
    o.setAttribute("aria-hidden", "true");
    document.body.append(o);
    o.showPopover();
    const box = (r) => ({ left: `${r.left}px`, top: `${r.top}px`, width: `${r.width}px`, height: `${r.height}px` });
    const clear = dlg.animate([{ opacity: 0 }, { opacity: 0 }], { duration: d });
    const grow = o.animate([box(from), box(to)], { duration: d, easing: css("--ease-panel") || "steps(4, end)" });
    const end = () => { o.remove(); clear.cancel(); };
    grow.onfinish = end;
    dlg.addEventListener("close", end, { once: true });
  }
  new MutationObserver((list) => list.forEach((m) => {
    if (m.target.tagName === "DIALOG" && m.target.open && m.oldValue === null) outline(m.target);
  })).observe(document, { subtree: true, attributes: true, attributeFilter: ["open"], attributeOldValue: true });

  window.Motion = { reduced, ms, run, stop, move, remove, flash, show: (el) => bar(el, true), hide: (el) => bar(el, false), swap };
})();
