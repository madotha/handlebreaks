// Modern's marker of segmented tabs and switches (.view-tabs, .editor-tabs, .seg): a layer of its own
// under the labels that flows from the old choice to the new one. Its front edge runs ahead and the
// back edge follows, so it stretches on the way (--dur-tab, --ease-tab).
//
// Nobody has to call anything for a change: the marker follows [aria-current], .active or the checked
// radio. It only moves visibly when another one is chosen; when the tabs themselves change (page load,
// resize, fonts, counts in the labels) it is simply there. A new choice starts from where it is seen
// now. Until it is placed, and without this file, the chosen tab has its own background (style.css:
// .has-marker). In Retro and Millennium the layer isn't displayed.
//
//   TabMarker.init(root)     tabs added later
//   TabMarker.leave(root)    tabs that are about to be replaced (Status page); returns next(root) to call
//                            with the new ones: the marker goes on there from where it is
(function () {
  const STRIPS = ".view-tabs, .editor-tabs, .seg";
  const CHOSEN = "[aria-current], .active, input:checked + span";
  if (!window.ResizeObserver || !window.MutationObserver) return;
  const all = new WeakMap();                       
  // -> {mark: the layer, tab: the chosen one, at: its place, anim: the running move, from: where that began}
  const css = (el, name) => getComputedStyle(el).getPropertyValue(name).trim();
  const px = (r) => ({ left: `${r.left}px`, top: `${r.top}px`, width: `${r.width}px`, height: `${r.height}px` });
  const same = (a, b) => ["left", "top", "width", "height"].every((k) => Math.abs(a[k] - b[k]) < 0.1);

  // Where the chosen tab is in its strip, or null (none, or the strip isn't shown)
  function target(strip) {
    const tab = strip.querySelector(CHOSEN);
    if (!tab) return null;
    const s = strip.getBoundingClientRect(), r = tab.getBoundingClientRect();
    return r.width ? { tab, left: r.left - s.left - strip.clientLeft + strip.scrollLeft, top: r.top - s.top - strip.clientTop, width: r.width, height: r.height } : null;
  }
  // Where the marker is seen now, also on its way
  function seen(m) {
    if (!m.anim) return { ...px(m.at), transform: "none", borderRadius: css(m.mark, "border-radius") };
    const { left, top, width, height, transform, borderRadius } = getComputedStyle(m.mark);
    return { left, top, width, height, transform, borderRadius };
  }
  function move(m, from, time) {
    if (!m.mark.animate || !window.Motion.ms("--dur-tab") || getComputedStyle(m.mark).display === "none") return;
    const to = m.at, a = Math.min(parseFloat(from.left), to.left), z = Math.max(parseFloat(from.left) + parseFloat(from.width), to.left + to.width);
    const right = to.left > parseFloat(from.left), span = z - a, end = css(m.mark, "border-radius");
    const between = { left: `${right ? a + span * 0.2 : a}px`, top: `${(parseFloat(from.top) + to.top) / 2}px`, width: `${span * 0.8}px`, height: `${to.height}px` };
    m.from = from;
    const anim = m.anim = m.mark.animate([
      { ...from, easing: "cubic-bezier(.3, 0, .5, 1)" },
      { ...between, transform: "scaleY(.92)", borderRadius: css(m.mark, "--marker-drop") || end, offset: 0.3, easing: css(m.mark, "--ease-tab") || "ease-out" },
      { ...px(to), transform: "none", borderRadius: end }], { duration: window.Motion.ms("--dur-tab") });
    if (time) anim.currentTime = time;
    anim.onfinish = () => { if (m.anim === anim) m.anim = null; };
  }
  function place(strip) {
    const m = all.get(strip), to = target(strip);
    if (!to) {                                      // shown again later: it is there at once
      if (!m.at) return;
      if (m.anim) { m.anim.cancel(); m.anim = null; }
      m.at = m.tab = null;
      strip.classList.remove("has-marker");
      return;
    }
    const was = m.at, other = m.tab !== to.tab;
    if (was && !other && same(was, to)) return;
    const from = was && other ? seen(m) : m.from, time = m.anim && !other ? m.anim.currentTime : 0, go = was && (other || m.anim);
    if (m.anim) { m.anim.cancel(); m.anim = null; }
    m.tab = to.tab;
    m.at = to;
    Object.assign(m.mark.style, px(to));
    strip.classList.add("has-marker");
    if (go) move(m, from, time);
  }

  const sizes = new ResizeObserver((list) => new Set(list.map((e) => e.target.closest(STRIPS))).forEach((s) => { if (s && all.has(s)) place(s); }));
  function setup(strip) {
    if (all.has(strip)) return;
    const mark = document.createElement("i");
    mark.className = "tab-marker";
    mark.setAttribute("aria-hidden", "true");
    all.set(strip, { mark, tab: null, at: null, from: null, anim: null });
    strip.append(mark);
    place(strip);
    new MutationObserver(() => place(strip)).observe(strip, { subtree: true, attributes: true, attributeFilter: ["aria-current", "class"] });
    sizes.observe(strip);
    strip.querySelectorAll("a, button, label").forEach((tab) => sizes.observe(tab));
  }
  const init = (root) => root.querySelectorAll(STRIPS).forEach(setup);
  document.addEventListener("change", (e) => { const s = e.target.closest && e.target.closest(".seg"); if (s && all.has(s)) place(s); });

  // The tabs of `root` are about to be replaced: returns what puts the marker into the ones that come
  function leave(root) {
    const strip = root.querySelector(STRIPS), m = strip && all.get(strip);
    const nth = (x) => [...x.querySelectorAll("a, button, label")].findIndex((tab) => tab.matches(CHOSEN));
    const was = m && m.at ? { seen: seen(m), nth: nth(strip), from: m.anim && m.from, time: m.anim && m.anim.currentTime } : null;
    return (next) => {
      init(next);
      const now = next.querySelector(STRIPS), n = now && all.get(now);
      if (!was || !n || !n.at) return;
      if (nth(now) !== was.nth) move(n, was.seen, 0);
      else if (was.from) move(n, was.from, was.time);          // already on its way there
    };
  }
  init(document);
  window.TabMarker = { init, leave };
})();
