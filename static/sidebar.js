// The sidebar's width and its narrow form (the rail). What applies is worked out by window.Shell in
// templates/_app_head.html, before the first paint; here are the handle at the sidebar's edge
// ([data-side-split]: drag, arrow keys, Home/End, double click = normal width) and the button that
// collapses and expands it ([data-side-toggle]). Dragging the handle far to the left collapses, too.
(function () {
  const split = document.querySelector("[data-side-split]"), toggle = document.querySelector("[data-side-toggle]");
  const Shell = window.Shell, root = document.documentElement, SNAP = 140;     // dragged narrower than this: collapse
  if (!split || !toggle) return;

  function tell() {
    const s = Shell.state, label = s.rail ? "Expand the sidebar" : "Collapse the sidebar";
    split.hidden = toggle.hidden = !s.can;
    toggle.setAttribute("aria-expanded", String(!s.rail));
    toggle.setAttribute("aria-label", label);
    toggle.dataset.tip = label;
    split.setAttribute("aria-valuemin", Shell.LEAST);
    split.setAttribute("aria-valuemax", s.most);
    split.setAttribute("aria-valuenow", s.rail ? Shell.LEAST : s.width);
    split.setAttribute("aria-valuetext", s.rail ? "Collapsed" : `${s.width} pixels`);
  }
  let timer;
  function glide(change) {                      // for a click or a key: the page follows the sidebar
    root.classList.add("side-moving");
    root.getBoundingClientRect();
    change();
    clearTimeout(timer);
    timer = setTimeout(() => root.classList.remove("side-moving"), window.Motion.ms("--dur-fold") + 30);
  }

  toggle.addEventListener("click", () => glide(() => Shell.collapse(!Shell.state.rail)));
  split.addEventListener("dblclick", () => glide(() => { Shell.resize(null); Shell.collapse(false); }));
  split.addEventListener("keydown", (e) => {
    const s = Shell.state, step = e.shiftKey ? 64 : 16;
    if (s.rail) {
      if (e.key === "ArrowRight") { e.preventDefault(); glide(() => Shell.collapse(false)); }
      return;
    }
    const w = { ArrowLeft: s.width - step, ArrowRight: s.width + step, Home: Shell.LEAST, End: s.most }[e.key];
    if (w === undefined) return;
    e.preventDefault();
    if (e.key === "ArrowLeft" && s.width === Shell.LEAST) glide(() => Shell.collapse(true)); else Shell.resize(w);
  });
  split.addEventListener("pointerdown", (e) => {
    if (e.button !== 0) return;
    e.preventDefault();
    split.focus({ preventScroll: true });
    split.setPointerCapture(e.pointerId);
    root.classList.add("col-resizing");
    const x0 = e.clientX, w0 = split.previousElementSibling.getBoundingClientRect().width;
    let x = x0, frame = 0;
    const draw = () => {                        // once per frame: the whole page is laid out again
      frame = 0;
      if (Math.abs(x - x0) < 3) return;
      const w = w0 + x - x0;
      Shell.collapse(w < SNAP);
      if (w >= SNAP) Shell.resize(w);
    };
    const move = (ev) => { x = ev.clientX; if (!frame) frame = requestAnimationFrame(draw); };
    const up = () => {
      if (frame) { cancelAnimationFrame(frame); draw(); }
      split.removeEventListener("pointermove", move);
      ["pointerup", "pointercancel"].forEach((t) => split.removeEventListener(t, up));
      root.classList.remove("col-resizing");
    };
    split.addEventListener("pointermove", move);
    ["pointerup", "pointercancel"].forEach((t) => split.addEventListener(t, up));
  });
  document.addEventListener("shellchange", tell);
  tell();
})();
