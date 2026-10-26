"""Tiny synthetic audio files (no ffmpeg needed, so the tests also run on the Pi)."""
import io
import struct

from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, TALB, TIT2, TPE1, TPE2, USLT

SYNCED = "[00:01.00]First line\n[00:02.50]Second line\n[00:03.10]Third line"
PLAIN = "First line\nSecond line\nThird line"


def make_flac(path, seconds=3.0, **tags):
    """Header-only FLAC: STREAMINFO says `seconds` long, which is all Mutagen reads."""
    rate, total = 44100, int(44100 * seconds)
    info = struct.pack(">HH", 4096, 4096) + b"\x00" * 6
    info += struct.pack(">Q", (rate << 44) | (1 << 41) | (15 << 36) | total) + b"\x00" * 16
    with open(path, "wb") as fh:
        fh.write(b"fLaC" + bytes([0x80]) + len(info).to_bytes(3, "big") + info)
    audio = FLAC(path)
    picture = tags.pop("picture", None)
    for key, value in tags.items():
        audio[key] = value
    if picture:
        pic = Picture()
        pic.type, pic.mime, pic.data = 3, "image/jpeg", picture
        audio.add_picture(pic)
    audio.save()
    return path


def make_mp3(path, frames=40, title=None, artist=None, album=None, uslt=None, picture=None, albumartist=None):
    """MPEG-1 Layer III 128 kbps frames of silence with an ID3v2 tag."""
    frame = b"\xff\xfb\x90\x64" + b"\x00" * 413
    with open(path, "wb") as fh:
        fh.write(frame * frames)
    tags = ID3()
    for cls, value in ((TIT2, title), (TPE1, artist), (TALB, album), (TPE2, albumartist)):
        if value is not None:
            tags.add(cls(encoding=3, text=value))
    if uslt is not None:
        tags.add(USLT(encoding=3, lang="eng", desc="", text=uslt))
    if picture:
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=picture))
    tags.save(path)
    return path


def jpeg(size=600, color=(200, 30, 30)):
    from PIL import Image
    buf = io.BytesIO()
    Image.new("RGB", (size, size), color).save(buf, format="JPEG")
    return buf.getvalue()
