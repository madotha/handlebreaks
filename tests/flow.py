#!/usr/bin/env python3
"""Tests of the parts that can lose files: replacing, cancelling, the queue and stopping the
worker. Everything runs on throwaway files in a temporary folder, with the real encode.sh and
HandBrakeCLI, never on an install's data. Stops at the first failure, riskiest tests first.

Part of the image workflow (.github/workflows/docker.yml). By hand, with the code of this folder:
    docker run --rm --entrypoint python3 -v "$PWD:/src:ro" -e PYTHONDONTWRITEBYTECODE=1 \\
        ghcr.io/madotha/handlebreaks:4 /src/tests/flow.py
"""
import contextlib
import hashlib
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

# the folder with encoding.py: given (the image's /app), else the one above tests/
APP = Path(sys.argv[1] if len(sys.argv) > 1 else Path(__file__).parent.parent).resolve()
ROOT = Path(tempfile.mkdtemp(prefix="handlebreaks-test-"))
DATA, MOVIES, OUT = ROOT / "data", ROOT / "movies", ROOT / "encoded"
for d in (DATA, MOVIES, OUT):
    d.mkdir()
(DATA / "config.env").write_text(f'SHARE_1="{MOVIES}"\nENCODED_DIR="{OUT}"\nDEFAULT_PRESET=""\n')
os.environ["ENCODING_DATA_DIR"] = str(DATA)
os.environ.pop("ENCODING_DB_FILE", None)
sys.path.insert(0, str(APP))
import encoding as enc  # noqa: E402  (needs ENCODING_DATA_DIR)
import replacelist  # noqa: E402

enc.apply_config(enc.load_config())


def check(ok, what):
    if not ok:
        raise AssertionError(what)


def put(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path


def movie(name):
    """A fresh "original" and its "encode"; returns (key, original, encode)."""
    return f"share1/{name}/{name}.h264.mkv", put(MOVIES / name / f"{name}.h264.mkv", "original"), \
        put(OUT / f"{name}.h264.mkv", "encode")


def fresh_library():
    for d in (MOVIES, OUT):
        shutil.rmtree(d)
        d.mkdir()


def replace_jobs():
    with contextlib.redirect_stdout(io.StringIO()):
        enc.run_replace_jobs()


def raw_job(key, encoded, new_name):
    """A job file written past request_replace()'s checks: the worker must check again."""
    enc.REPLACE_DIR.mkdir(exist_ok=True)
    put(enc.REPLACE_DIR / "1-1.json", json.dumps(
        {"id": "1-1", "key": key, "encoded": encoded, "new_name": new_name, "keep_original": True}))
    return "1-1"


# ─── Replacing originals ───────────────────────────────────────────────────────
def replace_new_name():
    key, original, encode = movie("New")
    subtitle = put(original.with_name("New.h264.de.srt"), "subtitle")
    job = enc.request_replace(key, encode.name, "New.x265.mkv")
    replace_jobs()
    check(enc.replace_status(job)["state"] == "done", enc.replace_status(job))
    check((original.parent / "New.x265.mkv").read_text() == "encode", "the encode isn't in the library")
    check((OUT / ".replaced/New/New.h264.mkv").read_text() == "original", "the original wasn't kept")
    check(not original.exists() and not encode.exists(), "a file was left behind")
    check(not subtitle.exists() and (original.parent / "New.x265.de.srt").exists(), "the subtitle wasn't renamed")


def replace_same_name():
    key, original, encode = movie("Same")
    enc.request_replace(key, encode.name, original.name)
    replace_jobs()
    check(original.read_text() == "encode", "the encode isn't in the library")
    check((OUT / ".replaced/Same/Same.h264.mkv").read_text() == "original", "the original wasn't kept")
    check([f.name for f in original.parent.iterdir()] == [original.name], "a temporary file was left behind")


def replace_never_overwrites():
    key, original, encode = movie("Taken")
    other = put(original.with_name("Taken.x265.mkv"), "other")
    job = enc.request_replace(key, encode.name, other.name)
    replace_jobs()
    check(enc.replace_status(job)["state"] == "failed", "should have failed")
    check([f.read_text() for f in (other, original, encode)] == ["other", "original", "encode"], "a file changed")


def replace_rolls_back():
    for name, new_name in (("Undo", "Undo.x265.mkv"), ("UndoSame", "UndoSame.h264.mkv")):
        key, original, encode = movie(name)
        job = enc.request_replace(key, encode.name, new_name)
        move, link = enc.move_file, enc.os.link

        def broken(src, dst, **kw):
            if ".replaced" in str(dst):
                raise OSError("disk full")
            move(src, dst, **kw)

        def no_link(*a, **kw):
            raise OSError("no hard links here")
        enc.move_file, enc.os.link = broken, no_link
        try:
            replace_jobs()
        finally:
            enc.move_file, enc.os.link = move, link
        check(enc.replace_status(job)["state"] == "failed", "should have failed")
        check(original.read_text() == "original" and encode.read_text() == "encode", f"{name}: not undone")
        check(len(list(original.parent.iterdir())) == 1, f"{name}: a file was left in the library")


def replace_stays_in_the_share():
    key, original, encode = movie("Escape")
    outside = put(ROOT / "outside.mkv", "outside")
    for new_name in ("../../outside.mkv", "../x.mkv", ".hidden.mkv"):
        job = raw_job(key, encode.name, new_name)
        replace_jobs()
        check(enc.replace_status(job)["state"] == "failed", f"{new_name} was accepted")
    check(outside.read_text() == "outside" and original.read_text() == "original" and encode.exists(), "a file changed")


def cancelled_replace_moves_nothing():
    key, original, encode = movie("Cancel")
    job = enc.request_replace(key, encode.name, "Cancel.x265.mkv")
    check(enc.cancel_replace(job) is None, "couldn't be cancelled")
    replace_jobs()
    check(enc.replace_status(job)["state"] == "cancelled", enc.replace_status(job))
    check(original.read_text() == "original" and encode.read_text() == "encode", "a file moved")


def deleting_stays_in_its_folder():
    outside = put(ROOT / "outside.mkv", "outside")
    kept = put(OUT / ".replaced/Old/Old.mkv", "original")
    link = OUT / ".replaced/link.mkv"
    link.symlink_to(outside)
    enc.delete_kept(["../../outside.mkv", str(outside), "link.mkv"])
    enc.delete_encoded(["../outside.mkv", str(outside), ".replaced/Old/Old.mkv"])
    check(outside.exists() and kept.exists(), "a file outside the folder was deleted")
    enc.delete_kept(["Old/Old.mkv"])
    check(not kept.exists(), "the kept original wasn't deleted")
    link.unlink()


# ─── The Replace panel's lists (web UI) ────────────────────────────────────────
def panel_list(names, owner="me"):
    """Originals with their encodes in the database, and the list the panel would open for them."""
    fresh_library()
    keys, infos = [], {}
    for name in names:
        key, original, _ = movie(name)
        keys.append(key)
        infos[key] = {"key": key, "size": original.stat().st_size, "mtime": 1.0, "status": "waiting", "video_codec": "h264",
                      "width": 1, "height": 1, "duration": 1, "bitrate": 1, "probed_at": "x", "probe_error": None}
    enc.save_files(infos)
    encodes = replacelist.encodes(OUT)
    return keys, replacelist.create(owner, [(k, infos[k]["size"], encodes[replacelist.stem_of(k)]) for k in keys])


def started(result):
    """The jobs of start(); with an error there must be none at all."""
    waiting = list(enc.REPLACE_DIR.glob("*.json"))
    check(len(waiting) == len(result.get("jobs", ())), f"{len(waiting)} jobs after {result}")
    return bool(result.get("jobs"))


def panel_replaces_all_or_nothing():
    """One bad row stops all of them: a name on the disk, twice, invalid, files that changed or are gone."""
    keys, made = panel_list(["A", "B"])
    good, b, b_encode = (keys[0], "A.x265.mkv"), MOVIES / "B/B.h264.mkv", OUT / "B.h264.mkv"
    taken = put(MOVIES / "B/Taken.mkv", "other")

    def refused(name, what):
        result = replacelist.start(made, [good, (keys[1], name)], True)
        check(not started(result) and list(result.get("errors", {})) == [keys[1]], f"{what}: {result}")
    request = enc.request_replace                           # the disk is full after the first job

    def full(key, *args):
        if key == keys[1]:
            raise OSError("disk full")
        return request(key, *args)
    enc.request_replace = full
    try:
        check(not started(replacelist.start(made, [good, (keys[1], "B.x265.mkv")], True)), "only a part was started")
    finally:
        enc.request_replace = request
    refused(taken.name, "a name that is taken")
    refused("../A/B.x265.mkv", "a path")
    refused("B.x265.mp4", "another ending")
    b.write_text("a newer original")
    refused("B.x265.mkv", "an original that changed")
    b.unlink()
    refused("B.x265.mkv", "an original that is gone")
    b.write_text("original")
    item, probe = made.items[good[0]], enc.FFPROBE          # an encode ffprobe couldn't read, or hasn't yet: only with the original kept
    until = time.time() + 20
    while replacelist.changes(made)["busy"] and time.time() < until:
        time.sleep(.05)
    check(item["unread"] is True, "a broken encode counts as read")
    for state in (True, None):
        item["unread"] = state
        check(not started(replacelist.start(made, [good], False)), f"an encode that wasn't read (unread={state}) may delete its original")
    enc.FFPROBE = None
    check(not replacelist.unread_problem(item, False), "refused without ffprobe installed")
    enc.FFPROBE = probe
    b_encode.write_text("another encode")
    refused("B.x265.mkv", "an encode that changed")
    b_encode.unlink()
    refused("B.x265.mkv", "an encode that is gone")
    check(started(replacelist.start(made, [good], True)), "a valid file was refused")
    check("jobs" not in replacelist.start(made, [good], True), "started twice")
    other = replacelist.create("you", [(good[0], 8, replacelist.encodes(OUT)["a.h264"])])
    check("jobs" not in replacelist.start(other, [(good[0], "A.again.mkv")], True), "started again from another list")
    replace_jobs()
    check((MOVIES / "A/A.x265.mkv").read_text() == "encode" and taken.read_text() == "other", "the wrong file moved")


def panel_list_stays_its_own():
    """A list works only for its session and its files, and not for an encode of another file."""
    keys, made = panel_list(["Mine", "Other"], owner="me")
    check(replacelist.get(made.id, "me") is made, "the list isn't there")
    check(not replacelist.get(made.id, "you") and not replacelist.get(made.id, None), "another session got the list")
    made = replacelist.create("me", [(keys[0], 8, replacelist.encodes(OUT)["mine.h264"])])
    check(not started(replacelist.start(made, [(keys[1], "Other.x265.mkv")], True)), "a file outside the list was accepted")
    put(MOVIES / "Twin/Mine.h264.mkv", "original")          # the same name elsewhere; the encode was made from "Mine"
    (DATA / "logs").mkdir(exist_ok=True)
    put(enc.ENCODES_FILE, f"2026-01-01 10:00\t{keys[0]}\tp\trf20\n")
    twin = "share1/Twin/Mine.h264.mkv"
    enc.save_files({k: {"key": k, "size": 8, "mtime": 1.0, "status": "waiting", "video_codec": "h264", "width": 1, "height": 1,
                        "duration": 1, "bitrate": 1, "probed_at": "x", "probe_error": None} for k in (*keys, twin)})
    made = replacelist.create("me", [(twin, 8, replacelist.encodes(OUT)["mine.h264"])])
    check(not started(replacelist.start(made, [(twin, "Mine.x265.mkv")], True)), "another file's encode was accepted")
    # the REST API, without a list: the same checks, and all or none
    good, before = (keys[1], "Other.x265.mkv", True), set(enc.REPLACE_DIR.glob("*.json"))
    put(MOVIES / "Other/Taken.x265.mkv", "other")
    for bad in ((twin, "Mine.x265.mkv", True), (keys[1], "Taken.x265.mkv", True), (keys[1], "Again.x265.mkv", True)):
        errors, jobs = replacelist.start_direct([bad] if bad[1].startswith("Taken") else [good, bad])
        check(list(errors)[-1:] == [bad[0]] and not jobs and set(enc.REPLACE_DIR.glob("*.json")) == before, f"the API accepted {bad}")
    (MOVIES / "Other/Other.h264.mkv").rename(MOVIES / "Other/away")
    check(replacelist.start_direct([good])[0], "the API accepted an original that is gone")
    (MOVIES / "Other/away").rename(MOVIES / "Other/Other.h264.mkv")
    errors, jobs = replacelist.start_direct([good])
    check(not errors and len(jobs) == 1, f"the API refused a valid replace: {errors}")
    enc.cancel_replace(jobs[0][0])
    enc.ENCODES_FILE.unlink()


def panel_renames_all_or_nothing():
    """Language tags: only files the list found a name for, all of them or none; subtitles go along."""
    keys, _ = panel_list(["A", "B", "C"])
    for f in OUT.glob("*.mkv"):
        f.unlink()
    put(MOVIES / "A/A.h264.de.srt", "subtitle")
    probe, enc.probe_tracks = enc.probe_tracks, lambda path: {"error": None, "subs": [], "audio": [
        {"lang": lang, "commentary": False} for lang in ("ger", "eng")]} if path.name[0] != "C" else {"error": "broken"}
    made = replacelist.create_rename("me", keys)
    until = time.time() + 20
    while (now := replacelist.changes(made))["busy"] and time.time() < until:
        time.sleep(.05)
    enc.probe_tracks = probe
    names = {i["key"]: i["name"] for i in now["items"]}
    check(list(names) == keys[:2] and "german.dl" in names[keys[0]], f"{names}")
    check(replacelist.not_listed(made) == [("error", [keys[2]])], replacelist.not_listed(made))
    check(not replacelist.get(made.id, "you"), "another session got the list")
    good, encode = (keys[0], names[keys[0]]), OUT / "B.h264.mkv"

    def refused(row, what):
        check(not started(replacelist.start(made, [good, row])), what)
    refused((keys[2], "C.german.mkv"), "a file the list found no name for")
    refused(("share1/D/D.mkv", "D.german.mkv"), "a file outside the list")
    refused((keys[1], "B.h264.mkv"), "the name it has")
    refused((keys[1], "../A/B.mkv"), "a path")
    taken = put(MOVIES / "B/Taken.mkv", "other")
    refused((keys[1], taken.name), "a name that is taken")
    put(encode, "encode")
    refused((keys[1], names[keys[1]]), "a file whose encode awaits review")
    encode.unlink()
    job = enc.request_rename(keys[1], "B.other.mkv")
    check("errors" in replacelist.start(made, [good, (keys[1], names[keys[1]])]), "a file with an open job")
    enc.cancel_replace(job)
    check(started(replacelist.start(made, [good])), "a valid file was refused")
    replace_jobs()
    check(sorted(f.name for f in (MOVIES / "A").iterdir()) == ["A.german.dl.h264.de.srt", "A.german.dl.h264.mkv"]
          and taken.read_text() == "other", [f.name for f in (MOVIES / "A").iterdir()])


def deleting_encodes_checks_each():
    """Only the encode that was shown is deleted; one that is being replaced or whose file is queued stays."""
    keys, _ = panel_list(["Gone", "Newer", "Replaced", "Queued"])
    seen = {k: replacelist.encode_mark(e) for k in keys for e in [replacelist.encodes(OUT)[replacelist.stem_of(k)]]}
    put(OUT / "Newer.h264.mkv", "a newer encode")
    put(MOVIES / "Twin/Replaced.h264.mkv", "original")      # the same name elsewhere: it is the encode being replaced with
    twin = "share1/Twin/Replaced.h264.mkv"
    enc.save_files({k: {"key": k, "size": 8, "mtime": 1.0, "status": "waiting", "video_codec": "h264", "width": 1, "height": 1,
                        "duration": 1, "bitrate": 1, "probed_at": "x", "probe_error": None} for k in (*keys, twin)})
    job = enc.request_replace(keys[2], "Replaced.h264.mkv", "Replaced.x265.mkv")
    batch = put(enc.QUEUE_DIR / "batch-0-test.txt", keys[3] + "\n")
    done = replacelist.delete_encodes([*keys, twin, "share1/../outside.mkv"], seen={**seen, twin: seen[keys[2]]})
    check(done["deleted"] == keys[:1] and dict(done["skipped"]) == {keys[1]: "changed", keys[2]: "replace_pending", twin: "replace_pending",
          keys[3]: "queued", "share1/../outside.mkv": "unknown_key"}, done)
    check(sorted(f.name[0] for f in OUT.glob("*.mkv")) == ["N", "Q", "R"], "the wrong encode was deleted")
    check(all((MOVIES / k.split("/", 1)[1]).exists() for k in keys), "an original was deleted")
    batch.unlink()
    enc.cancel_replace(job)


# ─── Queue and worker (real encodes) ───────────────────────────────────────────
def clip(path, seconds, size="320x240"):
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"testsrc2=size={size}:rate=25", "-t", str(seconds),
                    "-c:v", "libx264", "-preset", "ultrafast", str(path)], check=True, stdin=subprocess.DEVNULL)
    return path


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def results():
    return {key: r[0] for key, r in enc.load_results().items()}


def scan():
    state = enc.load_state()
    with contextlib.redirect_stdout(io.StringIO()):
        enc.scan(state)


def queue_runs():
    fresh_library()
    good = clip(MOVIES / "Good/Good.h264.mkv", 1)
    removed = clip(MOVIES / "Removed/Removed.h264.mkv", 1)
    clip(MOVIES / "Done/Done.x265.mkv", 1)
    broken = put(MOVIES / "Broken/Broken.h264.mkv", "not a video")
    before = [digest(f) for f in (good, removed, broken)]
    scan()
    offered = set(enc.load_state()["last_offer"])
    check("share1/Good/Good.h264.mkv" in offered and "share1/Done/Done.x265.mkv" not in offered, f"offered: {offered}")
    keys = [f"share1/{n}/{n}.h264.mkv" for n in ("Broken", "Removed", "Good")]
    check(enc.write_batch(keys) == keys and enc.write_batch(keys) == [], "queued twice")
    check(enc.remove_queued([keys[1]]) == [keys[1]], "couldn't be removed from the queue")
    subprocess.run(["zsh", str(APP / "encode.sh")], check=True, timeout=300)
    check(results() == {keys[0]: "FAIL", keys[2]: "OK"}, f"results: {results()}")
    codec = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v", "-show_entries", "stream=codec_name", "-of", "csv=p=0",
                            str(OUT / "Good.h264.mkv")], capture_output=True, text=True).stdout.strip()
    check(codec == "hevc", f"the encode's codec: {codec or 'none'}")
    check([digest(f) for f in (good, removed, broken)] == before, "an original changed")
    check(not list((OUT / ".inprogress").iterdir()), "a partial file was left behind")
    check(not enc.queue_items() and not (DATA / ".lock").exists(), "the queue or the lock wasn't cleared")


def stopping_requeues():
    fresh_library()
    long, after = clip(MOVIES / "Long/Long.h264.mkv", 60, "1280x720"), clip(MOVIES / "After/After.h264.mkv", 1)
    before = digest(long), digest(after)
    keys = ["share1/Long/Long.h264.mkv", "share1/After/After.h264.mkv"]
    known = results()
    enc.write_batch(keys)
    worker = subprocess.Popen(["zsh", str(APP / "encode.sh")])
    try:
        partial = OUT / ".inprogress/Long.h264.mkv"
        end = time.time() + 60
        while not partial.exists() and worker.poll() is None and time.time() < end:
            time.sleep(.2)
        check(partial.exists(), "the encode didn't start")
        worker.send_signal(signal.SIGTERM)
        worker.wait(timeout=60)
    finally:
        if worker.poll() is None:
            worker.kill()
    check([i["key"] for i in enc.queue_items()] == keys, f"in the queue: {[i['key'] for i in enc.queue_items()]}")
    check(all(i["batch"].parent == enc.QUEUE_DIR for i in enc.queue_items()), "the run wasn't put back into queue/")
    check(results() == known, "a stopped encode got a result")
    check(not partial.exists() and not (OUT / long.name).exists(), "a partial file was left behind")
    check((digest(long), digest(after)) == before, "an original changed")
    enc.remove_queued()


TESTS = [replace_never_overwrites, replace_rolls_back, replace_stays_in_the_share, deleting_stays_in_its_folder,
         replace_new_name, replace_same_name, cancelled_replace_moves_nothing, panel_replaces_all_or_nothing,
         panel_list_stays_its_own, panel_renames_all_or_nothing, deleting_encodes_checks_each, stopping_requeues, queue_runs]


def main():
    start = time.time()
    try:
        for test in TESTS:
            t = time.time()
            try:
                test()
            except Exception as e:
                print(f"FAILED  {test.__name__}: {type(e).__name__}: {e}")
                log = DATA / "logs/encode.log"
                if log.exists():
                    print("encode.log:\n" + log.read_text()[-3000:])
                return 1
            print(f"ok      {test.__name__} ({time.time() - t:.1f} s)", flush=True)
        print(f"{len(TESTS)} tests passed in {time.time() - start:.0f} s")
        return 0
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
