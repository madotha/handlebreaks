"""
The lists behind the web UI's Replace panel (static/replacepanel.js), and what its panels check before
files are replaced, renamed or deleted. Two kinds of lists: the chosen originals with their finished
encodes (ReplaceList), and files of the library whose language tag may not match their audio
(RenameList, "Fix language tags…"). A list answers at once; names (ffprobe) and what is on the disk
are filled in by a few threads meanwhile, and the panel asks for what changed. Submitting checks
every row again and creates either a job for each of them or none at all.

What keeps files safe here:
- A list belongs to the session that opened it (owner) and holds keys from the database with their
  encodes from the output folder. Only its files can be replaced with it, with the very encode shown.
- check() needs only the database and the output folder. start() adds the rest: the encode and the
  original are still the files shown, the encode wasn't made from another file, and no file with the
  new name is in the folder. An encode ffprobe couldn't read (it may be damaged) or hasn't read yet
  only replaces an original that is kept. start_direct() is the same for the REST API, which has
  no list and doesn't probe. The worker checks again (encoding.replace_one()).
- The library is only read, by a thread per share that nobody waits for longer than DISK_WAIT, so a
  share that hangs holds up neither the panel nor any other request. Tracks of files in the library
  are read only after their folder answered; a share where one such read takes too long gets no more.
- A file is renamed only if the list found a new name for it and nothing else needs its present one
  (check_renames()). delete_encodes() deletes only the encode the panel showed.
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

MAX_FILES = 500             # files per replace or rename
MAX_READ = 1000             # files of the library read for one "Fix language tags…"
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
SAME_AS_NOW = "The name is the one the file has now. Change it, or leave the file out."
FILE_CHANGED = "The file has changed since it was read. Read the list again."
# What became of a file whose tracks were wanted, if it isn't renamed (RenameList; the panel counts them)
NOT_LISTED = {"same": "that need no change", "no_language": "without a language on their audio tracks",
              "error": "that couldn't be read", "offline": "on a share that can't be reached right now",
              "gone": "not in the library any more (scan again)",
              "over": f"not read, because at most {MAX_FILES} are renamed at a time: rename these first"}

_LOCK = threading.RLock()                       # the lists and everything in them
_START = threading.Lock()                       # one submit at a time, so no file gets two jobs
_LISTS = OrderedDict()                          # id -> ReplaceList, the one used last at the end
_WORKING = {}                                   # thread -> (when it took its current file, its place)
_PROBED = OrderedDict()                         # (file, size, mtime, languages on) -> result: opened again = no wait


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


def rename_blockers(keys):
    """{key: (reason for the list, message)} of the files whose name must not change now: an open
    replace, waiting or encoding in the queue (the worker reads them by name), or an encode
    awaiting review (it is matched to the original by name)."""
    encoded = enc.encoded_files(enc.first_existing(enc.ENCODED_CANDIDATES))
    replacing, queued = enc.pending_replaces(), enc.pending_keys()
    return {k: found for k in keys if (found :=
            ("being replaced or renamed already", "Being replaced.") if k in replacing else
            ("in the queue", "In the queue.") if k in queued else
            ("with an encode awaiting review", "Its encode is awaiting review: replace it first.") if stem_of(k) in encoded else None)}


def check_renames(items):
    """Problems of renames [(key, new name)] as far as they show without the library: {key: problem}."""
    known = {k for (k,) in in_database([k for k, _ in items])}
    blocked, errors, targets = rename_blockers([k for k, _ in items]), {}, set()
    for key, name in items:
        folder, now = key.rsplit("/", 1)
        problem = ("Unknown file. Scan again and retry." if key not in known else
                   blocked[key][1] if key in blocked else
                   enc.check_new_name(name, now) or
                   (SAME_AS_NOW if name == now else SAME_NAME if (folder, same(name)) in targets else None))
        if problem:
            errors[key] = problem
        targets.add((folder, same(name)))
    return errors


# ─── Deleting finished encodes ────────────────────────────────────────────────

def encode_mark(encode):
    """Tells an encode (encodes()) from a later one with the same name."""
    return f"{encode[1]}-{encode[2]}"


def delete_blockers(keys, now):
    """{key: reason} of the files whose encode must not be deleted. now: encodes() of the output folder."""
    known = {k for (k,) in in_database(keys)}
    replacing, pending = enc.pending_replaces(), enc.pending_keys()
    used = {stem_of(k) for k in replacing}      # another file of that name is being replaced with this encode
    return {k: reason for k in keys if (reason := "unknown_key" if k not in known else
            "replace_pending" if k in replacing or stem_of(k) in used else "queued" if k in pending else
            "no_encode" if stem_of(k) not in now else None)}


def delete_encodes(keys, requeue=False, preset=None, seen=None):
    """Permanently delete the finished encodes of these files (web UI and API); with requeue queue the
    files again (preset None = the share's). Files being replaced or in the queue are left out, and
    with seen ({key: encode_mark()}, the panel's list) those whose encode isn't the one shown any more.
    Returns {"deleted": keys, "encodes": number, "freed": bytes, "queued": keys, "skipped": [(key, reason)]}."""
    keys = list(dict.fromkeys(keys))
    now = encodes(enc.first_existing(enc.ENCODED_CANDIDATES))
    blocked = delete_blockers(keys, now)
    if seen is not None:
        blocked.update({k: "changed" for k in keys if k not in blocked and seen.get(k) != encode_mark(now[stem_of(k)])})
    names = {k: now[stem_of(k)][0] for k in keys if k not in blocked}
    deleted = enc.delete_encoded(names.values())
    gone = [k for k, n in names.items() if n in deleted]
    skipped = list(blocked.items()) + [(k, "no_encode") for k, n in names.items() if n not in deleted]
    queued = enc.write_batch(gone, preset) if gone and requeue else []
    if gone:
        enc.unwait([k for k in gone if k not in queued])
    return {"deleted": gone, "encodes": len(deleted), "freed": sum(deleted.values()), "queued": list(queued), "skipped": skipped}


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
            st = os.stat(original)
            state = {"size": st.st_size, "mtime": st.st_mtime_ns}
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


def disk_problem(state, size, changed=ORIGINAL_CHANGED):
    """(message, kind) for what Look found, or None. size: the file's size when the list was made."""
    if state.get("offline"):
        return OFFLINE, "file"
    if state.get("gone"):
        return GONE, "file"
    if size is not None and state.get("size") != size:
        return changed, "file"
    return (TAKEN, "name") if state.get("taken") else None


# ─── The lists ────────────────────────────────────────────────────────────────

class FileList:
    def __init__(self, owner):
        self.id, self.owner, self.used = secrets.token_urlsafe(18), owner, time.monotonic()
        self.rev, self.jobs, self.quality = 0, None, None       # jobs: [(job id, key)] once submitted
        self.items = OrderedDict()              # key -> item
        self.first, self.todo = deque(), {}     # keys to read: the ones wanted first, {place: the others}
        self.looks = []

    def change(self, item, **values):
        if any(item[k] != v for k, v in values.items()):
            self.rev += 1
            item.update(values, rev=self.rev)


class ReplaceList(FileList):
    """Originals and the finished encodes that replace them."""
    def __init__(self, owner, rows, sources):
        super().__init__(owner)
        for key, size, (encoded, enc_size, mtime) in rows:
            source = sources.get(stem_of(key))
            self.items[key] = {
                "key": key, "size": size, "encoded": encoded, "enc_size": enc_size, "mtime": mtime, "rev": 0, "taken_at": None, "late": None,
                "name": None, "problem": None, "kind": None, "warn": None, "languages": None, "video": None,
                "unread": None,                 # True: ffprobe couldn't read the encode, None: not read yet
                "source": source if source and source != key else None}     # made from another file (still in the library)
        self.todo[OUTPUT] = deque(self.items)

    def open_items(self):
        return [i for i in self.items.values() if i["name"] is None]


class RenameList(FileList):
    """Files of the library whose language tag is compared with their audio. An item's state: None = not
    read yet, "change" = its tag doesn't match (name = the corrected one), or one of NOT_LISTED."""
    def __init__(self, owner, keys):
        super().__init__(owner)
        for at, key in enumerate(keys):
            self.items[key] = {
                "key": key, "at": at, "size": None, "mtime": None, "encoded": key.rsplit("/", 1)[-1], "enc_size": 0, "rev": 0,
                "taken_at": None, "late": None, "state": None, "name": None, "problem": None, "kind": None, "warn": None,
                "languages": None, "video": None, "unread": False, "source": None}

    def open_items(self):
        return [i for i in self.items.values() if i["state"] is None]

    def settle(self, item, state, **values):
        """The result for a file; the first one counts (a read may still end after it was given up)."""
        if item["state"] is not None:
            return
        self.change(item, state=state, **values)
        if state == "change" and sum(i["state"] == "change" for i in self.items.values()) >= MAX_FILES:
            for waiting in self.open_items():
                self.change(waiting, state="over")


def create(owner, rows):
    """A new list: rows = [(key, size of the original, (encoded name, size, mtime))], at most
    MAX_FILES, keys from the database and encodes from encodes()."""
    sources = made_from()
    others = {k for (k,) in in_database({sources[s] for s in {stem_of(r[0]) for r in rows} if s in sources})}
    made = ReplaceList(owner, rows[:MAX_FILES], {s: k for s, k in sources.items() if k in others})
    for item in made.items.values():
        if item["source"]:
            item.update(problem=other_source(item["source"]), kind="file")
    return _open(made)


def create_rename(owner, keys):
    """A new list for "Fix language tags…": at most MAX_READ keys from the database."""
    return _open(RenameList(owner, keys[:MAX_READ]))


def _open(made):
    """Keep a new list and start to look at its files."""
    with _LOCK:
        now = time.monotonic()
        own = [i for i, x in _LISTS.items() if x.owner == made.owner]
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
            item, state = made.items[key], one.found[key]
            if isinstance(made, ReplaceList):
                _judge(made, item, state)
            elif state.get("offline") or state.get("gone"):
                made.settle(item, "offline" if state.get("offline") else "gone")
            else:                               # the share answers and the file is there: read its tracks
                item.update(size=state["size"], mtime=state["mtime"])
                made.todo.setdefault(one.prefix, deque()).append(key)
    if isinstance(made, RenameList):
        _wake()


# ─── Names, in the background ─────────────────────────────────────────────────

OUTPUT = ""                                     # the place of the encodes; files of the library: their share


def _full(place, now):
    """Whether no further file of this place should be read now. Threads that hang there are lost until
    it answers again, so each place gets only so many, and a share where one hangs none at all."""
    since = [s for s, p in _WORKING.values() if p == place]
    return len(since) >= 2 * WORKERS if place == OUTPUT else len(since) >= WORKERS or _hangs(place, now)


def _hangs(place, now):
    return any(p == place and now - s > NAME_WAIT for s, p in _WORKING.values())


def _waiting(now):
    """(list, place, keys to read) in the order they are read: the list asked about last first, there
    the opened folder first."""
    for made in reversed(_LISTS.values()):
        if made.jobs is None and now - made.used <= IDLE:
            for place, keys in ((OUTPUT, made.first), *made.todo.items()):
                if keys and not _full(place, now):
                    yield made, place, keys


def _take():
    """The next file to read."""
    with _LOCK:
        me, now = threading.current_thread(), time.monotonic()
        _WORKING.pop(me, None)
        for made, place, keys in _waiting(now):
            while keys:
                item = made.items[keys.popleft()]
                if item.get("state", item["name"]) is None and item["taken_at"] is None:
                    item["taken_at"] = now
                    _WORKING[me] = now, place
                    return made, item
        return None


def _work():
    try:
        while (found := _take()):
            made, item = found
            try:
                result = _read(item) if isinstance(made, ReplaceList) else _read_tracks(item)
            except Exception as e:
                print(f"Replace list, {item['encoded']}: {type(e).__name__}: {e}")
                result = {"error": str(e)}
            (_named if isinstance(made, ReplaceList) else _tagged)(made, item, result)
    finally:
        with _LOCK:
            _WORKING.pop(threading.current_thread(), None)


def _wake():
    """Start threads for the files to read (they end when nothing is left). One that hangs on a file
    doesn't count, so the others go on (see _full())."""
    with _LOCK:
        now = time.monotonic()
        busy = sum(1 for since, _ in _WORKING.values() if now - since < NAME_WAIT)
        waiting = sum(len(keys) for _, _, keys in _waiting(now))
        for _ in range(min(waiting, min(WORKERS, enc.PROBE_WORKERS) - busy)):
            thread = threading.Thread(target=_work, daemon=True)
            _WORKING[thread] = now, None
            thread.start()


def _read(item):
    """Codec (it decides the tag) and, if they are used, the audio languages of an encode."""
    languages = enc.languages_on()
    mark = (item["encoded"], item["enc_size"], item["mtime"], languages)
    if (known := _known(mark)) is not None:
        return known
    enc_dir = enc.first_existing(enc.ENCODED_CANDIDATES)
    if not enc.FFPROBE or enc_dir is None:
        return {}
    found = enc.probe_tracks(enc_dir / item["encoded"]) if languages else enc.probe(enc_dir / item["encoded"])
    result = {"error": found.get("error") or found.get("probe_error"), "video": found.get("video_codec"),
              "width": found.get("width"), "height": found.get("height"), "tracks": found if languages else None}
    return _remember(mark, result)


def _known(mark):
    with _LOCK:
        if mark in _PROBED:
            _PROBED.move_to_end(mark)
        return _PROBED.get(mark)


def _remember(mark, result):
    if not result["error"]:
        with _LOCK:
            _PROBED[mark] = result
            while len(_PROBED) > 4 * MAX_READ:
                _PROBED.popitem(last=False)
    return result


def _read_tracks(item):
    """Audio and subtitle languages of a file of the library."""
    prefix, rel = item["key"].split("/", 1)
    mark = (item["key"], item["size"], item["mtime"], True)
    if (known := _known(mark)) is not None:
        return known
    root = enc.first_existing(enc.ROOT_CANDIDATES.get(prefix, []))
    return _remember(mark, enc.probe_tracks(root / rel)) if root else {"error": "offline"}


def _tagged(made, item, tracks):
    """The tracks of a file were read: its name with the right language tag, if that is another one."""
    path = item["encoded"]
    if tracks.get("error"):
        state = "error"
    else:
        tag, note = enc.language_tag(tracks)
        stem, ext = os.path.splitext(path)
        new = path if tag is None else enc.apply_language(stem, tag) + ext
        state = "no_language" if tag is None else "same" if new == path else "change"
    with _LOCK:
        if state == "change":
            made.settle(item, state, name=new, languages=note)
            _judge(made, item)
        else:
            made.settle(item, state)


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
        if wanted and isinstance(made, ReplaceList):
            made.first = deque(dict.fromkeys(wanted + list(made.first)))
        for item in made.open_items():
            if item["taken_at"] is not None and now - item["taken_at"] > NAME_WAIT:
                late.append(item)
    for item in late:                           # ffprobe hangs: go on without it
        if isinstance(made, RenameList):
            _tagged(made, item, {"error": "timeout"})
            continue
        item["late"] = item["taken_at"]
        _named(made, item, {"error": "timeout"})
    if isinstance(made, RenameList):            # nothing more is read from that share now
        with _LOCK:
            for place, keys in made.todo.items():
                if keys and _hangs(place, now):
                    while keys:
                        made.settle(made.items[keys.popleft()], "offline")
    _wake()
    with _LOCK:
        looking = False
        for one in made.looks:
            if one.hangs():
                for key, _ in one.wanted:
                    if key not in one.found:
                        if isinstance(made, ReplaceList):
                            _judge(made, made.items[key], {"offline": True})
                        else:
                            made.settle(made.items[key], "offline")
            elif not one.done.is_set():
                looking = True
        open_items = len(made.open_items())
        late = any(i["late"] is not None and now - i["late"] < GIVE_UP for i in made.items.values())
        return {"rev": made.rev, "ready": len(made.items) - open_items, "total": len(made.items),
                "busy": bool(open_items or looking or late),
                "items": [public(i) for i in made.items.values() if i["rev"] > since and i.get("state", "change") == "change"]}


def public(item):
    fields = ("key", "name", "problem", "kind", "warn", "languages", "video", "unread")
    return {k: item[k] for k in fields + (("at", "size", "encoded", "enc_size") if "at" in item else ())}


def not_listed(made):
    """Files of a RenameList that aren't renamed: [(state, [key])] in the order of NOT_LISTED."""
    with _LOCK:
        found = {}
        for item in made.items.values():
            found.setdefault(item["state"], []).append(item["key"])
    return [(state, found[state]) for state in NOT_LISTED if state in found]


def names_taken(made, pairs):
    """{key: problem} of edited names [(key, new name)] that a file in the folder already has."""
    pairs = [(k, n) for k, n in pairs if k in made.items]
    return {k: TAKEN for k, state in look(pairs).items() if state.get("taken")}


def unread_problem(item, keep):
    """An encode nobody could read may only replace an original that is kept (None: no problem)."""
    if keep or not enc.FFPROBE or item["unread"] is False:
        return None
    return DAMAGED if item["unread"] else UNCHECKED


def _replace_problems(made, pairs, disk, keep):
    """{key: problem} of the replaces of a ReplaceList."""
    errors, _ = check(pairs)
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
    return errors


class NotSaved(Exception):
    """Jobs couldn't be written. late: how many the worker had started before they were taken back."""
    def __init__(self, error, late):
        super().__init__(str(error))
        self.late = late


def _all_or_none(wanted):
    """Create a job for each [(key, function that creates it)]: [(job id, key)]. If one can't be
    written (e.g. disk full), those made before are taken back."""
    made = []
    try:
        for key, create_job in wanted:
            made.append((create_job(), key))
    except (OSError, SystemExit) as e:
        raise NotSaved(e, enc.cancel_replaces(ids={i for i, _ in made})[1] if made else 0) from e
    return made


def start_direct(items):
    """The REST API's replace, without a list: [(key, new name, keep the original)]. Checks what the
    panel checks, except whether ffprobe can read the encode (the API doesn't probe). Returns
    ({key: problem}, []) or ({}, [(job id, key)]): a job for each, or none."""
    pairs = [(k, n) for k, n, _ in items]
    sizes = dict(in_database({k for k, _ in pairs}, "key, size"))
    disk = look([(k, n) for k, n in pairs if k in sizes])       # outside the lock: may take a while
    made = made_from()
    others = {k for (k,) in in_database({made[stem_of(k)] for k in sizes if stem_of(k) in made})}
    with _START:
        errors, jobs = check(pairs)
        shared, targets = {}, {}
        for key, encoded, name in jobs:
            shared.setdefault(encoded, []).append(key)
            targets.setdefault((key.rsplit("/", 1)[0], same(name)), []).append(key)
        for key, encoded, name in jobs:
            if key in errors:
                continue
            source, on_disk = made.get(stem_of(key)), disk_problem(disk[key], sizes[key])
            problem = (other_source(source) if source in others and source != key else
                       TWO_ORIGINALS if len(shared[encoded]) > 1 else
                       on_disk[0] if on_disk else
                       SAME_NAME if len(targets[(key.rsplit("/", 1)[0], same(name))]) > 1 else None)
            if problem:
                errors[key] = problem
        if errors:
            return errors, []
        return {}, _all_or_none([(key, lambda key=key, encoded=encoded, name=name, keep=keep: enc.request_replace(key, encoded, name, keep))
                                 for (key, encoded, name), (_, _, keep) in zip(jobs, items)])


def _rename_problems(made, pairs, disk):
    """{key: problem} of the renames of a RenameList."""
    errors = check_renames(pairs)
    for key, _ in pairs:
        on_disk = disk_problem(disk[key], made.items[key]["size"], FILE_CHANGED)
        if on_disk and key not in errors:
            errors[key] = on_disk[0]
    return errors


def start(made, pairs, keep=True):
    """Replace the originals of the list with these names, or rename its files [(key, new name)]: a job
    for each, or none. Returns {"jobs": [(job id, key)]}, {"errors": {key: problem}} or {"error": message}."""
    rename = isinstance(made, RenameList)
    word = "renamed" if rename else "replaced"
    keys = [k for k, _ in pairs]
    if not pairs or len(set(keys)) != len(keys) or len(keys) > MAX_FILES:
        return {"error": f"Nothing to {'rename' if rename else 'replace'}."}
    if any(k not in made.items or made.items[k].get("state", "change") != "change" for k in keys):
        return {"error": f"A file isn't part of the list shown. Nothing was {word}. Open the list again."}
    disk = look(pairs)                          # outside the lock: may take a while
    with _START:
        if made.jobs is not None:
            return {"error": f"The files of this list are already being {word}."}
        errors = _rename_problems(made, pairs, disk) if rename else _replace_problems(made, pairs, disk, keep)
        if errors:
            return {"errors": errors}
        try:
            made_jobs = _all_or_none([(key, lambda key=key, name=name: enc.request_rename(key, name) if rename else
                                       enc.request_replace(key, made.items[key]["encoded"], name, keep)) for key, name in pairs])
        except NotSaved as e:
            return {"error": f"The {'renames' if rename else 'replaces'} couldn't be saved ({e}). " + (
                f"{e.late} had already been started by the worker." if e.late else f"Nothing was {word}.")}
        with _LOCK:
            made.jobs = made_jobs
        return {"jobs": made_jobs}
