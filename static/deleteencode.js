// Delete finished encodes (templates/_delete_encode_panel.html), Status and Files pages: the bin of a row
// ([data-delete-encode]) and "Delete selected…" ([data-delete-encodes-selected]) open the side panel with
// a tick per file; the encodes are deleted for good, the files can be queued again with another preset.
// The server names each file's encode (POST /encodes/list) and which ones must stay; what is sent back
// (POST /encodes/delete) carries the mark of the encode shown, so a newer one is never deleted unseen.
// Afterwards window.onEncodeDeleted(result) lets the page show the message and refresh its lists.
(function () {
  const panel = document.getElementById("delete-panel");
  if (!panel) return;
  const urls = JSON.parse(document.getElementById("delete-urls").textContent);
  const $ = (name) => panel.querySelector(`[data-de-${name}]`);
  const PAGE = 50, title = panel.querySelector("[data-panel-title]"), ok = $("ok"), preset = $("preset");
  const num = (n) => n.toLocaleString();
  let S = null;                                     // {items, shown, busy}, null while the panel is closed
  title.tabIndex = -1;

  const setText = (el, text) => { if (el.textContent !== text) el.textContent = text; };
  function make(tag, cls, text) {
    const el = document.createElement(tag);
    if (cls) el.className = cls;
    if (text) el.textContent = text;
    return el;
  }
  function breakable(el, text) {                    // places to break after . _ - (like the wbr filter)
    text.split(/(?<=[._-])(?=\S)/).forEach((part, i) => { if (i) el.append(document.createElement("wbr")); el.append(part); });
    return el;
  }
  async function ask(url, body) {
    try {
      const r = await fetch(url, { method: "POST", body, headers: { Accept: "application/json" } });
      return (await r.json().catch(() => null)) || { ok: false, message: `That didn't work (error ${r.status}). Reload the page and try again.` };
    } catch (e) { return { ok: false, message: "The server can't be reached. Try again." }; }
  }

  // ─── Rows ──────────────────────────────────────────────────────────────────
  function row(it, i) {
    const li = make("li"), label = make("label", "de-row"), box = make("input"), text = make("span", "de-text");
    box.type = "checkbox";
    box.dataset.i = i;
    box.checked = it.take;
    box.disabled = !!it.blocked || !S.ready;
    if (it.where) text.append(make("span", "rr-where", it.where));
    text.append(breakable(make("strong"), it.key.split("/").pop()));
    if (it.preset) text.append(make("span", "de-note", `Encoded with ${it.preset}`));
    if (it.blocked) text.append(make("span", "de-note is-blocked", it.blocked));
    label.append(box, text, make("span", "de-size", it.size ? window.Rows.size(it.size) : ""));
    li.append(label);
    li.title = it.key;
    return li;
  }
  function renderRows() {
    const have = $("list").children.length;
    $("list").append(...S.items.slice(have, S.shown).map((it, i) => row(it, have + i)));
    const left = S.items.length - S.shown;
    $("more").hidden = left <= 0;
    setText($("more"), `Show ${num(Math.min(left, PAGE))} more of ${num(S.items.length)}`);
  }

  const chosen = () => S.items.filter((it) => it.take);
  function update() {
    const take = chosen(), blocked = S.items.filter((it) => it.blocked).length, again = $("requeue").checked;
    const encodes = new Map(take.map((it) => [it.encoded, it.size]));      // (two files of one name share an encode)
    const n = encodes.size;
    const bytes = [...encodes.values()].reduce((a, b) => a + b, 0);
    if (S.ready) {
      setText($("what"), (n ? `${num(n)} finished encode${n === 1 ? "" : "s"}, ${window.Rows.size(bytes)}.` : "No encode is chosen.")
        + (S.items.length === 1 ? " The original in the library isn't touched." : " The originals in the library aren't touched.")
        + (blocked && S.items.length > 1 ? ` ${num(blocked)} of the files can't be deleted, see the end of the list.` : ""));
    }
    setText(title, n > 1 ? `Delete ${num(n)} encodes` : S.items.length === 1 ? "Delete the encode" : n ? "Delete 1 encode" : "Delete encodes");
    setText(ok, S.busy ? "Deleting…" : `${S.items.length === 1 ? "Delete the encode" : `Delete ${num(n)} encode${n === 1 ? "" : "s"}`}${again ? " and queue again" : ""}`);
    ok.disabled = !S.ready || S.busy || !n;
    setText($("msg"), n > 1 ? "The encodes are deleted permanently." : "The encode is deleted permanently.");
    preset.disabled = !again;
    if (again && window.sharePresetFor) window.sharePresetFor(preset, take.map((it) => it.key));
    window.Rows.fold($("preset-field"), again);
  }
  function fail(text) {
    $("error").hidden = !text;
    setText($("error"), text || "");
    $("msg").hidden = !!text;
  }

  // ─── Opening ───────────────────────────────────────────────────────────────
  // keys: the files whose encodes are deleted; known: {encoded, preset, where} of a single row
  async function open(keys, known = {}) {
    if (!keys.length) return;
    const out = S ? new Set(S.items.filter((it) => !it.take && !it.blocked).map((it) => it.key)) : new Set();
    const mine = S = { ready: false, busy: false, shown: PAGE, items: keys.length === 1 ? [{ key: keys[0], take: true, size: 0, ...known }] : [] };
    $("list").replaceChildren();
    if (!panel.open) {
      panel.querySelector('input[name="de-requeue"][value="0"]').checked = true;
      preset.value = "";
      $("preset-field").classList.remove("open");
      fail("");
      window.SidePanel.open(panel, { size: "sm", focus: title });
      panel.querySelector(".sp-body").scrollTop = 0;
    }
    setText($("what"), "Looking for the finished encodes…");
    renderRows();
    update();
    const body = new URLSearchParams({ csrf: urls.csrf });
    keys.forEach((k) => body.append("key", k));
    const res = await ask(urls.list, body);
    if (S !== mine) return;
    if (!res.items) { fail(res.message); setText($("what"), ""); return; }
    S.items = res.items.map((it) => ({ ...it, take: !it.blocked && !out.has(it.key) })).sort((a, b) => !!a.blocked - !!b.blocked);
    S.ready = true;
    $("list").replaceChildren();
    renderRows();
    $("then").disabled = !S.items.some((it) => !it.blocked);
    update();
  }

  $("list").addEventListener("change", (e) => {
    const it = S.items[e.target.dataset.i];
    S.items.forEach((x, i) => {                     // files that share an encode go together
      if (x.encoded !== it.encoded || x.blocked) return;
      x.take = e.target.checked;
      const box = $("list").querySelector(`[data-i="${i}"]`);
      if (box) box.checked = x.take;
    });
    fail("");
    update();
  });
  $("more").addEventListener("click", () => {
    const first = S.shown;
    S.shown += PAGE;
    renderRows();
    const box = $("list").querySelector(`[data-i="${first}"]`);
    if (box) box.focus({ preventScroll: true });
  });
  panel.querySelectorAll('input[name="de-requeue"]').forEach((r) => r.addEventListener("change", () => {
    update();
    if (r.value === "1") setTimeout(() => $("preset-field").scrollIntoView({ block: "nearest", behavior: window.Motion.reduced() ? "instant" : "smooth" }), window.Motion.ms("--dur-fold") + 30);
  }));
  panel.addEventListener("panel:beforeclose", (e) => { if (S && S.busy) e.preventDefault(); });      // the answer comes at once
  panel.addEventListener("close", () => { S = null; });

  ok.addEventListener("click", async () => {
    const take = S && !S.busy ? chosen() : [];
    if (!take.length) return;
    const again = $("requeue").checked, body = new URLSearchParams({ csrf: urls.csrf, requeue: again ? "1" : "0", preset: again ? preset.value : "" });
    take.forEach((it) => { body.append("key", it.key); body.append("mark", it.mark); });
    S.busy = true;
    fail("");
    update();
    const res = await ask(urls.delete, body);
    S.busy = false;
    if (!res.ok) {                                  // nothing was deleted: say why and show how it is now
      const keys = S.items.map((it) => it.key);
      fail(res.message);
      await open(keys);
      return;
    }
    window.SidePanel.close(panel);
    if (window.onEncodeDeleted) window.onEncodeDeleted(res);
  });

  // Delegated: the lists of both pages change in place, so the buttons may come later
  document.addEventListener("click", (e) => {
    const btn = e.target.closest && e.target.closest("[data-delete-encode], [data-delete-encodes-selected]");
    if (!btn) return;
    e.preventDefault();
    if (btn.matches("[data-delete-encodes-selected]")) { open(window.selectedStatusKeys()); return; }
    const tr = btn.closest("tr"), where = tr && tr.querySelector(".entry-where");
    open([btn.dataset.key], { encoded: btn.dataset.encoded, preset: btn.dataset.preset, where: where ? where.textContent.trim() : "" });
  });
})();
