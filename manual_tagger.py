import os
from pathlib import Path
from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.mp3 import MP3
from mutagen.id3 import ID3, TIT2, TPE1, TALB, USLT
from mutagen.mp4 import MP4, MP4Cover
import mutagen.id3

# iTunes-style atoms used by .m4a files
MP4_KEYS = {"title": "\xa9nam", "artist": "\xa9ART", "album": "\xa9alb", "lyrics": "\xa9lyr"}

def read_tags(path: str):
    res = {
        "title": "",
        "artist": "",
        "album": "",
        "lyrics": ""
    }
    
    if path.lower().endswith('.flac'):
        audio = FLAC(path)
        res["title"] = audio.get("title", [""])[0]
        res["artist"] = audio.get("artist", [""])[0]
        res["album"] = audio.get("album", [""])[0]
        res["lyrics"] = audio.get("lyrics", [""])[0]
    elif path.lower().endswith('.mp3'):
        audio = MP3(path)
        if audio.tags:
            res["title"] = audio.tags.get("TIT2", TIT2(encoding=3, text=[""])).text[0]
            res["artist"] = audio.tags.get("TPE1", TPE1(encoding=3, text=[""])).text[0]
            res["album"] = audio.tags.get("TALB", TALB(encoding=3, text=[""])).text[0]
            
            uslt_frames = [frame for frame in audio.tags.values() if isinstance(frame, USLT)]
            if uslt_frames:
                res["lyrics"] = uslt_frames[0].text
    elif path.lower().endswith('.m4a'):
        audio = MP4(path)
        if audio.tags:
            for field, key in MP4_KEYS.items():
                values = audio.tags.get(key)
                if values:
                    res[field] = str(values[0])

    return res

def write_tags(path: str, data: dict):
    if path.lower().endswith('.flac'):
        audio = FLAC(path)
        audio["title"] = [data.get("title", "")]
        audio["artist"] = [data.get("artist", "")]
        audio["album"] = [data.get("album", "")]
        audio["lyrics"] = [data.get("lyrics", "")]
        audio.save()
    elif path.lower().endswith('.mp3'):
        audio = MP3(path)
        if audio.tags is None:
            audio.add_tags()
        
        audio.tags.add(TIT2(encoding=3, text=data.get("title", "")))
        audio.tags.add(TPE1(encoding=3, text=data.get("artist", "")))
        audio.tags.add(TALB(encoding=3, text=data.get("album", "")))
        
        audio.tags.delall("USLT")
        audio.tags.add(USLT(encoding=3, lang='eng', desc='', text=data.get("lyrics", "")))
        audio.save()
    elif path.lower().endswith('.m4a'):
        audio = MP4(path)
        if audio.tags is None:
            audio.add_tags()
        for field, key in MP4_KEYS.items():
            audio.tags[key] = [data.get(field, "")]
        audio.save()

from mutagen.flac import Picture
from mutagen.id3 import APIC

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
    import io as _io
    HAS_PIL = True
except ImportError:  # keep Pi1 dashboard working without Pillow
    HAS_PIL = False

def _sniff_mime(image_bytes: bytes) -> str | None:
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
    if claimed not in ALLOWED_MIMES:
        raise ValueError(f"Unsupported type '{claimed}'. Use JPEG, PNG or WebP.")

    sniffed = _sniff_mime(image_bytes)
    if sniffed is None:
        raise ValueError("File is not a valid JPEG/PNG/WebP image.")
    # Trust actual content over the claimed content-type, except allow
    # browsers that send image/jpg alias.
    if claimed in ("image/jpg",):
        claimed = "image/jpeg"

    if not HAS_PIL:
        # Lightweight fallback for constrained hardware: no resize, keep bytes.
        return image_bytes, sniffed

    try:
        img = Image.open(_io.BytesIO(image_bytes))
        img.verify()
        img = Image.open(_io.BytesIO(image_bytes))  # reopen after verify()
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
    out = _io.BytesIO()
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
    import io as _io
    try:
        img = Image.open(_io.BytesIO(image_bytes))
        # JPEG only: let libjpeg decode at 1/2..1/8 scale instead of the full
        # 1000px+ image. Much less CPU and RAM on a Pi 1.
        img.draft("RGB", (size * 2, size * 2))
        img = img.convert("RGB")
        w, h = img.size
        side = min(w, h)
        img = img.crop(((w - side) // 2, (h - side) // 2,
                        (w + side) // 2, (h + side) // 2))
        img = img.resize((size, size), Image.LANCZOS)
        out = _io.BytesIO()
        img.save(out, format="JPEG", quality=75, optimize=True)
        return out.getvalue(), "image/jpeg"
    except Exception:
        return image_bytes, mime

def get_cover(path: str):
    if path.lower().endswith('.flac'):
        audio = FLAC(path)
        if audio.pictures:
            return audio.pictures[0].data, audio.pictures[0].mime
    elif path.lower().endswith('.mp3'):
        audio = MP3(path)
        if audio.tags:
            for tag in audio.tags.values():
                if isinstance(tag, APIC):
                    return tag.data, tag.mime
    elif path.lower().endswith('.m4a'):
        audio = MP4(path)
        covers = audio.tags.get("covr") if audio.tags else None
        if covers:
            mime = "image/png" if covers[0].imageformat == MP4Cover.FORMAT_PNG else "image/jpeg"
            return bytes(covers[0]), mime
    return None, None

def set_cover(path: str, image_bytes: bytes, mime_type: str):
    if path.lower().endswith('.flac'):
        audio = FLAC(path)
        pic = Picture()
        pic.type = 3 # Cover (front)
        pic.mime = mime_type
        pic.desc = 'Cover'
        pic.data = image_bytes
        audio.clear_pictures()
        audio.add_picture(pic)
        audio.save()
    elif path.lower().endswith('.mp3'):
        audio = MP3(path)
        if audio.tags is None:
            audio.add_tags()
        audio.tags.delall("APIC")
        audio.tags.add(
            APIC(
                encoding=3, # utf-8
                mime=mime_type,
                type=3, # front cover
                desc='Cover',
                data=image_bytes
            )
        )
        audio.save()
    elif path.lower().endswith('.m4a'):
        # MP4 cover atoms only support JPEG and PNG (WebP is converted to JPEG upstream).
        audio = MP4(path)
        if audio.tags is None:
            audio.add_tags()
        fmt = MP4Cover.FORMAT_PNG if mime_type == "image/png" else MP4Cover.FORMAT_JPEG
        audio.tags["covr"] = [MP4Cover(image_bytes, imageformat=fmt)]
        audio.save()
