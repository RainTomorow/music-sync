import asyncio
import difflib
import hashlib
import logging
import os
import re
import shutil
import sys
import textwrap
import time
import uuid
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import requests
from mutagen import File as MutagenFile
from mutagen.easyid3 import EasyID3
from mutagen.easymp4 import EasyMP4Tags
from mutagen.flac import FLAC, Picture
from mutagen.id3 import APIC, ID3, ID3NoHeaderError, USLT
from PIL import Image

Image.MAX_IMAGE_PIXELS = 25_000_000  # Protection against image decompression bombs

# import netease_lyrics
# import qqmusic_lyrics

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

def _mb_get(url: str, params: dict) -> requests.Response:
    headers = {"User-Agent": "TaggerBot/20.0", "Accept": "application/json"}
    for _ in range(3):
        r = requests.get(url, params=params, headers=headers, timeout=3)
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
                params={"query": f'artist:"{artist}" AND recording:"{title}"', "fmt": "json", "limit": 5}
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
                params={"query": f'"{albumartist}"', "fmt": "json", "limit": 3}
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

def _contains_lrc_timestamps(text: str) -> bool:
    if not text: return False
    # Reject common instrumental/pure music placeholders
    text_lower = text.lower()
    if "纯音乐" in text_lower or "instrumental" in text_lower or "pure music" in text_lower:
        return False
    return bool(re.search(r"\[\d{2}:\d{2}\.\d{2,3}\]", text))

def _title_matches(query: str, result: str) -> bool:
    import re
    def normalize(text):
        if not text: return ""
        text = re.sub(r'[\(\[].*?[\)\]]', '', text)
        text = re.sub(r'[^a-zA-Z0-9\u4e00-\u9fff]', '', text)
        return text.lower()
    
    q_norm = normalize(query)
    r_norm = normalize(result)
    
    if not q_norm or not r_norm:
        return False
    
    return q_norm == r_norm or r_norm.startswith(q_norm) or q_norm.startswith(r_norm)

def _artist_matches(query: str, result: str) -> bool:
    if not query or not result: return False
    import re
    def normalize_artist(text):
        text = text.lower()
        for word in [' and ', ' & ', ' ft. ', ' feat. ', ' featuring ', ' vs ', ' with ', ' / ', ',', '、']:
            text = text.replace(word, ' ')
        text = re.sub(r'[^a-z0-9\u4e00-\u9fff\s]', '', text)
        return set(text.split())
    
    q_words = normalize_artist(query)
    r_words = normalize_artist(result)
    
    if not q_words or not r_words:
        return False
        
    return bool(q_words & r_words)

def fetch_netease_synced_lyrics(artist: str, title: str) -> str | None:
    return None

def fetch_qqmusic_synced_lyrics(artist: str, title: str) -> str | None:
    return None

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
    return re.sub(r"[^a-z0-9]+", "", s.lower())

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
    fa = _normalize(fetched_artist)
    ta = _normalize(target_artist)
    if not fa or not ta:
        return False
    if ta in fa or fa in ta or "various" in fa:
        return True
    return difflib.SequenceMatcher(None, fa, ta).ratio() >= 0.5

def get_true_original_album_mb(artist: str, title: str, mb_trackid: str = None) -> dict | None:
    headers = {"User-Agent": "TaggerBot/20.0", "Accept": "application/json"}
    valid_rgs = []

    def parse_releases(releases):
        if not releases: return
        for rel in releases:
            rg = rel.get("release-group") or {}
            if not rg: continue
            
            rg_title = rg.get("title") or rel.get("title") or ""
            if not rg_title: continue
            
            rg_types = rg.get("secondary-types") or []
            if "Compilation" in rg_types and "Soundtrack" not in rg_types: continue
            if any(t in rg_types for t in ["Remix", "Mixtape/Street", "Interview", "Demo", "DJ-mix"]): continue
                
            ptype = rg.get("primary-type") or ""
            priority = 0
            if ptype == "Album":
                if "Live" in rg_types: priority = 2
                elif "Soundtrack" in rg_types: priority = 1
                else: priority = 0
            elif ptype == "EP": priority = 3
            elif ptype == "Single": priority = 4
            else: priority = 5

            rg_title_lower = rg_title.lower()
            if re.search(r'\b(live|concert|tour|bbc|broadcast|session)\b', rg_title_lower) or re.search(r'\b[12][0-9]{3}-[01][0-9]-[0-3][0-9]\b', rg_title_lower):
                priority = max(priority, 2)
                
            bad_title_words = {"collection", "greatest", "best of", "anthology", "essential", "ultimate", "hits", "playlist", "tribute", "karaoke", "box set"}
            if any(re.search(rf'\b{k}\b', rg_title_lower) for k in bad_title_words) and "fever" not in rg_title_lower:
                priority += 5
                
            status = rel.get("status")
            if status and status not in ["Official", "Promotion"]:
                priority += 5
                
            date_str = rg.get("first-release-date") or rel.get("date") or "9999"
            year_str = date_str[:4]
            year = int(year_str) if year_str.isdigit() else 9999
            
            valid_rgs.append({
                "priority": priority, 
                "year": year, 
                "album": rg_title,
                "is_soundtrack": "Soundtrack" in rg_types or priority == 1
            })

    def safe_mb_query(url, params):
        for attempt in range(3):
            try:
                r = requests.get(url, params=params, headers=headers, timeout=20)
                if r.status_code == 200:
                    return r.json()
                time.sleep(2)
            except Exception as e:
                if attempt == 2:
                    log.warning(f"MB API error after 3 attempts: {e}")
                time.sleep(2)
        return {}

    try:
        if mb_trackid:
            data = safe_mb_query(f"https://musicbrainz.org/ws/2/recording/{mb_trackid}", {"inc": "releases+release-groups", "fmt": "json"})
            parse_releases(data.get("releases") or [])
        
        if not valid_rgs:
            data = safe_mb_query("https://musicbrainz.org/ws/2/recording/", {"query": f'artist:"{artist}" AND recording:"{title}"', "fmt": "json", "limit": 100})
            for rec in data.get("recordings") or []:
                if int(rec.get("score", 0)) < 70: continue
                parse_releases(rec.get("releases") or [])

        if valid_rgs:
            valid_rgs.sort(key=lambda x: x["year"])
            earliest_year = valid_rgs[0]["year"]
            era_rgs = [x for x in valid_rgs if x["year"] <= earliest_year + 3]
            era_rgs.sort(key=lambda x: (x["priority"], x["year"]))
            return era_rgs[0]
    except Exception as e:
        log.warning(f"MB Parsing error: {e}")
    return None

def fetch_original_release_data(artist: str, title: str, mb_trackid: str = None) -> dict | None:
    if not artist or not title:
        return None

    mb_target = get_true_original_album_mb(artist, title, mb_trackid)
    target_album = mb_target["album"] if mb_target else None
    target_year = str(mb_target["year"]) if mb_target and mb_target["year"] != 9999 else None
    is_soundtrack = mb_target.get("is_soundtrack", False) if mb_target else False
    
    candidates = []
    
    if target_album:
        try:
            r = requests.get(
                "https://itunes.apple.com/search",
                params={"term": f"{artist} {target_album}", "entity": "album", "limit": 10},
                timeout=10,
            )
            if r.status_code == 200:
                for c in r.json().get("results", []):
                    c_album = c.get("collectionName", "")
                    c_artist = c.get("artistName", "")
                    if _is_close_match(clean_album_name(c_album), clean_album_name(target_album), 0.75) and is_valid_artist(c_artist, artist):
                        art_url = c.get("artworkUrl100", "").replace("100x100bb", "600x600bb")
                        if art_url:
                            candidates.append({
                                "album": c_album,
                                "art_url": art_url
                            })
        except Exception:
            pass

        try:
            r = requests.get(
                "https://api.deezer.com/search/album",
                params={"q": f'{artist} {target_album}'},
                timeout=10,
            )
            if r.status_code == 200:
                for c in r.json().get("data", []):
                    c_album = c.get("title", "")
                    c_artist = c.get("artist", {}).get("name", "")
                    if _is_close_match(clean_album_name(c_album), clean_album_name(target_album), 0.75) and is_valid_artist(c_artist, artist):
                        art_url = c.get("cover_big") or c.get("cover")
                        if art_url:
                            candidates.append({
                                "album": c_album,
                                "art_url": art_url
                            })
        except Exception:
            pass

    try:
        r = requests.get(
            "https://itunes.apple.com/search",
            params={"term": f"{artist} {title}", "entity": "song", "limit": 30},
            timeout=10,
        )
        if r.status_code == 200:
            for c in r.json().get("results", []):
                c_artist = c.get("artistName", "")
                if is_valid_artist(c_artist, artist):
                    art_url = c.get("artworkUrl100", "").replace("100x100bb", "600x600bb")
                    if art_url:
                        candidates.append({
                            "album": c.get("collectionName", ""),
                            "art_url": art_url
                        })
    except Exception:
        pass

    try:
        r = requests.get(
            "https://api.deezer.com/search",
            params={"q": f'artist:"{artist}" track:"{title}"'},
            timeout=10,
        )
        if r.status_code == 200:
            for c in r.json().get("data", []):
                c_artist = c.get("artist", {}).get("name", "")
                if is_valid_artist(c_artist, artist):
                    art_url = c.get("album", {}).get("cover_big") or c.get("album", {}).get("cover")
                    if art_url:
                        candidates.append({
                            "album": c.get("album", {}).get("title", ""),
                            "art_url": art_url
                        })
    except Exception:
        pass

    bad_keywords = {"compilation", "greatest", "essential", "anthology", "best of", "ultimate", "collection", "the hits", "number ones", "playlist", "karaoke", "tribute", "the very best", "remix"}
    best_art_url = None

    if candidates:
        for cand in candidates:
            sim = 0.0
            if target_album:
                sim = difflib.SequenceMatcher(None, clean_album_name(cand["album"]), clean_album_name(target_album)).ratio()
            else:
                sim = 0.5 

            penalty = 0.0
            if target_album:
                for k in bad_keywords:
                    if k in cand["album"].lower() and k not in target_album.lower():
                        penalty = 1.0
                        break
            else:
                if any(k in cand["album"].lower() for k in bad_keywords):
                    penalty = 1.0 
                
            cand["score"] = sim - penalty

        candidates.sort(key=lambda x: x["score"], reverse=True)
        
        best_cand = candidates[0]
        if target_album:
            if best_cand["score"] >= 0.70:
                best_art_url = best_cand["art_url"]
        else:
            if best_cand["score"] >= 0:
                best_art_url = best_cand["art_url"]

    image_data, mime = None, None
    if best_art_url:
        try:
            img = requests.get(best_art_url, timeout=10)
            if img.status_code == 200:
                image_data = img.content
                mime = "image/png" if image_data.startswith(b"\x89PNG") else "image/jpeg"
        except Exception:
            pass

    if not target_album and not image_data:
        return None

    return {
        "album": target_album,
        "year": target_year,
        "image_data": image_data,
        "mime": mime,
        "is_soundtrack": is_soundtrack
    }

def natural_order_name(name: str) -> str | None:
    if "," not in name:
        return None
    last, _, first = name.partition(",")
    last, first = last.strip(), first.strip()
    if not last or not first:
        return None
    return f"{first} {last}"

def fetch_lrclib_lyrics(artist: str, title: str, album: str = "") -> dict | None:
    try:
        def query_and_check(params):
            r = requests.get("https://lrclib.net/api/search", params=params, timeout=10)
            r.raise_for_status()
            results = r.json()
            if not results:
                return None
                
            for res in results:
                track_name = res.get("trackName", "")
                artist_name = res.get("artistName", "")
                album_name = res.get("albumName", "")
                
                if res.get("instrumental") or not _title_matches(title, track_name):
                    continue
                    
                is_art = _artist_matches(artist, artist_name)
                is_alb = bool(album and album_name and _title_matches(album, album_name))
                if not (is_art or is_alb):
                    continue
                    
                if res.get("syncedLyrics"):
                    if not _contains_lrc_timestamps(res["syncedLyrics"]):
                        continue
                    return {"type": "synced", "text": res["syncedLyrics"]}
                    
            for res in results:
                track_name = res.get("trackName", "")
                artist_name = res.get("artistName", "")
                album_name = res.get("albumName", "")
                
                if res.get("instrumental") or not _title_matches(title, track_name):
                    continue
                    
                is_art = _artist_matches(artist, artist_name)
                is_alb = bool(album and album_name and _title_matches(album, album_name))
                if not (is_art or is_alb):
                    continue
                    
                if res.get("plainLyrics"):
                    pl_lower = res["plainLyrics"].lower()
                    if "纯音乐" in pl_lower or "instrumental" in pl_lower or "pure music" in pl_lower:
                        continue
                    return {"type": "unsynced", "text": res["plainLyrics"]}
            return None

        # 1. Strict search
        res = query_and_check({"artist_name": artist, "track_name": title})
        if res: return res
        
        # 2. Fuzzy fallback (saves Composer vs Vocalist mismatches when album matches)
        return query_and_check({"q": title})
        
    except (requests.RequestException, ValueError, IndexError, TypeError):
        return None

CANONICAL_TAGS = ["title", "artist", "album", "albumartist", "date", "tracknumber", "discnumber", "genre", "lyrics"]

def check_enrichment(path: Path) -> dict:
    audio = MutagenFile(path)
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
                        if hasattr(frame, "text"):
                            for t in frame.text:
                                if contains_lrc_timestamps(t):
                                    has_synced_lyrics = True
                                elif str(t).strip():
                                    has_unsynced_lyrics = True
        else:
            easy = MutagenFile(path, easy=True)
            if easy and "lyrics" in easy:
                for v in easy["lyrics"]:
                    if contains_lrc_timestamps(v):
                        has_synced_lyrics = True
                    elif str(v).strip():
                        has_unsynced_lyrics = True
            
    return {
        "has_synced_lyrics": has_synced_lyrics, 
        "has_unsynced_lyrics": has_unsynced_lyrics, 
        "has_art": has_art
    }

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
                keep_keys = {"title", "artist", "album", "albumartist", "date", "tracknumber", "discnumber", "genre", "lyrics", "syncedlyrics"}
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
            kept = {k: easy[k] for k in CANONICAL_TAGS if k in easy and easy[k]}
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
    in_dir = work_dir / "incoming"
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

    lyrics:
      auto: yes
      synced: yes
      sources: [lrclib, musixmatch, genius, tekstowo]
      fallback: ''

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

async def run_tagging_pipeline(work_dir: Path, original_filename: str | None = None, verbose_all: bool = False) -> dict:
    in_dir = work_dir / "incoming"
    out_dir = work_dir / "processed"
    
    log_lines = []
    original_tags = {"artist": None, "title": None}
    source_files = get_audio_files(in_dir)
    
    orig_art_data, orig_art_mime = None, None

    if source_files:
        sf = source_files[0]
        src_meta = MutagenFile(sf, easy=True)
        if src_meta:
            original_tags["artist"] = src_meta.get("artist", [None])[0]
            original_tags["title"] = src_meta.get("title", [None])[0]
            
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
            break

    if matched_pass and winning_cfg:
        w_stdout, w_stderr, w_code = await run_beets_write(winning_cfg)
        log_lines.append(f"[write] exit={w_code}\n{w_stdout.strip()}\n{w_stderr.strip()}".strip())

    if get_audio_files(in_dir):
        moved = manual_fallback_import(in_dir, out_dir)
        if moved:
            matched_pass = "manual_fallback"
            log_lines.append(f"[manual_fallback] moved {len(moved)} file(s) using existing embedded tags")

    processed_files = get_audio_files(out_dir)
    for final_file in processed_files:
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

        fetched_data = fetch_original_release_data(artist, title, mb_trackid)

        if fetched_data:
            fresh_meta = MutagenFile(final_file, easy=True)
            if fresh_meta:
                if fetched_data.get("album"): fresh_meta["album"] = fetched_data["album"]
                if fetched_data.get("year"): fresh_meta["date"] = fetched_data["year"]
                fresh_meta.save()
                if fetched_data.get("album"):
                    log_lines.append(f"[metadata_override] forced original release: {fetched_data['album']}")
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

        if not has_synced_lyrics and title:
            raw_cands = [
                artist, 
                original_tags["artist"], 
                natural_order_name(artist or ""), 
                natural_order_name(original_tags.get("artist") or "")
            ]
            
            for c in raw_cands.copy():
                if c and " " in c:
                    raw_cands.append(c.split()[0])
            
            candidates = []
            for c in raw_cands:
                if c and c not in candidates:
                    candidates.append(c)

            synced_found = False
            # --- Pass 1: lrclib ---
            for candidate_artist in candidates:
                lyrics_data = fetch_lrclib_lyrics(candidate_artist, original_tags["title"] or title, album_for_cache)
                if lyrics_data:
                    if lyrics_data["type"] == "synced":
                        fresh_meta = MutagenFile(final_file, easy=True)
                        fresh_meta["lyrics"] = lyrics_data["text"]
                        fresh_meta.save()
                        log_lines.append(f"[lyrics_fallback] found SYNCED via lrclib ({candidate_artist!r})")
                        synced_found = True
                        break
                    elif lyrics_data["type"] == "unsynced" and not has_unsynced_lyrics:
                        fresh_meta = MutagenFile(final_file, easy=True)
                        fresh_meta["lyrics"] = lyrics_data["text"]
                        fresh_meta.save()
                        has_unsynced_lyrics = True
                        log_lines.append(f"[lyrics_fallback] found UNSYNCED via lrclib ({candidate_artist!r})")

            # --- Pass 2: Netease Cloud Music ---
            if not synced_found:
                for candidate_artist in candidates:
                    synced_text = fetch_netease_synced_lyrics(candidate_artist, original_tags["title"] or title)
                    if synced_text:
                        fresh_meta = MutagenFile(final_file, easy=True)
                        fresh_meta["lyrics"] = synced_text
                        fresh_meta.save()
                        log_lines.append(f"[lyrics_fallback] found SYNCED via Netease ({candidate_artist!r})")
                        synced_found = True
                        break

            # --- Pass 3: QQ Music ---
            if not synced_found:
                for candidate_artist in candidates:
                    synced_text = fetch_qqmusic_synced_lyrics(candidate_artist, original_tags["title"] or title)
                    if synced_text:
                        fresh_meta = MutagenFile(final_file, easy=True)
                        fresh_meta["lyrics"] = synced_text
                        fresh_meta.save()
                        log_lines.append(f"[lyrics_fallback] found SYNCED via QQ Music ({candidate_artist!r})")
                        synced_found = True
                        break

        fresh_meta = MutagenFile(final_file, easy=True)
        if fresh_meta:
            modified = False
            for bad_key in ["date", "tracknumber", "discnumber"]:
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
