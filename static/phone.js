// Phone behaviour, loaded on every page:
// - The bottom tab bar slides away while scrolling down (like the browser's address bar) and
//   comes back on scrolling up or at the top or bottom of the page. html.nav-hidden moves the
//   bar and everything placed above it (--tabbar-off in style.css).
// - The way back above the title (a subpage's [data-back], a link to its parent page) goes back in
//   the history when the previous page was exactly that parent, so its scroll position and open
//   state come back; otherwise (opened from a bookmark, a notification, another page) it opens
//   the parent, so it never leaves the app.
// - Installed app (no browser around it): pulling down at the top refreshes the page. A page can
//   set window.pullRefresh (async) to refresh in place; otherwise it reloads.
(function () {
  const phone = matchMedia("(max-width: 720px)");
  const root = document.documentElement;

  // The way back
  document.addEventListener("click", (e) => {
    const a = e.target.closest && e.target.closest("[data-back]");
    if (!a || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    try {
      const from = new URL(document.referrer), to = new URL(a.href);
      if (from.origin === location.origin && from.pathname === to.pathname && history.length > 1) {
        e.preventDefault();
        history.back();
      }
    } catch (err) { /* no referrer: follow the link */ }
  });

  // Tab bar
  if (document.querySelector(".tabbar")) {
    const DIST = 24;                            // px in one direction before the bar changes
    let last = scrollY, run = 0, ticking = false;
    const set = (hide) => root.classList.toggle("nav-hidden", hide);
    const editing = () => document.activeElement && document.activeElement.matches("input, select, textarea, [contenteditable]");
    const update = () => {
      ticking = false;
      const y = scrollY, dy = y - last;
      last = y;
      if (!phone.matches) return set(false);
      if (editing() || document.querySelector("dialog[open]")) return;   // keyboard or dialog: leave it as it is
      if (y <= 8 || y >= root.scrollHeight - innerHeight - 8) { run = 0; return set(false); }
      run = (dy > 0) === (run > 0) ? run + dy : dy;
      if (run > DIST) set(true);
      else if (run < -DIST) set(false);
    };
    addEventListener("scroll", () => { if (!ticking) { ticking = true; requestAnimationFrame(update); } }, { passive: true });
    phone.addEventListener("change", () => set(false));
    addEventListener("pageshow", () => { last = scrollY; set(false); });
  }

  // Pull to refresh in the installed app
  const standalone = matchMedia("(display-mode: standalone)").matches || navigator.standalone === true;
  if (!standalone) return;
  // Android's app refreshes by itself when pulled: only ours should. Not on iOS (the only one with
  // navigator.standalone), where the page keeps giving way as everywhere else.
  if (!("standalone" in navigator)) root.style.overscrollBehaviorY = "contain";
  const PULL = 110;                             // px to pull before letting go refreshes
  const SLOP = 10;                              // px until it is clear which way the finger goes
  const MIN_BUSY = 600;                         // ms the arrow turns at least, so a quick refresh is seen
  const ind = document.createElement("div");
  ind.className = "ptr";
  ind.setAttribute("aria-hidden", "true");
  ind.innerHTML = '<svg class="i"><use href="#i-refresh"/></svg>';
  document.body.append(ind);
  let start = null, pulling = false, share = 0, busy = false;
  const show = (part) => {                      // part of the way: from 1 on letting go refreshes
    ind.style.setProperty("--pull", Math.min(part, 1.4) * 80);
    ind.classList.toggle("ready", part >= 1);
  };
  const open = (sel) => { try { return document.querySelector(sel); } catch (e) { return null; } };   // unknown selector
  const blocked = () => busy || open("dialog[open]") || open(":popover-open");
  // A list that is scrolled down or a handle to drag takes the finger itself
  const taken = (el) => {
    for (; el && el !== document.body && el !== root; el = el.parentElement)
      if (el.scrollTop > 0 || getComputedStyle(el).touchAction === "none") return true;
    return false;
  };
  const end = () => { if (pulling) show(0); start = null; pulling = false; share = 0; };
  addEventListener("touchstart", (e) => {
    end();                                      // also a second finger: no pull any more
    if (e.touches.length !== 1 || scrollY > 0 || blocked() || taken(e.target)) return;
    start = { x: e.touches[0].clientX, y: e.touches[0].clientY };
  }, { passive: true });
  addEventListener("touchmove", (e) => {
    if (!start) return;
    if (scrollY > 0) return end();
    const across = Math.abs(e.touches[0].clientX - start.x), way = e.touches[0].clientY - start.y;
    if (!pulling) {
      if (Math.max(across, Math.abs(way)) < SLOP) return;
      if (way <= across) return end();          // sideways or up
      pulling = true;
    }
    share = Math.max(0, (way - SLOP) / (PULL - SLOP));
    show(share);
  }, { passive: true });
  addEventListener("touchcancel", end);         // the system took the finger away (a call, a gesture)
  addEventListener("touchend", async () => {
    if (!pulling || share < 1) return end();
    start = null;
    pulling = false;
    busy = true;
    ind.classList.add("busy");
    show(1);
    try {
      if (!window.pullRefresh) { location.reload(); return; }
      await Promise.all([window.pullRefresh(), new Promise((done) => setTimeout(done, MIN_BUSY))]);
    } catch (e) { /* the page shows its own errors */ }
    busy = false;
    ind.classList.remove("busy");
    show(0);
  });
})();
