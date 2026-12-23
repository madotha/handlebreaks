// "Fix language tags…" (Files page, templates/_rename_dialog.html): asks the server for the files
// whose language tag doesn't match their audio, with the corrected names, lets you edit the names,
// then starts one rename job per file and waits for all of them. window.BulkRename.open(body, {say, done}).
(function () {
  const dialog = document.querySelector("[data-rename-dialog]");
  if (!dialog) return;
  const $ = (sel) => dialog.querySelector(sel);
  const rows = $("[data-b-rows]");
  const okBtn = $("[data-b-ok]");
  let opts = null;

  function row(item) {
    const dot = item.suggested.lastIndexOf(".");
    const tr = document.createElement("tr");
    tr.dataset.key = item.key;
    tr.innerHTML = '<td class="name"></td><td><div class="name-input"><textarea rows="1" required spellcheck="false" autocomplete="off" autocapitalize="off"></textarea>' +
      '<span></span></div><p class="small b-row-error" hidden></p></td>';
    tr.cells[0].textContent = item.short;
    tr.cells[0].title = item.key;
    const field = tr.querySelector("textarea");
    field.value = item.suggested.slice(0, dot);
    tr.fit = window.nameField(field, () => okBtn.click());
    tr.querySelector("span").textContent = item.suggested.slice(dot);
    if (item.languages) {                     // the audio languages behind the language tag
      const note = document.createElement("p");
      note.className = "small muted";
      note.textContent = item.languages;
      tr.cells[1].append(note);
    }
    return tr;
  }

  function showError(text) {
    $("[data-b-error]").textContent = text;
    $("[data-b-error]").hidden = !text;
  }

  // body: FormData with key/folder values (and filters), or all=1; o: {say(text, kind), done()}
  async function open(body, o) {
    opts = o;
    rows.innerHTML = "";
    $(".bulk-list").hidden = true;
    okBtn.disabled = true;
    showError("");
    $("[data-b-summary]").textContent = dialog.dataset.loading;
    body.set("csrf", dialog.dataset.csrf);
    if (window.returnFocusOnClose) window.returnFocusOnClose(dialog);
    dialog.showModal();
    let res;
    try {
      res = await (await fetch(dialog.dataset.previewUrl, { method: "POST", body })).json();
    } catch (e) {
      $("[data-b-summary]").textContent = "Couldn't load the list. Reload the page and try again.";
      return;
    }
    if (res.error) { $("[data-b-summary]").textContent = res.error; return; }
    const n = res.items.length;
    $("[data-b-summary]").textContent = res.summary;
    res.items.forEach((item) => rows.append(row(item)));
    $(".bulk-list").hidden = !n;
    [...rows.children].forEach((tr) => tr.fit());      // heights need the rows to be visible
    okBtn.disabled = !n;
  }

  async function submit(e) {
    e.preventDefault();
    const body = new FormData();
    body.append("csrf", dialog.dataset.csrf);
    const trs = [...rows.children];
    trs.forEach((tr) => {
      body.append("key", tr.dataset.key);
      body.append("new_name", tr.querySelector("textarea").value.trim() + tr.querySelector("span").textContent);
      tr.querySelector(".b-row-error").hidden = true;
    });
    okBtn.disabled = true;
    const r = await fetch(dialog.dataset.submitUrl, { method: "POST", body, headers: { Accept: "application/json" } });
    const res = await r.json();
    okBtn.disabled = false;
    if (res.errors || res.error) {
      showError(res.error || `Some names need a change (marked below). Nothing was renamed yet.`);
      trs.forEach((tr) => {
        const msg = res.errors && res.errors[tr.dataset.key];
        const p = tr.querySelector(".b-row-error");
        p.textContent = msg || "";
        p.hidden = !msg;
      });
      return;
    }
    dialog.close();
    await wait(res.jobs);
  }

  async function wait(jobs) {
    const left = new Map(jobs.map((j) => [j.status_url, j]));
    let ok = 0, cancelled = 0;
    const failed = [];
    if (window.ReplaceProgress) window.ReplaceProgress.kick();   // the progress bar shows how it goes
    for (let i = 0; i < 900 && left.size; i++) {    // up to ~30 minutes
      await new Promise((r) => setTimeout(r, 2000));
      for (const url of [...left.keys()]) {
        const st = await (await fetch(url)).json();
        if (st.state === "pending") continue;
        left.delete(url);
        if (st.state === "done") ok++;
        else if (st.state === "cancelled") cancelled++;
        else failed.push(st.message);
      }
    }
    if (left.size) {
      opts.say(`${ok} renamed; ${left.size} still waiting for the worker. Is it running? See the Status page.`, "error");
      return;
    }
    if (failed.length) opts.say(`${failed.length} of ${jobs.length} renames failed: ${failed.join(" ")}`, "error");
    else if (cancelled) opts.say(`${ok} renamed, ${cancelled} cancelled.`, "ok");
    if (ok || cancelled) setTimeout(() => opts.done(), 2500);
  }

  okBtn.addEventListener("click", submit);
  window.BulkRename = { open };
})();
