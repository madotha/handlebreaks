// The Replace panel (templates/_replace_panel.html, replacelist.py), Files and Status pages: replaces the
// originals of one file up to several hundred with their finished encodes. The same panel does "Fix
// language tags…" (S.rename): the server reads the audio tracks of the chosen files in the library, and
// a row appears for each one whose tag doesn't match, with the corrected name.
//
//   ReplacePanel.attach(root, {say, done})   "Replace…" buttons in root: <button data-replace data-key data-original data-encoded>
//   ReplacePanel.open(body, {say, done})     body: URLSearchParams or FormData with key/folder values (and filters), or all=1
//   ReplacePanel.rename(body, {say, done})   language tags; body as above, without all
//
// The server makes a list (POST /replace/list, /rename/list) that is shown at once; suggested names and problems on the
// disk follow (GET /replace/list/<id>, only what changed), while names can be edited already. Everything
// shown lives in S.items; the rows only show it, 50 at a time. What is sent is exactly what the rows hold:
// a file whose name isn't there yet is never sent, the button says so. The server checks every row again
// and starts all or none. Afterwards the panel shows how the replaces go (GET /replace/progress?list=).
// done() is called as soon as jobs exist, so the page can show "Replacing…".
(function () {
  // Name fields grow with the name, so all of it is visible; they still act like one line (Enter calls
  // onEnter, pasted line breaks are dropped).
  const nameField = (field, onEnter) => {
    const fit = () => { field.style.height = "auto"; field.style.height = field.scrollHeight + 2 + "px"; };
    field.addEventListener("input", () => {
      if (/[\r\n]/.test(field.value)) field.value = field.value.replace(/[\r\n]+/g, "");
      fit();
    });
    field.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); if (onEnter) onEnter(e); } });
    return fit;
  };

  const panel = document.getElementById("replace-panel");
  if (!panel) return;
  const urls = JSON.parse(document.getElementById("replace-urls").textContent);
  const $ = (sel) => panel.querySelector(`[data-rpl-${sel}]`);
  const PAGE = 50, WIDE_FROM = 12, FOLDERS_FROM = 100, PHONE = matchMedia("(max-width: 720px)");
  const VIDEO = /\.(mkv|mp4|m4v|avi|mov|wmv|ts|m2ts|mpg|mpeg|webm|flv|vob|divx)$/i;
  const INCOMPLETE = "Reading the encode…";
  const LOST = "The server can't be reached. Nothing was changed. Try again.";
  const WORDS = {
    replace: { title: "Replace originals", verb: "Replace", doing: "Replacing", done: "replaced", file: "original", job: "replace",
      now: "Moving now", stays: ". Its encode stays in Awaiting review." },
    rename: { title: "Fix language tags", verb: "Rename", doing: "Renaming", done: "renamed", file: "file", job: "rename",
      now: "Renaming now", stays: ". It keeps its name." },
  };
  let S = null;                                     // the open list, null while the panel is closed
  const drafts = new Map();                         // edited names of single files, kept while going through a list

  const num = (n) => n.toLocaleString();
  const plural = (n, one, many = one + "s") => `${num(n)} ${n === 1 ? one : many}`;
  const size = (n) => window.Rows.size(n);
  const icon = (name) => `<svg class="i" aria-hidden="true"><use href="#i-${name}"/></svg>`;
  function make(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text !== undefined) el.textContent = text;
    return el;
  }
  // A name with places to break after . _ - (like the wbr filter of the pages)
  function breakable(el, text) {
    el.replaceChildren(...text.split(/(?<=[._-])(?=\S)/).flatMap((part, i) => (i ? [document.createElement("wbr"), part] : [part])));
    return el;
  }
  const show = (el, on) => { if (el.hidden === !!on) el.hidden = !on; };
  const say = (text) => { setText($("msg").firstElementChild, text); show($("msg"), text); show($("again"), false); $("msg").classList.remove("is-bad"); };
  const setText = (el, text) => { if (el.textContent !== text) el.textContent = text; };

  async function ask(url, body, signal) {
    let r;
    try {
      r = await fetch(url, { method: body ? "POST" : "GET", body, signal, headers: { Accept: "application/json" } });
    } catch (e) { return { lost: true, error: LOST, stopped: e.name === "AbortError" }; }
    const type = r.headers.get("Content-Type") || "";
    const res = type.includes("json") ? await r.json().catch(() => null) : null;
    if (r.ok && res) return res;
    return { error: `That didn't work (error ${r.status}). Reload the page and try again.`, ...res };
  }
  const form = (values) => new URLSearchParams({ csrf: urls.csrf, ...values });

  // ─── What a row holds ──────────────────────────────────────────────────────
  // stem: suggested name without extension (null = not read yet), edited: the user's name (null = none),
  // problem/kind: from the server ("name" is about the suggested name only), taken: names on the disk
  function newItem(raw, i) {
    const cut = raw.key.lastIndexOf("/"), dot = raw.encoded.lastIndexOf(".");
    const item = { i, key: raw.key, folder: raw.key.slice(0, cut), file: raw.key.slice(cut + 1), size: raw.size, encSize: raw.enc_size,
      encoded: raw.encoded.slice(0, dot), ext: raw.encoded.slice(dot), stem: null, edited: null, out: false, taken: {}, trouble: null };
    return takeOver(item, raw);
  }
  function takeOver(item, raw) {
    if (raw.name !== null) item.stem = raw.name.slice(0, -item.ext.length);
    return Object.assign(item, { pos: raw.at === undefined ? item.i : raw.at, problem: raw.problem, kind: raw.kind, warn: raw.warn, unread: raw.unread, languages: raw.languages, video: raw.video });
  }
  // Without the originals kept, only encodes that ffprobe could read may go (the server checks it too).
  // unread: true = it couldn't, null = not read yet
  const DAMAGED = "ffprobe couldn't read this encode, it may be damaged. Leave it out, or keep the originals.";
  const keeps = () => S.rename || $("keep").checked;
  const isReady = (it) => nameOf(it) !== null && (keeps() || it.unread !== null);
  const nameOf = (it) => (it.edited !== null ? it.edited : it.stem);
  const isEdited = (it) => it.edited !== null && it.edited !== it.stem;
  const normal = (name) => name.normalize("NFC").toLowerCase();
  const where = (key) => {
    const parts = key.split("/").slice(0, -1);
    return [S.shares[parts[0]] || parts[0], ...parts.slice(1)].join(" › ");
  };

  // What is wrong with a name by itself, or null
  function nameProblem(it) {
    const name = nameOf(it);
    if (!name.trim() || /[/\0]/.test(name) || name.startsWith(".")) return "Enter a file name without folders.";
    if (VIDEO.test(name)) return `The name must end with ${it.ext} (the container of the encoded file).`;
    if (new TextEncoder().encode(name.trim() + it.ext).length > 255) return "The name is too long.";
    if (S.rename && name.trim() + it.ext === it.file) return "The name is the one the file has now. Change it, or leave the file out.";
    return it.taken[name.trim()] || (it.edited === null && it.kind === "name" ? it.problem : null);
  }
  // Sets trouble = {text, kind} of every row; kind "file" can only be solved by leaving the file out
  function judge() {
    const names = new Map(), encodes = new Map();
    const add = (map, key, it) => map.set(key, (map.get(key) || []).concat(it));
    S.items.forEach((it) => {
      it.trouble = null;
      if (it.out) return;
      if (it.sent) it.trouble = { text: it.sent, kind: "file" };      // the server's answer to the last try
      else if (it.kind === "file" && it.problem) it.trouble = { text: it.problem, kind: "file" };
      else {
        if (!S.rename) add(encodes, it.encoded, it);
        if (it.unread && !keeps()) it.trouble = { text: S.single ? "ffprobe couldn't read this encode, it may be damaged. It can only replace the original if the original is kept." : DAMAGED, kind: "file", unread: true };
      }
      if (nameOf(it) === null) return;
      const text = nameProblem(it);
      if (text) it.trouble = it.trouble || { text, kind: "name" };
      else add(names, it.folder + "/" + normal(nameOf(it).trim()), it);
    });
    encodes.forEach((its) => { if (its.length > 1) its.forEach((it) => { it.trouble = { text: "Another file in this list has the same name, so it is unclear whose encode this is. Leave one of them out.", kind: "file" }; }); });
    names.forEach((its) => {                        // the one not edited, or edited first, may keep it
      const keeps = its.reduce((a, b) => ((isEdited(b) ? b.at : 0) < (isEdited(a) ? a.at : 0) ? b : a));
      its.forEach((it) => { if (it !== keeps && !it.trouble) it.trouble = { text: "Same name as another file in this list.", kind: "name" }; });
    });
  }

  // ─── Rows ──────────────────────────────────────────────────────────────────
  function row(it) {
    const li = make("li", "rr");
    li.dataset.i = it.i;
    const box = make("input", "rr-check");
    box.type = "checkbox";
    box.setAttribute("aria-label", `${S.words.verb} ${it.file}`);
    const place = make("span", "rr-where"), old = breakable(make("span", "rr-old"), it.file);
    place.textContent = S.grouped && S.tab === "all" && !S.query ? where(it.key).slice(it.group.name.length).replace(/^ › /, "") : where(it.key);
    li.append(box, place, old, make("div", "rr-new"), make("span", "rr-size", S.rename ? "" : `${it.size ? size(it.size) : "–"} → ${size(it.encSize)}`), make("span", "rr-saved"));
    li.title = it.key;
    fill(li, it);
    return li;
  }
  // Brings a row up to date; what is being typed is never touched
  function fill(li, it) {
    const box = li.firstElementChild, cell = li.querySelector(".rr-new"), t = it.trouble;
    box.checked = !it.out;
    li.classList.toggle("is-out", it.out);
    li.classList.toggle("has-problem", !!t);
    const saved = it.size - it.encSize;
    setText(li.querySelector(".rr-saved"), it.out || !it.size || S.rename ? "" : (saved < 0 ? "−" : "") + size(Math.abs(saved)));
    const mode = it.out ? "out" : it.editing || (t && t.kind === "name") ? "field" : nameOf(it) === null ? "wait" : "text";
    if (cell.dataset.mode !== mode || (mode === "text" && li.shownName !== nameOf(it))) {
      const focused = cell.contains(document.activeElement);
      cell.dataset.mode = mode;
      li.shownName = nameOf(it);
      cell.replaceChildren(...{ out: outPart, field: fieldPart, wait: waitPart, text: textPart }[mode](it));
      if (mode === "field") cell.querySelector("textarea").fit();
      if (focused && mode !== "field") { const b = cell.querySelector("button"); if (b) b.focus({ preventScroll: true }); }
    } else if (mode === "field") {
      const field = cell.querySelector("textarea");
      if ((document.activeElement !== field || it.edited === null) && field.value !== nameOf(it) && nameOf(it) !== null) { field.value = nameOf(it); field.fit(); }
    }
    if (mode === "field") cell.querySelector("textarea").setAttribute("aria-invalid", String(!!t && t.kind === "name"));
    [[".rr-problem", t && t.text], [".rr-warn", !it.out && !(t && t.unread) && it.warn], [".rr-langs", !it.out && mode !== "wait" && it.languages]].forEach(([sel, text]) => {
      let p = cell.querySelector(sel);
      if (!text) { if (p) p.remove(); return; }
      if (!p) {
        p = make("p", sel.slice(1));
        if (sel !== ".rr-langs") p.innerHTML = icon("info");
        p.append(make("span"));
        cell.append(p);
      }
      p.id = sel === ".rr-problem" ? `rr-p-${it.i}` : "";
      setText(p.lastElementChild, text);
    });
  }
  const outPart = () => [make("span", "rr-out", "Left out"), make("span", "rr-out-more", S.words.stays)];
  const waitPart = (it) => {
    const b = make("button", "rr-name rr-wait");
    b.type = "button";
    b.setAttribute("aria-label", `${INCOMPLETE} Edit the new name of ${it.file}`);
    b.append(make("span", "rr-bone"), make("span", "small muted", S.languages ? "Reading audio languages…" : INCOMPLETE));
    return [b];
  };
  const textPart = (it) => {
    const b = make("button", "rr-name"), name = breakable(make("span"), nameOf(it));
    b.type = "button";
    b.setAttribute("aria-label", `New name: ${nameOf(it)}${it.ext}. Edit`);
    name.append(make("span", "rr-ext", it.ext));
    b.append(name);
    b.insertAdjacentHTML("beforeend", icon("edit"));
    return [b];
  };
  const fieldPart = (it) => {
    const box = make("div", "rr-field"), field = make("textarea");
    field.rows = 1;
    Object.assign(field, { spellcheck: false, autocomplete: "off", value: nameOf(it) === null ? it.encoded : nameOf(it) });
    field.setAttribute("autocapitalize", "off");
    field.setAttribute("aria-label", `New name of ${it.file}`);
    field.setAttribute("aria-describedby", `rr-p-${it.i}`);
    field.fit = nameField(field, () => leaveField(it, true));
    box.append(field, make("span", "", it.ext));
    return [box];
  };
  const rowOf = (it) => $("list").querySelector(`.rr[data-i="${it.i}"]`);

  function edit(it) {
    const li = rowOf(it);
    if (!li) return;
    it.editing = { before: it.edited };
    fill(li, it);
    const field = li.querySelector("textarea");
    field.focus();
    field.setSelectionRange(field.value.length, field.value.length);
  }
  // The name typed counts at once (problems show while typing); leaving the field only ends the editing
  function typed(it, value) {
    if (it.stem === null && it.edited === null && value === it.encoded) return;      // opened before the name was read, not touched
    it.edited = value;
    it.at = Date.now();
    it.sent = null;
    if (it.edited === it.stem) it.edited = null;
    checkOnDisk(it);
    changed();
  }
  function leaveField(it, focusRow) {
    if (nameOf(it) !== null && it.edited !== null) {
      let name = it.edited.trim();
      if (name.toLowerCase().endsWith(it.ext.toLowerCase())) name = name.slice(0, -it.ext.length);    // typed with its ending
      it.edited = name === it.stem ? null : name;
      checkOnDisk(it);
    }
    it.editing = null;
    changed();
    const li = rowOf(it), field = li && li.querySelector("textarea");
    if (field && it.edited !== null) { field.value = nameOf(it); field.fit(); }
    if (li && focusRow) { const el = li.querySelector(".rr-new button, .rr-new textarea"); if (el) el.focus({ preventScroll: true }); }
  }

  // Edited names are looked up in the folder a moment after the last key
  let diskTimer = null;
  function checkOnDisk(it) {
    if (it.edited === null || it.taken[it.edited.trim()] !== undefined) return;
    S.unchecked.add(it);
    clearTimeout(diskTimer);
    diskTimer = setTimeout(async () => {
      if (!S) return;
      const mine = S, items = [...S.unchecked].filter((x) => x.edited !== null && x.edited.trim() && !x.edited.includes("/"));
      S.unchecked.clear();
      if (!items.length) return;
      const body = form(), asked = items.map((x) => x.edited.trim());
      items.forEach((x, i) => { body.append("key", x.key); body.append("new_name", asked[i] + x.ext); });
      const res = await ask(`${urls.list}/${mine.id}/check`, body);
      if (S !== mine || !res.problems) return;       // (the server checks again when submitting)
      items.forEach((x, i) => { x.taken[asked[i]] = res.problems[x.key] || null; });
      changed();
    }, 400);
  }

  // ─── The list: all rows, or folders to open ────────────────────────────────
  function groupUp() {
    const count = new Map(), top = (it) => it.key.split("/").slice(0, 2).join("/");
    S.items.forEach((it) => count.set(top(it), (count.get(top(it)) || 0) + 1));
    S.groups = new Map();
    S.items.forEach((it) => {                       // a show by itself, films in folders of their own together
      const parts = it.key.split("/"), path = parts.length > 2 && count.get(top(it)) > 1 ? top(it) : parts[0];
      if (!S.groups.has(path)) S.groups.set(path, { path, name: where(path + "/"), items: [], open: false, shown: PAGE });
      it.group = S.groups.get(path);
      it.group.items.push(it);
    });
  }
  const matches = {
    all: () => true, problem: (it) => !!it.trouble, edited: (it) => isEdited(it), out: (it) => it.out, unread: (it) => it.unread && !it.out,
  };
  function chosenRows() {
    const words = S.query.toLowerCase().split(/\s+/).filter(Boolean);
    const found = S.items.filter((it) => matches[S.tab](it)
      && words.every((w) => (where(it.key) + "/" + it.file + "/" + (nameOf(it) || "")).toLowerCase().includes(w)));
    return S.rename ? found.sort((a, b) => a.pos - b.pos) : found;      // (in the order they were read)
  }
  const listOf = (items) => { const ul = make("ul", "rr-list"); ul.append(...items.map(row)); return ul; };
  function moreButton(left, text, more) {
    const b = make("button", "link-btn rr-more", text.replace("%", num(Math.min(left, PAGE))));
    b.type = "button";
    b.addEventListener("click", () => {
      const first = more();
      if (first) { const el = rowOf(first); if (el) el.querySelector("input").focus({ preventScroll: true }); }
    });
    return b;
  }
  const HEAD = '<div class="rr-head" aria-hidden="true"><span></span><span>Original</span><span>New name</span><span>Size</span><span>Saved</span></div>';

  function renderList(fresh) {
    if (S.single) return;
    const box = $("list"), byFolder = S.grouped && S.tab === "all" && !S.query;
    box.classList.toggle("by-folder", byFolder);
    if (byFolder) {
      box.replaceChildren(...[...S.groups.values()].map(folder));
    } else {
      const items = chosenRows();
      S.rows = items;
      if (fresh) S.shown = PAGE;
      box.innerHTML = HEAD;
      box.append(listOf(items.slice(0, S.shown)));
      if (!items.length && S.reading && !S.items.length) box.replaceChildren(...skeleton());
      else if (!items.length) box.replaceChildren(make("p", "list-empty", { problem: "No name needs a change.", edited: "No name was edited.", out: "Nothing is left out." }[S.query ? "" : S.tab] || "No file matches."));
      const foot = moreRow(items);
      if (foot) box.append(foot);
    }
    fitFields(box);
    if (fresh) window.Motion.swap(box);
  }
  // Rows for files read just now take their places among the others, which stay as they are
  function addRows() {
    const ul = $("list").querySelector(".rr-list"), items = chosenRows();
    if (!ul) { renderList(); return; }
    S.rows = items;
    window.Motion.move(ul, () => {
      const have = new Map([...ul.children].map((li) => [Number(li.dataset.i), li]));
      let at = ul.firstElementChild;
      items.slice(0, S.shown).forEach((it) => {
        const li = have.get(it.i) || row(it);
        if (li === at) at = at.nextElementSibling; else { ul.insertBefore(li, at); fitFields(li); }
      });
      while (at) { const next = at.nextElementSibling; if (!at.contains(document.activeElement)) at.remove(); at = next; }
    });
    const foot = $("list").querySelector(".rr-foot"), now = moreRow(items);
    if (foot && now) foot.replaceWith(now); else if (now) $("list").append(now);
  }
  const fitFields = (box) => box.querySelectorAll("textarea").forEach((f) => f.fit && f.fit());
  function moreRow(items) {
    const left = items.length - S.shown;
    if (left <= 0) return null;
    const p = make("p", "rr-foot", `Showing ${num(S.shown)} of ${num(items.length)} · `);
    p.append(moreButton(left, "Show % more", () => {
      const from = S.shown;
      S.shown += PAGE;
      $("list").querySelector(".rr-list").append(...items.slice(from, S.shown).map(row));
      const next = moreRow(items);
      if (next) p.replaceWith(next); else p.remove();
      wantNames(items.slice(from, S.shown));
      return items[from];
    }));
    return p;
  }

  function folder(g) {
    const box = make("section", "rg"), head = make("div", "rg-head"), check = make("input"), b = make("button", "rg-name");
    box.dataset.group = g.path;
    check.type = "checkbox";
    check.setAttribute("aria-label", `Replace the files of ${g.name}`);
    b.type = "button";
    b.innerHTML = icon("chevron");
    b.append(make("span", "", g.name));
    head.append(check, b, make("span", "badge rg-state"), make("span", "rg-count muted small", plural(g.items.length, "file")), make("span", "rg-saved"));
    const fold = make("div", "fold"), inner = make("div", "rg-files");
    fold.append(inner);
    box.append(head, fold);
    b.addEventListener("click", () => openFolder(g, !g.open));
    check.addEventListener("change", () => { g.items.forEach((it) => { it.out = !check.checked; it.sent = null; }); changed(); });
    fillFolder(box, g);
    if (g.open) { fillFiles(inner, g); fold.classList.add("open"); }
    b.setAttribute("aria-expanded", String(g.open));
    return box;
  }
  const folderBox = (g) => [...$("list").children].find((el) => el.dataset.group === g.path);
  function fillFiles(inner, g) {
    inner.replaceChildren(listOf(g.items.slice(0, g.shown)));
    const left = g.items.length - g.shown;
    if (left > 0) inner.append(moreButton(left, left > PAGE ? "Show % more of this folder" : "Show the other % of this folder", () => {
      const first = g.items[g.shown];
      g.shown += PAGE;
      fillFiles(inner, g);
      fitFields(inner);
      wantNames(g.items.slice(g.shown - PAGE, g.shown));
      return first;
    }));
  }
  function openFolder(g, open) {
    const box = folderBox(g);
    if (!box || g.open === open) return;
    g.open = open;
    box.querySelector(".rg-name").setAttribute("aria-expanded", String(open));
    if (open) { fillFiles(box.querySelector(".rg-files"), g); wantNames(g.items.slice(0, g.shown)); }
    window.Rows.fold(box.querySelector(".fold"), open);
    if (open) fitFields(box); else setTimeout(() => { if (!g.open) box.querySelector(".rg-files").replaceChildren(); }, window.Motion.ms("--dur-fold") + 30);
  }
  function fillFolder(box, g) {
    let out = 0, wrong = 0, ready = 0, saved = 0, unread = 0;
    g.items.forEach((it) => {
      if (it.out) { out++; return; }
      if (it.trouble) wrong++;
      if (it.unread) unread++;
      if (it.size) saved += it.size - it.encSize;
    });
    g.items.forEach((it) => { if (it.out ? nameOf(it) !== null : isReady(it)) ready++; });
    const check = box.querySelector(".rg-head input"), state = box.querySelector(".rg-state");
    check.checked = out < g.items.length;
    check.indeterminate = out > 0 && out < g.items.length;
    const all = g.items.length, text = wrong ? `${num(wrong)} need${wrong === 1 ? "s" : ""} a change` : ready < all ? `Reading ${num(ready)} of ${num(all)}…`
      : unread ? `${num(unread)} unreadable` : out ? `${num(out)} left out` : "Names ready";
    setText(state, text);
    state.className = `badge rg-state ${wrong ? "badge-err" : ready < all ? "" : unread ? "badge-warn" : out ? "" : "badge-ok"}`;
    setText(box.querySelector(".rg-saved"), out === all ? "" : saved >= 0 ? `saves ${size(saved)}` : `${size(-saved)} larger`);
  }

  // ─── Numbers, button, messages ─────────────────────────────────────────────
  function bigNumber(label, bytes, sub) {
    const [n, unit] = size(Math.abs(bytes)).split(" ");
    setText($("label"), label);
    setText($("number"), n);
    setText($("unit"), unit);
    setText($("sub"), sub);
  }
  function renderSaved(items) {
    const from = items.reduce((n, it) => n + (it.size || 0), 0), to = items.reduce((n, it) => n + (it.size ? it.encSize : 0), 0);
    const pct = from ? Math.round(Math.abs(from - to) * 100 / from) : 0;
    bigNumber(to > from ? "Replacing needs more space" : "Replacing saves", from - to, from ? `${pct} % ${to > from ? "larger" : "smaller"}: ${size(from)} → ${size(to)}` : " ");
  }

  function renderFound() {                          // language tags: how far the reading is
    const n = S.items.length;
    setText($("label"), "Language tags to fix");
    setText($("number"), num(n));
    setText($("unit"), n === 1 ? "file" : "files");
    setText($("sub"), S.reading ? `${num(S.total - S.reading)} of ${plural(S.total, "file")} read` : `${plural(S.total, "file")} read`);
    show($("meter"), S.reading);
    $("meter").firstElementChild.style.width = `${100 * (S.total - S.reading) / Math.max(S.total, 1)}%`;
  }

  // Everything that depends on the items; rows on the page are brought up to date
  function changed() {
    if (!S || S.stage !== "edit") return;
    judge();
    const take = S.items.filter((it) => !it.out), ready = take.filter(isReady);
    const wrong = take.filter((it) => it.trouble), stuck = wrong.filter((it) => it.trouble.kind === "file");
    const open = S.rename ? S.reading : take.length - ready.length;
    S.send = ready;
    S.wrong = wrong;
    if (S.rename) renderFound(); else renderSaved(take);
    const ok = $("ok"), msg = $("msg");
    show(ok, S.items.length || S.reading);
    if (S.single) renderSingle(S.items[0]);
    else {
      setText(panel.querySelector("[data-panel-title]"), !S.rename && S.items.length < WIDE_FROM && take.length ? `Replace ${plural(take.length, "original")}` : S.words.title);
      setText($("count"), S.rename ? (S.items.length ? `${num(take.length)} of ${plural(S.items.length, "file")} will be renamed` : "Reading the audio tracks…") : S.items.length < WIDE_FROM ? `${num(take.length)} of ${num(S.items.length)} chosen` : `${num(take.length)} of ${plural(S.items.length, "original")} will be replaced`);
      const count = { all: S.items.length, problem: wrong.length, edited: S.items.filter(isEdited).length, out: S.items.length - take.length };
      panel.querySelectorAll("[data-rpl-tab]").forEach((b) => {
        const n = b.querySelector(".tab-count");
        setText(n, num(count[b.dataset.rplTab]));
        n.classList.toggle("is-wrong", b.dataset.rplTab === "problem" && wrong.length > 0);
      });
      $("jump").disabled = !wrong.length;
      const unread = take.filter((it) => it.unread).length;
      show($("unread"), unread);
      setText($("unread").firstElementChild, `ffprobe couldn't read ${plural(unread, "encode")}; ${unread === 1 ? "it" : "they"} may be damaged${keeps() ? "" : ` and can only be used while the originals are kept`}.`);
      $("list").querySelectorAll(".rr").forEach((li) => fill(li, S.items[li.dataset.i]));
      if (S.grouped) $("list").querySelectorAll(":scope > .rg").forEach((box) => fillFolder(box, S.groups.get(box.dataset.group)));
    }
    // The button says what will happen: only files with a name go, and only when every name is valid
    const label = S.single ? "Move and replace" : S.rename ? (!S.items.length ? "Rename" : open ? `Rename the ${num(take.length)} found` : `Rename ${plural(take.length, "file")}`) : open && ready.length ? `Replace the ${num(ready.length)} ready` : `Replace ${plural(take.length, "original")}`;
    if (!S.busy) setText(ok, label);
    ok.disabled = !!S.busy || !ready.length;
    let text = "", bad = false;
    if (S.fault) { text = S.fault; bad = true; }
    else if (wrong.length && !S.single) {
      const names = wrong.length - stuck.length, one = stuck.length === 1;
      text = [stuck.length && `${plural(stuck.length, "file")} can't be ${S.words.done}`, names && `${num(names)} ${names === 1 ? "name needs" : "names need"} a change`].filter(Boolean).join(", ")
        + `. Nothing is ${S.words.done} until ${!stuck.length ? "every name is valid" : names ? "that is solved" : `${one ? "it is" : "they are"} left out`}.`;
      bad = true;
    } else if (S.rename) {
      if (open && take.length) text = `${plural(open, "file")} ${open === 1 ? "isn't" : "aren't"} read yet and ${open === 1 ? "keeps its name" : "keep their names"} if you don't wait.`;
    } else if (open && !S.single && S.items.length) {
      text = ready.length ? `${plural(open, "encode")} ${open === 1 ? "isn't" : "aren't"} read yet: ${open === 1 ? "that file stays" : "those files stay"} in Awaiting review.` : "Names are being read…";
    } else if (open && ready.length < take.length && nameOf(take[0]) !== null) text = "The encode is still being read.";      // one file, name typed already
    // What no name can solve is left out in one go, and taken back in the same way
    const back = !stuck.length && !S.single && S.dropped ? S.dropped.filter((it) => it.out) : [];
    if (back.length && !text) text = S.rename ? `${plural(back.length, "file")} left out.` : `${plural(back.length, "file")} left out, ${back.length === 1 ? "its encode stays" : "their encodes stay"} in Awaiting review.`;
    show($("drop"), (stuck.length && !S.single) || back.length);
    if (stuck.length) setText($("drop"), stuck.length === 1 ? `Leave out the one that can't be ${S.words.done}` : `Leave out the ${num(stuck.length)} that can't be ${S.words.done}`);
    else if (back.length) setText($("drop"), back.length === 1 ? "Take it back in" : `Take the ${num(back.length)} back in`);
    S.stuck = stuck;
    setText(msg.firstElementChild, text);
    show($("again"), S.stale && S.fault);
    show(msg, text);
    msg.classList.toggle("is-bad", bad);
  }

  function renderNames(now) {
    if (S.rename) {
      show($("names"), S.items.length);
      show($("names").querySelector(".meter"), false);
      setText($("names-text"), now.busy ? "More files may follow. You can edit names meanwhile." : "Names corrected from the audio tracks.");
      return;
    }
    const reading = now.ready < now.total;
    show($("names"), !S.single && S.items.length);
    $("names").querySelector(".meter > span").style.width = `${100 * now.ready / Math.max(now.total, 1)}%`;
    show($("names").querySelector(".meter"), reading);
    setText($("names-text"), reading ? `Names ready for ${num(now.ready)} of ${num(now.total)}. You can edit meanwhile.`
      : S.grouped ? "All names are ready. Files in folders you don't open get the suggested name." : "Names suggested from the originals, with the encode's codec.");
  }

  // ─── One file ──────────────────────────────────────────────────────────────
  function facts(box, rows) {
    box.replaceChildren(...rows.filter(Boolean).map(([label, text, strong]) => {
      const div = make("div"), dd = make("dd");
      if (text instanceof Node) dd.append(text); else dd.append(text || "");
      if (strong) dd.append(" ", make("strong", "", strong));
      div.append(make("dt", "", label), dd);
      return div;
    }));
  }
  function renderSingle(it) {
    if (!it) return;
    const a = S.about || {}, field = $("one-field").firstElementChild, t = it.trouble, open = nameOf(it) === null;
    const enc = [...(it.video || []), a.bitrate].filter(Boolean).join(" · ");
    let at = null;
    if (a.encoded) { at = make("span"); at.innerHTML = a.encoded; if (window.localizeTimes) window.localizeTimes(at); }   // a <time> of the server
    facts($("facts"), [["Original", (a.original || []).join(" · "), it.size ? size(it.size) : ""], ["Encode", enc, size(it.encSize)],
      a.preset && ["Preset", a.preset], at && ["Encoded", at]]);
    if (document.activeElement !== field || it.edited === null) {
      const name = open ? it.encoded : nameOf(it);
      if (field.value !== name) { field.value = name; fitOne(); }
    }
    const wrong = t && t.text;
    field.setAttribute("aria-invalid", String(!!wrong && t.kind === "name"));
    show($("one-problem"), wrong);
    if (wrong && $("one-problem").textContent !== wrong) { $("one-problem").innerHTML = icon("info"); $("one-problem").append(make("span", "", wrong)); }
    setText($("one-hint"), open ? `${INCOMPLETE} You can edit the name meanwhile.` : (t && t.unread ? "The name assumes H.265." : it.warn) || (isEdited(it) ? "" : "Suggested from the original name, with the encode's codec."));
    $("one-hint").classList.toggle("is-warn", !open && !(t && t.unread) && !!it.warn);
    show($("one-langs"), it.languages);
    setText($("one-langs"), it.languages || "");
  }
  const oneField = $("one-field").firstElementChild;
  const fitOne = nameField(oneField, () => $("ok").click());
  oneField.addEventListener("input", () => {
    if (!S || !S.single || !S.items[0]) return;
    S.fault = "";
    typed(S.items[0], oneField.value);
    drafts.set(S.items[0].key, S.items[0].edited);
  });
  oneField.addEventListener("blur", () => { if (S && S.single && S.items[0]) { leaveField(S.items[0]); } });
  // Previous and next file: the Replace… buttons of the page's list, as it is now
  const rowKeys = (root) => [...new Set([...root.querySelectorAll("[data-replace]")].map((b) => b.dataset.key))];
  const neighbours = () => {
    const there = rowKeys(S.root);
    if (there.includes(S.key)) S.order = there;     // else its row has no button any more: the order it was opened in
    const at = S.order.indexOf(S.key), usable = (k) => there.includes(k);
    return [S.order.slice(0, at).reverse().find(usable) || null, S.order.slice(at + 1).find(usable) || null];
  };
  function renderNav() {
    show($("nav"), S.single && S.root);
    if (!S.single || !S.root) return;
    const [prev, next] = neighbours();
    [["prev", prev], ["next", next]].forEach(([k, key]) => { $(k).disabled = !key; });
  }
  function step(by) {
    const key = neighbours()[by < 0 ? 0 : 1];
    if (!key) return;
    const b = [...S.root.querySelectorAll("[data-replace]")].find((x) => x.dataset.key === key);
    const focused = document.activeElement;
    openOne(b, S.root, S.opts);
    if (focused && focused.disabled) panel.querySelector("[data-panel-title]").focus({ preventScroll: true });
  }

  // ─── Loading a list ────────────────────────────────────────────────────────
  function reset(stage) {
    panel.dataset.stage = stage;
    panel.dataset.single = S.single ? "1" : "";
    const edits = stage === "edit";
    ["one", "file"].forEach((k) => show($(k), edits && S.single));
    ["about", "list"].forEach((k) => show($(k), edits && !S.single));
    show($("hero"), true);
    show($("progress"), !edits);
    show($("meter"), !edits);
    show($("keep-row"), edits && !S.rename);
    show($("tags-info"), edits && S.rename);
    ["tools", "names", "unread", "drop", "left", "left-line", "more", "cancel-waiting", "failed-open", "rest", "slow"].forEach((k) => show($(k), false));
    show($("ok"), edits);
    if (S.single && !PHONE.matches) $("one").append($("keep-row"));
    else panel.querySelector(".sp-foot").prepend($("keep-row"));      // on a phone always in view
    setText($("keep-text"), S.single ? "Keep the original" : "Keep the originals");
    setText($("close"), edits ? "Cancel" : "Close");
    say("");
    renderNav();
  }

  // o: {say, done, root}; before: an earlier list whose edits are taken over
  async function open(body, o = {}, before = null) {
    const single = !!o.single, rename = !!o.rename;
    stop();
    holdBar(false);
    const mine = S = { stage: "edit", opts: o, body, single, rename, words: WORDS[rename ? "rename" : "replace"], before, total: 0, reading: 0, root: o.root || null, key: single ? o.single.key : null, items: [], groups: null, shares: {},
      tab: "all", query: "", shown: PAGE, order: o.root ? rowKeys(o.root) : [], unchecked: new Set(), stopper: new AbortController(), fault: "", send: [], wrong: [], rev: 0 };
    if (!before) $("keep").checked = $("keep").defaultChecked;      // KEEP_ORIGINALS
    $("search").value = "";
    $("list").replaceChildren(...(single ? [] : skeleton()));
    panel.querySelectorAll("[data-rpl-tab]").forEach((b) => setTab(b, b.dataset.rplTab === "all"));
    panel.dataset.mode = rename ? "rename" : "replace";
    reset("edit");
    bigNumber(rename ? "Language tags to fix" : "Replacing saves", 0, " ");
    setText($("number"), "–");
    setText($("unit"), "");
    setText($("count"), rename ? "Looking for the files…" : "Looking for finished encodes…");
    $("ok").disabled = true;
    setText($("ok"), single ? "Move and replace" : S.words.verb);
    setText(panel.querySelector("[data-panel-title]"), single ? "Replace the original" : S.words.title);
    if (single) {                                   // what the page knows already
      const cut = o.single.key.lastIndexOf("/");
      setText($("file").firstElementChild, o.single.where || "");
      breakable($("file").lastElementChild, o.single.key.slice(cut + 1));
      oneField.value = o.single.encoded.replace(/\.[^.]+$/, "");
      setText($("one-field").lastElementChild, (o.single.encoded.match(/\.[^.]+$/) || [""])[0]);
      facts($("facts"), [["Original", "…"], ["Encode", "…"]]);
      show($("one-problem"), false);
      setText($("one-hint"), INCOMPLETE);
      show($("one-langs"), false);
    }
    panel.dataset.phone = single ? "sheet" : "full";
    show(panel.querySelector("[data-panel-wide]"), !single);
    const wanted = single ? "sm" : o.many && !rename ? "full" : "md";
    if (panel.open) window.SidePanel.resize(panel, wanted);
    else window.SidePanel.open(panel, { size: wanted, focus: single && matchMedia("(hover: hover)").matches && !PHONE.matches ? oneField : panel.querySelector("[data-panel-title]") });
    panel.dataset.baseSize = single ? "sm" : "md";
    if (single) fitOne();

    body.set("csrf", urls.csrf);
    if (single) body.set("one", "1");
    const sent = body instanceof FormData ? new URLSearchParams(body) : body;
    const res = await ask(rename ? urls.rename : urls.list, sent, mine.stopper.signal);
    if (S !== mine) return;
    if (res.error) { fault(res.error, () => open(body, o, before)); return; }
    Object.assign(S, { id: res.id, shares: res.shares, languages: res.languages, about: res.about, all: res.all });
    if (rename) {
      Object.assign(S, { total: res.total, reading: res.total, left: res.left_out, more: res.more, chosen: res.chosen });
      renderLeftOut(res);
      if (!res.total) { nothing(res); return; }
      renderNames({ busy: true });
      changed();
      ask4names(0);
      return;
    }
    S.items = res.items.map(newItem);
    S.items.forEach((it) => {
      const was = before && before.get(it.key);
      if (was) Object.assign(it, was);
      else if (single && drafts.get(it.key)) it.edited = drafts.get(it.key);
      if (it.edited !== null) checkOnDisk(it);
    });
    const n = S.items.length;
    S.grouped = !single && n >= FOLDERS_FROM;
    if (S.grouped) groupUp();
    if (!single && n >= WIDE_FROM !== !!o.many) window.SidePanel.resize(panel, n >= WIDE_FROM ? "full" : "md");
    setText(panel.querySelector('[data-rpl-tab="all"] .tab-long'), S.grouped ? "By folder" : "All");
    renderLeftOut(res);
    show($("tools"), !single && n >= WIDE_FROM);
    if (!n) { nothing(res); return; }
    judge();
    renderList(true);
    if (single) $("one-field").lastElementChild.textContent = S.items[0].ext;
    renderNames({ ready: 0, total: n });
    changed();
    if (!S.grouped) wantNames(S.items.slice(0, PAGE));
    ask4names(0);
  }
  const skeleton = () => [0, 1, 2, 3].map(() => { const d = make("div", "sk-row"); d.append(make("span"), make("span")); return d; });

  function nothing(res) {
    show($("hero"), false);
    $("list").replaceChildren(make("p", "list-empty", S.rename ? (S.total ? "None of these files needs another language tag." : "None of these files can be renamed right now.") : "None of these files has a finished encode waiting in the output folder."));
    if (S.single) { show($("one"), false); show($("list"), true); }
    setText($("count"), `Nothing to ${S.words.job}`);
    show($("ok"), false);
    show($("keep-row"), false);
    show($("names"), false);
    setText($("close"), "Close");
    if (res.left_out.length) toggleLeft(true);
  }
  function fault(text, again) {
    const box = make("p", "list-empty", text + " "), b = make("button", "link-btn", "Try again");
    b.type = "button";
    b.addEventListener("click", again);
    box.append(b);
    $("list").replaceChildren(box);
    show($("list"), true);
    show($("one"), false);
    show($("hero"), false);
    setText($("count"), "");
  }

  // Chosen files that aren't in the list, by reason
  function renderLeftOut(res) {
    const n = res.left_out.reduce((sum, g) => sum + g.count, 0);
    show($("left-line"), n || S.more);
    if (S.all && !n) { show($("left-line"), !S.single); setText($("left-line").firstElementChild, `All ${plural(S.items.length, "finished encode")} of the library.`); show($("left-toggle"), false); return; }
    const named = res.left_out.some((g) => g.files.length);      // (the names follow once all files are read)
    show($("left-toggle"), named);
    show($("more"), S.more && !S.reading);
    if (S.more) setText($("more"), `Read the next ${num(Math.min(S.more.count, 1000))}`);
    if (!n && !S.more) return;
    setText($("left-line").firstElementChild, `${plural(res.chosen, "file")} chosen.${n ? " Not in this list: " : ""}${res.left_out.map((g) => `${num(g.count)} ${g.reason}`).join(", ")}${n ? "." : ""}${S.more ? ` ${plural(S.more.count, "more file")} ${S.more.count === 1 ? "isn't" : "aren't"} read yet.` : ""}`);
    S.leftCount = n;
    $("left").replaceChildren(...res.left_out.map((g) => {
      const box = make("div"), ul = make("ul");
      ul.append(...g.files.map((f) => breakable(make("li"), f)));
      if (g.count > g.files.length) ul.append(make("li", "muted", `and ${num(g.count - g.files.length)} more`));
      box.append(make("h3", "", `${num(g.count)} ${g.reason}`), ul);
      return box;
    }));
    toggleLeft(false);
    if (!named) show($("left-toggle"), false);
  }
  function toggleLeft(on) {
    show($("left"), on);
    $("left-toggle").setAttribute("aria-expanded", String(on));
    setText($("left-toggle"), on ? "Hide them" : `Show the ${num(S.leftCount || 0)}`);
  }
  $("left-toggle").addEventListener("click", () => toggleLeft($("left").hidden));

  // Names wanted first: what is on the screen
  function wantNames(items) {
    const first = items.filter((it) => it.stem === null).slice(0, PAGE).map((it) => it.i);
    if (first.length) S.first = first;
  }
  async function ask4names(wait) {
    const mine = S;
    await new Promise((ok) => setTimeout(ok, wait));
    if (S !== mine || S.stage !== "edit") return;
    const q = new URLSearchParams({ rev: S.rev });
    if (S.first) { q.set("first", S.first.join(",")); S.first = null; }
    const now = await ask(`${urls.list}/${S.id}?${q}`, null, S.stopper.signal);
    if (S !== mine || S.stage !== "edit") return;
    if (now.gone) { again(); return; }
    if (now.error) { ask4names(3000); return; }
    S.rev = now.rev;
    if (S.rename) { found(now); return; }
    const byKey = S.byKey || (S.byKey = new Map(S.items.map((it) => [it.key, it])));
    now.items.forEach((raw) => takeOver(byKey.get(raw.key), raw));
    if (now.items.length) {
      changed();
      // A tab that picks rows shows new ones, unless the user is working in it
      if (!S.single && !["all", "out"].includes(S.tab) && !$("list").contains(document.activeElement)) renderList();
    }
    renderNames(now);
    if (now.busy) ask4names(document.hidden ? 3000 : 400);
  }

  // Language tags: files whose name needs a change, as they are found
  function found(now) {
    const byKey = S.byKey || (S.byKey = new Map()), fresh = [];
    now.items.forEach((raw) => {
      const have = byKey.get(raw.key), it = takeOver(have || newItem(raw, S.items.length), raw), was = !have && S.before && S.before.get(raw.key);
      if (have) return;
      if (was) Object.assign(it, was);
      byKey.set(raw.key, it);
      S.items.push(it);
      fresh.push(it);
      if (it.edited !== null) checkOnDisk(it);
    });
    S.reading = now.total - now.ready;
    renderLeftOut({ chosen: S.chosen, left_out: now.left_out.concat(S.left) });
    if (!now.busy && !S.items.length) { nothing({ left_out: now.left_out.concat(S.left) }); return; }
    show($("tools"), S.items.length >= WIDE_FROM);
    if (S.items.length >= WIDE_FROM && !S.sized && !$("list").contains(document.activeElement)) {      // room for both names, once
      S.sized = true;
      window.SidePanel.resize(panel, "full");
    }
    judge();
    if (fresh.length && (S.tab === "all" || !$("list").contains(document.activeElement))) addRows();
    else if (!S.items.length && !$("list").firstElementChild) renderList();
    changed();
    renderNames(now);
    if (now.busy) ask4names(document.hidden ? 3000 : 400);
  }

  // The list again with the same files; edited names and files left out stay
  function again(note) {
    const kept = new Map(S.items.filter((it) => it.edited !== null || it.out).map((it) => [it.key, { edited: it.edited, out: it.out }]));
    const body = new URLSearchParams();
    S.items.forEach((it) => body.append("key", it.key));
    const o = S.opts, many = S.items.length >= WIDE_FROM;
    if (S.rename && S.before) S.before.forEach((v, k) => { if (!kept.has(k)) kept.set(k, v); });
    open(S.rename ? S.body : body, { ...o, many }, kept).then(() => { if (S && note) { S.fault = note; changed(); } });
  }

  // ─── Working in the panel ──────────────────────────────────────────────────
  const itemOf = (el) => { const li = el.closest(".rr"); return li ? S.items[li.dataset.i] : null; };
  $("list").addEventListener("click", (e) => {
    const b = e.target.closest(".rr-name"), li = e.target.closest(".rr, .rg-head");
    if (b) edit(itemOf(b));                         // beside the box counts as the box (a finger is wider than it)
    else if (li && !e.target.closest("button, input, textarea") && e.clientX < li.getBoundingClientRect().left + 44) li.querySelector("input").click();
  });
  $("list").addEventListener("change", (e) => {
    const it = e.target.matches(".rr-check") && itemOf(e.target);
    if (it) { it.out = !e.target.checked; it.sent = null; S.fault = ""; changed(); }
  });
  $("list").addEventListener("input", (e) => {
    const it = e.target.matches("textarea") && itemOf(e.target);
    if (!it) return;
    it.editing = it.editing || { before: it.edited };
    S.fault = "";
    typed(it, e.target.value);
  });
  $("list").addEventListener("focusin", (e) => {
    const it = e.target.matches("textarea") && itemOf(e.target);
    if (it && !it.editing) it.editing = { before: it.edited };
  });
  $("list").addEventListener("focusout", (e) => {
    const it = S && e.target.matches("textarea") && itemOf(e.target);
    if (it && it.editing) setTimeout(() => { if (S && it.editing && !(rowOf(it) || panel).contains(document.activeElement)) leaveField(it); });
  });
  panel.addEventListener("keydown", (e) => {        // Esc in a field: the name as it was before, not the panel closed
    if (e.key !== "Escape" || !S || !e.target.matches("textarea")) return;
    const it = S.single ? S.items[0] : itemOf(e.target), was = it && (S.single ? { before: null } : it.editing);
    if (!it || !was || (S.single && it.edited === null)) return;
    e.preventDefault();
    e.stopPropagation();
    S.escaped = Date.now();
    it.edited = was.before;
    it.editing = null;
    if (S.single) { drafts.delete(it.key); changed(); return; }
    changed();
    const el = rowOf(it).querySelector(".rr-new button, .rr-new textarea");
    if (el.matches("textarea")) { el.value = nameOf(it); el.fit(); }
    el.focus({ preventScroll: true });
  });
  const setTab = (b, on) => { if (on) b.setAttribute("aria-current", "true"); else b.removeAttribute("aria-current"); };
  function showTab(tab) {
    S.tab = tab;
    panel.querySelectorAll("[data-rpl-tab]").forEach((b) => setTab(b, b.dataset.rplTab === tab));
    renderList(true);
  }
  panel.querySelectorAll("[data-rpl-tab]").forEach((b) => b.addEventListener("click", () => showTab(b.dataset.rplTab)));
  $("unread-show").addEventListener("click", () => {
    if (S.items.length >= WIDE_FROM) showTab("unread");
    else { const it = S.items.find((x) => x.unread && !x.out); if (it) goTo(it); }
  });
  $("search").addEventListener("input", (e) => { S.query = e.target.value.trim(); renderList(true); });
  $("prev").addEventListener("click", () => step(-1));
  $("next").addEventListener("click", () => step(1));
  window.addEventListener("resize", () => { if (S && S.stage === "edit") { if (S.single) fitOne(); else fitFields($("list")); } });
  panel.addEventListener("click", (e) => { if (e.target.closest("[data-panel-wide]")) { if (S) S.sized = true; fitFields($("list")); } });
  $("more").addEventListener("click", () => {
    const n = S.items.filter(isEdited).length;
    if (n && !confirm(`Go on without renaming? ${n === 1 ? "The name you changed is" : `The ${num(n)} names you changed are`} lost.`)) return;
    readOn();
  });
  function readOn() {                               // language tags: the files after the ones read
    const body = new URLSearchParams(S.body);
    if (!S.reading && S.more) body.set("after", S.more.after);
    open(body, { ...S.opts });
  }

  // The next row that needs a change after the one the focus is in: its folder opens, more rows load
  function goTo(it) {
    if (S.grouped && S.tab === "all" && !S.query) {
      const g = it.group, at = g.items.indexOf(it);
      if (at >= g.shown) { g.shown = at + 1; if (g.open) { fillFiles(folderBox(g).querySelector(".rg-files"), g); } }
      openFolder(g, true);
    } else {
      if (!(S.rows || []).includes(it)) { $("search").value = S.query = ""; showTab("all"); if (S.grouped) { goTo(it); return; } }
      const at = S.rows.indexOf(it);
      if (at >= S.shown) { S.shown = at + PAGE - at % PAGE; renderList(); }
    }
    const li = rowOf(it);
    li.scrollIntoView({ block: "center", behavior: window.Motion.reduced() ? "instant" : "smooth" });
    (li.querySelector(".rr-new textarea") || li.querySelector("input")).focus({ preventScroll: true });
  }
  function nextProblem() {
    if (!S.wrong.length) return;
    const wrong = [...S.wrong].sort((a, b) => a.pos - b.pos);
    const now = itemOf(document.activeElement) || S.lastProblem, after = now ? wrong.find((it) => it.pos > now.pos) : null;
    S.lastProblem = after || wrong[0];
    goTo(S.lastProblem);
  }
  $("jump").addEventListener("click", nextProblem);
  $("drop").addEventListener("click", () => {
    if (!S || S.busy) return;
    const out = S.stuck.length > 0, items = out ? S.stuck : S.dropped.filter((it) => it.out);
    items.forEach((it) => { it.out = out; });
    S.dropped = out ? [...new Set([...(S.dropped || []).filter((it) => it.out), ...items])] : null;
    S.fault = "";
    changed();
    if (["problem", "out", "unread"].includes(S.tab)) renderList();      // tabs that pick rows
    if ($("drop").hidden) $("close").focus({ preventScroll: true });
  });
  // Without the originals kept, encodes that couldn't be read are a problem, and the other way round
  $("keep").addEventListener("change", () => {
    if (!S || S.stage !== "edit") return;
    S.items.forEach((it) => { if (it.sent && /ffprobe|being read/.test(it.sent)) it.sent = null; });
    S.fault = "";
    changed();
    if (["problem", "unread"].includes(S.tab)) renderList();
  });

  // ─── Submitting ────────────────────────────────────────────────────────────
  $("ok").addEventListener("click", submit);
  async function submit() {
    if (!S || S.busy || S.stage !== "edit") return;
    S.items.forEach((it) => { if (it.editing) leaveField(it); });
    if (S.single && S.items[0]) leaveField(S.items[0]);
    S.fault = "";
    changed();
    if (S.wrong.length) { if (S.single) (S.wrong[0].trouble.unread ? $("keep") : oneField).focus(); else nextProblem(); return; }
    const mine = S, sent = S.send, body = form();
    if (!sent.length) return;
    sent.forEach((it) => { body.append("key", it.key); body.append("new_name", nameOf(it).trim() + it.ext); });
    if (!S.rename && $("keep").checked) body.append("keep_original", "1");
    S.busy = true;
    setText($("ok"), "Checking the files…");
    $("ok").disabled = true;
    const res = await ask(`${urls.list}/${S.id}/start`, body);
    if (S !== mine) { if (res.started) started(mine, sent); return; }
    S.busy = false;
    if (res.gone) { again("The list had to be read again. Check it and submit once more; nothing was changed yet."); return; }
    if (res.errors) {
      sent.forEach((it) => {
        const text = res.errors[it.key], name = nameOf(it).trim();
        if (!text) return;
        if (/^(Same name|A file with|Enter a|The name)/.test(text)) it.taken[name] = text; else it.sent = text;
      });
      S.stale = Object.values(res.errors).some((t) => /any more|has changed/.test(t));
      S.fault = `Nothing was ${S.words.done}: ${plural(Object.keys(res.errors).length, "file")} changed or can't be ${S.words.done}, see the list.`;
      if (S.single) S.fault = "Nothing was replaced.";
      changed();
      if (S.wrong.length && !S.single) nextProblem();
      return;
    }
    if (!res.started) { S.fault = res.error; changed(); return; }
    sent.forEach((it) => drafts.delete(it.key));
    started(mine, sent);
    progress(sent);
  }
  function started(list, sent) {
    if (window.ReplaceProgress) window.ReplaceProgress.kick();
    if (list.opts.done) list.opts.done(sent.map((it) => it.key));
  }
  $("again").addEventListener("click", () => again());

  // ─── How it goes ───────────────────────────────────────────────────────────
  function progress(sent) {
    S.stage = "progress";
    S.since = Date.now();
    S.count = sent.length;
    holdBar(true);                                  // the panel shows the same meanwhile
    S.rest = S.items.filter((it) => !it.out && !sent.includes(it)).map((it) => it.key);
    if (S.rename) S.rest = Array(S.reading + (S.more ? S.more.count : 0));
    S.last = null;
    reset("progress");
    if (panel.dataset.size === "full" || !S.single) window.SidePanel.resize(panel, S.single ? "sm" : "md");
    show(panel.querySelector("[data-panel-wide]"), false);
    setText(panel.querySelector("[data-panel-title]"), S.single ? "Replacing the original" : S.rename ? "Fixing language tags" : "Replacing originals");
    if (S.single) show($("file"), true);
    renderProgress({ total: sent.length, waiting: sent.length, moving: 0, checking: 0, done: 0, failed: 0, cancelled: 0, unknown: 0, saved: 0, now: [], failures: [], active: true, plex: null });
    panel.querySelector(".sp-body").scrollTop = 0;
    $("close").focus({ preventScroll: true });
    follow(500);
  }
  async function follow(wait) {
    const mine = S;
    clearTimeout(S.timer);
    S.timer = setTimeout(async () => {
      if (S !== mine) return;
      if (document.hidden) { follow(1500); return; }
      const p = await ask(`${urls.progress}?${new URLSearchParams({ list: S.id })}`, null, S.stopper.signal);
      if (S !== mine) return;
      if (p.gone) { holdBar(false); say("The web UI was started again meanwhile. The bar above the list shows how it goes on."); return; }
      if (!p.error) renderProgress(p);
      if (p.error || p.active) follow(p.error ? 5000 : 1500);
    }, wait);
  }
  function renderProgress(p) {
    S.last = p;
    const moved = p.done + p.checking, settled = moved + p.failed + p.cancelled + p.unknown, one = p.total === 1;
    setText($("label"), p.active ? `${S.words.doing} ${plural(p.total, S.words.file)}` : one ? (S.rename ? "Renamed" : "Replaced") : "Finished");
    if (one && p.failed) setText($("label"), `Not ${S.words.done}`);
    if (one && p.cancelled) setText($("label"), "Cancelled");
    setText($("number"), num(moved));
    setText($("unit"), `of ${num(p.total)} done`);
    $("meter").firstElementChild.style.width = `${100 * settled / Math.max(p.total, 1)}%`;
    setText($("sub"), S.rename ? "Subtitle files named after a video are renamed with it" : p.saved < 0 ? `${size(-p.saved)} more space used so far` : `${size(p.saved)} saved${p.moving + p.waiting ? " so far" : ""}`);
    const plex = p.plex;
    facts($("stages"), [["Done", "", num(moved)], [S.words.now, p.now[0] || "", num(p.moving)], ["Waiting", "", num(p.waiting)],
      p.cancelled && ["Cancelled", "", num(p.cancelled)], p.unknown && ["No result on record", "", num(p.unknown)], ["Failed", "", num(p.failed)],
      plex && ["Plex", [plex.open && `${num(plex.open)} being checked`, plex.failed && `${num(plex.failed)} not found by Plex`].filter(Boolean).join(" · "), `${num(plex.ok)} confirmed`]]);
    show($("failed-title"), p.failed);
    setText($("failed-title"), `${num(p.failed)} failed`);
    const list = $("failed");
    if (list.children.length !== p.failures.length) list.replaceChildren(...p.failures.map((f) => {
      const li = make("li"), text = make("div");
      li.innerHTML = icon("info");
      text.append(breakable(make("strong"), f.name), make("p", "small", f.message));
      li.append(text);
      return li;
    }));
    show($("slow"), p.active && p.waiting === p.total && Date.now() - S.since > 60000);
    show($("note"), p.active);
    const key = { waiting: p.waiting, failed: p.failed, rest: S.rest.length }, had = document.activeElement;
    show($("cancel-waiting"), key.waiting);
    setText($("cancel-waiting"), one ? `Cancel the ${S.words.job}` : `Cancel the ${num(p.waiting)} waiting`);
    show($("failed-open"), key.failed && !p.moving && !p.waiting);
    setText($("failed-open"), one ? "Open it again" : p.failed === 1 ? "Open the failed one" : `Open the ${num(p.failed)} failed`);
    const next = S.single && S.root ? neighbours()[1] : null;
    show($("rest"), S.single ? next : key.rest);
    setText($("rest"), S.single ? "Next file" : S.rename ? `Read the other ${plural(key.rest, "file")}` : `Open the ${num(key.rest)} not replaced yet`);
    if (had && had.hidden && panel.contains(had)) $("close").focus({ preventScroll: true });
  }
  $("cancel-waiting").addEventListener("click", async (e) => {
    const b = e.currentTarget;
    b.disabled = true;
    const res = await ask(urls.cancel, form({ json: "1", list: S.id }));
    b.disabled = false;
    if (!S || S.stage !== "progress") return;
    say(res.message || res.error);
    if (window.ReplaceProgress) window.ReplaceProgress.kick();
    follow(0);
  });
  const openKeys = (keys) => {
    const body = new URLSearchParams();
    keys.forEach((k) => body.append("key", k));
    open(body, { say: S.opts.say, done: S.opts.done, rename: S.rename, many: keys.length >= WIDE_FROM });
  };
  $("failed-open").addEventListener("click", () => {
    if (S.single) { openOne({ dataset: S.opts.single }, S.root, S.opts); return; }
    openKeys(S.last.failures.map((f) => f.key));
  });
  $("rest").addEventListener("click", () => { if (S.single) step(1); else if (S.rename) readOn(); else openKeys(S.rest); });

  // ─── Opening and closing ───────────────────────────────────────────────────
  const holdBar = (on) => { if (window.ReplaceProgress) window.ReplaceProgress.hold(on); };
  function stop() {
    if (!S) return;
    clearTimeout(S.timer);
    clearTimeout(diskTimer);
    S.stopper.abort();
    S = null;
  }
  panel.addEventListener("panel:beforeclose", (e) => {
    if (!S) return;
    if (S.escaped && Date.now() - S.escaped < 300) { e.preventDefault(); return; }   // the Esc that ended the editing
    const edited = S.stage === "edit" && !S.single ? S.items.filter(isEdited).length : 0;
    if (edited && !confirm(`Close without ${S.rename ? "renaming" : "replacing"}? ${edited === 1 ? "The name you changed is" : `The ${num(edited)} names you changed are`} lost.`)) e.preventDefault();
  });
  panel.addEventListener("close", () => { stop(); holdBar(false); drafts.clear(); $("list").replaceChildren(); });
  panel.querySelector("[data-panel-title]").tabIndex = -1;

  function openOne(btn, root, o) {
    const { key, encoded } = btn.dataset, body = new URLSearchParams({ key });
    const row = btn.closest ? btn.closest("tr") : null, place = row && row.querySelector(".entry-where");
    open(body, { ...o, root, single: { key, encoded, where: btn.dataset.where || (place ? place.textContent.trim() : "") } });
  }
  window.ReplacePanel = {
    attach(root, o) {                               // buttons are found by event delegation in root
      root.addEventListener("click", (e) => {
        const btn = e.target.closest("[data-replace]");
        if (!btn || panel.contains(btn)) return;
        e.preventDefault();
        openOne(btn, root, o);
      });
    },
    open: (body, o) => open(body, { ...o, many: body.getAll("key").length >= WIDE_FROM }),
    rename: (body, o) => open(body, { ...o, rename: true }),
  };
})();
