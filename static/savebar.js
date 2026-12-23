// The bar with Save, Discard and what isn't saved yet (templates/_save_bar.html), for the settings pages and the
// preset editor. Load it before the page's script.
//
//   const bar = SaveBar.init(form, { changed, saveWhenClean })
//     changed()       -> { n, where: [names] }: how many changes, and where (tabs); n null = unknown
//                        (a failed save shown again: everything counts as not saved)
//     saveWhenClean   keep Save usable without a change
//   bar.update()      call it after every possible change
//
// It asks before the page is left with changes; Discard loads the page again. On phones the bar floats above the
// tab bar and shows only while there are changes, on wider screens it is always there (style.css, .save-bar).
(function () {
  const phone = matchMedia("(max-width: 720px)");
  const list = (names) => (names.length < 2 ? names.join("") : `${names.slice(0, -1).join(", ")} and ${names[names.length - 1]}`);

  function init(form, { changed, saveWhenClean = false }) {
    const bar = document.querySelector(`[data-save-bar="${form.id}"]`);
    const save = bar.querySelector("[data-save]"), discard = bar.querySelector("[data-discard]"), state = bar.querySelector("[data-save-state]");
    let leaving = false, dirty = null;
    function show(yes) {
      if (window.Motion) window.Motion[yes ? "show" : "hide"](bar); else bar.hidden = !yes;
    }
    function update() {
      const { n, where = [] } = changed(), was = dirty;
      dirty = n !== 0;
      const text = !dirty ? "No changes" : n === null ? "Changes not saved" : `${n} change${n === 1 ? "" : "s"} not saved${where.length ? `, in ${list(where)}` : ""}`;
      if (state.textContent !== text) state.textContent = text;
      if (dirty === was) return;
      bar.classList.toggle("dirty", dirty);
      document.documentElement.toggleAttribute("data-unsaved", dirty);
      save.disabled = !dirty && !saveWhenClean;
      discard.hidden = !dirty;
      show(dirty || !phone.matches);
    }
    phone.addEventListener("change", () => show(dirty || !phone.matches));
    form.addEventListener("submit", () => { leaving = true; });
    discard.addEventListener("click", () => { leaving = true; form.reset(); location.reload(); });   // reset: Firefox keeps typed values over a reload
    window.addEventListener("beforeunload", (e) => {
      if (!leaving && changed().n !== 0) { e.preventDefault(); e.returnValue = ""; }
    });
    window.addEventListener("pageshow", (e) => { if (e.persisted) { leaving = false; update(); } });
    new ResizeObserver(() => requestAnimationFrame(() => document.documentElement.style.setProperty("--sel-h", `${bar.offsetHeight}px`))).observe(bar, { box: "border-box" });   // notifications sit above it
    update();
    return { update };
  }
  window.SaveBar = { init };
})();
