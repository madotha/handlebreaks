"""
The lists behind the web UI's Replace panel (static/replacepanel.js): the chosen originals with their
finished encodes. A list answers at once; the suggested names (ffprobe) and what is on the disk are
filled in by a few threads meanwhile, and the panel asks for what changed. Submitting checks every
row again and creates either a job for each of them or none at all.

What keeps files safe here:
- A list belongs to the session that opened it (owner) and holds keys from the database with their
  encodes from the output folder. Only its files can be replaced with it, with the very encode shown.
- check() is what the REST API uses too. start() adds what only the panel checks: the encode and the
  original are still the files shown, the encode wasn't made from another file, and no file with the
  new name is in the folder. An encode ffprobe couldn't read (it may be damaged) or hasn't read yet
  only replaces an original that is kept. The worker checks again (encoding.replace_one()).
- The library is only read, by a thread per share that nobody waits for longer than DISK_WAIT, so a
  share that hangs holds up neither the panel nor any other request.
No Flask here, so tests/flow.py can test it.
"""
import os
import secrets
import threading
import time
import unicodedata
from collections import OrderedDict, deque
from contextlib import closing

import encoding as enc

MAX_FILES = 500             # files per list
MAX_LISTS = 24              # lists at a time, MAX_OWN per session; the one unused longest goes first
MAX_OWN = 4
KEEP = 2 * 3600             # seconds a list is kept after its last use
WORKERS = 6                 # files read with ffprobe in parallel (at most enc.PROBE_WORKERS)
IDLE = 20                   # the names of a list nobody asked about for this long have to wait
NAME_WAIT = 60              # after this many seconds a name is suggested without reading the encode
GIVE_UP = 180               # an encode that took longer may still be read until then (ffprobe itself gets 120 s)
DISK_WAIT = 10              # a share that hasn't answered for this long counts as not reachable

NO_ENCODE = "No finished encode of this file in the output folder."
PENDING = "Already being replaced."
TAKEN = "A file with this name already exists in the folder."
GONE = "The original isn't in the library any more. Scan again."
OFFLINE = "The share can't be reached right now."
SAME_NAME = "Same name as another file in this list."
ENCODE_CHANGED = "The encode isn't the one shown here any more. Read the list again."
ORIGINAL_CHANGED = "The original has changed since the last scan. Scan again, then retry."
TWO_ORIGINALS = "Another file in this list has the same name, so it is unclear whose encode this is. Leave one of them out."
UNREAD = "ffprobe couldn't read this encode, it may be damaged. The name assumes H.265."
READ_LATE = "The encode was read after its name was suggested. The name for it would be {}."
DAMAGED = "ffprobe couldn't read this encode, it may be damaged. Leave it out, or keep the originals."
UNCHECKED = "This encode is still being read. Wait for it, or keep the originals."

_LOCK = threading.RLock()                       # the lists and everything in them
_START = threading.Lock()                       # one submit at a time, so no file gets two jobs
_LISTS = OrderedDict()                          # id -> ReplaceList, the one used last at the end
_WORKING = {}                                   # thread -> when it took its current file
_PROBED = OrderedDict()                         # (encode, size, mtime, languages on) -> result: opened again = no wait


def stem_of(name):
    """Lowercase name without folder and extension, as encoding.encoded_files() keys them."""
    return os.path.splitext(name.rsplit("/", 1)[-1])[0].lower()


def same(name):
    """Names that differ only in case or in how accents are stored are one name on many shares."""
    return unicodedata.normalize("NFC", name).casefold()


def encodes(enc_dir):
    """{lowercase stem: (file name, size, mtime)} of the finished encodes in the output folder."""
    found = {}
    if enc_dir:
        with os.scandir(enc_dir) as entries:
            for e in entries:
                if e.name.startswith(".") or os.path.splitext(e.name)[1].lower() not in enc.VIDEO_EXTS:
                    continue
                try:
                    if e.is_file():
                        st = e.stat()
                        found[stem_of(e.name)] = (e.name, st.st_size, st.st_mtime_ns)
                except OSError:
                    continue
    return found


def in_database(keys, fields="key"):
    """Rows (fields) of the files table for these keys."""
    rows, keys = [], list(keys)
    with closing(enc.connect()) as con:
        for i in range(0, len(keys), 900):      # SQLite's limit of parameters per query
            part = keys[i:i + 900]
            rows += con.execute(f"SELECT {fields} FROM files WHERE key IN ({', '.join('?' * len(part))})", part)
    return rows


def made_from():
    """{lowercase stem: key} of the file each encode was made from, as far as it is on record."""
    return {stem_of(key): key for _, key, _, _ in enc.encode_log()}


# ─── Checks when submitting ───────────────────────────────────────────────────

def check(items):
    """Check replace requests [(key, new name)] (web UI and API) before any job is created.
    Returns ({key: problem}, [(key, encoded file name, new name)])."""
    known = {k for (k,) in in_database([k for k, _ in items])}
    encoded = enc.encoded_files(enc.first_existing(enc.ENCODED_CANDIDATES))
    pending = enc.pending_replaces()
    errors, targets, jobs = {}, {}, []
    for key, name in items:
        enc_name = encoded.get(stem_of(key))
        target = (key.rsplit("/", 1)[0], name.lower())
        problem = ("Unknown file. Scan again and retry." if key not in known else
                   PENDING if key in pending else
                   NO_ENCODE if not enc_name else
                   enc.check_new_name(name, enc_name) or
                   (SAME_NAME if target in targets else None))
        if problem:
            errors[key] = problem
        targets[target] = key
        jobs.append((key, enc_name, name))
    return errors, jobs


# ─── The library, never waited for longer than DISK_WAIT ──────────────────────

class Look:
    """Reads the folders of one share in a thread of its own: for each file whether the original is
    there, its size, and whether the new name (if one is given) is taken. found = {key: {...}}."""
    running = {}                                # share prefix -> looks that aren't finished

    def __init__(self, prefix, wanted, tell=None):
        self.prefix, self.wanted, self.tell = prefix, wanted, tell      # wanted: [(key, new name or None)]
        self.found, self.names, self.done, self.beat = {}, {}, threading.Event(), time.monotonic()
        with _LOCK:
            looks = Look.running.setdefault(prefix, set())
            if any(look.hangs() for look in looks):     # don't pile up threads on a share that hangs
                self.beat = float("-inf")
                return
            looks.add(self)
        threading.Thread(target=self.run, daemon=True).start()

    def hangs(self):
        return not self.done.is_set() and time.monotonic() - self.beat > DISK_WAIT

    def run(self):
        try:
            root = next((c for c in enc.ROOT_CANDIDATES.get(self.prefix, []) if enc.reachable(c)), None)
            folders = {}
            for key, name in self.wanted:
                folders.setdefault(key.rsplit("/", 1)[0], []).append((key, name))
            for folder, files in folders.items():
                self.beat = time.monotonic()
                got, names = {}, None
                if root:
                    path = os.path.join(root, *folder.split("/")[1:])
                    names = {}
                    try:
                        for n in os.listdir(path):
                            names.setdefault(same(n), []).append(n)
                    except OSError:             # e.g. renamed, or no permission: the originals decide
                        pass
                    for key, new in files:
                        self.beat = time.monotonic()
                        got[key] = self.file(os.path.join(path, key.rsplit("/", 1)[-1]), path, new, names)
                self.found.update(got or {key: {"offline": True} for key, _ in files})
                if names is not None:
                    self.names[folder] = names
                if self.tell:
                    self.tell(self, [key for key, _ in files], folder)
        except Exception as e:                  # shown as not reachable
            print(f"Replace list, share {self.prefix}: {type(e).__name__}: {e}")
        finally:
            self.done.set()
            with _LOCK:
                Look.running.get(self.prefix, set()).discard(self)

    @staticmethod
    def file(original, folder, new, names):
        try:
            state = {"size": os.stat(original).st_size}
        except FileNotFoundError:
            state = {"gone": True}
        except OSError:
            state = {"offline": True}
        if new and "/" not in new and "\0" not in new:      # the same question the worker asks
            target = os.path.join(folder, new)
            state["taken"] = target != original and bool(same(new) in names or not names) and os.path.exists(target)
        return state

    def result(self):
        """What was found, once done or once the share stopped answering."""
        while not self.done.wait(.05 if time.monotonic() - self.beat < 1 else .5):
            if self.hangs():
                break
        return {key: self.found.get(key) or {"offline": True} for key, _ in self.wanted}


def look(wanted):
    """{key: state} (Look.file()) of files in any share: [(key, new name)]."""
    shares = {}
    for key, name in wanted:
        shares.setdefault(key.split("/", 1)[0], []).append((key, name))
    looks = [Look(prefix, files) for prefix, files in shares.items()]
    return {k: v for one in looks for k, v in one.result().items()}


def disk_problem(state, size):
    """(message, kind) for what Look found, or None. size: the original's size shown in the list."""
    if state.get("offline"):
        return OFFLINE, "file"
    if state.get("gone"):
        return GONE, "file"
    if size is not None and state.get("size") != size:
        return ORIGINAL_CHANGED, "file"
    return (TAKEN, "name") if state.get("taken") else None


# ─── The lists ────────────────────────────────────────────────────────────────

class ReplaceList:
    def __init__(self, owner, rows, sources):
        self.id, self.owner, self.used = secrets.token_urlsafe(18), owner, time.monotonic()
        self.rev, self.jobs, self.quality = 0, None, None       # jobs: [(job id, key)] once submitted
        self.items = OrderedDict()              # key -> item
        for key, size, (encoded, enc_size, mtime) in rows:
            source = sources.get(stem_of(key))
            self.items[key] = {
                "key": key, "size": size, "encoded": encoded, "enc_size": enc_size, "mtime": mtime, "rev": 0, "taken_at": None, "late": None,
                "name": None, "problem": None, "kind": None, "warn": None, "languages": None, "video": None,
                "unread": None,                 # True: ffprobe couldn't read the encode, None: not read yet
                "source": source if source and source != key else None}     # made from another file (still in the library)
        self.todo, self.first = deque(self.items), deque()
        self.looks = []

    def change(self, item, **values):
        if any(item[k] != v for k, v in values.items()):
            self.rev += 1
            item.update(values, rev=self.rev)

    def open_items(self):
        return [i for i in self.items.values() if i["name"] is None]


def create(owner, rows):
    """A new list: rows = [(key, size of the original, (encoded name, size, mtime))], at most
    MAX_FILES, keys from the database and encodes from encodes()."""
    sources = made_from()
    others = {k for (k,) in in_database({sources[s] for s in {stem_of(r[0]) for r in rows} if s in sources})}
    made = ReplaceList(owner, rows[:MAX_FILES], {s: k for s, k in sources.items() if k in others})
    for item in made.items.values():
        if item["source"]:
            item.update(problem=other_source(item["source"]), kind="file")
    with _LOCK:
        now = time.monotonic()
        own = [i for i, x in _LISTS.items() if x.owner == owner]
        drop = [i for i, x in _LISTS.items() if now - x.used > KEEP] + own[:max(0, len(own) - MAX_OWN + 1)]
        for i in drop:
            _LISTS.pop(i, None)
        while len(_LISTS) >= MAX_LISTS:
            _LISTS.popitem(last=False)
        _LISTS[made.id] = made
    shares = {}
    for key in made.items:
        shares.setdefault(key.split("/", 1)[0], []).append((key, None))
    made.looks = [Look(prefix, files, lambda one, keys, folder: _seen(made, one, keys, folder)) for prefix, files in shares.items()]
    _wake()
    return made


def get(list_id, owner):
    """The list with this id if it belongs to this session, else None."""
    with _LOCK:
        found = _LISTS.get(list_id or "")
        if not found or not owner or not secrets.compare_digest(found.owner, owner) or time.monotonic() - found.used > KEEP:
            return None
        found.used = time.monotonic()
        _LISTS.move_to_end(found.id)
        return found


def other_source(key):
    return f"This encode was made from another file with the same name: {enc.short(key)}."


def _name_problem(made, item):
    """Problem of an item's suggested name, as far as the folder is known."""
    if item["name"] is None:
        return None
    problem = enc.check_new_name(item["name"], item["encoded"])
    folder, original = item["key"].rsplit("/", 1)
    if not problem and item["name"] != original:
        names = next((one.names[folder] for one in made.looks if folder in one.names), {})
        if any(same(n) != same(original) or n == item["name"] for n in names.get(same(item["name"]), [])):
            problem = TAKEN
    return problem


def _judge(made, item, state=None):
    """Set an item's problem from what is known about its files."""
    if item["source"]:
        return
    if state is not None:
        found = disk_problem(state, item["size"])
        item["disk"] = found if found and found[1] == "file" else None
    if item.get("disk"):
        made.change(item, problem=item["disk"][0], kind="file")
    else:
        problem = _name_problem(made, item)
        made.change(item, problem=problem, kind="name" if problem else None)


def _seen(made, one, keys, folder):
    """A folder was read (called by the look's thread, maybe before made.looks is set)."""
    with _LOCK:
        if one not in made.looks:
            made.looks.append(one)
        for key in keys:
            _judge(made, made.items[key], one.found[key])


# ─── Names, in the background ─────────────────────────────────────────────────

def _take():
    """The next file to read: from the list asked about last, there the opened folder first."""
    with _LOCK:
        me = threading.current_thread()
        now = time.monotonic()
        for made in reversed(_LISTS.values()):
            if made.jobs is not None or now - made.used > IDLE:
                continue
            for waiting in (made.first, made.todo):
                while waiting:
                    item = made.items[waiting.popleft()]
                    if item["name"] is None and item["taken_at"] is None:
                        item["taken_at"] = _WORKING[me] = now
                        return made, item
        _WORKING.pop(me, None)
        return None


def _work():
    try:
        while (found := _take()):
            made, item = found
            try:
                result = _read(item)
            except Exception as e:
                print(f"Replace list, {item['encoded']}: {type(e).__name__}: {e}")
                result = {"error": str(e)}
            _named(made, item, result)
    finally:
        with _LOCK:
            _WORKING.pop(threading.current_thread(), None)


def _wake():
    """Start threads for the names (they end when nothing is left). One that hangs on a file
    doesn't count, so the others go on; there are never more than twice as many."""
    with _LOCK:
        now = time.monotonic()
        busy = sum(1 for since in _WORKING.values() if now - since < NAME_WAIT)
        waiting = sum(len(x.todo) for x in _LISTS.values() if x.jobs is None and now - x.used <= IDLE)
        for _ in range(min(waiting, min(WORKERS, enc.PROBE_WORKERS) - busy, 2 * WORKERS - len(_WORKING))):
            thread = threading.Thread(target=_work, daemon=True)
            _WORKING[thread] = now
            thread.start()


def _read(item):
    """Codec (it decides the tag) and, if they are used, the audio languages of an encode."""
    languages = enc.languages_on()
    mark = (item["encoded"], item["enc_size"], item["mtime"], languages)
    with _LOCK:
        if mark in _PROBED:
            _PROBED.move_to_end(mark)
            return _PROBED[mark]
    enc_dir = enc.first_existing(enc.ENCODED_CANDIDATES)
    if not enc.FFPROBE or enc_dir is None:
        return {}
    found = enc.probe_tracks(enc_dir / item["encoded"]) if languages else enc.probe(enc_dir / item["encoded"])
    result = {"error": found.get("error") or found.get("probe_error"), "video": found.get("video_codec"),
              "width": found.get("width"), "height": found.get("height"), "tracks": found if languages else None}
    if not result["error"]:
        with _LOCK:
            _PROBED[mark] = result
            while len(_PROBED) > 4 * MAX_FILES:
                _PROBED.popitem(last=False)
    return result


def _named(made, item, result):
    if made.quality is None:                    # (reads the encode log and old batches: once per list)
        quality = enc.encode_qualities(made.items)
        with _LOCK:
            made.quality = made.quality or quality
    tracks = result.get("tracks")
    name = enc.suggest_name(item["key"].rsplit("/", 1)[-1], item["encoded"], result.get("video"),
                            made.quality.get(item["key"]), tracks=tracks)
    unread = bool(result.get("error")) or bool(enc.FFPROBE and not result.get("video"))     # (without ffprobe nothing can be checked)
    with _LOCK:
        warn = UNREAD if unread else None
        if item["name"] is not None:            # it took too long: the name shown stays, but the encode is checked now
            item["late"] = None                 # nothing more to wait for
            if unread:
                return
            name, warn = item["name"], None if name == item["name"] else READ_LATE.format(name)
        made.change(item, name=name, warn=warn, unread=unread,
                    video=(result.get("video"), result.get("width"), result.get("height")) if result.get("video") else None,
                    languages=enc.language_tag(tracks)[1] if tracks else None)
        _judge(made, item)


def changes(made, since=0, first=()):
    """What changed after revision `since`: {"rev", "ready" (names), "total", "busy" (ask again),
    "items"}. first: keys whose names are wanted before the others."""
    with _LOCK:
        now, late = time.monotonic(), []
        wanted = [k for k in first if k in made.items and made.items[k]["taken_at"] is None]
        if wanted:
            made.first = deque(dict.fromkeys(wanted + list(made.first)))
        for item in made.open_items():
            if item["taken_at"] is not None and now - item["taken_at"] > NAME_WAIT:
                late.append(item)
    for item in late:                           # ffprobe hangs: go on without it
        item["late"] = item["taken_at"]
        _named(made, item, {"error": "timeout"})
    _wake()
    with _LOCK:
        looking = False
        for one in made.looks:
            if one.hangs():
                for key, _ in one.wanted:
                    if key not in one.found:
                        _judge(made, made.items[key], {"offline": True})
            elif not one.done.is_set():
                looking = True
        open_items = len(made.open_items())
        late = any(i["late"] is not None and now - i["late"] < GIVE_UP for i in made.items.values())
        return {"rev": made.rev, "ready": len(made.items) - open_items, "total": len(made.items),
                "busy": bool(open_items or looking or late),
                "items": [public(i) for i in made.items.values() if i["rev"] > since]}


def public(item):
    return {k: item[k] for k in ("key", "name", "problem", "kind", "warn", "languages", "video", "unread")}


def names_taken(made, pairs):
    """{key: problem} of edited names [(key, new name)] that a file in the folder already has."""
    pairs = [(k, n) for k, n in pairs if k in made.items]
    return {k: TAKEN for k, state in look(pairs).items() if state.get("taken")}


def unread_problem(item, keep):
    """An encode nobody could read may only replace an original that is kept (None: no problem)."""
    if keep or not enc.FFPROBE or item["unread"] is False:
        return None
    return DAMAGED if item["unread"] else UNCHECKED


def start(made, pairs, keep):
    """Replace the originals of the list with these names [(key, new name)]: a job for each, or none.
    Returns {"jobs": [(job id, key)]}, {"errors": {key: problem}} or {"error": message}."""
    keys = [k for k, _ in pairs]
    if not pairs or len(set(keys)) != len(keys):
        return {"error": "Nothing to replace."}
    if any(k not in made.items for k in keys):
        return {"error": "A file isn't part of the list shown. Nothing was replaced. Open the list again."}
    disk = look(pairs)                          # outside the lock: may take a while
    with _START:
        if made.jobs is not None:
            return {"error": "The files of this list are already being replaced."}
        errors, jobs = check(pairs)
        now = encodes(enc.first_existing(enc.ENCODED_CANDIDATES))
        shared, targets = {}, {}
        for key, name in pairs:
            shared.setdefault(made.items[key]["encoded"], []).append(key)
            targets.setdefault((key.rsplit("/", 1)[0], same(name)), []).append(key)
        for key, name in pairs:
            item = made.items[key]
            if key in errors:
                continue
            on_disk = disk_problem(disk[key], item["size"])
            problem = (other_source(item["source"]) if item["source"] else
                       ENCODE_CHANGED if now.get(stem_of(key)) != (item["encoded"], item["enc_size"], item["mtime"]) else
                       TWO_ORIGINALS if len(shared[item["encoded"]]) > 1 else
                       on_disk[0] if on_disk else
                       SAME_NAME if targets[(key.rsplit("/", 1)[0], same(name))][0] != key else
                       unread_problem(item, keep))
            if problem:
                errors[key] = problem
        if errors:
            return {"errors": errors}
        made_jobs = []
        try:
            for key, encoded, name in jobs:
                made_jobs.append((enc.request_replace(key, encoded, name, keep), key))
        except (OSError, SystemExit) as e:      # e.g. disk full: take back what was created
            late = enc.cancel_replaces(ids={i for i, _ in made_jobs})[1] if made_jobs else 0
            return {"error": f"The replaces couldn't be saved ({e}). " + (
                f"{late} had already been started by the worker." if late else "Nothing was replaced.")}
        with _LOCK:
            made.jobs = made_jobs
        return {"jobs": made_jobs}
