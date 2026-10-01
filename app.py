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

if __name__ == "__main__":
    app.run(host="0.0.0.0", debug=False, port=5000)
