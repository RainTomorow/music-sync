import hashlib
import io
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from itertools import product
from urllib.parse import quote, urlencode

from flask import Flask, jsonify, make_response, render_template, request, send_file
from markupsafe import Markup

from manual_tagger import (
    EXTRA_FIELDS, FIELDS, MAX_COVER_BYTES, _sniff_mime, duration_seconds, get_cover, inspect_audio,
    make_thumbnail, read_tags, set_cover, validate_and_normalize_cover, write_tags,
)

app = Flask(__name__)
# Reject oversized uploads early (cover limit + multipart overhead).
app.config["MAX_CONTENT_LENGTH"] = MAX_COVER_BYTES + 1024 * 1024
MUSIC_DIR = Path(os.environ.get("MUSIC_DIR", "/home/pi/Music"))
PER_PAGE = 100
AUDIO_EXTS = (".flac", ".mp3", ".m4a")
AUDIO_MIMES = {".flac": "audio/flac", ".mp3": "audio/mpeg", ".m4a": "audio/mp4"}
CACHE_DIR = Path.home() / ".cache" / "musicsync"
THUMB_DIR = CACHE_DIR / "thumbs"
# v2: MP3 lyrics in USLT were always reported as plain, so v1 statuses are stale.
META_CACHE_FILE = CACHE_DIR / "meta_cache_v2.json"
STATUS_FILTERS = (("art", "has_art"), ("synced", "has_synced_lyrics"), ("plain", "has_unsynced_lyrics"),
                  ("inst", "instrumental"))


def _badges(flags: str) -> Markup:
    # An instrumental track has no lyrics to miss: one pill replaces Synced/Plain.
    instrumental = flags[3] == "1" and flags[1:3] == "00"
    spans = []
    for bit, label in zip(flags[:1] if instrumental else flags[:3], ("Art", "Synced", "Plain")):
        cls, title, mark = ("yes", "Has", "✓") if bit == "1" else ("no", "Missing", "✗")
        spans.append(f'<span class="pill {cls}" title="{title} {label}">{mark} {label}</span>')
    if instrumental:
        spans.append('<span class="pill yes" title="Instrumental: no lyrics needed">♪ Instrumental</span>')
    return Markup("".join(spans))


# All 16 badge rows prebuilt: per-row Jinja work is most of a page render on a Pi 1.
BADGES = {flags: _badges(flags) for flags in map("".join, product("01", repeat=len(STATUS_FILTERS)))}


# --- Library metadata cache ---------------------------------------------------
# Persisted to disk so a reboot doesn't mean re-opening all 1200+ files with
# Mutagen on the first search (minutes of 100% CPU on a Pi 1).
META_CACHE = {}
META_CACHE_SAVE_INTERVAL = 30
_meta_state = {"dirty": False, "saved_at": 0.0}
_meta_lock = threading.Lock()


def _load_meta_cache():
    try:
        cache = json.loads(META_CACHE_FILE.read_text(encoding="utf-8"))
        for rel, entry in list(cache.items()):
            status = entry["status"]
            if "instrumental" not in status:
                # Saved before that status existed. Only files read as plain lyrics can be
                # "[Instrumental]" ones, so only they are read again, not the whole library.
                if status["has_unsynced_lyrics"]:
                    del cache[rel]
                else:
                    status["instrumental"] = False
        META_CACHE.update(cache)
    except Exception:
        pass


_load_meta_cache()
try:
    (CACHE_DIR / "meta_cache.json").unlink()
except OSError:
    pass


def _save_meta_cache_if_dirty(force=False):
    with _meta_lock:
        now = time.time()
        if not _meta_state["dirty"] or (not force and now - _meta_state["saved_at"] < META_CACHE_SAVE_INTERVAL):
            return
        _meta_state["dirty"] = False
        _meta_state["saved_at"] = now
        try:
            CACHE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = META_CACHE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(dict(META_CACHE), separators=(",", ":")), encoding="utf-8")
            tmp.replace(META_CACHE_FILE)
        except Exception:
            _meta_state["dirty"] = True


def get_file_metadata(path: Path, rel_path: str):
    try:
        mtime = path.stat().st_mtime
    except Exception:
        mtime = 0
    cached = META_CACHE.get(rel_path)
    if cached and cached.get("mtime") == mtime:
        return cached["status"], cached["tags"]
    status, tags = inspect_audio(path)
    META_CACHE[rel_path] = {"mtime": mtime, "status": status, "tags": tags}
    _meta_state["dirty"] = True
    return status, tags


# The library file list is reused for a short while instead of walking every
# folder on each page view; deletes invalidate it immediately.
SCAN_TTL_SECONDS = 30
_scan_cache = {"at": 0.0, "files": None}


def _scan_library():
    now = time.time()
    if _scan_cache["files"] is not None and now - _scan_cache["at"] < SCAN_TTL_SECONDS:
        return _scan_cache["files"]
    files = []
    for root, dirs, filenames in os.walk(MUSIC_DIR):
        # Prune instead of walking into them: .trash, .thumbnails, _playlists
        dirs[:] = [d for d in dirs if not d.startswith(".") and d != "_playlists"]
        for f in filenames:
            if f.lower().endswith(AUDIO_EXTS):
                p = Path(root) / f
                try:
                    rel = p.relative_to(MUSIC_DIR)
                    files.append({"name": f, "path": p, "rel_path": str(rel), "dir": str(rel.parent)})
                except Exception:
                    pass
    # Folder first, so a folder's own files stay under one header even when it has subfolders
    files.sort(key=lambda x: (x["dir"].lower(), x["name"].lower()))
    _scan_cache.update(at=now, files=files)
    return files


def _invalidate_scan():
    _scan_cache["files"] = None


def _with_metadata(item: dict) -> dict:
    status, tags = get_file_metadata(item["path"], item["rel_path"])
    return {**item, "status": status, **tags}


def _status_matches(status: dict, filters: dict) -> bool:
    for param, key in STATUS_FILTERS:
        want = filters.get(param)
        if (want == "yes" and not status[key]) or (want == "no" and status[key]):
            return False
    return True


def _library_stats(files) -> dict:
    """Counts from cached metadata only (never opens files)."""
    stats = {"total": len(files), "known": 0, "art": 0, "synced": 0, "plain": 0, "instrumental": 0, "no_lyrics": 0}
    for item in files:
        cached = META_CACHE.get(item["rel_path"])
        if not cached:
            continue
        st = cached["status"]
        stats["known"] += 1
        stats["art"] += st["has_art"]
        stats["synced"] += st["has_synced_lyrics"]
        stats["plain"] += st["has_unsynced_lyrics"] and not st["has_synced_lyrics"]
        has_lyrics = st["has_synced_lyrics"] or st["has_unsynced_lyrics"]
        stats["instrumental"] += st["instrumental"] and not has_lyrics
        stats["no_lyrics"] += not (has_lyrics or st["instrumental"])
    return stats


@app.route("/")
def index():
    q = (request.args.get("q") or "").strip()
    filters = {param: (request.args.get(param) or "").strip().lower() for param, _ in STATUS_FILTERS}
    folder = (request.args.get("dir") or "").strip().strip("/")
    try:
        page = int(request.args.get("page", 1))
    except (TypeError, ValueError):
        page = 1
    page = max(page, 1)
    ql = q.lower()

    # Fast scan: collect file paths without opening mutagen for all 1200+ files.
    all_files = _scan_library()
    target_list = all_files
    if folder:
        target_list = [f for f in target_list if f["dir"] == folder or f["dir"].startswith(folder + "/")]

    if ql or any(filters.values()):
        matched = []
        for item in target_list:
            item = _with_metadata(item)
            if ql:
                hay = " ".join([item["name"].lower(), item["rel_path"].lower(), item["title"].lower(),
                                item["artist"].lower(), item["album"].lower()])
                if ql not in hay:
                    continue
            if _status_matches(item["status"], filters):
                matched.append(item)
        target_list = matched

    total = len(target_list)
    total_pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, total_pages)
    start = (page - 1) * PER_PAGE
    # Only load mutagen for files actually displayed on the current page
    page_files = [item if "status" in item else _with_metadata(item)
                  for item in target_list[start:start + PER_PAGE]]
    for item in page_files:
        item["flags"] = "".join("1" if item["status"][key] else "0" for _, key in STATUS_FILTERS)
        item["q"] = quote(item["rel_path"], safe="/")
        head = " — ".join(x for x in (item["artist"], item["title"]) if x)
        item["sub"] = "%s [%s]" % (head, item["album"]) if head and item["album"] else head or item["album"]

    current = {"q": q, **filters, "dir": folder, "page": page}

    def link(**changes):
        params = {k: v for k, v in {**current, **changes}.items() if v and not (k == "page" and v == 1)}
        return "/?" + urlencode(params) if params else "/"

    _save_meta_cache_if_dirty()
    return render_template("index.html", files=page_files, q=q,
                           art_filter=filters["art"], synced_filter=filters["synced"],
                           plain_filter=filters["plain"], inst_filter=filters["inst"], folder=folder,
                           page=page, total_pages=total_pages, total=total, per_page=PER_PAGE,
                           stats=_library_stats(all_files), link=link, badges=BADGES)


def _resolve_music_file(rel_path: str):
    """Only audio files inside MUSIC_DIR (blocks ../ traversal to other files)."""
    full_path = MUSIC_DIR / rel_path
    try:
        resolved = full_path.resolve()
        resolved.relative_to(MUSIC_DIR.resolve())
    except Exception:
        return None
    if not resolved.exists() or not resolved.is_file():
        return None
    if resolved.suffix.lower() not in AUDIO_EXTS:
        return None
    return resolved


def _request_path():
    """(rel_path, resolved) from ?path= or a JSON body, or an error response."""
    body = request.get_json(silent=True) if request.method == "POST" else None
    rel_path = (request.args.get("path") or (body or {}).get("path") or "").strip()
    if not rel_path:
        return None, (jsonify({"error": "No path provided"}), 400)
    resolved = _resolve_music_file(rel_path)
    if resolved is None:
        return None, (jsonify({"error": "File not found"}), 404)
    return (rel_path, resolved), None


@app.route("/api/tags", methods=["GET", "POST"])
def api_tags():
    found, error = _request_path()
    if error:
        return error
    _rel_path, full_path = found
    try:
        if request.method == "GET":
            return jsonify(read_tags(str(full_path)))
        write_tags(str(full_path), request.get_json(silent=True) or {})
        return jsonify({"success": True})
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/track")
def api_track():
    # Fresh badges/tags for one row (e.g. after a tag job finished)
    found, error = _request_path()
    if error:
        return error
    rel_path, full_path = found
    status, tags = get_file_metadata(full_path, rel_path)
    return jsonify({"rel_path": rel_path, "status": status, **tags})


@app.route("/edit")
def edit():
    rel_path = request.args.get("path")
    return render_template("edit.html", path=rel_path, fields=FIELDS + EXTRA_FIELDS)


@app.route("/api/audio")
def api_audio():
    # Range-capable streaming for the editor's player; no transcoding on the Pi.
    found, error = _request_path()
    if error:
        return error
    return send_file(found[1], mimetype=AUDIO_MIMES[found[1].suffix.lower()], conditional=True)


@app.route("/api/lyrics/search", methods=["POST"])
def api_lyrics_search():
    found, error = _request_path()
    if error:
        return error
    import lyrics  # requests + network code: only loaded when someone searches

    _rel_path, full_path = found
    body = request.get_json(silent=True) or {}
    tags = read_tags(str(full_path))
    artist = (body.get("artist") or tags["artist"]).strip()
    title = (body.get("title") or tags["title"]).strip()
    album = (body.get("album") or tags["album"]).strip()
    if not artist or not title:
        return jsonify({"error": "Artist and title are needed to search."}), 400
    duration = duration_seconds(full_path)
    candidates = lyrics.search_all([artist, tags["artist"]], [title, tags["title"]], album, duration)
    shown = [c.to_dict() for c in candidates if c.ok][:10]
    rejected = [c.to_dict() for c in candidates if not c.ok][:15]
    return jsonify({"query": {"artist": artist, "title": title, "album": album, "duration": duration},
                    "candidates": shown, "rejected": rejected})


# Library thumbnails are cached on disk, keyed by path + mtime + size (so a new
# cover or retag naturally misses). b"" marks "no cover" so those files aren't
# re-parsed on every page view either.
_THUMB_LOCK = threading.Lock()


def _cached_thumbnail(full_path: Path, rel_path: str) -> bytes:
    st = full_path.stat()
    key = hashlib.sha1(f"{rel_path}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")).hexdigest()
    cache_file = THUMB_DIR / (key + ".jpg")
    try:
        return cache_file.read_bytes()
    except FileNotFoundError:
        pass
    # One at a time: a page load fires ~100 of these, and parallel PIL decodes
    # of full-size covers can exhaust the Pi 1's RAM.
    with _THUMB_LOCK:
        try:
            return cache_file.read_bytes()
        except FileNotFoundError:
            pass
        try:
            cover_data, mime = get_cover(str(full_path))
        except Exception:  # unreadable file: cache it as "no cover" too
            cover_data, mime = None, None
        thumb = make_thumbnail(cover_data, mime)[0] if cover_data else b""
        try:
            THUMB_DIR.mkdir(parents=True, exist_ok=True)
            tmp = cache_file.with_suffix(".tmp")
            tmp.write_bytes(thumb)
            tmp.replace(cache_file)
        except OSError:
            pass
        return thumb


@app.route("/api/cover", methods=["GET", "POST"])
def api_cover():
    rel_path = request.args.get("path")
    if not rel_path:
        return jsonify({"error": "No path provided"}), 400
    full_path = _resolve_music_file(rel_path)
    if full_path is None:
        return jsonify({"error": "File not found"}), 404

    if request.method == "GET":
        try:
            # ?thumb=1 returns a tiny 64px JPEG for the library list.
            if request.args.get("thumb") == "1":
                data = _cached_thumbnail(full_path, rel_path)
                mime = _sniff_mime(data) or "image/jpeg"
            else:
                data, mime = get_cover(str(full_path))
            if not data:
                return jsonify({"error": "No cover"}), 404
            # Covers are immutable per file content; cache briefly so the
            # library list with hundreds of <img> stays fast.
            resp = make_response(send_file(io.BytesIO(data), mimetype=mime))
            resp.headers["Cache-Control"] = "public, max-age=3600"
            return resp
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    try:
        if 'file' not in request.files:
            return jsonify({"error": "No file part"}), 400
        file = request.files['file']
        if file.filename == '':
            return jsonify({"error": "No selected file"}), 400
        try:
            image_bytes, mime_type = validate_and_normalize_cover(file.read(), file.content_type)
        except ValueError as ve:
            return jsonify({"error": str(ve)}), 400
        set_cover(str(full_path), image_bytes, mime_type)
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


# --- Live tagger jobs (persistent RAM worker + sequential queue) ---
# tagger_worker.py imports the heavy bot.py pipeline once and stays resident
# in RAM; jobs stream to it over stdin. One job runs at a time (Pi 1 +
# shared bot_work dir); the rest wait queued.
TAG_JOBS: dict = {}
TAG_LOCK = threading.Lock()
TAG_SEQ = 0
# Bumped on every job change so idle pollers get a tiny "unchanged" answer.
TAG_VERSION = 0
MAX_TAG_LOG_LINES = 800
MAX_TAG_JOBS = 100
# Finished jobs (done/error/cancelled) auto-expire after 48h. Running/queued
# jobs never expire. In-memory only — a Flask restart still clears all.
JOB_TTL_SECONDS = 48 * 3600
FINISHED_TAG_STATES = ("done", "error", "cancelled")
# beets -v spams hundreds of internal lines per pass; drop them from the web
# log so the cap keeps real progress (passes, matches, fallbacks).
BEETS_NOISE_RE = re.compile(r"^Sending event: ")
TAG_WORKER_SCRIPT = str(Path(__file__).resolve().parent / "tagger_worker.py")

# Supervisor state for the single persistent worker process.
WORKER: dict = {"proc": None, "warming": False, "current": None, "early": [], "idle_exit": False}

# Lowest CPU + idle IO priority for the worker and its beets children, so a
# tag job on the Pi 1's single core can't starve Flask or SSH.
_LOW_PRIORITY_PREFIX = []
if shutil.which("nice"):
    _LOW_PRIORITY_PREFIX += ["nice", "-n", "19"]
if shutil.which("ionice"):
    _LOW_PRIORITY_PREFIX += ["ionice", "-c", "3"]


def _bump_locked():
    global TAG_VERSION
    TAG_VERSION += 1


def _worker_alive_locked():
    proc = WORKER.get("proc")
    return proc is not None and proc.poll() is None


def _tag_job_append(job: dict, line: str):
    lines = job["log"]
    lines.append(line)
    if len(lines) > MAX_TAG_LOG_LINES:
        drop = len(lines) - MAX_TAG_LOG_LINES
        del lines[:drop]
        job["log_base"] = job.get("log_base", 0) + drop
    _bump_locked()


def _finish_locked(job: dict, state: str, line: str = None):
    job["state"] = state
    job["ended"] = time.time()
    if line:
        _tag_job_append(job, line)
    _bump_locked()


def _prune_old_jobs_locked(now=None):
    """Drop finished jobs older than JOB_TTL_SECONDS. Call with lock held."""
    now = now if now is not None else time.time()
    expired = [jid for jid, job in TAG_JOBS.items()
               if job.get("state") in FINISHED_TAG_STATES
               and job.get("ended") and now - job["ended"] > JOB_TTL_SECONDS]
    for jid in expired:
        TAG_JOBS.pop(jid, None)
    if expired:
        _bump_locked()
    return len(expired)


def _ensure_worker_locked():
    """Spawn the persistent worker if none is alive. Call with TAG_LOCK held."""
    if _worker_alive_locked():
        return True
    webapp_dir = str(Path(__file__).resolve().parent)
    try:
        proc = subprocess.Popen(
            _LOW_PRIORITY_PREFIX + [sys.executable, "-u", TAG_WORKER_SCRIPT],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True, bufsize=1, cwd=webapp_dir,
        )
    except Exception:
        return False
    WORKER["proc"] = proc
    WORKER["warming"] = True
    WORKER["current"] = None
    WORKER["idle_exit"] = False
    threading.Thread(target=_worker_reader, args=(proc,), daemon=True).start()
    return True


def _handle_result_locked(line: str):
    job = WORKER.get("current")
    try:
        res = json.loads(line[len("__RESULT__ "):])
    except Exception:
        res = {"ok": False, "error": "bad worker result"}
    if job is None:
        return
    WORKER["current"] = None
    if res.get("ok"):
        job["returncode"] = 0
        if res.get("matched_pass"):
            _tag_job_append(job, "[matched_pass] %s" % res["matched_pass"])
        if res.get("copied_from"):
            _tag_job_append(job, "[copy-back] enriched file saved from %s" % res["copied_from"])
        _finish_locked(job, "done", "Finished successfully. Reload the library to see updates.")
    else:
        job["returncode"] = 1
        _finish_locked(job, "error", "ERROR: %s" % res.get("error", "worker failed"))
    _dispatch_next_locked()


def _worker_reader(proc):
    """Route worker stdout lines to the current job. Runs in a daemon thread."""
    try:
        assert proc.stdout is not None
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            with TAG_LOCK:
                if WORKER.get("proc") is not proc:
                    return  # superseded by a newer worker
                if line == "WORKER_LOADING":
                    continue
                if line == "WORKER_IDLE_EXIT":
                    # Worker frees its RAM after sitting idle; respawned on demand.
                    WORKER["idle_exit"] = True
                    continue
                if line == "WORKER_READY":
                    WORKER["warming"] = False
                    _dispatch_next_locked()
                    continue
                if line.startswith("__RESULT__ "):
                    _handle_result_locked(line)
                    continue
                cur = WORKER.get("current")
                if cur is not None and cur.get("state") == "running":
                    if not BEETS_NOISE_RE.match(line):
                        _tag_job_append(cur, line)
                else:
                    # Output with no job attached (e.g. import tracebacks when
                    # bot.py is missing) — keep for the next job's log.
                    early = WORKER.setdefault("early", [])
                    early.append(line)
                    del early[:max(0, len(early) - 20)]
    finally:
        with TAG_LOCK:
            if WORKER.get("proc") is proc:
                WORKER["proc"] = None
                WORKER["warming"] = False
                cur = WORKER.get("current")
                WORKER["current"] = None
                if cur is not None and cur.get("state") == "running":
                    if cur.get("cancel_requested"):
                        _finish_locked(cur, "cancelled", "Cancelled by user.")
                    elif WORKER.get("idle_exit"):
                        # Job was sent just as the idle worker exited: retry on a fresh one.
                        cur["state"] = "queued"
                        cur["warm_note"] = False
                        _bump_locked()
                    else:
                        _finish_locked(cur, "error", "ERROR: tagger worker died unexpectedly.")
                    _dispatch_next_locked()


def _dispatch_next_locked():
    """Send the oldest queued job to the resident worker. Call with lock held."""
    if any(job.get("state") == "running" for job in TAG_JOBS.values()):
        return
    queued = sorted((j for j in TAG_JOBS.values() if j.get("state") == "queued"), key=lambda j: j["seq"])
    if not queued:
        return
    nxt = queued[0]
    if not _worker_alive_locked() or WORKER.get("warming"):
        if _ensure_worker_locked():
            if not nxt.get("warm_note"):
                _tag_job_append(nxt, "Starting tagger worker (~10 s on Pi)...")
                nxt["warm_note"] = True
        else:
            _tag_job_append(nxt, "ERROR: could not start tagger worker (tagger_worker.py missing?)")
            _finish_locked(nxt, "error")
        return
    for line in WORKER.pop("early", []):
        _tag_job_append(nxt, line)
    nxt["state"] = "running"
    WORKER["current"] = nxt
    _tag_job_append(nxt, "$ tag %s" % nxt["rel_path"])
    try:
        proc = WORKER["proc"]
        assert proc is not None and proc.stdin is not None
        proc.stdin.write(json.dumps({"id": nxt["id"], "src": nxt["full_path"]}) + "\n")
        proc.stdin.flush()
    except Exception as exc:
        WORKER["proc"] = None
        WORKER["current"] = None
        nxt["state"] = "queued"
        _tag_job_append(nxt, "Worker pipe broke (%s), restarting worker..." % exc)
        _dispatch_next_locked()


def _start_tag_job():
    global TAG_SEQ
    data = request.get_json(silent=True) or {}
    rel_path = (data.get("path") or "").strip()
    if not rel_path:
        return jsonify({"error": "No path provided"}), 400
    resolved = _resolve_music_file(rel_path)
    if resolved is None:
        return jsonify({"error": "File not found"}), 404
    with TAG_LOCK:
        _prune_old_jobs_locked()
        # Drop oldest finished jobs so the dict can't grow forever.
        # Queued/running jobs are never evicted.
        while len(TAG_JOBS) >= MAX_TAG_JOBS:
            finished = sorted((j for j in TAG_JOBS.values() if j.get("state") in FINISHED_TAG_STATES),
                              key=lambda j: j["seq"])
            if not finished:
                break
            TAG_JOBS.pop(finished[0]["id"], None)
        TAG_SEQ += 1
        job_id = uuid.uuid4().hex[:12]
        TAG_JOBS[job_id] = {
            "id": job_id, "rel_path": rel_path, "full_path": str(resolved),
            "state": "queued", "seq": TAG_SEQ,
            "log": [f"Queued #{TAG_SEQ}."], "log_base": 0, "returncode": None,
            "started": time.time(), "ended": None,
            "cancel_requested": False,
        }
        _bump_locked()
        position = sum(1 for j in TAG_JOBS.values() if j.get("state") == "queued")
        _dispatch_next_locked()
        state = TAG_JOBS[job_id]["state"]
    return jsonify({"job_id": job_id, "state": state, "position": position})


@app.route("/api/tag", methods=["POST"])
def api_tag():
    return _start_tag_job()


@app.route("/tag", methods=["POST"])
def legacy_tag():
    # Old dashboard button posted here and got a bare 404.
    # Forward to the same job starter so cached pages keep working.
    return _start_tag_job()


@app.route("/api/tag/status", methods=["GET"])
def api_tag_status():
    # ?since=N returns only log lines after absolute line N (cheap 1 s polling);
    # without it the full log is returned as before.
    job_id = (request.args.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"error": "No job_id provided"}), 400
    since = request.args.get("since", type=int)
    with TAG_LOCK:
        job = TAG_JOBS.get(job_id)
        if job is None:
            return jsonify({"error": "Unknown job_id"}), 404
        base, lines = job.get("log_base", 0), job["log"]
        snapshot = {
            "job_id": job["id"], "rel_path": job["rel_path"],
            "state": job["state"], "returncode": job["returncode"],
            "done": job["state"] in FINISHED_TAG_STATES,
            "next": base + len(lines),
        }
        if since is None:
            snapshot["log"] = "\n".join(lines)
        else:
            snapshot["reset"] = since < base
            snapshot["log"] = "\n".join(lines[max(0, since - base):] if since >= base else lines)
    return jsonify(snapshot)


@app.route("/api/tag/jobs", methods=["GET"])
def api_tag_jobs():
    # Lightweight queue overview for the floating panel (no full logs).
    # Every poll also prunes 48h-expired finished jobs; ?v=<version> answers
    # {"unchanged": true} when nothing happened since that version.
    seen = request.args.get("v", type=int)
    with TAG_LOCK:
        _prune_old_jobs_locked()
        if seen is not None and seen == TAG_VERSION:
            return jsonify({"unchanged": True, "version": TAG_VERSION})
        jobs = sorted(TAG_JOBS.values(), key=lambda j: j["seq"])
        now = time.time()
        items = []
        for j in jobs:
            expires_in = None
            if j["state"] in FINISHED_TAG_STATES and j.get("ended"):
                expires_in = max(0, int(JOB_TTL_SECONDS - (now - j["ended"])))
            items.append({
                "job_id": j["id"], "rel_path": j["rel_path"], "state": j["state"],
                "returncode": j["returncode"],
                "done": j["state"] in FINISHED_TAG_STATES,
                "log_lines": len(j["log"]),
                "tail": "\n".join(j["log"][-2:]),
                "expires_in": expires_in,
            })
        running = sum(1 for j in jobs if j["state"] == "running")
        queued = sum(1 for j in jobs if j["state"] == "queued")
        finished = sum(1 for j in jobs if j["state"] in FINISHED_TAG_STATES)
        version = TAG_VERSION
    return jsonify({"jobs": items, "running": running, "queued": queued,
                    "finished": finished, "total": len(items), "version": version})


@app.route("/api/tag/cancel", methods=["POST"])
def api_tag_cancel():
    data = request.get_json(silent=True) or {}
    job_id = (data.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"error": "No job_id provided"}), 400
    with TAG_LOCK:
        job = TAG_JOBS.get(job_id)
        if job is None:
            return jsonify({"error": "Unknown job_id"}), 404
        state = job.get("state")
        if state == "queued":
            _finish_locked(job, "cancelled", "Cancelled by user (was queued).")
            return jsonify({"job_id": job_id, "state": "cancelled"})
        if state == "running":
            # Terminating the worker kills the warmed imports too; the next
            # queued job restarts it (one-time warm-up cost again).
            job["cancel_requested"] = True
            if WORKER.get("current") is job:
                proc = WORKER.get("proc")
                if proc is not None and proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception as e:
                        return jsonify({"error": f"Could not stop job: {e}"}), 500
            else:
                _finish_locked(job, "cancelled", "Cancelled by user.")
                return jsonify({"job_id": job_id, "state": "cancelled"})
            return jsonify({"job_id": job_id, "state": "running", "cancelling": True})
        return jsonify({"error": f"Job already {state}"}), 400


@app.route("/api/tag/clear", methods=["POST"])
def api_tag_clear():
    with TAG_LOCK:
        done = [jid for jid, j in TAG_JOBS.items() if j.get("state") in FINISHED_TAG_STATES]
        for jid in done:
            TAG_JOBS.pop(jid, None)
        if done:
            _bump_locked()
    return jsonify({"cleared": len(done)})


@app.route("/api/delete", methods=["POST"])
def api_delete():
    data = request.get_json(silent=True) or {}
    rel_path = (data.get("path") or "").strip()
    if not rel_path:
        return jsonify({"error": "No path provided"}), 400
    resolved = _resolve_music_file(rel_path)
    if resolved is None:
        return jsonify({"error": "File not found"}), 404
    try:
        resolved.unlink()
        META_CACHE.pop(rel_path, None)
        _meta_state["dirty"] = True
        _invalidate_scan()
        return jsonify({"success": True})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", debug=False, port=4700, threaded=True)
