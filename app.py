from flask import Flask, render_template, request, jsonify
import os
import re
from pathlib import Path
from manual_tagger import (
    read_tags, write_tags, get_cover, set_cover,
    validate_and_normalize_cover, make_thumbnail, MAX_COVER_BYTES,
)
from mutagen import File as MutagenFile

app = Flask(__name__)
# Reject oversized uploads early (cover limit + multipart overhead).
app.config["MAX_CONTENT_LENGTH"] = MAX_COVER_BYTES + 1024 * 1024
MUSIC_DIR = Path("/home/pi/Music")
PER_PAGE = 100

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
        return bool(re.search(r"\[\d{2}:\d{2}\.\d{2,3}\]", str(text)))
    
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
    return {
        "has_art": has_art,
        "has_synced_lyrics": has_synced_lyrics,
        "has_unsynced_lyrics": has_unsynced_lyrics
    }

@app.route("/")
def index():
    import math
    q = (request.args.get("q") or "").strip()
    try:
        page = int(request.args.get("page", 1))
    except (TypeError, ValueError):
        page = 1
    if page < 1:
        page = 1
    ql = q.lower()

    files = []
    for root, dirs, filenames in os.walk(MUSIC_DIR):
        if ".trash" in root or "_playlists" in root:
            continue
        for f in filenames:
            if f.lower().endswith((".flac", ".mp3")):
                path = Path(root) / f
                try:
                    # Single Mutagen open per file: status + tags together.
                    try:
                        audio = MutagenFile(path)
                    except Exception:
                        audio = None
                    # Reuse audio for enrichment to avoid a second open.
                    # check_enrichment re-opens; instead inline via same object:
                    status = check_enrichment(path, audio)
                    tags = _extract_list_tags(audio, path)
                    if ql:
                        hay = " ".join([
                            f.lower(), tags["title"].lower(),
                            tags["artist"].lower(), tags["album"].lower(),
                        ])
                        if ql not in hay:
                            continue
                    files.append({
                        "name": f,
                        "rel_path": str(path.relative_to(MUSIC_DIR)),
                        "status": status,
                        "title": tags["title"],
                        "artist": tags["artist"],
                        "album": tags["album"],
                    })
                except Exception:
                    pass
    files.sort(key=lambda x: x["rel_path"].lower())
    total = len(files)
    total_pages = max(1, math.ceil(total / PER_PAGE))
    if page > total_pages:
        page = total_pages
    start = (page - 1) * PER_PAGE
    page_files = files[start:start + PER_PAGE]
    return render_template("index.html", files=page_files, q=q, page=page,
                           total_pages=total_pages, total=total, per_page=PER_PAGE)

@app.route("/api/tags", methods=["GET", "POST"])
def api_tags():
    rel_path = request.args.get("path") or (request.json and request.json.get("path"))
    if not rel_path:
        return jsonify({"error": "No path provided"}), 400
    
    full_path = MUSIC_DIR / rel_path
    if not full_path.exists():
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

@app.route("/api/cover", methods=["GET", "POST"])
def api_cover():
    rel_path = request.args.get("path")
    if not rel_path:
        return jsonify({"error": "No path provided"}), 400
    
    full_path = MUSIC_DIR / rel_path
    if not full_path.exists():
         return jsonify({"error": "File not found"}), 404

    if request.method == "GET":
        try:
            cover_data, mime = get_cover(str(full_path))
            if cover_data:
                # ?thumb=1 returns a tiny 64px JPEG for the library list.
                if request.args.get("thumb") == "1":
                    cover_data, mime = make_thumbnail(cover_data, mime)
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

# --- Live tagger jobs (Run Tagger with streaming status + queue) ---
# One job runs at a time (Pi 1 + shared bot_work dir); the rest wait queued.
import subprocess as _subprocess
import sys as _sys
import threading as _threading
import time as _time
import uuid as _uuid

TAG_JOBS: dict = {}
TAG_LOCK = _threading.Lock()
TAG_SEQ = 0
MAX_TAG_LOG_LINES = 500
MAX_TAG_JOBS = 100
FINISHED_TAG_STATES = ("done", "error", "cancelled")

# Mirrors tagger.async_tag_file (workspace copy -> pipeline -> copy back),
# but streams the pipeline's own log_lines + logger output to stdout so the
# web UI shows a verbose live log. bot.py only configures logging under
# __main__, so when imported its log.info lines would otherwise be dropped,
# and tagger.py discards the returned {"log": ...} dict.
TAG_WORKER_SNIPPET = """
import sys, asyncio, shutil, logging
from pathlib import Path

_h = logging.StreamHandler(sys.stdout)
_h.setFormatter(logging.Formatter("[%(name)s] %(message)s"))
for _n in ("tagger_bot", "beets"):
    _lg = logging.getLogger(_n)
    _lg.addHandler(_h)
    _lg.setLevel(logging.INFO)

print("Loading tagger (imports can take a while on Pi)...", flush=True)
from bot import run_tagging_pipeline

async def _main():
    src = Path(sys.argv[1])
    work_root = Path.cwd() / "bot_work"
    incoming = work_root / "incoming"
    processed = work_root / "processed"
    if work_root.exists():
        shutil.rmtree(work_root, ignore_errors=True)
    incoming.mkdir(parents=True, exist_ok=True)
    processed.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, incoming / src.name)
    result = await run_tagging_pipeline(work_root, original_filename=src.name, verbose_all=True)
    print(result.get("log", ""), flush=True)
    print("[matched_pass] %s" % (result.get("matched_pass"),), flush=True)
    # manual_fallback organizes output into Artist/Album subdirs, so the
    # enriched file is rarely at processed/<original name> — search for it.
    outs = sorted(
        p for p in processed.rglob("*")
        if p.is_file() and p.suffix.lower() in (".flac", ".mp3", ".m4a", ".ogg", ".wav")
    )
    if outs:
        shutil.copy2(outs[0], src)
        print("[copy-back] enriched file saved from %s" % (outs[0].relative_to(processed),), flush=True)
    else:
        print("[warn] pipeline produced no output file; original left untouched", flush=True)

asyncio.run(_main())
print("DONE", flush=True)
"""


def _tag_job_append(job: dict, line: str):
    lines = job["log"]
    lines.append(line)
    if len(lines) > MAX_TAG_LOG_LINES:
        del lines[:len(lines) - MAX_TAG_LOG_LINES]


def _maybe_start_next_locked():
    """Pick the oldest queued job and run it. Call with TAG_LOCK held."""
    for job in TAG_JOBS.values():
        if job.get("state") == "running":
            return
    queued = [j for j in TAG_JOBS.values() if j.get("state") == "queued"]
    if not queued:
        return
    nxt = min(queued, key=lambda j: j["seq"])
    nxt["state"] = "running"
    t = _threading.Thread(target=_run_tag_job, args=(nxt["id"],), daemon=True)
    t.start()


def _run_tag_job(job_id: str):
    job = TAG_JOBS.get(job_id)
    if job is None:
        return
    with TAG_LOCK:
        _tag_job_append(job, f"$ tag {job['rel_path']}")
        _tag_job_append(job, "Starting enrichment (beets + lyrics pipeline)...")
        full_path_str = job["full_path"]
    webapp_dir = str(Path(__file__).resolve().parent)
    try:
        proc = _subprocess.Popen(
            [_sys.executable, "-u", "-c", TAG_WORKER_SNIPPET, full_path_str],
            stdout=_subprocess.PIPE, stderr=_subprocess.STDOUT,
            text=True, bufsize=1, cwd=webapp_dir,
        )
    except Exception as e:
        with TAG_LOCK:
            _tag_job_append(job, f"ERROR: could not start tagger: {e}")
            job["state"] = "error"
            job["ended"] = _time.time()
            _maybe_start_next_locked()
        return
    with TAG_LOCK:
        job["proc"] = proc
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            with TAG_LOCK:
                _tag_job_append(job, line.rstrip("\n"))
        rc = proc.wait()
    except Exception as e:
        with TAG_LOCK:
            _tag_job_append(job, f"ERROR: {e}")
            job["state"] = "error"
            job["ended"] = _time.time()
            job.pop("proc", None)
            _maybe_start_next_locked()
        return
    with TAG_LOCK:
        job["returncode"] = rc
        job["ended"] = _time.time()
        job.pop("proc", None)
        if job.get("cancel_requested"):
            job["state"] = "cancelled"
            _tag_job_append(job, "Cancelled by user.")
        elif rc == 0:
            job["state"] = "done"
            _tag_job_append(job, "Finished successfully. Reload the library to see updates.")
        else:
            job["state"] = "error"
            _tag_job_append(job, f"Tagger exited with code {rc}.")
        _maybe_start_next_locked()


def _resolve_music_file(rel_path: str):
    full_path = MUSIC_DIR / rel_path
    try:
        resolved = full_path.resolve()
        resolved.relative_to(MUSIC_DIR.resolve())
    except Exception:
        return None
    if not resolved.exists() or not resolved.is_file():
        return None
    if resolved.suffix.lower() not in (".flac", ".mp3"):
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
        _maybe_start_next_locked()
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
    with TAG_LOCK:
        jobs = sorted(TAG_JOBS.values(), key=lambda j: j["seq"])
        items = [{
            "job_id": j["id"], "rel_path": j["rel_path"], "state": j["state"],
            "returncode": j["returncode"],
            "done": j["state"] in FINISHED_TAG_STATES,
            "log_lines": len(j["log"]),
            "tail": "\n".join(j["log"][-2:]),
        } for j in jobs]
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
            job["cancel_requested"] = True
            proc = job.get("proc")
            if proc is not None:
                try:
                    proc.terminate()
                except Exception as e:
                    return jsonify({"error": f"Could not stop job: {e}"}), 500
            return jsonify({"job_id": job_id, "state": "running", "cancelling": True})
        return jsonify({"error": f"Job already {state}"}), 400


if __name__ == "__main__":
    app.run(host="0.0.0.0", debug=False, port=5000, threaded=True)
