"""Lyrics lookup across LRCLIB, NetEase and Genius with strict matching.

Every candidate is scored on title, artist, duration and album, and only a
verified match is accepted. Synced lyrics must also fit the track's duration,
so lyrics of a longer, live or remixed version are never written with
misaligned timestamps.

Only requests + stdlib: the dashboard imports this for the editor's lyrics
finder, so it has to stay cheap to load on a Pi 1.
"""
import difflib
import json
import re
import threading
import unicodedata
from dataclasses import dataclass, field
from html.parser import HTMLParser

import requests

USER_AGENT = "music-sync/1.0 (+https://github.com/RainTomorow/music-sync)"
BROWSER_UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
TIMEOUT = (6, 15)

LRCLIB_GET = "https://lrclib.net/api/get"
LRCLIB_SEARCH = "https://lrclib.net/api/search"
NETEASE_SEARCH = "https://music.163.com/api/search/pc"
NETEASE_LYRIC = "https://music.163.com/api/song/lyric"
NETEASE_HEADERS = {"User-Agent": BROWSER_UA, "Referer": "https://music.163.com/"}
GENIUS_SEARCH = "https://genius.com/api/search/song"
GENIUS_HEADERS = {"User-Agent": BROWSER_UA}

TITLE_MIN = 0.88
ARTIST_MIN = 0.8
ACCEPT_MIN = 0.78

_local = threading.local()


def session() -> requests.Session:
    """Keep-alive session per thread: one TLS handshake per host instead of
    one per request, which dominates lookup time on a Pi 1."""
    s = getattr(_local, "session", None)
    if s is None:
        s = _local.session = requests.Session()
        s.headers["User-Agent"] = USER_AGENT
    return s


def _get(url, params=None, headers=None):
    try:
        r = session().get(url, params=params, headers=headers, timeout=TIMEOUT)
    except requests.RequestException:
        return None
    return r if r.status_code == 200 else None


def _get_json(url, params=None, headers=None):
    r = _get(url, params, headers)
    if r is None:
        return None
    try:
        return r.json()
    except ValueError:
        return None


# --- Text normalization -----------------------------------------------------

_FOLD = str.maketrans({"ø": "o", "æ": "ae", "œ": "oe", "ł": "l", "đ": "d", "ı": "i",
                       "&": " and ", "＆": " and "})
_WORD = re.compile(r"[^\W_]+")
_CYRILLIC = re.compile(r"[\u0400-\u04ff]")
_TRANSLIT = str.maketrans({
    "а": "a", "б": "b", "в": "v", "г": "g", "ґ": "g", "д": "d", "е": "e", "ё": "e",
    "є": "ye", "ж": "zh", "з": "z", "и": "i", "і": "i", "ї": "yi", "й": "y", "к": "k",
    "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t",
    "у": "u", "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def fold(text: str) -> str:
    """Casefold and strip accents, keeping letters of every script."""
    text = unicodedata.normalize("NFKD", (text or "").casefold().translate(_FOLD))
    return "".join(ch for ch in text if not unicodedata.combining(ch))


def compact(text: str) -> str:
    return "".join(_WORD.findall(fold(text)))


def _latin(text: str) -> str:
    return compact((text or "").casefold().translate(_TRANSLIT))


def similarity(a: str, b: str) -> float:
    """0..1 similarity of two names; Cyrillic is compared to Latin by transliteration."""
    ca, cb = compact(a), compact(b)
    if not ca or not cb:
        return 0.0
    if ca == cb:
        return 1.0
    ratio = difflib.SequenceMatcher(None, ca, cb).ratio()
    if bool(_CYRILLIC.search(a)) != bool(_CYRILLIC.search(b)):
        la, lb = _latin(a), _latin(b)
        if la and lb:
            ratio = max(ratio, 1.0 if la == lb else difflib.SequenceMatcher(None, la, lb).ratio())
    return ratio


# --- Titles -----------------------------------------------------------------

_OPEN, _CLOSE = "([{（【「", ")]}）】」"
_BRACKETED = re.compile(r"\s*[(\[{（【「][^)\]}）】」]*[)\]}）】」]")
_DASH_TAIL = re.compile(r"\s+[-–—|]\s+(.+)$")
_FEAT_TAIL = re.compile(r"\s+(?:feat\.?|ft\.?|featuring|при участии)\s+.*$", re.I)
_TRACK_NO = re.compile(r"^\d{1,3}\s*[-._)]\s*(?=\S)")
_YEAR = re.compile(r"^(?:19|20)\d\d$")
_NOISE_LEAD = ("feat", "ft", "featuring", "with", "prod", "from", "при")
_NOISE_WORDS = {
    "official", "music", "lyric", "lyrics", "audio", "video", "videoclip", "clip", "hd", "hq",
    "4k", "1080p", "720p", "explicit", "clean", "visualizer", "visualiser", "remaster",
    "remastered", "digital", "radio", "edit", "single", "album", "version", "original", "mix",
    "mono", "stereo", "bonus", "track", "mv", "m", "v", "full", "premiere", "new", "the",
    "официальное", "официальный", "видео", "клип", "аудио", "премьера", "текст", "lyric",
}
_VERSION = re.compile(r"\b(live|remix|rmx|rework|bootleg|mashup|acoustic|unplugged|demo|cover|reprise|"
                      r"sped up|speed up|slowed|reverb|nightcore|8d|orchestral|symphonic|"
                      r"a ?cappella|acapella|remake|ремикс|акустика|концерт)\b")
_NO_VOCALS = re.compile(r"\b(instrumental|inst|karaoke|off vocal|backing track|minus one|минус|"
                        r"минусовка)\b|伴奏|纯音乐|カラオケ|オフボーカル|インスト")
_VERSION_ALIASES = {"rmx": "remix", "ремикс": "remix", "speed up": "sped up", "acapella": "a cappella",
                    "acappella": "a cappella", "акустика": "acoustic", "концерт": "live"}


def _is_noise(text: str) -> bool:
    words = _WORD.findall(fold(text))
    if not words:
        return True
    return words[0] in _NOISE_LEAD or all(w in _NOISE_WORDS or _YEAR.match(w) for w in words)


def split_title(title: str) -> tuple:
    """('core title', 'descriptors'): brackets, feat. and version/noise tails removed."""
    t = (title or "").strip()
    desc = [m.group().strip(" " + _OPEN + _CLOSE) for m in _BRACKETED.finditer(t)]
    core = _BRACKETED.sub("", t).strip()
    m = _FEAT_TAIL.search(core)
    if m:
        desc.append(m.group().strip())
        core = core[:m.start()].strip()
    m = _DASH_TAIL.search(core)
    if m and (_is_noise(m.group(1)) or _VERSION.search(fold(m.group(1))) or _NO_VOCALS.search(fold(m.group(1)))):
        desc.append(m.group(1))
        core = core[:m.start()].strip()
    if not compact(core):
        core = t.translate(str.maketrans(_OPEN + _CLOSE, " " * len(_OPEN + _CLOSE))).strip()
    return core, " ".join(desc)


def search_title(title: str) -> str:
    """Title for search queries: noise like '(Official Video)' or '- Remastered 2009'
    removed, meaningful versions like '(Live)' kept."""
    t = _FEAT_TAIL.sub("", (title or "").strip())
    t = _BRACKETED.sub(lambda m: "" if _is_noise(m.group()) else m.group(), t)
    m = _DASH_TAIL.search(t)
    if m and _is_noise(m.group(1)):
        t = t[:m.start()]
    t = re.sub(r"\s+", " ", t).strip()
    return t or (title or "").strip()


def version_markers(title: str) -> set:
    desc = fold(split_title(title)[1])
    found = {_VERSION_ALIASES.get(m.group(1), m.group(1)) for m in _VERSION.finditer(desc)}
    if _NO_VOCALS.search(fold(title)):
        found.add("instrumental")
    return found


_INSTRUMENTAL_WORDS = {"instrumental", "inst", "инструментал", "纯音乐", "インスト"}


def is_instrumental_title(title: str) -> bool:
    """'Song (Instrumental)', 'Song [Inst. ver.]', 'Song - Instrumental Version': a bracket or
    dash tail made only of an instrumental marker and noise words. Karaoke and off-vocal
    versions don't count (their lyrics are sung along to), nor does 'Live at the ... Inst.'."""
    t = (title or "").strip()
    parts = [m.group() for m in _BRACKETED.finditer(t)]
    m = _DASH_TAIL.search(_BRACKETED.sub("", t).strip())
    if m:
        parts.append(m.group(1))
    for part in parts:
        words = _WORD.findall(fold(part))
        if any(w in _INSTRUMENTAL_WORDS for w in words) and all(
                w in _INSTRUMENTAL_WORDS or w in _NOISE_WORDS or w == "ver" or _YEAR.match(w) for w in words):
            return True
    return False


def title_similarity(query: str, cand: str) -> float:
    return max(similarity(split_title(query)[0], split_title(cand)[0]), similarity(query, cand))


# --- Artists ----------------------------------------------------------------

_ARTIST_SEP = re.compile(r"\s*(?:,|;|/|\+|×|\sx\s|\band\b|\bwith\b|\bvs\.?|\bfeat\.?|\bft\.?|"
                         r"\bfeaturing\b|\bи\b|、|，)\s*")
_FEAT_CREDIT = re.compile(r"\s*[(\[]?\s*\b(?:feat\.?|ft\.?|featuring|with)\s.*$", re.I)
_THE = re.compile(r"^the\s+")
UNKNOWN_ARTISTS = {"", "unknown", "unknown artist", "various", "various artists", "va",
                   "[unknown]", "<unknown>", "неизвестен", "неизвестный исполнитель", "未知"}


def is_unknown_artist(name: str) -> bool:
    return fold(name).strip(" []<>") in UNKNOWN_ARTISTS


def _artist_parts(name: str) -> tuple:
    full = _THE.sub("", (name or "").casefold().translate(_FOLD).strip())
    parts = [_THE.sub("", p.strip()) for p in _ARTIST_SEP.split(full)]
    return full, [p for p in parts if len(compact(p)) >= 3]


def _artist_aliases(name: str) -> list:
    """'Зима (Zima)' -> ['Зима (Zima)', 'Зима', 'Zima'] (Genius/Discogs style aliases)."""
    out = [name]
    inner = [m.group().strip(" " + _OPEN + _CLOSE) for m in _BRACKETED.finditer(name)]
    if inner and not _FEAT_CREDIT.match(" " + inner[0]):
        out.append(_BRACKETED.sub("", name).strip())
        out.extend(inner)
    return [a for a in out if compact(a)]


def _substituted_short_name(a: str, b: str) -> bool:
    """Short names differing by a replaced letter are different artists
    ("Kooks"/"Hooks"); dropped characters are stylization ("Ke$ha"/"Kesha")."""
    ca, cb = compact(a), compact(b)
    if min(len(ca), len(cb)) > 8 or bool(_CYRILLIC.search(a)) != bool(_CYRILLIC.search(b)):
        return False
    return any(op == "replace" for op, *_ in difflib.SequenceMatcher(None, ca, cb).get_opcodes())


def _artist_score(query: str, cand: str) -> float:
    qf, qparts = _artist_parts(query)
    cf, cparts = _artist_parts(cand)
    full = similarity(qf, cf)
    if full >= 0.999:
        return full
    if _substituted_short_name(qf, cf):
        full = min(full, 0.6)
    best = 0.0
    for i, qp in enumerate(qparts):
        for cp in cparts:
            if similarity(qp, cp) == 1.0:
                best = max(best, 0.9 if i == 0 else 0.8)
    return max(full, best)


def artist_similarity(query: str, cand: str) -> float:
    """Full-name similarity, or partial credit when one credited artist matches
    exactly (the query's main artist counts more than a featured one)."""
    return max((_artist_score(q, c) for q in _artist_aliases(query) for c in _artist_aliases(cand)),
               default=0.0)


def natural_order_name(name: str):
    """'Cash, Johnny' -> 'Johnny Cash'; None for names that merely contain a comma."""
    last, sep, first = name.partition(",")
    last, first = last.strip(), first.strip()
    if not sep or not last or not first or " " in last or len(first.split()) > 3 \
            or re.search(r"&|\band\b|\bthe\b", fold(first)):
        return None
    return f"{first} {last}"


# --- Lyrics text --------------------------------------------------------------

_TIMESTAMP = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")
_TIMED_LINE = re.compile(r"^((?:\s*\[\d{1,3}:\d{1,2}(?:[.:]\d{1,3})?\])+)(.*)$")
_LRC_DETECT = re.compile(r"\[\d{2}:\d{2}\.\d{2,3}\]")
_CREDIT = re.compile(r"^\s*(?:作词|作曲|编曲|制作人|监制|混音|母带|录音|和声|吉他|贝斯|鼓|键盘|弦乐|出品|发行|"
                     r"词|曲|op|sp|lyricist|composer|arranger|producer|lyrics by|music by|"
                     r"written by|composed by|produced by)\s*[:：]", re.I)
_INSTRUMENTAL_TEXT = re.compile(r"^\W*(?:instrumental|инструментал|no lyrics|lyrics not available|"
                                r"纯音乐[，,\s]*请欣赏|此歌曲为没有填词的纯音乐[，,\s]*请您欣赏)\W*$", re.I)
_UNRELEASED = re.compile(r"lyrics for this song have yet to be (?:released|transcribed)", re.I)


def is_synced(text: str) -> bool:
    return bool(_LRC_DETECT.search(text or ""))


def _seconds(m) -> float:
    frac = m.group(3) or "0"
    return int(m.group(1)) * 60 + int(m.group(2)) + int(frac) / (10 ** len(frac))


def normalize_synced(text: str) -> str:
    """Unify timestamps to [mm:ss.xx] (what players and the dashboard detect)
    and drop NetEase-style credit lines such as '[00:00.00] 作词 : ...'."""
    out = []
    for line in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        m = _TIMED_LINE.match(line.strip())
        if not m:
            if line.strip():
                out.append(line.strip())
            continue
        stamps, body = m.groups()
        if _CREDIT.match(body):
            continue
        stamps = "".join("[%02d:%02d.%s]" % (int(t.group(1)), int(t.group(2)),
                                            (t.group(3) or "00").ljust(2, "0"))
                         for t in _TIMESTAMP.finditer(stamps))
        out.append(stamps + body.rstrip())
    return "\n".join(out).strip()


def synced_to_plain(text: str) -> str:
    lines = []
    for line in (text or "").split("\n"):
        m = _TIMED_LINE.match(line.strip())
        if m:
            lines.append(m.group(2).strip())
        elif not re.match(r"^\[[a-z]+:.*\]$", line.strip(), re.I):
            lines.append(line.strip())
    return normalize_plain("\n".join(lines))


def normalize_plain(text: str) -> str:
    lines = [ln.rstrip() for ln in (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def check_synced(text: str, duration=None):
    """Reason string why synced lyrics are unusable, or None if they are fine."""
    times, timed_text = [], 0
    for line in text.split("\n"):
        m = _TIMED_LINE.match(line)
        if not m:
            continue
        times.extend(_seconds(t) for t in _TIMESTAMP.finditer(m.group(1)))
        timed_text += bool(m.group(2).strip())
    if timed_text < 3:
        return "too few timed lines"
    if len(set(times)) < 3:
        return "timestamps are fake (all identical)"
    if duration and max(times) > duration + 1.5:
        return "timestamps run past the end of the track (%s > %s)" % (fmt_time(max(times)), fmt_time(duration))
    return None


def check_plain(text: str):
    body = text.strip()
    if _INSTRUMENTAL_TEXT.match(body):
        return "instrumental"
    if _UNRELEASED.search(body):
        return "placeholder text"
    if len([ln for ln in body.split("\n") if ln.strip()]) < 2 or len(body) < 20:
        return "too short"
    return None


def _script_mismatch(title: str, text: str) -> bool:
    """A title written in Cyrillic/CJK whose lyrics contain none of that script
    is almost always a translation or a different song."""
    core = split_title(title)[0]
    letters = [ch for ch in core if ch.isalpha()]
    if not letters:
        return False
    for pattern in (_CYRILLIC, re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")):
        if sum(bool(pattern.match(ch)) for ch in letters) / len(letters) >= 0.5:
            sample = [ch for ch in text[:3000] if ch.isalpha()]
            return bool(sample) and sum(bool(pattern.match(ch)) for ch in sample) / len(sample) < 0.1
    return False


def fmt_time(seconds) -> str:
    if seconds is None:
        return "?"
    seconds = int(round(seconds))
    return "%d:%02d" % (seconds // 60, seconds % 60)


# --- Query & candidates -------------------------------------------------------

@dataclass
class Query:
    artists: list
    titles: list
    album: str = ""
    duration: float = None
    pairs: list = field(default_factory=list)


@dataclass
class Candidate:
    source: str
    artist: str
    title: str
    album: str = ""
    duration: float = None
    synced: str = None
    plain: str = None
    instrumental: bool = False
    url: str = ""
    ref: object = None
    artist_alt: str = ""
    score: float = 0.0
    ok: bool = False
    delta: float = None
    reasons: list = field(default_factory=list)

    @property
    def kind(self):
        if self.instrumental:
            return "instrumental"
        if self.synced:
            return "synced"
        return "plain" if self.plain else None

    @property
    def text(self):
        return self.synced or self.plain or ""

    def describe(self) -> str:
        return "%s: %s - %s (%s)" % (self.source, self.artist, self.title, fmt_time(self.duration))

    def to_dict(self) -> dict:
        return {"source": self.source, "artist": self.artist, "title": self.title, "album": self.album,
                "duration": self.duration, "delta": self.delta, "kind": self.kind, "ok": self.ok,
                "score": round(self.score, 3), "reasons": self.reasons, "url": self.url, "text": self.text}


def _uniq(items, key=compact):
    seen, out = set(), []
    for it in items:
        k = key(it)
        if k and k not in seen:
            seen.add(k)
            out.append(it)
    return out


def make_query(artists, titles, album="", duration=None) -> Query:
    """Scoring variants plus ordered search pairs, from tag variants given most
    trusted first. An 'Artist - Title' crammed into the title tag is split."""
    artists = [a.strip() for a in artists if a and a.strip() and not is_unknown_artist(a)]
    titles = [t.strip() for t in titles if t and t.strip()]
    for t in list(titles):
        left, sep, right = t.partition(" - ")
        if sep and right.strip():
            if not artists:
                artists.append(left.strip())
                titles.insert(titles.index(t), right.strip())
            elif any(artist_similarity(a, left) >= 0.85 for a in artists):
                titles.insert(titles.index(t), right.strip())
        if _TRACK_NO.sub("", t) != t:
            titles.append(_TRACK_NO.sub("", t))
    artists = [v for a in artists for v in (natural_order_name(a), a) if v]
    artists, titles = _uniq(artists), _uniq(titles)
    search_artists = _uniq(artists + [_FEAT_CREDIT.sub("", a) for a in artists])
    search_titles = _uniq([search_title(t) for t in titles] + [split_title(t)[0] for t in titles])
    pairs = _uniq([(a, t) for t in search_titles for a in search_artists],
                  key=lambda p: (compact(p[0]), compact(p[1])) if compact(p[0]) and compact(p[1]) else None)
    return Query(artists, titles, (album or "").strip(), duration or None, pairs)


_GENERIC_TITLES = {"intro", "outro", "interlude", "skit", "untitled", "prelude", "bonustrack",
                   "hiddentrack", "instrumental", "theme", "maintheme", "вступление", "интро", "аутро"}


def _tolerances(duration):
    return max(4.0, 0.02 * duration), max(20.0, 0.15 * duration), max(45.0, 0.35 * duration)


def score_candidate(q: Query, c: Candidate, strict=False) -> bool:
    """Score metadata (no lyrics text needed). Sets c.ok/c.score/c.reasons."""
    c.ok, c.reasons = False, []
    best_title = max(q.titles, key=lambda qt: title_similarity(qt, c.title))
    t = title_similarity(best_title, c.title)
    names = [n for n in (c.artist, c.artist_alt) if n]
    a = max((artist_similarity(qa, n) for qa in q.artists for n in names), default=0.0)
    c.delta = abs(q.duration - c.duration) if q.duration and c.duration else None
    title_min, artist_min = (0.92, 0.85) if strict else (TITLE_MIN, ARTIST_MIN)
    if t < title_min:
        c.reasons.append("title differs (%.2f)" % t)
    if a < artist_min:
        c.reasons.append("artist differs (%.2f)" % a)
    generic = compact(split_title(best_title)[0]) in _GENERIC_TITLES
    if generic and not (q.album and c.album and title_similarity(q.album, c.album) >= 0.85):
        c.reasons.append("generic title needs a matching album")
    extra = version_markers(c.title) ^ version_markers(best_title)
    if "instrumental" in version_markers(c.title) - version_markers(best_title):
        c.reasons.append("instrumental/karaoke version")
    score = 0.5 * t + 0.35 * a - 0.12 * len(extra - {"instrumental"})
    if extra - {"instrumental"}:
        c.reasons.append("different version (%s)" % ", ".join(sorted(extra - {"instrumental"})))
    if c.delta is None:
        score += 0.04
    else:
        synced_tol, plain_tol, hard_tol = _tolerances(q.duration)
        # An exact title+artist with a very different length is usually an
        # extended/radio edit with the same words: plain lyrics stay usable
        # (synced ones are demoted later). Anything less exact is a different song.
        exact = t >= 0.99 and a >= 0.95 and not extra and not generic
        if c.delta > hard_tol and not exact:
            c.reasons.append("duration %s vs %s" % (fmt_time(c.duration), fmt_time(q.duration)))
        score += 0.15 if c.delta <= 2 else 0.12 if c.delta <= synced_tol else 0.06 if c.delta <= plain_tol else 0.0
    if q.album and c.album and title_similarity(q.album, c.album) >= 0.85:
        score += 0.03
    c.score = score
    hard = [r for r in c.reasons if not r.startswith("different version")]
    c.ok = not hard and score >= ACCEPT_MIN
    if c.ok:
        c.reasons = []
    elif not hard:
        c.reasons.append("score too low (%.2f)" % score)
    return c.ok


def prepare_text(q: Query, c: Candidate) -> bool:
    """Validate and normalize c's lyrics text; demote synced to plain when the
    timing can't be trusted. Returns whether usable lyrics remain."""
    if c.instrumental:
        c.synced = c.plain = None
        return _confirm_instrumental(q, c)
    if c.synced and not is_synced(normalize_synced(c.synced)):
        c.plain, c.synced = c.plain or c.synced, None
    if c.synced:
        synced = normalize_synced(c.synced)
        reason = check_synced(synced, q.duration)
        if reason is None and c.delta is not None and q.duration and c.delta > _tolerances(q.duration)[0]:
            reason = "recording length differs by %ds" % round(c.delta)
        if reason:
            c.reasons.append("synced rejected: " + reason)
            c.plain, c.synced = c.plain or synced_to_plain(synced), None
        else:
            c.synced = synced
    if c.plain:
        plain = normalize_plain(c.plain)
        reason = check_plain(plain)
        if reason == "instrumental":
            c.instrumental, c.plain = True, None
            return _confirm_instrumental(q, c)
        if reason:
            c.reasons.append("lyrics rejected: " + reason)
            c.plain = None
        else:
            c.plain = plain
    if c.text and any(_script_mismatch(t, c.text) for t in q.titles[:1]):
        c.reasons.append("lyrics are in another script (translation?)")
        c.synced = c.plain = None
    if not c.kind:
        c.ok = False
    return c.ok


def _confirm_instrumental(q: Query, c: Candidate) -> bool:
    """An 'instrumental' flag only counts for the same recording: same length, an exact
    title and artist, and not from an instrumental/karaoke release of a sung track."""
    if c.delta is None or c.delta > _tolerances(q.duration)[0]:
        c.ok = False
        c.reasons.append("marked instrumental, but for a different recording")
    elif not score_candidate(q, c, strict=True):
        c.reasons.append("marked instrumental, but the title/artist match is not exact")
    elif _NO_VOCALS.search(fold(c.album)) and not any(_NO_VOCALS.search(fold(x)) for x in [q.album, *q.titles]):
        c.ok = False
        c.reasons.append("marked instrumental, but on an instrumental release (%s)" % c.album)
    return c.ok


def _rank(c: Candidate):
    return (c.ok, c.kind == "synced", c.kind == "instrumental", c.score)


# --- Sources ------------------------------------------------------------------

def _num(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _good_enough(cands) -> bool:
    return any(c.ok and c.kind in ("synced", "instrumental") for c in cands)


def lrclib(q: Query, budget=4) -> list:
    cands, seen = [], set()

    def add(items):
        for it in items or []:
            if not isinstance(it, dict) or it.get("id") in seen:
                continue
            seen.add(it.get("id"))
            c = Candidate("lrclib", it.get("artistName") or "", it.get("trackName") or "",
                          it.get("albumName") or "", _num(it.get("duration")),
                          it.get("syncedLyrics") or None, it.get("plainLyrics") or None,
                          bool(it.get("instrumental")), "https://lrclib.net/api/get/%s" % it.get("id"))
            if score_candidate(q, c):
                prepare_text(q, c)
            cands.append(c)

    requests_made = 0
    if q.album and q.duration and q.pairs:
        a, t = q.pairs[0]
        add([_get_json(LRCLIB_GET, {"artist_name": a, "track_name": t, "album_name": q.album,
                                    "duration": round(q.duration)})])
        requests_made += 1
    for a, t in q.pairs:
        if _good_enough(cands) or requests_made >= budget:
            break
        add(_get_json(LRCLIB_SEARCH, {"track_name": t, "artist_name": a}))
        requests_made += 1
        if not any(c.ok for c in cands) and requests_made < budget:
            add(_get_json(LRCLIB_SEARCH, {"q": "%s %s" % (a, t)}))
            requests_made += 1
    return cands


def netease(q: Query, budget=2) -> list:
    cands, seen = [], set()
    for a, t in q.pairs[:budget]:
        data = _get_json(NETEASE_SEARCH, {"s": "%s %s" % (a, t), "type": 1, "limit": 10, "offset": 0},
                         NETEASE_HEADERS)
        songs = ((data or {}).get("result") or {}).get("songs") or []
        fresh = []
        for s in songs:
            if not isinstance(s, dict) or s.get("id") in seen:
                continue
            seen.add(s.get("id"))
            people = ", ".join(x.get("name") or "" for x in (s.get("artists") or s.get("ar") or [])
                               if isinstance(x, dict) and x.get("name"))
            duration = _num(s.get("duration") or s.get("dt"))
            c = Candidate("netease", people, s.get("name") or "",
                          ((s.get("album") or s.get("al") or {}).get("name") or ""),
                          duration / 1000 if duration else None,
                          url="https://music.163.com/#/song?id=%s" % s.get("id"), ref=s.get("id"))
            score_candidate(q, c)
            cands.append(c)
            if c.ok:
                fresh.append(c)
        for c in sorted(fresh, key=lambda x: x.score, reverse=True)[:2]:
            data = _get_json(NETEASE_LYRIC, {"id": c.ref, "lv": 1}, NETEASE_HEADERS) or {}
            text = (data.get("lrc") or {}).get("lyric") or ""
            if is_synced(normalize_synced(text)):
                c.synced = text
            else:
                c.plain = text or None
            if not text.strip():
                c.ok = False
                c.reasons.append("no lyrics on NetEase")
                continue
            prepare_text(q, c)
            if c.ok and c.kind in ("synced", "instrumental"):
                return cands
    return cands


_GENIUS_ACCOUNT = re.compile(r"^genius\b")
_GENIUS_NOT_SONG = re.compile(r"\b(?:translations?|перевод\w*|traduc\w*|übersetzung\w*|romaniz\w*|"
                              r"tracklist|track list|album art\w*|liner notes|booklet|credits|setlist|"
                              r"interview)\b")


class _GeniusLyrics(HTMLParser):
    """Text of div[data-lyrics-container] blocks, without the header and the
    data-exclude-from-selection widgets ('You might also like', ads)."""
    VOID = {"br", "img", "hr", "input", "meta", "link", "wbr", "source", "area", "col", "embed"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.level = self.skip_at = 0
        self.parts = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if not self.level:
            if tag == "div" and attrs.get("data-lyrics-container") == "true":
                self.level = 1
                if self.parts:
                    self.parts.append("\n")
            return
        if tag in self.VOID:
            if tag == "br" and not self.skip_at:
                self.parts.append("\n")
            return
        self.level += 1
        if not self.skip_at and (attrs.get("data-exclude-from-selection") == "true"
                                 or "LyricsHeader" in (attrs.get("class") or "")):
            self.skip_at = self.level

    def handle_startendtag(self, tag, attrs):
        if tag in self.VOID:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if not self.level or tag in self.VOID:
            return
        if self.skip_at == self.level:
            self.skip_at = 0
        self.level -= 1

    def handle_data(self, data):
        if self.level and not self.skip_at:
            self.parts.append(data)


_PRELOADED = re.compile(r"window\.__PRELOADED_STATE__\s*=\s*JSON\.parse\('((?:[^'\\]|\\.)*)'\)", re.S)
_JS_ESCAPE = re.compile(r"\\(x[0-9a-fA-F]{2}|u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|\r\n|[\s\S])")
_JS_SIMPLE = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}


def _decode_js_string(literal: str) -> str:
    def repl(m):
        esc = m.group(1)
        if esc[0] in "xu" and len(esc) > 1:
            return chr(int(esc[1:].strip("{}"), 16))
        if esc in ("\n", "\r", "\r\n", "\u2028", "\u2029"):
            return ""
        return _JS_SIMPLE.get(esc, esc)
    decoded = _JS_ESCAPE.sub(repl, literal)
    return decoded.encode("utf-16", "surrogatepass").decode("utf-16")


def _clean_genius(text: str) -> str:
    text = re.sub(r"^\s*\d*\s*Contributors?.*?Lyrics", "", text, count=1, flags=re.S)
    lines = [ln.strip() for ln in text.split("\n")]
    lines = [ln for ln in lines if ln not in ("You might also like", "Embed")
             and not re.match(r"^(?:See .+ Live|Get tickets as low as .+)$", ln)]
    text = "\n".join(lines)
    return normalize_plain(re.sub(r"\d*Embed$", "", text.rstrip()))


def parse_genius_html(page: str) -> str:
    start = page.find("data-lyrics-container")
    if start != -1:
        parser = _GeniusLyrics()
        parser.feed(page[max(0, page.rfind("<div", 0, start)):])
        text = _clean_genius("".join(parser.parts))
        if text:
            return text
    m = _PRELOADED.search(page)
    if not m:
        return ""
    try:
        state = json.loads(_decode_js_string(m.group(1)))
        body = state["songPage"]["lyricsData"]["body"]["html"]
    except (ValueError, KeyError, TypeError):
        return ""
    parser = _GeniusLyrics()
    parser.feed('<div data-lyrics-container="true">%s</div>' % body.replace("\n", ""))
    return _clean_genius("".join(parser.parts))


def genius(q: Query, budget=2) -> list:
    cands, seen = [], set()
    for a, t in q.pairs[:budget]:
        data = _get_json(GENIUS_SEARCH, {"q": "%s %s" % (a, t), "per_page": 5}, GENIUS_HEADERS)
        sections = ((data or {}).get("response") or {}).get("sections") or []
        fresh = []
        for sec in sections:
            for hit in sec.get("hits") or []:
                r = hit.get("result") or {}
                if hit.get("type", "song") != "song" or r.get("id") in seen:
                    continue
                seen.add(r.get("id"))
                primary = (r.get("primary_artist") or {}).get("name") or ""
                c = Candidate("genius", primary or r.get("artist_names") or "", r.get("title") or "",
                              url=r.get("url") or "", artist_alt=r.get("artist_names") or "")
                cands.append(c)
                if _GENIUS_ACCOUNT.match(fold(primary)) or _GENIUS_NOT_SONG.search(fold(c.title)):
                    c.reasons.append("translation/non-song page")
                elif r.get("instrumental"):
                    c.reasons.append("marked instrumental on Genius")
                elif r.get("lyrics_state") not in (None, "complete"):
                    c.reasons.append("lyrics incomplete on Genius")
                elif score_candidate(q, c, strict=True) and c.url:
                    fresh.append(c)
        for c in sorted(fresh, key=lambda x: x.score, reverse=True)[:2]:
            r = _get(c.url, headers=GENIUS_HEADERS)
            c.plain = parse_genius_html(r.text) if r is not None else ""
            if not c.plain:
                c.ok = False
                c.reasons.append("could not read lyrics page")
                continue
            if prepare_text(q, c):
                return cands
    return cands


SOURCES = (("lrclib", lrclib), ("netease", netease), ("genius", genius))


def _summary(name, cands) -> str:
    good = sorted((c for c in cands if c.ok), key=_rank, reverse=True)
    if good:
        c = good[0]
        return "[lyrics] %s: %s %s, score %.2f" % (name, c.describe(), c.kind, c.score)
    near = sorted((c for c in cands if c.reasons), key=lambda c: c.score, reverse=True)[:3]
    why = "; ".join("%s - %s: %s" % (c.artist, c.title, c.reasons[0]) for c in near)
    return "[lyrics] %s: no match%s" % (name, " (" + why + ")" if why else "")


def find_lyrics(artists, titles, album="", duration=None, synced_only=False, log=None):
    """Best verified lyrics for a track, or None.

    Sources are tried in order and the search stops at the first verified
    synced result. Plain lyrics are only returned when no source has synced
    ones, and never when synced_only is set. An instrumental verdict is only
    returned when every source was asked and none has lyrics for the track;
    when they disagree, nothing is returned.
    """
    log = log or (lambda _msg: None)
    q = make_query(artists, titles, album, duration)
    if not q.pairs:
        log("[lyrics] skipped: need both an artist and a title to verify matches")
        return None
    best_plain = instrumental = sung = None
    for name, source in SOURCES:
        if name == "genius" and (synced_only or best_plain) and not instrumental:
            continue
        cands = source(q)
        log(_summary(name, cands))
        good = sorted((c for c in cands if c.ok), key=_rank, reverse=True)
        top = next((c for c in good if c.kind != "instrumental"), None)
        instrumental = instrumental or next((c for c in good if c.kind == "instrumental"), None)
        sung = sung or top
        if instrumental and sung:
            log("[lyrics] %s marks it instrumental but %s has lyrics: using neither"
                % (instrumental.source, sung.source))
            return None
        if top is None:
            continue
        if top.kind == "synced":
            return top
        if not synced_only and (best_plain is None or top.score > best_plain.score):
            best_plain = top
    return instrumental or best_plain


def search_all(artists, titles, album="", duration=None) -> list:
    """Every candidate from every source, best first (for the manual editor)."""
    q = make_query(artists, titles, album, duration)
    if not q.pairs:
        return []
    out = []
    for _name, source in SOURCES:
        out.extend(source(q))
    return sorted(out, key=_rank, reverse=True)
