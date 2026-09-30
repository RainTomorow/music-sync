from flask import Flask, render_template, request, jsonify
import os
import re
from pathlib import Path
from manual_tagger import read_tags, write_tags
from mutagen import File as MutagenFile

app = Flask(__name__)
MUSIC_DIR = Path("/home/pi/Music")

def check_enrichment(path: Path) -> dict:
    try:
        audio = MutagenFile(path)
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
    files = []
    for root, dirs, filenames in os.walk(MUSIC_DIR):
        if ".trash" in root or "_playlists" in root:
            continue
        for f in filenames:
            if f.lower().endswith((".flac", ".mp3")):
                path = Path(root) / f
                try:
                    status = check_enrichment(path)
                    files.append({
                        "name": f,
                        "rel_path": str(path.relative_to(MUSIC_DIR)),
                        "status": status
                    })
                except Exception as e:
                    pass
    return render_template("index.html", files=files)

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


from flask import send_file
import io
from manual_tagger import get_cover, set_cover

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
                return send_file(io.BytesIO(cover_data), mimetype=mime)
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
            set_cover(str(full_path), image_bytes, mime_type)
            return jsonify({"success": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500

if __name__ == "__main__":
    app.run(host="0.0.0.0", debug=False, port=5000)
