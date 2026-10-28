import asyncio
import html
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fixtures as F  # noqa: E402

try:
    import bot  # noqa: E402
    import lyrics  # noqa: E402
    from manual_tagger import check_enrichment, read_tags  # noqa: E402
    from mutagen.flac import FLAC  # noqa: E402
    from test_lyrics import lrc_item  # noqa: E402
except ImportError as exc:  # PIL/requests missing on a dashboard-only install
    bot = None
    SKIP = str(exc)

CYR_SYNCED = "[00:12.30]Тёплое место\n[00:15.00]Но улицы ждут\n[00:19.80]Отпечатков наших ног"


class FakeResponse:
    def __init__(self, status, payload):
        self.status_code = status
        self.payload = payload
        self.content = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.text = self.content.decode("utf-8", "replace")

    def json(self):
        if isinstance(self.payload, bytes):
            raise ValueError("binary")
        return self.payload


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.urls = []
        self.headers = {}

    def get(self, url, params=None, headers=None, timeout=None):
        self.urls.append(url)
        for prefix, handler in self.routes.items():
            if url.startswith(prefix):
                payload = handler(params or {}) if callable(handler) else handler
                return FakeResponse(200, payload) if payload is not None else FakeResponse(404, {})
        return FakeResponse(404, {})


MB_RECORDING = "https://musicbrainz.org/ws/2/recording/"
# vxlprt - Quiet Collateral (2013) as Bandcamp lists it
QUIET_COLLATERAL = [
    ("Step In (Intro)", 33.5937), ("Put On Something Nice", 236.382), ("How To Hide A Ladder", 198.4),
    ("Classic Velvet Robbery", 226.952), ("Clever Way To Use The Sliding Doors", 196.624),
    ("Friendly Smoke", 169.221), ("Laundry Service", 199.445), ("Generic Bank Heist Song", 182.544),
    ("Gold Watch", 243.488), ("Getaway Gone Wrong", 164.807), ("City of Neon", 181.682),
    ("Quiet Collateral (Outro)", 77.4794)]


def mb_release(album, date, status="Official", ptype="Album", types=(), rg=None):
    return {"status": status, "release-group": {"id": rg or "rg-" + album, "title": album, "primary-type": ptype,
                                                "secondary-types": list(types), "first-release-date": date}}


def mb_recording(rid, title, length, releases, disambiguation=""):
    return {"id": rid, "score": 100, "title": title, "length": length, "disambiguation": disambiguation,
            "releases": releases}


# Iron Harbor "Paper and Silver" as MusicBrainz lists it (trimmed): beets matched the bootleg
LISBON = mb_recording("cb75334c", "Paper and Silver", None,
                      [mb_release("Brothers in Lisbon", "2005", "Bootleg", types=["Live"], rg="rg-lisbon")],
                      "live, 1986-04-26: Coliseum, Lisbon, Portugal")
PAPER_AND_SILVER = [
    LISBON,
    mb_recording("01cf325d", "Paper and Silver", 497693, [
        mb_release("Mercury: Iron Harbor Live", "1984-03", types=["Live"], rg="rg-mercury"),
        mb_release("Mercury: Iron Harbor Live, Part One", "1984-03", types=["Live"], rg="rg-mercury-1")],
        "live, 1983-07: Riverside Hall, London, UK"),
    mb_recording("a1435f1f", "Paper and Silver", 502000, [
        mb_release("Goin' South - Recorded Live in London 1983", "", "Bootleg", types=["Live"])],
        "live, 1983: Riverside Hall, London, UK"),
    mb_recording("4d75c61b", "Paper and Silver", 359400, [mb_release("Night Engines", "1980-10-17")]),
    mb_recording("ce4c9213", "Paper and Silver", 605973, [mb_release("On the Road", "1993-05-10", types=["Live"])],
                 "live, 1992-05: Arènes de Valence, Valence, France / Oostpark Stadion, Utrecht, Netherlands"),
]


@unittest.skipIf(bot is None, "pipeline deps missing")
class Pipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = self.tmp / "work"
        (self.work / "incoming").mkdir(parents=True)
        (self.work / "processed").mkdir()
        self.addCleanup(setattr, bot, "COVERS_DIR", bot.COVERS_DIR)
        bot.COVERS_DIR = self.tmp / "covers"
        bot.COVERS_DIR.mkdir()
        # Never run real beets (it would query MusicBrainz): every pass leaves the
        # files in place, so the pipeline takes its manual_fallback route.
        self.beets_writes = []
        for name, fake in (("run_beets_pass", self.fake_pass), ("run_beets_write", self.fake_write)):
            self.addCleanup(setattr, bot, name, getattr(bot, name))
            setattr(bot, name, fake)
        self.pass_result = None
        self.pass_tags = {}  # what the beets match writes into the file
        self.pass_only = None  # e.g. "chroma_blind": only that pass matches

    async def fake_pass(self, config_path, in_dir, verbose=False):
        if self.pass_result is None or (self.pass_only and f"config_{self.pass_only}." not in str(config_path)):
            return "", "", 1
        out_dir = self.work / "processed"
        for f in bot.get_audio_files(in_dir):
            f.rename(out_dir / f.name)
            meta = bot.MutagenFile(out_dir / f.name, easy=True)
            for key, value in self.pass_tags.items():
                meta[key] = value
            meta.save()
        return self.pass_result

    async def fake_write(self, config_path):
        self.beets_writes.append(config_path)
        return "", "", 0

    def web(self, routes):
        fake = FakeSession(routes)
        for mod, name in ((bot, "http"), (lyrics, "session")):
            self.addCleanup(setattr, mod, name, getattr(mod, name))
            setattr(mod, name, lambda: fake)
        return fake

    def run_pipeline(self, name, expect_pass="manual_fallback"):
        result = asyncio.run(bot.run_tagging_pipeline(self.work, original_filename=name))
        self.assertEqual(result["matched_pass"], expect_pass)
        self.assertEqual(len(result["processed_files"]), 1)
        return result["processed_files"][0], result["log"]

    def test_cyrillic_track_gets_album_cover_and_synced_lyrics(self):
        F.make_flac(self.work / "incoming" / "Ночная смена.flac", 285.0, artist="Зима", title="Ночная смена")
        recordings = {"recordings": [
            {"score": 100, "title": "Ночная смена", "length": 285000, "releases": [
                {"status": "Official", "release-group": {"id": "rg-1988", "title": "Ночная смена",
                                                         "primary-type": "Album", "first-release-date": "1988-01-01"}}]},
            {"score": 80, "title": "Звезда по имени Солнце", "length": 225000, "releases": [
                {"status": "Official", "release-group": {"id": "rg-1987", "title": "Ночь",
                                                         "primary-type": "Album", "first-release-date": "1986"}}]},
        ]}
        cover = F.jpeg(600, (10, 120, 200))
        web = self.web({
            "https://musicbrainz.org/ws/2/recording/": recordings,
            "https://itunes.apple.com/search": lambda p: {"results": [
                {"collectionName": "Ночная смена", "artistName": "Зима",
                 "artworkUrl100": "https://img.example/100x100bb.jpg"}]} if p.get("entity") == "album" else {"results": []},
            "https://img.example/600x600bb.jpg": cover,
            "https://api.deezer.com/": {"data": []},
            lyrics.LRCLIB_SEARCH: [{"id": 5, "trackName": "Ночная смена", "artistName": "Зима", "albumName": "Ночная смена",
                                    "duration": 285.0, "instrumental": False, "syncedLyrics": CYR_SYNCED,
                                    "plainLyrics": None}],
        })
        final, log = self.run_pipeline("Ночная смена.flac")
        tags = read_tags(str(final))
        self.assertEqual((tags["album"], tags["date"]), ("Ночная смена", "1988"))
        self.assertEqual(tags["lyrics"], CYR_SYNCED)
        self.assertEqual(check_enrichment(final), {"has_art": True, "has_synced_lyrics": True,
                                                   "has_unsynced_lyrics": False, "instrumental": False})
        self.assertIn("[lyrics_fallback] found SYNCED via lrclib", log)
        self.assertNotIn("https://api.deezer.com/search", web.urls)
        self.assertFalse(any(u.startswith("https://coverartarchive.org/") for u in web.urls))

    def test_mp3_with_synced_lyrics_is_not_looked_up_again(self):
        F.make_mp3(self.work / "incoming" / "song.mp3", title="Song", artist="Artist", uslt=F.SYNCED)
        web = self.web({})
        final, _log = self.run_pipeline("song.mp3")
        self.assertFalse(any("lrclib" in u or "163.com" in u or "genius" in u for u in web.urls))
        self.assertEqual(read_tags(str(final))["lyrics"], F.SYNCED)

    def test_track_is_tagged_instrumental_when_no_source_has_lyrics(self):
        F.make_flac(self.work / "incoming" / "a.flac", 215.0, artist="Artist", title="Song")
        web = self.web({lyrics.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song", 215.0, None, None, instrumental=True)]})
        final, log = self.run_pipeline("a.flac")
        self.assertEqual(read_tags(str(final))["lyrics"], "[Instrumental]")
        self.assertEqual(check_enrichment(final), {"has_art": False, "has_synced_lyrics": False,
                                                   "has_unsynced_lyrics": False, "instrumental": True})
        self.assertIn("[lyrics_fallback] instrumental per lrclib (Artist - Song): tagged [Instrumental]", log)
        self.assertTrue(any("genius" in u for u in web.urls))

    def test_instrumental_title_is_tagged_without_a_lyrics_search(self):
        F.make_flac(self.work / "incoming" / "a.flac", 215.0, artist="Artist", title="Song (Instrumental)")
        web = self.web({})
        final, log = self.run_pipeline("a.flac")
        self.assertEqual(read_tags(str(final))["lyrics"], "[Instrumental]")
        self.assertIn("[lyrics_fallback] the title says instrumental: tagged [Instrumental]", log)
        self.assertFalse(any("lrclib" in u or "163.com" in u or "genius" in u for u in web.urls))

    def test_marked_instrumental_track_is_not_looked_up_again(self):
        F.make_mp3(self.work / "incoming" / "song.mp3", title="Song", artist="Artist", uslt="[Instrumental]")
        web = self.web({})
        final, log = self.run_pipeline("song.mp3")
        self.assertEqual(read_tags(str(final))["lyrics"], "[Instrumental]")
        self.assertIn("[lyrics] skipped: marked instrumental", log)
        self.assertFalse(any("lrclib" in u or "163.com" in u or "genius" in u for u in web.urls))

    def test_instrumental_verdict_never_replaces_lyrics(self):
        F.make_flac(self.work / "incoming" / "a.flac", 215.0, artist="Artist", title="Song (Instrumental)",
                    lyrics=F.PLAIN)
        self.web({lyrics.LRCLIB_SEARCH: [lrc_item(1, "Artist", "Song (Instrumental)", 215.0, None, None,
                                                  instrumental=True)]})
        final, log = self.run_pipeline("a.flac")
        self.assertEqual(read_tags(str(final))["lyrics"], F.PLAIN)
        self.assertIn("[lyrics_fallback] instrumental per lrclib, but kept the file's lyrics", log)

    def test_beet_write_only_reruns_after_a_failed_import_write(self):
        F.make_flac(self.work / "incoming" / "a.flac", 200, artist="Band", title="Track")
        self.web({})
        self.pass_result = ("", "", 0)
        _final, log = self.run_pipeline("a.flac", expect_pass="hybrid")
        self.assertEqual(self.beets_writes, [])
        self.assertIn("[write] skipped", log)

        shutil.rmtree(self.work)
        (self.work / "incoming").mkdir(parents=True)
        (self.work / "processed").mkdir()
        F.make_flac(self.work / "incoming" / "a.flac", 200, artist="Band", title="Track")
        self.pass_result = ("", "error writing /x/a.flac: Permission denied", 0)
        self.run_pipeline("a.flac", expect_pass="hybrid")
        self.assertEqual(len(self.beets_writes), 1)

    def test_malformed_store_results_do_not_fail_the_job(self):
        self.web({
            "https://musicbrainz.org/ws/2/recording/": {"recordings": [
                {"score": 100, "title": "Track", "releases": [
                    {"status": "Official", "release-group": {"id": "rg", "title": "LP", "primary-type": "Album",
                                                             "first-release-date": "2001"}}]}]},
            "https://itunes.apple.com/search": {"results": ["junk", {"artistName": 5, "trackName": None}, None]},
            "https://api.deezer.com/": {"data": [{"artist": "not a dict", "album": 3}]},
        })
        data = bot.fetch_original_release_data("Band", "Track", duration=200.0)
        self.assertEqual((data["album"], data["year"], data["image_data"]), ("LP", "2001", None))

    def test_live_track_keeps_its_album_when_beets_matched_a_bootleg(self):
        # 2026-10-27: a Mercury track was moved to the Lisbon bootleg beets matched, with its cover
        name = "2_5235440588362365703.flac"
        F.make_flac(self.work / "incoming" / name, 500.0, artist="Iron Harbor", title="Paper & Silver",
                    album="Mercury: Iron Harbor Live", albumartist="Iron Harbor", musicbrainz_trackid="cb75334c",
                    picture=F.jpeg(300, (0, 0, 200)))
        web = self.web({
            MB_RECORDING + "cb75334c": LISBON,
            MB_RECORDING: {"recordings": PAPER_AND_SILVER},
            "https://coverartarchive.org/release-group/rg-lisbon/": F.jpeg(500, (200, 0, 0)),
            "https://coverartarchive.org/release-group/rg-mercury/": F.jpeg(500, (0, 200, 0)),
        })
        final, log = self.run_pipeline(name)
        tags = read_tags(str(final))
        self.assertEqual((tags["album"], tags["date"]), ("Mercury: Iron Harbor Live", "1984"))
        self.assertIn("[metadata_override] kept release: Mercury: Iron Harbor Live", log)
        self.assertNotIn("Brothers in Lisbon", log)
        self.assertFalse(any("rg-lisbon" in u for u in web.urls))

    def test_live_track_is_never_moved_to_the_studio_album_or_another_concert(self):
        self.web({MB_RECORDING + "ce4c9213": PAPER_AND_SILVER[4], MB_RECORDING: {"recordings": PAPER_AND_SILVER}})
        for title, album, mb_trackid, duration in (
                ("Paper and Silver (Live)", None, None, 360.0),
                ("Paper and Silver - Live at Wembley", None, None, 360.0),
                ("Paper and Silver", "Live in Concert", None, 360.0),  # an album MusicBrainz doesn't list
                ("Paper and Silver", None, "ce4c9213", 360.0),         # a beets match can't tell concerts apart
                ("Paper and Silver", None, None, 460.0)):              # unmarked, but not the 359 s studio take
            self.assertIsNone(bot.get_true_original_album_mb("Iron Harbor", title, mb_trackid, duration, album=album),
                              (title, album, mb_trackid, duration))

    def test_studio_track_original_is_never_a_bootleg_or_a_concert(self):
        bootleg = mb_recording("r-boot", "Song", 200000, [mb_release("Rare Demos", "1975", "Bootleg")])
        self.web({MB_RECORDING: {"recordings": [
            bootleg,
            mb_recording("r-promo", "Song", 200000, [mb_release("Radio Promo", "1976", "Promotion", "Single")]),
            mb_recording("r-live", "Song", 205000, [mb_release("Live at the Club", "1977", types=["Live"])],
                         "live, 1977-03-01: The Club"),
            mb_recording("r-studio", "Song", 200000, [mb_release("The Album", "1981")]),
        ]}})
        self.assertEqual(bot.get_true_original_album_mb("Band", "Song", duration=200.0)["album"], "The Album")

        self.web({MB_RECORDING + "r-boot": bootleg, MB_RECORDING: {"recordings": [bootleg]}})
        self.assertIsNone(bot.get_true_original_album_mb("Band", "Song", "r-boot", 200.0))

    def test_album_tag_that_is_a_release_of_the_song_is_kept(self):
        self.web({MB_RECORDING: {"recordings": [
            mb_recording("r-1", "Song", 200000, [mb_release("First Album", "1980"),
                                                 mb_release("Greatest Hits", "1990", types=["Compilation"])]),
            mb_recording("r-2", "Song", 201000, [mb_release("Second Album", "1983")]),
            mb_recording("r-3", "Song", 200000, [mb_release("Basement Tapes", "1979", "Bootleg")]),
        ]}})

        def original(album):
            found = bot.get_true_original_album_mb("Band", "Song", duration=200.0, album=album)
            return found and found["album"]

        self.assertEqual(original("Second Album"), "Second Album")
        self.assertEqual(original("Second Album (2011 Remaster)"), "Second Album")
        self.assertEqual(original("Greatest Hits"), "First Album")  # compilations still move to the original
        self.assertEqual(original("Not On MusicBrainz"), "First Album")
        self.assertIsNone(original("Basement Tapes"))  # never moved to a bootleg, nor away from one

    def test_fuzzy_store_match_prefers_exact_release_group_cover(self):
        F.make_flac(self.work / "incoming" / "a.flac", 200.0, artist="Band", title="Track")
        caa = F.jpeg(500, (0, 200, 0))
        web = self.web({
            "https://musicbrainz.org/ws/2/recording/": {"recordings": [
                {"score": 100, "title": "Track", "length": 200000, "releases": [
                    {"status": "Official", "release-group": {"id": "rg-x", "title": "Album",
                                                             "primary-type": "Album", "first-release-date": "2001"}}]}]},
            "https://itunes.apple.com/search": lambda p: {"results": [
                {"collectionName": "Album II", "artistName": "Band", "artworkUrl100": "https://img.example/100x100bb.jpg",
                 "trackName": "Other Song"}]},
            "https://img.example/": F.jpeg(600, (255, 0, 0)),
            "https://coverartarchive.org/release-group/rg-x/front-500": caa,
        })
        final, log = self.run_pipeline("a.flac")
        from manual_tagger import get_cover
        data, _mime = get_cover(str(final))
        from PIL import Image
        import io
        self.assertEqual(Image.open(io.BytesIO(data)).convert("RGB").getpixel((5, 5))[1] > 150, True)
        self.assertIn("[art_override] forced original cover art", log)
        self.assertIn("https://coverartarchive.org/release-group/rg-x/front-500", web.urls)

    def wrong_song_lyrics_web(self):
        """Lyrics sites that know "Tera feat. NOVA - Velvet glitcH" (3:46) and nothing else."""
        item = lrc_item(7, "Tera feat. NOVA", "Velvet glitcH", 226.0)
        asks_for_it = lambda p: "velvet glitch" in lyrics.fold(" ".join(map(str, p.values())))  # noqa: E731
        return self.web({lyrics.LRCLIB_GET: lambda p: item if asks_for_it(p) else None,
                         lyrics.LRCLIB_SEARCH: lambda p: [item] if asks_for_it(p) else []})

    def test_tags_of_another_song_are_replaced_from_the_filename(self):
        # An earlier bad match left another song's title/artist on a 3:47 VXLPRT instrumental;
        # searching with them "confirmed" them and fetched that song's lyrics.
        name = "VXLPRT - Quiet Collateral - 04 Classic Velvet Robbery.flac"
        F.make_flac(self.work / "incoming" / name, 227.0, artist="Tera feat. NOVA", title="Velvet glitcH",
                    album="Quiet Collateral", albumartist="VXLPRT", tracknumber="4")
        self.wrong_song_lyrics_web()
        final, log = self.run_pipeline(name)
        tags = read_tags(str(final))
        self.assertEqual((tags["artist"], tags["title"], tags["album"], tags["albumartist"]),
                         ("VXLPRT", "Classic Velvet Robbery", "Quiet Collateral", "VXLPRT"))
        self.assertEqual(tags["lyrics"], "")
        self.assertIn("[identity] tags name another song (Tera feat. NOVA - Velvet glitcH); "
                      "using the filename: VXLPRT - Classic Velvet Robbery", log)
        self.assertNotIn("[lyrics_fallback] found", log)

    def test_lyrics_of_the_wrong_song_are_removed(self):
        name = "VXLPRT - Migraine - 03 Remedy.mp3"
        F.make_mp3(self.work / "incoming" / name, title="remedy", artist="Harbor Lights Collective",
                   albumartist="VXLPRT", uslt=F.SYNCED)
        self.web({})
        final, log = self.run_pipeline(name)
        tags = read_tags(str(final))
        self.assertEqual((tags["artist"], tags["title"], tags["lyrics"]), ("VXLPRT", "Remedy", ""))
        self.assertIn("[identity] removed the lyrics", log)

    def test_beets_match_for_another_song_is_rolled_back(self):
        cover = F.jpeg(300)
        F.make_flac(self.work / "incoming" / "VXLPRT - Classic Velvet Robbery.flac", 227.0, artist="VXLPRT",
                    title="Classic Velvet Robbery", album="Quiet Collateral", date="2013", picture=cover)
        self.wrong_song_lyrics_web()
        self.pass_result = ("", "", 0)
        self.pass_tags = {"artist": "Tera feat. NOVA", "title": "Velvet glitcH", "album": "Velvet glitcH - Single",
                          "date": "2011", "musicbrainz_trackid": "5e9aa203-4257-43a6-96c5-ac5b50b2af06"}
        final, log = self.run_pipeline("VXLPRT - Classic Velvet Robbery.flac", expect_pass="kept_tags")
        tags = read_tags(str(final))
        self.assertEqual((tags["artist"], tags["title"], tags["album"], tags["date"], tags["lyrics"]),
                         ("VXLPRT", "Classic Velvet Robbery", "Quiet Collateral", "2013", ""))
        self.assertNotIn("musicbrainz_trackid", FLAC(final))
        self.assertTrue(check_enrichment(final)["has_art"])
        self.assertIn("[verify] rejected hybrid match 'Tera feat. NOVA - Velvet glitcH'", log)

    def bandcamp_web(self):
        """vxlprt's Bandcamp as MusicBrainz links it; Quiet Collateral isn't on MusicBrainz."""
        bot._bandcamp_cache.clear()
        self.addCleanup(bot._bandcamp_cache.clear)
        tralbum = {"artist": "vxlprt", "item_type": "album", "album_release_date": "26 May 2013 00:00:00 GMT",
                   "current": {"title": "Quiet Collateral", "release_date": "26 May 2013 00:00:00 GMT"},
                   "trackinfo": [{"track_num": n, "title": t, "duration": d}
                                 for n, (t, d) in enumerate(QUIET_COLLATERAL, 1)]}
        items = [{"page_url": "/album/quiet-collateral", "title": "Quiet Collateral", "type": "album"}]
        music = ('<ol data-client-items="%s"></ol><li><a href="/album/everything?from=x">'
                 '<div class="art"></div><p class="title">\n  Everything\n  </p></a></li>') % html.escape(json.dumps(items))
        return self.web({
            "https://musicbrainz.org/ws/2/artist/b05fbb7e": {"relations": [
                {"type": "soundcloud", "url": {"resource": "https://soundcloud.com/vxlprt"}},
                {"type": "bandcamp", "url": {"resource": "https://vxlprt.bandcamp.com/"}}]},
            "https://musicbrainz.org/ws/2/artist/": {"artists": [{"id": "b05fbb7e", "name": "vxlprt", "score": 100}]},
            "https://vxlprt.bandcamp.com/music": music.encode(),
            "https://vxlprt.bandcamp.com/album/quiet-collateral":
                ('<div data-tralbum="%s"></div>' % html.escape(json.dumps(tralbum))).encode(),
        })

    def test_album_missing_from_musicbrainz_gets_its_date_and_track_count_from_bandcamp(self):
        name = "VXLPRT - Quiet Collateral - 04 Classic Velvet Robbery.flac"
        F.make_flac(self.work / "incoming" / name, 226.95, artist="Tera feat. NOVA", title="Velvet glitcH",
                    album="Quiet Collateral", albumartist="VXLPRT", date="2013", tracknumber="4")
        web = self.bandcamp_web()
        final, log = self.run_pipeline(name)
        meta = FLAC(final)
        self.assertEqual([meta[k] for k in ("artist", "title", "date", "tracknumber", "tracktotal")],
                         [["VXLPRT"], ["Classic Velvet Robbery"], ["2013-05-26"], ["4"], ["12"]])
        self.assertIn("[bandcamp] Quiet Collateral (2013-05-26), track 4 of 12: date 2013 -> 2013-05-26, "
                      "track total 12 (https://vxlprt.bandcamp.com/album/quiet-collateral)", log)
        self.assertFalse(any("bandcamp.com/search" in u for u in web.urls))

    def test_beets_zero_track_totals_are_dropped_and_bandcamp_fills_them(self):
        name = "VXLPRT - Quiet Collateral - 04 Classic Velvet Robbery.flac"
        F.make_flac(self.work / "incoming" / name, 226.95, artist="VXLPRT", title="Classic Velvet Robbery",
                    album="Quiet Collateral", albumartist="VXLPRT", date="2013", tracknumber="4")
        self.bandcamp_web()
        self.pass_result = ("", "", 0)
        self.pass_tags = {"tracktotal": "0", "totaltracks": "0"}  # what a beets singleton match writes
        final, _log = self.run_pipeline(name, expect_pass="hybrid")
        meta = FLAC(final)
        self.assertEqual((meta.get("tracktotal"), meta.get("totaltracks")), (["12"], None))

        self.web({})
        shutil.rmtree(self.work)
        (self.work / "incoming").mkdir(parents=True)
        (self.work / "processed").mkdir()
        F.make_flac(self.work / "incoming" / "a.flac", 200, artist="Band", title="Track")
        final, _log = self.run_pipeline("a.flac", expect_pass="hybrid")
        meta = FLAC(final)
        self.assertEqual((meta.get("tracktotal"), meta.get("totaltracks")), (None, None))

    def test_bandcamp_album_must_list_the_track_at_the_same_length(self):
        web = self.bandcamp_web()
        self.assertEqual(bot.bandcamp_release("VXLPRT", "Classic Velvet Robbery", "Quiet Collateral", 226.95),
                         {"album": "Quiet Collateral", "date": "2013-05-26", "track": 4, "total": 12,
                          "url": "https://vxlprt.bandcamp.com/album/quiet-collateral"})
        for args in (("VXLPRT", "Classic Velvet Robbery", "Quiet Collateral", 240.0),   # another version
                     ("VXLPRT", "Velvet glitcH", "Quiet Collateral", 226.95),            # not on the album
                     ("VXLPRT", "Classic Velvet Robbery", "Early Work (2011-2014)", 226.95),   # album not on the site
                     ("VXLPRT", "Classic Velvet Robbery", None, 226.95),                   # no album tag
                     ("Someone Else", "Classic Velvet Robbery", "Quiet Collateral", 226.95)):
            self.assertIsNone(bot.bandcamp_release(*args), args)
        self.assertEqual(sum(u == "https://vxlprt.bandcamp.com/music" for u in web.urls), 1)

    def test_bandcamp_only_adds_precision(self):
        found = {"album": "A", "date": "2013-05-26", "track": 4, "total": 12, "url": "u"}
        flac = F.make_flac(self.tmp / "a.flac", 10.0, date="2012", tracknumber="5", tracktotal="10")
        log = []
        bot.apply_bandcamp(flac, found, log)
        meta = FLAC(flac)
        self.assertEqual([meta[k] for k in ("date", "tracknumber", "tracktotal")], [["2012"], ["5"], ["10"]])
        self.assertIn("kept date 2012 (Bandcamp: 2013-05-26)", log[0])

        mp3 = F.make_mp3(self.tmp / "a.mp3", title="Song")
        bot.apply_bandcamp(mp3, found, log)
        meta = bot.MutagenFile(mp3, easy=True)
        self.assertEqual((meta["date"], meta["tracknumber"]), (["2013-05-26"], ["4/12"]))

    def test_fingerprint_match_of_an_untagged_file_ignores_its_filename(self):
        for name, tags in (("track.flac", {}), ("0EC45 Live Bell Tara Blom.flac", {"title": "Track 01"})):
            shutil.rmtree(self.work)
            (self.work / "incoming").mkdir(parents=True)
            (self.work / "processed").mkdir()
            F.make_flac(self.work / "incoming" / name, 300.0, **tags)
            self.web({})
            self.pass_result, self.pass_only = ("", "", 0), "chroma_blind"
            self.pass_tags = {"artist": "Owen Marsh", "title": "Midnight Rail", "album": "Steadyhand"}
            final, log = self.run_pipeline(name, expect_pass="chroma_blind")
            tags = read_tags(str(final))
            self.assertEqual((tags["artist"], tags["title"]), ("Owen Marsh", "Midnight Rail"), name)
            self.assertNotIn("[verify]", log)

        # A file whose real tags contradict the fingerprint match keeps them.
        shutil.rmtree(self.work)
        (self.work / "incoming").mkdir(parents=True)
        (self.work / "processed").mkdir()
        F.make_flac(self.work / "incoming" / "a.flac", 300.0, artist="Unknown", title="Delia")
        _final, log = self.run_pipeline("a.flac", expect_pass="kept_tags")
        self.assertIn("[verify] rejected chroma_blind match 'Owen Marsh - Midnight Rail'", log)

    def test_beets_fix_for_the_same_song_is_kept(self):
        F.make_flac(self.work / "incoming" / "Pink Lantern - Quietly Fading.flac", 382.0,
                    artist="pink lantern", title="Quietmly Fading")
        self.web({})
        self.pass_result = ("", "", 0)
        self.pass_tags = {"artist": "Pink Lantern", "title": "Quietly Fading"}
        final, log = self.run_pipeline("Pink Lantern - Quietly Fading.flac", expect_pass="hybrid")
        self.assertEqual(read_tags(str(final))["title"], "Quietly Fading")
        self.assertNotIn("[verify]", log)
        self.assertNotIn("[identity]", log)

    def test_filename_identity(self):
        cases = {
            "VXLPRT - Quiet Collateral - 04 Classic Velvet Robbery.flac":
                {"artist": "VXLPRT", "title": "Classic Velvet Robbery"},
            "04 - Pink Lantern - Unknown Song.flac": {"artist": "Pink Lantern", "title": "Unknown Song"},
            "TOKYO LIGHTS 1986   - Asphalt Gliding.mp3": {"artist": "TOKYO LIGHTS 1986", "title": "Asphalt Gliding"},
            "1 - Birds On The Wire (Part One) [2011 - Remaster].flac":
                {"title": "Birds On The Wire (Part One) [2011 - Remaster]"},
            "15 - Strangers On The Road.flac": {"title": "Strangers On The Road"},
            "12. My Lonely Valentine.Flac": {"title": "My Lonely Valentine"},
            "Seedling.flac": {"title": "Seedling"},
            "07.flac": {},
            "2_5312033152468788766.flac": {},
            "VXLPRT_Strangers_Gone_(tunedump.com).mp3": {},
        }
        for name, expected in cases.items():
            self.assertEqual(bot.filename_identity(name), expected, name)

    def test_only_artists_contradicting_filename_and_album_artist_are_corrected(self):
        def corrected(name, artist, title, albumartist):
            tags = {"artist": artist, "title": title, "albumartist": albumartist}
            return bot.corrected_identity(tags, bot.filename_identity(name))

        fancy = "VXLPRT - Night Shift Office - 04 Put On Something Really Nice.flac"
        self.assertEqual(corrected(fancy, "Lena Vogt", "something lovely (really meaning)", "VXLPRT"),
                         {"artist": "VXLPRT", "title": "Put On Something Really Nice"})
        self.assertEqual(corrected(fancy, "Various Artists", "Put On Something Really Nice", "vxlprt"),
                         {"artist": "VXLPRT", "title": "Put On Something Really Nice"})
        kept = [
            # Real library names that don't follow "Artist - Title"
            ("A1 - Waiting Around.flac", "Owen Marsh", "Waiting Around", "Owen Marsh"),
            ("06. Glass Road - Remy Holloway.flac", "The Remy Holloway Experience", "Glass Road",
             "The Remy Holloway Experience"),
            ("6WHY01 27.The Why - Dana O_Malley.flac", "The Why", "Dana O'Malley", "The Why"),
            ("Turn of Tide - Turn of Tide.flac", "Hornets", "Turn of Tide", "Hornets"),
            ("Remy Holloway - Liberty _Harbor Fields Festival_ England_ August 30_ 1970_.flac",
             "Remy Holloway", "Liberty", "Remy Holloway"),
            # A title alone is no proof: the filename may carry a version or another name
            ("VXLPRT - Night Shift Office - 05 Upswing.flac", "vxlprt", "Kindler", "VXLPRT"),
            # Names that only differ by script or featured artists
            ("Zima - Nochnaya smena.flac", "Зима", "Ночная смена", "Зима"),
            ("Hoshizora - Ame no Ato.flac", "ホシゾラ", "雨のあと", "ホシゾラ"),
            ("NOVA - Velvet glitcH.flac", "Tera feat. NOVA", "Velvet glitcH", "NOVA"),
            # The album artist credits the tagged artist too
            ("Remy Holloway - Wear Yourself Out.flac", "Calvin Brooks and The Pilots", "Wear Yourself Out",
             "Remy Holloway with Calvin Brooks & The Pilots"),
            # Nothing confirms the filename artist
            ("Neonwave - Night Drive.mp3", "Somebody Else", "Night Drive", None),
            ("Peter Lindqvist  Marcus Bell - Go Go Go.flac", "Marcus Bell & Peter Lindqvist",
             "Go Go Go", "Various Artists"),
        ]
        for name, artist, title, albumartist in kept:
            self.assertIsNone(corrected(name, artist, title, albumartist), name)


if __name__ == "__main__":
    unittest.main()
