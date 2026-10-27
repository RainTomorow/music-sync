import io
import re
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, TALB, TCON, TDRC, TIT2, TPE1, TPE2, TPOS, TRCK, USLT
from mutagen.mp3 import MP3
from mutagen.mp4 import MP4, MP4Cover

# Always written by the editor (an empty value clears the field).
FIELDS = ("title", "artist", "album", "lyrics")
# Written only when the request carries them, so older clients keep working.
EXTRA_FIELDS = ("albumartist", "date", "tracknumber", "discnumber", "genre")

ID3_FRAMES = {"title": TIT2, "artist": TPE1, "album": TALB, "albumartist": TPE2,
              "date": TDRC, "tracknumber": TRCK, "discnumber": TPOS, "genre": TCON}
# iTunes-style atoms used by .m4a files
MP4_KEYS = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb", "lyrics": "\xa9lyr",
            "albumartist": "aART", "date": "\xa9day", "genre": "\xa9gen"}
MP4_PAIRS = {"tracknumber": "trkn", "discnumber": "disk"}

LRC_RE = re.compile(r"\[\d{2}:\d{2}\.\d{2,3}\]")
# Lyrics that only say the track has no vocals. The tagger writes INSTRUMENTAL_LYRICS
# once it is sure; the library shows such tracks as instrumental, not as plain lyrics.
INSTRUMENTAL_LYRICS = "[Instrumental]"
INSTRUMENTAL_RE = re.compile(r"^\W*(?:instrumental|инструментал)\W*$", re.I)
NUMBER_PAIR_RE = re.compile(r"^\s*(\d+)\s*(?:/\s*(\d+)\s*)?$")


def _ext(path) -> str:
    return Path(path).suffix.lower()


def _text(value) -> str:
    return "" if value is None else str(value)


def inspect_audio(path, audio=None):
    """(status, tags) for the library list from a single Mutagen open.

    status: has_art / has_synced_lyrics / has_unsynced_lyrics / instrumental
    tags:   title / artist / album
    Unreadable files report everything as missing instead of raising.
    """
    status = {"has_art": False, "has_synced_lyrics": False, "has_unsynced_lyrics": False, "instrumental": False}
    tags = {"title": "", "artist": "", "album": ""}
    try:
        audio = audio if audio is not None else MutagenFile(path)
    except Exception:
        audio = None
    if audio is None:
        return status, tags
    ext = _ext(path)
    texts = []
    try:
        if ext == ".flac":
            status["has_art"] = bool(audio.pictures)
            if audio.tags:
                texts = [v for k, values in audio.tags.items() if k.lower() in ("lyrics", "syncedlyrics")
                         for v in values]
                for key in tags:
                    tags[key] = _text(audio.get(key, [""])[0])
        elif ext == ".mp3":
            id3 = audio.tags
            if id3:
                status["has_art"] = any(k.startswith("APIC") for k in id3.keys())
                for frame in id3.values():
                    fid = getattr(frame, "FrameID", "")
                    if fid == "SYLT":
                        status["has_synced_lyrics"] = True
                    elif fid == "USLT":
                        texts.append(frame.text)
                for key, frame_cls in (("title", TIT2), ("artist", TPE1), ("album", TALB)):
                    text = getattr(id3.get(frame_cls.__name__), "text", None)
                    if text:
                        tags[key] = _text(text[0])
        elif ext == ".m4a":
            mp4 = audio.tags
            if mp4:
                status["has_art"] = bool(mp4.get("covr"))
                texts = list(mp4.get(MP4_KEYS["lyrics"]) or [])
                for key in tags:
                    tags[key] = _text((mp4.get(MP4_KEYS[key]) or [""])[0])
        else:
            easy = MutagenFile(path, easy=True)
            if easy:
                texts = list(easy.get("lyrics") or [])
                for key in tags:
                    tags[key] = _text((easy.get(key) or [""])[0])
    except Exception:
        pass
    for value in texts:
        value = _text(value)
        if LRC_RE.search(value):
            status["has_synced_lyrics"] = True
        elif INSTRUMENTAL_RE.match(value):
            status["instrumental"] = True
        elif value.strip():
            status["has_unsynced_lyrics"] = True
    return status, tags


def check_enrichment(path) -> dict:
    return inspect_audio(path)[0]


def duration_seconds(path):
    try:
        audio = MutagenFile(path)
        length = audio.info.length if audio is not None else 0
    except Exception:
        return None
    return float(length) if length and length > 0 else None


def _number_pair(value: str):
    if not value.strip():
        return None
    m = NUMBER_PAIR_RE.match(value)
    if not m:
        raise ValueError(f"'{value}' is not a valid number (use 3 or 3/12).")
    return int(m.group(1)), int(m.group(2) or 0)


def read_tags(path: str):
    res = dict.fromkeys(FIELDS + EXTRA_FIELDS, "")
    ext = _ext(path)
    if ext == ".flac":
        audio = FLAC(path)
        for key in res:
            res[key] = audio.get(key, [""])[0]
        if not res["lyrics"]:
            res["lyrics"] = audio.get("syncedlyrics", [""])[0]
    elif ext == ".mp3":
        audio = MP3(path)
        if audio.tags:
            for key, frame_cls in ID3_FRAMES.items():
                frame = audio.tags.get(frame_cls.__name__)
                if frame is not None and frame.text:
                    res[key] = frame.genres[0] if key == "genre" and frame.genres else _text(frame.text[0])
            uslt_frames = audio.tags.getall("USLT")
            if uslt_frames:
                res["lyrics"] = uslt_frames[0].text
    elif ext == ".m4a":
        audio = MP4(path)
        if audio.tags:
            for key, atom in MP4_KEYS.items():
                values = audio.tags.get(atom)
                if values:
                    res[key] = _text(values[0])
            for key, atom in MP4_PAIRS.items():
                values = audio.tags.get(atom)
                if values:
                    num, total = values[0]
                    res[key] = f"{num}/{total}" if total else _text(num)
    return res


def write_tags(path: str, data: dict):
    values = {key: _text(data.get(key, "")) for key in FIELDS}
    values.update({key: _text(data[key]).strip() for key in EXTRA_FIELDS if key in data})
    for key in MP4_PAIRS:
        if key in values:
            _number_pair(values[key])
    ext = _ext(path)
    if ext == ".flac":
        audio = FLAC(path)
        for key, value in values.items():
            if value or key in FIELDS:
                audio[key] = [value]
            else:
                audio.pop(key, None)
        audio.save()
    elif ext == ".mp3":
        audio = MP3(path)
        if audio.tags is None:
            audio.add_tags()
        for key, value in values.items():
            if key == "lyrics":
                audio.tags.delall("USLT")
                audio.tags.add(USLT(encoding=3, lang="eng", desc="", text=value))
            elif value or key in FIELDS:
                audio.tags.add(ID3_FRAMES[key](encoding=3, text=value))
            else:
                audio.tags.delall(ID3_FRAMES[key].__name__)
        audio.save()
    elif ext == ".m4a":
        audio = MP4(path)
        if audio.tags is None:
            audio.add_tags()
        for key, value in values.items():
            if key in MP4_PAIRS:
                pair = _number_pair(value)
                if pair:
                    audio.tags[MP4_PAIRS[key]] = [pair]
                else:
                    audio.tags.pop(MP4_PAIRS[key], None)
            elif value or key in FIELDS:
                audio.tags[MP4_KEYS[key]] = [value]
            else:
                audio.tags.pop(MP4_KEYS[key], None)
        audio.save()


# --- Canonical album-art constraints (Spotify/Apple/MusicBrainz compatible) ---
# Square art, JPEG/PNG, 300px min, 3000px max, <=5MB upload, normalized to <=1000px.
MAX_COVER_BYTES = 5 * 1024 * 1024
MIN_COVER_DIM = 300
MAX_COVER_DIM = 3000
TARGET_COVER_SIZE = 1000  # longest side after normalization
THUMB_SIZE = 64
ALLOWED_MIMES = ("image/jpeg", "image/png", "image/webp")

try:
    from PIL import Image
    HAS_PIL = True
except ImportError:  # keep Pi1 dashboard working without Pillow
    HAS_PIL = False


def _sniff_mime(image_bytes: bytes):
    if image_bytes[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if image_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


def validate_and_normalize_cover(image_bytes: bytes, mime_type: str):
    """Validate upload against canonical constraints, normalize size.

    Returns (normalized_bytes, mime). Raises ValueError on violation.
    - formats: JPEG/PNG/WebP (WebP converted to JPEG for player compat)
    - size: <= MAX_COVER_BYTES
    - dimensions: MIN_COVER_DIM..MAX_COVER_DIM each side (checked if Pillow present)
    - normalization (Pillow only): center-crop to square, downscale so the
      longest side <= TARGET_COVER_SIZE, re-encode JPEG q85 / PNG optimized.
    Without Pillow: only magic-byte + size checks, bytes stored as-is.
    """
    if not image_bytes:
        raise ValueError("Empty image.")
    if len(image_bytes) > MAX_COVER_BYTES:
        raise ValueError(
            f"Image too large ({len(image_bytes) // 1024}KB). Max is "
            f"{MAX_COVER_BYTES // (1024 * 1024)}MB."
        )

    claimed = (mime_type or "").split(";")[0].strip().lower()
    if claimed == "image/jpg":  # alias some browsers send
        claimed = "image/jpeg"
    if claimed not in ALLOWED_MIMES:
        raise ValueError(f"Unsupported type '{claimed}'. Use JPEG, PNG or WebP.")

    # Trust actual content over the claimed content-type.
    sniffed = _sniff_mime(image_bytes)
    if sniffed is None:
        raise ValueError("File is not a valid JPEG/PNG/WebP image.")

    if not HAS_PIL:
        # Lightweight fallback for constrained hardware: no resize, keep bytes.
        return image_bytes, sniffed

    try:
        img = Image.open(io.BytesIO(image_bytes))
        img.verify()
        img = Image.open(io.BytesIO(image_bytes))  # reopen after verify()
    except Exception:
        raise ValueError("Corrupt or unreadable image.")

    w, h = img.size
    if w < MIN_COVER_DIM or h < MIN_COVER_DIM:
        raise ValueError(
            f"Image too small ({w}x{h}px). Minimum is {MIN_COVER_DIM}x{MIN_COVER_DIM}px."
        )
    if w > MAX_COVER_DIM or h > MAX_COVER_DIM:
        raise ValueError(
            f"Image too large ({w}x{h}px). Maximum is {MAX_COVER_DIM}x{MAX_COVER_DIM}px."
        )

    # Center-crop to square (canonical album art is square).
    if w != h:
        side = min(w, h)
        left = (w - side) // 2
        top = (h - side) // 2
        img = img.crop((left, top, left + side, top + side))

    if img.size[0] > TARGET_COVER_SIZE:
        img = img.resize((TARGET_COVER_SIZE, TARGET_COVER_SIZE), Image.LANCZOS)

    has_alpha = img.mode in ("RGBA", "LA")
    out = io.BytesIO()
    if sniffed == "image/png" and has_alpha:
        img.save(out, format="PNG", optimize=True)
        return out.getvalue(), "image/png"
    # JPEG for everything else (incl. WebP -> JPEG for ID3/player compat).
    if img.mode in ("RGBA", "LA", "P"):
        bg = Image.new("RGB", img.size, (0, 0, 0))
        if img.mode == "P":
            img = img.convert("RGBA")
        bg.paste(img, mask=img.split()[-1])
        img = bg
    else:
        img = img.convert("RGB")
    img.save(out, format="JPEG", quality=85, optimize=True)
    return out.getvalue(), "image/jpeg"


def make_thumbnail(image_bytes: bytes, mime: str, size: int = THUMB_SIZE):
    """Return a small square JPEG thumbnail for list views."""
    if not HAS_PIL:
        return image_bytes, mime
    try:
        img = Image.open(io.BytesIO(image_bytes))
        # JPEG only: let libjpeg decode at 1/2..1/8 scale instead of the full
        # 1000px+ image. Much less CPU and RAM on a Pi 1.
        img.draft("RGB", (size * 2, size * 2))
        img = img.convert("RGB")
        w, h = img.size
        side = min(w, h)
        img = img.crop(((w - side) // 2, (h - side) // 2,
                        (w + side) // 2, (h + side) // 2))
        img = img.resize((size, size), Image.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=75, optimize=True)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return image_bytes, mime


def get_cover(path: str):
    ext = _ext(path)
    if ext == ".flac":
        audio = FLAC(path)
        if audio.pictures:
            return audio.pictures[0].data, audio.pictures[0].mime
    elif ext == ".mp3":
        audio = MP3(path)
        if audio.tags:
            for tag in audio.tags.values():
                if isinstance(tag, APIC):
                    return tag.data, tag.mime
    elif ext == ".m4a":
        audio = MP4(path)
        covers = audio.tags.get("covr") if audio.tags else None
        if covers:
            mime = "image/png" if covers[0].imageformat == MP4Cover.FORMAT_PNG else "image/jpeg"
            return bytes(covers[0]), mime
    return None, None


def set_cover(path: str, image_bytes: bytes, mime_type: str):
    ext = _ext(path)
    if ext == ".flac":
        audio = FLAC(path)
        pic = Picture()
        pic.type = 3  # Cover (front)
        pic.mime = mime_type
        pic.desc = 'Cover'
        pic.data = image_bytes
        audio.clear_pictures()
        audio.add_picture(pic)
        audio.save()
    elif ext == ".mp3":
        audio = MP3(path)
        if audio.tags is None:
            audio.add_tags()
        audio.tags.delall("APIC")
        audio.tags.add(APIC(encoding=3, mime=mime_type, type=3, desc='Cover', data=image_bytes))
        audio.save()
    elif ext == ".m4a":
        # MP4 cover atoms only support JPEG and PNG (WebP is converted to JPEG upstream).
        audio = MP4(path)
        if audio.tags is None:
            audio.add_tags()
        fmt = MP4Cover.FORMAT_PNG if mime_type == "image/png" else MP4Cover.FORMAT_JPEG
        audio.tags["covr"] = [MP4Cover(image_bytes, imageformat=fmt)]
        audio.save()
