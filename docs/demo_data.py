"""
Demo data for the screenshots of the README and the wiki: a made-up library (Blender open
movies and invented shows), so no real titles end up in them. docs/screenshots.py sets up
the demo and runs this script; by hand:

    mkdir -p /tmp/demo/data /tmp/demo/lib/{Movies,Shows,Anime} /tmp/demo/out
    touch /tmp/demo/lib/{Movies,Shows,Anime}/.keep    # empty share folders count as offline
    # /tmp/demo/data/config.env: SHARE_1..3 = /tmp/demo/lib/{Movies,Shows,Anime},
    #   names Movies, Shows, Anime; ENCODED_DIR=/tmp/demo/out; NOTE_DIR=""
    ENCODING_DATA_DIR=/tmp/demo/data python3 docs/demo_data.py
    ENCODING_DATA_DIR=/tmp/demo/data python3 webui.py --port 7980

ffprobe must be on PATH for the web UI (a stub is enough; the demo never scans),
otherwise the page shows a "ffprobe is not installed" notice. The script also puts finished
encodes into the output folder and an encode in progress (from a current worker, so the
Stop buttons show) into the data folder.
"""
import random
import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import encoding as enc  # noqa: E402

enc.apply_config(enc.load_config())
random.seed(7)
ages = random.Random(11)                      # own generator, so the codecs stay as before
SCANNED = datetime.now().replace(minute=0, second=0) - timedelta(hours=1)      # before the finished encodes, which are from now
LAST_SCAN, SCANNED = SCANNED.timestamp(), SCANNED.strftime("%Y-%m-%d %H:%M")
movies = ["Big Buck Bunny (2008)", "Sintel (2010)", "Tears of Steel (2012)", "Elephants Dream (2006)", "Cosmos Laundromat (2015)",
          "Spring (2019)", "Agent 327 (2017)", "Caminandes (2013)", "Glass Half (2015)", "Hero (2018)", "Coffee Run (2020)",
          "Sprite Fright (2021)", "Charge (2022)", "Wing It! (2023)", "The Daily Dweebs (2017)", "Pip (2018)",
          "Monkaa (2015)", "Dragon's Pass (2014)", "Iron Lighthouse (2011)", "Paper Rivers (2016)", "Quiet Harbor (2019)",
          "Northern Lights Express (2012)", "Salt and Copper (2021)", "The Long Field (2009)", "Midnight Orchard (2018)"]
shows = {"Northwind Station (2018)": 4, "The Glass Archive (2020)": 3, "Harbor Lights (2015)": 6, "Tin Garden (2022)": 2,
         "Low Tide (2017)": 5, "Comet Street (2019)": 3, "Paper Satellites (2021)": 2, "Blue Valley Rescue (2014)": 7}
anime = {"Sky Wanderers (2016)": 2, "Lantern Academy (2020)": 3, "Iron Bloom (2018)": 2, "Starfall Kitchen (2022)": 1}
profiles = [("hevc", 1920, 1080, 2_600_000), ("h264", 1920, 1080, 9_000_000), ("h264", 1280, 720, 4_500_000),
            ("hevc", 3840, 2160, 14_000_000), ("av1", 1920, 1080, 2_200_000), ("mpeg4", 720, 400, 1_600_000), ("vc1", 1920, 1080, 15_000_000)]
infos = {}
def add(key, dur, weights):
    codec, w, h, br = random.choices(profiles, weights)[0]
    br = int(br * random.uniform(0.75, 1.3))
    status = "h265" if codec in enc.OPTIMIZED_CODECS else random.choices(["offer", "queued", "waiting"], [90, 6, 4])[0]
    infos[key] = {"key": key, "size": int(br / 8 * dur), "mtime": 1.7e9, "video_codec": codec, "width": w, "height": h,
                  "duration": dur, "bitrate": br, "probed_at": SCANNED, "probe_error": None, "status": status,
                  "added": LAST_SCAN - ages.uniform(0.1, 400) * 86400}
for m in movies:
    add(f"share1/{m}/{m.split(' (')[0]} {m[-6:]} 1080p.mkv", random.uniform(5400, 8400), [35, 40, 8, 6, 4, 3, 4])
for prefix, lib, weights in (("share2", shows, [30, 45, 12, 2, 3, 6, 2]), ("share3", anime, [50, 30, 10, 0, 8, 2, 0])):
    for s, seasons in lib.items():
        name = s.split(" (")[0].replace(" ", ".")
        bias = random.random()
        for season in range(1, seasons + 1):
            for ep in range(1, random.randint(8, 13)):
                w = [x * (2 if (i in (0, 4)) == (bias > 0.5) else 1) for i, x in enumerate(weights)]
                add(f"{prefix}/{s}/Season {season:02d}/{name}.S{season:02d}E{ep:02d}.1080p.WEB.h264-NTB.mkv", random.uniform(1300, 2700), w)
enc.save_files(infos)
st = enc.load_state(); st["last_scan"] = SCANNED; enc.save_state(st)
import sqlite3
with sqlite3.connect(enc.DB_FILE) as con:
    for p in ("share1", "share2", "share3"):
        con.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"share_scan:{p}", SCANNED))
# For the phone screenshot (docs/screenshot-phone.png, Status page): a finished encode for
# every file awaiting review (sparse files, they take no disk space) and an encode in progress
out = enc.first_existing(enc.ENCODED_CANDIDATES)
for key, info in infos.items():
    if info["status"] == "waiting":
        with open(out / key.rsplit("/", 1)[-1], "wb") as f:
            f.truncate(int(info["size"] * 0.42))
        # and its original in the library: the Replace panel looks whether it is still there
        share, rel = key.split("/", 1)
        original = Path(enc.first_existing(enc.ROOT_CANDIDATES[share])) / rel
        original.parent.mkdir(parents=True, exist_ok=True)
        with open(original, "wb") as f:
            f.truncate(info["size"])
logs = enc.DATA_DIR / "logs"
logs.mkdir(exist_ok=True)
current = next(k for k in infos if k.startswith("share1/Sintel "))
# The run it belongs to: two finished files, the current one, then everything queued
review = [k for k, i in infos.items() if i["status"] == "waiting"]
run = review[:2] + [current] + [k for k, i in infos.items() if i["status"] == "queued"]
(enc.DATA_DIR / "processing").mkdir(exist_ok=True)
(enc.DATA_DIR / "processing" / "batch-demo.txt").write_text("".join(f"{k}\n" for k in run))
(logs / "run.txt").write_text("batch-demo.txt\n")
preset = enc.CONFIG["DEFAULT_PRESET"]
encoded = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
(logs / "results.tsv").write_text("".join(f"{encoded}\tOK\t{k}\n" for k in review))
(logs / "encodes.tsv").write_text("".join(f"{encoded}\t{k}\t{preset}\trf22\n" for k in review))
(logs / "current.txt").write_text(f"{current}\t3\t{len(run)}\t{int(LAST_SCAN)}\n")
(enc.WORKER_LOCK).mkdir(exist_ok=True)              # a current worker: the Pause and Stop buttons show
(enc.WORKER_LOCK / "stoppable").touch()
(enc.WORKER_LOCK / "pausable").touch()
(logs / "progress.log").write_text("Encoding: task 1 of 1, 64.20 % (41.80 fps, avg 38.60 fps, ETA 00h07m12s)\r")
print(len(infos), "demo files")
