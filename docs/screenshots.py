"""
Takes the screenshots of the README (docs/screenshot-*.png) and the wiki (images/ in the wiki
repository) from a demo instance with the made-up library of docs/demo_data.py, so no real
titles or paths end up in them.

    python3 docs/screenshots.py                       # all of them
    python3 docs/screenshots.py --only stats,replace-panel
    python3 docs/screenshots.py --list                # their names and files

Needs the web UI's packages (requirements.txt) and Playwright with Chromium and WebKit
(pip install playwright && playwright install chromium webkit). The demo runs in a temporary
folder on a free port and is removed afterwards; ffprobe is replaced by a stub, the demo
never scans. Whenever a page shown here changes visually, run it again for that page and
commit the README images or push the wiki.
"""
import argparse
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlencode

from playwright.sync_api import sync_playwright

REPO = Path(__file__).resolve().parent.parent
USER, PASSWORD = "demo", "demo-pass-123"
DESKTOP = {"viewport": {"width": 1280, "height": 800}, "device_scale_factor": 1.5, "color_scheme": "dark",
           "reduced_motion": "reduce"}           # nothing is caught halfway through an animation
WIDE = dict(DESKTOP, viewport={"width": 1440, "height": 900})      # room for the default columns of the lists
PHONE = {"viewport": {"width": 390, "height": 844}, "device_scale_factor": 3, "has_touch": True, "color_scheme": "dark",
         "reduced_motion": "reduce"}


# ─── Demo instance ────────────────────────────────────────────────────────────

def make_demo(root):
    lib = root / "lib"
    for name in ("Movies", "Shows", "Anime"):
        (lib / name).mkdir(parents=True)
        (lib / name / ".keep").touch()                  # an empty share folder counts as offline
    for name in ("data", "out", "bin"):
        (root / name).mkdir()
    (root / "data" / "config.env").write_text("".join(
        f'SHARE_{n}="{lib / name}"\nSHARE_{n}_NAME="{name}"\n' for n, name in enumerate(("Movies", "Shows", "Anime"), 1))
        + f'ENCODED_DIR="{root / "out"}"\nNOTE_DIR=""\n')
    stub = root / "bin" / "ffprobe"
    # every file reads as HEVC, so Replace… suggests x265 names (the demo never scans)
    stub.write_text("#!/bin/sh\necho '{\"streams\": [{\"codec_name\": \"hevc\", \"width\": 1920, \"height\": 1080}]}'\n")
    stub.chmod(0o755)
    env = dict(os.environ, ENCODING_DATA_DIR=str(root / "data"), PATH=f"{root / 'bin'}:{os.environ['PATH']}")
    subprocess.run([sys.executable, str(REPO / "docs" / "demo_data.py")], env=env, check=True, stdout=subprocess.DEVNULL)
    return env


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def start_web(env, port, log):
    proc = subprocess.Popen([sys.executable, str(REPO / "webui.py"), "--port", str(port)], env=env,
                            stdout=log, stderr=subprocess.STDOUT)
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=1)
            return proc
        except OSError:
            time.sleep(0.2)
    proc.terminate()
    raise SystemExit("The demo web UI didn't start.")


def replace_jobs(data, keys):
    """A replace in every stage for the progress bar: two done, one moving, three waiting."""
    start = datetime.now() - timedelta(seconds=40)
    for n, key in enumerate(keys[:6]):
        job_id = (start + timedelta(seconds=n)).strftime("%Y%m%d-%H%M%S-%f")
        name = key.rsplit("/", 1)[-1]
        job = {"id": job_id, "key": key, "encoded": name, "new_name": name.replace("h264", "x265"),
               "keep_original": True, "requested": (start + timedelta(seconds=n)).strftime("%Y-%m-%d %H:%M:%S")}
        if n < 2:
            folder = data / "replace-done"
            job.update(state="done", message="Replaced.", new_key=key.rsplit("/", 1)[0] + "/" + job["new_name"],
                       finished=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), synced=True)
        else:
            folder = data / ("replace-running" if n == 2 else "replace")
        folder.mkdir(exist_ok=True)
        (folder / f"{job_id}.json").write_text(json.dumps(job))


def more_encodes(data, out, lib, count):
    """Finished encodes for `count` more files, so the Replace panel has a long list by folder."""
    shares = {f"share{n}": name for n, name in enumerate(("Movies", "Shows", "Anime"), 1)}
    with sqlite3.connect(data / "encoding.db") as con:
        rows = con.execute("SELECT key, size FROM files WHERE status = 'offer' AND key LIKE 'share2/%' ORDER BY key LIMIT ?", (count,)).fetchall()
    for key, size in rows:
        share, rel = key.split("/", 1)
        original = lib / shares[share] / rel
        original.parent.mkdir(parents=True, exist_ok=True)
        for path, length in ((original, size), (out / original.name, int(size * 0.42))):
            with open(path, "wb") as f:         # sparse files, they take no disk space
                f.truncate(length)


def scan_running(data, pid):
    """A scan in its ffprobe phase, as encoding.ScanProgress writes it."""
    now = time.time()
    (data / "logs" / "scan.json").write_text(json.dumps({
        "pid": pid, "started": now - 400, "shares": ["share1", "share2", "share3"], "phase": "probing",
        "expected": 411, "found": 411, "checked": 411, "to_probe": 160, "probed": 58, "probe_started": now - 95,
        "updated": now}))


def opaque_bars(pg):
    """Headless WebKit draws no blur behind the translucent bars, so content would show through."""
    pg.add_style_tag(content=".tabbar, .float-bar { background: var(--surface) !important; }")


# ─── Screenshots ──────────────────────────────────────────────────────────────

# The demo's shares are temporary folders, so the free space would be this machine's: made-up
# numbers instead (a NAS of 8 TB with 2.3 TB free), on the Stats card and in the line of numbers on Files
DEMO_DISK = """() => {
  for (const c of document.querySelectorAll('.disk-card')) {
    c.classList.remove('disk-low');
    c.querySelector('.value').textContent = '2.30 TB';
    const bar = c.querySelector('.meter > span');
    bar.className = 'viz-single'; bar.style.width = '71.3%';
    c.querySelectorAll('.sub').forEach((s, i) => i ? s.remove() : (s.className = 'sub', s.textContent = 'of 8.00 TB'));
  }
  document.querySelectorAll('.ln-disk').forEach((d, i) => {
    if (i) { d.remove(); return; }
    d.classList.remove('low');
    d.querySelectorAll('.badge').forEach((b) => b.remove());
    d.querySelector('dt').textContent = '';
    d.querySelector('dd').firstChild.data = '2.30 TB ';
    d.querySelector('.ln-total').textContent = ' of 8.00 TB';
    const bar = d.querySelector('.meter > span');
    bar.className = 'viz-single'; bar.style.width = '71.3%';
  });
  document.querySelector('.lib-numbers')?.classList.remove('many');
}"""
SEASON = "share2/Northwind Station (2018)/Season 02"


class Shots:
    def __init__(self, play, base, root, pid):
        self.play, self.base, self.data, self.pid = play, base, root / "data", pid
        self.out, self.lib = root / "out", root / "lib"
        self.browsers = {}

    def page(self, engine="chromium", **opts):
        if engine not in self.browsers:
            self.browsers[engine] = getattr(self.play, engine).launch()
        ctx = self.browsers[engine].new_context(**opts)
        pg = ctx.new_page()
        pg.set_default_timeout(120_000)         # the first look at HandBrakeCLI's abilities takes a while
        pg.goto(self.base + "/login")
        pg.fill("#user", USER)
        pg.fill("#password", PASSWORD)
        pg.click(".auth-form button")
        pg.wait_for_load_state("networkidle")
        return pg

    def go(self, pg, path, wait=600):
        pg.goto(self.base + path)
        pg.wait_for_load_state("networkidle")
        pg.evaluate("document.fonts.ready")
        pg.evaluate(DEMO_DISK)
        pg.wait_for_timeout(wait)

    def settle(self, pg):
        pg.mouse.move(5, 5)                     # no hover tooltips
        pg.evaluate("window.scrollTo(0, 0)")
        pg.wait_for_timeout(400)

    def files_page(self, pg, folder="", **query):
        self.go(pg, "/files?" + urlencode({"folder": folder, **query}))
        pg.wait_for_selector("[data-content] .folder-view")

    def tick(self, pg, *names):
        for name in names:
            pg.locator("[data-file-rows] tr", has_text=name).locator('input[name="key"]').check()
        pg.wait_for_function("document.querySelector('[data-sel-sum]')?.textContent.trim()")   # counted by the server

    def ticked_season(self, pg):
        self.files_page(pg, SEASON)
        self.tick(pg, "Northwind.Station.S02E01", "Northwind.Station.S02E03", "Northwind.Station.S02E05")

    # README: docs/screenshot-files.png and docs/screenshot-phone.png (sizes in CLAUDE.md)
    def readme_files(self, out):
        pg = self.page(**dict(DESKTOP, viewport={"width": 1440, "height": 1040}))
        self.ticked_season(pg)
        self.settle(pg)
        pg.screenshot(path=out)

    def readme_phone(self, out):
        pg = self.page("webkit", **PHONE)
        self.go(pg, "/status?view=review")
        opaque_bars(pg)
        pg.screenshot(path=out)

    # Wiki: Web-UI
    def files(self, out):
        pg = self.page(**WIDE)
        self.files_page(pg, "share2/Northwind Station (2018)")
        self.settle(pg)
        pg.screenshot(path=out)

    def files_filters(self, out):
        pg = self.page(**WIDE)
        self.files_page(pg, "", codec="group:other", status="offer", f=1)
        pg.locator(".files-tools [data-filter-toggle]").click()
        pg.wait_for_selector("[data-filter-fold].open")
        self.settle(pg)
        pg.screenshot(path=out)

    def files_review(self, out):
        pg = self.page(**WIDE)
        self.ticked_season(pg)
        self.files_page(pg, "share2/Harbor Lights (2015)")
        pg.locator('.fr-row input[name="folder"]').first.check()
        self.files_page(pg, "share1", sub=1)
        self.tick(pg, "Glass Half", "Midnight Orchard")
        pg.locator("[data-review-toggle]").click()
        pg.wait_for_selector("[data-review-list] li")
        self.settle(pg)
        pg.screenshot(path=out)

    def files_phone(self, out):
        pg = self.page("webkit", **PHONE)
        self.files_page(pg, "share2/Harbor Lights (2015)/Season 01")
        opaque_bars(pg)
        pg.screenshot(path=out)

    def status(self, out):
        pg = self.page(**WIDE)
        self.go(pg, "/status?view=review")
        self.settle(pg)
        pg.screenshot(path=out)

    def stats(self, out):
        pg = self.page(**DESKTOP)
        self.go(pg, "/stats")
        for _ in range(20):                     # facts about free space would show this machine's disk, some others are dull
            fact = pg.locator(".fun-fact").text_content() or ""
            if "free space" not in fact and "encoded" not in fact:
                break
            self.go(pg, "/stats")
        self.settle(pg)
        pg.screenshot(path=out)

    def settings(self, out):
        pg = self.page(**DESKTOP)
        self.go(pg, "/settings/replace")
        self.settle(pg)
        pg.locator(".field .info-btn").first.click()
        pg.wait_for_timeout(300)
        pg.screenshot(path=out)

    # Wiki: Web-UI, the themes (this browser's choice in localStorage, like "Use the chosen theme in this browser only")
    def theme(self, out, style):
        pg = self.page(**DESKTOP)
        pg.evaluate(f"localStorage.setItem('style', '{style}')")
        self.go(pg, "/status?view=review")
        self.settle(pg)
        pg.screenshot(path=out)

    def theme_retro(self, out):
        self.theme(out, "retro")

    def theme_millennium(self, out):
        self.theme(out, "millennium")

    # Wiki: Presets
    def preset_editor(self, out):
        pg = self.page(**DESKTOP)
        self.go(pg, "/presets")
        pg.locator("a[href^='/presets/']").filter(has_text="1080p").first.click()
        pg.wait_for_load_state("networkidle")
        pg.locator("button[data-tab='Video']").click()
        pg.wait_for_timeout(300)
        self.settle(pg)
        pg.screenshot(path=out)

    # Wiki: Replacing-Originals
    def replace_panel(self, out):
        pg = self.page(**DESKTOP)
        self.go(pg, "/status?view=review")
        pg.locator("button[data-replace]").first.click()
        pg.wait_for_function("document.querySelector('[data-rpl-one-hint]').textContent.startsWith('Suggested')")
        pg.mouse.move(5, 5)
        pg.wait_for_timeout(400)
        pg.screenshot(path=out)

    def replace_many(self, out):
        more_encodes(self.data, self.out, self.lib, 110)
        pg = self.page(**WIDE)
        self.go(pg, "/status?view=review")
        pg.locator("[data-bulk-replace-all]").click()
        pg.wait_for_function("document.querySelector('[data-rpl-names-text]').textContent.startsWith('All names')")
        pg.mouse.move(5, 5)
        pg.wait_for_timeout(400)
        pg.screenshot(path=out)

    def replace_progress(self, out):
        with sqlite3.connect(self.data / "encoding.db") as con:
            keys = [k for (k,) in con.execute("SELECT key FROM files WHERE status = 'waiting' ORDER BY key")]
        replace_jobs(self.data, keys)
        pg = self.page(**DESKTOP)
        self.go(pg, "/status?view=review")
        pg.wait_for_selector("[data-rp-fold].open")
        pg.locator("[data-rp-toggle]").click()
        pg.wait_for_selector("[data-rp-list] li")
        self.settle(pg)
        pg.locator("[data-rp]").screenshot(path=out)

    # Wiki: Scanning
    def scan_progress(self, out):
        scan_running(self.data, self.pid)
        pg = self.page(**DESKTOP)
        self.go(pg, "/status")
        pg.locator("#scan").scroll_into_view_if_needed()
        pg.mouse.move(5, 5)
        pg.wait_for_timeout(400)
        pg.locator("#scan").screenshot(path=out)
        (self.data / "logs" / "scan.json").unlink()

    def close(self):
        for b in self.browsers.values():
            b.close()


# name → (method, folder: "readme" or "wiki", file name); the order matters: replace-many, scan-progress
# and replace-progress leave state behind that would show on later screenshots
SHOTS = {
    "readme-files": ("readme_files", "readme", "screenshot-files.png"),
    "readme-phone": ("readme_phone", "readme", "screenshot-phone.png"),
    "files": ("files", "wiki", "web-ui-files.png"),
    "files-filters": ("files_filters", "wiki", "web-ui-files-filters.png"),
    "files-review": ("files_review", "wiki", "web-ui-files-review.png"),
    "files-phone": ("files_phone", "wiki", "web-ui-files-phone.png"),
    "status": ("status", "wiki", "web-ui-status.png"),
    "stats": ("stats", "wiki", "web-ui-stats.png"),
    "settings": ("settings", "wiki", "web-ui-settings.png"),
    "theme-retro": ("theme_retro", "wiki", "web-ui-theme-retro.png"),
    "theme-millennium": ("theme_millennium", "wiki", "web-ui-theme-millennium.png"),
    "preset-editor": ("preset_editor", "wiki", "preset-editor.png"),
    "replace-panel": ("replace_panel", "wiki", "replace-panel.png"),
    "scan-progress": ("scan_progress", "wiki", "scan-progress.png"),
    "replace-many": ("replace_many", "wiki", "replace-many.png"),
    "replace-progress": ("replace_progress", "wiki", "replace-progress.png"),
}


def main():
    ap = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    ap.add_argument("--only", help="comma-separated names (see --list)")
    ap.add_argument("--wiki", default=str(REPO.parent / "handlebreaks.wiki" / "images"), help="folder for the wiki images")
    ap.add_argument("--list", action="store_true", help="list the screenshots and exit")
    args = ap.parse_args()
    if args.list:
        for name, (_, where, file) in SHOTS.items():
            print(f"{name:18} {where}/{file}")
        return
    names = args.only.split(",") if args.only else list(SHOTS)
    unknown = [n for n in names if n not in SHOTS]
    if unknown:
        raise SystemExit(f"Unknown: {', '.join(unknown)} (see --list)")
    folders = {"readme": REPO / "docs", "wiki": Path(args.wiki)}
    if any(SHOTS[n][1] == "wiki" for n in names):
        folders["wiki"].mkdir(parents=True, exist_ok=True)

    root = Path(tempfile.mkdtemp(prefix="handlebreaks-demo-"))
    proc = None
    try:
        env = make_demo(root)
        subprocess.run([sys.executable, "-c", f"import auth; auth.set_account({USER!r}, {PASSWORD!r})"],
                       cwd=REPO, env=env, check=True)
        port = free_port()
        with open(root / "web.log", "w") as log:
            proc = start_web(env, port, log)
            with sync_playwright() as play:
                shots = Shots(play, f"http://127.0.0.1:{port}", root, proc.pid)
                try:
                    for name in (n for n in SHOTS if n in names):
                        method, where, file = SHOTS[name]
                        out = folders[where] / file
                        getattr(shots, method)(str(out))
                        print(f"{name:18} {out}")
                finally:
                    shots.close()
    finally:
        if proc:
            proc.terminate()
            proc.wait(10)
        shutil.rmtree(root, ignore_errors=True)


if __name__ == "__main__":
    main()
