// Side panels: a native modal <dialog class="side-panel"> at the right edge, on phones a sheet from
// below or the whole screen (markup: templates/_side_panel.html, looks and motion: style.css).
//   SidePanel.open(dialog or id, {size, focus})   size "sm" | "md" | "full"; focus = the element to start at
//   SidePanel.close(dialog, value)                closes unless "panel:beforeclose" is cancelled
//   SidePanel.resize(dialog, size)
// Without JS calls: data-panel-open="<id>" on a button opens one; inside, data-panel-close closes it
// and data-panel-wide switches between its size and the whole width. Esc and a click beside the panel
// close it too. Before closing it sends "panel:beforeclose" (cancelable: unsaved input, a running
// request), afterwards the dialog's own "close". The browser keeps the focus inside; it goes back to
// the button that opened the panel.
(function () {
  const root = document.documentElement;

  // Safari doesn't move the focus back to the button that opened a modal dialog when it closes
  // (keyboard users would start over at the top of the page), so do it here. For all dialogs.
  let lastButton = null;
  document.addEventListener("click", (e) => { lastButton = e.target.closest ? e.target.closest("button, a[href]") : null; }, true);
  window.returnFocusOnClose = function (dlg) {
    const opener = lastButton;
    dlg.addEventListener("close", () => setTimeout(() => {   // after the browser has moved the focus itself
      const active = document.activeElement;
      if (opener && opener.isConnected && (!active || active === document.body || dlg.contains(active))) {
        opener.focus({ preventScroll: true });
      }
    }), { once: true });
  };

  const find = (d) => (typeof d === "string" ? document.getElementById(d) : d);
  const mayClose = (dlg) => dlg.dispatchEvent(new CustomEvent("panel:beforeclose", { cancelable: true }));

  function resize(dlg, size) {
    dlg = find(dlg);
    if (!dlg.dataset.baseSize) dlg.dataset.baseSize = dlg.dataset.size || "sm";
    dlg.dataset.size = size;
    const wide = dlg.querySelector("[data-panel-wide]");
    if (wide && wide.dataset.narrow) wide.textContent = size === "full" ? wide.dataset.narrow : wide.dataset.wide;
    else if (wide) wide.setAttribute("aria-pressed", String(size === "full"));
  }

  function setup(dlg) {
    if (dlg.dataset.panelReady) return;
    dlg.dataset.panelReady = "1";
    dlg.addEventListener("cancel", (e) => { if (e.target === dlg && !mayClose(dlg)) e.preventDefault(); });   // Esc
    let down = false;                               // pressed beside the panel, not a selection dragged out of it
    const beside = (e) => {
      const r = dlg.getBoundingClientRect();
      return e.target === dlg && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom);
    };
    dlg.addEventListener("pointerdown", (e) => { down = beside(e); });
    dlg.addEventListener("click", (e) => {
      if (e.target.closest("[data-panel-close]") || (down && beside(e))) return close(dlg);
      if (e.target.closest("[data-panel-wide]")) resize(dlg, dlg.dataset.size === "full" ? dlg.dataset.baseSize === "full" ? "md" : dlg.dataset.baseSize : "full");
    });
    dlg.addEventListener("close", () => root.classList.remove("panel-lock", "panel-gutter"));
  }

  function open(dlg, opts = {}) {
    dlg = find(dlg);
    if (!dlg || dlg.open) return;
    setup(dlg);
    if (opts.size) { dlg.dataset.baseSize = opts.size; resize(dlg, opts.size); }
    window.returnFocusOnClose(dlg);
    root.classList.toggle("panel-gutter", innerWidth > root.clientWidth);   // keep the scroll bar's place
    root.classList.add("panel-lock");               // the page behind doesn't scroll
    dlg.showModal();
    if (opts.focus) opts.focus.focus({ preventScroll: true });
  }

  function close(dlg, value) {
    dlg = find(dlg);
    if (dlg && dlg.open && mayClose(dlg)) dlg.close(value);
  }

  document.addEventListener("click", (e) => {
    const btn = e.target.closest && e.target.closest("[data-panel-open]");
    if (btn) open(btn.dataset.panelOpen);
  });
  window.SidePanel = { open, close, resize };
})();
