from flask import Flask, render_template, request, jsonify
import hashlib
import json
import os
import re
import threading
import time
from pathlib import Path
from manual_tagger import (
    read_tags, write_tags, get_cover, set_cover,
    validate_and_normalize_cover, make_thumbnail, MAX_COVER_BYTES, _sniff_mime,
)
from mutagen import File as MutagenFile

app = Flask(__name__)
# Reject oversized uploads early (cover limit + multipart overhead).
app.config["MAX_CONTENT_LENGTH"] = MAX_COVER_BYTES + 1024 * 1024
MUSIC_DIR = Path("/home/pi/Music")
PER_PAGE = 100
AUDIO_EXTS = (".flac", ".mp3", ".m4a")
LRC_RE = re.compile(r"\[\d{2}:\d{2}\.\d{2,3}\]")
CACHE_DIR = Path.home() / ".cache" / "musicsync"
THUMB_DIR = CACHE_DIR / "thumbs"
META_CACHE_FILE = CACHE_DIR / "meta_cache.json"

def _extract_list_tags(audio, path: Path) -> dict:
    """Lightweight title/artist/album from an already-opened Mutagen file.

    Reuses the single MutagenFile open from the library scan so search
    by tags doesn't double disk I/O on a Pi 1.
    """
    title = artist = album = ""
    try:
        if audio is None:
            return {"title": title, "artist": artist, "album": album}
        if path.suffix.lower() == ".flac":
            get = getattr(audio, "get", None)
            if callable(get):
                title = str(get("title", [""])[0] or "")
                artist = str(get("artist", [""])[0] or "")
                album = str(get("album", [""])[0] or "")
        elif path.suffix.lower() == ".mp3":
            tags = getattr(audio, "tags", None)
            if tags:
                for key, attr in (("TIT2", "title"), ("TPE1", "artist"), ("TALB", "album")):
                    frame = tags.get(key)
                    if frame is not None:
                        text = getattr(frame, "text", [""])
                        if text:
                            if attr == "title":
                                title = str(text[0] or "")
                            elif attr == "artist":
                                artist = str(text[0] or "")
                            else:
                                album = str(text[0] or "")
        elif path.suffix.lower() == ".m4a":
            tags = getattr(audio, "tags", None)
            if tags:
                title = str((tags.get("\xa9nam") or [""])[0])
                artist = str((tags.get("\xa9ART") or [""])[0])
                album = str((tags.get("\xa9alb") or [""])[0])
    except Exception:
        pass
    return {"title": title, "artist": artist, "album": album}

def check_enrichment(path: Path, _audio=None) -> dict:
    try:
        audio = _audio if _audio is not None else MutagenFile(path)
    except:
        audio = None
    has_art = False
    has_synced_lyrics = False
    has_unsynced_lyrics = False
    
    def contains_lrc_timestamps(text):
        return bool(LRC_RE.search(str(text)))
    
    if audio:
        if path.suffix.lower() == ".flac":
            has_art = bool(audio.pictures)
            if audio.tags:
                for k, v_list in audio.tags.items():
                    if k.lower() in ("lyrics", "syncedlyrics"):
                        for v in v_list:
                            if contains_lrc_timestamps(v):
                                has_synced_lyrics = True
                            elif str(v).strip():
                                has_unsynced_lyrics = True
        elif path.suffix.lower() == ".mp3":
            if audio.tags:
                has_art = any(k.startswith("APIC") for k in audio.tags.keys())
                for frame in audio.tags.values():
                    if getattr(frame, "FrameID", "").startswith("SYLT"):
                        has_synced_lyrics = True
                    elif getattr(frame, "FrameID", "").startswith("USLT"):
                        has_unsynced_lyrics = True
        elif path.suffix.lower() == ".m4a":
            if audio.tags:
                has_art = bool(audio.tags.get("covr"))
                for v in audio.tags.get("\xa9lyr") or []:
                    if contains_lrc_timestamps(v):
                        has_synced_lyrics = True
                    elif str(v).strip():
                        has_unsynced_lyrics = True
    return {
        "has_art": has_art,
        "has_synced_lyrics": has_synced_lyrics,
        "has_unsynced_lyrics": has_unsynced_lyrics
    }

# Persisted to disk so a reboot doesn't mean re-opening all 1200+ files with
# Mutagen on the first search (minutes of 100% CPU on a Pi 1).
META_CACHE = {}
META_CACHE_SAVE_INTERVAL = 30
_meta_state = {"dirty": False, "saved_at": 0.0}
try:
    META_CACHE.update(json.loads(META_CACHE_FILE.read_text(encoding="utf-8")))
except Exception:
    pass

def _save_meta_cache_if_dirty(force=False):
    now = time.time()
    if not _meta_state["dirty"] or (not force and now - _meta_state["saved_at"] < META_CACHE_SAVE_INTERVAL):
        return
    _meta_state["dirty"] = False
    _meta_state["saved_at"] = now
    try:
        CACHE_DIR.mkdir(parents=True, exist_ok=True)
        tmp = META_CACHE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(META_CACHE)), encoding="utf-8")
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
    try:
        audio = MutagenFile(path)
    except Exception:
        audio = None
    status = check_enrichment(path, audio)
    tags = _extract_list_tags(audio, path)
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
    files.sort(key=lambda x: x["rel_path"].lower())
    _scan_cache.update(at=now, files=files)
    return files

def _invalidate_scan():
    _scan_cache["files"] = None

@app.route("/")
def index():
    import math
    q = (request.args.get("q") or "").strip()
    art_filter = (request.args.get("art") or "").strip().lower()
    synced_filter = (request.args.get("synced") or "").strip().lower()
    plain_filter = (request.args.get("plain") or "").strip().lower()

    try:
        page = int(request.args.get("page", 1))
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1
    ql = q.lower()

    # Fast scan: collect file paths without opening mutagen for all 1200+ files.
    # Copies, because the loop below annotates items per request.
    raw_files = [dict(item) for item in _scan_library()]

    has_filter = bool(art_filter or synced_filter or plain_filter or ql)
    if has_filter:
        matched = []
        for item in raw_files:
            rel = item["rel_path"].lower()
            name = item["name"].lower()
            status, tags = get_file_metadata(item["path"], item["rel_path"])
            item["status"] = status
            item["title"] = tags["title"]
            item["artist"] = tags["artist"]
            item["album"] = tags["album"]

            if ql:
                hay = " ".join([name, rel, tags["title"].lower(), tags["artist"].lower(), tags["album"].lower()])
                if ql not in hay:
                    continue

            if art_filter == "yes" and not status["has_art"]:
                continue
            if art_filter == "no" and status["has_art"]:
                continue

            if synced_filter == "yes" and not status["has_synced_lyrics"]:
                continue
            if synced_filter == "no" and status["has_synced_lyrics"]:
                continue

            if plain_filter == "yes" and not status["has_unsynced_lyrics"]:
                continue
            if plain_filter == "no" and status["has_unsynced_lyrics"]:
                continue

            matched.append(item)
        target_list = matched
    else:
        target_list = raw_files

    total = len(target_list)
    total_pages = max(1, math.ceil(total / PER_PAGE))
    if page > total_pages:
        page = total_pages
    start = (page - 1) * PER_PAGE
    page_files = target_list[start:start + PER_PAGE]

    # Only load mutagen for files actually displayed on the current page
    for item in page_files:
        if "status" not in item:
            status, tags = get_file_metadata(item["path"], item["rel_path"])
            item["status"] = status
            item["title"] = tags["title"]
            item["artist"] = tags["artist"]
            item["album"] = tags["album"]

    _save_meta_cache_if_dirty()
    return render_template("index.html", files=page_files, q=q,
                           art_filter=art_filter, synced_filter=synced_filter,
                           plain_filter=plain_filter,
                           page=page, total_pages=total_pages, total=total, per_page=PER_PAGE)

@app.route("/api/tags", methods=["GET", "POST"])
def api_tags():
    rel_path = request.args.get("path") or (request.json and request.json.get("path"))
    if not rel_path:
        return jsonify({"error": "No path provided"}), 400
    
    # Only audio files inside MUSIC_DIR (blocks ../ traversal to other files).
    full_path = _resolve_music_file(rel_path)
    if full_path is None:
         return jsonify({"error": "File not found"}), 404

    if request.method == "GET":
        try:
            return jsonify(read_tags(str(full_path)))
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    else:
        try:
            write_tags(str(full_path), request.json)
            return jsonify({"success": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

@app.route("/edit")
def edit():
    rel_path = request.args.get("path")
    return render_template("edit.html", path=rel_path)


from flask import send_file, make_response
import io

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
        cover_data, mime = get_cover(str(full_path))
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
    
    # Only audio files inside MUSIC_DIR (blocks ../ traversal to other files).
    full_path = _resolve_music_file(rel_path)
    if full_path is None:
         return jsonify({"error": "File not found"}), 404

    if request.method == "GET":
        try:
            # ?thumb=1 returns a tiny 64px JPEG for the library list.
            if request.args.get("thumb") == "1":
                thumb = _cached_thumbnail(full_path, rel_path)
                if not thumb:
                    return jsonify({"error": "No cover"}), 404
                resp = make_response(send_file(io.BytesIO(thumb), mimetype=_sniff_mime(thumb) or "image/jpeg"))
                resp.headers["Cache-Control"] = "public, max-age=3600"
                return resp
            cover_data, mime = get_cover(str(full_path))
            if cover_data:
                resp = make_response(send_file(io.BytesIO(cover_data), mimetype=mime))
                # Covers are immutable per file content; cache thumbnails briefly
                # so the library list with hundreds of <img> stays fast.
                resp.headers["Cache-Control"] = "public, max-age=3600"
                return resp
            else:
                return jsonify({"error": "No cover"}), 404
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    else:
        try:
            if 'file' not in request.files:
                return jsonify({"error": "No file part"}), 400
            file = request.files['file']
            if file.filename == '':
                return jsonify({"error": "No selected file"}), 400
            
            image_bytes = file.read()
            mime_type = file.content_type
            try:
                image_bytes, mime_type = validate_and_normalize_cover(
                    image_bytes, mime_type)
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
import json as _json
import subprocess as _subprocess
import sys as _sys
import threading as _threading
import time as _time
import uuid as _uuid

TAG_JOBS: dict = {}
TAG_LOCK = _threading.Lock()
TAG_SEQ = 0
MAX_TAG_LOG_LINES = 800
MAX_TAG_JOBS = 100
# Finished jobs (done/error/cancelled) auto-expire after 48h. Running/queued
# jobs never expire. In-memory only — a Flask restart still clears all.
JOB_TTL_SECONDS = 48 * 3600
FINISHED_TAG_STATES = ("done", "error", "cancelled")
# beets -v spams hundreds of internal lines per pass; drop them from the web
# log so the cap keeps real progress (passes, matches, fallbacks).
BEETS_NOISE_RE = None
try:
    import re as _re
    BEETS_NOISE_RE = _re.compile(r"^Sending event: ")
except Exception:
    BEETS_NOISE_RE = None
TAG_WORKER_SCRIPT = str(Path(__file__).resolve().parent / "tagger_worker.py")

# Supervisor state for the single persistent worker process.
WORKER: dict = {"proc": None, "warming": False, "current": None, "early": [], "idle_exit": False}

# Lowest CPU + idle IO priority for the worker and its beets children, so a
# tag job on the Pi 1's single core can't starve Flask, SSH or the bot.
import shutil as _shutil
_LOW_PRIORITY_PREFIX = []
if _shutil.which("nice"):
    _LOW_PRIORITY_PREFIX += ["nice", "-n", "19"]
if _shutil.which("ionice"):
    _LOW_PRIORITY_PREFIX += ["ionice", "-c", "3"]

def _worker_alive_locked():
    proc = WORKER.get("proc")
    return proc is not None and proc.poll() is None


def _tag_job_append(job: dict, line: str):
    lines = job["log"]
    lines.append(line)
    if len(lines) > MAX_TAG_LOG_LINES:
        del lines[:len(lines) - MAX_TAG_LOG_LINES]


def _prune_old_jobs_locked(now=None):
    """Drop finished jobs older than JOB_TTL_SECONDS. Call with lock held."""
    now = now if now is not None else _time.time()
    expired = [jid for jid, job in TAG_JOBS.items()
               if job.get("state") in FINISHED_TAG_STATES
               and job.get("ended") and now - job["ended"] > JOB_TTL_SECONDS]
    for jid in expired:
        TAG_JOBS.pop(jid, None)
    return len(expired)


def _ensure_worker_locked():
    """Spawn the persistent worker if none is alive. Call with TAG_LOCK held."""
    if _worker_alive_locked():
        return True
    webapp_dir = str(Path(__file__).resolve().parent)
    try:
        proc = _subprocess.Popen(
            _LOW_PRIORITY_PREFIX + [_sys.executable, "-u", TAG_WORKER_SCRIPT],
            stdin=_subprocess.PIPE, stdout=_subprocess.PIPE,
            stderr=_subprocess.STDOUT,
            text=True, bufsize=1, cwd=webapp_dir,
        )
    except Exception:
        return False
    WORKER["proc"] = proc
    WORKER["warming"] = True
    WORKER["current"] = None
    WORKER["idle_exit"] = False
    t = _threading.Thread(target=_worker_reader, args=(proc,), daemon=True)
    t.start()
    return True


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
                    job = WORKER.get("current")
                    try:
                        res = _json.loads(line[len("__RESULT__ "):])
                    except Exception:
                        res = {"ok": False, "error": "bad worker result"}
                    if job is None:
                        continue
                    WORKER["current"] = None
                    job["ended"] = _time.time()
                    if res.get("ok"):
                        job["state"] = "done"
                        job["returncode"] = 0
                        if res.get("matched_pass"):
                            _tag_job_append(job, "[matched_pass] %s" % res["matched_pass"])
                        if res.get("copied_from"):
                            _tag_job_append(job, "[copy-back] enriched file saved from %s" % res["copied_from"])
                        _tag_job_append(job, "Finished successfully. Reload the library to see updates.")
                    else:
                        job["state"] = "error"
                        job["returncode"] = 1
                        _tag_job_append(job, "ERROR: %s" % res.get("error", "worker failed"))
                    _dispatch_next_locked()
                    continue
                cur = WORKER.get("current")
                if cur is not None and cur.get("state") == "running":
                    if BEETS_NOISE_RE is not None and BEETS_NOISE_RE.match(line):
                        continue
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
                        cur["state"] = "cancelled"
                        _tag_job_append(cur, "Cancelled by user.")
                    elif WORKER.get("idle_exit"):
                        # Job was sent just as the idle worker exited: retry on a fresh one.
                        cur["state"] = "queued"
                        cur["warm_note"] = False
                    else:
                        cur["state"] = "error"
                        _tag_job_append(cur, "ERROR: tagger worker died unexpectedly.")
                    if cur["state"] != "queued":
                        cur["ended"] = _time.time()
                    _dispatch_next_locked()


def _dispatch_next_locked():
    """Send the oldest queued job to the resident worker. Call with lock held."""
    for job in TAG_JOBS.values():
        if job.get("state") == "running":
            return
    queued = sorted(
        (j for j in TAG_JOBS.values() if j.get("state") == "queued"),
        key=lambda j: j["seq"],
    )
    if not queued:
        return
    if not _worker_alive_locked() or WORKER.get("warming"):
        if _ensure_worker_locked():
            nxt = queued[0]
            if not nxt.get("warm_note"):
                _tag_job_append(nxt, "Starting tagger worker (~10 s on Pi)...")
                nxt["warm_note"] = True
        else:
            _tag_job_append(queued[0], "ERROR: could not start tagger worker (tagger_worker.py missing?)")
            queued[0]["state"] = "error"
            queued[0]["ended"] = _time.time()
        return
    nxt = queued[0]
    for line in WORKER.pop("early", []):
        _tag_job_append(nxt, line)
    nxt["state"] = "running"
    WORKER["current"] = nxt
    _tag_job_append(nxt, "$ tag %s" % nxt["rel_path"])
    try:
        proc = WORKER["proc"]
        assert proc is not None and proc.stdin is not None
        proc.stdin.write(_json.dumps({"id": nxt["id"], "src": nxt["full_path"]}) + "\n")
        proc.stdin.flush()
    except Exception as exc:
        WORKER["proc"] = None
        WORKER["current"] = None
        nxt["state"] = "queued"
        _tag_job_append(nxt, "Worker pipe broke (%s), restarting worker..." % exc)
        _dispatch_next_locked()


def _resolve_music_file(rel_path: str):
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
            finished = sorted(
                (j for j in TAG_JOBS.values() if j.get("state") in FINISHED_TAG_STATES),
                key=lambda j: j["seq"],
            )
            if not finished:
                break
            TAG_JOBS.pop(finished[0]["id"], None)
        TAG_SEQ += 1
        job_id = _uuid.uuid4().hex[:12]
        TAG_JOBS[job_id] = {
            "id": job_id, "rel_path": rel_path, "full_path": str(resolved),
            "state": "queued", "seq": TAG_SEQ,
            "log": [f"Queued #{TAG_SEQ}."], "returncode": None,
            "started": _time.time(), "ended": None,
            "cancel_requested": False,
        }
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
    job_id = (request.args.get("job_id") or "").strip()
    if not job_id:
        return jsonify({"error": "No job_id provided"}), 400
    with TAG_LOCK:
        job = TAG_JOBS.get(job_id)
        if job is None:
            return jsonify({"error": "Unknown job_id"}), 404
        snapshot = {
            "job_id": job["id"], "rel_path": job["rel_path"],
            "state": job["state"], "log": "\n".join(job["log"]),
            "returncode": job["returncode"],
            "done": job["state"] in FINISHED_TAG_STATES,
        }
    return jsonify(snapshot)


@app.route("/api/tag/jobs", methods=["GET"])
def api_tag_jobs():
    # Lightweight queue overview for the floating panel (no full logs).
    # Every poll also prunes 48h-expired finished jobs.
    with TAG_LOCK:
        _prune_old_jobs_locked()
        jobs = sorted(TAG_JOBS.values(), key=lambda j: j["seq"])
        now = _time.time()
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
    return jsonify({"jobs": items, "running": running, "queued": queued,
                    "finished": finished, "total": len(items)})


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
            job["state"] = "cancelled"
            job["ended"] = _time.time()
            _tag_job_append(job, "Cancelled by user (was queued).")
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
                job["state"] = "cancelled"
                job["ended"] = _time.time()
                _tag_job_append(job, "Cancelled by user.")
                return jsonify({"job_id": job_id, "state": "cancelled"})
            return jsonify({"job_id": job_id, "state": "running", "cancelling": True})
        return jsonify({"error": f"Job already {state}"}), 400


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
