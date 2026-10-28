import asyncio
import difflib
import hashlib
import html
import json
import logging
import os
import re
import shutil
import sys
import textwrap
import time
import uuid
from io import BytesIO
from pathlib import Path

import requests
from mutagen import File as MutagenFile
from mutagen.easyid3 import EasyID3
from mutagen.easymp4 import EasyMP4Tags
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, ID3NoHeaderError, USLT
from PIL import Image

import lyrics
from lyrics import artist_similarity, compact, fold, is_unknown_artist, title_similarity
from manual_tagger import INSTRUMENTAL_LYRICS, check_enrichment, duration_seconds

Image.MAX_IMAGE_PIXELS = 25_000_000  # Protection against image decompression bombs

# Shared keep-alive session (one TLS handshake per host on the Pi 1).
http = lyrics.session

EasyMP4Tags.RegisterTextKey("lyrics", "\xa9lyr")

def _uslt_get(id3, key):
    return [frame.text for frame in id3.getall("USLT")]

def _uslt_set(id3, key, value):
    id3.delall("USLT")
    for v in value:
        id3.add(USLT(encoding=3, lang="eng", desc="", text=v))

def _uslt_delete(id3, key):
    id3.delall("USLT")

EasyID3.RegisterKey("lyrics", _uslt_get, _uslt_set, _uslt_delete)

LOCAL_FPCALC = Path.cwd() / "fpcalc.exe"
if LOCAL_FPCALC.exists():
    os.environ["FPCALC"] = str(LOCAL_FPCALC)
    os.environ["PATH"] = str(Path.cwd()) + os.pathsep + os.environ.get("PATH", "")


WORK_ROOT = Path.cwd() / "bot_work"
COVERS_DIR = Path.cwd() / "covers_store"
SUPPORTED_EXT = {".mp3", ".flac", ".m4a", ".ogg", ".wav"}

log = logging.getLogger("tagger_bot")

def get_cover_hash(artist: str, album: str) -> str:
    raw = f"{artist.strip().lower()}:{album.strip().lower()}".encode("utf-8")
    return hashlib.md5(raw).hexdigest()

def get_cached_cover(artist: str, album: str) -> bytes | None:
    cover_path = COVERS_DIR / (get_cover_hash(artist, album) + ".jpg")
    try:
        with open(cover_path, "rb") as fp:
            return fp.read()
    except FileNotFoundError:
        return None

def save_cover_to_cache(artist: str, album: str, image_data: bytes):
    cover_path = COVERS_DIR / (get_cover_hash(artist, album) + ".jpg")
    try:
        img = Image.open(BytesIO(image_data))
        buf = BytesIO()
        img.convert("RGB").save(buf, format="JPEG", quality=90)
        tmp = cover_path.with_suffix(".tmp")
        tmp.write_bytes(buf.getvalue())
        tmp.replace(cover_path)
    except Exception as e:
        log.warning(f"Failed to cache cover for {artist}/{album}: {e}")

def sanitize_quotes(text: str) -> str:
    text = text.replace("\u2018", "'").replace("\u2019", "'").replace("\u201A", "'")
    text = text.replace("\u0060", "'").replace("\u00B4", "'")
    text = text.replace("\u201C", '"').replace("\u201D", '"')
    text = text.replace("\u2010", "-").replace("\u2011", "-").replace("\u2012", "-")
    text = text.replace("\u2013", "-").replace("\u2014", "-").replace("\u2015", "-")
    return text

def sanitize_all_tags(path: Path):
    easy = MutagenFile(path, easy=True)
    if not easy:
        return
    modified = False
    for key in list(easy.keys()):
        vals = easy[key]
        new_vals = [sanitize_quotes(v) if isinstance(v, str) else v for v in vals]
        if new_vals != vals:
            easy[key] = new_vals
            modified = True
    if modified:
        easy.save()

def _has_cjk(text: str) -> bool:
    if not text:
        return False
    for ch in text:
        cp = ord(ch)
        if (0x3000 <= cp <= 0x9FFF or 0xF900 <= cp <= 0xFAFF
                or 0x4E00 <= cp <= 0x9FFF or 0xFF00 <= cp <= 0xFFEF
                or 0xAC00 <= cp <= 0xD7AF):
            return True
    return False

def _is_latin_or_cyrillic(text: str) -> bool:
    if not text:
        return False
    for ch in text:
        if ch.isalpha():
            cp = ord(ch)
            if cp <= 0x024F or (0x0400 <= cp <= 0x04FF):
                continue
            return False
    return True

def _pick_best_locale(aliases: list[dict]) -> str | None:
    en_names = []
    latin_names = []
    for a in aliases:
        name = a.get("name") or a.get("sort-name", "")
        if not name:
            continue
        locale = (a.get("locale") or "").lower()
        if locale.startswith("en"):
            en_names.append(name)
        elif locale.startswith("ru") or locale.startswith("uk"):
            en_names.append(name)
        elif _is_latin_or_cyrillic(name):
            latin_names.append(name)
    return (en_names[0] if en_names else latin_names[0] if latin_names else None)

MB_HEADERS = {"User-Agent": "TaggerBot/20.0 (+https://github.com/RainTomorow/music-sync)",
              "Accept": "application/json"}


def _lucene(text: str) -> str:
    """Escape a value for use inside a quoted MusicBrainz (Lucene) phrase."""
    return (text or "").replace("\\", "\\\\").replace('"', '\\"')


def _mb_get(url: str, params: dict) -> requests.Response:
    for _ in range(3):
        r = http().get(url, params=params, headers=MB_HEADERS, timeout=10)
        if r.status_code == 503:
            time.sleep(2.0)
            continue
        time.sleep(1.2)
        return r
    return r

def romanize_metadata(artist: str, title: str, album: str, albumartist: str = None, mb_trackid: str = None) -> dict:
    result = {}
    any_cjk = _has_cjk(artist) or _has_cjk(title) or _has_cjk(album) or _has_cjk(albumartist)
    if not any_cjk:
        return result

    try:
        recordings = []
        if mb_trackid:
            r = _mb_get(
                f"https://musicbrainz.org/ws/2/recording/{mb_trackid}",
                params={"inc": "aliases+artist-credits+releases+release-groups", "fmt": "json"}
            )
            if r.status_code == 200:
                recordings.append(r.json())


        if not recordings:
            r = _mb_get(
                "https://musicbrainz.org/ws/2/recording/",
                params={"query": f'artist:"{_lucene(artist)}" AND recording:"{_lucene(title)}"', "fmt": "json", "limit": 5}
            )
            if r.status_code == 200:
                for rec in r.json().get("recordings", []):
                    if int(rec.get("score", 0)) >= 80:
                        recordings.append(rec)


        if _has_cjk(title) and recordings:
            for rec in recordings:
                aliases = rec.get("aliases", [])
                best = _pick_best_locale(aliases)
                if best:
                    result["title"] = best
                    break

        if _has_cjk(artist) and recordings:
            for rec in recordings:
                for ac in rec.get("artist-credit", []):
                    ar = ac.get("artist", {})
                    if _has_cjk(ar.get("name", "")):
                        ar_id = ar.get("id")
                        if ar_id:
                            r2 = _mb_get(
                                f"https://musicbrainz.org/ws/2/artist/{ar_id}",
                                params={"inc": "aliases", "fmt": "json"}
                            )
                            if r2.status_code == 200:
                                aliases = r2.json().get("aliases", [])
                                best = _pick_best_locale(aliases)
                                if best:
                                    result["artist"] = best

                            break
                if "artist" in result:
                    break

        if _has_cjk(album) and recordings:
            for rec in recordings:
                for rel in rec.get("releases", []):
                    rg = rel.get("release-group", {})
                    rg_id = rg.get("id")
                    if rg_id:
                        r3 = _mb_get(
                            f"https://musicbrainz.org/ws/2/release-group/{rg_id}",
                            params={"inc": "aliases", "fmt": "json"}
                        )
                        if r3.status_code == 200:
                            aliases = r3.json().get("aliases", [])
                            best = _pick_best_locale(aliases)
                            if best:
                                result["album"] = best
            
                        if "album" in result:
                            break
                if "album" in result:
                    break
                    
        if _has_cjk(albumartist):
            r4 = _mb_get(
                "https://musicbrainz.org/ws/2/artist/",
                params={"query": f'"{_lucene(albumartist)}"', "fmt": "json", "limit": 3}
            )
            if r4.status_code == 200:
                for ar in r4.json().get("artists", []):
                    if int(ar.get("score", 0)) >= 80:
                        ar_id = ar.get("id")
                        if ar_id:
                            r_al = _mb_get(
                                f"https://musicbrainz.org/ws/2/artist/{ar_id}",
                                params={"inc": "aliases", "fmt": "json"}
                            )
                            if r_al.status_code == 200:
                                aliases = r_al.json().get("aliases", [])
                                best = _pick_best_locale(aliases)
                                if best:
                                    result["albumartist"] = best

                            if "albumartist" in result:
                                break

    except Exception as e:
        log.warning(f"Romanization failed: {e}")
    return result

def resize_image_bytes(img_bytes: bytes, max_size: int = 600) -> bytes:
    try:
        with Image.open(BytesIO(img_bytes)) as img:
            if img.width > max_size or img.height > max_size:
                img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)
                out = BytesIO()
                fmt = "PNG" if img_bytes.startswith(b"\x89PNG") else "JPEG"
                img.save(out, format=fmt, quality=85)
                return out.getvalue()
    except Exception as e:
        log.warning(f"Image resize failed: {e}")
    return img_bytes

def embed_cover_art(audio_path: Path, image_data: bytes, mime: str):
    audio = MutagenFile(audio_path)
    if not audio:
        return
        
    safe_image_data = resize_image_bytes(image_data)
        
    if audio_path.suffix.lower() == ".mp3":
        if audio.tags is None:
            audio.add_tags()
        audio.tags.delall("APIC")
        audio.tags.add(APIC(encoding=3, mime=mime, type=3, desc="Cover", data=safe_image_data))
        audio.save(v2_version=3)
    elif audio_path.suffix.lower() == ".flac":
        audio.clear_pictures()
        picture = Picture()
        picture.data = safe_image_data
        picture.type = 3
        picture.mime = mime
        audio.add_picture(picture)
        audio.save()

def _normalize(s: str) -> str:
    # Letters/digits of every script: an ASCII-only filter turned Cyrillic/CJK names into ""
    return compact(s)

def clean_album_name(name: str) -> str:
    name = re.sub(r'(?i)[\(\[].*?(remaster|deluxe|expanded|bonus|special|edition|version|anniversary|original|movie|soundtrack|sound track|ost|live).*?[\)\]]', '', name)
    name = re.sub(r'(?i)\b(the original movie sound track|original motion picture soundtrack)\b', '', name)
    return _normalize(name)

def _is_close_match(a: str, b: str, threshold: float = 0.82) -> bool:
    na, nb = _normalize(a), _normalize(b)
    if not na or not nb:
        return False
    return difflib.SequenceMatcher(None, na, nb).ratio() >= threshold

def is_valid_artist(fetched_artist: str, target_artist: str) -> bool:
    # Name/credit match instead of substring + 0.5 ratio ("Eve" matched "Steve Wonder")
    if not _normalize(fetched_artist) or not _normalize(target_artist):
        return False
    if "various" in fold(fetched_artist):
        return True
    return artist_similarity(target_artist, fetched_artist) >= 0.8


def is_same_title(fetched_title: str, titles) -> bool:
    return any(t and title_similarity(t, fetched_title or "") >= 0.85 for t in titles)


BAD_ALBUM_KEYWORDS = {"compilation", "greatest", "essential", "anthology", "best of", "ultimate", "collection",
                      "the hits", "number ones", "playlist", "karaoke", "tribute", "the very best", "remix"}


def _bad_keyword_penalty(album: str, target_album: str | None) -> float:
    album = album.lower()
    if target_album:
        target = target_album.lower()
        return 1.0 if any(k in album and k not in target for k in BAD_ALBUM_KEYWORDS) else 0.0
    return 1.0 if any(k in album for k in BAD_ALBUM_KEYWORDS) else 0.0

def _same_recording_length(rec: dict, duration) -> bool:
    # Releases of one recording differ by seconds; 25% let a 7:40 live take match the 6:00 studio one
    length = rec.get("length")
    if not duration or not length:
        return True
    return abs(length / 1000 - duration) <= max(15.0, 0.1 * duration)


LIVE_RG_TITLE = re.compile(r"\b(live|concert|tour|bbc|broadcast|session)\b|\b[12][0-9]{3}-[01][0-9]-[0-3][0-9]\b")
LIVE_TRACK_TITLE = re.compile(r"[(\[][^)\]]*\blive\b|\s[-–—]\s*live\b", re.I)  # "Song (Live)", "Song - Live at X"
LIVE_ALBUM = re.compile(r"\b(live|concert|unplugged)\b", re.I)
SKIPPED_RG_TYPES = ("Remix", "Mixtape/Street", "Interview", "Demo", "DJ-mix")
BAD_RG_TITLE_WORDS = ("collection", "greatest", "best of", "anthology", "essential", "ultimate", "hits", "playlist",
                      "tribute", "karaoke", "box set")
ALBUM_TAG_MATCH = 0.9  # "Mercury: Iron Harbor Live" must not match "..., Part One" (0.86)


def _is_live_recording(rec: dict) -> bool:
    # MusicBrainz names concert recordings "live, 1986-04-26: Venue, City"
    return bool(re.search(r"\blive\b", (rec.get("disambiguation") or "").lower()))


def _release_entries(rec: dict) -> list[dict]:
    """The release groups a recording came out on, with what picking its original needs."""
    out = []
    for rel in rec.get("releases") or []:
        rg = rel.get("release-group") or {}
        rg_title = rg.get("title") or rel.get("title") or ""
        if not rg or not rg_title:
            continue
        rg_types = rg.get("secondary-types") or []
        ptype = rg.get("primary-type") or ""
        if ptype == "Album":
            priority = 2 if "Live" in rg_types else 1 if "Soundtrack" in rg_types else 0
        else:
            priority = {"EP": 3, "Single": 4}.get(ptype, 5)
        rg_title_lower = rg_title.lower()
        # Only the type marks a concert: titles like "Tour de Force" are studio albums too
        live = "Live" in rg_types or _is_live_recording(rec)
        if live or LIVE_RG_TITLE.search(rg_title_lower):
            priority = max(priority, 2)
        if any(re.search(rf"\b{k}\b", rg_title_lower) for k in BAD_RG_TITLE_WORDS) and "fever" not in rg_title_lower:
            priority += 5
        year_str = (rg.get("first-release-date") or rel.get("date") or "9999")[:4]
        out.append({
            "priority": priority,
            "year": int(year_str) if year_str.isdigit() else 9999,
            "album": rg_title,
            "rg_id": rg.get("id"),
            "is_soundtrack": "Soundtrack" in rg_types,
            # Bootlegs, promos, pseudo-releases and releases without a status are never picked
            "official": rel.get("status") == "Official",
            "original": not ("Compilation" in rg_types and "Soundtrack" not in rg_types)
                        and not any(t in rg_types for t in SKIPPED_RG_TYPES),
            "live": live,
        })
    return out


def _originals(entries: list[dict], live: bool) -> list[dict]:
    """Official non-compilation releases; concerts only for a live track."""
    return [e for e in entries if e["official"] and e["original"] and e["live"] == live]


def _album_tag_entries(entries: list[dict], album: str | None) -> list[dict]:
    """The releases whose title is the album tag (best match only)."""
    target = clean_album_name(album or "")
    if not target:
        return []
    scored = [(difflib.SequenceMatcher(None, clean_album_name(e["album"]), target).ratio(), e) for e in entries]
    best = max((score for score, _e in scored), default=0.0)
    return [e for score, e in scored if score == best] if best >= ALBUM_TAG_MATCH else []


def _earliest_original(entries: list[dict]) -> dict | None:
    """Earliest era (first release + 3 years), albums before EPs/singles, then by year."""
    if not entries:
        return None
    earliest_year = min(e["year"] for e in entries)
    return min((e for e in entries if e["year"] <= earliest_year + 3), key=lambda e: (e["priority"], e["year"]))


def get_true_original_album_mb(artist: str, title: str, mb_trackid: str = None,
                               duration=None, alt_titles=(), album: str = None) -> dict | None:
    """The official release a recording first came out on, or None when that can't be told safely.

    A track whose album tag is a real release of the song stays there unless that's a
    compilation. A live track can't be moved anywhere else: other releases of the song
    are the studio version or other concerts, and a beets match can't tell concerts apart
    (it matched an Iron Harbor Mercury track to a bootleg of another tour).
    """

    def safe_mb_query(url, params):
        for attempt in range(3):
            try:
                r = http().get(url, params=params, headers=MB_HEADERS, timeout=20)
                if r.status_code == 200:
                    return r.json()
                if r.status_code < 500:  # 4xx won't change on retry
                    return {}
                time.sleep(2)
            except Exception as e:
                if attempt == 2:
                    log.warning(f"MB API error after 3 attempts: {e}")
                time.sleep(2)
        return {}

    try:
        live = any(LIVE_TRACK_TITLE.search(t or "") for t in (title, *alt_titles)) or bool(LIVE_ALBUM.search(album or ""))
        matched = []  # releases of the recording beets matched
        if mb_trackid:
            data = safe_mb_query(f"https://musicbrainz.org/ws/2/recording/{mb_trackid}", {"inc": "releases+release-groups", "fmt": "json"})
            matched = _release_entries(data)
            live = live or _is_live_recording(data)

        found = []
        if not _originals(matched, live) or (album and not _album_tag_entries(matched, album)):
            query = f'artist:"{_lucene(artist)}" AND recording:"{_lucene(title)}"'
            data = safe_mb_query("https://musicbrainz.org/ws/2/recording/", {"query": query, "fmt": "json", "limit": 100})
            for rec in data.get("recordings") or []:
                if int(rec.get("score", 0)) < 70: continue
                # Lucene scores phrase hits like "Hello Goodbye" for "Hello"; the
                # earliest-year pick below makes such strays win, so verify first.
                if not is_same_title(rec.get("title"), (title, *alt_titles)): continue
                if not _same_recording_length(rec, duration): continue
                found += _release_entries(rec)

        on_album = _album_tag_entries(matched + found, album)
        if on_album:
            kept = [e for e in on_album if e["official"] and e["original"]]
            if kept:
                return _earliest_original(kept)
            if not any(e["official"] for e in on_album):
                return None  # a bootleg: never moved to, nor away from
            live = live or any(e["live"] for e in on_album)  # an official compilation
        if live:
            return None
        return _earliest_original(_originals(matched, False) or _originals(found, False))
    except Exception as e:
        log.warning(f"MB Parsing error: {e}")
    return None

def _download_image(url: str):
    try:
        r = http().get(url, timeout=15)
    except requests.RequestException:
        return None, None
    data = r.content if r.status_code == 200 else b""
    if data.startswith(b"\x89PNG"):
        return data, "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return data, "image/jpeg"
    return None, None


def fetch_caa_front(rg_id: str):
    """Front cover of the exact MusicBrainz release group, if it is roughly square."""
    data, mime = _download_image(f"https://coverartarchive.org/release-group/{rg_id}/front-500")
    if not data:
        return None, None
    try:
        with Image.open(BytesIO(data)) as img:
            w, h = img.size
    except Exception:
        return None, None
    return (data, mime) if w and h and 0.9 <= w / h <= 1.1 else (None, None)


def _art_candidates(url: str, params: dict, key: str, pick) -> list:
    """[{"album", "art_url"}] from a store search; pick(item) -> candidate or None.
    A malformed item is skipped instead of failing the whole tag job."""
    try:
        r = http().get(url, params=params, timeout=10)
        items = (r.json().get(key) or []) if r.status_code == 200 else []
    except (requests.RequestException, ValueError, AttributeError):
        return []
    out = []
    for item in items:
        try:
            cand = pick(item)
        except (AttributeError, TypeError, ValueError):
            cand = None
        if cand and cand.get("art_url"):
            out.append(cand)
    return out


def _itunes_art(item: dict) -> str:
    return item.get("artworkUrl100", "").replace("100x100bb", "600x600bb")


def fetch_original_release_data(artist: str, title: str, mb_trackid: str = None,
                                duration=None, alt_titles=(), album: str = None) -> dict | None:
    if not artist or not title:
        return None

    mb_target = get_true_original_album_mb(artist, title, mb_trackid, duration, alt_titles, album)
    target_album = mb_target["album"] if mb_target else None
    target_year = str(mb_target["year"]) if mb_target and mb_target["year"] != 9999 else None
    is_soundtrack = mb_target.get("is_soundtrack", False) if mb_target else False
    titles = (title, *alt_titles)

    candidates = []

    if target_album:
        target_clean = clean_album_name(target_album)

        def album_hit(album, album_artist, art_url):
            if _is_close_match(clean_album_name(album), target_clean, 0.75) and is_valid_artist(album_artist, artist):
                return {"album": album, "art_url": art_url}
            return None

        candidates += _art_candidates(
            "https://itunes.apple.com/search", {"term": f"{artist} {target_album}", "entity": "album", "limit": 10},
            "results", lambda c: album_hit(c.get("collectionName", ""), c.get("artistName", ""), _itunes_art(c)))
        candidates += _art_candidates(
            "https://api.deezer.com/search/album", {"q": f'{artist} {target_album}'}, "data",
            lambda c: album_hit(c.get("title", ""), (c.get("artist") or {}).get("name", ""),
                                c.get("cover_big") or c.get("cover")))

    def song_hit(song_title, song_artist, album, art_url):
        if is_valid_artist(song_artist, artist) and is_same_title(song_title, titles):
            return {"album": album, "art_url": art_url}
        return None

    # Song searches can only tie an exact album hit, and ties keep album hits first.
    exact_album_hit = target_album and any(clean_album_name(c["album"]) == clean_album_name(target_album)
                                           and _bad_keyword_penalty(c["album"], target_album) == 0
                                           for c in candidates)
    if not exact_album_hit:
        candidates += _art_candidates(
            "https://itunes.apple.com/search", {"term": f"{artist} {title}", "entity": "song", "limit": 30}, "results",
            lambda c: song_hit(c.get("trackName", ""), c.get("artistName", ""), c.get("collectionName", ""),
                               _itunes_art(c)))
        candidates += _art_candidates(
            "https://api.deezer.com/search", {"q": f'artist:"{artist}" track:"{title}"'}, "data",
            lambda c: song_hit(c.get("title", ""), (c.get("artist") or {}).get("name", ""),
                               (c.get("album") or {}).get("title", ""),
                               (c.get("album") or {}).get("cover_big") or (c.get("album") or {}).get("cover")))

    best_cand = None
    for cand in candidates:
        if target_album:
            sim = difflib.SequenceMatcher(None, clean_album_name(cand["album"]), clean_album_name(target_album)).ratio()
        else:
            sim = 0.5
        cand["score"] = sim - _bad_keyword_penalty(cand["album"], target_album)
    candidates.sort(key=lambda x: x["score"], reverse=True)
    if candidates and candidates[0]["score"] >= (0.70 if target_album else 0):
        best_cand = candidates[0]

    image_data, mime = None, None
    rg_id = mb_target.get("rg_id") if mb_target else None
    # A fuzzy store match can be a sibling album's art; the exact release
    # group's own front cover is the safer choice when the stores aren't exact.
    if rg_id and not (best_cand and best_cand["score"] >= 0.999):
        image_data, mime = fetch_caa_front(rg_id)
    if not image_data and best_cand:
        image_data, mime = _download_image(best_cand["art_url"])

    if not target_album and not image_data:
        return None

    return {
        "album": target_album,
        "year": target_year,
        "image_data": image_data,
        "mime": mime,
        "is_soundtrack": is_soundtrack
    }

# --- Bandcamp -----------------------------------------------------------------
# Albums MusicBrainz doesn't list are often on the artist's own Bandcamp. Bandcamp's
# search page sits behind a browser check, so the artist's site comes from MusicBrainz's
# URL relations; the album is the one the album tag names, and it only counts when the
# track's title and length are on it. It adds the full release date and the track count;
# its art isn't used (artists often replace old covers there).

BANDCAMP_SITE = re.compile(r"^https://[a-z0-9-]+\.bandcamp\.com/?$")
_BANDCAMP_LINK = re.compile(r'<a href="(/album/[^"?#]+)[^"]*"[^>]*>(?:(?!</a>).)*?<p class="title">\s*([^<]+?)\s*<', re.S)
_BANDCAMP_DATE = re.compile(r"(\d{1,2}) ([A-Za-z]{3}) (\d{4})")
_MONTHS = {m: i for i, m in enumerate(("jan", "feb", "mar", "apr", "may", "jun",
                                       "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
BANDCAMP_DURATION_TOLERANCE = 2.0  # seconds
_bandcamp_cache: dict = {}


def _bandcamp_cached(key, fetch):
    """Answers are reused for the worker's lifetime; failed requests (None) are retried."""
    if key not in _bandcamp_cache:
        value = fetch()
        if value is None:
            return None
        if len(_bandcamp_cache) > 500:
            _bandcamp_cache.clear()
        _bandcamp_cache[key] = value
    return _bandcamp_cache[key]


def _bandcamp_get(url: str):
    try:
        r = http().get(url, headers={"User-Agent": lyrics.USER_AGENT}, timeout=15)
    except requests.RequestException:
        return None
    return r.text if r.status_code == 200 else None


def _tralbum(page: str) -> dict | None:
    m = re.search(r'data-tralbum="([^"]*)"', page)
    try:
        data = json.loads(html.unescape(m.group(1))) if m else None
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _bandcamp_date(text) -> str | None:
    """'26 May 2013 00:00:00 GMT' -> '2013-05-26'."""
    m = _BANDCAMP_DATE.search(text or "")
    month = m and _MONTHS.get(m.group(2).lower())
    return f"{m.group(3)}-{month:02d}-{int(m.group(1)):02d}" if month else None


def _bandcamp_sites(artist: str) -> list[str] | None:
    def fetch():
        r = _mb_get("https://musicbrainz.org/ws/2/artist/",
                    params={"query": f'artist:"{_lucene(artist)}"', "fmt": "json", "limit": 5})
        if r.status_code != 200:
            return None
        found = [a for a in r.json().get("artists", [])
                 if a.get("id") and int(a.get("score", 0)) >= 90 and is_valid_artist(a.get("name", ""), artist)]
        sites = []
        for a in found[:2]:
            rel = _mb_get(f"https://musicbrainz.org/ws/2/artist/{a['id']}", params={"inc": "url-rels", "fmt": "json"})
            if rel.status_code != 200:
                return None
            for link in rel.json().get("relations", []):
                url = (link.get("url") or {}).get("resource", "")
                if link.get("type") == "bandcamp" and BANDCAMP_SITE.match(url):
                    sites.append(url.rstrip("/"))
        return sites
    try:
        return _bandcamp_cached(("sites", fold(artist)), fetch)
    except (requests.RequestException, ValueError):
        return None


def _bandcamp_albums(site: str) -> dict | None:
    """Album title -> page URL, from the artist's discography (or the album a one-release site shows)."""
    def fetch():
        page = _bandcamp_get(site + "/music")
        if page is None:
            return None
        albums = {}
        for m in re.finditer(r'data-client-items="([^"]*)"', page):
            try:
                items = json.loads(html.unescape(m.group(1)))
            except ValueError:
                continue
            for item in items if isinstance(items, list) else []:
                url = item.get("page_url") or "" if isinstance(item, dict) else ""
                if url.startswith("/album/") and item.get("type") == "album" and item.get("title"):
                    albums[item["title"]] = site + url
        for m in _BANDCAMP_LINK.finditer(page):
            albums.setdefault(html.unescape(m.group(2)).strip(), site + m.group(1))
        single = _tralbum(page)
        url = str((single or {}).get("url") or "")
        if single and single.get("item_type") == "album" and url.startswith(site + "/album/"):
            albums.setdefault((single.get("current") or {}).get("title") or "", url)
        return albums or None  # nothing parsed: a changed or challenge page, so try again next time
    return _bandcamp_cached(("albums", site), fetch)


def _bandcamp_album(url: str) -> dict | None:
    def fetch():
        page = _bandcamp_get(url)
        if page is None:
            return None
        data = _tralbum(page)
        if data is None:
            return None
        tracks = [t for t in data.get("trackinfo") or [] if isinstance(t, dict)]
        return {"album": (data.get("current") or {}).get("title") or "", "artist": data.get("artist") or "",
                "date": _bandcamp_date(data.get("album_release_date") or (data.get("current") or {}).get("release_date")),
                "tracks": [(t.get("title") or "", t.get("duration"), t.get("track_num")) for t in tracks]}
    return _bandcamp_cached(("album", url), fetch)


def bandcamp_release(artist: str, title: str, album: str, duration, alt_titles=()) -> dict | None:
    """The track on the artist's Bandcamp album the album tag names:
    {'album', 'date' ('YYYY-MM-DD' or None), 'track', 'total', 'url'}, or None."""
    target = clean_album_name(album or "")
    if not (artist and title and target and duration):
        return None
    titles = (title, *alt_titles)
    for site in _bandcamp_sites(artist) or []:
        for name, url in (_bandcamp_albums(site) or {}).items():
            if difflib.SequenceMatcher(None, clean_album_name(name), target).ratio() < 0.9:
                continue
            data = _bandcamp_album(url)
            if not data or not is_valid_artist(data["artist"], artist):
                continue
            for track_title, length, number in data["tracks"]:
                if is_same_title(track_title, titles) and isinstance(length, (int, float)) \
                        and abs(length - duration) <= BANDCAMP_DURATION_TOLERANCE:
                    return {"album": data["album"], "date": data["date"], "url": url,
                            "track": number if isinstance(number, int) else None, "total": len(data["tracks"])}
    return None


def apply_bandcamp(path: Path, found: dict, log_lines: list):
    """Adds precision only: a full date where the tag has just that year (or nothing),
    the track number and count where they're missing. Never replaces other values."""
    meta = MutagenFile(path, easy=True)
    if meta is None:
        return
    added, kept = [], []
    date = (meta.get("date") or [""])[0].strip()
    if found["date"] and (not date or date == found["date"][:4]):
        meta["date"] = found["date"]
        added.append(f"date {date or '-'} -> {found['date']}")
    elif found["date"] and date != found["date"]:
        kept.append(f"kept date {date} (Bandcamp: {found['date']})")
    number, _, total = (meta.get("tracknumber") or [""])[0].partition("/")
    number, total = number.strip().lstrip("0"), total.strip().lstrip("0")
    if found["track"] and number in ("", str(found["track"])):
        if path.suffix.lower() in (".flac", ".ogg", ".oga", ".opus"):  # Vorbis comments: TRACKTOTAL
            if not number:
                meta["tracknumber"] = str(found["track"])
                added.append(f"track {found['track']}")
            totals = [v for k in ("tracktotal", "totaltracks") for v in meta.get(k) or [] if v.strip().lstrip("0")]
            if not (total or totals):
                meta["tracktotal"] = str(found["total"])
                added.append(f"track total {found['total']}")
        elif not total:
            meta["tracknumber"] = f"{found['track']}/{found['total']}"
            added.append(f"track {found['track']}/{found['total']}")
    if added:
        meta.save()
    log_lines.append(f"[bandcamp] {found['album']} ({found['date'] or '?'}), track {found['track']} of {found['total']}: "
                     f"{', '.join(added + kept) or 'nothing to add'} ({found['url']})")


CANONICAL_TAGS = ["title", "artist", "album", "albumartist", "date", "tracknumber", "discnumber", "genre", "lyrics"]

def pre_clean_file(path: Path):
    ext = path.suffix.lower()
    if ext == ".flac":
        try:
            audio = FLAC(path)
            audio.clear_pictures()
            audio.metadata_blocks = [b for b in audio.metadata_blocks if getattr(b, 'code', -1) in {0, 1, 3, 4}]
            audio.save(deleteid3=True, padding=lambda _: 4096)
        except Exception:
            pass
    elif ext == ".mp3":
        try:
            audio = ID3(path)
            audio.delall("APIC")
            audio.save(v2_version=3)
        except Exception:
            pass

def clean_tags(path: Path):
    ext = path.suffix.lower()
    
    if ext == ".mp3":
        try:
            audio = ID3(path)
            keep_frames = {"TIT2", "TPE1", "TALB", "TPE2", "TDRC", "TYER", "TDAT", "TRCK", "TPOS", "TCON", "USLT", "SYLT", "APIC"}
            to_delete = [frame.FrameID for frame in audio.values() if frame.FrameID not in keep_frames]
            for fid in to_delete:
                audio.delall(fid)
            audio.save(v2_version=3)
        except ID3NoHeaderError:
            pass
            
    elif ext == ".flac":
        try:
            audio = FLAC(path)
            seen_pic = False
            new_blocks = []
            for b in audio.metadata_blocks:
                code = getattr(b, 'code', -1)
                if code in {0, 1, 3, 4}:
                    new_blocks.append(b)
                elif code == 6:
                    if not seen_pic:
                        new_blocks.append(b)
                        seen_pic = True
            audio.metadata_blocks = new_blocks
            
            if audio.tags:
                keep_keys = {"title", "artist", "album", "albumartist", "date", "tracknumber", "tracktotal", "totaltracks",
                             "discnumber", "genre", "lyrics", "syncedlyrics"}
                kept_tags = [(k, v) for k, v_list in audio.tags.items() if k.lower() in keep_keys for v in v_list]
                audio.tags.clear()
                for k, v in kept_tags:
                    audio.tags.append((k.upper(), v))
                    
            audio.save(deleteid3=True, padding=lambda _: 4096)
        except Exception as e:
            log.warning(f"Error cleaning FLAC tags for {path}: {e}")
            
    else:
        easy = MutagenFile(path, easy=True)
        if easy:
            kept = {k: easy[k] for k in (*CANONICAL_TAGS, "tracktotal") if k in easy and easy[k]}
            easy.clear()
            for k, v in kept.items():
                easy[k] = v
            easy.save()

def get_audio_files(directory: Path):
    return [f for f in directory.rglob("*") if f.is_file() and f.suffix.lower() in SUPPORTED_EXT]

def sanitize_path_component(name: str) -> str:
    cleaned = re.sub(r'[<>:"/\\|?*]', "_", name).strip(" .")
    return cleaned or "Unknown"

def sanitize_filename(name: str) -> str:
    stem = Path(name).stem
    ext = Path(name).suffix
    cleaned = re.sub(r'[<>:"/\\|?*]', "_", stem).strip(" .")
    return f"{cleaned or 'track'}{ext}"

def manual_fallback_import(in_dir: Path, out_dir: Path) -> list[Path]:
    moved = []
    for f in get_audio_files(in_dir):
        meta = MutagenFile(f, easy=True)
        artist = meta.get("artist", ["Unknown Artist"])[0] if meta and "artist" in meta else "Unknown Artist"
        album = meta.get("album", ["Unknown Album"])[0] if meta and "album" in meta else "Unknown Album"

        dest_dir = out_dir / sanitize_path_component(artist) / sanitize_path_component(album)
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / f.name
        f.rename(dest)
        moved.append(dest)
    return moved

def build_beets_config(pass_id: str, work_dir: Path) -> Path:
    out_dir = work_dir / "processed"
    lib_path = work_dir / "lib.blb"
    config_path = work_dir / f"config_{pass_id}.yaml"

    if pass_id == "hybrid":
        autotagger, singletons, group_albums = "yes", "yes", "no"
        rec_thresh = 0.15
        plugins = "fetchart embedart musicbrainz fromfilename"
        use_chroma = False
    elif pass_id == "chroma_blind":
        autotagger, singletons, group_albums = "yes", "yes", "no"
        rec_thresh = 2.0
        plugins = "fetchart embedart chroma musicbrainz"
        use_chroma = True
    elif pass_id == "text_album":
        autotagger, singletons, group_albums = "yes", "no", "yes"
        rec_thresh = 0.25
        plugins = "fetchart embedart musicbrainz fromfilename"
        use_chroma = False
    elif pass_id == "text_single":
        autotagger, singletons, group_albums = "yes", "yes", "no"
        rec_thresh = 0.25
        plugins = "fetchart embedart musicbrainz fromfilename"
        use_chroma = False
    else: 
        autotagger, singletons, group_albums = "no", "yes", "no"
        rec_thresh = 0.25
        plugins = "fetchart embedart musicbrainz fromfilename"
        use_chroma = False

    config_data = textwrap.dedent(f"""
    directory: {out_dir.as_posix()}
    library: {lib_path.as_posix()}
    art_filename: cover

    import:
      write: yes
      move: yes
      quiet: yes
      autotag: {autotagger}
      singletons: {singletons}
      group_albums: {group_albums}
      quiet_fallback: skip
      duplicate_action: keep
      incremental: no

    match:
      strong_rec_thresh: {rec_thresh}
      distance_weights:
        missing_tracks: 0.0
        albumtype: 2.0
        year: 2.0
      preferred:
        original_year: yes
        countries: ['US', 'GB', 'JP', 'XW']

    plugins: {plugins}

    chroma:
      auto: {'yes' if use_chroma else 'no'}

    fetchart:
      auto: yes
      cautious: no
      maxwidth: 600

    embedart:
      auto: yes
      remove_art_file: no
      maxwidth: 600
      quality: 75
    """).strip()

    config_path.write_text(config_data, encoding="utf-8")
    return config_path

async def run_beets_pass(config_path: Path, in_dir: Path, verbose: bool = False):
    cmd = [sys.executable, "-m", "beets"]
    if verbose:
        cmd.append("-v")
    cmd += ["-c", str(config_path), "import", "-q", str(in_dir)]

    env = os.environ.copy()
    env["BEETSDIR"] = str(config_path.parent)

    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=env
    )
    stdout, stderr = await process.communicate()
    return stdout.decode(errors="replace"), stderr.decode(errors="replace"), process.returncode

async def run_beets_write(config_path: Path):
    cmd = [sys.executable, "-m", "beets", "-c", str(config_path), "write"]
    
    env = os.environ.copy()
    env["BEETSDIR"] = str(config_path.parent)

    process = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env=env
    )
    stdout, stderr = await process.communicate()
    return stdout.decode(errors="replace"), stderr.decode(errors="replace"), process.returncode

def extract_tags(path: Path) -> dict:
    meta = MutagenFile(path, easy=True)
    if not meta:
        return {"artist": None, "album": None, "title": None, "albumartist": None, "mb_trackid": None}
    return {
        "artist": meta.get("artist", [None])[0] if "artist" in meta else None,
        "album": meta.get("album", [None])[0] if "album" in meta else None,
        "title": meta.get("title", [None])[0] if "title" in meta else None,
        "albumartist": meta.get("albumartist", [None])[0] if "albumartist" in meta else None,
        "mb_trackid": meta.get("musicbrainz_trackid", [None])[0] if "musicbrainz_trackid" in meta else None,
    }

# --- Track identity -----------------------------------------------------------
# Library files are named "Artist - Title", "Artist - Album - 04 Title",
# "04 - Artist - Title" or "04 - Title". An earlier bad match can leave tags that
# name a different recording; searching with them only "confirms" them (a 100%
# beets match) and fetches that song's lyrics. A filename that names the artist is
# trusted over tags that contradict it, and a beets match that agrees with neither
# the tags nor the filename is rolled back.

IDENTITY_KEYS = ("title", "artist", "album", "albumartist", "date", "tracknumber", "discnumber", "genre")
CONFLICT_MAX = 0.5  # names scoring below this are clearly different
AGREE_MIN = 0.7     # a beets match must score at least this against a known name
_FN_DASH = re.compile(r"\s+[-–—]\s+")
_FN_TRACK = re.compile(r"^\d{1,3}(?:\s*[-._)]\s*|\s+)(?=\S)")
_FN_NUMBER = re.compile(r"^\d{1,3}$")


def _dash_parts(stem: str) -> list[str]:
    """'1 - Pigs [2011 - Remaster]' -> ['1', 'Pigs [2011 - Remaster]']: dashes in brackets don't split."""
    parts, start = [], 0
    for m in _FN_DASH.finditer(stem):
        before = stem[:m.start()]
        if sum(map(before.count, "([{")) > sum(map(before.count, ")]}")):
            continue
        parts.append(stem[start:m.start()].strip())
        start = m.end()
    parts.append(stem[start:].strip())
    return [p for p in parts if p]


def filename_identity(name: str) -> dict:
    """{'artist', 'title'} read from a library filename; what it can't tell is left out."""
    stem = Path(name or "").stem.strip()
    if "_" in stem and " " not in stem:  # "2_5312033152468788766", "Artist_Song_(site.com)"
        return {}
    parts = _dash_parts(stem)
    if len(parts) == 3 and _FN_NUMBER.match(parts[0]):     # 04 - Artist - Title
        artist, title = parts[1], parts[2]
    elif len(parts) == 3 and _FN_TRACK.match(parts[2]):    # Artist - Album - 04 Title
        artist, title = parts[0], parts[2]
    elif len(parts) == 2:                                  # Artist - Title / 04 - Title
        artist, title = (None, parts[1]) if _FN_NUMBER.match(parts[0]) else parts
    elif len(parts) == 1:                                  # 04. Title / Title
        artist, title = None, parts[0]
    else:
        return {}
    title = _FN_TRACK.sub("", title).strip()
    if not any(ch.isalpha() for ch in title):
        return {}
    out = {"title": title}
    if artist and any(ch.isalpha() for ch in artist):
        out["artist"] = artist
    return out


def _script(text: str) -> str:
    """'latin', 'cyrillic' or 'other' by majority of letters ('' when there are none)."""
    letters = [ch for ch in fold(text) if ch.isalpha()]
    if not letters:
        return ""
    latin = sum(ch.isascii() for ch in letters)
    cyrillic = sum("Ѐ" <= ch <= "ӿ" for ch in letters)
    counts = {"latin": latin, "cyrillic": cyrillic, "other": len(letters) - latin - cyrillic}
    return max(counts, key=counts.get)


def _comparable(a: str, b: str) -> bool:
    """Romaji can't be checked against kana, but Latin against Cyrillic can (transliteration)."""
    sa, sb = _script(a), _script(b)
    return bool(sa and sb) and (sa == sb or {sa, sb} == {"latin", "cyrillic"})


def _name_score(a: str, b: str, score) -> float:
    return max(score(a, b), score(b, a))


def names_conflict(a: str, b: str, score) -> bool:
    """Both names known, comparable and clearly different."""
    return bool(a and b) and _comparable(a, b) and _name_score(a, b, score) < CONFLICT_MAX


def names_agree(known, cand: str, score) -> bool:
    """cand is close to one of the known names, or can't be compared with any of them."""
    known = [k for k in known if k]
    if not known:
        return True
    if not cand:
        return False
    comparable = [k for k in known if _comparable(k, cand)]
    return not comparable or any(_name_score(k, cand, score) >= AGREE_MIN for k in comparable)


def corrected_identity(tags: dict, fn: dict) -> dict | None:
    """The filename's artist/title when the tags name a different recording, else None.

    The filename alone is not enough ("A1 - Waiting Around", "06. Glass Road - Remy Holloway",
    "Liberty _Harbor Fields Festival_"): the artist tag must contradict a filename artist
    that the album artist confirms, and the album artist must not name the tagged artist
    too ("Remy Holloway with Calvin Brooks & The Pilots" credits both).
    """
    artist, albumartist = tags.get("artist"), tags.get("albumartist")
    if not (fn.get("artist") and artist and albumartist) or is_unknown_artist(albumartist):
        return None

    def credited(name):
        return _comparable(name, albumartist) and _name_score(name, albumartist, artist_similarity) >= AGREE_MIN

    if credited(fn["artist"]) and not credited(artist) and names_conflict(fn["artist"], artist, artist_similarity):
        return {"artist": fn["artist"], "title": fn["title"]}
    return None


def read_identity_tags(path: Path) -> dict:
    meta = MutagenFile(path, easy=True)
    return {k: list(meta[k]) for k in IDENTITY_KEYS if meta and k in meta}


def restore_identity_tags(path: Path, saved: dict):
    """Undo a rejected match: canonical tags only (drops its MusicBrainz IDs), saved identity back."""
    clean_tags(path)
    meta = MutagenFile(path, easy=True)
    if meta is None:
        return
    for key in IDENTITY_KEYS:
        if saved.get(key):
            meta[key] = saved[key]
        elif key in meta:
            del meta[key]
    meta.save()


def drop_lyrics(path: Path):
    audio = MutagenFile(path)
    if audio is None or audio.tags is None:
        return
    if isinstance(audio.tags, ID3):
        audio.tags.delall("USLT")
        audio.tags.delall("SYLT")
        audio.save(v2_version=3)
        return
    for key in [k for k in audio.tags.keys() if k.lower() in ("lyrics", "syncedlyrics", "\xa9lyr")]:
        del audio.tags[key]
    audio.save()

async def run_tagging_pipeline(work_dir: Path, original_filename: str | None = None, verbose_all: bool = False) -> dict:
    in_dir = work_dir / "incoming"
    out_dir = work_dir / "processed"
    
    log_lines = []
    original_tags = {"artist": None, "title": None}
    saved_tags, fn = {}, {}
    source_files = get_audio_files(in_dir)

    orig_art_data, orig_art_mime = None, None

    if source_files:
        sf = source_files[0]
        src_meta = MutagenFile(sf, easy=True)
        if src_meta:
            original_tags["artist"] = src_meta.get("artist", [None])[0]
            original_tags["title"] = src_meta.get("title", [None])[0]

        saved_tags = read_identity_tags(sf)
        fn = filename_identity(original_filename or sf.name)
        fixed = corrected_identity({**original_tags, "albumartist": (saved_tags.get("albumartist") or [None])[0]}, fn)
        if fixed:
            log_lines.append(f"[identity] tags name another song ({original_tags['artist']} - {original_tags['title']}); "
                             f"using the filename: {fixed['artist']} - {fixed['title']}")
            had_lyrics = check_enrichment(sf)
            src_meta["artist"], src_meta["title"] = fixed["artist"], fixed["title"]
            src_meta.save()
            if had_lyrics["has_synced_lyrics"] or had_lyrics["has_unsynced_lyrics"] or had_lyrics["instrumental"]:
                drop_lyrics(sf)
                log_lines.append("[identity] removed the lyrics: they belong to that other song")
            original_tags.update(fixed)
            saved_tags.update(artist=[fixed["artist"]], title=[fixed["title"]])

        audio = MutagenFile(sf)
        if audio:
            if sf.suffix.lower() == ".flac" and getattr(audio, 'pictures', None):
                orig_art_data = audio.pictures[0].data
                orig_art_mime = audio.pictures[0].mime
            elif sf.suffix.lower() == ".mp3" and getattr(audio, 'tags', None):
                for tag in audio.tags.values():
                    if tag.FrameID.startswith("APIC"):
                        orig_art_data = tag.data
                        orig_art_mime = tag.mime
                        break

        for file in source_files:
            pre_clean_file(file)

    has_meaningful_tags = False
    ot_artist = original_tags.get("artist") or ""
    ot_title = original_tags.get("title") or ""
    generic_words = {"unknown", "unknown artist", "track", "track 1", "track 01"}
    if ot_artist and ot_title and ot_artist.lower() not in generic_words and ot_title.lower() not in generic_words:
        has_meaningful_tags = True
        
    passes = [("hybrid", "Strict Audio + Filename Match")]
    if not has_meaningful_tags:
        passes.append(("chroma_blind", "Blind Acoustic Match"))
    passes.extend([
        ("text_album", "Text-Only Album Match"),
        ("text_single", "Text-Only Single Match"),
        ("asis", "As-Is Forced Import"),
    ])

    matched_pass = None
    winning_cfg = None
    write_failed = False
    log.info(f"Starting tagging pipeline for {source_files}")
    for pass_id, desc in passes:
        if not get_audio_files(in_dir):
            break
        cfg = build_beets_config(pass_id, work_dir)
        log.info(f"Starting pass {pass_id}...")
        pass_start = time.time()
        stdout, stderr, code = await run_beets_pass(cfg, in_dir, verbose=(verbose_all or pass_id == "asis"))
        pass_time = time.time() - pass_start
        log.info(f"Pass {pass_id} finished in {pass_time:.2f}s")
        log_lines.append(f"[{pass_id}] exit={code}\n{stdout.strip()}\n{stderr.strip()}".strip())
        if not get_audio_files(in_dir):
            matched_pass = pass_id
            winning_cfg = cfg
            write_failed = "error writing" in f"{stdout}\n{stderr}".lower()
            break

    # The import already wrote the tags (import.write: yes), so `beet write` is a
    # no-op that costs a full beets start-up on the Pi; only retry failed writes.
    if matched_pass and winning_cfg and write_failed:
        w_stdout, w_stderr, w_code = await run_beets_write(winning_cfg)
        log_lines.append(f"[write] exit={w_code}\n{w_stdout.strip()}\n{w_stderr.strip()}".strip())
    elif matched_pass:
        log_lines.append("[write] skipped: tags were written during import")

    if get_audio_files(in_dir):
        moved = manual_fallback_import(in_dir, out_dir)
        if moved:
            matched_pass = "manual_fallback"
            log_lines.append(f"[manual_fallback] moved {len(moved)} file(s) using existing embedded tags")

    albumartist = (saved_tags.get("albumartist") or [""])[0]
    known_titles = [original_tags["title"], fn.get("title")]
    known_artists = [original_tags["artist"], fn.get("artist"), None if is_unknown_artist(albumartist) else albumartist]
    if matched_pass == "chroma_blind":
        # An audio fingerprint match of a file without real tags: only the tags it had can
        # contradict it. Its filename may be anything ("track.flac", "0EC45 Live Bell Tara Blom").
        def meaningful(value):
            return value if value and value.lower() not in generic_words else None
        known_titles, known_artists = [meaningful(original_tags["title"])], [meaningful(original_tags["artist"])]

    processed_files = get_audio_files(out_dir)
    for final_file in processed_files:
        if matched_pass not in (None, "asis", "manual_fallback"):
            got = extract_tags(final_file)
            wrong = ("title" if not names_agree(known_titles, got["title"], title_similarity)
                     else "artist" if not names_agree(known_artists, got["artist"], artist_similarity) else None)
            if wrong:
                log_lines.append(f"[verify] rejected {matched_pass} match '{got['artist']} - {got['title']}': its {wrong} "
                                 "matches neither the tags nor the filename; kept the original tags")
                pre_clean_file(final_file)
                restore_identity_tags(final_file, saved_tags)
                if orig_art_data:
                    embed_cover_art(final_file, orig_art_data, orig_art_mime)
                matched_pass = "kept_tags"

        tags = extract_tags(final_file)
        artist = tags.get("artist") or "Unknown"
        title = tags.get("title")
        mb_trackid = tags.get("mb_trackid")
        
        enrich = check_enrichment(final_file)
        has_synced_lyrics = enrich["has_synced_lyrics"]
        has_unsynced_lyrics = enrich["has_unsynced_lyrics"]

        # --- Romanize CJK metadata to English/Cyrillic when possible ---
        roman = romanize_metadata(
            tags.get("artist") or "",
            tags.get("title") or "",
            tags.get("album") or "",
            tags.get("albumartist") or "",
            tags.get("mb_trackid"),
        )
        if roman:
            rm = MutagenFile(final_file, easy=True)
            if rm:
                if "title" in roman:
                    rm["title"] = roman["title"]
                    title = roman["title"]
                if "artist" in roman:
                    rm["artist"] = roman["artist"]
                    artist = roman["artist"]
                if "album" in roman:
                    rm["album"] = roman["album"]
                if "albumartist" in roman:
                    rm["albumartist"] = roman["albumartist"]
                rm.save()
                tags = extract_tags(final_file)
                log_lines.append(f"[romanize] replaced CJK metadata: {roman}")

        # --- Sanitize typographic quotes ---
        sanitize_all_tags(final_file)
        tags = extract_tags(final_file)
        artist = tags.get("artist") or "Unknown"
        title = tags.get("title")

        # --- Cover cache: check before expensive network calls ---
        album_for_cache = tags.get("album") or ""
        cached_cover = get_cached_cover(artist, album_for_cache) if album_for_cache else None

        duration = duration_seconds(final_file)
        fetched_data = fetch_original_release_data(artist, title, mb_trackid, duration,
                                                   alt_titles=tuple(t for t in [original_tags.get("title")] if t),
                                                   album=tags.get("album"))

        if fetched_data:
            fresh_meta = MutagenFile(final_file, easy=True)
            if fresh_meta:
                if fetched_data.get("album"): fresh_meta["album"] = fetched_data["album"]
                if fetched_data.get("year"): fresh_meta["date"] = fetched_data["year"]
                fresh_meta.save()
                if fetched_data.get("album"):
                    action = "kept release" if fetched_data["album"] == tags.get("album") else "forced original release"
                    log_lines.append(f"[metadata_override] {action}: {fetched_data['album']}")
                    # Update cache key with the overridden album name
                    album_for_cache = fetched_data["album"]
                    if not cached_cover:
                        cached_cover = get_cached_cover(artist, album_for_cache)

            is_soundtrack = fetched_data.get("is_soundtrack", False)
            if not is_soundtrack and fetched_data.get("album"):
                al_low = fetched_data["album"].lower()
                is_soundtrack = any(x in al_low for x in ["soundtrack", "ost", "score", "motion picture", "original series"])

            if cached_cover:
                embed_cover_art(final_file, cached_cover, "image/jpeg")
                log_lines.append("[art_cache] used cached cover art")
            elif fetched_data.get("image_data"):
                if orig_art_data and (not fetched_data.get("album") or is_soundtrack):
                    embed_cover_art(final_file, orig_art_data, orig_art_mime)
                    log_lines.append("[art_fallback] kept original embedded cover art (OST Protection / Unverified)")
                else:
                    embed_cover_art(final_file, fetched_data["image_data"], fetched_data["mime"])
                    if album_for_cache:
                        save_cover_to_cache(artist, album_for_cache, fetched_data["image_data"])
                    if fetched_data.get("album"):
                        log_lines.append("[art_override] forced original cover art")
                    else:
                        log_lines.append("[art_fallback] applied track-match cover art (no original art existed)")
            else:
                if not enrich["has_art"] and orig_art_data:
                    embed_cover_art(final_file, orig_art_data, orig_art_mime)
                    log_lines.append("[art_fallback] art search strictly failed, restored original embedded cover art")
        else:
            if cached_cover:
                embed_cover_art(final_file, cached_cover, "image/jpeg")
                log_lines.append("[art_cache] used cached cover art (no fetch data)")
            elif not enrich["has_art"] and orig_art_data:
                embed_cover_art(final_file, orig_art_data, orig_art_mime)
                log_lines.append("[art_fallback] restored original embedded cover art")

        if not (fetched_data and fetched_data.get("album")):
            found_bc = bandcamp_release(artist, title, tags.get("album"), duration,
                                        alt_titles=tuple(t for t in [original_tags.get("title")] if t))
            if found_bc:
                apply_bandcamp(final_file, found_bc, log_lines)

        new_lyrics = note = None
        if enrich["instrumental"]:
            log_lines.append("[lyrics] skipped: marked instrumental")
        elif not (has_synced_lyrics or has_unsynced_lyrics) and any(
                lyrics.is_instrumental_title(t) for t in (original_tags.get("title"), title)):
            new_lyrics, note = INSTRUMENTAL_LYRICS, f"the title says instrumental: tagged {INSTRUMENTAL_LYRICS}"
        elif not has_synced_lyrics and title:
            # Original tags first: lyrics sites index the native-script title,
            # which romanization above may have replaced.
            found = lyrics.find_lyrics(
                [original_tags.get("artist"), artist],
                [original_tags.get("title"), title],
                album_for_cache, duration,
                synced_only=has_unsynced_lyrics, log=log_lines.append,
            )
            if found and found.kind == "instrumental" and has_unsynced_lyrics:
                log_lines.append(f"[lyrics_fallback] instrumental per {found.source}, but kept the file's lyrics")
            elif found and found.kind == "instrumental":
                new_lyrics, note = INSTRUMENTAL_LYRICS, (f"instrumental per {found.source} ({found.artist} - "
                                                         f"{found.title}): tagged {INSTRUMENTAL_LYRICS}")
            elif found:
                new_lyrics, note = found.text, (f"found {found.kind.upper()} via {found.source} "
                                                f"({found.artist} - {found.title}, score {found.score:.2f})")
        if new_lyrics:
            fresh_meta = MutagenFile(final_file, easy=True)
            fresh_meta["lyrics"] = new_lyrics
            fresh_meta.save()
            log_lines.append(f"[lyrics_fallback] {note}")

        fresh_meta = MutagenFile(final_file, easy=True)
        if fresh_meta:
            modified = False
            # beets writes 0 for unknown numbers (TRACKTOTAL/TOTALTRACKS on FLAC too)
            for bad_key in ["date", "tracknumber", "discnumber", "tracktotal", "totaltracks"]:
                if fresh_meta.get(bad_key, [""])[0] in ["0000", "0", "0/0", "0000-00-00", ""]:
                    fresh_meta.pop(bad_key, None)
                    modified = True
            if modified:
                fresh_meta.save()

        clean_tags(final_file)

    if original_filename:
        target_name = sanitize_filename(original_filename)
        renamed_files = []
        for pf in processed_files:
            if pf.name != target_name:
                new_path = pf.with_name(target_name)
                pf.rename(new_path)
                renamed_files.append(new_path)
            else:
                renamed_files.append(pf)
        processed_files = renamed_files

    return {
        "matched_pass": matched_pass,
        "processed_files": processed_files,
        "log": "\n".join(log_lines),
    }

async def run_local_test(source_dir: Path, output_dir: Path, verbose: bool = False):
    files = get_audio_files(source_dir)
    if not files:
        print(f"No audio files found in {source_dir}")
        return

    output_dir.mkdir(parents=True, exist_ok=True)
    for f in files:
        rel_path = f.relative_to(source_dir)
        work_dir = WORK_ROOT / uuid.uuid4().hex
        in_dir = work_dir / "incoming"
        in_dir.mkdir(parents=True)
        shutil.copy2(f, in_dir / sanitize_filename(f.name))

        print(f"\n=== {rel_path} ===")
        result = await run_tagging_pipeline(work_dir, original_filename=f.name, verbose_all=verbose)

        if result["processed_files"]:
            final_file = result["processed_files"][0]
            tags = extract_tags(final_file)
            
            dest_out = output_dir / rel_path
            dest_out.parent.mkdir(parents=True, exist_ok=True)
            dest_out = dest_out.with_name(final_file.name)
            
            shutil.copy2(final_file, dest_out)
            enrich = check_enrichment(dest_out)
            
            lyrics_status = 'synced' if enrich['has_synced_lyrics'] else 'unsynced' if enrich['has_unsynced_lyrics'] else 'no'
            
            print(f"OK   pass={result['matched_pass']}  artist={tags['artist']!r}  album={tags['album']!r}  title={tags['title']!r}")
            print(f"     lyrics={lyrics_status}  cover_art={'yes' if enrich['has_art'] else 'no'}")
            print(f"     -> {dest_out}")
        else:
            print("FAIL  no pass matched")

        if verbose or not result["processed_files"]:
            print(textwrap.indent(result["log"], "     "))

        shutil.rmtree(work_dir, ignore_errors=True)

if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)

    if len(sys.argv) > 1 and sys.argv[1] == "test":
        verbose = "--verbose" in sys.argv
        positional = [a for a in sys.argv[2:] if a != "--verbose"]
        source = Path(positional[0]) if len(positional) > 0 else Path.cwd() / "incoming"
        output = Path(positional[1]) if len(positional) > 1 else Path.cwd() / "local_test_output"
        WORK_ROOT.mkdir(parents=True, exist_ok=True)
        COVERS_DIR.mkdir(parents=True, exist_ok=True)
        asyncio.run(run_local_test(source, output, verbose=verbose))
    else:
        print("Usage: python3 bot.py test [source_dir] [output_dir] [--verbose]")
